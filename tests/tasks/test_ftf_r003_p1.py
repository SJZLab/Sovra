#!/usr/bin/env python3
# ci-extra: axolotl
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

from workers.data.immutable_split_manifest import AssignmentRow, role_sha256  # noqa: E402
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
# The splits' served FTF-0519 assignment rows; the frozen manifest's `*_role_sha256` (set on the
# resolved config below) is `role_sha256` of exactly these, as the server froze it.
SOURCE_DATASET = "6f1c2a4e-0b7d-4c1e-9a55-3d2f8e7b1c90"


def assignment_rows(role: str, n: int, salt: str = "") -> list[AssignmentRow]:
    def digest(text: str) -> str:
        return hashlib.sha256(f"{salt}{text}".encode()).hexdigest()

    offset = 0 if role == "train" else 1000
    return [
        AssignmentRow(
            record_id=f"{SOURCE_DATASET}:{offset + i}",
            source_dataset_id=SOURCE_DATASET,
            batch_position=offset + i,
            role=role,
            group_id=digest(f"group:{role}:{i}"),
            record_sha256=digest(f"record:{role}:{i}"),
            normalized_sha256=digest(f"normalized:{role}:{i}"),
        )
        for i in range(n)
    ]


TRAIN_ROWS = assignment_rows("train", 4)
VALIDATION_ROWS = assignment_rows("validation", 1)
TRAIN_SHA = role_sha256(TRAIN_ROWS)
VALIDATION_SHA = role_sha256(VALIDATION_ROWS)
_ROWS = {"train": TRAIN_ROWS, "validation": VALIDATION_ROWS}


