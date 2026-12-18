"""FTF-0513-F1 heavy run: the streaming split leakage scan against the in-memory scan at full
size, its memory at two sizes and its time at N.

    --equivalence      every FTF-0518 test, with each `detect_split_leakage` call also run
                       through the streaming scan, and every FTF-0519-P1 test, with each store
                       scan (the store's verified stream, FTF-0513-F1b) also run in memory
                       (same report and `report_sha256`, or the same error), both proofs green.
    --planted N        a seeded corpus of N records with planted cross-role near-duplicates:
                       the streaming report equals the in-memory one.
    --memory A,B       the two memory bounds at A and B records with --processes workers and
                       a negligible largest LSH bucket: the scan's traced peak after verification
                       grows less than SCAN_TRACED_SLACK_BYTES (RSS under a ceiling),
                       and FTF-0517's verify_manifest peaks at most VERIFY_RATIO_LIMIT x the
                       manifest's own size; each worker process peaks less than
                       WORKER_SLACK_BYTES higher.
    --scale A,B        time, CPU time and peak RSS of a streaming scan of A and of B unrelated
                       ~2 KiB records (plus planted copies) with --processes workers (default:
                       the CPUs this process may use, cgroup quota included): every planted copy
                       found, and the time per record at B within TIME_RATIO_LIMIT of A.
    --duplicates A,B   one cross-role duplicate group of A and of B copies: the scan stops at
                       the finding limit and B peaks less than RSS_SLACK_BYTES above A.
    --json PATH        writes every measurement.

Run: `uv run python3 tests/performance/split_leakage_streaming_test.py --equivalence
--planted 20000 --memory 10000,200000 --scale 10000,100000 --processes 4 --json reports/x.json`.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import multiprocessing as mp
import os
import random
import resource
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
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

RSS_SLACK_BYTES = 48 << 20  # declared: the larger duplicate group may peak this much higher
# declared: the scan's traced peak may grow this much. Its largest fixed term is the worker
# results unpickled but not yet consumed (at most 2 x processes batches of 512, ~21 MiB at the
# peak), whose fill at the peak moment varies by a few MiB between runs; an O(N) id set adds
# ~16 MiB at 200k records and fails it.
SCAN_TRACED_SLACK_BYTES = 8 << 20
SCAN_RSS_CEILING_BYTES = 128 << 20  # declared: coarse RSS ceiling of the scan after verification
# declared: verify_manifest's peak over the manifest's own size (FTF-0517-F1: measured x0.32 /
# x0.34 at 10k / 200k records; the certified dict-based verifier was x2.15 / x2.33)
VERIFY_RATIO_LIMIT = 0.45
WORKER_SLACK_BYTES = 8 << 20  # declared: a worker process may peak this much higher
# Per-record bounds on the scan's phases, where the worker read-ahead window (the noise in the
# whole-scan peak) is not in play, tight enough that a compact O(N) array (4 B per record) fails:
# what pass 1 leaves allocated when pass 2 starts, and pass 3's peak above its entry, whose only
# declared O(N) term is the partner counter: a 4-byte array per record built from a 4-byte zero
# buffer (`array("I", bytes(4 * total))`), so 8 B per record at its peak (measured 6.5 B per added
# record at 10k vs 200k; a second compact array in pass 3 measured 10.8 B and fails).
PASS1_RETAINED_BYTES_PER_RECORD = 1.0
SEMANTIC_BYTES_PER_RECORD = 8.0 + 1.0
BUCKET_MEMBER_BYTES = 620  # declared: the scan's memory per member of the current bucket
TIME_RATIO_LIMIT = 1.2  # declared: time per record at 10x the records may grow at most 20%
# declared: CPU time per record (this process and its workers) at 10x the records may grow at
# most 10% (FTF-0513-F1d). Wall time hides per-record work the parent does while it waits on
# the workers; CPU time does not (measured x1.00-x1.04 clean; a sorted re-insert per record in
# pass 1 moved it x1.20 while wall time moved x1.22, just over its own limit).
CPU_RATIO_LIMIT = 1.1
FAILURES: list[str] = []


def check(criterion_id: str, description: str, condition: bool) -> None:
    print(("ok   " if condition else "FAIL ") + f"[{criterion_id}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{criterion_id}] {description}")


# ----------------------------------------------------------------------------- equivalence


class StoreComparator:
    """Stands in for the store's `detect_split_leakage_streaming`: the records are collected
    from the store's verified stream (a refusal raised by that stream propagates), and the
    in-memory scan and the streaming scan both run on them in this run's private directory; any
    difference is recorded. The store then gets the real call's own outcome with its own
    `work_dir` and `processes` (so a work_dir the scan refuses is still refused)."""

    def __init__(self, work: Path) -> None:
        self.work = work
        self.calls = 0
        self.differences: list[str] = []

    def __call__(
        self, manifest: Any, records: Any, *, work_dir: Path, processes: int, **kwargs: Any
    ) -> sl.LeakageReport:
        items = list(records)
        want = proof.outcome(lambda: proof._IN_MEMORY(manifest, items, **kwargs))
        got = proof.outcome(
            lambda: ss.detect_split_leakage_streaming(
                manifest, iter(items), work_dir=self.work, processes=processes, **kwargs
            )
        )
        if got != want:
            self.differences.append(f"{proof.summary(want)} != {proof.summary(got)}")
        self.calls += 1
        return ss.detect_split_leakage_streaming(
            manifest, iter(items), work_dir=work_dir, processes=processes, **kwargs
        )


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

    # FTF-0519-P1 drives the store, which (FTF-0513-F1b) streams each source's verified version
    # into `detect_split_leakage_streaming`, imported by name. The comparator replaces that name:
    # each store scan's records are collected from the store's own verified stream, then scanned
    # both ways (a stream that refuses mid-read is the store's refusal, not a scan, and is passed
    # through).
    import test_ftf_0519_p1 as t19  # noqa: PLC0415

    from app.datasets import dataset_split_manifest_store as store  # noqa: PLC0415

    store_comparator = StoreComparator(work)
    streaming = store.detect_split_leakage_streaming
    setattr(store, "detect_split_leakage_streaming", store_comparator)  # noqa: B010 -- hook
    try:
        try:
            t19.main()
            passed = True
        except SystemExit as exc:
            passed = exc.code in (0, None)
    finally:
        store.detect_split_leakage_streaming = streaming
    calls, differences = store_comparator.calls, store_comparator.differences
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


def _base36(digest: bytes) -> str:
    """Letters and digits (a 37-symbol shingle alphabet with the space): random 5-grams then
    collide so rarely that no record of a 100k corpus reaches the partner cap by chance."""
    value, out = int.from_bytes(digest, "big"), []
    while value:
        value, digit = divmod(value, 36)
        out.append("0123456789abcdefghijklmnopqrstuvwxyz"[digit])
    return "".join(out)


def unrelated(i: int) -> sl.LeakageRecord:
    """About 2 KiB of text that shares nothing with any other record, the assistant turn
    included. (FTF-0518's `synthetic_record` answers "reply <i>" in every record: those few
    shared shingles win both MinHash rows of some band often enough to form one bucket that
    passes the partner cap at 100k records, so its corpus saturates by design.)"""

    def words(tag: bytes, count: int) -> str:
        return " ".join(
            _base36(hashlib.sha256(b"%s-%d-%d" % (tag, i, j)).digest())[:10] for j in range(count)
        )

    content = {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": words(b"u", 150)}]},
            {"role": "assistant", "content": [{"type": "text", "text": words(b"a", 40)}]},
        ],
        "metadata": {},
    }
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
    return sl.LeakageRecord(
        record_id=f"r{i:05d}",
        content=content,
        record_sha256=hashlib.sha256(b"raw" + canonical.encode()).hexdigest(),
        normalized_sha256=hashlib.sha256(canonical.encode()).hexdigest(),
    )


def manifest_of(total: int, planted_pairs: int = 0) -> Any:
    rng = random.Random(total)
    roles = ("train", "train", "validation", "final_qualification")
    split_records = [  # a planted copy's source is never in the final suite its copy is in
        SplitRecord(
            f"r{i:05d}",
            (f"g{i}",),
            preassigned_role="train" if i < planted_pairs else rng.choice(roles),
        )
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


def _cpu_seconds() -> float:
    """CPU time of this process and of its finished children (the scan's worker processes)."""
    own, children = (
        resource.getrusage(w) for w in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)
    )
    return own.ru_utime + own.ru_stime + children.ru_utime + children.ru_stime


