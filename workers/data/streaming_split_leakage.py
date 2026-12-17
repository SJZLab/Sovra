"""Streaming split leakage scan (FTF-0513-F1; FINE_TUNING_FACTORY_RELEASE_1.md Sections 10, 49-50).

`detect_split_leakage` (FTF-0518) and `detect_near_duplicates` (FTF-0513) hold every record's
content and features in memory: about 27 ms and 200 KiB per record, so a 1,000,000-record split
needs about 7.5 h and 200 GiB. `detect_split_leakage_streaming` returns the same `LeakageReport`
(the same findings, issues, status, reason and `report_sha256`) from one pass over an iterable of
`LeakageRecord`, with memory that does not grow with the records' content:

  Pass 1  every record is analysed once (in `processes` worker processes when > 1) with the
          detectors' own per-record functions: FTF-0511's hash check, FTF-0512's
          `compute_normalized_text_hash`, FTF-0513's `_extract_features`. What the later passes
          need is written to an on-disk SQLite database: the hashes, the linkage keys and the 16
          LSH band keys, each in a table whose primary key is (key, position), so every later
          read is already in the order the in-memory scan uses and no query sorts. The four
          feature parts FTF-0513 scores pairs with go to a spill file.
  Pass 2  the hash and group methods walk those tables key by key and feed FTF-0518's own
          `_bucket_pairs` and `_Collector`, in the in-memory scan's order.
  Pass 3  the LSH buckets are walked in sorted key order with the in-memory scan's per-record
          partner cap; every candidate pair is scored with FTF-0513's own `_pair_scores` from
          features rebuilt by `_features_from_parts` (a bounded cache of them), and FTF-0518's
          thresholds and dispositions are applied as `detect_split_leakage` applies them.

Memory: peak <= max(verifier, base + c x largest bucket).
  verifier  the scan first runs FTF-0512's `verify_manifest` over the manifest the caller already
            holds in memory. That is O(N) in the manifest: 2.1-2.4x the manifest's own size in
            Python allocations (1M records: a 160 MiB manifest, a 335 MiB verifier peak; RSS
            grows 187 MiB, the rest reuses pages the manifest's construction freed).
            FTF-0512-F1, streaming manifest verification, removes it; it is needed only beyond
            Section 50's scale.
  scan      after verification: a fixed base (a 16 MiB SQLite page cache; no mmap, SQLite's
            default mmap_size 0; the read-ahead of 2 x `processes` batches; a 64-entry feature
            cache), one 4-byte partner counter per record, and the current hash/LSH/group
            bucket at about 620 B per member (a bucket holding every record of a 1M split peaks
            near 0.6 GB). With many small
            buckets, the common case, the scan's own peak does not grow with N.

Signature: the LSH bands come from FTF-0513's own `_minhash_signature`, so the candidate set,
and with it the report, is the in-memory scan's by construction. (A one-permutation MinHash, about
20x cheaper, was tried first and dropped: on the seeded planted corpus it missed 4 of 153
findings, token-reordered pairs whose character-shingle Jaccard is about 0.4, where LSH candidacy
is a draw.) The signature dominates the cost; `processes` spreads pass 1 over CPUs.

Disk: the database and the spill file live in a directory created 0700 (`tempfile.mkdtemp`)
inside the caller's own `work_dir`, which must be owned by this user and writable by no group
or other user (so the shared system temp directory is refused). The spill file is unlinked as
soon as it is opened, so it never outlives the process. The scan holds an exclusive `flock` on a
lock file in its directory and removes the directory in `finally`; a directory left by a killed
scan (the kernel released its lock) is removed by the next scan in the same `work_dir`, and a
directory whose lock is held (a running scan) is never touched. SQLite keeps its
own temporary structures in memory (`temp_store=MEMORY`), and no query needs one. Nothing is
logged: no content, no record id.
"""

from __future__ import annotations

import collections
import concurrent.futures
import fcntl
import itertools
import json
import multiprocessing
import os
import shutil
import sqlite3
import stat
import tempfile
from array import array
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Final

