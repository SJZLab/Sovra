#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0716-P2 -- the final adapter reloaded on CPU over its verified base and asked the serving
probe's fixed question.

Run: `uv run --no-sync python3 tests/tasks/test_ftf_0716_p2.py` (needs the `axolotl` extra: the
child runs the pinned torch / transformers / peft on the FTF-R003 tiny real Llama, with real LoRA
adapters made here by peft). The real-services proof, on an adapter the pinned Axolotl trained and
FTF-0715 packaged, stored and registered, is tests/integration/test_ftf_0716_p2_reload.py.

- P: the probe is the serving probe's (FTF-1003 `LoraEngineProbe`): its prompt, greedy, seed 0,
  16 new tokens; the result's bindings hash exactly those.
- R: `probe_reload` on the real child: an applied adapter changes the model (finite, delta above
  zero), deterministically; a zero adapter is `adapter_not_applied`; a non-finite one too; a
  corrupt one is `reload_failed`; a hung child is `reload_timed_out`; the child sees no GPU and
  runs offline in an environment built from nothing.
- J: the child's report judged field by field (stand-in reports): anything malformed is refused.
- L: `probe_reload_version` locates and verifies both copies (stand-in registry): exactly one
  serving root each, each resolving to its version's digest; a copy changed while the child read
  it is refused after the run.
- B: the base is the adapter's registered parent, a ready local full-weight version whose
  artifact row carries the version's digest; anything else is `base_not_servable`.
- A: one content-free audit event per outcome; a refusal stands when the audit write fails; a
  probe whose audit event is not written is `registry_unavailable`.
- X: `training-job reload-probe` (usage, binding, outcomes, exit codes) and its binding.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import ftf_r003_fixture as fix  # noqa: E402
from sqlalchemy.exc import OperationalError  # noqa: E402
from workers.deploy.adapters.vllm_adapter import lora_loading  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training import adapter_reload_probe as arp  # noqa: E402
from workers.training import artifact_reload_inference as ari  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

from app.artifacts.adapter_package_identity import materialised_location  # noqa: E402
from app.artifacts.artifact_crud import ActorInfo  # noqa: E402
from app.artifacts.local_artifact_resolver import resolve_local_artifact  # noqa: E402

CID = "FTF-0716-P2"
FAILURES: list[str] = []
ACTOR = ActorInfo(actor_type="worker", actor_id="training-worker", request_id="req-0716-p2")
INTERPRETER = sys.executable
ORG = uuid.UUID("0f0f0f0f-0000-4000-8000-000000000001")
PROJECT = uuid.UUID("0f0f0f0f-0000-4000-8000-000000000002")
VERSION = uuid.UUID("0f0f0f0f-0000-4000-8000-000000000003")
BASE_VERSION = uuid.UUID("0f0f0f0f-0000-4000-8000-000000000004")
PACKAGE_ID = "1b2c3d4e-5f60-4718-8293-a4b5c6d7e8f9"
MANIFEST_URI = (
    f"s3://sovra-training/organizations/{ORG}/adapter-packages/{PACKAGE_ID}/manifest.json"
)
BASE_LOCATION = "bases/tiny-llama"


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def expect(label: str, action: Callable[[], object], code: str, reason: str) -> None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = (getattr(exc, "code", type(exc).__name__), getattr(exc, "reason", None))
        check(f"{label}: {code}/{reason} (got {got})", got == (code, reason))
        return
    check(f"{label}: {code}/{reason} (got no refusal)", False)


# -- the world: a tiny real base and real LoRA adapters ---------------------------------------


@functools.cache
def base_files() -> dict[str, bytes]:
    with contextlib.redirect_stderr(io.StringIO()):
        return fix.model_files()


def write_base(directory: Path) -> str:
    """The tiny real Llama at `directory`; its FTF-0304 digest."""
    directory.mkdir(parents=True)
    for name, content in base_files().items():
        (directory / name).write_bytes(content)
    return f"sha256:{resolve_local_artifact(directory.parent, directory.name).manifest_sha256}"


def write_adapter(directory: Path, base: Path, mode: str = "applied") -> None:
    """A real PEFT LoRA adapter on `base` in the package's shape (adapter, tokenizer, template).
    `applied`: random, non-zero weights; `zero`: peft's default init (B = 0: changes nothing);
    `nan`: one weight not a number; `corrupt`: weights that are not safetensors."""
    import torch
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForCausalLM

    torch.manual_seed(7)
    with contextlib.redirect_stderr(io.StringIO()):
        model = AutoModelForCausalLM.from_pretrained(base, local_files_only=True)
    config = LoraConfig(
        r=4,
        lora_alpha=8,
        lora_dropout=0.0,
        target_modules=["q_proj", "v_proj"],
        init_lora_weights=mode == "zero",
    )
    adapted = get_peft_model(model, config)
    if mode == "nan":
        for name, parameter in adapted.named_parameters():
            if "lora_B" in name:
                with torch.no_grad():
                    parameter.fill_(float("nan"))
                break
    directory.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        adapted.save_pretrained(tmp, safe_serialization=True)
        for name in ("adapter_config.json", "adapter_model.safetensors"):
            shutil.copyfile(Path(tmp) / name, directory / name)
    if mode == "corrupt":
        (directory / "adapter_model.safetensors").write_bytes(b"not safetensors")
    for name in ("tokenizer.json", "tokenizer_config.json"):
        (directory / name).write_bytes(base_files()[name])
    template = json.loads(base_files()["tokenizer_config.json"])["chat_template"]
    (directory / "chat_template.jinja").write_text(template, "utf-8")


def digest_of(root: Path, location: str) -> str:
    return f"sha256:{resolve_local_artifact(root, location).manifest_sha256}"


class World:
    """One serving root holding the base copy and the adapter's materialised copy."""

    def __init__(self, mode: str = "applied") -> None:
        self.root = Path(tempfile.mkdtemp(prefix="ftf0716p2-"))
        self.location = str(materialised_location(MANIFEST_URI))
        self.base_digest = write_base(self.root / BASE_LOCATION)
        write_adapter(self.root / self.location, self.root / BASE_LOCATION, mode)
        self.adapter_digest = digest_of(self.root, self.location)

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


# -- P: the probe is the serving probe -------------------------------------------------------