def _status(field: str) -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(field + ":"):
            return int(line.split()[1]) * 1024
    raise LookupError(field)


def measure_duplicates(total: int, work: Path) -> dict[str, Any]:
    """Peak RSS of a scan of `total` copies of one record, half in train and half in the final
    suite: one cross-role duplicate group of total^2/4 pairs (the finding limit stops it)."""
    source = unrelated(0)
    manifest = allocate_splits(
        t18.SPEC,
        [
            SplitRecord(
                f"d{i:06d}", (f"g{i}",), preassigned_role=("train", "final_qualification")[i % 2]
            )
            for i in range(total)
        ],
    )

    def copies() -> Iterator[sl.LeakageRecord]:
        for i in range(total):
            yield sl.LeakageRecord(
                record_id=f"d{i:06d}",
                content=source.content,
                record_sha256=source.record_sha256,
                normalized_sha256=source.normalized_sha256,
            )

    Path("/proc/self/clear_refs").write_text("5")
    before = _status("VmRSS")
    report = ss.detect_split_leakage_streaming(
        manifest, copies(), route=t18.BLOCKED_ROUTE, work_dir=work
    )
    return {
        "records": total,
        "status": report.status,
        "reason_code": report.reason_code,
        "findings": len(report.findings),
        "scan_peak_rss_bytes": _status("VmHWM") - before,
    }


