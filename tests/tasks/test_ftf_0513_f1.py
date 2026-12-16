"""FTF-0513-F1 negative-test proof: the streaming split leakage scan returns the in-memory
scan's report, with bounded memory and a private, always-removed work directory.

Run: `uv run python3 tests/tasks/test_ftf_0513_f1.py` (no database, no object store).

EQUAL     every certified FTF-0518 fixture this proof replays (each `detect_split_leakage` call
          in the replayed FTF-0518 tests is also run through `detect_split_leakage_streaming`, with
          gives the same report (body and `report_sha256`) or the same error; FTF-0513's faster
          `_minhash_signature` is bit-identical to its original per-shingle formula, so the
          FTF-0513 fixtures' candidates are unchanged.
PLANTED   a seeded corpus with planted cross-role near-duplicates (Jaccard 0.5-0.95, token
          reorders, structural twins, same-role decoys, a prior campaign): the same report, and
          every planted pair above the thresholds is found.
SPLIT     `processes=2` gives the same report as `processes=1`.
DISK      the work directory is created 0700 inside `work_dir`, the spill file is unlinked while
          open, the directory is gone after success and after a failure mid-pass, one left by a
          killed scan is removed by the next scan, a shared or group/world-writable `work_dir`
          is refused, and no query needs a temporary B-tree.
NEGATIVE  a dropped pair, a wrong partner cap and a broken signature are each caught by the
          comparison (the proof can fail).
The heavy run (every FTF-0518 / FTF-0519 test, the 20k planted corpus, peak RSS at 10k vs 100k
records and the 1M timing) is tests/performance/split_leakage_streaming_test.py.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import os
import random
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for extra in (ROOT, ROOT / "apps" / "api", ROOT / "tests" / "tasks"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import test_ftf_0518 as t18  # noqa: E402
from workers.data import near_duplicate_detector as nd  # noqa: E402
from workers.data import split_leakage_detector as sl  # noqa: E402
from workers.data import streaming_split_leakage as ss  # noqa: E402

FAILURES: list[str] = []
_IN_MEMORY = sl.detect_split_leakage


def check(criterion_id: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{criterion_id}] {description}")


@contextlib.contextmanager
def private_dir() -> Iterator[Path]:
    base = Path(
        tempfile.mkdtemp(prefix="ftf-0513-f1-", dir=os.environ.get("RUNNER_TEMP") or Path.home())
    )
    base.chmod(0o700)
    try:
        yield base
    finally:
        for path in sorted(base.rglob("*"), reverse=True):
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()
        base.rmdir()


def outcome(call: Callable[[], sl.LeakageReport]) -> tuple[str, Any]:
    try:
        report = call()
    except Exception as exc:  # noqa: BLE001 -- the error type is the outcome
        return "raise", type(exc).__name__
    return "report", (sl.report_body(report), report.report_sha256)


class Comparator:
    """Wraps `sl.detect_split_leakage`: every call also runs the streaming scan with each
    and records any difference."""

    def __init__(self, work: Path) -> None:
        self.work = work
        self.calls = self.reports = 0
        self.differences: list[str] = []

    def __call__(self, manifest: Any, records: Any, **kwargs: Any) -> sl.LeakageReport:
        kept: list[sl.LeakageReport] = []

        def in_memory() -> sl.LeakageReport:
            kept.append(_IN_MEMORY(manifest, records, **kwargs))
            return kept[0]

        want = outcome(in_memory)
        stream = iter(records) if isinstance(records, list | tuple) else records
        got = outcome(
            lambda: ss.detect_split_leakage_streaming(
                manifest, stream, work_dir=self.work, **kwargs
            )
        )
        if got != want:
            self.differences.append(f"{summary(want)} != {summary(got)}")
        self.calls += 1
        self.reports += want[0] == "report"
        return kept[0] if kept else _IN_MEMORY(manifest, records, **kwargs)


def summary(result: tuple[str, Any]) -> str:
    if result[0] == "raise":
        return f"raise {result[1]}"
    body = result[1][0]
    return f"{body['status']}/{body['reason_code']}/{len(body['findings'])} findings"


@contextlib.contextmanager
def comparing(work: Path) -> Iterator[Comparator]:
    comparator = Comparator(work)
    sl.detect_split_leakage = comparator
    t18.FAILURES.clear()
    try:
        yield comparator
    finally:
        sl.detect_split_leakage = _IN_MEMORY


# --------------------------------------------------------------------------------- EQUAL

REPLAYED_0518 = (
    "test_each_method_detects_its_seeded_pair",
    "test_same_role_pairs_are_not_cross_role_leakage",
    "test_ftf_0512_f1_digit_like_pairs_are_not_false_leakage",
    "test_findings_name_both_records_and_reason",
    "test_previous_campaigns",
    "test_consumed_final_reuse",
    "test_group_keys_across_roles",
    "test_route_profile_matrix",
    "test_internal_route_scores_use_the_configured_thresholds",
    "test_semantic_saturation_is_not_clear",
    "test_saturation_counts_both_sides_of_a_pair",
    "test_saturation_counts_the_lowest_position_hub",
    "test_tampered_inputs_fail_closed",
    "test_finding_limit_is_blocked_not_truncated_silently",
    "test_determinism_order_and_hash_seed",
    "test_prior_sources_are_only_compared_with_current_records",
    "test_group_findings_are_bounded_and_deduplicated",
)


def part_equal(work: Path) -> None:
    with comparing(work) as comparator:
        for name in REPLAYED_0518:
            getattr(t18, name)()
    check("EQUAL", f"the replayed FTF-0518 tests still pass ({t18.FAILURES[:2]})", not t18.FAILURES)
    check(
        "EQUAL",
        f"{comparator.calls} FTF-0518 scans ({comparator.reports} reports) were compared",
        comparator.calls >= 60 and comparator.reports >= 40,
    )
    check(
        "EQUAL",
        f"streaming == in-memory on every replayed FTF-0518 scan "
        f"({comparator.differences[:3]})",
        not comparator.differences,
    )
    check("EQUAL", "no work directory is left behind", not any(work.iterdir()))

    # FTF-0513's signature, rewritten to run its loop in C, is its original formula bit for bit.
    rng = random.Random(5131)
    sets: list[frozenset[str]] = [frozenset()] + [
        nd._char_ngrams(" ".join(sentence(rng, rng.randrange(1, 120)))) for _ in range(300)
    ]
    sets += [frozenset({"\u00e9t\u00e9 ", "\U0001f600abc", "a"}), frozenset({"x" * 5})]
    same = [nd._minhash_signature(shingles) == original_signature(shingles) for shingles in sets]
    check(
        "EQUAL",
        f"_minhash_signature == FTF-0513's original formula ({same.count(False)} differ)",
        all(same),
    )

    # The features the streaming scan rebuilds from its spilled parts are the extracted ones.
    contents: list[dict[str, Any]] = [
        dict(t18.synthetic_record(i, " ".join(sentence(rng, 1 + i % 40))).content)
        for i in range(60)
    ]
    contents.append(
        {
            "messages": [
                {"role": "system", "content": [{"type": "text", "text": "Be  BRIEF."}]},
                {"role": "user", "content": [{"type": "text", "text": "Order 42 status?"}]},
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Checking."}],
                    "tool_calls": [{"name": "lookup_order"}, {"name": "notify"}],
                },
                {"role": "tool", "content": [{"type": "json", "json": {"ok": True}}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Shipped 3 days ago"}]},
            ],
            "metadata": {},
        }
    )
    rebuilt_differs = 0
    for content in contents:
        extracted = nd._extract_features(content)
        rebuilt = nd._features_from_parts(
            extracted.normalized_text,
            extracted.user_goal,
            extracted.tool_sequence,
            extracted.output_template,
        )
        rebuilt_differs += rebuilt != extracted
    check(
        "EQUAL",
        f"features rebuilt from the spilled parts == extracted ({rebuilt_differs} differ)",
        rebuilt_differs == 0 and len(contents) == 61,
    )


def original_signature(shingles: frozenset[str]) -> tuple[int, ...]:
    """FTF-0513's `_minhash_signature` as certified (commit before FTF-0513-F1)."""
    if not shingles:
        return tuple(0 for _ in range(nd._MINHASH_FUNCTIONS))
    signature: list[int] = []
    for salt in range(nd._MINHASH_FUNCTIONS):
        salt_bytes = salt.to_bytes(4, "big")
        signature.append(
            min(
                int.from_bytes(
                    hashlib.blake2b(salt_bytes + shingle.encode("utf-8")).digest()[:8], "big"
                )
                for shingle in shingles
            )
        )
    return tuple(signature)


