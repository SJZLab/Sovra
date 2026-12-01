#!/usr/bin/env python3
"""FTF-R003-P1 -- Axolotl config compiler (no-network task tests; needs the `axolotl` extra).

Everything runs through the real path: FTF-0706 `prepare_training_job` loads a small real base
artifact (real `tokenizers` tokenizer, real `tokenizer_config.json` chat template, real
safetensors) from FTF-0706's in-memory versioned bucket and runs the FTF-0707 chat-template
preflight; the conversations are real FTF-0506 canonical records. `compile_axolotl_inputs` then
writes the Axolotl config and pre-tokenized dataset files and validates the config with the
INSTALLED Axolotl 0.21.1 schema (`axolotl.utils.config.validate_config`). No Axolotl call is
replaced except in the fault-injection suite, which replaces it to prove the post-validation
checks fail closed.

Acceptance (P1 part): "Compile approved canonical data/config into installed Axolotl inputs".
Negative (P1 part): "Reject shell/config URL injection, remote model download, final data mount,
missing token mask".

Run: uv sync --all-packages --extra axolotl && uv run --extra axolotl python3 \
tests/tasks/test_ftf_r003_p1.py
"""

from __future__ import annotations

import copy
import functools
import hashlib
import importlib.util
import json
import logging
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.training import chat_template_validation as ctv  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.training_job_preparation import prepare_training_job  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ftf0707_task", ROOT / "tests/tasks/test_ftf_0707.py"
)
assert _spec is not None and _spec.loader is not None
t7: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf0707_task"] = t7
_spec.loader.exec_module(t7)
fx = t7.fx  # the FTF-0706 fixtures (in-memory versioned bucket, artifact, config)

FAILURES: list[str] = []
CID = "FTF-R003-P1"
TRAIN_SHA = "b" * 64  # FTF-0706 make_config: the frozen manifest's train_role_sha256
VALIDATION_SHA = "c" * 64


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def conversations() -> tuple[list[ctv.TrainingConversation], list[ctv.TrainingConversation]]:
    train = [
        t7.canonical(t7.GOLDEN_RAW),
        t7.canonical(t7.plain(("user", "hello"), ("assistant", "world"))),
        t7.canonical(t7.plain(("user", "weather in Paris"), ("assistant", "it is sunny"))),
        t7.canonical(t7.plain(("user", "thanks"), ("assistant", "you are welcome"))),
    ]
    validation = [t7.canonical(t7.plain(("user", "hello again"), ("assistant", "world again")))]
    return train, validation


class Job:
    """A real prepared job (FTF-0706 + FTF-0707) and its config, with counts matching the data."""

    def __init__(
        self, *, method: str = "lora", edit: Callable[[dict[str, Any]], None] | None = None
    ):
        self.train, self.validation = conversations()
        case = fx.build_case(t7.artifact_files(t7.CHATML))

        def adjust(doc: dict[str, Any]) -> None:
            doc["hyperparameters"]["max_seq_length"] = 1024
            doc["server"]["train_count"] = len(self.train)
            doc["server"]["validation_count"] = len(self.validation)
            doc["method"] = method
            if method == "qlora":
                doc["precision"]["quantization"] = "nf4"
            if edit is not None:
                edit(doc)

        self.config = fx.rehash(case.config, adjust)
        self.root = Path(tempfile.mkdtemp(prefix="ftfr003p1-"))
        self.prepared = prepare_training_job(
            self.config,
            case.artifact,
            connection=fx.CONNECTION,
            workspace_root=self.root,
            mount_datasets=self._mount,
            training_conversations=lambda _m: self.train,
            fetch=case.store.fetch,
        )

    @staticmethod
    def _mount(data_dir: Path) -> str:
        data_dir.mkdir(mode=0o700)
        return "mounted"

    def splits(self) -> list[cc.DatasetSplit]:
        return [
            cc.DatasetSplit("train", TRAIN_SHA, self.train),
            cc.DatasetSplit("validation", VALIDATION_SHA, self.validation),
        ]

    def compile(self, **over: Any) -> cc.CompiledAxolotlInputs:
        kwargs: dict[str, Any] = {
            "job_directory": self.prepared.job_directory,
            "base_directory": self.prepared.base.directory,
            "renderer": self.prepared.chat_renderer,
            "splits": self.splits(),
        }
        kwargs.update(over)
        config = kwargs.pop("config", self.config)
        return cc.compile_axolotl_inputs(config, **kwargs)

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def refused(label: str, action: Callable[[], object], code: str) -> cc.AxolotlConfigError | None:
    try:
        action()
    except cc.AxolotlConfigError as exc:
        check(f"{label}: refused {code} (got {exc.code})", exc.code == code)
        check(f"{label}: code is declared", exc.code in cc.AXOLOTL_CONFIG_ERROR_CODES)
        return exc
    except Exception as exc:  # noqa: BLE001
        check(f"{label}: refused {code} (got {type(exc).__name__})", False)
        return None
    check(f"{label}: refused {code} (got no refusal)", False)
    return None