class WorkerPeaks(threading.Thread):
    """The largest VmHWM of this process's children (the worker processes) while it runs.
    Read from each child's own /proc status: its high-water mark since exec. (The children's
    `ru_maxrss` is no use here: Linux carries the parent's RSS at fork into it, so it grows with
    the caller's manifest, not with anything the workers hold.)

    Fail closed: every child counts except one still in the window between fork (vfork) and
    exec, when it has the parent's memory and so the parent's VmHWM (a full-scope CI run once
    read 304 MiB at 200k records that way). Such a child still has the parent's command line,
    read before and after its status. That window lasts microseconds, so the skip is bounded in
    time (FTF-0513-F1c): a child is skipped for it only on the first sample that sees it; a
    child still showing the parent's command line on a later sample (>= `interval` on) has
    forked without exec and counts, and one whose status cannot be read while it is still
    alive fails the run (`unreadable`). A child whose command line differs between the two reads
    is skipped for that sample (it exec'd between them), but only `CHURN_LIMIT - 1` samples in a
    row: one that changes its command line on every sample (setproctitle in a loop, FTF-0513-F1d
    W1) counts from the `CHURN_LIMIT`th. A pool worker after exec, the resource tracker and any
    other child count. `spawn_workers` holds the children seen as multiprocessing spawn
    workers (the start method the scan uses; `measure` asserts it)."""

    CHURN_LIMIT = 3

    def __init__(self, interval: float = 0.2) -> None:
        super().__init__(daemon=True)
        self.interval = interval
        self.peak = 0
        self.spawn_workers: set[str] = set()
        self.unreadable: list[str] = []
        self.parent_image: set[str] = set()  # pids already skipped once as not yet exec'd
        self.churn: dict[str, int] = {}  # pid -> samples in a row with a changing command line
        self.done = threading.Event()
        self.parent_argv = Path("/proc/self/cmdline").read_bytes()

    def run(self) -> None:
        while not self.done.wait(self.interval):
            self.sample()

    def read_status(self, pid: str) -> str:
        return Path(f"/proc/{pid}/status").read_text()

    def read_cmdline(self, pid: str) -> bytes:
        return Path(f"/proc/{pid}/cmdline").read_bytes()

    @staticmethod
    def exiting(pid: str) -> bool:
        """Whether the child is gone or exiting (PF_EXITING, 0x4, in the flags of
        /proc/<pid>/stat): between dropping its memory and becoming a zombie, an exiting
        process reads `R (running)` with no VmHWM line, and holds nothing."""
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return True
        fields = stat[stat.rindex(")") + 2 :].split()  # fields 3 onwards: state, ppid, ...
        return fields[0] in ("Z", "X", "x") or bool(int(fields[6]) & 0x4)  # field 9: flags

    def sample(self) -> None:
        listed: set[str] = set()
        for task in Path("/proc/self/task").iterdir():
            try:
                pids = (task / "children").read_text().split()
            except OSError:
                continue
            listed.update(pids)
            for pid in pids:
                try:
                    before = self.read_cmdline(pid)
                    status = self.read_status(pid)
                    after = self.read_cmdline(pid)
                except FileNotFoundError:
                    continue  # it exited
                except OSError:
                    if not self.exiting(pid):
                        self.unreadable.append(pid)
                    continue
                churn = self.churn[pid] = self.churn.get(pid, 0) + 1 if before != after else 0
                if churn or after == self.parent_argv:
                    if pid not in self.parent_image:
                        self.parent_image.add(pid)
                        continue  # its first sample: may be the fork-to-exec window
                    if 0 < churn < self.CHURN_LIMIT:
                        continue  # it exec'd between the two reads: the next sample counts it
                    # a command line changing on every sample is not an exec window: count it
                    # still the parent's image a sample later: it forked without exec; count it
                elif b"spawn_main" in after and b"--multiprocessing-fork" in after:
                    self.spawn_workers.add(pid)
                hwm = [line for line in status.splitlines() if line.startswith("VmHWM:")]
                if not hwm:
                    # a zombie, or exiting with its memory already dropped: nothing to count,
                    # and its earlier samples were counted; anything else alive fails the run
                    if not self.exiting(pid):
                        self.unreadable.append(pid)
                    continue
                self.peak = max(self.peak, int(hwm[0].split()[1]) * 1024)
        self.parent_image &= listed  # a reused pid starts over
        self.churn = {pid: n for pid, n in self.churn.items() if pid in listed}

    def stop(self) -> int:
        self.done.set()
        self.join()
        return self.peak


