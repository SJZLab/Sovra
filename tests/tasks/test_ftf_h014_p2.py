#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-H014-P2 -- the template and quantization fingerprint of a prepared job.

`training-job prepare` records `template_quantization_fingerprint` (a sha256 over the chat template
digest, the tokenizer revision, the special-token configuration and the quantization settings) in
the prepared-job record (`<job>/axolotl/compiled.json`, under its inputs digest), through
`compile_axolotl_inputs`; `training-job run` and every resume recompute it and refuse
(`template_or_quantization_changed`) when it differs. Proven here, offline, on a real prepared job
(FTF-0706 base, FTF-0707 renderer, the pinned Axolotl release's own config validation):

  RECORD     the prepare path records `{sha256, tokenizer_revision}` in the manifest, under its
             digest; the sha256 equals an independent recomputation from the base's
             `tokenizer_config.json` and the compiled config (this file's own code, not the
             module's); `training-job prepare` passes the configuration's tokenizer revision
  SENSITIVE  changing any one input changes the fingerprint: the chat template, the tokenizer
             revision, a special token, the additional special tokens, and each quantization
             setting (adapter, load_in_4bit, load_in_8bit, bnb_4bit_quant_type,
             bnb_4bit_compute_dtype, bnb_4bit_use_double_quant, bf16, fp16); a `resume_from_
             checkpoint` key does not (a resume is the same job)
  RUN        `run_compiled_job` refuses BLOCKED `template_or_quantization_changed` before any
             lease read, beat or launch when the job's template (the base's tokenizer config,
             its base manifest re-recorded so only the fingerprint can notice), its quantization
             (the compiled config, re-recorded) or the recorded fingerprint differs; an unchanged
             job passes it (it reaches the next check, `key_not_configured`); a job prepared
             without a fingerprint (one prepared before this slice) is BLOCKED
             `fingerprint_missing`, its reason telling the operator to re-prepare it; an
             unreadable tokenizer config is BLOCKED `fingerprint_unavailable`
  RESUME     `resume_axolotl_run` with the recorded fingerprint refuses a resume config whose
             quantization differs before it launches (and removes that resume config); with an
             unchanged one it launches; `run_compiled_job` hands the fingerprint to the resume

  INPUTS     a missing or empty tokenizer revision (`tokenizer_revision_missing`), a missing
             tokenizer config and a linked one (`tokenizer_config_missing`) are refused
             (`fingerprint_unavailable`), never fingerprinted

Criterion ids FTF-H014-P2-RECORD, -SENSITIVE, -INPUTS, -RUN, -RESUME. Every fault must turn it
RED: each input dropped from the fingerprint, the run-time comparison skipped, the resume comparison
skipped, a missing fingerprint tolerated, the comparison always equal, prepare not passing the
revision. Run: uv run python3 tests/tasks/test_ftf_h014_p2.py
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest.mock
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p4_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p4.py"
)
assert _spec is not None and _spec.loader is not None
t4: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p4_task"] = t4
_spec.loader.exec_module(t4)  # helpers only; its suites do not run
t2 = t4.t2

from workers.training import template_quantization_fingerprint as tq  # noqa: E402
from workers.training import training_job as tj  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

FAILURES: list[str] = []
PREPARE = ROOT / "workers" / "training" / "training_job_prepare.py"
TRAINING_JOB = ROOT / "workers" / "training" / "training_job.py"


def check(cid: str, description: str, condition: bool) -> None:
    if condition:
        print(f"ok   [{cid}] {description}")
    else:
        FAILURES.append(f"[{cid}] {description}")
        print(f"FAIL [{cid}] {description}")


# -- a real prepared job -------------------------------------------------------------------------


def prepared_job() -> tuple[Path, str, Any]:
    """A job prepared and compiled with its fingerprint (the shared FTF-R003-P2 helper; each call
    builds its own scratch workspace, so each case can change its job freely)."""
    case, comp, job = t2.compiled_job()
    return job, cc.inputs_sha256(comp), case