from workers.data import near_duplicate_detector as nd
from workers.data import split_leakage_detector as sl
from workers.data.exact_duplicate_detector import _is_valid_sha256_hex, detect_exact_duplicates
from workers.data.group_aware_split_engine import ROLES, SplitEngineError, SplitManifest
from workers.data.group_aware_split_engine import verify_manifest as _verify_manifest
from workers.data.near_duplicate_detector import (
    DEFAULT_THRESHOLDS,
    NearDuplicateDetectionError,
    NearDuplicateThresholds,
)
from workers.data.normalized_duplicate_detector import (
    NormalizedDuplicateDetectionError,
    compute_normalized_text_hash,
)

__all__ = ["available_cpus", "detect_split_leakage_streaming"]

_DIR_PREFIX: Final = "split-leakage-"
_LOCK: Final = ".lock"
_BATCH: Final = 512
_FEATURE_CACHE: Final = 64  # one record's features hold ~2,000 shingles (~150 KB)
_PLACEHOLDER: Final = sl.LeakageRecord(
    record_id="placeholder",
    content={},
    record_sha256="0" * 64,
    normalized_sha256="0" * 64,
)
_ROLE_INDEX: Final = {role: index for index, role in enumerate(ROLES)}


# ---------------------------------------------------------------------------- pass 1 (per record)


@dataclass(frozen=True)
class _Analysis:
    """What the later passes need from one record. No content."""

    exact_codes: tuple[str, ...]
    raw_valid: bool
    normalized_valid: bool
    text_hash: str | None
    near_valid: bool
    bands: tuple[str, ...]
    parts: bytes | None