def _hold_in_child(mib: int, seconds: float) -> None:
    """In a forked child (no exec): touch `mib` MiB, hold it, exit without cleanup."""
    ballast = bytearray(mib << 20)
    ballast[::4096] = b"x" * len(ballast[::4096])
    time.sleep(seconds)
    os._exit(0)


def worker_probe_self_test() -> dict[str, Any]:
    """FTF-0513-F1c: WorkerPeaks on known children, so its skip rule is pinned on its own.
    (1) A child forked without exec holding 150 MiB is counted (the skip is bounded in time).
    (2) A child exec'd through subprocess holding 150 MiB is counted.
    (3) Short spawn processes started by a parent holding a 200 MiB ballast are not read as the
        parent's memory (the fork-to-exec window is skipped).
    (4) Nothing was unreadable, and (5) a live child whose status read is denied, or has no
        VmHWM line, is recorded as unreadable (which fails a run).
    (6) An exec'd 150 MiB child whose command line differs between the two reads on every
        sample (setproctitle in a loop) is counted, not skipped forever (FTF-0513-F1d W1)."""
    out: dict[str, Any] = {}
    # Forked with no sampler thread running (a fork from a threaded process can deadlock),
    # then sampled by hand: the first sample skips it, the later ones count it.
    probe = WorkerPeaks()
    pid = os.fork()
    if pid == 0:
        _hold_in_child(150, 1.5)
    for _ in range(6):
        time.sleep(probe.interval)
        probe.sample()
    os.waitpid(pid, 0)
    out["fork_no_exec_bytes"] = probe.peak
    out["unreadable"] = list(probe.unreadable)

    probe = WorkerPeaks()
    probe.start()
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import time; b = bytearray(150 << 20); b[::4096] = b'x' * len(b[::4096]); "
            "time.sleep(1.5)",
        ],
        check=True,
    )
    out["exec_child_bytes"] = probe.stop()
    out["unreadable"] += probe.unreadable

    # A live child whose status cannot be read, or has no VmHWM line, fails the run.
    class Denied(WorkerPeaks):
        def read_status(self, pid: str) -> str:
            raise PermissionError(pid)

    class NoHighWater(WorkerPeaks):
        def read_status(self, pid: str) -> str:
            return "\n".join(
                ln for ln in super().read_status(pid).splitlines() if not ln.startswith("VmHWM:")
            )

    for name, kind in (("denied", Denied), ("no_vmhwm", NoHighWater)):
        probe = kind()
        probe.start()
        subprocess.run([sys.executable, "-c", "import time; time.sleep(1.0)"], check=True)
        probe.stop()
        out[f"{name}_unreadable"] = len(probe.unreadable)

    class Churning(WorkerPeaks):
        reads = 0

        def read_cmdline(self, pid: str) -> bytes:
            self.reads += 1
            return super().read_cmdline(pid) + str(self.reads).encode()

    probe = Churning()
    probe.start()
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import time; b = bytearray(150 << 20); b[::4096] = b'x' * len(b[::4096]); "
            "time.sleep(1.5)",
        ],
        check=True,
    )
    out["churning_child_bytes"] = probe.stop()
    out["unreadable"] += probe.unreadable

    ballast = bytearray(200 << 20)
    ballast[::4096] = b"x" * len(ballast[::4096])
    context = mp.get_context("spawn")
    probe = WorkerPeaks()
    probe.start()
    for _ in range(20):
        child = context.Process(target=time.sleep, args=(0.05,))
        child.start()
        child.join()
    out["spawn_bytes"] = probe.stop()
    out["unreadable"] += probe.unreadable
    del ballast
    return out