# ------------------------------------------------------------------------------- PLANTED

WORDS = [f"{a}{b}" for a in ("ka", "lo", "mi", "ne", "pu", "ri", "so", "tu") for b in "aeiouxyz"]


def sentence(rng: random.Random, n: int) -> list[str]:
    return [rng.choice(WORDS) + str(rng.randrange(40)) for _ in range(n)]


def planted_corpus(
    total: int, planted: int, seed: int
) -> tuple[Any, list[sl.LeakageRecord], tuple[Any, ...], set[frozenset[str]]]:
    """`total` unrelated records plus `planted` cross-role pairs at decreasing similarity, a few
    same-role decoys and a prior final suite holding copies of some current records."""
    rng = random.Random(seed)
    placed: list[tuple[sl.LeakageRecord, str, tuple[str, ...]]] = []
    roles = ("train", "validation", "development_eval", "final_qualification")
    for i in range(total):  # background: unrelated records of varying length
        words = " ".join(
            hashlib.sha256(b"%d-%d-%d" % (seed, i, j)).hexdigest()[:8]
            for j in range(rng.randrange(20, 90))
        )
        placed.append((t18.synthetic_record(i, words), rng.choice(roles), (f"g{i}",)))
    expected: set[frozenset[str]] = set()
    for p in range(planted):
        a_i, b_i = 2 * p, 2 * p + 1
        base = sentence(rng, 60)
        kind = p % 4
        if kind == 0:  # character-level edit, Jaccard ~0.5-0.95
            other = list(base)
            for k in rng.sample(range(len(other)), int(len(other) * (0.02 + 0.3 * rng.random()))):
                other[k] = rng.choice(WORDS) + "q"
        elif kind == 1:  # token reorder
            other = list(base)
            rng.shuffle(other)
        elif kind == 2:  # identical text, so every semantic method fires
            other = list(base)
        else:  # same role: a decoy that is never a finding
            other = list(base)
        role_a = "train"
        role_b = "train" if kind == 3 else "final_qualification"
        a = t18.synthetic_record(10_000_000 + a_i, " ".join(base))
        b = t18.synthetic_record(10_000_000 + b_i, " ".join(other))
        placed.append((a, role_a, (f"pa{p}",)))
        placed.append((b, role_b, (f"pb{p}",)))
        if kind == 2:
            expected.add(frozenset({a.record_id, b.record_id}))
    prior_records = [
        dataclasses.replace(placed[i][0], record_id=f"old-{i}") for i in range(0, total, 97)
    ]
    prior = (t18.prior_source("campaign-0", "final_qualification", prior_records),)
    manifest, records = t18.split(placed)
    return manifest, records, prior, expected