def _write_manifest(job: Path, manifest: dict[str, Any]) -> str:
    raw = (
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
    ).encode()
    (job / "axolotl" / "compiled.json").write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _independent(config: dict[str, Any], base: Path, revision: str) -> str:
    """The fingerprint computed by this file's own code from the raw files."""
    tokenizer = json.loads((base / "tokenizer_config.json").read_text())
    template = tokenizer.get("chat_template")

    def content(value: Any) -> str:
        return value if isinstance(value, str) else value["content"]

    keys = (
        "bos_token",
        "eos_token",
        "unk_token",
        "sep_token",
        "pad_token",
        "cls_token",
        "mask_token",
    )
    document = {
        "format": "ftf.template_quantization.v1",
        "chat_template_sha256": None
        if template is None
        else hashlib.sha256(template.encode("utf-8")).hexdigest(),
        "tokenizer_revision": revision,
        "special_tokens": [
            [k, content(tokenizer[k])] for k in keys if tokenizer.get(k) is not None
        ],
        "additional_special_tokens": [
            content(v) for v in tokenizer.get("additional_special_tokens") or []
        ],
        "quantization": {
            key: config.get(key)
            for key in (
                "adapter",
                "load_in_4bit",
                "load_in_8bit",
                "bnb_4bit_quant_type",
                "bnb_4bit_compute_dtype",
                "bnb_4bit_use_double_quant",
                "bf16",
                "fp16",
            )
        },
    }
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def record_problems() -> list[str]:
    found: list[str] = []
    job, digest, case = prepared_job()
    loaded = cc.load_compiled_inputs(job, digest)
    recorded = loaded.template_quantization_fingerprint
    revision = case.config.doc["tokenizer"]["revision"]
    if recorded is None or set(recorded) != {"sha256", "tokenizer_revision"}:
        return [f"the manifest does not record the fingerprint ({recorded})"]
    if recorded["tokenizer_revision"] != revision:
        found.append("the recorded revision is not the configuration's")
    config = dict(loaded.inputs.config)
    if recorded["sha256"] != _independent(config, job / "base", revision):
        found.append("the recorded fingerprint is not the independent recomputation")
    text = PREPARE.read_text(encoding="utf-8")
    call = text[text.index("compiled = compile_axolotl_inputs(") :]
    call = call[: call.index("\n            )\n")]
    if 'tokenizer_revision=config.doc["tokenizer"]["revision"],' not in call:
        found.append("training-job prepare does not pass the configuration's tokenizer revision")
    # under the digest: a rewritten fingerprint with the old digest is refused
    manifest = json.loads((job / "axolotl" / "compiled.json").read_text())
    manifest["template_quantization_fingerprint"]["sha256"] = "0" * 64
    _write_manifest(job, manifest)
    try:
        cc.load_compiled_inputs(job, digest)
        found.append("a rewritten fingerprint loads under the old digest")
    except cc.AxolotlConfigError as refused:
        if refused.code != "inputs_tampered":
            found.append(f"a rewritten fingerprint: {refused.code}")
    # a malformed recorded fingerprint is refused at load, even under its own digest
    for label, bad in (
        ("not an object", "f" * 64),
        ("a short sha256", {"sha256": "f" * 63, "tokenizer_revision": "r"}),
        ("an uppercase sha256", {"sha256": "F" * 64, "tokenizer_revision": "r"}),
        ("a non-string sha256", {"sha256": 7, "tokenizer_revision": "r"}),
        ("an empty revision", {"sha256": "f" * 64, "tokenizer_revision": ""}),
        ("a non-string revision", {"sha256": "f" * 64, "tokenizer_revision": 7}),
        ("an extra key", {"sha256": "f" * 64, "tokenizer_revision": "r", "x": 1}),
        ("a missing revision", {"sha256": "f" * 64}),
    ):
        broken, _d, _c = prepared_job()
        manifest = json.loads((broken / "axolotl" / "compiled.json").read_text())
        manifest["template_quantization_fingerprint"] = bad
        try:
            cc.load_compiled_inputs(broken, _write_manifest(broken, manifest))
            found.append(f"a recorded fingerprint that is {label} loads")
        except cc.AxolotlConfigError as refused:
            if (refused.code, refused.reason) != ("inputs_tampered", "manifest_unreadable"):
                found.append(f"a recorded fingerprint that is {label}: {refused.code}")
    found.extend(_compile_problems())
    return found