def check_worker_probe() -> dict[str, Any]:
    probed = worker_probe_self_test()
    check(
        "MEMORY",
        "the worker probe counts a child forked without exec "
        f"({probed['fork_no_exec_bytes'] >> 20} MiB for a 150 MiB child)",
        probed["fork_no_exec_bytes"] >= 150 << 20,
    )
    check(
        "MEMORY",
        f"the worker probe counts an exec'd child ({probed['exec_child_bytes'] >> 20} MiB for a "
        "150 MiB child)",
        probed["exec_child_bytes"] >= 150 << 20,
    )
    check(
        "MEMORY",
        "the worker probe counts a child whose command line changes on every sample "
        f"({probed['churning_child_bytes'] >> 20} MiB for a 150 MiB child)",
        probed["churning_child_bytes"] >= 150 << 20,
    )
    check(
        "MEMORY",
        "the worker probe does not read a 200 MiB parent's memory from spawn children in their "
        f"fork-to-exec window ({probed['spawn_bytes'] >> 20} MiB)",
        0 < probed["spawn_bytes"] < 100 << 20,
    )
    check(
        "MEMORY",
        "a live child whose status cannot be read (denied / no VmHWM) is recorded as unreadable "
        f"({probed['denied_unreadable']} / {probed['no_vmhwm_unreadable']} samples)",
        probed["denied_unreadable"] > 0 and probed["no_vmhwm_unreadable"] > 0,
    )
    check(
        "MEMORY",
        f"no child status was unreadable ({probed['unreadable']})",
        not probed["unreadable"],
    )
    return probed


def measure(
    total: int, work: Path, processes: int, planted_pairs: int, traced: bool = False
) -> dict[str, Any]:
    """One scan in this process: peak RSS above the baseline taken after the manifest is
    built (the caller's input, not the scan's), and the time. The peak is also split in two:
    FTF-0517's `verify_manifest`, which the scan runs first over the manifest the caller already
    holds, and the scan itself after it (high-water mark reset in between). It also reports the
    manifest's own size, the largest LSH bucket and the worker processes' peak RSS."""
    # The manifest's own size and verify_manifest's peak over it, in Python allocations
    # (tracemalloc: exact, where RSS deltas depend on what the allocator already holds).
    tracemalloc.start()
    manifest = manifest_of(total, planted_pairs)
    manifest_bytes = tracemalloc.get_traced_memory()[0]
    tracemalloc.reset_peak()
    ss._verify_manifest(manifest)
    verify_traced_peak = tracemalloc.get_traced_memory()[1] - manifest_bytes
    tracemalloc.stop()
    parts: dict[str, int] = {}
    verify, findings, semantic = ss._verify_manifest, ss._findings, ss._semantic

    def timed_verify(checked: Any) -> None:
        start = _status("VmRSS")
        verify(checked)
        parts["verify_peak_rss_bytes"] = _status("VmHWM") - start
        Path("/proc/self/clear_refs").write_text("5")
        parts["after_verify_baseline"] = _status("VmRSS")
        if traced:  # the scan's own Python allocations from here on (allocator-independent)
            tracemalloc.start()

    def sized_findings(scan: Any, *args: Any) -> Any:
        if traced:  # what pass 1 left allocated (the read-ahead window has drained)
            parts["pass1_retained_bytes"] = tracemalloc.get_traced_memory()[0]
        parts["largest_bucket"] = scan.db.execute(
            "SELECT coalesce(max(c), 0) FROM (SELECT count(*) AS c FROM band GROUP BY k)"
        ).fetchone()[0]
        return findings(scan, *args)

    def phased_semantic(scan: Any, *args: Any) -> Any:
        if not traced:
            return semantic(scan, *args)
        current, peak = tracemalloc.get_traced_memory()
        parts["traced_peak_before_semantic"] = peak
        tracemalloc.reset_peak()
        try:
            return semantic(scan, *args)
        finally:
            parts["semantic_peak_above_entry_bytes"] = tracemalloc.get_traced_memory()[1] - current

    setattr(ss, "_verify_manifest", timed_verify)  # noqa: B010 -- measurement hook
    setattr(ss, "_findings", sized_findings)  # noqa: B010 -- measurement hook
    setattr(ss, "_semantic", phased_semantic)  # noqa: B010 -- measurement hook
    # The start method the scan's pool is really created with (the worker-peak filter relies on
    # spawned workers exec'ing; a pool that forks would never be measured).
    pool_class = concurrent.futures.ProcessPoolExecutor
    start_methods: list[str] = []

    def recorded_pool(*args: Any, **kwargs: Any) -> Any:
        context = kwargs.get("mp_context")
        start_methods.append(
            context.get_start_method() if context is not None else mp.get_start_method()
        )
        return pool_class(*args, **kwargs)

    setattr(concurrent.futures, "ProcessPoolExecutor", recorded_pool)  # noqa: B010 -- hook
    workers = WorkerPeaks()
    workers.start()
    try:
        Path("/proc/self/clear_refs").write_text("5")
        before = _status("VmRSS")
        cpu_before = _cpu_seconds()
        started = time.monotonic()
        report = ss.detect_split_leakage_streaming(
            manifest,
            stream(total, planted_pairs),
            route=t18.ROUTE,
            work_dir=work,
            processes=processes,
        )
        seconds = time.monotonic() - started
        cpu = _cpu_seconds() - cpu_before
        baseline = parts.pop("after_verify_baseline")
        after_verify_peak = _status("VmHWM") - baseline
        if traced:
            parts["after_verify_traced_peak_bytes"] = max(
                parts.pop("traced_peak_before_semantic", 0), tracemalloc.get_traced_memory()[1]
            )
    finally:
        tracemalloc.stop()
        ss._verify_manifest, ss._findings, ss._semantic = verify, findings, semantic
        setattr(concurrent.futures, "ProcessPoolExecutor", pool_class)  # noqa: B010 -- hook
        worker_peak = workers.stop()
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
        "cpu_seconds": round(cpu, 1),
        "cpu_ms_per_record": round(cpu / (total + planted_pairs) * 1000, 3),
        "scan_peak_rss_bytes": max(
            parts["verify_peak_rss_bytes"], baseline - before + after_verify_peak
        ),
        "manifest_bytes": manifest_bytes,
        "verify_traced_peak_bytes": verify_traced_peak,
        "after_verify_peak_rss_bytes": after_verify_peak,
        "worker_peak_rss_bytes": worker_peak,
        "pool_start_methods": start_methods,
        "spawn_workers_seen": len(workers.spawn_workers),
        "unreadable_children": list(workers.unreadable),
        **parts,
    }