def read_rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text("ascii").splitlines()]


# -- acceptance ----------------------------------------------------------------------------------


def acceptance_suite() -> None:
    job = Job()
    try:
        out = job.compile()
        raw = out.config_path.read_bytes()
        check(
            "config file hash is the recorded config_sha256",
            hashlib.sha256(raw).hexdigest() == out.config_sha256,
        )
        check(
            "config file is canonical JSON of the recorded config",
            raw
            == (json.dumps(dict(out.config), sort_keys=True, separators=(",", ":")) + "\n").encode(
                "ascii"
            ),
        )
        check(
            "config records the FTF-0701 config hash",
            out.training_config_sha256 == job.config.config_sha256,
        )
        check(
            "compile directory is <job>/axolotl",
            out.directory == job.prepared.job_directory / "axolotl",
        )
        check(
            "dependency tuple names the pinned Axolotl",
            out.dependency_tuple.get("axolotl") == cc.AXOLOTL_PINNED_VERSION,
        )
        for name in cc.DEPENDENCY_DISTRIBUTIONS + ("python",):
            check(f"dependency tuple records {name}", bool(out.dependency_tuple.get(name)))
        check(
            "tokenizers in the tuple is the 0.23 line Axolotl 0.21.1 requires",
            out.dependency_tuple.get("tokenizers", "").startswith("0.23."),
        )

        cfg = out.config
        check(
            "base model is the verified base directory",
            cfg["base_model"] == str(job.prepared.base.directory),
        )
        check("trust_remote_code explicitly false", cfg["trust_remote_code"] is False)
        check("packing off", cfg["sample_packing"] is False)
        check(
            "no hub, tracker or plugin key emitted",
            not any(
                cc._matches(k, cc._HUB_KEYS + cc._CALLBACK_KEYS + cc._PLUGIN_KEYS) for k in cfg
            ),
        )
        doc = job.config.doc
        hyper, adapter = doc["hyperparameters"], doc["adapter"]
        expected = {
            "adapter": "lora",
            "load_in_4bit": False,
            "lora_r": adapter["lora_rank"],
            "lora_alpha": adapter["lora_alpha"],
            "lora_dropout": 0.05,
            "lora_target_modules": list(adapter["target_modules"]),
            "sequence_len": 1024,
            "micro_batch_size": hyper["micro_batch_size"],
            "gradient_accumulation_steps": hyper["gradient_accumulation_steps"],
            "num_epochs": hyper["epochs"],
            "learning_rate": 0.0002,
            "lr_scheduler": "cosine",
            "warmup_ratio": 0.03,
            "optimizer": "adamw_torch",
            "weight_decay": 0.01,
            "max_grad_norm": 1.0,
            "seed": hyper["seed"],
            "gradient_checkpointing": True,
            "bf16": True,
            "fp16": False,
            "save_steps": hyper["checkpoint_interval_steps"],
            "save_total_limit": hyper["max_checkpoints"],
        }
        for key, value in expected.items():
            got = out.effective_hyperparameters.get(key)
            check(
                f"effective {key} = {value!r} (got {got!r})",
                got == value and type(got) is type(value),
            )

        # The dataset rows are exactly the FTF-0707 renderer's trainer tensors.
        renderer = job.prepared.chat_renderer
        for file, convs, sha, role in (
            (out.datasets[0], job.train, TRAIN_SHA, "train"),
            (out.datasets[1], job.validation, VALIDATION_SHA, "validation"),
        ):
            rows = read_rows(file.path)
            check(
                f"{role}: role and identity recorded", file.role == role and file.role_sha256 == sha
            )
            check(
                f"{role}: file hash recorded",
                hashlib.sha256(file.path.read_bytes()).hexdigest() == file.sha256,
            )
            check(f"{role}: one row per conversation", len(rows) == len(convs) == file.rows)
            supervised = 0
            for row, conv in zip(rows, convs, strict=True):
                ex = renderer.build_training_example(conv, max_seq_length=1024)
                check(
                    f"{role}: row columns are input_ids/attention_mask/labels",
                    set(row) == {"input_ids", "attention_mask", "labels"},
                )
                check(
                    f"{role}: input_ids are the renderer's", row["input_ids"] == list(ex.input_ids)
                )
                check(f"{role}: labels are the renderer's", row["labels"] == list(ex.labels))
                check(
                    f"{role}: attention mask covers every token",
                    row["attention_mask"] == [1] * len(ex.input_ids),
                )
                check(
                    f"{role}: non-assistant tokens are -100",
                    all(
                        (lab == -100) == (m == 0)
                        for lab, m in zip(row["labels"], ex.assistant_mask, strict=True)
                    ),
                )
                supervised += sum(ex.assistant_mask)
            check(f"{role}: supervised token count recorded", file.supervised_tokens == supervised)
            check(
                f"{role}: dataset path is in the config",
                cfg["datasets" if role == "train" else "test_datasets"][0]["path"]
                == str(file.path),
            )

        # Determinism: the same job compiles to the same bytes.
        first = (raw, out.datasets[0].sha256, out.datasets[1].sha256)
        shutil.rmtree(out.directory)
        again = job.compile()
        check(
            "recompiling the same job gives identical config and dataset bytes",
            (again.config_path.read_bytes(), again.datasets[0].sha256, again.datasets[1].sha256)
            == first,
        )
        refused("second compile into the same job", job.compile, "compile_directory_exists")

        # The installed release really validates: its schema refuses what the guard allows only
        # because it cannot know Axolotl's own cross-field rules.
        bad = dict(again.config)
        bad["adapter"] = "qlora"  # Axolotl's own rule: qlora requires load_in_4bit
        bad_path = again.directory / "config-bad.yml"
        bad_raw = (json.dumps(bad, sort_keys=True, separators=(",", ":")) + "\n").encode()
        bad_path.write_bytes(bad_raw)
        refused(
            "installed Axolotl schema refuses qlora without a 4-bit load",
            lambda: cc.validate_with_installed_axolotl(
                bad_path, hashlib.sha256(bad_raw).hexdigest()
            ),
            "axolotl_config_rejected",
        )
        good = dict(again.config)
        good["sequence_len"] = "not-a-number"
        good_raw = (json.dumps(good, sort_keys=True, separators=(",", ":")) + "\n").encode()
        bad_path.write_bytes(good_raw)
        refused(
            "installed Axolotl schema refuses a non-integer sequence_len",
            lambda: cc.validate_with_installed_axolotl(
                bad_path, hashlib.sha256(good_raw).hexdigest()
            ),
            "axolotl_config_rejected",
        )
        refused(
            "config file changed after compile",
            lambda: cc.validate_with_installed_axolotl(again.config_path, "0" * 64),
            "config_file_tampered",
        )
    finally:
        job.close()

    qjob = Job(method="qlora")
    try:
        out = qjob.compile()
        check(
            "qlora compiles to adapter qlora with a 4-bit load",
            out.config["adapter"] == "qlora" and out.config["load_in_4bit"] is True,
        )
    finally:
        qjob.close()