def _compile(
    revision: str | None, *, base_facts: dict[str, Any] | None = None, edit: Any = None
) -> Any:
    """Compile a fresh prepared job with this revision (and base facts); the compile or its
    refusal."""
    from workers.training.training_job_preparation import prepare_training_job

    case = t2.fix.build()
    prepared = prepare_training_job(
        case.config,
        case.artifact,
        connection=t2.fix.fx.CONNECTION,
        workspace_root=case.root,
        mount_datasets=t2.fix.mount,
        training_conversations=lambda _m: case.train,
        fetch=case.store.fetch,
    )
    if edit is not None:
        edit(prepared.base.directory)
    facts = None
    if base_facts is not None:
        facts = {
            **base_facts,
            "base_manifest_sha256": sv.base_manifest_sha256(prepared.base.directory),
        }
    try:
        return cc.compile_axolotl_inputs(
            case.config,
            job_directory=prepared.job_directory,
            base_directory=prepared.base.directory,
            renderer=prepared.chat_renderer,
            splits=case.splits(),
            base_facts=facts,
            tokenizer_revision=revision,
        )
    except cc.AxolotlConfigError as refused:
        return refused


def _compile_problems() -> list[str]:
    found: list[str] = []
    plain = _compile(None)
    if isinstance(plain, cc.AxolotlConfigError):
        return [f"a compile without a revision is refused: {plain.code}"]
    manifest = json.loads((plain.directory / cc.INPUTS_MANIFEST).read_text())
    if "template_quantization_fingerprint" in manifest:
        found.append("a compile without a revision records a fingerprint")
    other = _compile("rev-a", base_facts={"tokenizer_revision": "rev-b"})
    if not isinstance(other, cc.AxolotlConfigError) or (other.code, other.reason) != (
        "base_facts_not_this_base",
        "base_facts_record_another_tokenizer",
    ):
        found.append(
            f"base facts of another tokenizer revision: {getattr(other, 'code', 'compiled')}"
        )
    # compared exactly: a revision that differs only in case or spacing is another revision
    for given, recorded in (("Rev-A", "rev-a"), (" rev-a", "rev-a")):
        folded = _compile(given, base_facts={"tokenizer_revision": recorded})
        if (
            not isinstance(folded, cc.AxolotlConfigError)
            or folded.code != "base_facts_not_this_base"
        ):
            found.append(f"base facts {recorded!r} accepted for revision {given!r}")
    same = _compile("rev-a", base_facts={"tokenizer_revision": "rev-a"})
    if isinstance(same, cc.AxolotlConfigError):
        found.append(f"base facts of the same revision are refused: {same.code} {same.reason}")
    else:
        recorded = json.loads((same.directory / cc.INPUTS_MANIFEST).read_text())
        if (
            recorded.get("template_quantization_fingerprint", {}).get("tokenizer_revision")
            != "rev-a"
        ):
            found.append("the compile does not record the revision it was given")

    def unreadable(base: Path) -> None:
        (base / "tokenizer_config.json").write_text("{not json")

    broken = _compile("rev-a", edit=unreadable)
    if not isinstance(broken, cc.AxolotlConfigError) or (broken.code, broken.reason) != (
        "fingerprint_unavailable",
        "tokenizer_config_unreadable",
    ):
        found.append(
            f"an unreadable tokenizer config compiles: {getattr(broken, 'code', 'compiled')}"
        )
    return found