def part_planted(work: Path) -> None:
    manifest, records, prior, expected = planted_corpus(300, 60, 513)
    want = _IN_MEMORY(manifest, records, prior_sources=prior, route=t18.ROUTE)
    got = ss.detect_split_leakage_streaming(
        manifest, iter(records), prior_sources=prior, route=t18.ROUTE, work_dir=work
    )
    check(
        "PLANTED",
        f"the planted corpus gives the same report ({want.status}/{want.reason_code}, "
        f"{len(want.findings)} findings vs {got.status}/{got.reason_code}, {len(got.findings)})",
        sl.report_body(want) == sl.report_body(got) and want.report_sha256 == got.report_sha256,
    )
    semantic = {
        frozenset({f.record_id_a, f.record_id_b})
        for f in got.findings
        if f.method in sl.SEMANTIC_METHODS
    }
    check("PLANTED", "semantic findings exist in the planted corpus", len(semantic) >= 20)
    found = {frozenset({f.record_id_a, f.record_id_b}) for f in got.findings}
    check(
        "PLANTED",
        f"every planted identical-text pair is found ({len(expected & found)}/{len(expected)})",
        len(expected) >= 10 and expected <= found,
    )
    prior_hits = [f for f in got.findings if f.prior_source_label == "campaign-0"]
    check("PLANTED", "the prior campaign's copies are found", len(prior_hits) >= 3)

    two = ss.detect_split_leakage_streaming(
        manifest, iter(records), prior_sources=prior, route=t18.ROUTE, work_dir=work, processes=2
    )
    check(
        "SPLIT",
        "processes=2 gives the same report as processes=1",
        two.report_sha256 == got.report_sha256 and sl.report_body(two) == sl.report_body(got),
    )


# ---------------------------------------------------------------------------------- DISK


