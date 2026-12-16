#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,index,misc,union-attr,method-assign,assignment,name-defined"
# ruff: noqa: E501
"""FTF-0501-F4 -- whole-object reads in Range windows: upload finalize and the source-ingestion
finalize hash (findings on certified FTF-0501 and FTF-H012).

SeaweedFS ends a response that has streamed for more than ~10 s (measured: a 128 MiB GET read at
0.12 s/MiB ends after 101 MiB with ShortRead; FTF-0402 measured it for the reader as FTF-0502-P1-F1).
Upload finalize (`verify_and_complete`) and the ingestion finalize hash (`_stored_digest`) each read
the whole object in ONE GET, so an object that takes more than ~10 s to verify (~1.3 GB at the
verifier's pace) could never be finalized. Both now read through `stream_object_windows`
(ETag-pinned 8 MiB Range windows, each its own short request).

The server here is the FTF-0501 fake S3 (a real HTTP server, real SigV4) that CUTS any response
after `CUT` bytes: at a steady read rate a byte bound is the time bound SeaweedFS applies, and an
8 MiB window is always under it while a single GET of a larger object is not.

  W1  premise: a single GET of a 40 MiB object through the cutting server ends early (ShortRead);
  W2  finalize of that object verifies (size, SHA-256, content type), every read a Range window;
  W3  the object changed between two windows: finalize rejects it `verification_mismatch` and
      deletes it (never verified, never an outage);
  W4  the ingestion finalize hash: the stored extract's size and SHA-256 through the cutting
      server, in windows; changed between windows -> `extract_mismatch`; gone -> `extract_lost`;
      a storage error -> `UploadStorageUnavailableError` (as before);
  W5  sweep: no production code calls `stream_object` (the single GET) any more; each remaining
      whole-object read is a windowed one.

Run: uv run python3 tests/tasks/test_ftf_0501_f4.py
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from app.datasets import dataset_source_ingestion_service as service  # noqa: E402
from app.datasets import direct_object_storage_upload as dos  # noqa: E402
from app.datasets.source_ingestion import SourceIngestionError  # noqa: E402
from app.services import storage_semantics_client as s3  # noqa: E402

CID = "FTF-0501-F4"
FAILURES: list[str] = []
CHECKS = [0]
MIB = 1 << 20
CUT = 12 * MIB  # the server ends any response after this many bytes (8 MiB windows fit)


def check(area: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID} {area}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


base = _load("ftf_0501_task_for_f4", ROOT / "tests" / "tasks" / "test_ftf_0501.py")


class CuttingS3(base.FakeS3):
    """The FTF-0501 fake S3, ending every GET response after `CUT` bytes (headers announce the
    full length), as SeaweedFS ends one that streams too long. Records every GET's Range header;
    `change_after_first_window` replaces an object's bytes once its first window was served."""

    def __init__(self) -> None:
        super().__init__()
        self.gets: list[str | None] = []
        self.change_after_first_window: tuple[str, bytes] | None = None

    def op_get(self, h: Any, key: str, query: dict[str, str], body: bytes) -> None:
        self.gets.append(h.headers.get("Range"))
        obj = self.objects.get(key)
        if obj is None:
            return h._error(404, "NoSuchKey")
        if h.headers.get("Range") is None:
            data = obj["body"]
            h.send_response(200)
            h.send_header("Content-Length", str(len(data)))
            h.send_header("Content-Type", obj["content_type"])
            h.end_headers()
            h.wfile.write(data[:CUT])
            h.wfile.flush()
            h.close_connection = True
            return None
        super().op_get(h, key, query, body)
        change = self.change_after_first_window
        if change is not None and change[0] == key:
            self.objects[key] = {**obj, "body": change[1]}
            self.change_after_first_window = None
        return None