# -- the default-deny guard ----------------------------------------------------------------------


def guard_suite() -> None:
    job = Job()
    try:
        out = job.compile()
        jd = job.prepared.job_directory
        base: dict[str, Any] = copy.deepcopy(dict(out.config))
        cc.check_axolotl_config(copy.deepcopy(base), jd)  # the compiled config passes

        def with_(**over: Any) -> Callable[[], None]:
            cfg = copy.deepcopy(base)
            cfg.update(over)
            return lambda: cc.check_axolotl_config(cfg, jd)

        def dataset(**over: Any) -> Callable[[], None]:
            cfg = copy.deepcopy(base)
            cfg["datasets"][0].update(over)
            return lambda: cc.check_axolotl_config(cfg, jd)

        cases: list[tuple[str, Callable[[], None], str]] = [
            (
                "base model URL",
                with_(base_model="https://huggingface.co/x/y"),
                "remote_reference_refused",
            ),
            (
                "base model hub id",
                with_(base_model="meta-llama/Llama-3.1-8B"),
                "remote_reference_refused",
            ),
            ("base model relative path", with_(base_model="base"), "remote_reference_refused"),
            ("base model outside the job", with_(base_model=str(ROOT)), "path_not_local"),
            (
                "base model path traversal",
                with_(base_model=f"{jd}/../{jd.name}/base"),
                "path_not_local",
            ),
            (
                "shell injection in a path",
                with_(output_dir=f"{jd}/out$(touch /tmp/pwn)"),
                "path_not_local",
            ),
            ("shell injection with ;", with_(output_dir=f"{jd}/out;rm -rf ~"), "path_not_local"),
            (
                "dataset URL",
                dataset(path="https://example.com/train.jsonl"),
                "remote_reference_refused",
            ),
            ("dataset hub id", dataset(path="org/dataset"), "remote_reference_refused"),
            (
                "dataset outside <job>/axolotl",
                dataset(path=str(job.prepared.base.directory / "tokenizer.json")),
                "path_not_local",
            ),
            (
                "dataset prompt strategy (code) key",
                dataset(type="mymodule.load"),
                "config_key_not_allowed",
            ),
            ("dataset remote ds_type", dataset(ds_type="parquet"), "config_value_invalid"),
            ("trust_remote_code true", with_(trust_remote_code=True), "remote_code_refused"),
            ("hub_model_id", with_(hub_model_id="me/model"), "hub_push_refused"),
            ("hub_strategy", with_(hub_strategy="every_save"), "hub_push_refused"),
            ("push_dataset_to_hub", with_(push_dataset_to_hub="me/data"), "hub_push_refused"),
            ("use_wandb", with_(use_wandb=True), "external_callback_refused"),
            ("wandb_project", with_(wandb_project="p"), "external_callback_refused"),
            ("use_mlflow", with_(use_mlflow=True), "external_callback_refused"),
            (
                "mlflow_tracking_uri",
                with_(mlflow_tracking_uri="http://x"),
                "external_callback_refused",
            ),
            ("use_comet", with_(use_comet=True), "external_callback_refused"),
            ("comet_api_key", with_(comet_api_key="k"), "external_callback_refused"),
            ("use_trackio", with_(use_trackio=True), "external_callback_refused"),
            ("use_tensorboard", with_(use_tensorboard=True), "external_callback_refused"),
            ("report_to", with_(report_to=["wandb"]), "external_callback_refused"),
            (
                "plugins",
                with_(plugins=["axolotl.integrations.liger.LigerPlugin"]),
                "plugin_refused",
            ),
            ("use_ray", with_(use_ray=True), "cloud_launch_refused"),
            ("deepspeed", with_(deepspeed="zero3.json"), "cloud_launch_refused"),
            ("fsdp_config", with_(fsdp_config={"x": 1}), "cloud_launch_refused"),
            ("unknown chat_template key", with_(chat_template="chatml"), "config_key_not_allowed"),
            (
                "unknown special_tokens key",
                with_(special_tokens={"pad_token": "x"}),
                "config_key_not_allowed",
            ),
            (
                "scheduler shell text",
                with_(lr_scheduler="cosine; rm -rf /"),
                "config_value_invalid",
            ),
            ("packing on", with_(sample_packing=True), "config_value_invalid"),
            ("8-bit load", with_(load_in_8bit=True), "config_value_invalid"),
            ("auto resume", with_(auto_resume_from_checkpoints=True), "config_value_invalid"),
            ("bool where int", with_(lora_r=True), "config_value_invalid"),
            ("NaN learning rate", with_(learning_rate=float("nan")), "config_value_invalid"),
            ("two datasets", with_(datasets=base["datasets"] * 2), "config_value_invalid"),
            ("lora with a 4-bit load", with_(load_in_4bit=True), "config_value_invalid"),
            ("bf16 and fp16", with_(fp16=True), "config_value_invalid"),
            ("multiprocess dataset load", with_(dataset_num_proc=4), "config_value_invalid"),
        ]
        for label, action, code in cases:
            exc = refused(label, action, code)
            if exc is not None:
                check(
                    f"{label}: reason carries no value",
                    "huggingface" not in str(exc)
                    and "rm -rf" not in str(exc)
                    and "touch" not in str(exc),
                )
        missing = copy.deepcopy(base)
        del missing["datasets"]
        refused(
            "config without datasets",
            lambda: cc.check_axolotl_config(missing, jd),
            "config_value_invalid",
        )
        refused("not a mapping", lambda: cc.check_axolotl_config([], jd), "config_value_invalid")
    finally:
        job.close()


