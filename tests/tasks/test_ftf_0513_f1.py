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
import fcntl
import hashlib
import itertools
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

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

    # Pass 1's per-record analysis: malformed content is not near-valid (no bands, nothing
    # spilled, an issue on the text-hash path too); valid content has 16 bands and its parts.
    good = t18.synthetic_record(1, "a valid record with enough words to shingle").content
    bad = ss._analyse({"messages": "not a list", "metadata": {}}, "0" * 64, "0" * 64)
    fine = ss._analyse(good, "0" * 64, "x")
    check(
        "EQUAL",
        f"malformed content: not near-valid, no bands, nothing spilled ({bad.near_valid})",
        bad.near_valid is False and bad.bands == () and bad.parts is None and bad.text_hash is None,
    )
    check(
        "EQUAL",
        "valid content: near-valid, 16 bands, its parts spilled; a bad hash is flagged",
        fine.near_valid is True
        and len(fine.bands) == 16
        and fine.parts is not None
        and fine.raw_valid
        and not fine.normalized_valid
        and fine.exact_codes == ("invalid_hash",),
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
        probe = os.open(directory / ".lock", os.O_RDONLY)
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen["locked"] = False
        except BlockingIOError:
            seen["locked"] = True
        finally:
            os.close(probe)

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
        f"only the lock and the database are visible, the spill file unlinked while open "
        f"{seen.get('listing')}",
        seen.get("listing") == [".lock", "scan.sqlite3"] and seen.get("spill_links") == 0,
    )
    check("DISK", "the scan holds its directory's lock while it runs", seen.get("locked") is True)
    check("DISK", "nothing is left after a scan", not any(work.iterdir()))
    before_fds = sorted(os.listdir("/proc/self/fd"))
    ss.detect_split_leakage_streaming(manifest, iter(records), route=t18.ROUTE, work_dir=work)
    after_fds = sorted(os.listdir("/proc/self/fd"))
    check(
        "DISK",
        f"a scan closes every file it opened ({len(before_fds)} -> {len(after_fds)} descriptors)",
        after_fds == before_fds,
    )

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
    # A scan that starts while another is running leaves the running scan's directory alone.
    ss.detect_split_leakage_streaming(manifest, iter(records), route=t18.ROUTE, work_dir=work)
    live_kept = list(work.iterdir()) == left
    child.send_signal(signal.SIGKILL)
    child.wait(timeout=30)
    check(
        "DISK",
        f"the killed scan was mid-pass with its directory present ({line})",
        line == "mid-pass" and len(left) == 1,
    )
    check("DISK", "a concurrent scan does not remove a running scan's directory", live_kept)
    check(
        "DISK",
        "the killed scan's directory survives the kill",
        [p for p in left if p.exists()] == left,
    )
    ss.detect_split_leakage_streaming(manifest, iter(records), route=t18.ROUTE, work_dir=work)
    check("DISK", "the next scan removes the killed scan's directory", not any(work.iterdir()))

    # Not removed by the sweep: a link named like a scan directory, and a scan directory without
    # a lock file yet (a scan starting up).
    target = work / "elsewhere"
    target.mkdir()
    (target / "keep").write_text("x")
    (target / ".lock").write_text("")  # a free lock: the worst case for a link
    link = work / "split-leakage-link"
    link.symlink_to(target)
    starting = work / "split-leakage-starting"
    starting.mkdir()
    ss.detect_split_leakage_streaming(manifest, iter(records), route=t18.ROUTE, work_dir=work)
    check(
        "DISK",
        "the sweep removes nothing through a link and leaves a directory without a lock",
        (target / "keep").exists()
        and (target / ".lock").exists()
        and link.is_symlink()
        and starting.is_dir(),
    )
    link.unlink(missing_ok=True)
    shutil.rmtree(starting, ignore_errors=True)
    shutil.rmtree(target, ignore_errors=True)

    real_euid = os.geteuid
    os.geteuid = lambda: real_euid() + 1
    try:
        check(
            "DISK", "a work_dir owned by another user is refused", refused(manifest, records, work)
        )
    finally:
        os.geteuid = real_euid
    check(
        "DISK",
        "a work_dir given as a string is refused with the engine's error",
        refused(manifest, records, str(work)),  # type: ignore[arg-type]
    )
    plain_file = work / "a-file"
    plain_file.write_text("x")
    plain_file.chmod(0o600)
    check("DISK", "a regular file is refused as work_dir", refused(manifest, records, plain_file))
    plain_file.unlink()
    for processes in (1, 64):  # accepted: the scan gets as far as the (empty) record stream
        try:
            ss.detect_split_leakage_streaming(
                manifest, iter(()), route=t18.ROUTE, work_dir=work, processes=processes
            )
            message = ""
        except sl.LeakageEngineError as exc:
            message = str(exc)
        check(
            "DISK",
            f"processes={processes} is accepted ({message[:40]})",
            message.startswith("records must be"),
        )
    for processes in (0, 65, True):
        check(
            "DISK",
            f"processes={processes!r} is refused",
            refused(manifest, records, work, processes=processes),
        )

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
            # The scan's fixed memory base: a 16 MiB page cache, no memory-mapped file.
            cache = scan.db.execute("PRAGMA cache_size").fetchone()[0]
            mapped = scan.db.execute("PRAGMA mmap_size").fetchone()[0]
        finally:
            scan.close()
    check("MEMORY", f"SQLite page cache is 16 MiB (cache_size {cache})", cache == -16384)
    check("MEMORY", f"SQLite maps no file into memory (mmap_size {mapped})", mapped == 0)
    text = " ".join(str(row[-1]) for row in plans)
    check("DISK", f"no query uses a temporary B-tree ({text[:120]})", "TEMP B-TREE" not in text)
    source = Path(ss.__file__).read_text(encoding="utf-8")
    check(
        "DISK",
        "the module logs nothing (no logging, print or warnings)",
        "import logging" not in source and "print(" not in source and "warnings" not in source,
    )