# -- every input changes it ----------------------------------------------------------------------

QUANT_CHANGES: dict[str, Any] = {
    "adapter": "qlora",
    "load_in_4bit": True,
    "load_in_8bit": True,
    "bnb_4bit_quant_type": "fp4",
    "bnb_4bit_compute_dtype": "bfloat16",
    "bnb_4bit_use_double_quant": False,
    "bf16": True,
    "fp16": True,
}


def _tokenizer_variant(base: Path, change: Callable[[dict[str, Any]], None]) -> Path:
    copy = Path(tempfile.mkdtemp(prefix="ftfh014p2-base-")) / "base"
    shutil.copytree(base, copy)
    path = copy / "tokenizer_config.json"
    document = json.loads(path.read_text())
    change(document)
    path.write_text(json.dumps(document))
    return copy


def sensitivity_problems(job: Path, config: dict[str, Any], revision: str) -> list[str]:
    found: list[str] = []
    base = job / "base"
    before = tq.template_quantization_fingerprint(config, base, revision)

    def differs(label: str, now: str) -> None:
        if now == before:
            found.append(f"{label} does not change the fingerprint")

    differs(
        "the chat template",
        tq.template_quantization_fingerprint(
            config,
            _tokenizer_variant(base, lambda d: d.update(chat_template=d["chat_template"] + " ")),
            revision,
        ),
    )
    differs(
        "the tokenizer revision",
        tq.template_quantization_fingerprint(config, base, revision + "x"),
    )
    differs(
        "a special token",
        tq.template_quantization_fingerprint(
            config, _tokenizer_variant(base, lambda d: d.update(eos_token="<|other|>")), revision
        ),
    )
    differs(
        "the additional special tokens",
        tq.template_quantization_fingerprint(
            config,
            _tokenizer_variant(base, lambda d: d.update(additional_special_tokens=["<|x|>"])),
            revision,
        ),
    )
    for key, value in QUANT_CHANGES.items():
        if config.get(key) == value:
            found.append(f"the fixture already has {key}={value!r}: pick another value")
            continue
        differs(
            f"quantization {key}",
            tq.template_quantization_fingerprint({**config, key: value}, base, revision),
        )
    resumed = {**config, "resume_from_checkpoint": "/x/output/checkpoint-4"}
    if tq.template_quantization_fingerprint(resumed, base, revision) != before:
        found.append("a resume_from_checkpoint key changes the fingerprint")
    return found


# -- unreadable inputs are refused ---------------------------------------------------------------


def inputs_problems(job: Path, config: dict[str, Any], revision: str) -> list[str]:
    """A missing revision, a missing tokenizer config and one that is a link are refused with
    their own reason, never fingerprinted."""
    found: list[str] = []
    base = job / "base"

    def refused(label: str, fn: Callable[[], object], reason: str) -> None:
        try:
            fn()
        except tq.FingerprintUnavailable as error:
            if (error.code, error.reason) != ("fingerprint_unavailable", reason):
                found.append(f"{label}: {error.code} {error.reason}")
            return
        found.append(f"{label}: fingerprinted")

    bad_revisions: tuple[tuple[str, Any], ...] = (("an empty revision", ""), ("no revision", None))
    for label, bad in bad_revisions:
        refused(
            label,
            functools.partial(tq.template_quantization_fingerprint, config, base, bad),
            "tokenizer_revision_missing",
        )
    missing = Path(tempfile.mkdtemp(prefix="ftfh014p2-nobase-"))
    refused(
        "no tokenizer config",
        lambda: tq.template_quantization_fingerprint(config, missing, revision),
        "tokenizer_config_missing",
    )
    linked = Path(tempfile.mkdtemp(prefix="ftfh014p2-link-"))
    (linked / "tokenizer_config.json").symlink_to(base / "tokenizer_config.json")
    refused(
        "a linked tokenizer config",
        lambda: tq.template_quantization_fingerprint(config, linked, revision),
        "tokenizer_config_missing",
    )
    return found