def probe_identity_suite() -> None:
    check(
        "P1 the probe prompt is the FTF-1003 serving probe's",
        arp.PARITY_PROMPT is lora_loading.PARITY_PROMPT,
    )
    check(
        "P2 decoding is the serving probe's: greedy (temperature 0), seed 0, 16 new tokens",
        arp.DECODING is lora_loading.PARITY_DECODING
        and dict(arp.DECODING) == {"temperature": 0, "seed": 0, "max_tokens": 16},
    )
    check(
        "P3 the prompt's sha256 is the prompt's own",
        arp.PROBE_PROMPT_SHA256 == hashlib.sha256(lora_loading.PARITY_PROMPT.encode()).hexdigest(),
    )
    canonical = json.dumps(dict(arp.DECODING), sort_keys=True, separators=(",", ":"))
    check(
        "P4 the decoding sha256 hashes the canonical decoding parameters",
        arp.DECODING_SHA256 == hashlib.sha256(canonical.encode()).hexdigest(),
    )
    check("P5 the profile is CPU PEFT", arp.SERVING_PROFILE == "cpu-peft")


# -- R: the real child -------------------------------------------------------------------------


def independent_answers(
    base: Path, adapter: Path
) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
    """The probe computed here, not by the child: PARITY_PROMPT rendered by the package's chat
    template (its own file), then plain greedy argmax decoding of 16 tokens on the base and on the
    base with the adapter."""
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    with contextlib.redirect_stderr(io.StringIO()):
        tokenizer = AutoTokenizer.from_pretrained(adapter, local_files_only=True)
        rendered = tokenizer.apply_chat_template(
            [{"role": "user", "content": lora_loading.PARITY_PROMPT}],
            chat_template=(adapter / "chat_template.jinja").read_text("utf-8"),
            add_generation_prompt=True,
            tokenize=False,
        )
        prompt = list(tokenizer(rendered, add_special_tokens=False)["input_ids"])
        model = AutoModelForCausalLM.from_pretrained(base, local_files_only=True)
        model.eval()

        def greedy(engine: Any) -> tuple[int, ...]:
            ids = list(prompt)
            with torch.no_grad():
                for _ in range(16):
                    nxt = int(engine(input_ids=torch.tensor([ids])).logits[0, -1].argmax())
                    ids.append(nxt)
                    if nxt == tokenizer.eos_token_id:
                        break
            return tuple(ids[len(prompt) :])

        plain = greedy(model)
        adapted = greedy(PeftModel.from_pretrained(model, adapter, local_files_only=True).eval())
    return tuple(prompt), plain, adapted