# ---------------------------------------------------------------------------------- FUZZ

FUZZ_SEEDS = 300
CAPS = (1, 2, 3, 5, 200)
LIMITS = (1, 2, 3, 7, 50, 100_000)
KEYS = ("k", "é-key", "nul\x00key", "😀", "K")


def fuzz_content(rng: random.Random, words: list[str], kind: int) -> dict[str, Any]:
    text = " ".join(words)
    if kind == 0:  # assistant only: no user goal, no tool calls
        messages = [{"role": "assistant", "content": [{"type": "text", "text": text}]}]
    elif kind == 1:  # a tool trace
        messages = [
            {"role": "user", "content": [{"type": "text", "text": text[:40]}]},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "calling"}],
                "tool_calls": [
                    {"id": "c1", "name": rng.choice(("lookup", "notify")), "arguments": {}}
                ],
            },
            {"role": "assistant", "content": [{"type": "text", "text": f"done {len(words)}"}]},
        ]
    else:
        messages = [
            {"role": "user", "content": [{"type": "text", "text": text}]},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
        ]
    return {"messages": messages, "metadata": {}}


def fuzz_case(seed: int) -> tuple[Any, list[sl.LeakageRecord], tuple[Any, ...], dict[str, Any]]:
    """A small corpus of clustered near-duplicates across roles with every awkward input the
    scan handles: shared and malformed hashes, malformed content, assistant-only and tool-trace
    contents, non-ASCII and NUL group keys, prior sources out of label and id order."""
    rng = random.Random(seed)
    bases = [sentence(rng, rng.randrange(3, 30)) for _ in range(rng.randrange(1, 5))]
    records: list[sl.LeakageRecord] = []
    placed: list[tuple[sl.LeakageRecord, str, tuple[str, ...]]] = []
    roles = ("train", "validation", "development_eval", "final_qualification")
    dirty = rng.random() < 0.5  # half the corpora carry malformed hashes or content

    def make(rid: str) -> sl.LeakageRecord:
        words = list(rng.choice(bases))
        for k in range(len(words)):
            if rng.random() < 0.15:
                words[k] = rng.choice(WORDS)
        content: Any = fuzz_content(rng, words, rng.randrange(4))
        if dirty and rng.random() < 0.06:
            content = {"messages": "not a list", "metadata": {}}
        raw = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        normalized = hashlib.sha256((raw + "n").encode()).hexdigest()
        if records and rng.random() < 0.15:  # shares another record's hashes
            other = rng.choice(records)
            raw, normalized = other.record_sha256, rng.choice((normalized, other.normalized_sha256))
        roll = rng.random() if dirty else 1.0
        if roll < 0.05:
            raw = ""
        elif roll < 0.1:
            normalized = "XYZ"
        elif roll < 0.13:
            raw = raw.upper()
        keys = tuple(sorted({rng.choice(KEYS) for _ in range(rng.randrange(3))}))
        record = sl.LeakageRecord(
            record_id=rid,
            content=content,
            record_sha256=raw,
            normalized_sha256=normalized,
            group_keys=keys,
        )
        records.append(record)
        return record

    for i in range(rng.randrange(4, 41)):
        placed.append((make(f"r{rng.randrange(10**6)}-{i}"), rng.choice(roles), (f"g{i}",)))
    prior = []
    for label in rng.sample(("zeta", "alpha", "mid", "beta"), rng.randrange(4)):
        members = [make(f"{label}-{rng.randrange(10**6)}-{j}") for j in range(rng.randrange(1, 6))]
        rng.shuffle(members)
        prior.append(
            t18.prior_source(
                label, rng.choice(("development_eval", "final_qualification")), members
            )
        )
    manifest, current = t18.split(placed)
    options = {
        "route": t18.ROUTE if rng.random() < 0.8 else t18.BLOCKED_ROUTE,
        "max_semantic_partners": rng.choice(CAPS),
        "max_findings": rng.choice(LIMITS),
    }
    return manifest, current, tuple(prior), options


