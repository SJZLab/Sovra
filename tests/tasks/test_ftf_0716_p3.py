#!/usr/bin/env python3
"""FTF-0716-P3 -- the factory adapter served on the simulated GPU with the tool protocol.

Run: `uv run --no-sync python3 tests/tasks/test_ftf_0716_p3.py`. The live path (a real trained
adapter, packaged, registered, materialised and served by `python -m workers.deploy serving start`
on the simulated GPU host) is tests/integration/test_ftf_0716_p3_serving.py.

- T: readiness (`ToolCallReadinessProbe`): the tool-call round trip runs on the served model AND on
  every adapter route; a deployment is never ready while any route fails it (that route's code),
  a failed round trip is retried, a passed one is not repeated.
- W: `readiness_probe` hands the adapter routes to the tool probe exactly when a parser is
  compiled in with adapters.
- S: the stand-in's adapter-only tool modes (tests/tasks/ftf_1003_stand_in_engine.py) against the
  real check: the base route passes while an adapter route answers as text or truncated.
- B: an adapter directory may carry `tokenizer.json` / `tokenizer_config.json` only when each is
  sha256-identical to the served base's own verified file (ruled 2026-12-18; a factory package
  carries the base's tokenizer); a changed byte, a base without the file, a link, or any other
  unlisted file stays refused with the existing codes.
- R: a reference answer only for a comparison on exactly its own serving profile
  (`reference_for_profile`, FTF-1004-F1's rule); simulated evidence never qualifies.

The engine is the FTF-1003 STAND-IN (as in FTF-1004-P2 and FTF-1006-P2): it stands in for routing
and the tool protocol only, and applies no weights. Real vLLM serving of the factory adapter and the
tool protocol on a real tool-capable model are owed on real hardware (docs/certifications/
gpu-owed.md).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.deploy.adapters.vllm_adapter import lora_loading  # noqa: E402
from workers.deploy.adapters.vllm_adapter import (  # noqa: E402
    tool_call_compatibility_validation as tcv,
)
from workers.deploy.adapters.vllm_adapter import vllm_serving_controller as vsc  # noqa: E402
from workers.training import adapter_reload_probe as arp  # noqa: E402

CID = "FTF-0716-P3"
FAILURES: list[str] = []
STAND_IN = ROOT / "tests" / "tasks" / "ftf_1003_stand_in_engine.py"
KEY = "sk-stand-in-p3"


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def expect(label: str, action: Any, code: str, reason: str) -> None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = (getattr(exc, "code", type(exc).__name__), getattr(exc, "reason", None))
        check(f"{label}: {code}/{reason} (got {got})", got == (code, reason))
        return
    check(f"{label}: {code}/{reason} (got no refusal)", False)


# -- T: the tool round trip on every route -------------------------------------------------------


class Inner:
    def __init__(self, ready: bool = True) -> None:
        self.ready = ready
        self.calls = 0

    def probe(self, endpoint: str, served: str, key: str, engine: str | None = None) -> Any:
        self.calls += 1
        return vsc.ProbeResult(self.ready, "ok" if self.ready else "engine_not_ready")


class Check:
    """A stand-in check: the routes it was asked about, and the outcome per route."""

    def __init__(self, failing: dict[str, str] | None = None) -> None:
        self.failing = dict(failing or {})
        self.asked: list[tuple[str, str, str, int]] = []

    def check_serving(
        self, *, serving_endpoint: str, served_model_name: str, serving_api_key: str,
        max_tokens: int,
    ) -> Any:  # fmt: skip
        self.asked.append((serving_endpoint, served_model_name, serving_api_key, max_tokens))
        code = self.failing.get(served_model_name)
        return tcv.TargetReport("serving", code is None, code or "compatible")


def tool_probe_suite() -> None:
    check_ = Check()
    probe = tcv.ToolCallReadinessProbe(Inner(), 512, check_, routes=("tone", "factory"))  # type: ignore[arg-type]
    result = probe.probe("127.0.0.1:9", "base-model", KEY)
    check(
        f"T1 ready only after the round trip on the base and on each adapter route, in order "
        f"({result}, {check_.asked})",
        result.ready
        and check_.asked
        == [
            ("127.0.0.1:9", "base-model", KEY, 512),
            ("127.0.0.1:9", "tone", KEY, 512),
            ("127.0.0.1:9", "factory", KEY, 512),
        ],
    )
    again = probe.probe("127.0.0.1:9", "base-model", KEY)
    check("T1 a passed round trip is not repeated", again.ready and len(check_.asked) == 3)
    failing = Check({"factory": "tool_call_in_text"})
    probe = tcv.ToolCallReadinessProbe(Inner(), 512, failing, routes=("tone", "factory"))  # type: ignore[arg-type]
    result = probe.probe("127.0.0.1:9", "base-model", KEY)
    check(
        f"T2 an adapter route that answers the call as text keeps the deployment not ready, with "
        f"that route's code ({result})",
        not result.ready and result.code == "tool_call_in_text",
    )
    failing.failing.clear()
    retried = probe.probe("127.0.0.1:9", "base-model", KEY)
    check(
        f"T2 the failed round trip is retried and passes once every route does ({retried})",
        retried.ready and [name for _e, name, _k, _m in failing.asked].count("factory") == 2,
    )
    first = Check({"tone": "tool_call_truncated", "factory": "tool_call_in_text"})
    probe = tcv.ToolCallReadinessProbe(Inner(), 512, first, routes=("tone", "factory"))  # type: ignore[arg-type]
    result = probe.probe("127.0.0.1:9", "base-model", KEY)
    check(
        f"T3 the first failing route's code is the probe's, and later routes are not asked "
        f"({result}, {first.asked})",
        result.code == "tool_call_truncated"
        and [name for _e, name, _k, _m in first.asked] == ["base-model", "tone"],
    )
    base_fails = Check({"base-model": "tool_call_missing"})
    probe = tcv.ToolCallReadinessProbe(Inner(), 512, base_fails, routes=("tone",))  # type: ignore[arg-type]
    result = probe.probe("127.0.0.1:9", "base-model", KEY)
    check(
        f"T3 a base that fails is not ready and no adapter route is asked ({result})",
        not result.ready and [name for _e, name, _k, _m in base_fails.asked] == ["base-model"],
    )
    not_ready = Check()
    probe = tcv.ToolCallReadinessProbe(Inner(ready=False), 512, not_ready, routes=("tone",))  # type: ignore[arg-type]
    result = probe.probe("127.0.0.1:9", "base-model", KEY)
    check(
        "T4 nothing is asked while the deployment's own probe is not ready",
        not result.ready and not_ready.asked == [],
    )
    plain = Check()
    probe = tcv.ToolCallReadinessProbe(Inner(), 512, plain)  # type: ignore[arg-type]
    probe.probe("127.0.0.1:9", "base-model", KEY)
    check(
        "T5 with no adapter routes only the served model is asked (FTF-1006-P2 unchanged)",
        [name for _e, name, _k, _m in plain.asked] == ["base-model"],
    )


# -- W: the wiring ---------------------------------------------------------------------------------


def _with(compiled: Any, **over: Any) -> Any:
    return SimpleNamespace(**{**vars(compiled), **over})


def wiring_suite() -> None:
    base = Inner()
    compiled: Any = SimpleNamespace(
        adapter_digests={"tone": "sha256:" + "1" * 64, "factory": "sha256:" + "2" * 64},
        tool_call_parser="hermes",
        front_limits={"max_output_tokens": 384},
    )
    adapters: list[tuple[str, tuple[str, ...]]] = []

    def adapter_probe(served: str, names: Any) -> Any:
        adapters.append((served, tuple(names)))
        return Inner()

    probe = vsc.readiness_probe("base-model", compiled, base, adapter_probe)
    check(
        f"W1 adapters with a parser: the tool probe asks every adapter route ({vars(probe)})",
        isinstance(probe, tcv.ToolCallReadinessProbe)
        and probe._routes == ("tone", "factory")
        and probe._max_tokens == 384
        and adapters == [("base-model", ("tone", "factory"))],
    )
    no_parser = vsc.readiness_probe(
        "base-model", _with(compiled, tool_call_parser=None), base,
        adapter_probe,
    )  # fmt: skip
    check(
        "W2 no parser: no tool probe at all",
        not isinstance(no_parser, tcv.ToolCallReadinessProbe),
    )
    alone = vsc.readiness_probe(
        "base-model", _with(compiled, adapter_digests={}), base,
        adapter_probe,
    )  # fmt: skip
    check(
        "W3 a parser with no adapters: the tool probe asks the served model only",
        isinstance(alone, tcv.ToolCallReadinessProbe)
        and alone._routes == ()
        and alone._inner is base,
    )


# -- S: the stand-in's adapter-only tool modes against the real check ----------------------------


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def stand_in(mode: str, adapter: Path) -> tuple[subprocess.Popen[bytes], int, Path]:
    port = free_port()
    work = Path(tempfile.mkdtemp(prefix="ftf0716p3-engine-"))
    argv = [
        sys.executable, str(STAND_IN), mode, "--host", "127.0.0.1", "--port", str(port),
        "--served-model-name", "base-model", "--enable-auto-tool-choice",
        "--tool-call-parser", "hermes", "--lora-modules", f"factory={adapter}",
    ]  # fmt: skip
    process = subprocess.Popen(  # noqa: S603
        argv, cwd=work, env={**os.environ, "VLLM_API_KEY": KEY},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1):  # noqa: S310
                break
        except OSError:
            time.sleep(0.1)
    return process, port, work


def stand_in_suite() -> None:
    adapter = Path(tempfile.mkdtemp(prefix="ftf0716p3-adapter-"))
    for name in ("adapter_config.json", "adapter_model.safetensors"):
        (adapter / name).write_text(json.dumps({"file": name}))
    check_ = tcv.ToolCallCompatibility()
    for mode, base_code, adapter_code in (
        ("serve", "compatible", "compatible"),
        ("adapter_tool_text_auto", "compatible", "tool_call_in_text"),
        ("adapter_tool_truncated", "compatible", "tool_call_truncated"),
    ):
        process, port, work = stand_in(mode, adapter)
        try:
            reports = {
                route: check_.check_serving(
                    serving_endpoint=f"127.0.0.1:{port}",
                    served_model_name=route,
                    serving_api_key=KEY,
                    max_tokens=512,
                ).code
                for route in ("base-model", "factory")
            }
        finally:
            process.terminate()
            process.wait(10)
        check(
            f"S1 stand-in mode {mode}: the base route {base_code}, the adapter route "
            f"{adapter_code} ({reports})",
            reports == {"base-model": base_code, "factory": adapter_code},
        )
        del work


# -- R: a reference only on its own profile ------------------------------------------------------

REFERENCE = arp.ReloadProbe(
    model_version_id=uuid.UUID("0f0f0f0f-0000-4000-8000-000000000003"),
    adapter_location="adapter-packages/o/p",
    adapter_weights_digest="sha256:" + "a" * 64,
    base_model_version_id=uuid.UUID("0f0f0f0f-0000-4000-8000-000000000004"),
    base_location="bases/b",
    base_weights_digest="sha256:" + "b" * 64,
    probe_prompt_sha256=arp.PROBE_PROMPT_SHA256,
    decoding_sha256=arp.DECODING_SHA256,
    serving_profile="cpu-peft",
    simulated=False,
    prompt_token_ids=(1, 2),
    answer_token_ids=(5, 6),
    answer_sha256="c" * 64,
    base_answer_sha256="d" * 64,
    max_logit_delta=0.25,
    adapter_tensors=4,
)


def reference_suite() -> None:
    check(
        "R1 the reference is handed out for a comparison on exactly its own profile",
        arp.reference_for_profile(REFERENCE, serving_profile="cpu-peft", simulated=False)
        is REFERENCE,
    )
    differs = ("reference_profile_differs", "reference_is_another_serving_profile")
    for label, profile in (
        ("vLLM on a GPU", "vllm-0.34.0:nvidia-l4"),
        ("vLLM on the simulated GPU", "vllm-0.34.0:simulated"),
        ("the profile in another case", "CPU-PEFT"),
        ("the profile with a blank", "cpu-peft "),
        ("no profile", ""),
        ("a profile that is not text", None),
    ):
        expect(
            f"R2 a served answer from {label}",
            lambda p=profile: arp.reference_for_profile(
                REFERENCE, serving_profile=p, simulated=False
            ),
            *differs,
        )
    expect(
        "R2 a reference recorded under another spelling of the served profile",
        lambda: arp.reference_for_profile(
            replace(REFERENCE, serving_profile=" CPU-PEFT"), serving_profile="cpu-peft",
            simulated=False,
        ),
        *differs,
    )  # fmt: skip
    expect(
        "R3 a simulated reference never qualifies, even on its own profile",
        lambda: arp.reference_for_profile(
            replace(REFERENCE, simulated=True), serving_profile="cpu-peft", simulated=False
        ),
        "reference_simulated",
        "a_simulated_reference_never_qualifies",
    )
    expect(
        "R3 a simulated served answer never qualifies, even on the reference's profile",
        lambda: arp.reference_for_profile(REFERENCE, serving_profile="cpu-peft", simulated=True),
        "served_answer_simulated",
        "a_simulated_answer_never_qualifies",
    )
    for label, flag in (("a truthy flag that is not False", 0), ("an unset flag", None)):
        expect(
            f"R4 {label} for the served answer is not 'not simulated'",
            lambda f=flag: arp.reference_for_profile(
                REFERENCE, serving_profile="cpu-peft", simulated=f
            ),
            "served_answer_simulated",
            "a_simulated_answer_never_qualifies",
        )
    check(
        "R5 the refusal codes are declared",
        arp.REFERENCE_ERROR_CODES
        == ("reference_profile_differs", "reference_simulated", "served_answer_simulated"),
    )


def _load(name: str, path: Path) -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # helpers only; its suites do not run
    return module


def base_identical_suite() -> None:
    t1004: Any = _load("ftf1004_for_0716_p3", ROOT / "tests" / "tasks" / "test_ftf_1004.py")
    ll = lora_loading  # imported here too, so the mutation gate runs this suite on it
    check("B0 the FTF-1004 fixture verifies with this module", t1004.ll is lora_loading)
    vocabulary = json.dumps({"version": "1.0", "model": {"vocab": {"a": 0, "b": 1}}})
    base_config = json.dumps(
        {"chat_template": t1004.TEMPLATE, "added_tokens_decoder": {"2": {"content": "<x>"}}}
    )

    def world(**adapter: Any) -> Any:
        fx = t1004.Fixture()
        fx.write(
            "models/base", {"tokenizer.json": vocabulary, "tokenizer_config.json": base_config}
        )
        package = {"tokenizer.json": vocabulary, "tokenizer_config.json": base_config, **adapter}
        fx.write("adapters/tone", {k: v for k, v in package.items() if v is not None})
        fx.refresh()
        return fx

    def outcome(fx: Any) -> object:
        try:
            fx.verify()
        except ll.VllmServingConfigError as exc:
            return (exc.code, exc.reason)
        finally:
            fx.close()
        return "accepted"

    check(
        "B1 a package carrying the base's own tokenizer files (added tokens included) is accepted",
        outcome(world()) == "accepted",
    )
    unlisted = ("adapter_tokenizer_additions_refused", "adapter_carries_unlisted_files")
    adds = ("adapter_tokenizer_additions_refused", "adapter_adds_tokens")
    changed = vocabulary.replace('"b": 1', '"b": 3')
    check(
        "B2 a tokenizer.json one byte different from the base's is refused",
        outcome(world(**{"tokenizer.json": changed})) == unlisted,
    )
    other_config = json.dumps(
        {"chat_template": t1004.TEMPLATE, "added_tokens_decoder": {"3": {"content": "<y>"}}}
    )
    check(
        "B3 a tokenizer_config.json that differs from the base's and adds tokens is refused",
        outcome(world(**{"tokenizer_config.json": other_config})) == adds,
    )
    fx = world()
    (fx.root / "models/base/tokenizer.json").unlink()
    fx.refresh()
    check(
        "B4 a base without tokenizer.json: the adapter's copy is refused", outcome(fx) == unlisted
    )
    check(
        "B5 any other unlisted file stays refused beside identical tokenizer files",
        outcome(world(**{"vocab.txt": "a\nb\n"})) == unlisted,
    )
    for name, content in (
        ("special_tokens_map.json", json.dumps({"eos_token": "<x>"})),
        ("vocab.txt", "a\nb\n"),
    ):
        fx = world(**{name: content})
        fx.write("models/base", {name: content})
        fx.refresh()
        check(
            f"B5 an unlisted {name} stays refused even when byte-identical to the base's own",
            outcome(fx) == unlisted,
        )
    fx = world(**{"tokenizer.json": None})
    (fx.root / "adapters/tone/tokenizer.json").symlink_to(fx.root / "models/base/tokenizer.json")
    got = outcome(fx)
    check(f"B6 a tokenizer.json linked to the base's file is refused ({got})", got != "accepted")
    plain = t1004.Fixture()
    check(
        "B7 an adapter without tokenizer files is unchanged: accepted", outcome(plain) == "accepted"
    )


def owed_suite() -> None:
    rows = [
        line
        for line in (ROOT / "docs" / "certifications" / "gpu-owed.md").read_text().splitlines()
        if line.startswith("| FTF-0716 |")
    ]
    check(
        f"O1 the real-GPU clauses are owed: the factory adapter served on the real engine with "
        f"same-profile equality, and the tool round trip on a factory adapter route ({len(rows)})",
        len(rows) == 2
        and all(line.split("|")[5].strip() == "open" for line in rows)
        and "same real serving profile" in rows[0]
        and "adapter ROUTE" in rows[1],
    )


def main() -> None:
    owed_suite()
    tool_probe_suite()
    base_identical_suite()
    wiring_suite()
    reference_suite()
    stand_in_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