def part_disk(work: Path) -> None:
    manifest, records, prior, _ = planted_corpus(40, 6, 7)
    seen: dict[str, Any] = {}
    original = ss._Scan.__init__

    def spy(self: Any, directory: Path) -> None:
        original(self, directory)
        seen["mode"] = directory.stat().st_mode & 0o777
        seen["parent"] = directory.parent
        seen["listing"] = sorted(p.name for p in directory.iterdir())
        seen["spill_links"] = os.fstat(self.spill_fd).st_nlink

    ss._Scan.__init__ = spy  # type: ignore[method-assign]
    try:
        ss.detect_split_leakage_streaming(manifest, iter(records), route=t18.ROUTE, work_dir=work)
    finally:
        ss._Scan.__init__ = original  # type: ignore[method-assign]
    check(
        "DISK",
        f"the scan directory is 0700 ({oct(seen.get('mode', 0))})",
        seen.get("mode") == 0o700,
    )
    check("DISK", "the scan directory is inside work_dir", seen.get("parent") == work)
    check(
        "DISK",
        f"only the database is visible, the spill file unlinked while open {seen.get('listing')}",
        seen.get("listing") == ["scan.sqlite3"] and seen.get("spill_links") == 0,
    )
    check("DISK", "nothing is left after a scan", not any(work.iterdir()))

    def poisoned() -> Iterator[sl.LeakageRecord]:
        yield from records[:20]
        raise RuntimeError("source failed mid-pass")

    try:
        ss.detect_split_leakage_streaming(manifest, poisoned(), route=t18.ROUTE, work_dir=work)
        failed = False
    except RuntimeError:
        failed = True
    check("DISK", "a source failure mid-pass propagates", failed)
    check("DISK", "nothing is left after a failure mid-pass", not any(work.iterdir()))

    # A scan killed mid-pass leaves its directory; the next scan in work_dir removes it.
    child = subprocess.Popen(
        [sys.executable, __file__, "--hang", str(work)],
        stdout=subprocess.PIPE,
        text=True,
        cwd=ROOT,
    )
    assert child.stdout is not None
    line = child.stdout.readline().strip()
    left = list(work.iterdir())
    child.send_signal(signal.SIGKILL)
    child.wait(timeout=30)
    check(
        "DISK",
        f"the killed scan was mid-pass with its directory present ({line})",
        line == "mid-pass" and len(left) == 1,
    )
    check(
        "DISK",
        "the killed scan's directory survives the kill",
        [p for p in left if p.exists()] == left,
    )
    ss.detect_split_leakage_streaming(manifest, iter(records), route=t18.ROUTE, work_dir=work)
    check("DISK", "the next scan removes the killed scan's directory", not any(work.iterdir()))

    for label, bad in (
        ("the shared temporary directory", Path(tempfile.gettempdir())),
        ("a missing directory", work / "missing"),
    ):
        check("DISK", f"{label} is refused as work_dir", refused(manifest, records, bad))
    loose = work / "loose"
    loose.mkdir()
    for mode in (0o777, 0o770):
        loose.chmod(mode)
        check("DISK", f"a {oct(mode)} work_dir is refused", refused(manifest, records, loose))
    loose.chmod(0o700)
    check("DISK", "a 0700 work_dir is accepted", not refused(manifest, records, loose))
    loose.rmdir()

    # No query sorts into a temporary B-tree (they would spill outside work_dir).
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        scan = ss._Scan(Path(scratch))
        try:
            plans = []
            for table in ("h_raw", "h_norm", "h_text", "h_group", "band"):
                plans += scan.db.execute(
                    f"EXPLAIN QUERY PLAN SELECT k, pos FROM {table} ORDER BY k, pos"  # noqa: S608
                ).fetchall()
            for query in (
                "SELECT a, b FROM pair ORDER BY a, b",
                "SELECT pos, code FROM issue ORDER BY pos, code",
                "SELECT pos FROM near_issue ORDER BY pos",
                "SELECT off, len FROM rec WHERE pos = 1",
                "SELECT pos, role, grp FROM assign WHERE rid = 'x'",
                "SELECT role_index, rid, grp FROM ranked ORDER BY role_index, rid",
            ):
                plans += scan.db.execute(f"EXPLAIN QUERY PLAN {query}").fetchall()
        finally:
            scan.close()
    text = " ".join(str(row[-1]) for row in plans)
    check("DISK", f"no query uses a temporary B-tree ({text[:120]})", "TEMP B-TREE" not in text)
    source = Path(ss.__file__).read_text(encoding="utf-8")
    check(
        "DISK",
        "the module logs nothing (no logging, print or warnings)",
        "import logging" not in source and "print(" not in source and "warnings" not in source,
    )