def semantic_limit_corpus() -> list[tuple[sl.LeakageRecord, str, tuple[str, ...]]]:
    """12 near-identical texts and 4 tool traces (same goal, tools and answer, near-identical
    long text, so both the threshold methods and the structural match fire on a trace pair)
    across all four roles. Each record has its own words (so its own text hash), its own hashes
    and its own group key."""
    rng = random.Random(4242)
    base = sentence(rng, 40)
    roles = ("train", "validation", "development_eval", "final_qualification")
    placed: list[tuple[sl.LeakageRecord, str, tuple[str, ...]]] = []
    for i in range(12):
        words = [*base, f"only{chr(97 + i)}word"]
        placed.append((t18.synthetic_record(900 + i, " ".join(words)), roles[i % 4], (f"s{i}",)))
    for i in range(4):
        content = {
            "messages": [
                {
                    "role": "system",
                    "content": [{"type": "text", "text": f"{' '.join(base)} desk{chr(97 + i)}"}],
                },
                {"role": "user", "content": [{"type": "text", "text": "where is my order"}]},
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "checking"}],
                    "tool_calls": [{"id": "c1", "name": "lookup_order", "arguments": {}}],
                },
                {"role": "assistant", "content": [{"type": "text", "text": "it shipped"}]},
            ],
            "metadata": {},
        }
        canonical = json.dumps(content, sort_keys=True)
        record = sl.LeakageRecord(
            record_id=f"trace{i}",
            content=content,
            record_sha256=hashlib.sha256(("raw" + canonical).encode()).hexdigest(),
            normalized_sha256=hashlib.sha256(canonical.encode()).hexdigest(),
        )
        placed.append((record, roles[i], (f"t{i}",)))
    return placed


def fuzz_outcomes(seed: int, work: Path) -> tuple[tuple[str, Any], tuple[str, Any]]:
    manifest, current, prior, options = fuzz_case(seed)
    want = outcome(lambda: _IN_MEMORY(manifest, current, prior_sources=prior, **options))
    got = outcome(
        lambda: ss.detect_split_leakage_streaming(
            manifest, iter(current), prior_sources=prior, work_dir=work, **options
        )
    )
    return want, got