def measured_in_child(
    total: int,
    work: Path,
    processes: int,
    planted_pairs: int,
    duplicates: bool = False,
    traced: bool = False,
) -> dict[str, Any]:
    call = (
        f"m.measure_duplicates({total}, Path({str(work)!r}))"
        if duplicates
        else f"m.measure({total}, Path({str(work)!r}), {processes}, {planted_pairs}, {traced})"
    )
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


def memory(sizes: tuple[int, int], processes: int, work: Path) -> dict[str, Any]:
    """The two memory bounds, at two sizes with the same planted copies: peak <=
    max(verifier, base + c x largest bucket).
      - The scan after verification: with the largest bucket's term negligible (under 1/16 of
        SCAN_TRACED_SLACK_BYTES), its Python allocations (tracemalloc) peak less than
        SCAN_TRACED_SLACK_BYTES higher at the larger size; an O(N) term (a set, dict or list
        over the records) breaks it. Its RSS stays under SCAN_RSS_CEILING_BYTES.
      - FTF-0517's `verify_manifest`, which the scan runs first over the manifest the caller
        already holds: its peak is at most VERIFY_RATIO_LIMIT x the manifest's own size.
      - The worker processes: each worker's own peak grows less than WORKER_SLACK_BYTES."""
    probed = check_worker_probe()
    small, large = (measured_in_child(n, work, processes, 100, traced=True) for n in sizes)
    ran = all(m.get("status") == "leakage_found" for m in (small, large))
    check("MEMORY", f"both scans completed ({small.get('status')}, {large.get('status')})", ran)
    if ran:
        bucket_bytes = large["largest_bucket"] * BUCKET_MEMBER_BYTES
        check(
            "MEMORY",
            f"the largest LSH bucket ({small['largest_bucket']} -> {large['largest_bucket']} "
            f"members, {bucket_bytes} B at {BUCKET_MEMBER_BYTES} B each) is under 1/16 of the "
            "slack, so it cannot hide an O(N) term",
            bucket_bytes < SCAN_TRACED_SLACK_BYTES // 16,
        )
        grow = large["after_verify_traced_peak_bytes"] - small["after_verify_traced_peak_bytes"]
        check(
            "MEMORY",
            f"scan after verification, Python allocations (tracemalloc): {sizes[1]} records "
            f"peak {grow / 2**20:+.2f} MiB vs {sizes[0]} "
            f"({small['after_verify_traced_peak_bytes'] / 2**20:.2f} -> "
            f"{large['after_verify_traced_peak_bytes'] / 2**20:.2f} MiB, "
            f"{grow / (large['records'] - small['records']):+.1f} B per added record), "
            f"declared slack {SCAN_TRACED_SLACK_BYTES / 2**20:.0f} MiB",
            grow < SCAN_TRACED_SLACK_BYTES,
        )
        added = large["records"] - small["records"]
        for key, limit, label in (
            (
                "pass1_retained_bytes",
                PASS1_RETAINED_BYTES_PER_RECORD,
                "what pass 1 leaves allocated when pass 2 starts",
            ),
            (
                "semantic_peak_above_entry_bytes",
                SEMANTIC_BYTES_PER_RECORD,
                "pass 3's peak above its entry (declared: the partner counter, 8 B per record "
                "at its allocation)",
            ),
        ):
            per_record = (large[key] - small[key]) / added
            check(
                "MEMORY",
                f"{label}: {per_record:+.2f} B per added record ({small[key] / 2**20:.2f} -> "
                f"{large[key] / 2**20:.2f} MiB), limit {limit:.1f} B",
                per_record <= limit,
            )
        ceiling = max(r["after_verify_peak_rss_bytes"] for r in (small, large))
        check(
            "MEMORY",
            f"scan after verification, RSS (SQLite and the allocator included): peak "
            f"{small['after_verify_peak_rss_bytes'] >> 20} / "
            f"{large['after_verify_peak_rss_bytes'] >> 20} MiB, ceiling "
            f"{SCAN_RSS_CEILING_BYTES >> 20} MiB",
            ceiling < SCAN_RSS_CEILING_BYTES,
        )
        check(
            "MEMORY",
            f"the scan's pool starts its workers with spawn (start methods "
            f"{small['pool_start_methods']} / {large['pool_start_methods']}, spawned workers seen "
            f"{small['spawn_workers_seen']} / {large['spawn_workers_seen']} of {processes})",
            all(
                run["pool_start_methods"] == ["spawn"] and run["spawn_workers_seen"] >= processes
                for run in (small, large)
            ),
        )
        check(
            "MEMORY",
            "every child's status was readable while it ran "
            f"({small['unreadable_children']} / {large['unreadable_children']})",
            not small["unreadable_children"] and not large["unreadable_children"],
        )
        worker_grow = large["worker_peak_rss_bytes"] - small["worker_peak_rss_bytes"]
        check(
            "MEMORY",
            f"worker processes: {sizes[1]} records peak {worker_grow / 2**20:+.1f} MiB vs "
            f"{sizes[0]} ({small['worker_peak_rss_bytes'] >> 20} -> "
            f"{large['worker_peak_rss_bytes'] >> 20} MiB, each worker's own VmHWM), declared "
            f"slack {WORKER_SLACK_BYTES >> 20} MiB",
            processes > 1
            and small["worker_peak_rss_bytes"] > 0
            and worker_grow < WORKER_SLACK_BYTES,
        )
        for run in (small, large):
            ratio = run["verify_traced_peak_bytes"] / run["manifest_bytes"]
            check(
                "MEMORY",
                f"{run['records']} records: verify_manifest peak "
                f"{run['verify_traced_peak_bytes'] / 2**20:.1f} MiB is x{ratio:.2f} of the "
                f"manifest's own {run['manifest_bytes'] / 2**20:.1f} MiB "
                f"(limit x{VERIFY_RATIO_LIMIT})",
                ratio <= VERIFY_RATIO_LIMIT,
            )
    check("MEMORY", "no work directory is left behind", not any(work.iterdir()))
    return {
        "worker_probe": probed,
        "small": small,
        "large": large,
        "scan_traced_slack_bytes": SCAN_TRACED_SLACK_BYTES,
        "scan_rss_ceiling_bytes": SCAN_RSS_CEILING_BYTES,
        "verify_ratio_limit": VERIFY_RATIO_LIMIT,
        "pass1_retained_bytes_per_record": PASS1_RETAINED_BYTES_PER_RECORD,
        "semantic_bytes_per_record": SEMANTIC_BYTES_PER_RECORD,
    }