# -- data roles, identities, masks ---------------------------------------------------------------


class Watched:
    """An iterable that records whether anyone read it."""

    def __init__(self, items: list[ctv.TrainingConversation]):
        self.items, self.read = items, False

    def __iter__(self) -> Iterator[ctv.TrainingConversation]:
        self.read = True
        return iter(self.items)


class MaskEdit:
    """The real renderer, with its examples edited (fault injection for the row re-check)."""

    def __init__(self, real: ctv.ChatRenderer, edit: Callable[[ctv.TrainingExample], Any]):
        self.real, self.edit = real, edit

    def build_training_example(self, conversation: Any, *, max_seq_length: int) -> Any:
        return self.edit(
            self.real.build_training_example(conversation, max_seq_length=max_seq_length)
        )


def data_suite() -> None:
    job = Job()
    try:
        compile_dir = job.prepared.job_directory / "axolotl"
        for role in ("final_qualification", "heldout_test", "development_eval"):
            final = Watched(job.validation)
            held_out = [
                cc.DatasetSplit("train", TRAIN_SHA, job.train),
                cc.DatasetSplit(role, VALIDATION_SHA, final),
            ]
            refused(
                f"{role} split",
                functools.partial(job.compile, splits=held_out),
                "final_data_refused",
            )
            check(f"{role}: held-out conversations never read", final.read is False)
            check(f"{role}: nothing written", not compile_dir.exists())
        refused(
            "validation split missing",
            lambda: job.compile(splits=[cc.DatasetSplit("train", TRAIN_SHA, job.train)]),
            "dataset_role_invalid",
        )
        refused(
            "train twice",
            lambda: job.compile(
                splits=[
                    cc.DatasetSplit("train", TRAIN_SHA, job.train),
                    cc.DatasetSplit("train", TRAIN_SHA, job.train),
                ]
            ),
            "dataset_role_invalid",
        )
        refused(
            "unknown role",
            lambda: job.compile(
                splits=[
                    cc.DatasetSplit("train", TRAIN_SHA, job.train),
                    cc.DatasetSplit("eval", VALIDATION_SHA, job.validation),
                ]
            ),
            "dataset_role_invalid",
        )
        refused(
            "train split is not the frozen manifest's",
            lambda: job.compile(
                splits=[
                    cc.DatasetSplit("train", "d" * 64, job.train),
                    cc.DatasetSplit("validation", VALIDATION_SHA, job.validation),
                ]
            ),
            "dataset_identity_mismatch",
        )
        refused(
            "validation split is not the frozen manifest's",
            lambda: job.compile(
                splits=[
                    cc.DatasetSplit("train", TRAIN_SHA, job.train),
                    cc.DatasetSplit("validation", TRAIN_SHA, job.validation),
                ]
            ),
            "dataset_identity_mismatch",
        )
        refused(
            "one conversation fewer than the manifest",
            lambda: job.compile(
                splits=[
                    cc.DatasetSplit("train", TRAIN_SHA, job.train[:-1]),
                    cc.DatasetSplit("validation", VALIDATION_SHA, job.validation),
                ]
            ),
            "dataset_count_mismatch",
        )
        check("count mismatch: compile directory removed", not compile_dir.exists())

        real = job.prepared.chat_renderer

        def no_mask(ex: ctv.TrainingExample) -> ctv.TrainingExample:
            return ctv.TrainingExample(
                ex.input_ids, tuple([-100] * len(ex.labels)), tuple([0] * len(ex.labels)), 0
            )

        def shifted(ex: ctv.TrainingExample) -> ctv.TrainingExample:
            labels = list(ex.labels)
            k = next(i for i, lab in enumerate(labels) if lab != -100)
            labels[k] = labels[k] + 1
            return ctv.TrainingExample(ex.input_ids, tuple(labels), ex.assistant_mask, 0)

        def short(ex: ctv.TrainingExample) -> ctv.TrainingExample:
            return ctv.TrainingExample(ex.input_ids, ex.labels[:-1], ex.assistant_mask, 0)

        refused(
            "row with no supervised token",
            lambda: job.compile(renderer=MaskEdit(real, no_mask)),
            "token_mask_missing",
        )
        refused(
            "label differs from its token",
            lambda: job.compile(renderer=MaskEdit(real, shifted)),
            "token_mask_invalid",
        )
        refused(
            "labels shorter than input_ids",
            lambda: job.compile(renderer=MaskEdit(real, short)),
            "token_mask_invalid",
        )
        check("mask refusal: compile directory removed", not compile_dir.exists())

        # The FTF-0707 renderer's own refusal still stops the compile (no assistant turn).
        try:
            job.compile(
                splits=[
                    cc.DatasetSplit(
                        "train",
                        TRAIN_SHA,
                        [t7.canonical(t7.plain(("user", "hello")))] + job.train[1:],
                    ),
                    cc.DatasetSplit("validation", VALIDATION_SHA, job.validation),
                ]
            )
            check("conversation without an assistant turn refused", False)
        except ctv.ChatTemplateValidationError as exc:
            check(
                "FTF-0707 refusal propagates (assistant_mask_empty)",
                exc.code == "assistant_mask_empty",
            )
        check("renderer refusal: compile directory removed", not compile_dir.exists())
    finally:
        job.close()