def part_fuzz(work: Path) -> None:
    """Seeded randomized differential: streaming == in-memory (body and report_sha256)."""
    differing: list[int] = []
    reasons: set[str | None] = set()
    for seed in range(FUZZ_SEEDS):
        want, got = fuzz_outcomes(seed, work)
        if got != want:
            differing.append(seed)
        if want[0] == "report":
            reasons.add(want[1][0]["reason_code"])
    check(
        "FUZZ",
        f"{FUZZ_SEEDS} seeded corpora: streaming == in-memory (differing seeds {differing[:5]})",
        not differing,
    )
    wanted = {
        None,
        "invalid_input",
        "security_profile_route_blocked",
        "semantic_scan_saturated",
        "finding_limit_exceeded",
    }
    check(
        "FUZZ",
        f"the corpora reach every outcome ({sorted(map(str, reasons))})",
        wanted <= reasons,
    )

    # The finding limit inside the semantic stage: near-duplicates whose raw, normalized and
    # text hashes and group keys all differ, so every finding is semantic or structural, at every
    # limit from 1 to past the total.
    semantic_corpus = semantic_limit_corpus()
    manifest, current = t18.split(semantic_corpus)
    total = len(_IN_MEMORY(manifest, current, route=t18.ROUTE).findings)
    differing_limits = []
    for limit in range(1, total + 2):
        options: dict[str, Any] = {"route": t18.ROUTE, "max_findings": limit}
        want = outcome(partial(_IN_MEMORY, manifest, current, **options))
        got = outcome(
            partial(
                ss.detect_split_leakage_streaming, manifest, iter(current), work_dir=work, **options
            )
        )
        if got != want:
            differing_limits.append(limit)
    check(
        "FUZZ",
        f"finding limit 1..{total + 1} inside the semantic stage: streaming == in-memory "
        f"(differing limits {differing_limits[:5]})",
        total >= 30 and not differing_limits,
    )

    # The bucket-pair walk is FTF-0518's, pair for pair, and lazy: a big cross-role duplicate
    # group is never materialised as a list of all its pairs.
    rng = random.Random(692)
    same_order = True
    for _ in range(50):
        members = [
            sl._Entry(
                i,
                f"r{i}",
                rng.choice(t18.ROLES),
                rng.choice((None, "p1", "p2")),
                ss._PLACEHOLDER,
                frozenset(),
            )
            for i in range(rng.randrange(1, 25))
        ]
        same_order &= list(ss._bucket_pairs(members)) == list(sl._bucket_pairs(members))
    check("FUZZ", "the bucket-pair walk yields FTF-0518's pairs in its order", same_order)
    big = [
        sl._Entry(
            i, f"r{i}", ("train", "final_qualification")[i % 2], None, ss._PLACEHOLDER, frozenset()
        )
        for i in range(200_000)
    ]
    started = time.monotonic()
    first = list(itertools.islice(ss._bucket_pairs(big), 3))
    check(
        "FUZZ",
        "the walk over 10^10 cross-role pairs yields its first pairs at once (it is lazy)",
        len(first) == 3 and time.monotonic() - started < 2,
    )

    # A bucket of more than 256 members, so the walk prunes records at the partner cap.
    text = " ".join(sentence(random.Random(256), 30))
    placed: list[tuple[sl.LeakageRecord, str, tuple[str, ...]]] = [
        (
            t18.synthetic_record(i, text + (" x" if i % 3 else "")),
            ("train", "validation")[i % 2],
            (f"b{i}",),
        )
        for i in range(300)
    ]
    manifest, current = t18.split(placed)
    for cap in (2, 3, 5):
        options = {"route": t18.ROUTE, "max_semantic_partners": cap}
        want = outcome(partial(_IN_MEMORY, manifest, current, **options))
        got = outcome(
            partial(
                ss.detect_split_leakage_streaming, manifest, iter(current), work_dir=work, **options
            )
        )
        check("FUZZ", f"a 300-member bucket, cap {cap}: streaming == in-memory", got == want)


def part_read_ahead(work: Path) -> None:
    """Pass 1 reads ahead of its results by exactly what it promises: one record in process,
    2 x processes batches with workers. (Memory stays bounded; the order is the input's.)"""
    content = t18.synthetic_record(1, "some words to analyse here").content
    for processes, expected in ((1, 1), (2, 2 * 2 * ss._BATCH)):
        pulled = 0

        def pending(total: int = 3 * 2 * processes * ss._BATCH) -> Iterator[Any]:
            nonlocal pulled
            for i in range(total):
                pulled += 1
                yield (
                    (i, f"r{i}", "train", None, "0" * 64, "0" * 64, ()),
                    (
                        content,
                        "0" * 64,
                        "0" * 64,
                    ),
                )

        results = ss._analysed(pending(), processes)
        first = next(results)
        ahead = pulled
        rest = [meta[0] for meta, _ in results]
        check(
            "SPLIT",
            f"processes={processes}: {ahead} records read before the first result "
            f"(want {expected}); results in input order",
            ahead == expected and first[0][0] == 0 and rest == list(range(1, pulled)),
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
        ("50000 zero", affinity),
    )
    for text, want in cases:
        cpu_max = work / "cpu.max"
        cpu_max.write_text(text)
        got = ss.available_cpus(cpu_max)
        cpu_max.unlink()
        check("CPUS", f"cpu.max {text!r} -> {got} processes (want {want})", got == want)
    check("CPUS", "no cpu.max file -> the affinity", ss.available_cpus(work / "none") == affinity)


def refused(manifest: Any, records: list[sl.LeakageRecord], work_dir: Path, **kwargs: Any) -> bool:
    try:
        ss.detect_split_leakage_streaming(
            manifest, iter(records), route=t18.ROUTE, work_dir=work_dir, **kwargs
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
        for part in (
            part_equal,
            part_planted,
            part_disk,
            part_negative,
            part_cpus,
            part_read_ahead,
            part_fuzz,
        ):
            started = time.monotonic()
            part(work)
            print(f"{part.__name__}: {time.monotonic() - started:.1f}s", flush=True)
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print("FTF-0513-F1 streaming split leakage: all checks passed")


if __name__ == "__main__":
    main()