def child_report(base: Path, adapter: Path, request: object) -> tuple[int, dict[str, Any]]:
    """The child run directly on a request: (exit code, its last JSON line)."""
    import subprocess

    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp) / "request.json"
        file.write_text(json.dumps(request))
        done = subprocess.run(
            [INTERPRETER, "-I", str(arp.PROBE_CHILD), str(base), str(adapter), str(file)],
            capture_output=True,
            text=True,
            env={**os.environ, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"},
            check=False,
            timeout=600,
        )
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    return done.returncode, json.loads(lines[-1]) if lines else {}


def request_suite() -> None:
    """R5: the child refuses a malformed request before loading anything (exit 2, its reason)."""
    good = {"prompt": "hello", "seed": 0, "max_new_tokens": 16}
    for label, request in (
        ("an empty prompt", {**good, "prompt": ""}),
        ("a prompt that is not text", {**good, "prompt": 3}),
        ("a seed as text", {**good, "seed": "0"}),
        ("a seed as a boolean", {**good, "seed": False}),
        ("no limit", {"prompt": "hello", "seed": 0}),
        ("a zero limit", {**good, "max_new_tokens": 0}),
        ("a limit as a float", {**good, "max_new_tokens": 16.0}),
    ):
        got = child_report(Path("/nonexistent-base"), Path("/nonexistent-adapter"), request)
        check(
            f"R5 {label}: refused, exit 2, nothing loaded ({got})",
            got == (2, {"loaded": False, "reason": "request_invalid"}),
        )


def child_settings_suite() -> None:
    """R6 (FTF-0716-P3, P2 review G17/G20): the child never runs code shipped with the files, and
    never adds special tokens of its own to the rendered prompt."""
    for label, plant in (("the base's config", "model"), ("the package's tokenizer", "tokenizer")):
        world = World()
        marker = Path(tempfile.mkdtemp(prefix="ftf0716p2-marker-")) / "ran"
        try:
            base, adapter = world.root / BASE_LOCATION, world.root / world.location
            ran = f"open({str(marker)!r}, 'w').write('ran')\n"
            if plant == "model":
                config = json.loads((base / "config.json").read_text())
                config["auto_map"] = {"AutoModelForCausalLM": "modeling_planted.Planted"}
                (base / "config.json").write_text(json.dumps(config))
                (base / "modeling_planted.py").write_text(
                    ran + "from transformers import LlamaForCausalLM as Planted\n"
                )
            else:
                config = json.loads((adapter / "tokenizer_config.json").read_text())
                config["auto_map"] = {"AutoTokenizer": ["tokenization_planted.Planted", None]}
                (adapter / "tokenizer_config.json").write_text(json.dumps(config))
                (adapter / "tokenization_planted.py").write_text(
                    ran + "from transformers import PreTrainedTokenizerFast as Planted\n"
                )
            code, report = child_report(
                base, adapter, {"prompt": "hello", "seed": 0, "max_new_tokens": 2}
            )
            check(
                f"R6 code shipped with {label} never runs (remote code refused; the built-in class "
                f"or a refusal instead) ({code}, {report.get('loaded')}, marker {marker.exists()})",
                not marker.exists() and (code == 0) == (report.get("loaded") is True),
            )
        finally:
            world.close()
            shutil.rmtree(marker.parent, ignore_errors=True)
    world = World()
    try:
        base, adapter = world.root / BASE_LOCATION, world.root / world.location
        tokenizer = json.loads((adapter / "tokenizer.json").read_text())
        end = next(a for a in tokenizer["added_tokens"] if a["content"] == "<|im_end|>")
        special = {"SpecialToken": {"id": "<|im_end|>", "type_id": 0}}
        tokenizer["post_processor"] = {
            "type": "TemplateProcessing",
            "single": [special, {"Sequence": {"id": "A", "type_id": 0}}],
            "pair": [
                {"Sequence": {"id": "A", "type_id": 0}},
                {"Sequence": {"id": "B", "type_id": 1}},
            ],
            "special_tokens": {
                "<|im_end|>": {"id": "<|im_end|>", "ids": [end["id"]], "tokens": ["<|im_end|>"]}
            },
        }
        (adapter / "tokenizer.json").write_text(json.dumps(tokenizer))
        first = arp.probe_reload(
            base_directory=base, adapter_directory=adapter, interpreter=INTERPRETER
        )
        prompt, _plain, _adapted = independent_answers(base, adapter)
        check(
            f"R6 a tokenizer that would prepend a token: the child's prompt is the rendered "
            f"template alone ({first.prompt_ids[:3]} vs {prompt[:3]})",
            first.prompt_ids == prompt and first.prompt_ids[0] != end["id"],
        )
    finally:
        world.close()


def real_child_suite() -> None:
    world = World()
    try:
        base, adapter = world.root / BASE_LOCATION, world.root / world.location
        first = arp.probe_reload(
            base_directory=base, adapter_directory=adapter, interpreter=INTERPRETER
        )
        adapted, base_ids = first.adapted_ids, first.base_ids
        delta, tensors = first.max_logit_delta, first.adapter_tensors
        check(
            f"R1 an applied adapter loads over the base and changes the model "
            f"(delta {delta}, {tensors} tensors)",
            delta > 0.0 and tensors == 4,
        )
        check(
            f"R1 each answer is at most 16 new tokens ({len(adapted)}, {len(base_ids)})",
            0 < len(adapted) <= 16 and 0 < len(base_ids) <= 16,
        )
        prompt_ids, greedy_base, greedy_adapted = independent_answers(base, adapter)
        check(
            f"R1 the child's prompt is PARITY_PROMPT rendered with the package's chat template "
            f"({first.prompt_ids} vs {prompt_ids})",
            first.prompt_ids == prompt_ids,
        )
        check(
            f"R1 both answers are the greedy 16-token answers computed outside the child "
            f"({base_ids}/{greedy_base}, {adapted}/{greedy_adapted})",
            base_ids == greedy_base and adapted == greedy_adapted,
        )
        one = child_report(base, adapter, {"prompt": "hello", "seed": 0, "max_new_tokens": 1})
        check(
            f"R1 one new token is a valid limit ({one})",
            one[0] == 0
            and one[1].get("loaded") is True
            and len(one[1].get("adapted_ids", [])) == 1,
        )
        again = arp.probe_reload(
            base_directory=base, adapter_directory=adapter, interpreter=INTERPRETER
        )
        check("R1 the same copies give the same answers and change", again == first)
    finally:
        world.close()
    for mode, code, reason in (
        ("zero", "adapter_not_applied", "adapter_does_not_change_the_model"),
        ("nan", "adapter_not_applied", "adapted_logits_not_finite"),
        ("corrupt", "reload_failed", "adapter_did_not_load_over_the_base"),
    ):
        bad = World(mode)
        try:
            expect(
                f"R2 a {mode} adapter",
                functools.partial(
                    arp.probe_reload,
                    base_directory=bad.root / BASE_LOCATION,
                    adapter_directory=bad.root / bad.location,
                    interpreter=INTERPRETER,
                ),
                code,
                reason,
            )
        finally:
            bad.close()
    hung = World()
    try:
        expect(
            "R3 a child past its time",
            functools.partial(
                arp.probe_reload,
                base_directory=hung.root / BASE_LOCATION,
                adapter_directory=hung.root / hung.location,
                interpreter=INTERPRETER,
                seconds=0.5,
            ),
            "reload_timed_out",
            "reload_probe_exceeded_its_time",
        )
    finally:
        hung.close()


def child_environment_suite() -> None:
    """R4: what the child is given, captured at the launch (no child runs)."""
    seen: dict[str, Any] = {}

    def capture(argv: Any, *, environment: Any, cwd: Path, log_path: Path, seconds: float) -> Any:
        seen.update(argv=list(argv), env=dict(environment), cwd=cwd, seconds=seconds)
        seen["request"] = json.loads(Path(argv[-1]).read_text())
        log_path.write_text("{}\n")
        return 0, 0.0

    saved = sv._run_child
    sv_any: Any = sv
    sv_any._run_child = capture
    try:
        with contextlib.suppress(arp.ReloadProbeError):
            arp.probe_reload(
                base_directory=Path("/b"),
                adapter_directory=Path("/a"),
                interpreter="/py/bin/python",
            )
    finally:
        sv_any._run_child = saved
    env = seen.get("env", {})
    check(
        f"R4 the child is the probe script under -I on the two directories ({seen.get('argv')})",
        seen.get("argv", [])[:5] == ["/py/bin/python", "-I", str(arp.PROBE_CHILD), "/b", "/a"]
        and arp.PROBE_CHILD.name == "reload_probe.py"
        and arp.PROBE_CHILD.is_file(),
    )
    check(
        f"R4 the request is the probe ({seen.get('request')})",
        seen.get("request")
        == {"prompt": lora_loading.PARITY_PROMPT, "seed": 0, "max_new_tokens": 16},
    )
    check(
        "R4 no GPU is visible to the child and it runs offline",
        env.get("CUDA_VISIBLE_DEVICES") == ""
        and env.get("HF_HUB_OFFLINE") == "1"
        and env.get("TRANSFORMERS_OFFLINE") == "1",
    )
    check(
        "R4 nothing of the worker's environment is inherited",
        "SOVRA_DATABASE_URL" not in env and set(env) == set(sv.child_environment(
            Path("/w"), interpreter="/py/bin/python", gpu_indices=(), temporary=Path("/w")
        )),
    )  # fmt: skip
    check(
        f"R4 bounded by the reload time ({seen.get('seconds')})",
        seen.get("seconds") == arp.RELOAD_PROBE_SECONDS == 600,
    )


# -- J: the report judged ----------------------------------------------------------------------

GOOD_REPORT: dict[str, Any] = {
    "loaded": True,
    "adapter_tensors": 4,
    "prompt_ids": [1, 2],
    "base_ids": [3, 4],
    "base_text": "x",
    "adapted_ids": [5, 6],
    "adapted_text": "y",
    "max_logit_delta": 0.25,
}


def judged(report: object, code: int = 0, *, raw: str | None = None) -> Any:
    def run(argv: Any, *, environment: Any, cwd: Path, log_path: Path, seconds: float) -> Any:
        log_path.write_text(raw if raw is not None else "noise\n" + json.dumps(report) + "\n")
        return code, 0.0

    saved = sv._run_child
    sv_any: Any = sv
    sv_any._run_child = run
    try:
        return arp.probe_reload(
            base_directory=Path("/b"), adapter_directory=Path("/a"), interpreter="/py"
        )
    finally:
        sv_any._run_child = saved


def without(key: str) -> dict[str, Any]:
    return {k: v for k, v in GOOD_REPORT.items() if k != key}


def report_suite() -> None:
    check(
        "J0 a well-formed report gives (prompt ids, adapted ids, base ids, delta, tensors)",
        judged(GOOD_REPORT) == arp.ChildAnswers((1, 2), (5, 6), (3, 4), 0.25, 4),
    )
    check(
        "J0 one adapter tensor is enough",
        judged({**GOOD_REPORT, "adapter_tensors": 1}).adapter_tensors == 1,
    )
    failed = ("reload_failed", "adapter_did_not_load_over_the_base")
    invalid = ("reload_failed", "reload_probe_report_invalid")
    for label, report, code, (want, why) in (
        ("a child that exits non-zero", GOOD_REPORT, 1, failed),
        ("loaded false", {**GOOD_REPORT, "loaded": False}, 0, failed),
        ("loaded as text", {**GOOD_REPORT, "loaded": "true"}, 0, failed),
        ("not an object", [GOOD_REPORT], 0, failed),
        ("no adapted ids", without("adapted_ids"), 0, invalid),
        ("no base ids", without("base_ids"), 0, invalid),
        ("a negative id", {**GOOD_REPORT, "adapted_ids": [5, -1]}, 0, invalid),
        ("an id as text", {**GOOD_REPORT, "base_ids": [3, "4"]}, 0, invalid),
        ("an id as a boolean", {**GOOD_REPORT, "adapted_ids": [True]}, 0, invalid),
        ("ids not a list", {**GOOD_REPORT, "base_ids": "34"}, 0, invalid),
        ("no tensors", {**GOOD_REPORT, "adapter_tensors": 0}, 0, invalid),
        ("tensors as a boolean", {**GOOD_REPORT, "adapter_tensors": True}, 0, invalid),
        ("tensors as text", {**GOOD_REPORT, "adapter_tensors": "4"}, 0, invalid),
        ("no prompt ids", without("prompt_ids"), 0, invalid),
        ("empty prompt ids", {**GOOD_REPORT, "prompt_ids": []}, 0, invalid),
        ("a prompt id as text", {**GOOD_REPORT, "prompt_ids": ["1"]}, 0, invalid),
        ("a delta that is an integer", {**GOOD_REPORT, "max_logit_delta": 1}, 0,
         ("adapter_not_applied", "adapted_logits_not_finite")),
        ("no delta", {**GOOD_REPORT, "max_logit_delta": None}, 0,
         ("adapter_not_applied", "adapted_logits_not_finite")),
        ("a zero delta", {**GOOD_REPORT, "max_logit_delta": 0.0}, 0,
         ("adapter_not_applied", "adapter_does_not_change_the_model")),
        ("a negative delta", {**GOOD_REPORT, "max_logit_delta": -0.5}, 0,
         ("adapter_not_applied", "adapter_does_not_change_the_model")),
    ):  # fmt: skip
        expect(f"J1 {label}", functools.partial(judged, report, code), want, why)
    for value in ("Infinity", "NaN", "-Infinity"):
        expect(
            f"J2 a delta of {value} (a logit that is not finite)",
            functools.partial(judged, None, raw='{"loaded": true, "adapter_tensors": 4, '
                              '"prompt_ids": [1], "base_ids": [1], "adapted_ids": [1], '
                              f'"max_logit_delta": {value}}}\n'),
            "adapter_not_applied",
            "adapted_logits_not_finite",
        )  # fmt: skip
    expect(
        "J3 a log with no verdict",
        functools.partial(judged, None, raw="Traceback ...\n"),
        *failed,
    )
    expect(
        "J3 a verdict line that is not JSON",
        functools.partial(judged, None, raw="{broken\n"),
        *failed,
    )

    def stopped(code: str) -> Callable[[], object]:
        def run(argv: Any, *, environment: Any, cwd: Path, log_path: Path, seconds: float) -> Any:
            raise sv._fail(code, "stopped")

        def attempt() -> object:
            saved = sv._run_child
            sv_any: Any = sv
            sv_any._run_child = run
            try:
                return arp.probe_reload(
                    base_directory=Path("/b"), adapter_directory=Path("/a"), interpreter="/py"
                )
            finally:
                sv_any._run_child = saved

        return attempt

    expect(
        "J5 the child past its time",
        stopped("time_limit_exceeded"),
        "reload_timed_out",
        "reload_probe_exceeded_its_time",
    )
    expect(
        "J5 a timeout code in another case is not the timeout",
        stopped(" Time_Limit_Exceeded"),
        "reload_failed",
        "reload_probe_could_not_start",
    )
    expect(
        "J5 a child that could not start (its guard refused) is not a timeout",
        stopped("trainer_guard_unavailable"),
        "reload_failed",
        "reload_probe_could_not_start",
    )
    later = json.dumps({**GOOD_REPORT, "loaded": False})
    expect(
        "J4 the LAST verdict line is the verdict (an earlier good one is not read)",
        functools.partial(judged, None, raw=json.dumps(GOOD_REPORT) + "\n" + later + "\n"),
        *failed,
    )


# -- L / B / A: the version path, with a stand-in registry -----------------------------------


class Registry:
    """Stand-ins for the registry reads and the audit writer (module attributes swapped)."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.audits: list[tuple[str, dict[str, Any]]] = []
        self.reads: list[Any] = []
        self.base_project = PROJECT
        self.audit_fails = False
        self.registered: Callable[..., Any] = lambda *a: (MANIFEST_URI, world.adapter_digest)
        self.adapter = SimpleNamespace(parent_model_version_id=BASE_VERSION)
        self.base = SimpleNamespace(
            id=BASE_VERSION,
            trainable_artifact_id=uuid.uuid4(),
            import_kind="full_weight",
            adapter_only=False,
            weights_digest=world.base_digest,
        )
        self.artifact = SimpleNamespace(
            source_type="local_filesystem",
            source_uri=BASE_LOCATION,
            status="ready",
            weights_digest=world.base_digest,
        )

    @contextlib.contextmanager
    def install(self) -> Iterator[None]:
        @contextlib.contextmanager
        def session(factory: Any, context: Any) -> Iterator[Any]:
            yield object()

        def get_model_version(session: Any, context: Any, project: Any, version: Any) -> Any:
            self.reads.append(version)
            if project != PROJECT:
                # the real read filters by project: another project's version is not found
                raise arp.ModelVersionNotFoundError("not in this project")
            if version == VERSION:
                return self.adapter
            if version == BASE_VERSION and self.base_project == project:
                return self.base
            raise arp.ModelVersionNotFoundError("no such version")

        def write_audit_event(session: Any, **kwargs: Any) -> None:
            if self.audit_fails:
                raise OperationalError("insert", {}, Exception("down"))
            self.audits.append((kwargs["action"], kwargs["details"]))

        swaps = {
            "tenant_scoped_session_for": session,
            "get_model_version": get_model_version,
            "get_artifact": lambda *a: self.artifact,
            "write_audit_event": write_audit_event,
        }
        arp_any: Any = arp
        saved = {name: getattr(arp, name) for name in swaps}
        saved_registered = ari._registered
        ari_any: Any = ari
        for name, value in swaps.items():
            setattr(arp_any, name, value)
        ari_any._registered = lambda *a: self.registered(*a)
        try:
            yield
        finally:
            for name, value in saved.items():
                setattr(arp_any, name, value)
            ari_any._registered = saved_registered


def run_ok(**_: Any) -> Any:
    return arp.ChildAnswers((1, 2), (5, 6), (3, 4), 0.25, 4)


def probe(world: World, roots: tuple[Path, ...] | None = None, run: Any = run_ok) -> Any:
    return arp.probe_reload_version(
        None,
        organization_id=ORG,
        project_id=PROJECT,
        model_version_id=VERSION,
        serving_roots=roots if roots is not None else (world.root,),
        actor=ACTOR,
        interpreter="/py",
        run=run,
    )


def version_suite() -> None:
    world = World()
    other = Path(tempfile.mkdtemp(prefix="ftf0716p2-other-"))
    registry = Registry(world)
    try:
        with registry.install():
            seen: dict[str, Any] = {}

            def run(**kwargs: Any) -> Any:
                seen.update(kwargs)
                return run_ok()

            done = probe(world, run=run)
            check(
                f"L1 the child is given exactly the verified copies ({seen})",
                seen
                == {
                    "base_directory": world.root / BASE_LOCATION,
                    "adapter_directory": world.root / world.location,
                    "interpreter": "/py",
                },
            )
            want = {
                "model_version_id": VERSION,
                "adapter_location": world.location,
                "adapter_weights_digest": world.adapter_digest,
                "base_model_version_id": BASE_VERSION,
                "base_location": BASE_LOCATION,
                "base_weights_digest": world.base_digest,
                "probe_prompt_sha256": arp.PROBE_PROMPT_SHA256,
                "decoding_sha256": arp.DECODING_SHA256,
                "serving_profile": "cpu-peft",
                "simulated": False,
                "prompt_token_ids": (1, 2),
                "answer_token_ids": (5, 6),
                "answer_sha256": hashlib.sha256(b"[5,6]").hexdigest(),
                "base_answer_sha256": hashlib.sha256(b"[3,4]").hexdigest(),
                "max_logit_delta": 0.25,
                "adapter_tensors": 4,
            }
            check(
                f"L1 the probe binds the answer to both versions, digests, prompt, decoding and "
                f"profile, never simulated ({done})",
                {k: getattr(done, k) for k in want} == want,
            )
            check(
                f"A1 one content-free success audit event ({registry.audits})",
                registry.audits
                == [
                    (
                        "adapter_reload.probe",
                        {
                            "project_id": str(PROJECT),
                            "adapter_weights_digest": world.adapter_digest,
                            "base_model_version_id": str(BASE_VERSION),
                            "base_weights_digest": world.base_digest,
                            "probe_prompt_sha256": arp.PROBE_PROMPT_SHA256,
                            "decoding_sha256": arp.DECODING_SHA256,
                            "serving_profile": "cpu-peft",
                            "simulated": False,
                            "answer_sha256": want["answer_sha256"],
                            "base_answer_sha256": want["base_answer_sha256"],
                        },
                    )
                ],
            )
            locate_suite(world, other, registry)
            base_suite(world, registry)
            audit_suite(world, registry)
    finally:
        world.close()
        shutil.rmtree(other, ignore_errors=True)


def refused(
    label: str, world: World, registry: Registry, code: str, reason: str, **kwargs: Any
) -> None:
    registry.audits.clear()
    expect(label, functools.partial(probe, world, **kwargs), code, reason)
    check(
        f"{label}: one failure audit event with its code ({registry.audits})",
        registry.audits
        == [
            (
                "adapter_reload.probe_failed",
                {"project_id": str(PROJECT), "failure_code": code, "serving_profile": "cpu-peft"},
            )
        ],
    )


def refusal_of(action: Callable[[], object]) -> tuple[object, object]:
    try:
        action()
    except arp.ReloadProbeError as exc:
        return exc.code, exc.reason
    return ("no refusal", None)


def _never(**_: Any) -> Any:
    raise AssertionError("the child must not run")


def locate_suite(world: World, other: Path, registry: Registry) -> None:
    refused(
        "L2 no copy under any serving root",
        world,
        registry,
        "materialised_copy_missing",
        "no_copy_under_a_serving_root",
        roots=(other,),
        run=_never,
    )
    shutil.copytree(world.root / world.location, other / world.location)
    shutil.copytree(world.root / BASE_LOCATION, other / BASE_LOCATION)
    refused(
        "L3 the adapter's copy under two serving roots",
        world,
        registry,
        "materialised_copy_ambiguous",
        "copy_under_more_than_one_root",
        roots=(world.root, other),
        run=_never,
    )
    shutil.rmtree(other / world.location)
    refused(
        "L4 the base's copy under two serving roots",
        world,
        registry,
        "base_not_servable",
        "base_copy_not_verified_under_one_root",
        roots=(world.root, other),
        run=_never,
    )
    shutil.rmtree(other / BASE_LOCATION)
    (other / world.location).parent.mkdir(parents=True, exist_ok=True)
    (other / world.location).symlink_to(world.root / world.location)
    refused(
        "L5 a symlink at the location under another root counts as a copy there",
        world,
        registry,
        "materialised_copy_ambiguous",
        "copy_under_more_than_one_root",
        roots=(world.root, other),
        run=_never,
    )
    (other / world.location).unlink()
    adapter_file = world.root / world.location / "adapter_config.json"
    kept = adapter_file.read_bytes()
    adapter_file.write_bytes(kept + b" ")
    refused(
        "L6 an adapter copy that no longer resolves to the version's digest",
        world,
        registry,
        "package_verify_failed",
        "copy_does_not_resolve_to_the_digest",
        run=_never,
    )
    adapter_file.write_bytes(kept)
    base_file = world.root / BASE_LOCATION / "config.json"
    kept_base = base_file.read_bytes()
    base_file.write_bytes(kept_base + b" ")
    refused(
        "L7 a base copy that no longer resolves to the base version's digest",
        world,
        registry,
        "base_not_servable",
        "base_copy_not_verified_under_one_root",
        run=_never,
    )
    base_file.write_bytes(kept_base)

    def tamper(path: Path) -> Callable[..., Any]:
        def run(**_: Any) -> Any:
            path.write_bytes(path.read_bytes() + b" ")
            return run_ok()

        return run

    refused(
        "L8 an adapter file changed while the child read it",
        world,
        registry,
        "package_verify_failed",
        "copy_changed_during_the_reload",
        run=tamper(adapter_file),
    )
    adapter_file.write_bytes(kept)
    refused(
        "L9 a base file changed while the child read it",
        world,
        registry,
        "base_not_servable",
        "base_changed_during_the_reload",
        run=tamper(base_file),
    )
    base_file.write_bytes(kept_base)

    def child_refuses(**_: Any) -> Any:
        raise arp.ReloadProbeError("adapter_not_applied", "adapter_does_not_change_the_model")

    refused(
        "L10 the child's refusal is the probe's",
        world,
        registry,
        "adapter_not_applied",
        "adapter_does_not_change_the_model",
        run=child_refuses,
    )
    registry.registered = lambda *a: (_ for _ in ()).throw(
        ari.MaterialiseError("not_a_factory_adapter", "no_factory_adapter_package_version")
    )
    refused(
        "L11 not a factory adapter package (the P1 registry read)",
        world,
        registry,
        "not_a_factory_adapter",
        "no_factory_adapter_package_version",
        run=_never,
    )
    registry.registered = lambda *a: (_ for _ in ()).throw(
        ari.MaterialiseError("package_verify_failed", "artifact_row_differs_from_the_version")
    )
    refused(
        "L12 an artifact row re-digested away from the version",
        world,
        registry,
        "package_verify_failed",
        "artifact_row_differs_from_the_version",
        run=_never,
    )
    registry.registered = lambda *a: (_ for _ in ()).throw(
        OperationalError("select", {}, Exception("down"))
    )
    refused(
        "L13 the registry is down",
        world,
        registry,
        "registry_unavailable",
        "registry_read_failed",
        run=_never,
    )
    registry.registered = lambda *a: ("s3://sovra-training/elsewhere/manifest.json", "x")
    refused(
        "L14 a source with no materialised location",
        world,
        registry,
        "not_a_factory_adapter",
        "no_factory_adapter_package_version",
        run=_never,
    )
    registry.registered = lambda *a: (MANIFEST_URI, world.adapter_digest)
    for label, roots in (("no serving roots", ()), ("a relative serving root", (Path("srv"),))):
        refused(f"L15 {label}", world, registry, "serving_root_invalid",
                "serving_roots_must_be_absolute", roots=roots, run=_never)  # fmt: skip
    escape = Path(tempfile.mkdtemp(prefix="ftf0716p2-escape-"))
    try:
        # the base's own level is a symlink to a directory outside the root holding a copy
        shutil.move(world.root / "bases", escape / "bases")
        (world.root / "bases").symlink_to(escape / "bases")
        got = refusal_of(functools.partial(probe, world, run=_never))
        check(
            f"L16 a base copy reached through a symlinked level outside the root is refused, "
            f"the child never runs ({got})",
            got[0] == "base_not_servable",
        )
    finally:
        (world.root / "bases").unlink(missing_ok=True)
        if (escape / "bases").exists():
            shutil.move(escape / "bases", world.root / "bases")
        shutil.rmtree(escape, ignore_errors=True)
    check("L17 restored, the probe passes", probe(world) is not None)
    # a symlink swapped in between the verification and the launch: the real directory is checked
    # last, and nothing is handed to the child
    real = arp._real_directory
    arp_any: Any = arp
    for which, code, reason in (
        (world.location, "package_verify_failed", "copy_is_not_a_directory_in_its_root"),
        (BASE_LOCATION, "base_not_servable", "base_is_not_a_directory_in_its_root"),
    ):
        arp_any._real_directory = lambda root, location, w=which: (
            None if location == w else real(root, location)
        )
        try:
            refused(f"L19 {reason}", world, registry, code, reason, run=_never)
        finally:
            arp_any._real_directory = real
    # the serving root reached through a symlink: the child is handed the real directories
    link = Path(tempfile.mkdtemp(prefix="ftf0716p2-link-")) / "root"
    link.symlink_to(world.root)
    try:
        seen: dict[str, Any] = {}

        def run(**kwargs: Any) -> Any:
            seen.update(kwargs)
            return run_ok()

        probe(world, roots=(link,), run=run)
        check(
            f"L20 the child gets each copy's resolved real directory, not the linked path ({seen})",
            seen.get("base_directory") == (world.root / BASE_LOCATION).resolve()
            and seen.get("adapter_directory") == (world.root / world.location).resolve()
            and not str(seen.get("base_directory")).startswith(str(link)),
        )
    finally:
        shutil.rmtree(link.parent, ignore_errors=True)
    # what the child is handed: each copy resolved once to its real directory, inside its root (a
    # symlink swapped in after the verification, before the launch, is refused here)
    outside = Path(tempfile.mkdtemp(prefix="ftf0716p2-outside-"))
    try:
        (outside / "m").mkdir()
        (world.root / "swapped").symlink_to(outside)
        (world.root / "inner").symlink_to(world.root / BASE_LOCATION)
        check(
            "L18 a copy is handed over as its real directory inside the root",
            arp._real_directory(world.root, BASE_LOCATION) == (world.root / BASE_LOCATION).resolve()
            and arp._real_directory(world.root, "inner") == (world.root / BASE_LOCATION).resolve(),
        )
        check(
            "L18 a location whose real directory is outside the root is never handed over",
            arp._real_directory(world.root, "swapped/m") is None
            and arp._real_directory(world.root, "absent") is None
            and arp._real_directory(world.root, f"{BASE_LOCATION}/config.json") is None,
        )
    finally:
        for name in ("swapped", "inner"):
            (world.root / name).unlink(missing_ok=True)
        shutil.rmtree(outside, ignore_errors=True)


def base_suite(world: World, registry: Registry) -> None:
    good_base, good_artifact = dict(vars(registry.base)), dict(vars(registry.artifact))
    not_local = ("base_not_servable", "base_is_not_a_local_full_weight_version")
    for label, base_over, artifact_over, why in (
        ("an adapter version as the base", {"import_kind": "adapter"}, {}, not_local),
        ("a base kind in another case", {"import_kind": "Full_Weight"}, {}, not_local),
        ("a base source type in another case", {}, {"source_type": " Local_Filesystem"},
         not_local),
        ("a base status in another case", {}, {"status": "Ready "}, not_local),
        ("an adapter-only base", {"adapter_only": True}, {}, not_local),
        ("a base with no digest", {"weights_digest": None}, {}, not_local),
        ("a base with no artifact", {"trainable_artifact_id": None}, {}, not_local),
        ("a private_s3 base artifact", {}, {"source_type": "private_s3"}, not_local),
        ("a huggingface base artifact", {}, {"source_type": "huggingface"}, not_local),
        ("a base artifact not ready", {}, {"status": "registered"}, not_local),
        ("a base artifact row re-digested", {}, {"weights_digest": "sha256:" + "b" * 64},
         ("base_not_servable", "base_artifact_row_differs_from_the_version")),
        ("a base artifact row with no digest", {}, {"weights_digest": None},
         ("base_not_servable", "base_artifact_row_differs_from_the_version")),
    ):  # fmt: skip
        registry.base = SimpleNamespace(**{**good_base, **base_over})
        registry.artifact = SimpleNamespace(**{**good_artifact, **artifact_over})
        refused(f"B1 {label}", world, registry, *why, run=_never)
    registry.base = SimpleNamespace(**good_base)
    registry.artifact = SimpleNamespace(**good_artifact)
    registry.adapter = SimpleNamespace(parent_model_version_id=None)
    registry.reads.clear()
    refused("B2 an adapter with no parent", world, registry, *not_local, run=_never)
    check(
        f"B2 ...refused without reading any base version ({registry.reads})",
        registry.reads == [VERSION],
    )
    registry.adapter = SimpleNamespace(parent_model_version_id=uuid.uuid4())
    refused("B3 a parent the tenant cannot read", world, registry, *not_local, run=_never)
    registry.adapter = SimpleNamespace(parent_model_version_id=BASE_VERSION)
    registry.base_project = uuid.uuid4()
    refused("B3 a parent in another project of the organization", world, registry, *not_local,
            run=_never)  # fmt: skip
    registry.base_project = PROJECT

    def no_artifact(*a: Any) -> Any:
        raise arp.ArtifactNotFoundError("gone")

    arp_any: Any = arp
    saved = arp.get_artifact
    arp_any.get_artifact = no_artifact
    try:
        refused("B4 a base artifact the tenant cannot read", world, registry, *not_local,
                run=_never)  # fmt: skip
    finally:
        arp_any.get_artifact = saved
    check("B5 the good base is still accepted after the cases", probe(world) is not None)


def audit_suite(world: World, registry: Registry) -> None:
    registry.audit_fails = True
    try:
        expect(
            "A2 a probe whose audit event is not written",
            functools.partial(probe, world),
            "registry_unavailable",
            "audit_event_not_written",
        )

        def child_refuses(**_: Any) -> Any:
            raise arp.ReloadProbeError("reload_failed", "adapter_did_not_load_over_the_base")

        expect(
            "A3 a refusal stands when its audit event cannot be written",
            functools.partial(probe, world, run=child_refuses),
            "reload_failed",
            "adapter_did_not_load_over_the_base",
        )
    finally:
        registry.audit_fails = False


# -- X: the worker command -----------------------------------------------------------------------


def run_cli(argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(argv, env=env)
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue(), err.getvalue()


def command_suite() -> None:
    args = [
        "training-job",
        "reload-probe",
        "--organization-id",
        str(ORG),
        "--project-id",
        str(PROJECT),
        "--model-version-id",
        str(VERSION),
    ]
    env = {"SOVRA_SERVING_APPROVED_ROOTS": "/srv/a:/srv/b"}
    calls: list[dict[str, Any]] = []
    bindings: list[Any] = []
    outcome: list[Any] = []

    def fake_probe(factory: Any, **kwargs: Any) -> Any:
        calls.append({"factory": factory, **kwargs})
        if outcome:
            raise outcome[0]
        return SimpleNamespace(
            serving_profile="cpu-peft",
            simulated=False,
            adapter_weights_digest="sha256:ad",
            base_model_version_id=BASE_VERSION,
            base_weights_digest="sha256:ba",
            probe_prompt_sha256="pp",
            decoding_sha256="dd",
            answer_sha256="aa",
            base_answer_sha256="bb",
            max_logit_delta=0.5,
        )

    cli_any: Any = cli
    arp_any: Any = arp
    saved = (cli.RELOAD_BINDING, cli.TRAINING_INTERPRETER, arp.probe_reload_version)
    factory = object()

    def binding(e: Any) -> Any:
        bindings.append(dict(e))
        return factory

    cli_any.RELOAD_BINDING = binding
    cli_any.TRAINING_INTERPRETER = lambda: "/pinned/python"
    arp_any.probe_reload_version = fake_probe
    try:
        code, out, _ = run_cli(args, env)
        result = json.loads(out)
        check(
            f"X1 RELOADED, exit 0, with the bindings and no answer text ({code}, {result})",
            code == cli.EXIT_SUPPORTED
            and result
            == {
                "status": "RELOADED",
                "serving_profile": "cpu-peft",
                "simulated": False,
                "adapter_weights_digest": "sha256:ad",
                "base_model_version_id": str(BASE_VERSION),
                "base_weights_digest": "sha256:ba",
                "probe_prompt_sha256": "pp",
                "decoding_sha256": "dd",
                "answer_sha256": "aa",
                "base_answer_sha256": "bb",
                "max_logit_delta": 0.5,
            },
        )
        call = calls[-1]
        check(
            f"X1 the probe gets the tenant, the version, the serving roots, the worker actor and "
            f"the trainer's interpreter ({call})",
            call["factory"] is factory
            and bindings[-1] == env
            and (call["organization_id"], call["project_id"], call["model_version_id"])
            == (ORG, PROJECT, VERSION)
            and call["serving_roots"] == (Path("/srv/a"), Path("/srv/b"))
            and call["interpreter"] == "/pinned/python"
            and call["actor"].actor_type == "worker"
            and call["actor"].actor_id == "training-worker"
            and call["actor"].request_id.startswith("reload-probe-"),
        )
        outcome.append(
            arp.ReloadProbeError("adapter_not_applied", "adapter_does_not_change_the_model")
        )
        code, out, _ = run_cli(args, env)
        check(
            f"X2 a refusal is REFUSED with its code, exit 3 ({code}, {out})",
            code == cli.EXIT_BLOCKED
            and json.loads(out)
            == {
                "status": "REFUSED",
                "code": "adapter_not_applied",
                "reason": "adapter_does_not_change_the_model",
            },
        )
        outcome.clear()
        calls.clear()
        for label, bad_env, bad_args in (
            ("no serving roots", {}, args),
            ("a relative serving root", {"SOVRA_SERVING_APPROVED_ROOTS": "srv/a"}, args),
            ("a version id that is not a uuid", env, [*args[:-1], "v1"]),
            ("an organization id in braces", env, [*args[:3], "{" + str(ORG) + "}", *args[4:]]),
        ):
            code, out, err = run_cli(bad_args, bad_env)
            check(
                f"X3 {label}: a usage error, nothing probed ({code}, {err[-120:]})",
                code == cli.EXIT_USAGE and calls == [],
            )
        cli_any.RELOAD_BINDING = lambda e: "database_not_configured"
        code, out, _ = run_cli(args, env)
        check(
            f"X4 no registry: BLOCKED, exit 3, nothing probed ({code}, {out})",
            code == cli.EXIT_BLOCKED
            and json.loads(out)
            == {
                "status": "BLOCKED",
                "code": "registry_unconfigured",
                "reason": "database_not_configured",
            }
            and calls == [],
        )
    finally:
        cli_any.RELOAD_BINDING, cli_any.TRAINING_INTERPRETER, arp_any.probe_reload_version = saved
    check(
        "X5 the command's binding and interpreter are the live ones",
        cli.RELOAD_BINDING is cli._reload_binding and cli.TRAINING_INTERPRETER() == sys.executable,
    )


def binding_suite() -> None:
    """`training-job reload-probe`'s binding: the app-role engine from the configured URL (blanks
    trimmed), the tenant pool guard installed; a blank URL is `database_not_configured`."""
    import packages.security.boundary_database as bd

    import app.auth.tenant_isolation_query_guards as guards

    urls: list[str] = []
    guarded: list[Any] = []
    saved = (bd.create_platform_engine, guards.install_tenant_pool_reset_guard)
    bd_any: Any = bd
    guards_any: Any = guards

    def engine(url: str) -> Any:
        urls.append(url)
        return SimpleNamespace(url=url)

    bd_any.create_platform_engine = engine
    guards_any.install_tenant_pool_reset_guard = guarded.append
    try:
        bound = cli._reload_binding(
            {"SOVRA_DATABASE_URL": "  postgresql+psycopg://sovra_app@db:5432/sovra \n"}
        )
        missing = cli._reload_binding({"SOVRA_DATABASE_URL": "   "})
        absent = cli._reload_binding({})
    finally:
        bd_any.create_platform_engine, guards_any.install_tenant_pool_reset_guard = saved
    check(
        f"B6 one engine on the trimmed URL, guarded, bound to the session factory ({urls})",
        urls == ["postgresql+psycopg://sovra_app@db:5432/sovra"]
        and len(guarded) == 1
        and getattr(bound, "kw", {}).get("bind") is guarded[0],
    )
    check(
        f"B7 a blank or absent URL is database_not_configured, no engine ({missing}, {absent})",
        missing == absent == "database_not_configured" and len(urls) == 1,
    )


def from_environment_suite() -> None:
    """FTF-0716-P1-F1 (P1 certification advisory E3): a serving store built by `from_environment`
    (the live `deploy serving` path) carries the approved roots to the adapter gate."""
    from workers.deploy import serving_store_binding as ssb

    from app.serving.serving_deployment_store import ServingDeploymentError

    seen: list[Any] = []

    @contextlib.contextmanager
    def session(factory: Any, context: Any) -> Iterator[Any]:
        yield object()

    def gate(*args: Any, approved_roots: Any = None) -> Any:
        seen.append(approved_roots)
        raise ServingDeploymentError("adapter_not_approved")

    names = ("create_platform_engine", "install_tenant_pool_reset_guard",
             "tenant_scoped_session_for", "approve_adapter_for_serving")  # fmt: skip
    ssb_any: Any = ssb
    saved = {name: getattr(ssb, name) for name in names}
    ssb_any.create_platform_engine = lambda url: SimpleNamespace(url=url)
    ssb_any.install_tenant_pool_reset_guard = lambda engine: None
    ssb_any.tenant_scoped_session_for = session
    ssb_any.approve_adapter_for_serving = gate
    roots = (Path("/srv/serving-a"), Path("/srv/serving-b"))
    try:
        store = ssb.SqlServingStore.from_environment(
            {ssb.DATABASE_URL_ENV: "postgresql+psycopg://sovra_app@db:5432/sovra"},
            ORG,
            request_id="req-f1",
            approved_roots=roots,
        )
        with contextlib.suppress(ServingDeploymentError):
            store.approve_adapter(PROJECT, VERSION)
        bare = ssb.SqlServingStore.from_environment(
            {ssb.DATABASE_URL_ENV: "postgresql+psycopg://sovra_app@db:5432/sovra"},
            ORG,
            request_id="req-f1b",
        )
        with contextlib.suppress(ServingDeploymentError):
            bare.approve_adapter(PROJECT, VERSION)
    finally:
        for name, value in saved.items():
            setattr(ssb_any, name, value)
    check(
        f"F1 an approval through a from_environment store reaches the gate with its roots; one "
        f"built without roots passes none ({seen})",
        seen == [roots, ()],
    )


def main() -> None:
    probe_identity_suite()
    report_suite()
    request_suite()
    child_environment_suite()
    version_suite()
    command_suite()
    binding_suite()
    from_environment_suite()
    real_child_suite()
    child_settings_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