def _jsonl(size: int) -> bytes:
    line = b'{"prompt": "a question about the record", "completion": "an answer"}\n'
    return (line * (size // len(line) + 1))[:size].rsplit(b"\n", 1)[0] + b"\n"


def part_premise_and_finalize() -> None:
    body = _jsonl(40 * MIB)
    with CuttingS3() as fake:
        target = base._target(body)
        base._stored(fake, target, body)
        client = fake.settings().client()
        try:
            got = sum(len(c) for c in client.stream_object(fake.BUCKET, target.object_key))
            outcome: Any = f"read {got} bytes"
        except s3.S3Error as exc:
            outcome = exc.code
        check(
            "W1",
            f"premise: one GET of the 40 MiB object through the cutting server ends early ({outcome})",
            outcome == "ShortRead",
        )

        fake.gets.clear()
        verified = base._verify_with(fake, target)
        check(
            "W2",
            f"finalize verifies the object through the cutting server ({type(verified).__name__})",
            isinstance(verified, dos.VerifiedObject)
            and verified.size_bytes == len(body)
            and verified.sha256 == hashlib.sha256(body).hexdigest(),
        )
        check(
            "W2",
            f"... every read is a Range window, none a single GET ({len(fake.gets)} GETs, {sum(g is None for g in fake.gets)} without a range)",
            len(fake.gets) >= 5
            and all(g is not None and g.startswith("bytes=") for g in fake.gets),
        )

    changed = _jsonl(40 * MIB - 1) + b"\n"
    with CuttingS3() as fake:
        target = base._target(body)
        base._stored(fake, target, body)
        fake.change_after_first_window = (target.object_key, changed)
        outcome = base._verify_with(fake, target)
        check(
            "W3",
            f"the object changed between two windows: rejected verification_mismatch ({type(outcome).__name__} {getattr(outcome, 'reason', '')})",
            isinstance(outcome, dos.UploadRejection) and outcome.reason == "verification_mismatch",
        )
        check("W3", "... and the object is deleted", target.object_key not in fake.objects)


def _runtime(fake: Any) -> Any:
    return service.IngestionRuntime(storage=fake.settings(), secret_config=SimpleNamespace())


def part_ingestion() -> None:
    body = _jsonl(30 * MIB)
    key = "tenants/x/extracts/source"
    with CuttingS3() as fake:
        fake.objects[key] = {"body": body, "content_type": "application/jsonl"}
        try:
            size, digest = service._stored_digest(_runtime(fake), key, None)
        except Exception as exc:  # noqa: BLE001 -- an escaped error fails the check by name
            size, digest = -1, type(exc).__name__
        check(
            "W4",
            f"the ingestion hash of a 30 MiB extract through the cutting server ({size} B)",
            size == len(body) and digest == hashlib.sha256(body).hexdigest(),
        )
        check(
            "W4",
            f"... read in Range windows only ({len(fake.gets)} GETs)",
            len(fake.gets) >= 4 and all(g is not None for g in fake.gets),
        )
        fake.change_after_first_window = (key, body[:-1] + b"X")
        try:
            service._stored_digest(_runtime(fake), key, None)
            outcome: Any = "no error"
        except SourceIngestionError as exc:
            outcome = exc.code
        except Exception as exc:  # noqa: BLE001
            outcome = type(exc).__name__
        check(
            "W4",
            f"the extract changed between windows: extract_mismatch ({outcome})",
            outcome == "extract_mismatch",
        )
        try:
            service._stored_digest(_runtime(fake), "tenants/x/gone", None)
            outcome = "no error"
        except SourceIngestionError as exc:
            outcome = exc.code
        except Exception as exc:  # noqa: BLE001
            outcome = type(exc).__name__
        check(
            "W4",
            f"a missing extract is extract_lost, as before ({outcome})",
            outcome == "extract_lost",
        )
        fake.fail.add("get")
        try:
            service._stored_digest(_runtime(fake), key, None)
            outcome = "no error"
        except Exception as exc:  # noqa: BLE001
            outcome = type(exc).__name__
        check(
            "W4",
            f"a storage error is UploadStorageUnavailableError, as before ({outcome})",
            outcome == "UploadStorageUnavailableError",
        )


def _single_get_calls() -> list[str]:
    """Every production call of `<something>.stream_object(...)` (the single GET)."""
    found = []
    for top in ("apps", "workers", "packages"):
        for path in sorted((ROOT / top).rglob("*.py")):
            if "tests" in path.parts or ".venv" in path.parts:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "stream_object"
                ):
                    found.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    return found


def part_sweep() -> None:
    calls = _single_get_calls()
    check(
        "W5",
        f"no production code reads a whole object in one GET (`stream_object`) any more ({calls})",
        calls == [],
    )
    source = (ROOT / "apps/api/app/datasets/direct_object_storage_upload.py").read_text()
    check(
        "W5",
        "the sweep finds a call when one is there (it is not vacuous)",
        any(
            "stream_object" in c
            for c in [ast.dump(n) for n in ast.walk(ast.parse("x.stream_object(a, b)"))]
        )
        and "stream_object_windows(" in source,
    )


def main() -> None:
    part_premise_and_finalize()
    part_ingestion()
    part_sweep()
    if FAILURES:
        for failure in FAILURES:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} whole-object reads in windows: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