# -- the run refuses -----------------------------------------------------------------------------


def _direct(job: Path, digest: str) -> tj.JobOutcome:
    return tj.run_compiled_job(
        tj.JobRequest(
            organization_id=uuid.UUID(t4.ORG),
            project_id=t4.PROJECT,
            job_id=t4.JOB,
            lease_id=t4.LEASE,
            holder_ref=t4.HOLDER,
            worker_id=t4.WORKER,
            job_directory=job,
            inputs_sha256=digest,
            device="cpu",
        ),
        server_key=None,
        store=None,
        leased_device_uuid=lambda: None,
        profiles=lambda: None,
        interpreter="/nonexistent",
        packager=t4.RecordingPackager(),
    )


def _rerecord(job: Path, *, config: dict[str, Any] | None = None) -> str:
    """Re-record the manifest after a change, so only the fingerprint can notice it: the base
    manifest and, with `config`, the compiled config and its digest."""
    manifest = json.loads((job / "axolotl" / "compiled.json").read_text())
    if config is not None:
        raw = (
            json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
        ).encode()
        (job / "axolotl" / "config.yml").write_bytes(raw)
        manifest["config"]["sha256"] = hashlib.sha256(raw).hexdigest()
    manifest["base_manifest_sha256"] = sv.base_manifest_sha256(job / "base")
    return _write_manifest(job, manifest)


def run_problems() -> list[str]:
    found: list[str] = []
    job, digest, _case = prepared_job()
    clean = _direct(job, digest)
    if clean.code != "key_not_configured":
        found.append(f"an unchanged job does not pass the fingerprint: {clean.code}")

    def expect(label: str, outcome: tj.JobOutcome, code: str) -> None:
        if outcome.status != "BLOCKED" or outcome.code != code:
            found.append(f"{label}: {outcome.status} {outcome.code} (want BLOCKED {code})")

    # the template on disk changed (base manifest re-recorded: the base check passes)
    changed, _d, _c = prepared_job()
    path = changed / "base" / "tokenizer_config.json"
    document = json.loads(path.read_text())
    document["chat_template"] += " "
    path.write_text(json.dumps(document))
    expect(
        "a changed chat template",
        _direct(changed, _rerecord(changed)),
        "template_or_quantization_changed",
    )
    # a special token changed
    changed, _d, _c = prepared_job()
    path = changed / "base" / "tokenizer_config.json"
    document = json.loads(path.read_text())
    document["eos_token"] = "<|other|>"
    path.write_text(json.dumps(document))
    expect(
        "a changed special token",
        _direct(changed, _rerecord(changed)),
        "template_or_quantization_changed",
    )
    # the quantization in the compiled config changed (config digest re-recorded)
    changed, _d, _c = prepared_job()
    config = json.loads((changed / "axolotl" / "config.yml").read_text())
    config["bnb_4bit_use_double_quant"] = False
    expect(
        "a changed quantization setting",
        _direct(changed, _rerecord(changed, config=config)),
        "template_or_quantization_changed",
    )
    # the recorded fingerprint is another job's
    changed, _d, _c = prepared_job()
    manifest = json.loads((changed / "axolotl" / "compiled.json").read_text())
    manifest["template_quantization_fingerprint"]["sha256"] = "a" * 64
    expect(
        "another fingerprint recorded",
        _direct(changed, _write_manifest(changed, manifest)),
        "template_or_quantization_changed",
    )
    # another tokenizer revision recorded
    changed, _d, _c = prepared_job()
    manifest = json.loads((changed / "axolotl" / "compiled.json").read_text())
    manifest["template_quantization_fingerprint"]["tokenizer_revision"] += "x"
    expect(
        "another revision recorded",
        _direct(changed, _write_manifest(changed, manifest)),
        "template_or_quantization_changed",
    )
    # no fingerprint recorded
    changed, _d, _c = prepared_job()
    manifest = json.loads((changed / "axolotl" / "compiled.json").read_text())
    del manifest["template_quantization_fingerprint"]
    missing = _direct(changed, _write_manifest(changed, manifest))
    expect("no fingerprint recorded", missing, "fingerprint_missing")
    if "re-prepare" not in str(missing.reason):
        found.append(
            f"a job prepared before the fingerprint is not told to re-prepare: {missing.reason}"
        )
    # the tokenizer config is unreadable
    changed, _d, _c = prepared_job()
    (changed / "base" / "tokenizer_config.json").write_text("{not json")
    expect(
        "an unreadable tokenizer config",
        _direct(changed, _rerecord(changed)),
        "fingerprint_unavailable",
    )
    # the run hands the fingerprint to the resume
    text = TRAINING_JOB.read_text(encoding="utf-8")
    resume_call = text[text.index("receipt = resume_axolotl_run(") :]
    resume_call = resume_call[: resume_call.index(")\n")]
    if "fingerprint=fingerprint," not in resume_call:
        found.append("run_compiled_job does not hand the fingerprint to the resume")
    return found


