#!/usr/bin/env python3
"""FTF-R003-P5a: the shared dataset record reader and the training mount (fast task test).

  - `app.datasets.dataset_record_reader.read_dataset_records` over the real FTF-0506 importers
    (in-memory bytes behind a stand-in `open_source`): batch positions count accepted records
    only, record ids are `{dataset}:{position}`, the group key follows its own row, the size and
    sha256 are verified when the records are exhausted (never earlier), a source that cannot be
    opened or has no importer is `source_unreadable`, the given limits and tool schemas are the
    ones used;
  - `workers.training.training_data_mount.TrainingDataMount` over recording doubles of the store
    calls: Law 12 refusals before anything is read or written (a held-out row, a held-out or
    development dataset, a mapping approved for another purpose), another project's dataset is
    `dataset_not_found`, `record_missing` / `record_content_changed` / `source_unreadable` leave
    nothing behind (all-or-none), and a good mount writes each role's conversations in row order
    and is re-read by `splits_of`.
The live database half is tests/integration/test_ftf_r003_p5a_mount.py; the review queue's own
proofs (tests/tasks/test_ftf_r006_p2.py and the review-export proofs) run unchanged.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.data import import_common as ic  # noqa: E402
from workers.data.immutable_split_manifest import AssignmentRow  # noqa: E402
from workers.training import training_data_mount as tdm  # noqa: E402

import app.datasets.dataset_mapping_store as mapping_store_module  # noqa: E402
import app.datasets.dataset_record_reader as reader_module  # noqa: E402
import app.datasets.dataset_upload_store as upload_store_module  # noqa: E402
import app.db.tenant_context as tenant_context_module  # noqa: E402
from app.datasets.dataset_object_source import (  # noqa: E402
    DatasetObjectSource,
    DatasetSourceInconsistentError,
    open_dataset_source,
)

CID = "FTF-R003-P5a"
ABORT_CODE = sorted(ic.FAILURE_CODES)[0]
FAILURES: list[str] = []
ORG = uuid.UUID("aaaaaaaa-1111-4111-8111-111111111111")
PROJECT = uuid.UUID("bbbbbbbb-2222-4222-8222-222222222222")
DS_A = uuid.UUID("cccccccc-3333-4333-8333-333333333333")
DS_B = uuid.UUID("dddddddd-4444-4444-8444-444444444444")
MAPPING = ic.mapping_from_object(
    {"shape": "prompt_completion", "prompt": {"key": "prompt"}, "completion": {"key": "completion"}}
)
GROUPED = ic.mapping_from_object(
    {
        "shape": "prompt_completion",
        "prompt": {"key": "prompt"},
        "completion": {"key": "completion"},
        "group_key": {"key": "g"},
    }
)
FACTORY: Any = "FACTORY"  # the mount only hands it to the (recorded) tenant-scoped session
# Typed loosely on purpose: the suites swap module functions for recorders.
reader: Any = reader_module
mapping_store: Any = mapping_store_module
upload_store: Any = upload_store_module
tenant_context: Any = tenant_context_module


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def code_of(action: Callable[[], object]) -> str | None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        return str(getattr(exc, "code", None) or getattr(exc, "failure_code", type(exc).__name__))
    return None


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def jsonl(rows: list[Any]) -> bytes:
    return b"".join((r if isinstance(r, bytes) else json.dumps(r).encode()) + b"\n" for r in rows)


def qa(i: int, **extra: Any) -> dict[str, Any]:
    return {"prompt": f"question number {i}", "completion": f"answer number {i}", **extra}


class Source:
    """A stand-in for `open_dataset_source`: in-memory bytes, recording each call."""

    def __init__(
        self,
        data: bytes,
        *,
        content_type: str = "application/jsonl",
        sha_override: str | None = None,
        size_override: int | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.data = data
        self.content_type = content_type
        self.sha_override = sha_override
        self.size_override = size_override
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def __call__(self, session: Any, context: Any, **kwargs: Any) -> DatasetObjectSource:
        self.calls.append({"session": session, "context": context, **kwargs})
        if self.error is not None:
            raise self.error
        return DatasetObjectSource(
            dataset_id=kwargs["dataset_id"],
            purpose="training",
            source_type="upload",
            verified_content_type=self.content_type,
            expected_sha256=self.sha_override or sha(self.data),
            expected_size=self.size_override if self.size_override is not None else len(self.data),
            chunks=iter([self.data]),
        )


SCHEMAS_SEEN: list[Any] = []


def read(source: Source, mapping: Any = MAPPING, **over: Any) -> Any:
    SCHEMAS_SEEN.clear()
    schemas_seen = SCHEMAS_SEEN

    def schemas(session: Any, context: Any, project_id: Any) -> dict[str, Any]:
        schemas_seen.append((session, context, project_id))
        return {}

    kwargs: dict[str, Any] = {
        "project_id": PROJECT,
        "dataset_id": DS_A,
        "mapping": mapping,
        "storage": "STORAGE",
        "open_source": source,
        "tool_schemas_of": schemas,
    }
    kwargs.update(over)
    return reader.read_dataset_records("SESSION", "CTX", **kwargs)


# -- the reader -------------------------------------------------------------------------------


def reader_suite() -> None:
    check(
        "the reader's defaults are the real source, schemas and limits",
        reader.read_dataset_records.__kwdefaults__
        == {
            "open_source": open_dataset_source,
            "tool_schemas_of": reader.read_dataset_records.__kwdefaults__["tool_schemas_of"],
            "limits": ic.DEFAULT_LIMITS,
        }
        and reader.read_dataset_records.__kwdefaults__["tool_schemas_of"].__name__
        == "_live_tool_schemas",
    )
    rows = [qa(0), {"prompt": "no completion"}, b"", qa(2), qa(3)]
    data = jsonl(rows)
    source = Source(data)
    opened = read(source)
    check(
        "the source is opened for this project and dataset, held-out included, with the storage",
        source.calls
        == [
            {
                "session": "SESSION",
                "context": "CTX",
                "project_id": PROJECT,
                "dataset_id": DS_A,
                "include_held_out": True,
                "storage": "STORAGE",
            }
        ],
    )
    check("the version's sha256 is the source's", opened.dataset_sha256 == sha(data))
    check(
        "the tool schemas are the project's, read once",
        SCHEMAS_SEEN == [("SESSION", "CTX", PROJECT)] and dict(opened.tool_schemas) == {},
    )
    records = list(opened.records)
    check(
        "accepted records only, numbered among themselves",
        [r.batch_position for r in records] == [0, 1, 2]
        and [r.record_id for r in records] == [f"{DS_A}:{n}" for n in (0, 1, 2)],
    )
    check(
        "the importer's own record number counts the rejected row (a blank line is none)",
        [r.source_index for r in records] == [0, 2, 3],
    )
    expected = [
        e.candidate
        for e in ic_events(data, MAPPING)
        if isinstance(e, ic.AcceptedRecord)  # the same importer, read directly
    ]
    check(
        "each record is the importer's own: content, normalized hash and record number",
        [(r.content, r.normalized_sha256, r.source_index) for r in records]
        == [(c["content"], c["normalized_sha256"], c["record_index"]) for c in expected],
    )
    check("no group key without a group mapping", all(r.group_key is None for r in records))

    grouped = list(
        read(
            Source(jsonl([qa(0, g="a"), {"prompt": "x", "g": "z"}, qa(2, g="b")])), GROUPED
        ).records
    )
    check(
        "the group key is its own row's, never a rejected row's",
        [r.group_key for r in grouped] == ["a", "b"],
    )

    # The size and sha256 are verified when the records are exhausted, never before.
    bad = read(Source(data, sha_override="0" * 64))
    first = next(bad.records)
    check("a wrong sha256 still yields the first record", first.batch_position == 0)
    check(
        "...and is refused when the records are exhausted",
        code_of(lambda: list(bad.records)) is not None,
    )
    check(
        "a wrong sha256 read to the end is an import abort",
        type(_raised(lambda: list(read(Source(data, sha_override="0" * 64)).records)))
        is ic.ImportAborted,
    )
    check(
        "a wrong size read to the end is an import abort",
        type(_raised(lambda: list(read(Source(data, size_override=len(data) + 1)).records)))
        is ic.ImportAborted,
    )
    check(
        "the limits given are the ones used",
        type(
            _raised(
                lambda: list(
                    read(Source(data), limits=ic.ImportLimits(max_source_bytes=10)).records
                )
            )
        )
        is ic.ImportAborted
        and len(list(read(Source(data), limits=ic.ImportLimits()).records)) == 3,
    )
    # The drain: an importer may stop before the end of the source (none of today's do); the
    # reader still verifies the size and sha256 when its records are exhausted.
    from workers.data import dataset_mapping_review as review_module

    def early(reader_: Any, mapping: Any, **kwargs: Any) -> Iterator[Any]:
        first = next(iter(ic_events(data, MAPPING)))
        assert isinstance(first, ic.AcceptedRecord)
        next(reader_)  # one chunk only; the end of the source is never asked for
        yield first

    table: Any = review_module._EVENTS_BY_CONTENT_TYPE
    table["application/x-early-stop"] = early
    try:
        tail = read(Source(data + b"\n", content_type="application/x-early-stop",
                           sha_override=sha(data)))  # fmt: skip
        check(
            "an importer that stops early: the drain still verifies the sha256 (source_changed)",
            code_of(lambda: list(tail.records)) == "source_changed",
        )
        whole = read(Source(data, content_type="application/x-early-stop"))
        check(
            "...and an intact source drains clean",
            [r.batch_position for r in whole.records] == [0],
        )
    finally:
        del table["application/x-early-stop"]
    for label, error in (
        ("a dataset not found", upload_store.DatasetNotFoundError()),
        ("an inconsistent source", DatasetSourceInconsistentError("x")),
        ("an upload session not found", upload_store.UploadSessionNotFoundError()),
    ):

        def unopened(e: BaseException = error) -> object:
            return read(Source(data, error=e))

        check(f"{label}: source_unreadable", code_of(unopened) == "source_unreadable")
    check(
        "a content type with no importer: source_unreadable",
        code_of(lambda: read(Source(data, content_type="application/x-parquet")))
        == "source_unreadable",
    )
    check(
        "another failure propagates as itself",
        type(_raised(lambda: read(Source(data, error=RuntimeError("db"))))) is RuntimeError,
    )
    check(
        "the content type picks the importer (application/x-ndjson reads as JSON lines)",
        [r.batch_position for r in read(Source(data, content_type="application/x-ndjson")).records]
        == [0, 1, 2],
    )


def ic_events(data: bytes, mapping: Any) -> Iterator[Any]:
    from workers.data.dataset_mapping_review import _EVENTS_BY_CONTENT_TYPE

    reader_ = ic.ChunkReader(
        iter([data]), expected_size=len(data), expected_sha256=sha(data), limits=ic.DEFAULT_LIMITS
    )
    return _EVENTS_BY_CONTENT_TYPE["application/jsonl"](
        reader_,
        mapping,
        verified_content_type="application/jsonl",
        dataset_sha256=sha(data),
        limits=ic.DEFAULT_LIMITS,
        tool_schemas={},
        tool_argument_validator=lambda *a, **k: None,
    )


def _raised(action: Callable[[], object]) -> BaseException | None:
    try:
        action()
    except BaseException as exc:  # noqa: BLE001
        return exc
    return None


# -- the mount --------------------------------------------------------------------------------


def row(dataset: uuid.UUID, position: int, role: str, normalized: str) -> AssignmentRow:
    return AssignmentRow(
        record_id=f"{dataset}:{position}",
        source_dataset_id=str(dataset),
        batch_position=position,
        role=role,
        group_id=f"g-{dataset}-{position}",
        record_sha256=normalized,
        normalized_sha256=normalized,
    )


def record(dataset: uuid.UUID, position: int, normalized: str | None = None) -> Any:
    return reader.DatasetRecord(
        record_id=f"{dataset}:{position}",
        batch_position=position,
        source_index=position,
        group_key=None,
        normalized_sha256=normalized or f"{position:064x}",
        content={"messages": [{"role": "user", "content": f"{dataset}:{position}"}]},
        record_sha256=f"{position + 1:064x}",
    )


class Store:
    """Recording doubles of the store calls the mount makes."""

    def __init__(self) -> None:
        self.purpose: dict[uuid.UUID, str] = {DS_A: "training", DS_B: "validation"}
        self.missing: set[uuid.UUID] = set()
        self.approved: dict[uuid.UUID, str] = {}
        self.mapping_error: dict[uuid.UUID, str] = {}
        self.records: dict[uuid.UUID, list[Any]] = {
            DS_A: [record(DS_A, n) for n in range(4)],
            DS_B: [record(DS_B, n) for n in range(3)],
        }
        self.read_error: dict[uuid.UUID, BaseException] = {}
        self.calls: list[tuple[Any, ...]] = []
        self.sessions: list[Any] = []

    def get_dataset(self, session: Any, context: Any, **kw: Any) -> Any:
        self.calls.append(("get_dataset", context.organization_id, kw))
        if kw["dataset_id"] in self.missing or kw["project_id"] != PROJECT:
            raise upload_store.DatasetNotFoundError()
        return SimpleNamespace(purpose=self.purpose[kw["dataset_id"]])

    def resolve(self, session: Any, context: Any, **kw: Any) -> Any:
        self.calls.append(("resolve", context.organization_id, kw))
        dataset = kw["dataset_id"]
        if dataset in self.mapping_error:
            raise mapping_store.MappingStoreError(self.mapping_error[dataset])
        return SimpleNamespace(
            mapping=f"MAPPING-{dataset}",
            approved_purpose=self.approved.get(dataset, kw["purpose"]),
        )

    def read(self, session: Any, context: Any, **kw: Any) -> Any:
        self.calls.append(("read", context.organization_id, kw))
        dataset = kw["dataset_id"]
        if dataset in self.read_error and isinstance(
            self.read_error[dataset], reader.DatasetRecordReadError
        ):
            raise self.read_error[dataset]
        error = self.read_error.get(dataset)

        def records() -> Iterator[Any]:
            yield from self.records[dataset]
            if error is not None:
                raise error

        return reader.DatasetRecords(
            dataset_sha256="s", tool_schemas={"lookup": {"type": "object"}}, records=records()
        )

    @contextlib.contextmanager
    def scoped(self, factory: Any, context: Any) -> Iterator[str]:
        self.sessions.append((factory, context.organization_id))
        yield "SESSION"


@contextlib.contextmanager
def patched(store: Store) -> Iterator[Store]:
    saved = (
        upload_store.get_dataset,
        mapping_store.resolve_approved_mapping,
        reader.read_dataset_records,
        tenant_context.tenant_scoped_session_for,
    )
    upload_store.get_dataset = store.get_dataset
    mapping_store.resolve_approved_mapping = store.resolve
    reader.read_dataset_records = store.read
    tenant_context.tenant_scoped_session_for = store.scoped
    try:
        yield store
    finally:
        (
            upload_store.get_dataset,
            mapping_store.resolve_approved_mapping,
            reader.read_dataset_records,
            tenant_context.tenant_scoped_session_for,
        ) = saved


def good_rows() -> list[AssignmentRow]:
    return [
        row(DS_A, 2, "train", f"{2:064x}"),
        row(DS_B, 0, "validation", f"{0:064x}"),
        row(DS_A, 0, "train", f"{0:064x}"),
        row(DS_B, 2, "validation", f"{2:064x}"),
    ]


def mount_of(rows: list[AssignmentRow], project: uuid.UUID = PROJECT) -> Any:
    return tdm.TrainingDataMount(
        FACTORY,
        organization_id=ORG,
        project_id=project,
        rows=rows,
        role_sha256={"train": "t" * 64, "validation": "v" * 64},
        storage="STORAGE",
    )


def data_dir() -> Path:
    return Path(tempfile.mkdtemp(prefix="ftfr003p5a-")) / "job" / "data"


def left_behind(target: Path) -> list[str]:
    parent = target.parent
    return sorted(p.name for p in parent.iterdir()) if parent.exists() else []


def mount_suite() -> None:
    with patched(Store()) as store:
        target = data_dir()
        target.parent.mkdir(parents=True)
        mount = mount_of(good_rows())
        mounted = mount.mount(target)
        check(
            "the split files are written under data/, nothing else beside it",
            mounted.directory == target
            and sorted(p.name for p in target.iterdir()) == ["train.jsonl", "validation.jsonl"]
            and left_behind(target) == ["data"]
            and mounted.roles == ("train", "validation"),
        )
        splits = mount.splits_of(mounted)
        again = mount.splits_of(mounted)
        train, validation = splits
        check(
            "each role's conversations in the manifest's row order, with the project's schemas",
            [c.messages[0]["content"] for c in train.conversations] == [f"{DS_A}:2", f"{DS_A}:0"]
            and [c.messages[0]["content"] for c in validation.conversations]
            == [f"{DS_B}:0", f"{DS_B}:2"]
            and all(
                dict(c.tool_schemas) == {"lookup": {"type": "object"}}
                for c in [*train.conversations, *validation.conversations]
            ),
        )
        check(
            "each split carries its role, the manifest's role hash and its rows",
            (train.role, train.role_sha256, [r.record_id for r in train.rows])
            == ("train", "t" * 64, [f"{DS_A}:2", f"{DS_A}:0"])
            and (validation.role, validation.role_sha256) == ("validation", "v" * 64),
        )
        check(
            "splits_of reads the files again, the same each time",
            [[c.messages for c in s.conversations] for s in again]
            == [[c.messages for c in s.conversations] for s in splits],
        )
        lines = (target / "train.jsonl").read_text().splitlines()
        check(
            "the files are canonical JSON lines",
            lines
            == [
                json.dumps(json.loads(line), sort_keys=True, separators=(",", ":"))
                for line in lines
            ],
        )
        gets = [c for c in store.calls if c[0] == "get_dataset"]
        resolves = [c for c in store.calls if c[0] == "resolve"]
        reads = [c for c in store.calls if c[0] == "read"]
        check(
            "each source's dataset is read for this organization and project, held-out included",
            [(c[1], c[2]) for c in gets]
            == [
                (ORG, {"project_id": PROJECT, "dataset_id": DS_A, "include_held_out": True}),
                (ORG, {"project_id": PROJECT, "dataset_id": DS_B, "include_held_out": True}),
            ],
        )
        check(
            "its mapping is resolved for its own purpose, held-out excluded, with the storage",
            [(c[1], c[2]) for c in resolves]
            == [
                (ORG, {"project_id": PROJECT, "dataset_id": DS_A, "purpose": "training",
                       "storage": "STORAGE", "include_held_out": False}),
                (ORG, {"project_id": PROJECT, "dataset_id": DS_B, "purpose": "validation",
                       "storage": "STORAGE", "include_held_out": False}),
            ],
        )  # fmt: skip
        check(
            "every source is checked before any is read, then read with its own mapping",
            [c[0] for c in store.calls]
            == ["get_dataset", "resolve", "get_dataset", "resolve", "read", "read"]
            and [(c[2]["dataset_id"], c[2]["mapping"], c[2]["project_id"], c[2]["storage"])
                 for c in reads]
            == [(DS_A, f"MAPPING-{DS_A}", PROJECT, "STORAGE"),
                (DS_B, f"MAPPING-{DS_B}", PROJECT, "STORAGE")],
        )  # fmt: skip
        check(
            "every read is in this organization's tenant-scoped session",
            bool(store.sessions) and all(s == ("FACTORY", ORG) for s in store.sessions),
        )

    def refused(label: str, code: str, edit: Callable[[Store], object], rows: Any = None) -> Store:
        store = Store()
        edit(store)
        with patched(store):
            target = data_dir()
            target.parent.mkdir(parents=True)
            got = code_of(lambda: mount_of(rows if rows is not None else good_rows()).mount(target))
            check(f"{label}: {code} (got {got})", got == code)
            check(f"{label}: nothing left behind", left_behind(target) == [])
        return store

    for role in ("final_qualification", "development_eval"):
        store = refused(
            f"a {role} row among the training rows",
            "heldout_split_refused",
            lambda s: None,
            [*good_rows(), row(DS_A, 3, role, f"{3:064x}")],
        )
        check(f"a {role} row: refused before any store call", store.calls == [])
    for purpose in ("held_out_evaluation", "candidate_development", "baseline_only", "Training"):

        def with_purpose(s: Store, p: str = purpose) -> None:
            s.purpose[DS_B] = p

        store = refused(f"a {purpose} source dataset", "dataset_purpose_refused", with_purpose)
        check(
            f"a {purpose} source: nothing read, its mapping never resolved",
            [c[0] for c in store.calls] == ["get_dataset", "resolve", "get_dataset"],
        )
    store = refused(
        "a mapping approved for another purpose",
        "mapping_purpose_refused",
        lambda s: s.approved.__setitem__(DS_A, "validation"),
    )
    check("...nothing read", not any(c[0] == "read" for c in store.calls))
    refused(
        "a mapping the store refuses keeps the store's code",
        "mapping_reapproval_required",
        lambda s: s.mapping_error.__setitem__(DS_B, "mapping_reapproval_required"),
    )
    refused("another project's (or an unknown) dataset", "dataset_not_found",
            lambda s: s.missing.add(DS_B))  # fmt: skip
    store = Store()
    with patched(store):
        target = data_dir()
        target.parent.mkdir(parents=True)
        check(
            "the mount reads only the experiment's own project",
            code_of(lambda: mount_of(good_rows(), uuid.uuid4()).mount(target))
            == "dataset_not_found"
            and left_behind(target) == [],
        )
    refused(
        "a record whose normalized hash changed (the second source)",
        "record_content_changed",
        lambda s: s.records.__setitem__(DS_B, [record(DS_B, 0, "f" * 64), *s.records[DS_B][1:]]),
    )
    refused(
        "a record the version no longer holds",
        "record_missing",
        lambda s: s.records.__setitem__(DS_B, s.records[DS_B][:2]),
    )
    refused(
        "a source the reader cannot open",
        "source_unreadable",
        lambda s: s.read_error.__setitem__(
            DS_B, reader.DatasetRecordReadError("source_unreadable")
        ),
    )
    refused(
        "a source whose size or sha256 fails at the end of the read",
        "source_unreadable",
        lambda s: s.read_error.__setitem__(DS_B, ic.ImportAborted("failed", ABORT_CODE)),
    )

    # Exact spellings only: a row that did not come through AssignmentRow's own validation (or a
    # store answer in another spelling) is not normalized into acceptance.
    def tampered(base: AssignmentRow, **fields: Any) -> AssignmentRow:
        for name, value in fields.items():
            object.__setattr__(base, name, value)
        return base

    for spelled in ("Train", " train", "VALIDATION", "validation "):
        store = refused(
            f"a row whose role is spelled {spelled!r}",
            "heldout_split_refused",
            lambda s: None,
            [*good_rows(), tampered(row(DS_A, 3, "train", f"{3:064x}"), role=spelled)],
        )
        check(f"a row whose role is spelled {spelled!r}: no store call", store.calls == [])
    for spelled in ("Training", " training", "TRAINING"):

        def approved_as(s: Store, p: str = spelled) -> None:
            s.approved[DS_A] = p

        refused(
            f"a mapping whose approved purpose is spelled {spelled!r}",
            "mapping_purpose_refused",
            approved_as,
        )
    lettered = "ab" + "0" * 62

    def lettered_rows(normalized: str) -> list[AssignmentRow]:
        rows = good_rows()
        rows[1] = tampered(row(DS_B, 0, "validation", lettered), normalized_sha256=normalized)
        return rows

    def lettered_record(normalized: str) -> Callable[[Store], None]:
        def edit(s: Store) -> None:
            s.records[DS_B] = [record(DS_B, 0, normalized), *s.records[DS_B][1:]]

        return edit

    refused(
        "a record whose hash differs from the row's only in letter case",
        "record_content_changed",
        lettered_record(lettered.upper()),
        lettered_rows(lettered),
    )
    refused(
        "a row whose hash differs from the record's only in letter case",
        "record_content_changed",
        lettered_record(lettered),
        lettered_rows(lettered.upper()),
    )
    store = Store()
    lettered_record(lettered)(store)
    with patched(store):
        target = data_dir()
        target.parent.mkdir(parents=True)
        check(
            "control: the same row and record with the same hash mount",
            _raised(lambda: mount_of(lettered_rows(lettered)).mount(target)) is None
            and target.is_dir(),
        )
    # Only the roles the rows hold are written; text outside ASCII is escaped and read back.
    store = Store()
    spoken = "caf\u00e9 \u0645\u0631\u062d\u0628\u0627"
    store.records[DS_A][2] = reader.DatasetRecord(
        record_id=f"{DS_A}:2",
        batch_position=2,
        source_index=2,
        group_key=None,
        normalized_sha256=f"{2:064x}",
        content={"messages": [{"role": "user", "content": spoken}]},
        record_sha256=f"{3:064x}",
    )
    with patched(store):
        target = data_dir()
        target.parent.mkdir(parents=True)
        mount = mount_of([r for r in good_rows() if r.role == "train"])
        mounted = mount.mount(target)
        splits = mount.splits_of(mounted)
        check(
            "train rows only: one role, one file, one split",
            mounted.roles == ("train",)
            and sorted(p.name for p in target.iterdir()) == ["train.jsonl"]
            and [s.role for s in splits] == ["train"]
            and [r.record_id for r in splits[0].rows] == [f"{DS_A}:2", f"{DS_A}:0"],
        )
        check(
            "the file is ASCII bytes and the text is read back as it was",
            all(byte < 128 for byte in (target / "train.jsonl").read_bytes())
            and splits[0].conversations[0].messages[0]["content"] == spoken,
        )
        check(
            "only the train source was checked and read",
            {c[2]["dataset_id"] for c in store.calls} == {DS_A},
        )
    # An existing data/ (or a symlink there) is never written into.
    with patched(Store()):
        target = data_dir()
        target.mkdir(parents=True)
        check(
            "an existing data directory: mount_directory_exists",
            code_of(lambda: mount_of(good_rows()).mount(target)) == "mount_directory_exists"
            and list(target.iterdir()) == [],
        )
        link = data_dir()
        link.parent.mkdir(parents=True)
        link.symlink_to(tempfile.mkdtemp())
        check(
            "a symlink at data/: mount_directory_exists",
            code_of(lambda: mount_of(good_rows()).mount(link)) == "mount_directory_exists",
        )
    # A partial mount: the write fails part-way (the second split file, or the final rename).
    # It is a typed refusal and nothing is left behind; an interrupt is not swallowed.
    real_write, real_rename = Path.write_text, Path.rename

    def failing_write(error: BaseException) -> Callable[..., Any]:
        def write(self: Path, *args: Any, **kwargs: Any) -> Any:
            if self.name == "validation.jsonl":
                real_write(self, "partial", "ascii")
                raise error
            return real_write(self, *args, **kwargs)

        return write

    def failing_rename(self: Path, target: Any) -> Any:
        if self.name == "data.mounting":
            raise OSError(18, "cross-device")
        return real_rename(self, target)

    for label, attribute, fault, expected in (
        ("the second split file cannot be written", "write_text",
         failing_write(OSError(28, "no space")), "mount_write_failed"),
        ("the rename into place fails", "rename", failing_rename, "mount_write_failed"),
        ("an interrupt during the write", "write_text",
         failing_write(KeyboardInterrupt()), "KeyboardInterrupt"),
    ):  # fmt: skip
        with patched(Store()):
            target = data_dir()
            target.parent.mkdir(parents=True)
            setattr(Path, attribute, fault)

            def attempt(t: Path = target) -> object:
                return mount_of(good_rows()).mount(t)

            try:
                raised = _raised(attempt)
            finally:
                Path.write_text, Path.rename = real_write, real_rename  # type: ignore[method-assign]
            got = getattr(raised, "code", type(raised).__name__)
            check(f"{label}: {expected} (got {got})", got == expected)
            check(
                f"{label}: BLOCKED",
                expected != "mount_write_failed" or getattr(raised, "state", None) == "blocked",
            )
            check(f"{label}: no data/ and no scratch left behind", left_behind(target) == [])
    check(
        "the codes are BLOCKED and declared",
        tdm.TrainingDataMountError("record_missing").state == "blocked"
        and set(tdm.MOUNT_ERROR_CODES)
        >= {"heldout_split_refused", "dataset_purpose_refused", "mapping_purpose_refused",
            "record_missing", "record_content_changed", "source_unreadable",
            "dataset_not_found", "mount_directory_exists", "mount_write_failed"}
        and tdm.TRAINABLE_PURPOSES == frozenset({"training", "validation"}),
    )  # fmt: skip


def main() -> None:
    reader_suite()
    mount_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} shared reader and training mount: all checks passed")


if __name__ == "__main__":
    main()