def duplicates(sizes: tuple[int, int], work: Path) -> dict[str, Any]:
    """One cross-role duplicate group at two sizes (route blocked, so the hash methods alone
    run): the walk stops at the finding limit, and
    the larger group peaks less than RSS_SLACK_BYTES higher (no list of all its pairs)."""
    small, large = (measured_in_child(n, work, 1, 0, duplicates=True) for n in sizes)
    for run in (small, large):
        check(
            "DUPLICATES",
            f"{run.get('records')} copies across roles: {run.get('status')}/"
            f"{run.get('reason_code')}, {run.get('findings')} findings, peak "
            f"{int(run.get('scan_peak_rss_bytes', 0)) >> 20} MiB",
            run.get("findings") == sl.DEFAULT_MAX_FINDINGS  # the walk stopped at the limit
            # the route is blocked on purpose (only the hash methods run): a change in route
            # semantics shows here
            and (run.get("status"), run.get("reason_code"))
            == ("blocked", "security_profile_route_blocked"),
        )
    if "scan_peak_rss_bytes" in small and "scan_peak_rss_bytes" in large:
        grow = large["scan_peak_rss_bytes"] - small["scan_peak_rss_bytes"]
        check(
            "DUPLICATES",
            f"{sizes[1]} copies peak {grow / 2**20:+.1f} MiB vs {sizes[0]} "
            f"(declared slack {RSS_SLACK_BYTES >> 20} MiB)",
            grow < RSS_SLACK_BYTES,
        )
    return {"small": small, "large": large}