# -- the resume refuses --------------------------------------------------------------------------


def resume_problems() -> list[str]:
    found: list[str] = []
    job, digest, _case = prepared_job()
    loaded = cc.load_compiled_inputs(job, digest)
    recorded = loaded.template_quantization_fingerprint
    assert recorded is not None
    fingerprint = (recorded["sha256"], recorded["tokenizer_revision"])
    (job / "output" / "checkpoint-4").mkdir(parents=True, exist_ok=True)

    def resume(change: dict[str, Any] | None) -> tuple[str | None, list[Path]]:
        launched: list[Path] = []
        real = cc.compile_resume_config

        def compile_changed(compiled: Any, **kwargs: Any) -> Any:
            resumed = real(compiled, **kwargs)
            if change:
                document = {**dict(resumed.config), **change}
                return resumed.__class__(**{**resumed.__dict__, "config": document})
            return resumed

        with (
            unittest.mock.patch.object(sv, "trusted_resume_checkpoint", lambda *a, **k: None),
            unittest.mock.patch.object(sv, "compile_resume_config", compile_changed),
            unittest.mock.patch.object(
                sv,
                "supervise_axolotl_run",
                lambda resumed, **k: launched.append(resumed.config_path),
            ),
        ):
            for leftover in (job / "axolotl").glob("resume-*.yml"):
                leftover.unlink()
            try:
                sv.resume_axolotl_run(
                    loaded.inputs,
                    job_directory=job,
                    step=4,
                    device="cpu",
                    wall_clock_seconds=60.0,
                    compiled_base_sha256=loaded.base_manifest_sha256,
                    fingerprint=fingerprint,
                )
            except sv.AxolotlRunError as refused:
                return refused.code, launched
        return None, launched

    code, launched = resume(None)
    if code is not None or len(launched) != 1:
        found.append(f"an unchanged resume does not launch ({code}, {launched})")
    code, launched = resume({"load_in_4bit": True})
    if code != "template_or_quantization_changed" or launched:
        found.append(f"a resume with changed quantization: {code}, launched {launched}")
    if list((job / "axolotl").glob("resume-*.yml")):
        found.append("the refused resume config was left behind")
    return found


# -- faults --------------------------------------------------------------------------------------


def _dropping(key: str, nested: str | None = None) -> Callable[..., dict[str, Any]]:
    real = tq.fingerprint_inputs

    def inputs(*args: Any, **kwargs: Any) -> dict[str, Any]:
        document = real(*args, **kwargs)
        if nested is None:
            document.pop(key)
        else:
            document[nested] = {k: v for k, v in document[nested].items() if k != key}
        return document

    return inputs