def part_cpus(work: Path) -> None:
    """`available_cpus`: the affinity, capped by a cgroup v2 quota in whole CPUs, at least 1."""
    affinity = len(os.sched_getaffinity(0))
    cases = (
        ("max 100000", affinity),
        ("50000 100000", 1),
        ("100000 100000", 1),
        ("250000 100000", min(affinity, 2)),
        ("not a quota", affinity),
    )
    for text, want in cases:
        cpu_max = work / "cpu.max"
        cpu_max.write_text(text)
        got = ss.available_cpus(cpu_max)
        cpu_max.unlink()
        check("CPUS", f"cpu.max {text!r} -> {got} processes (want {want})", got == want)
    check("CPUS", "no cpu.max file -> the affinity", ss.available_cpus(work / "none") == affinity)


def refused(manifest: Any, records: list[sl.LeakageRecord], work_dir: Path) -> bool:
    try:
        ss.detect_split_leakage_streaming(
            manifest, iter(records), route=t18.ROUTE, work_dir=work_dir
        )
    except sl.LeakageEngineError:
        return True
    return False


def hang(work: Path) -> None:
    """Child of the kill check: starts a scan and stops mid-pass until killed."""
    manifest, records, _, _ = planted_corpus(40, 6, 7)

    def slow() -> Iterator[sl.LeakageRecord]:
        yield from records[:10]
        print("mid-pass", flush=True)
        time.sleep(600)
        yield from records[10:]

    ss.detect_split_leakage_streaming(manifest, slow(), route=t18.ROUTE, work_dir=work)


# ------------------------------------------------------------------------------ NEGATIVE


def part_negative(work: Path) -> None:
    """The comparison is able to fail: three broken variants of the streaming scan differ."""
    manifest, records, prior, _ = planted_corpus(120, 30, 99)
    want = _IN_MEMORY(manifest, records, prior_sources=prior, route=t18.ROUTE)

    def differs(patch: Callable[[], Callable[[], None]], **kwargs: Any) -> bool:
        undo = patch()
        try:
            got = ss.detect_split_leakage_streaming(
                manifest,
                iter(records),
                prior_sources=prior,
                route=t18.ROUTE,
                work_dir=work,
                **kwargs,
            )
        finally:
            undo()
        return sl.report_body(got) != sl.report_body(want)

    def drop_last_pair() -> Callable[[], None]:
        original = ss._Scan.groups

        def fewer(self: Any, table: str) -> Iterator[list[int]]:
            groups = list(original(self, table))
            yield from (groups[:-1] if table == "h_raw" else groups)

        ss._Scan.groups = fewer  # type: ignore[method-assign]
        return lambda: setattr(ss._Scan, "groups", original)

    def scattering_signature() -> Callable[[], None]:
        original = nd._minhash_signature
        fresh = random.Random(1)

        def scatter(shingles: frozenset[str]) -> tuple[int, ...]:
            return tuple(fresh.getrandbits(63) for _ in range(nd._MINHASH_FUNCTIONS))

        nd._minhash_signature = scatter
        return lambda: setattr(nd, "_minhash_signature", original)

    check("NEGATIVE", "dropping one exact-hash group is caught", differs(drop_last_pair))
    check(
        "NEGATIVE",
        "a signature that never buckets near-duplicates together is caught",
        differs(scattering_signature),
    )
    capped = ss.detect_split_leakage_streaming(
        manifest,
        iter(records),
        prior_sources=prior,
        route=t18.ROUTE,
        work_dir=work,
        max_semantic_partners=1,
    )
    check(
        "NEGATIVE",
        "a different partner cap is caught (and saturates)",
        sl.report_body(capped) != sl.report_body(want)
        and capped.reason_code == "semantic_scan_saturated",
    )


def main() -> None:
    if sys.argv[1:2] == ["--hang"]:
        hang(Path(sys.argv[2]))
        return
    with private_dir() as work:
        for part in (part_equal, part_planted, part_disk, part_negative, part_cpus):
            started = time.monotonic()
            part(work)
            print(f"{part.__name__}: {time.monotonic() - started:.1f}s", flush=True)
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print("FTF-0513-F1 streaming split leakage: all checks passed")


if __name__ == "__main__":
    main()