def scale(sizes: tuple[int, int], processes: int, work: Path) -> dict[str, Any]:
    """Both sizes with the same processes: each finds its planted copies, and the time per
    record at the larger size is within TIME_RATIO_LIMIT of the smaller (the scan is linear)."""
    runs = []
    for total in sizes:
        planted_pairs = max(10, total // 10_000)
        result = measured_in_child(total, work, processes, planted_pairs)
        runs.append(result)
        check(
            "SCALE",
            f"{result.get('records')} records with {processes} processes: "
            f"{result.get('status')}, {result.get('seconds')} s wall, "
            f"{result.get('ms_per_record')} ms/record wall, "
            f"{result.get('cpu_ms_per_record')} CPU-ms/record, "
            f"peak {int(result.get('scan_peak_rss_bytes', 0)) >> 20} MiB",
            result.get("status") == "leakage_found",
        )
        check(
            "SCALE",
            f"every planted copy is found ({result.get('planted_found')}/{planted_pairs})",
            result.get("planted_found") == planted_pairs,
        )
    small, large = runs
    if "ms_per_record" in small and "ms_per_record" in large:
        ratio = large["ms_per_record"] / small["ms_per_record"]
        check(
            "SCALE",
            f"time per record is stable: {large['records']} vs {small['records']} records "
            f"x{ratio:.2f} (limit x{TIME_RATIO_LIMIT})",
            ratio <= TIME_RATIO_LIMIT,
        )
    if "cpu_ms_per_record" in small and "cpu_ms_per_record" in large:
        cpu_ratio = large["cpu_ms_per_record"] / small["cpu_ms_per_record"]
        check(
            "SCALE",
            f"CPU time per record is stable: {large['records']} vs {small['records']} records "
            f"x{cpu_ratio:.2f} (limit x{CPU_RATIO_LIMIT})",
            cpu_ratio <= CPU_RATIO_LIMIT,
        )
    return {
        "runs": runs,
        "time_ratio_limit": TIME_RATIO_LIMIT,
        "cpu_ratio_limit": CPU_RATIO_LIMIT,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--equivalence", action="store_true")
    parser.add_argument("--planted", type=int, default=0)
    parser.add_argument("--memory", default="")
    parser.add_argument("--scale", default="")
    parser.add_argument("--duplicates", default="")
    parser.add_argument("--processes", type=int, default=ss.available_cpus())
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
            results["memory"] = memory((a, b), args.processes, work)
        if args.duplicates:
            a, b = (int(x) for x in args.duplicates.split(","))
            results["duplicates"] = duplicates((a, b), work)
        if args.scale:
            a, b = (int(x) for x in args.scale.split(","))
            results["scale"] = scale((a, b), args.processes, work)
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