def _with(target: Any, name: str, value: Any, run: Callable[[], list[str]]) -> list[str]:
    with unittest.mock.patch.object(target, name, value):
        return run()


def _text_fault(path: Path, old: str, new: str, run: Callable[[], list[str]]) -> list[str]:
    original = path.read_text(encoding="utf-8")
    if original.count(old) != 1:
        return []  # the fault no longer applies: not RED, so the row fails loudly
    path.write_text(original.replace(old, new), encoding="utf-8")
    try:
        return run()
    finally:
        path.write_text(original, encoding="utf-8")


def main() -> int:
    job, digest, case = prepared_job()
    config = dict(cc.load_compiled_inputs(job, digest).inputs.config)
    revision = case.config.doc["tokenizer"]["revision"]
    with contextlib.redirect_stdout(io.StringIO()):
        criteria = (
            ("FTF-H014-P2-RECORD", record_problems),
            ("FTF-H014-P2-SENSITIVE", lambda: sensitivity_problems(job, config, revision)),
            ("FTF-H014-P2-INPUTS", lambda: inputs_problems(job, config, revision)),
            ("FTF-H014-P2-RUN", run_problems),
            ("FTF-H014-P2-RESUME", resume_problems),
        )
        results = [(cid, fn()) for cid, fn in criteria]
    for cid, found in results:
        check(cid, f"holds ({found})", found == [])

    sensitive = lambda: sensitivity_problems(job, config, revision)  # noqa: E731
    faults: list[tuple[str, Callable[[], list[str]]]] = [
        *(
            (
                f"{key} dropped from the fingerprint",
                (lambda k=key: _with(tq, "fingerprint_inputs", _dropping(k), sensitive)),
            )
            for key in (
                "chat_template_sha256",
                "tokenizer_revision",
                "special_tokens",
                "additional_special_tokens",
            )
        ),
        *(
            (
                f"quantization {key} dropped",
                (
                    lambda k=key: _with(
                        tq, "fingerprint_inputs", _dropping(k, "quantization"), sensitive
                    )
                ),
            )
            for key in tq.QUANTIZATION_KEYS
        ),
        (
            "the run-time comparison skipped",
            lambda: _with(tj, "require_same_fingerprint", lambda *a, **k: None, run_problems),
        ),
        (
            "the resume comparison skipped",
            lambda: _with(sv, "require_same_fingerprint", lambda *a, **k: None, resume_problems),
        ),
        (
            "the comparison always equal",
            lambda: _with(sv, "same_fingerprint", lambda *a, **k: True, run_problems),
        ),
        (
            "a missing fingerprint tolerated",
            lambda: _with(
                tj,
                "_recorded_fingerprint",
                lambda job: tj._blocked("key_not_configured")
                if job.template_quantization_fingerprint is None
                else (
                    job.template_quantization_fingerprint["sha256"],
                    job.template_quantization_fingerprint["tokenizer_revision"],
                ),
                run_problems,
            ),
        ),
        (
            "prepare does not pass the revision",
            lambda: _text_fault(
                PREPARE,
                "recorded for `run`.\n"
                '                tokenizer_revision=config.doc["tokenizer"]["revision"],\n',
                "recorded for `run`.\n",
                record_problems,
            ),
        ),
        (
            "the run does not hand the fingerprint to the resume",
            lambda: _text_fault(
                TRAINING_JOB, "                        fingerprint=fingerprint,\n", "", run_problems
            ),
        ),
    ]
    for label, run in faults:
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                found = run()
            except Exception as exc:
                found = [f"crashed: {type(exc).__name__}: {exc}"]
        check(
            "FTF-H014-P2-FAULT",
            f"fault -> RED: {label} ({found[:1]})",
            bool(found) and not found[0].startswith("crashed"),
        )
    if FAILURES:
        print(f"FTF-H014-P2: {len(FAILURES)} failure(s)")
        return 1
    print(f"FTF-H014-P2: all checks passed ({len(faults)} faults RED)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