def ds(role: Any, declared: str, conversations: Any, rows: Any = None) -> cc.DatasetSplit:
    """A split with its served rows (by default the role's own rows)."""
    if rows is None:
        rows = _ROWS.get(role, []) if type(role) is str else []
    return cc.DatasetSplit(role, declared, conversations, rows)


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
            doc["server"]["train_role_sha256"] = TRAIN_SHA
            doc["server"]["validation_role_sha256"] = VALIDATION_SHA
            doc["method"] = method
            if method == "qlora":
                doc["precision"]["quantization"] = "nf4"
            if edit is not None:
                edit(doc)

        self.config = fx.rehash(case.config, adjust)
        self.root = Path(tempfile.mkdtemp(prefix="FTF-R003-P1-"))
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
            ds("train", TRAIN_SHA, self.train),
            ds("validation", VALIDATION_SHA, self.validation),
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
        result = action()
    except cc.AxolotlConfigError as exc:
        check(f"{label}: refused {code} (got {exc.code})", exc.code == code)
        check(f"{label}: code is declared", exc.code in cc.AXOLOTL_CONFIG_ERROR_CODES)
        return exc
    except Exception as exc:  # noqa: BLE001
        check(f"{label}: refused {code} (got {type(exc).__name__})", False)
        return None
    check(f"{label}: refused {code} (got no refusal)", False)
    if isinstance(result, cc.CompiledAxolotlInputs):  # keep later cases independent
        shutil.rmtree(result.directory, ignore_errors=True)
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

        # Inclusive bounds and exact enumerations (each accepted value is a boundary).
        def accepted(label: str, action: Callable[[], None]) -> None:
            try:
                action()
            except cc.AxolotlConfigError as exc:
                check(f"{label}: accepted (got {exc.code})", False)

        for key, low, high in (
            ("lora_r", 1, 256),
            ("lora_alpha", 1, 1024),
            ("save_steps", 1, 1000000),
        ):
            accepted(f"{key}={low}", with_(**{key: low}))
            accepted(f"{key}={high}", with_(**{key: high}))
            refused(f"{key}={low - 1}", with_(**{key: low - 1}), "config_value_invalid")
            refused(f"{key}={high + 1}", with_(**{key: high + 1}), "config_value_invalid")
        for key, flow, fhigh in (
            ("warmup_ratio", 0.0, 0.5),
            ("weight_decay", 0.0, 1.0),
            ("lora_dropout", 0.0, 0.5),
        ):
            accepted(f"{key}={flow}", with_(**{key: flow}))
            accepted(f"{key}={fhigh}", with_(**{key: fhigh}))
            refused(f"{key} above {fhigh}", with_(**{key: fhigh + 0.01}), "config_value_invalid")
            refused(f"{key} below {flow}", with_(**{key: flow - 0.01}), "config_value_invalid")
        for value in ("COSINE", " cosine", "cosine "):
            refused(f"scheduler {value!r}", with_(lr_scheduler=value), "config_value_invalid")
        accepted("one target module", with_(lora_target_modules=["q_proj"]))
        accepted("32 target modules", with_(lora_target_modules=[f"m{i}" for i in range(32)]))
        refused(
            "33 target modules",
            with_(lora_target_modules=[f"m{i}" for i in range(33)]),
            "config_value_invalid",
        )
        refused("no target module", with_(lora_target_modules=[]), "config_value_invalid")
        refused(
            "target module with a space",
            with_(lora_target_modules=["q proj"]),
            "config_value_invalid",
        )
        refused("val_set_size int 0", with_(val_set_size=0), "config_value_invalid")
        refused("val_set_size 0.1", with_(val_set_size=0.1), "config_value_invalid")
        refused("two dataloader workers", with_(dataloader_num_workers=2), "config_value_invalid")
        refused("dataloader workers 0.0", with_(dataloader_num_workers=0.0), "config_value_invalid")
        # Keys are case-sensitive in Axolotl: a case/space variant is simply not on the list.
        for key in ("HUB_MODEL_ID", " hub_model_id", "Use_Wandb", "PLUGINS"):
            refused(f"key {key!r}", with_(**{key: "x"}), "config_key_not_allowed")
        exc = refused(
            "base model directory missing", with_(base_model=f"{jd}/no-such-base"), "path_not_local"
        )
        check(
            "missing base: reason is path_does_not_exist",
            exc is not None and exc.reason == "path_does_not_exist",
        )
        cfg_missing = copy.deepcopy(base)
        cfg_missing["datasets"][0]["path"] = f"{jd}/axolotl/missing.jsonl"
        exc = refused(
            "dataset file missing",
            lambda: cc.check_axolotl_config(cfg_missing, jd),
            "path_not_local",
        )
        check(
            "missing dataset: reason is path_does_not_exist",
            exc is not None and exc.reason == "path_does_not_exist",
        )
        (jd / "axolotl" / "a-directory").mkdir()
        exc = refused(
            "dataset path is a directory",
            dataset(path=f"{jd}/axolotl/a-directory"),
            "path_not_local",
        )
        check(
            "dataset directory: reason is dataset_is_not_a_file",
            exc is not None and exc.reason == "dataset_is_not_a_file",
        )
        exc = refused(
            "base model is a file",
            with_(base_model=str(job.prepared.base.directory / "config.json")),
            "path_not_local",
        )
        check(
            "base model file: reason is path_is_not_a_directory",
            exc is not None and exc.reason == "path_is_not_a_directory",
        )
        for key in ("output_dir", "dataset_prepared_path"):
            short = copy.deepcopy(base)
            del short[key]
            refused(
                f"config without {key}",
                functools.partial(cc.check_axolotl_config, short, jd),
                "config_value_invalid",
            )
        for key in (" base_model", "BASE_MODEL", "Datasets"):
            refused(f"key {key!r}", with_(**{key: "x"}), "config_key_not_allowed")
        refused(
            "dataset entry is a string", with_(datasets=["train.jsonl"]), "config_value_invalid"
        )
        refused("dataset key 'PATH'", dataset(PATH="x"), "config_key_not_allowed")
        refused("dataset key ' path'", dataset(**{" path": "x"}), "config_key_not_allowed")
        refused(
            "qlora without a 4-bit load",
            with_(adapter="qlora", load_in_4bit=False),
            "config_value_invalid",
        )
        accepted("qlora with a 4-bit load", with_(adapter="qlora", load_in_4bit=True))
        lm_eval_plugin = "axolotl.integrations.lm_eval.LMEvalPlugin"
        for label, over in (
            ("lm_eval plugin", {"plugins": [lm_eval_plugin]}),
            ("lm_eval plugin as a string", {"plugins": lm_eval_plugin}),
            ("lm_eval_tasks", {"lm_eval_tasks": ["hellaswag"]}),
            ("lm_eval_batch_size", {"lm_eval_batch_size": 8}),
            ("do_causal_lm_eval", {"do_causal_lm_eval": True}),
        ):
            refused(label, with_(**over), "lm_eval_integration_refused")
        refused("a non-lm_eval plugin", with_(plugins=["x.Y"]), "plugin_refused")
        # DEP-F1: the settings that need gradio, trackio or orjson (excluded from the lock).
        for label, over in (
            ("gradio_share", {"gradio_share": True}),
            ("gradio_server_port", {"gradio_server_port": 7860}),
            ("gradio_title", {"gradio_title": "x"}),
            ("kd_online_server_base_url", {"kd_online_server_base_url": "http://teacher"}),
            ("kd_online_topk", {"kd_online_topk": 8}),
            ("kd_online_server", {"kd_online_server": "vllm"}),
        ):
            refused(label, with_(**over), "excluded_dependency_refused")
        refused("use_trackio", with_(use_trackio=True), "external_callback_refused")
        refused(
            "trackio_project_name", with_(trackio_project_name="x"), "external_callback_refused"
        )
        # Keys are case-sensitive: "PLUGINS" is not Axolotl's `plugins`, whatever it names.
        refused(
            "key 'PLUGINS' naming lm_eval",
            with_(PLUGINS=[lm_eval_plugin]),
            "config_key_not_allowed",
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
                ds("train", TRAIN_SHA, job.train),
                ds(role, VALIDATION_SHA, final),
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
            lambda: job.compile(splits=[ds("train", TRAIN_SHA, job.train)]),
            "dataset_role_invalid",
        )
        refused(
            "train twice",
            lambda: job.compile(
                splits=[
                    ds("train", TRAIN_SHA, job.train),
                    ds("train", TRAIN_SHA, job.train),
                ]
            ),
            "dataset_role_invalid",
        )
        refused(
            "unknown role",
            lambda: job.compile(
                splits=[
                    ds("train", TRAIN_SHA, job.train),
                    ds("eval", VALIDATION_SHA, job.validation),
                ]
            ),
            "dataset_role_invalid",
        )
        refused(
            "train split is not the frozen manifest's",
            lambda: job.compile(
                splits=[
                    ds("train", "d" * 64, job.train),
                    ds("validation", VALIDATION_SHA, job.validation),
                ]
            ),
            "dataset_identity_mismatch",
        )
        refused(
            "validation split is not the frozen manifest's",
            lambda: job.compile(
                splits=[
                    ds("train", TRAIN_SHA, job.train),
                    ds("validation", TRAIN_SHA, job.validation),
                ]
            ),
            "dataset_identity_mismatch",
        )
        refused(
            "one conversation fewer than the manifest",
            lambda: job.compile(
                splits=[
                    ds("train", TRAIN_SHA, job.train[:-1]),
                    ds("validation", VALIDATION_SHA, job.validation),
                ]
            ),
            "dataset_count_mismatch",
        )
        check("count mismatch: compile directory removed", not compile_dir.exists())

        for bad_role in (None, " train", "TRAIN", "Final_Qualification "):
            refused(
                f"role {bad_role!r}",
                functools.partial(
                    job.compile,
                    splits=[
                        ds(bad_role, TRAIN_SHA, job.train),
                        ds("validation", VALIDATION_SHA, job.validation),
                    ],
                ),
                "dataset_role_invalid",
            )
        extra_train = [t7.canonical(t7.plain(("user", "hello"), ("assistant", "world")))] * len(
            job.train
        )
        for label, third in (
            ("a third, unknown split", ds("eval", VALIDATION_SHA, job.validation)),
            ("a second train split", ds("train", TRAIN_SHA, extra_train)),
            ("a ' train' split beside train", ds(" train", TRAIN_SHA, job.train)),
            ("a 'Validation' split", ds("Validation", VALIDATION_SHA, job.train)),
        ):
            refused(
                label,
                functools.partial(
                    job.compile,
                    splits=[
                        ds("train", TRAIN_SHA, job.train),
                        ds("validation", VALIDATION_SHA, job.validation),
                        third,
                    ],
                ),
                "dataset_role_invalid",
            )
        refused(
            "identity differs only by case",
            functools.partial(
                job.compile,
                splits=[
                    ds("train", TRAIN_SHA.upper(), job.train),
                    ds("validation", VALIDATION_SHA, job.validation),
                ],
            ),
            "dataset_identity_mismatch",
        )
        ok = ctv.TrainingExample((5, 6, 7, 8), (-100, -100, 7, 8), (0, 0, 1, 1), 0)
        check("row exactly max_seq_length long is accepted", cc._check_example(ok, 4) == (4, 2))
        check(
            "token id 0 is a valid id",
            cc._check_example(ctv.TrainingExample((0, 7), (-100, 7), (0, 1), 0), 4) == (2, 1),
        )

        class Sneaky(str):
            """A str subclass: compares equal to "train" but is not the canonical role string."""

        refused(
            "role is a str subclass",
            functools.partial(
                job.compile,
                splits=[
                    ds(Sneaky("train"), TRAIN_SHA, job.train),
                    ds("validation", VALIDATION_SHA, job.validation),
                ],
            ),
            "dataset_role_invalid",
        )
        refused(
            "row longer than max_seq_length", lambda: cc._check_example(ok, 3), "token_mask_invalid"
        )
        refused(
            "negative token id",
            lambda: cc._check_example(ctv.TrainingExample((5, -1), (-100, -1), (0, 1), 0), 8),
            "token_mask_invalid",
        )
        refused(
            "non-integer token id",
            lambda: cc._check_example(ctv.TrainingExample((5, "6"), (-100, "6"), (0, 1), 0), 8),  # type: ignore[arg-type]
            "token_mask_invalid",
        )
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

        def unmasked(ex: ctv.TrainingExample) -> ctv.TrainingExample:
            return ctv.TrainingExample(ex.input_ids, ex.input_ids, ex.assistant_mask, 0)

        def prompt_supervised(ex: ctv.TrainingExample) -> ctv.TrainingExample:
            labels = list(ex.labels)
            labels[0] = ex.input_ids[0]
            return ctv.TrainingExample(ex.input_ids, tuple(labels), ex.assistant_mask, 0)

        def answer_masked(ex: ctv.TrainingExample) -> ctv.TrainingExample:
            labels = list(ex.labels)
            k = ex.assistant_mask.index(1)
            labels[k] = -100
            return ctv.TrainingExample(ex.input_ids, tuple(labels), ex.assistant_mask, 0)

        def mask_short(ex: ctv.TrainingExample) -> ctv.TrainingExample:
            return ctv.TrainingExample(ex.input_ids, ex.labels, ex.assistant_mask[:-1], 0)

        for label, edit, code in (
            ("labels equal input_ids (no loss mask)", unmasked, "token_mask_missing"),
            ("first prompt token supervised", prompt_supervised, "token_mask_missing"),
            ("an assistant token not supervised", answer_masked, "token_mask_invalid"),
            ("assistant mask shorter than the row", mask_short, "token_mask_invalid"),
        ):
            refused(label, functools.partial(job.compile, renderer=MaskEdit(real, edit)), code)
        for label, mask in (("mask value 2", (0, 2)), ("mask value True", (0, True))):
            refused(
                label,
                functools.partial(
                    cc._check_example, ctv.TrainingExample((5, 7), (-100, 7), mask, 0), 8
                ),
                "token_mask_invalid",
            )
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
                    ds(
                        "train",
                        TRAIN_SHA,
                        [t7.canonical(t7.plain(("user", "hello")))] + job.train[1:],
                    ),
                    ds("validation", VALIDATION_SHA, job.validation),
                ]
            )
            check("conversation without an assistant turn refused", False)
        except Exception as exc:  # noqa: BLE001
            check(
                "FTF-0707 refusal propagates (assistant_mask_empty)",
                isinstance(exc, ctv.ChatTemplateValidationError)
                and exc.code == "assistant_mask_empty",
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
    job = Job()
    try:

        def own_directory(config: Any, name: str | None = None) -> dict[str, Any]:
            """A job directory named by `config`'s hash, holding a copy of the verified base."""
            directory = job.root / (name or config.config_sha256)
            directory.mkdir()
            shutil.copytree(job.prepared.base.directory, directory / "base")
            return {
                "config": config,
                "job_directory": directory,
                "base_directory": directory / "base",
            }

        upper = own_directory(job.config, job.config.config_sha256.upper())
        refused(
            "job directory named by the hash in upper case",
            lambda: job.compile(**upper),
            "job_config_mismatch",
        )
        shouting = fx.rehash(job.config, lambda d: d.__setitem__("method", "LORA"))
        refused(
            "method 'LORA'", lambda: job.compile(**own_directory(shouting)), "method_not_supported"
        )
        # The compiler's own output passes through the guard: a value outside the guard's bounds
        # that the installed Axolotl schema would accept is still refused.
        wide = fx.rehash(job.config, lambda d: d["adapter"].__setitem__("lora_rank", 300))
        refused(
            "lora rank 300 reaches the guard",
            lambda: job.compile(**own_directory(wide)),
            "config_value_invalid",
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
        faults += [
            (
                "validator enables do_causal_lm_eval",
                lambda r: r.__setitem__("do_causal_lm_eval", True),
                "lm_eval_integration_refused",
            ),
            (
                "validator adds lm_eval tasks",
                lambda r: r.__setitem__("lm_eval_tasks", ["hellaswag"]),
                "lm_eval_integration_refused",
            ),
            (
                "validator adds the lm_eval plugin",
                lambda r: r.__setitem__("plugins", ["axolotl.integrations.lm_eval.LMEvalPlugin"]),
                "lm_eval_integration_refused",
            ),
            (
                "validator enables gradio_share",
                lambda r: r.__setitem__("gradio_share", True),
                "excluded_dependency_refused",
            ),
            (
                "validator sets a KD online teacher",
                lambda r: r.__setitem__("kd_online_server_base_url", "http://teacher"),
                "excluded_dependency_refused",
            ),
            (
                "validator enables trackio",
                lambda r: r.__setitem__("use_trackio", True),
                "external_callback_refused",
            ),
        ]
        faults += [
            (
                "validator lowercases the base model path",
                lambda r: r.__setitem__("base_model", r["base_model"].lower()),
                "axolotl_config_drifted",
            ),
            (
                "validator turns a dataset entry into a list",
                lambda r: r["test_datasets"].__setitem__(0, ["x"]),
                "axolotl_config_drifted",
            ),
            (
                "validator drops a target module",
                lambda r: r.__setitem__("lora_target_modules", ["q_proj"]),
                "axolotl_config_drifted",
            ),
        ]
        faults += [
            (
                "validator turns target modules into a string",
                lambda r: r.__setitem__("lora_target_modules", "q_proj"),
                "axolotl_config_drifted",
            ),
            (
                "validator turns logging_steps 1 into True",
                lambda r: r.__setitem__("logging_steps", True),
                "axolotl_config_drifted",
            ),
            (
                "validator changes the scheduler's case",
                lambda r: r.__setitem__("lr_scheduler", "COSINE"),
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

        again = job.compile()
        refused(
            "config file missing",
            lambda: cc.validate_with_installed_axolotl(
                again.directory / "absent.yml", again.config_sha256
            ),
            "config_file_tampered",
        )
        refused(
            "expected hash differs only by case",
            lambda: cc.validate_with_installed_axolotl(
                again.config_path, again.config_sha256.upper()
            ),
            "config_file_tampered",
        )
        saved = sys.modules.get("axolotl.utils.config")
        sys.modules["axolotl.utils.config"] = None  # type: ignore[assignment]
        try:
            exc = refused(
                "Axolotl import fails",
                lambda: cc.validate_with_installed_axolotl(again.config_path, again.config_sha256),
                "axolotl_not_installed",
            )
            check("import failure is state blocked", exc is not None and exc.state == "blocked")
        finally:
            sys.modules["axolotl.utils.config"] = saved  # type: ignore[assignment]
        shutil.rmtree(again.directory)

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


def lock_suite() -> None:
    """lm-eval (and the sqlitedict 2.1.0 it pulls in: HIGH advisories, no fixed release) stays out
    of the lock; the Factory never evaluates through Axolotl (Control-plane ruling)."""
    import importlib.util
    import tomllib

    names = {p["name"] for p in tomllib.loads((ROOT / "uv.lock").read_text())["package"]}
    # DEP-F1: gradio and trackio (axolotl's), and the orjson they pulled in (PYSEC-2026-4403..4406,
    # no fixed release), stay out of the lock.
    for name in ("lm-eval", "sqlitedict", "gradio", "trackio", "orjson"):
        check(f"{name} is not in uv.lock", name not in names)
    check("axolotl is locked", "axolotl" in names)
    uv = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["uv"]
    for name in ("lm-eval", "gradio", "trackio"):
        check(
            f"{name} is excluded from the resolution",
            name in uv.get("exclude-dependencies", []),
        )
    for module in ("lm_eval", "sqlitedict", "gradio", "trackio", "orjson"):
        check(
            f"{module} is not importable in the training environment",
            importlib.util.find_spec(module) is None,
        )


def main() -> None:
    logging.disable(logging.CRITICAL)
    acceptance_suite()
    guard_suite()
    data_suite()
    integrity_suite()
    installed_suite()
    lock_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} Axolotl config compiler: all checks passed")


if __name__ == "__main__":
    main()