def _analyse(
    content: Mapping[str, object], record_sha256: str, normalized_sha256: str
) -> _Analysis:
    """One record through the three detectors' own per-record steps. The purpose is a closed
    role mapping, so it is always valid here, as it is in `detect_split_leakage`."""
    exact = detect_exact_duplicates(
        [
            {
                "record_sha256": record_sha256,
                "normalized_sha256": normalized_sha256,
                "purpose": "training",
            }
        ]
    )
    try:
        text_hash: str | None = compute_normalized_text_hash(content)
    except NormalizedDuplicateDetectionError:
        text_hash = None
    try:
        features = nd._extract_features(content)
    except NearDuplicateDetectionError:
        return _Analysis(
            exact_codes=tuple(issue.code for issue in exact.issues),
            raw_valid=_is_valid_sha256_hex(record_sha256),
            normalized_valid=_is_valid_sha256_hex(normalized_sha256),
            text_hash=text_hash,
            near_valid=False,
            bands=(),
            parts=None,
        )
    parts = json.dumps(
        [
            features.normalized_text,
            features.user_goal,
            list(features.tool_sequence),
            features.output_template,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return _Analysis(
        exact_codes=tuple(issue.code for issue in exact.issues),
        raw_valid=_is_valid_sha256_hex(record_sha256),
        normalized_valid=_is_valid_sha256_hex(normalized_sha256),
        text_hash=text_hash,
        near_valid=True,
        bands=nd._lsh_bucket_keys(nd._minhash_signature(features.shingles)),
        parts=parts,
    )


def _analyse_batch(
    batch: Sequence[tuple[Mapping[str, object], str, str]],
) -> list[_Analysis]:
    return [_analyse(content, raw, normalized) for content, raw, normalized in batch]


# ---------------------------------------------------------------------------- processes


def available_cpus(cpu_max: Path = Path("/sys/fs/cgroup/cpu.max")) -> int:
    """The CPUs this process may use: its CPU affinity, capped by a cgroup v2 CPU quota
    (`cpu.max` "<quota> <period>", whole CPUs, at least 1). The scan is CPU-bound, so this is
    the `processes` a worker passes when it has no explicit setting."""
    count = len(os.sched_getaffinity(0))
    try:
        quota, period = cpu_max.read_text(encoding="ascii").split()
        if quota.isdigit():  # "max" means no quota
            count = min(count, max(1, int(quota) // int(period)))
    except (OSError, ValueError):
        pass
    return max(1, min(count, 64))


# ---------------------------------------------------------------------------- the work directory


def _private_dir(work_dir: Path) -> tuple[Path, int]:
    """A fresh 0700 directory inside `work_dir` and the descriptor of its lock, held (an
    exclusive `flock`) for the scan's whole life. First, every scan directory in `work_dir`
    whose lock nobody holds (its scan was killed: the kernel released the lock with the
    process) is removed; a directory whose lock is held belongs to a running scan and is left.
    `work_dir` must be a directory this user owns that no group or other user can write (the
    shared temporary directory is world-writable, so it is refused here)."""
    if not isinstance(work_dir, Path):
        raise sl.LeakageEngineError("work_dir must be a pathlib.Path")
    try:
        info = work_dir.stat()
    except OSError:
        raise sl.LeakageEngineError("work_dir must be an existing directory") from None
    if not stat.S_ISDIR(info.st_mode):
        raise sl.LeakageEngineError("work_dir must be an existing directory")
    if info.st_uid != os.geteuid():
        raise sl.LeakageEngineError("work_dir must be owned by this user")
    if info.st_mode & (stat.S_IWOTH | stat.S_IWGRP):
        raise sl.LeakageEngineError("work_dir must not be group- or world-writable")
    for stale in work_dir.glob(f"{_DIR_PREFIX}*"):
        if _abandoned(stale):
            shutil.rmtree(stale, ignore_errors=True)
    directory = Path(tempfile.mkdtemp(prefix=_DIR_PREFIX, dir=work_dir))
    # The lock is taken under a temporary name and only then renamed into place, so a sweep
    # never finds a `.lock` that is not yet held.
    pending = directory / f"{_LOCK}.new"
    lock = os.open(pending, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    os.rename(pending, directory / _LOCK)
    return directory, lock


def _abandoned(candidate: Path) -> bool:
    """True for a scan directory whose lock can be taken: no live process holds it. A directory
    without a lock file is left (a non-directory has none). A link whose target holds a free
    lock is reported, but `shutil.rmtree` refuses links, so the sweep removes nothing through it
    (tests/tasks/test_ftf_0513_f1.py)."""
    try:
        lock = os.open(candidate / _LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(lock)
    return True


# ---------------------------------------------------------------------------- the scan


_SCHEMA: Final = (
    "CREATE TABLE ranked (role_index INTEGER NOT NULL, rid TEXT NOT NULL, grp TEXT NOT NULL,"
    " PRIMARY KEY (role_index, rid)) WITHOUT ROWID",
    "CREATE TABLE assign (rid TEXT PRIMARY KEY, pos INTEGER NOT NULL, role TEXT NOT NULL,"
    " grp TEXT NOT NULL) WITHOUT ROWID",
    "CREATE TABLE rec (pos INTEGER PRIMARY KEY, rid TEXT NOT NULL, role TEXT NOT NULL,"
    " label TEXT, off INTEGER, len INTEGER)",
    "CREATE TABLE issue (pos INTEGER NOT NULL, code TEXT NOT NULL, PRIMARY KEY (pos, code))"
    " WITHOUT ROWID",
    "CREATE TABLE near_issue (pos INTEGER PRIMARY KEY)",
    "CREATE TABLE h_raw (k TEXT NOT NULL, pos INTEGER NOT NULL, PRIMARY KEY (k, pos))"
    " WITHOUT ROWID",
    "CREATE TABLE h_norm (k TEXT NOT NULL, pos INTEGER NOT NULL, PRIMARY KEY (k, pos))"
    " WITHOUT ROWID",
    "CREATE TABLE h_text (k TEXT NOT NULL, pos INTEGER NOT NULL, PRIMARY KEY (k, pos))"
    " WITHOUT ROWID",
    "CREATE TABLE h_group (k TEXT NOT NULL, pos INTEGER NOT NULL, PRIMARY KEY (k, pos))"
    " WITHOUT ROWID",
    "CREATE TABLE band (k TEXT NOT NULL, pos INTEGER NOT NULL, PRIMARY KEY (k, pos))"
    " WITHOUT ROWID",
    "CREATE TABLE pair (a INTEGER NOT NULL, b INTEGER NOT NULL, PRIMARY KEY (a, b))"
    " WITHOUT ROWID",
)


class _Scan:
    def __init__(self, directory: Path) -> None:
        self.db = sqlite3.connect(directory / "scan.sqlite3", isolation_level=None)
        for pragma in (
            "PRAGMA journal_mode=OFF",
            "PRAGMA synchronous=OFF",
            "PRAGMA temp_store=MEMORY",
            "PRAGMA cache_size=-16384",  # 16 MiB of pages, whatever the size
        ):
            self.db.execute(pragma)
        for statement in _SCHEMA:
            self.db.execute(statement)
        spill = directory / "features.bin"
        self.spill_fd = os.open(spill, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        os.unlink(spill)  # anonymous from here on: gone with the process, killed or not
        self.spill_end = 0

    def close(self) -> None:
        try:
            self.db.close()
        finally:
            os.close(self.spill_fd)

    def keyed(self, table: str, rows: Iterable[tuple[str, int]]) -> None:
        self.db.executemany(f"INSERT OR IGNORE INTO {table} (k, pos) VALUES (?, ?)", rows)  # noqa: S608 -- closed table names

    def store(
        self,
        pos: int,
        analysis: _Analysis,
        *,
        rid: str,
        role: str,
        label: str | None,
        raw: str,
        normalized: str,
        keys: Iterable[str],
    ) -> None:
        off = length = None
        if analysis.parts is not None:
            off, length = self.spill_end, len(analysis.parts)
            os.pwrite(self.spill_fd, analysis.parts, off)
            self.spill_end += length
        # A duplicate record id maps to a position already stored: it is ignored here and the
        # record-set check sees it (more records streamed than stored).
        self.db.execute(
            "INSERT OR IGNORE INTO rec (pos, rid, role, label, off, len) VALUES (?,?,?,?,?,?)",
            (pos, rid, role, label, off, length),
        )
        self.db.executemany(
            "INSERT OR IGNORE INTO issue (pos, code) VALUES (?, ?)",
            [(pos, code) for code in analysis.exact_codes],
        )
        if analysis.raw_valid:
            self.keyed("h_raw", [(raw, pos)])
        if analysis.normalized_valid:
            self.keyed("h_norm", [(normalized, pos)])
        if analysis.text_hash is None:
            self.db.execute(
                "INSERT OR IGNORE INTO issue (pos, code) VALUES (?, ?)", (pos, "unknown_content")
            )
        else:
            self.keyed("h_text", [(analysis.text_hash, pos)])
        if not analysis.near_valid:
            self.db.execute("INSERT OR IGNORE INTO near_issue (pos) VALUES (?)", (pos,))
        self.keyed("h_group", [(key, pos) for key in keys])
        self.keyed("band", [(key, pos) for key in analysis.bands])

    def parts(self, pos: int) -> tuple[str, str, tuple[str, ...], str]:
        row = self.db.execute("SELECT off, len FROM rec WHERE pos = ?", (pos,)).fetchone()
        text, goal, tools, template = json.loads(os.pread(self.spill_fd, row[1], row[0]))
        return text, goal, tuple(tools), template

    def entry(self, pos: int) -> sl._Entry:
        rid, role, label = self.db.execute(
            "SELECT rid, role, label FROM rec WHERE pos = ?", (pos,)
        ).fetchone()
        return sl._Entry(pos, rid, role, label, _PLACEHOLDER, frozenset())

    def groups(self, table: str) -> Iterator[list[int]]:
        """Each key's positions, keys in sorted order, positions ascending; singletons skipped."""
        current: str | None = None
        members: list[int] = []
        for key, pos in self.db.execute(f"SELECT k, pos FROM {table} ORDER BY k, pos"):  # noqa: S608 -- closed table names
            if key != current:
                if len(members) > 1:
                    yield members
                current, members = key, []
            members.append(pos)
        if len(members) > 1:
            yield members


def _analysed(
    pending: Iterable[
        tuple[
            tuple[int, str, str, str | None, str, str, tuple[str, ...]],
            tuple[Mapping[str, object], str, str],
        ]
    ],
    processes: int,
) -> Iterator[tuple[tuple[int, str, str, str | None, str, str, tuple[str, ...]], _Analysis]]:
    """`pending` analysed in order, in `processes` workers when > 1. Exactly 2 x processes
    batches are submitted before the oldest is collected, and one more each time one is
    collected, so at most that many batches of records are read ahead of the results."""
    if processes == 1:
        for meta, work in pending:
            yield meta, _analyse(*work)
        return
    context = multiprocessing.get_context("spawn")
    with concurrent.futures.ProcessPoolExecutor(processes, mp_context=context) as pool:
        flight: collections.deque[
            tuple[
                list[tuple[int, str, str, str | None, str, str, tuple[str, ...]]],
                concurrent.futures.Future[list[_Analysis]],
            ]
        ] = collections.deque()
        for chunk in itertools.batched(pending, _BATCH):
            metas = [meta for meta, _ in chunk]
            flight.append((metas, pool.submit(_analyse_batch, [work for _, work in chunk])))
            if len(flight) == 2 * processes:
                metas, future = flight.popleft()
                yield from zip(metas, future.result(), strict=True)
        for metas, future in flight:
            yield from zip(metas, future.result(), strict=True)


def detect_split_leakage_streaming(
    manifest: SplitManifest,
    records: Iterable[sl.LeakageRecord],
    *,
    prior_sources: Sequence[sl.PriorQualificationSource] = (),
    route: sl.EmbeddingRoute,
    work_dir: Path,
    thresholds: NearDuplicateThresholds = DEFAULT_THRESHOLDS,
    max_semantic_partners: int = sl.DEFAULT_MAX_SEMANTIC_PARTNERS,
    max_findings: int = sl.DEFAULT_MAX_FINDINGS,
    processes: int = 1,
) -> sl.LeakageReport:
    """`detect_split_leakage` over a stream of records, one pass, bounded memory. The same
    report, the same `LeakageEngineError` for malformed arguments (a non-`LeakageRecord` in the
    stream or an empty stream included)."""
    sl._validate_arguments(
        (_PLACEHOLDER,), prior_sources, route, thresholds, max_semantic_partners, max_findings
    )
    if type(processes) is not int or not 1 <= processes <= 64:
        raise sl.LeakageEngineError("processes must be an integer between 1 and 64")
    directory, lock = _private_dir(work_dir)
    try:
        return _scan(
            directory,
            manifest,
            records,
            prior_sources,
            route,
            thresholds,
            max_semantic_partners,
            max_findings,
            processes,
        )
    finally:
        shutil.rmtree(directory, ignore_errors=True)
        os.close(lock)


def _scan(
    directory: Path,
    manifest: SplitManifest,
    records: Iterable[sl.LeakageRecord],
    prior_sources: Sequence[sl.PriorQualificationSource],
    route: sl.EmbeddingRoute,
    thresholds: NearDuplicateThresholds,
    max_semantic_partners: int,
    max_findings: int,
    processes: int,
) -> sl.LeakageReport:
    try:
        _verify_manifest(manifest)
        manifest_ok = True
    except SplitEngineError:
        manifest_ok = False
    scan = _Scan(directory)
    try:
        assigned = 0
        if manifest_ok:
            # Positions are the in-memory scan's: current records by (role order, record id).
            # `ranked` keeps them in that order as they are inserted, so nothing is sorted here.
            scan.db.executemany(
                "INSERT OR IGNORE INTO ranked (role_index, rid, grp) VALUES (?, ?, ?)",
                ((_ROLE_INDEX[role], rid, group) for rid, role, group in manifest.assignments),
            )
            scan.db.executemany(
                "INSERT INTO assign (rid, pos, role, grp) VALUES (?, ?, ?, ?)",
                (
                    (rid, pos, ROLES[role_index], group)
                    for pos, (role_index, rid, group) in enumerate(
                        scan.db.execute(
                            "SELECT role_index, rid, grp FROM ranked ORDER BY role_index, rid"
                        )
                    )
                ),
            )
            scan.db.execute("DELETE FROM ranked")
            assigned = len(manifest.assignments)
        streamed = 0

        def pending() -> (
            Iterator[
                tuple[
                    tuple[int, str, str, str | None, str, str, tuple[str, ...]],
                    tuple[Mapping[str, object], str, str],
                ]
            ]
        ):
            nonlocal streamed
            for item in records:
                if not isinstance(item, sl.LeakageRecord):
                    raise sl.LeakageEngineError(
                        "records must be a non-empty list or tuple of LeakageRecord"
                    )
                streamed += 1
                row = scan.db.execute(
                    "SELECT pos, role, grp FROM assign WHERE rid = ?", (item.record_id,)
                ).fetchone()
                if row is None:  # not in the manifest (or no valid manifest): not stored
                    continue
                keys = (row[2], *item.group_keys)
                yield (
                    (
                        row[0],
                        item.record_id,
                        row[1],
                        None,
                        item.record_sha256,
                        item.normalized_sha256,
                        keys,
                    ),
                    (item.content, item.record_sha256, item.normalized_sha256),
                )
            if streamed == 0:
                raise sl.LeakageEngineError(
                    "records must be a non-empty list or tuple of LeakageRecord"
                )
            position = assigned
            for source in sorted(prior_sources, key=lambda s: s.label):
                for prior in sorted(source.records, key=lambda r: r.record_id):
                    yield (
                        (
                            position,
                            prior.record_id,
                            source.role,
                            source.label,
                            prior.record_sha256,
                            prior.normalized_sha256,
                            prior.group_keys,
                        ),
                        (prior.content, prior.record_sha256, prior.normalized_sha256),
                    )
                    position += 1

        for meta, analysis in _analysed(pending(), processes):
            pos, rid, role, label, raw, normalized, keys = meta
            scan.store(
                pos,
                analysis,
                rid=rid,
                role=role,
                label=label,
                raw=raw,
                normalized=normalized,
                keys=keys,
            )
        if not manifest_ok:
            return sl._failed("manifest_invalid")
        # Every current record streamed is stored once, at its manifest position, or not at all
        # (an id the manifest does not have). So a duplicate or an extra id streams more records
        # than the manifest assigns, and a duplicate or an extra standing in for a missing record
        # stores fewer: the two counts together catch every record set that is not the manifest's.
        current = scan.db.execute("SELECT count(*) FROM rec WHERE label IS NULL").fetchone()[0]
        if current != assigned or streamed != assigned:
            return sl._failed("record_set_mismatch")
        return _findings(scan, route, thresholds, max_semantic_partners, max_findings)
    finally:
        scan.close()


def _findings(
    scan: _Scan,
    route: sl.EmbeddingRoute,
    thresholds: NearDuplicateThresholds,
    max_semantic_partners: int,
    max_findings: int,
) -> sl.LeakageReport:
    collector = sl._Collector(max_findings)
    issues: set[sl.LeakageIssue] = set()
    for pos, code in scan.db.execute("SELECT pos, code FROM issue ORDER BY pos, code"):
        entry = scan.entry(pos)
        issues.add(
            sl.LeakageIssue(
                code=sl._ISSUE_BY_DETECTOR_CODE.get(code, "invalid_record"),
                record_id=entry.record_id,
                source_label=entry.label,
            )
        )

    for method, table in (
        ("exact_raw", "h_raw"),
        ("canonical_normalized", "h_norm"),
        ("text_normalized", "h_text"),
        ("group", "h_group"),
    ):
        for members in scan.groups(table):
            for a, b in _bucket_pairs([scan.entry(pos) for pos in members]):
                if not collector.add(method, a, b):
                    break

    route_code = sl._route_code(route)
    saturated = False
    if route_code is None:
        for (pos,) in scan.db.execute("SELECT pos FROM near_issue ORDER BY pos"):
            entry = scan.entry(pos)
            issues.add(
                sl.LeakageIssue(
                    code=sl._ISSUE_BY_DETECTOR_CODE["unknown_content"],
                    record_id=entry.record_id,
                    source_label=entry.label,
                )
            )
        saturated = _semantic(scan, collector, thresholds, max_semantic_partners)

    findings = tuple(sorted(collector.items.values(), key=lambda f: f.finding_id))
    issue_list = tuple(sorted(issues, key=repr))
    semantic_ran = route_code is None and not saturated
    reason: str | None = None
    if issue_list:
        reason = "invalid_input"
    elif route_code is not None:
        reason = route_code
    elif saturated:
        reason = "semantic_scan_saturated"
    elif collector.full:
        reason = "finding_limit_exceeded"
    run = (*sl.HASH_METHODS, *(sl.SEMANTIC_METHODS if semantic_ran else ()))
    not_run = () if semantic_ran else sl.SEMANTIC_METHODS
    report = sl.LeakageReport(
        status="clear",
        reason_code=reason,
        findings=findings,
        issues=issue_list,
        methods_run=run,
        methods_not_run=not_run,
    )
    return sl._sealed(replace(report, status=sl._derived_status(report)))


def _bucket_pairs(members: Sequence[sl._Entry]) -> Iterator[tuple[sl._Entry, sl._Entry]]:
    """FTF-0518's `_bucket_pairs`, the same pairs in the same order, yielded one at a time: a
    large cross-role duplicate group costs one pair of memory, not all of its pairs, and the
    collector's stop at the finding limit stops the walk."""
    classes: dict[tuple[str | None, str], list[sl._Entry]] = {}
    for entry in members:
        classes.setdefault((entry.label, entry.role), []).append(entry)
    for left, right in itertools.combinations(classes.values(), 2):
        yield from itertools.product(left, right)


def _semantic(
    scan: _Scan,
    collector: sl._Collector,
    thresholds: NearDuplicateThresholds,
    cap: int,
) -> bool:
    """FTF-0513's candidate generation (sorted bucket keys, positions ascending, a pair once,
    no record past `cap` partners) and FTF-0518's scoring of every candidate. Returns whether a
    record reached `cap` (the scan is then saturated, as in `detect_split_leakage`)."""
    total = scan.db.execute("SELECT coalesce(max(pos) + 1, 0) FROM rec").fetchone()[0]
    partners = array("I", bytes(4 * total))
    add_pair = "INSERT OR IGNORE INTO pair (a, b) VALUES (?, ?)"
    for members in scan.groups("band"):
        # `live` holds the bucket's records that may still take a partner, in position order.
        # A record leaves it the moment it reaches the cap (or when its own turn comes), so the
        # walk sees exactly the pairs FTF-0513's loop adds, in its order, and a bucket full of
        # capped records costs nothing. OrderedDict: O(1) to pop the first and to delete.
        live = collections.OrderedDict.fromkeys(m for m in members if partners[m] < cap)
        while live:
            a, _ = live.popitem(last=False)
            full: list[int] = []
            for b in live:
                if scan.db.execute(add_pair, (a, b)).rowcount == 1:
                    partners[a] += 1
                    partners[b] += 1
                    if partners[b] >= cap:
                        full.append(b)
                    if partners[a] >= cap:
                        break
            for b in full:
                del live[b]

    @lru_cache(maxsize=_FEATURE_CACHE)
    def features(pos: int) -> tuple[nd._ConversationFeatures, tuple[float, ...]]:
        built = nd._features_from_parts(*scan.parts(pos))
        return built, nd._hashing_embedding(built.tokens)

    cursor = scan.db.execute("SELECT a, b FROM pair ORDER BY a, b")
    while chunk := cursor.fetchmany(4096):
        for position_a, position_b in chunk:
            features_a, embedding_a = features(position_a)
            features_b, embedding_b = features(position_b)
            char, token, cosine, structural = nd._pair_scores(
                features_a, embedding_a, features_b, embedding_b
            )
            entry_a, entry_b = scan.entry(position_a), scan.entry(position_b)
            scores = tuple(
                sorted(
                    (
                        ("char_ngram_similarity", float(char)),
                        ("embedding_cosine_similarity", float(cosine)),
                        ("structural_match", 1.0 if structural else 0.0),
                        ("token_jaccard_similarity", float(token)),
                    )
                )
            )
            by_name = dict(scores)
            for method, score_name, threshold_name in sl._SEMANTIC_THRESHOLD_FIELDS:
                if by_name[score_name] >= getattr(thresholds, threshold_name):
                    collector.add(method, entry_a, entry_b, scores)
            if structural:
                collector.add("agent_trace_structural", entry_a, entry_b, scores)
    return any(count >= cap for count in partners)