def integrity_suite() -> None:
    job = Job()
    try:
        tampered = fx.tcs.ResolvedTrainingConfig(doc=job.config.doc, config_sha256="f" * 64)
        refused(
            "config hash does not match its document",
            lambda: job.compile(config=tampered),
            "training_config_integrity_failed",
        )
        other = fx.rehash(job.config, lambda d: d["hyperparameters"].__setitem__("seed", 7))
        refused(
            "job directory belongs to another config",
            lambda: job.compile(config=other),
            "job_config_mismatch",
        )
    finally:
        job.close()
    full = Job(edit=lambda d: d.__setitem__("method", "full_sft"))
    try:
        refused("full_sft does not compile", full.compile, "method_not_supported")
    finally:
        full.close()


# -- fault injection into the installed-validation step ------------------------------------------


def installed_suite() -> None:
    import axolotl.utils.config as axcfg  # the installed release

    job = Job()
    try:
        out = job.compile()
        shutil.rmtree(out.directory)
        real = axcfg.validate_config

        def patched(edit: Callable[[Any], None]) -> Callable[..., Any]:
            def fake(cfg: Any, *a: Any, **k: Any) -> Any:
                result = real(cfg, *a, **k)
                edit(result)
                return result

            return fake

        faults: list[tuple[str, Callable[[Any], None], str]] = [
            (
                "validator turns on wandb",
                lambda r: r.__setitem__("use_wandb", True),
                "external_callback_refused",
            ),
            (
                "validator sets a tracking URI",
                lambda r: r.__setitem__("mlflow_tracking_uri", "http://x"),
                "external_callback_refused",
            ),
            (
                "validator adds a hub id",
                lambda r: r.__setitem__("hub_model_id", "me/m"),
                "hub_push_refused",
            ),
            (
                "validator enables remote code",
                lambda r: r.__setitem__("trust_remote_code", True),
                "remote_code_refused",
            ),
            (
                "validator adds a plugin",
                lambda r: r.__setitem__("plugins", ["x.Y"]),
                "plugin_refused",
            ),
            (
                "validator changes the learning rate",
                lambda r: r.__setitem__("learning_rate", 0.5),
                "axolotl_config_drifted",
            ),
            (
                "validator turns packing on",
                lambda r: r.__setitem__("sample_packing", True),
                "axolotl_config_drifted",
            ),
        ]
        for label, edit, code in faults:
            axcfg.validate_config = patched(edit)
            try:
                refused(label, job.compile, code)
            finally:
                axcfg.validate_config = real
            check(
                f"{label}: compile directory removed",
                not (job.prepared.job_directory / "axolotl").exists(),
            )

        original = cc.metadata.version

        def version_of(answer: Callable[[str], str]) -> None:
            cc.metadata.version = answer  # type: ignore[assignment]

        def missing(name: str) -> str:
            if name == "axolotl":
                raise cc.metadata.PackageNotFoundError(name)
            return original(name)

        version_of(missing)
        try:
            exc = refused("Axolotl not installed", job.compile, "axolotl_not_installed")
            check(
                "not installed is state blocked, never a pass",
                exc is not None and exc.state == "blocked",
            )
        finally:
            cc.metadata.version = original
        version_of(lambda name: "0.21.0" if name == "axolotl" else original(name))
        try:
            refused("another Axolotl release installed", job.compile, "axolotl_version_mismatch")
        finally:
            cc.metadata.version = original
    finally:
        job.close()


def main() -> None:
    logging.disable(logging.CRITICAL)
    acceptance_suite()
    guard_suite()
    data_suite()
    integrity_suite()
    installed_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} Axolotl config compiler: all checks passed")


if __name__ == "__main__":
    main()
