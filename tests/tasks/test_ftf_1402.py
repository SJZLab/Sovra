#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,index,misc,union-attr"
# ruff: noqa: E501
"""FTF-1402 -- dataset million-record import: the no-database proof of the performance test's own
logic (tests/performance/dataset_million_record_import_test.py; the real 1M run needs PostgreSQL
and SeaweedFS and runs in its own CI job).

* ENVELOPE: the declared constants are Q28's (Sections 49-50) and the module says so.
* GENERATOR: deterministic, every record distinct, ~2 KiB median, p95 <= 8 KiB, 1M under 4 GiB;
  streamed (the bytes are cut into parts without the whole stream held: peak memory does not
  grow with N).
* PARSE: the generator's bytes through the REAL importer the reader uses (`_EVENTS_BY_CONTENT_TYPE`
  for application/jsonl, `ChunkReader` verifying size and SHA-256, the FTF-0506 mapping and
  normalization) satisfy `validate_import`.
* NEGATIVES: a count-only upload (numbered lines; JSON objects that are not records) through the
  same real parser, a fake parser that counts lines and parses nothing, a parser that drops or
  reorders one record, a wrong object SHA-256, rejected rows -- none satisfies validation.
* ENVELOPE / SCALE checks: each bound breaks on a value over it (import time, worker RSS, API RSS,
  an API body over 64 KiB, record bytes through the API, an upload with parts not resumed, a full
  run that is not exactly 1M, the size distribution); peaks that grow with N, and a time worse
  than 12x for 10x the records, are flagged.

Run: uv run python3 tests/tasks/test_ftf_1402.py
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import os
import sys
import tracemalloc
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.data import import_common as ic  # noqa: E402
from workers.data.import_common import AcceptedRecord, ChunkReader  # noqa: E402

from app.datasets import dataset_record_reader as reader  # noqa: E402

CID = "FTF-1402"
FAILURES: list[str] = []
CHECKS = [0]
PERF = ROOT / "tests" / "performance" / "dataset_million_record_import_test.py"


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


perf = _load("ftf_1402_perf", PERF)


def real_parse(
    data: bytes, *, size: int | None = None, sha: str | None = None
) -> Iterator[Mapping[str, Any]]:
    """The reader's own pipeline over bytes in memory: the JSONL importer the reader picks for
    application/jsonl, ChunkReader (size and SHA-256 verified when drained), the FTF-0506 mapping."""
    events_fn = reader._EVENTS_BY_CONTENT_TYPE["application/jsonl"]
    expected_sha = sha or hashlib.sha256(data).hexdigest()
    chunks = (data[i : i + (1 << 20)] for i in range(0, len(data), 1 << 20))
    source = ChunkReader(
        chunks,
        expected_size=len(data) if size is None else size,
        expected_sha256=expected_sha,
        limits=reader.DEFAULT_LIMITS,
    )
    mapping = dataclasses.replace(ic.mapping_from_object(perf.MAPPING_DOCUMENT), row_observer=None)
    stream = events_fn(
        source,
        mapping,
        verified_content_type="application/jsonl",
        dataset_sha256=expected_sha,
        limits=reader.DEFAULT_LIMITS,
        tool_schemas={},
        tool_argument_validator=reader.validate_instance,
    )
    for event in stream:
        if isinstance(event, AcceptedRecord):
            yield event.candidate["content"]
    for _ in source:
        pass


def observed_of(data: bytes, contents: Iterator[Mapping[str, Any]], *, rejected: int = 0) -> Any:
    try:
        accepted, digest = perf.observe(contents)
        error = None
    except Exception as exc:  # noqa: BLE001 -- reported through the validation
        accepted, digest, error = 0, "", getattr(exc, "code", None) or type(exc).__name__
    return perf.Observed(
        accepted=accepted,
        rejected=rejected,
        object_sha256=hashlib.sha256(data).hexdigest(),
        content_digest=digest,
        error=error,
    )


# --------------------------------------------------------------------------------- ENVELOPE


def part_envelope() -> None:
    e = perf.ENVELOPE
    check(
        "ENVELOPE",
        f"the constants are Q28's: 1,000,000 records, 2 KiB median, 8 KiB p95, 4 GiB, 45 min, 6 GiB ({dict(e)})",
        e["records"] == 1_000_000
        and e["median_record_bytes"] == 2048
        and e["p95_record_bytes"] == 8192
        and e["max_object_bytes"] == 4 << 30
        and e["max_import_seconds"] == 45 * 60
        and e["max_worker_rss_bytes"] == 6 << 30,
    )
    source = PERF.read_text()
    block = source[source.index("ENVELOPE: Mapping") - 600 : source.index("ENVELOPE: Mapping")]
    check(
        "ENVELOPE",
        "the declaration cites the plan row (Q28, Sections 49-50)",
        "Q28" in block and "Sections 49-50" in block,
    )
    check(
        "ENVELOPE",
        "the scale slack and the time ratio are the approved ones (<= 12x for 10x the records)",
        perf.RSS_SLACK_BYTES == 128 << 20 and abs(perf.TIME_RATIO_LIMIT * 10 - 12) < 1e-9,
    )


# -------------------------------------------------------------------------------- GENERATOR


def part_generator() -> None:
    a, b = perf.expected(3000), perf.expected(3000)
    check("GENERATOR", "deterministic: the same size, SHA-256 and digest twice", a == b)
    check(
        "GENERATOR",
        "a different seed is a different stream",
        perf.expected(3000, seed=7).sha256 != a.sha256,
    )
    pairs = list(perf.records(20_000))
    check("GENERATOR", "every record is distinct", len(set(pairs)) == len(pairs))
    sample = perf.expected(20_000)
    check(
        "GENERATOR",
        f"median ~2 KiB ({sample.median_record_bytes} B), p95 <= 8 KiB ({sample.p95_record_bytes} B), max <= 8 KiB ({sample.max_record_bytes} B)",
        1536 <= sample.median_record_bytes <= 2560
        and sample.p95_record_bytes <= 8192
        and sample.max_record_bytes <= 8192,
    )
    projected = sample.size_bytes / sample.records * 1_000_000
    check(
        "GENERATOR",
        f"1M records project under 4 GiB ({projected / (1 << 30):.2f} GiB)",
        projected <= 4 << 30,
    )
    stream = list(perf.byte_stream(500))
    data = b"".join(stream)
    parts = list(perf.parts_of(iter(stream), 64 * 1024))
    check(
        "GENERATOR",
        "the stream cut into parts: every part but the last is exactly the part size, and they join back",
        b"".join(parts) == data
        and all(len(p) == 64 * 1024 for p in parts[:-1])
        and 0 < len(parts[-1]) <= 64 * 1024,
    )

    def peak(n: int) -> int:
        tracemalloc.start()
        for _ in perf.parts_of(perf.byte_stream(n), 256 * 1024):
            pass
        _, top = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        return top

    small, large = peak(2_000), peak(20_000)
    check(
        "GENERATOR",
        f"streamed: cutting 10x the records into parts does not grow the peak ({small} B -> {large} B)",
        large < small + (1 << 20),
    )


# ------------------------------------------------------------------------------------ PARSE


def part_parse() -> None:
    n = 10_000
    want = perf.expected(n)
    data = b"".join(perf.byte_stream(n))
    got = observed_of(data, real_parse(data))
    check(
        "PARSE",
        f"the real importer over {n} generated records satisfies validation ({perf.validate_import(want, got)})",
        perf.validate_import(want, got) == [] and got.accepted == n,
    )
    check(
        "PARSE",
        "the object's size and SHA-256 are what the generator declared",
        len(data) == want.size_bytes and hashlib.sha256(data).hexdigest() == want.sha256,
    )


# -------------------------------------------------------------------------------- NEGATIVES


def part_negatives() -> None:
    n = 5_000
    want = perf.expected(n)
    data = b"".join(perf.byte_stream(n))
    for label, junk in (
        ("numbered lines", b"".join(b"%d\n" % i for i in range(n))),
        ("JSON objects that are not records", b"".join(b'{"n":%d}\n' % i for i in range(n))),
        (
            "records with empty fields",
            b"".join(b'{"prompt":"","completion":""}\n' for _ in range(n)),
        ),
    ):
        got = observed_of(junk, real_parse(junk))
        problems = perf.validate_import(want, got)
        check(
            "NEGATIVE",
            f"a count-only upload ({label}) through the real parser does not satisfy validation ({problems[:2]})",
            problems != [],
        )
        # The SHA-256 check is not what rejects it: with the genuine object hash forced in,
        # the count or the content digest still fails.
        forged = dataclasses.replace(got, object_sha256=want.sha256)
        forged_problems = perf.validate_import(want, forged)
        check(
            "NEGATIVE",
            f"... and still fails with the genuine object SHA-256 forced in ({forged_problems[:2]})",
            forged_problems != [] and not any("sha256" in p for p in forged_problems),
        )

    def counting_parser(raw: bytes) -> Iterator[Mapping[str, Any]]:
        for _ in raw.splitlines():
            yield {"messages": []}

    got = observed_of(data, counting_parser(data))
    check(
        "NEGATIVE",
        f"a fake parser that counts lines (the right count) does not satisfy validation ({perf.validate_import(want, got)})",
        got.accepted == n and perf.validate_import(want, got) != [],
    )
    contents = list(real_parse(data))
    for label, altered in (
        ("one record dropped", contents[:100] + contents[101:]),
        ("two records swapped", contents[:100] + [contents[101], contents[100]] + contents[102:]),
        ("one record duplicated over another", contents[:100] + [contents[99]] + contents[101:]),
    ):
        got = observed_of(data, iter(altered))
        check(
            "NEGATIVE",
            f"a parser with {label} does not satisfy validation",
            perf.validate_import(want, got) != [],
        )
    good = observed_of(data, iter(contents))
    for label, change in (
        ("another object's SHA-256", {"object_sha256": "0" * 64}),
        ("rejected rows", {"rejected": 1}),
        ("an import error", {"error": "source_unreadable"}),
        ("one record short", {"accepted": n - 1}),
    ):
        check(
            "NEGATIVE",
            f"{label} does not satisfy validation",
            perf.validate_import(want, dataclasses.replace(good, **change)) != [],
        )
    check(
        "NEGATIVE",
        "the untouched observation does satisfy it",
        perf.validate_import(want, good) == [],
    )
    tail = data[:-10]
    got = observed_of(tail, real_parse(tail, size=len(data), sha=want.sha256))
    check(
        "NEGATIVE",
        f"a truncated object never parses as the declared one ({got.error})",
        got.error is not None and perf.validate_import(want, got) != [],
    )


# ---------------------------------------------------------------------------- ENVELOPE CHECKS


def _measured(**over: Any) -> Any:
    base = {
        "records": 1_000_000,
        "object_bytes": 2_300_000_000,
        "upload_seconds": 300.0,
        "finalize_seconds": 60.0,
        "import_seconds": 600.0,
        "api_peak_rss_bytes": 120 << 20,
        "worker_peak_rss_bytes": 300 << 20,
        "max_api_body_bytes": 300,
        "record_bytes_through_api": 0,
        "resumed_after_part": 17,
        "part_count": 35,
        "distribution": {
            "median_record_bytes": 2200,
            "p95_record_bytes": 4500,
            "max_record_bytes": 7800,
        },
    }
    base.update(over)
    return perf.Measured(**base)


def part_envelope_checks() -> None:
    check(
        "CHECKS",
        "a run inside the envelope has no finding",
        perf.envelope_findings(_measured(), full=True) == [],
    )
    for label, over in (
        ("not exactly 1M records", {"records": 999_999}),
        ("an object over 4 GiB", {"object_bytes": (4 << 30) + 1}),
        ("an import over 45 min", {"import_seconds": 45 * 60 + 1}),
        ("a worker over 6 GiB", {"worker_peak_rss_bytes": (6 << 30) + 1}),
        ("an API over its bound", {"api_peak_rss_bytes": (512 << 20) + 1}),
        ("an API body over 64 KiB", {"max_api_body_bytes": 64 * 1024 + 1}),
        ("record bytes through the API", {"record_bytes_through_api": 1}),
        ("parts not resumed", {"resumed_after_part": None}),
        ("one part only on the full run", {"part_count": 1, "resumed_after_part": None}),
        (
            "a median far from 2 KiB",
            {"distribution": {"median_record_bytes": 900, "p95_record_bytes": 4500}},
        ),
        (
            "a p95 over 8 KiB",
            {"distribution": {"median_record_bytes": 2100, "p95_record_bytes": 8193}},
        ),
    ):
        check(
            "CHECKS",
            f"{label} is a finding",
            perf.envelope_findings(_measured(**over), full=True) != [],
        )
    small = _measured(
        records=100_000,
        import_seconds=60.0,
        api_peak_rss_bytes=110 << 20,
        worker_peak_rss_bytes=280 << 20,
    )
    check(
        "CHECKS",
        "a run that scales has no scale finding",
        perf.scale_findings(small, _measured(import_seconds=700.0)) == [],
    )
    scale_cases: tuple[tuple[str, dict[str, Any]], ...] = (
        ("an API peak that grows with N", {"api_peak_rss_bytes": (110 << 20) + (129 << 20)}),
        ("a worker peak that grows with N", {"worker_peak_rss_bytes": (280 << 20) + (129 << 20)}),
        ("a time worse than 12x for 10x the records", {"import_seconds": 60.0 * 12 + 1}),
    )
    for label, scaled in scale_cases:
        check(
            "CHECKS",
            f"{label} is a scale finding",
            perf.scale_findings(small, _measured(**scaled)) != [],
        )


def main() -> None:
    part_envelope()
    part_generator()
    part_parse()
    part_negatives()
    part_envelope_checks()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} million-record import logic: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
