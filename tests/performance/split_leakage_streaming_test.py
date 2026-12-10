"""FTF-0513-F1 heavy run: the streaming split leakage scan against the in-memory scan at full
size, its memory at two sizes and its time at N.

    --equivalence      every FTF-0518 test and every FTF-0519-P1 test, with each
                       `detect_split_leakage` call also run through the streaming scan
                       (same report and `report_sha256`, or the same error), both proofs green.
    --planted N        a seeded corpus of N records with planted cross-role near-duplicates:
                       the streaming report equals the in-memory one.
    --memory A,B       peak RSS of a streaming scan above its own baseline (the kernel's
                       high-water mark reset first) at A and B records: B costs less than
                       RSS_SLACK_BYTES more than A, and neither scan stopped early.
    --scale N          time and peak RSS of one streaming scan of N unrelated ~2 KiB records
                       (plus planted pairs) with --processes workers; reports ms per record.
    --json PATH        writes every measurement.

Run: `uv run python3 tests/performance/split_leakage_streaming_test.py --equivalence
--planted 20000 --memory 10000,100000 --scale 100000 --processes 4 --json reports/x.json`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for extra in (ROOT, ROOT / "apps" / "api", ROOT / "tests" / "tasks"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import test_ftf_0513_f1 as proof  # noqa: E402
import test_ftf_0518 as t18  # noqa: E402
from workers.data import split_leakage_detector as sl  # noqa: E402
from workers.data import streaming_split_leakage as ss  # noqa: E402
from workers.data.group_aware_split_engine import SplitRecord, allocate_splits  # noqa: E402

RSS_SLACK_BYTES = 48 << 20  # declared: the larger scan may peak at most this much higher
FAILURES: list[str] = []


def check(criterion_id: str, description: str, condition: bool) -> None:
    print(("ok   " if condition else "FAIL ") + f"[{criterion_id}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{criterion_id}] {description}")


# ----------------------------------------------------------------------------- equivalence


def equivalence(work: Path) -> dict[str, Any]:
    out: dict[str, Any] = {}
    with proof.comparing(work) as comparator:
        failed = t18.main()
    check("EQUAL-0518", f"the FTF-0518 proof passes under comparison (exit {failed})", failed == 0)
    check(
        "EQUAL-0518",
        f"{comparator.calls} FTF-0518 scans, streaming == in-memory ({comparator.differences[:3]})",
        comparator.calls >= 100 and not comparator.differences,
    )
    out["ftf_0518"] = {"calls": comparator.calls, "differences": comparator.differences}

    # FTF-0519-P1 drives the store, which runs the streaming scan (imported by name), so the
    # comparison wraps that entry point before the store is imported: every store scan is also
    # run in memory.
    calls, differences = 0, []
    streaming = ss.detect_split_leakage_streaming

    def compared(manifest: Any, records: Any, **kwargs: Any) -> sl.LeakageReport:
        nonlocal calls
        listed = list(records)
        got = streaming(manifest, iter(listed), **kwargs)
        kwargs.pop("work_dir")
        kwargs.pop("processes", None)
        want = proof._IN_MEMORY(manifest, listed, **kwargs)
        calls += 1
        if sl.report_body(want) != sl.report_body(got) or want.report_sha256 != got.report_sha256:
            differences.append(f"{proof.summary(('report', (sl.report_body(want), '')))}")
        return got

    ss.detect_split_leakage_streaming = compared  # type: ignore[assignment]
    try:
        import test_ftf_0519_p1 as t19  # noqa: PLC0415

        try:
            t19.main()
            passed = True
        except SystemExit as exc:
            passed = exc.code in (0, None)
    finally:
        ss.detect_split_leakage_streaming = streaming
    check("EQUAL-0519", "the FTF-0519-P1 proof passes under comparison", passed)
    check(
        "EQUAL-0519",
        f"{calls} FTF-0519 store scans, streaming == in-memory ({differences[:3]})",
        calls >= 5 and not differences,
    )
    out["ftf_0519_p1"] = {"calls": calls, "differences": differences}
    check("EQUAL", "no work directory is left behind", not any(work.iterdir()))
    return out


# --------------------------------------------------------------------------------- planted


def planted(total: int, work: Path) -> dict[str, Any]:
    manifest, records, prior, expected = proof.planted_corpus(total, max(60, total // 100), 513)
    started = time.monotonic()
    want = sl.detect_split_leakage(manifest, records, prior_sources=prior, route=t18.ROUTE)
    in_memory_seconds = time.monotonic() - started
    started = time.monotonic()
    got = ss.detect_split_leakage_streaming(
        manifest, iter(records), prior_sources=prior, route=t18.ROUTE, work_dir=work, processes=4
    )
    streaming_seconds = time.monotonic() - started
    same = sl.report_body(want) == sl.report_body(got) and want.report_sha256 == got.report_sha256
    check(
        "PLANTED",
        f"{len(records)} records: streaming == in-memory ({want.status}/{want.reason_code}, "
        f"{len(want.findings)} findings)",
        same,
    )
    found = {frozenset({f.record_id_a, f.record_id_b}) for f in got.findings}
    check(
        "PLANTED",
        f"every planted identical-text pair is found ({len(expected & found)}/{len(expected)})",
        bool(expected) and expected <= found,
    )
    return {
        "records": len(records),
        "findings": len(got.findings),
        "status": got.status,
        "in_memory_seconds": round(in_memory_seconds, 1),
        "streaming_seconds": round(streaming_seconds, 1),
        "equal": same,
    }


# ---------------------------------------------------------------------------------- memory


def unrelated(i: int) -> sl.LeakageRecord:
    """About 2 KiB of text that shares no word with any other record."""
    text = " ".join(hashlib.sha256(b"%d-%d" % (i, j)).hexdigest()[:10] for j in range(190))
    return t18.synthetic_record(i, text)


def manifest_of(total: int, planted_pairs: int = 0) -> Any:
    rng = random.Random(total)
    roles = ("train", "train", "validation", "final_qualification")
    split_records = [
        SplitRecord(f"r{i:05d}", (f"g{i}",), preassigned_role=rng.choice(roles))
        for i in range(total)
    ]
    for p in range(planted_pairs):  # a copy of record p, in the final suite
        split_records.append(
            SplitRecord(f"copy{p:05d}", (f"c{p}",), preassigned_role="final_qualification")
        )
    return allocate_splits(t18.SPEC, split_records)


def stream(total: int, planted_pairs: int = 0) -> Iterator[sl.LeakageRecord]:
    for i in range(total):
        yield unrelated(i)
    for p in range(planted_pairs):
        source = unrelated(p)
        yield sl.LeakageRecord(
            record_id=f"copy{p:05d}",
            content=source.content,
            record_sha256=source.record_sha256,
            normalized_sha256=source.normalized_sha256,
        )


def _status(field: str) -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(field + ":"):
            return int(line.split()[1]) * 1024
    raise LookupError(field)


def measure(total: int, work: Path, processes: int, planted_pairs: int) -> dict[str, Any]:
    """One scan in this process: peak RSS above the baseline taken after the manifest is
    built (the caller's input, not the scan's), and the time."""
    manifest = manifest_of(total, planted_pairs)
    Path("/proc/self/clear_refs").write_text("5")
    before = _status("VmRSS")
    started = time.monotonic()
    report = ss.detect_split_leakage_streaming(
        manifest,
        stream(total, planted_pairs),
        route=t18.ROUTE,
        work_dir=work,
        processes=processes,
    )
    seconds = time.monotonic() - started
    found = {
        frozenset({f.record_id_a, f.record_id_b})
        for f in report.findings
        if f.method == "exact_raw"
    }
    return {
        "records": total + planted_pairs,
        "processes": processes,
        "status": report.status,
        "reason_code": report.reason_code,
        "planted_found": sum(
            frozenset({f"r{p:05d}", f"copy{p:05d}"}) in found for p in range(planted_pairs)
        ),
        "planted": planted_pairs,
        "seconds": round(seconds, 1),
        "ms_per_record": round(seconds / (total + planted_pairs) * 1000, 3),
        "scan_peak_rss_bytes": _status("VmHWM") - before,
    }


def measured_in_child(total: int, work: Path, processes: int, planted_pairs: int) -> dict[str, Any]:
    call = f"m.measure({total}, Path({str(work)!r}), {processes}, {planted_pairs})"
    code = (
        "import json, sys; from pathlib import Path\n"
        f"sys.path[:0] = {[str(ROOT / 'tests' / 'performance')]!r}\n"
        "import split_leakage_streaming_test as m\n"
        f"print(json.dumps({call}))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, timeout=6 * 3600
    )
    if done.returncode != 0:
        return {"records": total, "error": done.stderr[-2000:]}
    result: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return result


def memory(sizes: tuple[int, int], work: Path) -> dict[str, Any]:
    small, large = (measured_in_child(n, work, 1, 0) for n in sizes)
    ran = all(m.get("status") in ("clear", "leakage_found") for m in (small, large))
    check("MEMORY", f"both scans completed ({small.get('status')}, {large.get('status')})", ran)
    if ran:
        grow = large["scan_peak_rss_bytes"] - small["scan_peak_rss_bytes"]
        check(
            "MEMORY",
            f"{sizes[1]} records peak {grow / 2**20:+.1f} MiB vs {sizes[0]} "
            f"({small['scan_peak_rss_bytes'] >> 20} -> {large['scan_peak_rss_bytes'] >> 20} MiB),"
            f" declared slack {RSS_SLACK_BYTES >> 20} MiB",
            grow < RSS_SLACK_BYTES,
        )
    check("MEMORY", "no work directory is left behind", not any(work.iterdir()))
    return {"small": small, "large": large, "slack_bytes": RSS_SLACK_BYTES}


def scale(total: int, processes: int, work: Path) -> dict[str, Any]:
    planted_pairs = max(10, total // 10_000)
    result = measured_in_child(total, work, processes, planted_pairs)
    check(
        "SCALE",
        f"{result.get('records')} records with {processes} processes: {result.get('status')}, "
        f"{result.get('seconds')} s ({result.get('ms_per_record')} ms/record), "
        f"peak {int(result.get('scan_peak_rss_bytes', 0)) >> 20} MiB",
        result.get("status") == "leakage_found",
    )
    check(
        "SCALE",
        f"every planted copy is found ({result.get('planted_found')}/{planted_pairs})",
        result.get("planted_found") == planted_pairs,
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--equivalence", action="store_true")
    parser.add_argument("--planted", type=int, default=0)
    parser.add_argument("--memory", default="")
    parser.add_argument("--scale", type=int, default=0)
    parser.add_argument("--processes", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--json", default="")
    args = parser.parse_args()
    results: dict[str, Any] = {}
    work = Path(
        tempfile.mkdtemp(prefix="ftf-0513-f1-", dir=os.environ.get("RUNNER_TEMP") or Path.home())
    )
    work.chmod(0o700)
    try:
        if args.equivalence:
            results["equivalence"] = equivalence(work)
        if args.planted:
            results["planted"] = planted(args.planted, work)
        if args.memory:
            a, b = (int(x) for x in args.memory.split(","))
            results["memory"] = memory((a, b), work)
        if args.scale:
            results["scale"] = scale(args.scale, args.processes, work)
    finally:
        for path in sorted(work.rglob("*"), reverse=True):
            path.rmdir() if path.is_dir() else path.unlink()
        work.rmdir()
    results["failures"] = FAILURES
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    if FAILURES:
        sys.exit(1)
    print("FTF-0513-F1 heavy run: all checks passed")


if __name__ == "__main__":
    main()
