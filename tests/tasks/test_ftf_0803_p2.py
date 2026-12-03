#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,assignment,misc,no-untyped-def,var-annotated,call-arg,return-value,method-assign"
# ruff: noqa: E501
"""FTF-0803-P2 negative-test proof (no database server, no GPU, no network): the durable device
lease store and its worker binding, over a real SQLite database.

The unique-index exclusivity, row-level security, the one-way trigger, sequence-drawn fencing
epochs and true concurrency are PostgreSQL's and are proven on a live PostgreSQL by
`tests/integration/test_ftf_0803_p2_device_leases.py`. This file proves the code around them:

G  request validation: every malformed holder / VRAM / device list is `invalid_request` and writes
   nothing; the happy path writes exactly one active row with the candidate's own numbers and one
   content-free audit event; the same holder replays (same lease, no second row, no second
   audit) or conflicts (a different request);
H  eligibility: free VRAM and total VRAM must cover the request, devices are tried in index order
   whatever order they are listed in, nothing eligible is `no_device_with_capacity`, every
   eligible device leased is `device_busy`; the unique index (real, in SQLite) refuses a second
   active lease on a device for ANOTHER organization too;
I  races, by committing the competitor's row between the store's read and its insert (the real
   unique index then refuses the insert, reported the way psycopg reports it): another holder took
   the device -> the next device; the same holder won -> a replay (or a conflict for a different
   request) even when the DEVICE index fired first; every device taken -> `device_busy`; an
   unrelated integrity error propagates (never swallowed into a refusal); a holder-index violation
   with no visible row propagates;
J  `get_device_lease` / `release_device_lease`: found; another organization's id and a random id are
   the same `lease_not_found`; the release is the one-way active -> released UPDATE with one audit
   event, a second release is a replay with no second audit and the same release time, a release
   lost to a concurrent caller is a replay; a release is bound to the lease's holder and fencing
   epoch (FTF-0802-F1): a wrong holder is `lease_holder_mismatch`, a stale epoch `stale_epoch`,
   malformed ones `invalid_request`, active or released, and none of them changes the row;
K  `SqlLeaseStore`: rows map to the provider's `LeaseRow` field for field, the store's refusals
   become `LeaseStoreRefused` with the same code, a database fault propagates, `from_environment`
   refuses a missing URL and builds the engine with the pool reset guard.

N  boundaries and variants: error codes are exact (no case / whitespace tolerance), request bounds are
   inclusive at their edge, holders are exact strings, a replay attempts no write, constraint names
   are matched exactly, release validates its id, the binding and the worker entry carry the
   request id and organization.
M  migration 0044 as the SQL `alembic --sql` renders (offline): every statement equals the reviewed
   text, the chain is 0043_review_queues -> 0044, and Law 18 is restated independently (RLS enabled + forced, a
   tenant policy, no allow-all, no DELETE / TRUNCATE grant, UPDATE only on the lifecycle columns).

Run: `uv run python3 tests/tasks/test_ftf_0803_p2.py`
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy import create_engine, event, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from workers.training import device_lease_binding as binding  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402

from app.compute import device_lease_store as store  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402

CID = "FTF-0803-P2"
FAILURES: list[str] = []
CHECKS = [0]
GIB = 1024**3
ORG1 = uuid.UUID("1a1a1a1a-2b2b-4c3c-8d4d-5e5e5e5e5e5e")
ORG2 = uuid.UUID("2a2a2a2a-3b3b-4c3c-8d4d-6e6e6e6e6e6e")
ACTOR = store.DeviceLeaseActor("worker", "training-worker", "req-p2")


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


class Audit:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def __call__(self, session: Session, **kwargs: Any) -> None:
        self.events.append(kwargs)


class PgOrig:
    """What psycopg puts on `IntegrityError.orig`: an error carrying `diag.constraint_name`."""

    def __init__(self, name: str | None) -> None:
        self.diag = type("Diag", (), {"constraint_name": name})()

    def __str__(self) -> str:
        return f"violates {self.diag.constraint_name}"


def pg_name(message: str) -> str | None:
    """Which PostgreSQL index SQLite's own refusal corresponds to (by the columns it names)."""
    if "compute_device_leases.provider" in message and "device_uuid" in message:
        return "uq_compute_device_leases_active_device"
    if "compute_device_leases.organization_id" in message and "holder_ref" in message:
        return "uq_compute_device_leases_active_holder"
    return None


class PgLikeSession(Session):
    """A real SQLite session whose `flush` reports a refused insert the way psycopg does, and which
    can commit a competitor's insert just before the store opens its savepoint (a race): each
    entry of `rivals` is consumed by one `begin_nested`."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.rivals: list[Any] = []
        self.savepoints = 0

    def begin_nested(self):
        self.savepoints += 1
        if self.rivals:
            rival = self.rivals.pop(0)
            if rival is not None:
                rival(self)
        return super().begin_nested()

    def flush(self, objects=None):
        try:
            return super().flush(objects)
        except IntegrityError as exc:
            raise IntegrityError(
                exc.statement, exc.params, PgOrig(pg_name(str(exc.orig)))
            ) from exc.orig


class World:
    def __init__(self, session: PgLikeSession, audit: Audit) -> None:
        self.session = session
        self.audit = audit
        self.ctx1 = TenantContext(organization_id=ORG1)
        self.ctx2 = TenantContext(organization_id=ORG2)

    def rows(self, where: str = "1 = 1") -> list[dict[str, Any]]:
        got = self.session.execute(
            text(f"SELECT * FROM compute_device_leases WHERE {where} ORDER BY device_index")
        ).mappings()
        return [dict(r) for r in got]

    def insert(self, org: uuid.UUID, device: str, holder: str, state: str = "active") -> str:
        lease_id = uuid.uuid4()
        self.session.execute(
            text(
                "INSERT INTO compute_device_leases (id, organization_id, provider, device_uuid, device_index, device_name, "
                "device_memory_total_bytes, holder_ref, min_vram_bytes, state, released_at, created_by) "
                "VALUES (:i, :o, 'local_nvidia', :d, 9, 'rival', :t, :h, 1, :s, :r, 'rival')"
            ),
            {
                "i": lease_id.hex,
                "o": org.hex,
                "d": device,
                "t": 80 * GIB,
                "h": holder,
                "s": state,
                "r": None if state == "active" else "2026-12-01 00:00:00",
            },
        )
        return str(lease_id)

    def acquire(self, ctx: TenantContext, holder: str, vram: int, cands: Any) -> Any:
        return store.acquire_device_lease(
            self.session, ctx, ACTOR, holder_ref=holder, min_vram_bytes=vram, candidates=cands
        )


def passthrough(
    session: Session, organization_id: uuid.UUID, statement: Any, params: Any = None
) -> Any:
    return session.execute(statement)


@contextlib.contextmanager
def sqlite_world() -> Iterator[World]:
    engine = create_engine("sqlite://")
    epoch = [0]

    @event.listens_for(engine, "connect")
    def _udf(dbapi_connection: Any, _record: Any) -> None:
        def nextval(_sequence: str) -> int:
            epoch[0] += 1
            return epoch[0]

        dbapi_connection.create_function("nextval", 1, nextval)

    store.ComputeDeviceLease.__table__.create(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE UNIQUE INDEX uq_compute_device_leases_active_device ON compute_device_leases (provider, device_uuid) WHERE state = 'active'"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX uq_compute_device_leases_active_holder ON compute_device_leases (organization_id, holder_ref) WHERE state = 'active'"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX uq_compute_device_leases_epoch ON compute_device_leases (fencing_epoch)"
            )
        )
    audit = Audit()
    saved = (store.execute_tenant_scoped, store.write_audit_event)
    store.execute_tenant_scoped = passthrough
    store.write_audit_event = audit
    with PgLikeSession(engine) as session:
        try:
            yield World(session, audit)
        finally:
            store.execute_tenant_scoped, store.write_audit_event = saved
    engine.dispose()


def cands(*specs: tuple[int, str, int, int]) -> tuple[store.DeviceCandidate, ...]:
    return tuple(
        store.DeviceCandidate(
            index=i, name=f"NVIDIA TEST-{i}", uuid=u, memory_total_bytes=t, memory_free_bytes=f
        )
        for i, u, t, f in specs
    )


TWO = cands((0, "GPU-t-0001", 80 * GIB, 79 * GIB), (1, "GPU-t-0002", 80 * GIB, 79 * GIB))
ONE = cands((0, "GPU-t-0001", 80 * GIB, 79 * GIB))


def code_of(fn: Any) -> str | None:
    try:
        fn()
    except store.DeviceLeaseError as exc:
        check("ERR", f"a refusal's text is its code only ({exc})", str(exc) == exc.code)
        return exc.code
    except BaseException as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return None


def part_g_requests_and_happy_path() -> None:
    with sqlite_world() as w:
        bad: list[tuple[str, Any, Any, Any]] = [
            ("empty holder", "", GIB, TWO),
            ("long holder", "h" * 129, GIB, TWO),
            ("holder with a space", "a b", GIB, TWO),
            ("holder with a newline", "a\nb", GIB, TWO),
            ("non-str holder", 7, GIB, TWO),
            ("zero vram", "h", 0, TWO),
            ("negative vram", "h", -5, TWO),
            ("bool vram", "h", True, TWO),
            ("float vram", "h", 1.5, TWO),
            ("str vram", "h", "10", TWO),
            ("huge vram", "h", 2**50 + 1, TWO),
            ("no devices", "h", GIB, ()),
            ("devices not a sequence", "h", GIB, 5),
            ("devices a str", "h", GIB, "GPU"),
            (
                "65 devices",
                "h",
                GIB,
                tuple(cands((i, f"GPU-n-{i:04d}", GIB, GIB))[0] for i in range(65)),
            ),
            ("device not a DeviceCandidate", "h", GIB, ({"index": 0},)),
            (
                "duplicate device uuid",
                "h",
                GIB,
                cands((0, "GPU-d", GIB, GIB), (1, "GPU-d", GIB, GIB)),
            ),
            (
                "duplicate device index",
                "h",
                GIB,
                cands((0, "GPU-d1", GIB, GIB), (0, "GPU-d2", GIB, GIB)),
            ),
            ("negative device index", "h", GIB, cands((-1, "GPU-d", GIB, GIB))),
            ("bool device index", "h", GIB, (store.DeviceCandidate(True, "n", "GPU-d", GIB, GIB),)),
            ("free above total", "h", GIB, cands((0, "GPU-d", GIB, 2 * GIB))),
            ("negative free", "h", GIB, cands((0, "GPU-d", GIB, -1))),
            ("empty device uuid", "h", GIB, cands((0, "", GIB, GIB))),
            ("65-char device uuid", "h", GIB, cands((0, "G" * 65, GIB, GIB))),
            ("space in device uuid", "h", GIB, cands((0, "GPU d", GIB, GIB))),
            ("empty device name", "h", GIB, (store.DeviceCandidate(0, "", "GPU-d", GIB, GIB),)),
            (
                "201-char device name",
                "h",
                GIB,
                (store.DeviceCandidate(0, "n" * 201, "GPU-d", GIB, GIB),),
            ),
            ("non-str device name", "h", GIB, (store.DeviceCandidate(0, 5, "GPU-d", GIB, GIB),)),
            ("float total", "h", GIB, (store.DeviceCandidate(0, "n", "GPU-d", 1.5 * GIB, GIB),)),
        ]
        for label, holder, vram, devices in bad:
            got = code_of(
                lambda holder=holder, vram=vram, devices=devices: w.acquire(
                    w.ctx1, holder, vram, devices
                )
            )
            check("G1", f"{label}: invalid_request (got {got})", got == "invalid_request")
        check(
            "G1",
            "no malformed request wrote a row or an audit event",
            w.rows() == [] and w.audit.events == [],
        )
        for case in (
            "a 128-char holder",
            "a 64-char device uuid",
            "a 200-char device name",
            "a free==total device",
        ):
            holder = "h" * 128 if case.startswith("a 128") else "h"
            device = "G" * 64 if "64-char" in case else "GPU-ok"
            name = "n" * 200 if "200" in case else "n"
            free = GIB if "free==total" in case else GIB // 2
            got = code_of(
                lambda holder=holder, device=device, name=name, free=free: w.acquire(
                    w.ctx1, holder, GIB // 4, (store.DeviceCandidate(0, name, device, GIB, free),)
                )
            )
            check("G1", f"{case} is accepted at its boundary (got {got})", got is None)
            w.session.execute(text("DELETE FROM compute_device_leases"))
        w.audit.events.clear()

        got = w.acquire(w.ctx1, "job-1", 10 * GIB, TWO)
        check("G2", "a fresh lease is not a replay", got.replayed is False)
        rows = w.rows()
        check("G2", "exactly one row", len(rows) == 1)
        r = rows[0]
        check(
            "G2",
            f"the row carries the request and the candidate's own numbers ({r})",
            r["organization_id"] == ORG1.hex
            and r["provider"] == "local_nvidia"
            and r["device_uuid"] == "GPU-t-0001"
            and r["device_index"] == 0
            and r["device_name"] == "NVIDIA TEST-0"
            and r["device_memory_total_bytes"] == 80 * GIB
            and r["holder_ref"] == "job-1"
            and r["min_vram_bytes"] == 10 * GIB
            and r["state"] == "active"
            and r["released_at"] is None
            and r["created_by"] == "training-worker"
            and r["fencing_epoch"] == got.lease.fencing_epoch
            and r["fencing_epoch"] >= 1
            and r["acquired_at"] is not None,
        )
        check(
            "G2",
            "the returned lease is the stored row",
            str(got.lease.id) == str(uuid.UUID(r["id"])) and got.lease.fencing_epoch >= 1,
        )
        check("G3", "one audit event", len(w.audit.events) == 1)
        e = w.audit.events[0]
        check(
            "G3",
            f"the audit event is content-free and bound to the lease ({e})",
            e["organization_id"] == ORG1
            and e["actor_type"] == "worker"
            and e["actor_id"] == "training-worker"
            and e["action"] == "compute_device_lease.acquire"
            and e["resource_type"] == "compute_device_lease"
            and e["resource_id"] == str(got.lease.id)
            and e["request_id"] == "req-p2"
            and e["details"]
            == {
                "provider": "local_nvidia",
                "device_index": 0,
                "fencing_epoch": got.lease.fencing_epoch,
            },
        )
        again = w.acquire(w.ctx1, "job-1", 10 * GIB, TWO)
        check(
            "G4",
            "the same holder and request replays the same lease",
            again.replayed is True and again.lease.id == got.lease.id,
        )
        check(
            "G4",
            "a replay wrote no row and no audit event",
            len(w.rows()) == 1 and len(w.audit.events) == 1,
        )
        check(
            "G4",
            "a replay ignores which devices were offered",
            w.acquire(w.ctx1, "job-1", 10 * GIB, ONE).replayed is True,
        )
        check(
            "G5",
            "the same holder with a different request is holder_conflict",
            code_of(lambda: w.acquire(w.ctx1, "job-1", 20 * GIB, TWO)) == "holder_conflict",
        )
        check(
            "G5",
            "a SMALLER request from the same holder is a conflict too",
            code_of(lambda: w.acquire(w.ctx1, "job-1", 5 * GIB, TWO)) == "holder_conflict",
        )
        check("G5", "and nothing was written", len(w.rows()) == 1 and len(w.audit.events) == 1)
        other = w.acquire(w.ctx2, "job-1", 10 * GIB, TWO)
        check(
            "G6",
            "ANOTHER organization with the same holder text is its own holder (next device)",
            other.replayed is False
            and other.lease.device_index == 1
            and other.lease.organization_id == ORG2,
        )


def part_h_eligibility() -> None:
    with sqlite_world() as w:
        check(
            "H1",
            "free VRAM below the request is skipped (nothing else listed)",
            code_of(
                lambda: w.acquire(w.ctx1, "h1", 10 * GIB, cands((0, "GPU-a", 80 * GIB, 5 * GIB)))
            )
            == "no_device_with_capacity",
        )
        check(
            "H1",
            "total VRAM below the request is skipped",
            code_of(
                lambda: w.acquire(w.ctx1, "h2", 100 * GIB, cands((0, "GPU-a", 80 * GIB, 80 * GIB)))
            )
            == "no_device_with_capacity",
        )
        check(
            "H1",
            "free VRAM == request is enough",
            code_of(
                lambda: w.acquire(w.ctx1, "h3", 5 * GIB, cands((0, "GPU-a", 80 * GIB, 5 * GIB)))
            )
            is None,
        )
        w.session.execute(text("DELETE FROM compute_device_leases"))
        check(
            "H2",
            "free VRAM one byte short is not enough",
            code_of(
                lambda: w.acquire(w.ctx1, "h4", 5 * GIB + 1, cands((0, "GPU-a", 80 * GIB, 5 * GIB)))
            )
            == "no_device_with_capacity",
        )
        check("H2", "nothing was written by the refusals", w.rows() == [])
        # index order whatever order the devices are listed in; the small one is skipped
        mixed = cands(
            (2, "GPU-c", 80 * GIB, 79 * GIB),
            (1, "GPU-b", 80 * GIB, 79 * GIB),
            (0, "GPU-a", 80 * GIB, 1 * GIB),
        )
        got = w.acquire(w.ctx1, "h5", 10 * GIB, mixed)
        check(
            "H3",
            f"the lowest ELIGIBLE index is leased (got {got.lease.device_index})",
            got.lease.device_index == 1,
        )
        got2 = w.acquire(w.ctx2, "h6", 10 * GIB, mixed)
        check("H3", "the next holder gets the next eligible device", got2.lease.device_index == 2)
        check(
            "H4",
            "every eligible device leased is device_busy",
            code_of(lambda: w.acquire(w.ctx1, "h7", 10 * GIB, mixed)) == "device_busy",
        )
        check(
            "H4",
            "an ineligible-only request is still no_device_with_capacity, not busy",
            code_of(lambda: w.acquire(w.ctx1, "h8", 200 * GIB, mixed)) == "no_device_with_capacity",
        )
        check(
            "H5",
            "the active-device index refuses a second active row from another organization (real SQLite)",
            _sql_refused(w, ORG2, "GPU-b", "steal"),
        )
        check(
            "H5",
            "the active-holder index refuses a second active row for the same holder",
            _sql_refused(w, ORG1, "GPU-fresh", "h5"),
        )
        check(
            "H5",
            "a released row may share the device",
            not _sql_refused(w, ORG2, "GPU-b", "history", state="released"),
        )
        # releasing frees the device for the next holder, with a larger epoch
        old_epoch = got.lease.fencing_epoch
        store.release_device_lease(
            w.session, w.ctx1, ACTOR, got.lease.id, holder_ref="h5", fencing_epoch=old_epoch
        )
        reuse = w.acquire(w.ctx2, "h9", 10 * GIB, mixed)
        check(
            "H6",
            "the freed device is leased again",
            reuse.lease.device_index == 1 and reuse.replayed is False,
        )
        check("H6", "with a strictly larger fencing epoch", reuse.lease.fencing_epoch > old_epoch)
        store.release_device_lease(
            w.session,
            w.ctx2,
            ACTOR,
            reuse.lease.id,
            holder_ref="h9",
            fencing_epoch=reuse.lease.fencing_epoch,
        )
        back = w.acquire(w.ctx1, "h5", 10 * GIB, mixed)
        check(
            "H6",
            "a holder that released may lease again (a new lease)",
            back.replayed is False and back.lease.id != got.lease.id,
        )


def _sql_refused(w: World, org: uuid.UUID, device: str, holder: str, state: str = "active") -> bool:
    try:
        with w.session.begin_nested():
            w.insert(org, device, holder, state)
            w.session.flush()
    except IntegrityError:
        return True
    return False


def part_i_races() -> None:
    # another holder takes device 0 just before our insert -> the next device
    with sqlite_world() as w:
        w.session.rivals = [lambda s: w.insert(ORG2, "GPU-t-0001", "rival")]
        got = w.acquire(w.ctx1, "i1", 10 * GIB, TWO)
        check(
            "I1",
            f"a device lost to a rival is skipped, the next is leased (got {got.lease.device_index})",
            got.lease.device_index == 1 and got.replayed is False,
        )
        check(
            "I1",
            "exactly the rival's row and ours exist, one audit event",
            len(w.rows()) == 2 and len(w.audit.events) == 1,
        )
    # every device lost -> device_busy
    with sqlite_world() as w:
        w.session.rivals = [
            lambda s: w.insert(ORG2, "GPU-t-0001", "rival-1"),
            lambda s: w.insert(ORG2, "GPU-t-0002", "rival-2"),
        ]
        got = code_of(lambda: w.acquire(w.ctx1, "i2", 10 * GIB, TWO))
        check("I2", f"every device lost to rivals is device_busy (got {got})", got == "device_busy")
        check(
            "I2",
            "and our rows were not left behind, nothing audited",
            len(w.rows("holder_ref = 'i2'")) == 0 and w.audit.events == [],
        )
    # the SAME holder wins the race and the DEVICE index fires first -> a replay, not device_busy
    with sqlite_world() as w:
        w.session.rivals = [lambda s: w.insert(ORG1, "GPU-t-0001", "i3")]
        got = code_of(lambda: w.acquire(w.ctx1, "i3", 1, ONE))
        check(
            "I3",
            f"same holder, same request, device index first: the winner's lease is replayed (got {got})",
            got is None,
        )
        check("I3", "and no second row exists", len(w.rows()) == 1 and w.audit.events == [])
    with sqlite_world() as w:
        w.session.rivals = [lambda s: w.insert(ORG1, "GPU-t-0001", "i4")]
        got = code_of(lambda: w.acquire(w.ctx1, "i4", 10 * GIB, ONE))
        check(
            "I4",
            f"same holder, DIFFERENT request, device index first: holder_conflict (got {got})",
            got == "holder_conflict",
        )
    # the same holder wins and the HOLDER index fires first (device differs)
    with sqlite_world() as w:
        w.session.rivals = [lambda s: w.insert(ORG1, "GPU-t-0002", "i5")]
        got = code_of(lambda: w.acquire(w.ctx1, "i5", 1, ONE))
        check("I5", f"holder index first, same request: replayed (got {got})", got is None)
    with sqlite_world() as w:
        w.session.rivals = [lambda s: w.insert(ORG1, "GPU-t-0002", "i6")]
        got = code_of(lambda: w.acquire(w.ctx1, "i6", 10 * GIB, ONE))
        check(
            "I6",
            f"holder index first, different request: holder_conflict (got {got})",
            got == "holder_conflict",
        )
    # an integrity error that is neither index propagates
    with sqlite_world() as w:
        original = PgLikeSession.flush

        def unrelated(self, objects=None):
            if not _pending_lease(self):
                return original(self, objects)
            raise IntegrityError("INSERT", {}, PgOrig("ck_compute_device_leases_numbers"))

        PgLikeSession.flush = unrelated
        try:
            got = code_of(lambda: w.acquire(w.ctx1, "i7", GIB, ONE))
        finally:
            PgLikeSession.flush = original
        check(
            "I7",
            f"an unrelated integrity error propagates, not a refusal (got {got})",
            got is not None and got.startswith("IntegrityError"),
        )
        check("I7", "and nothing was written", w.rows() == [] and w.audit.events == [])
    with sqlite_world() as w:
        original = PgLikeSession.flush

        def nameless(self, objects=None):
            if not _pending_lease(self):
                return original(self, objects)
            raise IntegrityError("INSERT", {}, PgOrig(None))

        PgLikeSession.flush = nameless
        try:
            got = code_of(lambda: w.acquire(w.ctx1, "i8", GIB, ONE))
        finally:
            PgLikeSession.flush = original
        check(
            "I8",
            f"an integrity error with no constraint name propagates (got {got})",
            got is not None and got.startswith("IntegrityError"),
        )
    # a holder-index violation with no visible row is a real fault, not a replay
    with sqlite_world() as w:
        original = PgLikeSession.flush

        def phantom(self, objects=None):
            if not _pending_lease(self):
                return original(self, objects)
            raise IntegrityError("INSERT", {}, PgOrig("uq_compute_device_leases_active_holder"))

        PgLikeSession.flush = phantom
        try:
            got = code_of(lambda: w.acquire(w.ctx1, "i9", GIB, ONE))
        finally:
            PgLikeSession.flush = original
        check(
            "I9",
            f"holder-index violation with no visible lease propagates (got {got})",
            got is not None and got.startswith("IntegrityError"),
        )
    # a device-index violation with no visible rival row (it vanished) moves on to the next device
    with sqlite_world() as w:
        original = PgLikeSession.flush
        n = [0]

        def first_fails(self, objects=None):
            if not _pending_lease(self):
                return original(self, objects)
            n[0] += 1
            if n[0] == 1:
                raise IntegrityError("INSERT", {}, PgOrig("uq_compute_device_leases_active_device"))
            return original(self, objects)

        PgLikeSession.flush = first_fails
        try:
            got = w.acquire(w.ctx1, "i10", GIB, TWO)
        finally:
            PgLikeSession.flush = original
        check(
            "I10",
            "a device refused with no holder row moves on to the next device",
            got.lease.device_index == 1,
        )


def part_j_get_and_release() -> None:
    with sqlite_world() as w:
        got = w.acquire(w.ctx1, "j1", GIB, TWO).lease
        found = store.get_device_lease(w.session, w.ctx1, got.id)
        check("J1", "get returns the lease", found.id == got.id and found.state == "active")
        for label, ctx, lease_id in (
            ("another organization's", w.ctx2, got.id),
            ("a random", w.ctx1, uuid.uuid4()),
        ):
            check(
                "J2",
                f"get of {label} id is lease_not_found",
                code_of(
                    lambda ctx=ctx, lease_id=lease_id: store.get_device_lease(
                        w.session, ctx, lease_id
                    )
                )
                == "lease_not_found",
            )
            check(
                "J2",
                f"release of {label} id is lease_not_found",
                code_of(
                    lambda ctx=ctx, lease_id=lease_id: store.release_device_lease(
                        w.session,
                        ctx,
                        ACTOR,
                        lease_id,
                        holder_ref="j1",
                        fencing_epoch=got.fencing_epoch,
                    )
                )
                == "lease_not_found",
            )
        for bad in ("x", None, 5, got.id.hex, str(got.id)):
            check(
                "J3",
                f"get with a non-UUID {bad!r} is invalid_request",
                code_of(lambda bad=bad: store.get_device_lease(w.session, w.ctx1, bad))
                == "invalid_request",
            )
        check(
            "J3",
            "another organization's release changed nothing",
            w.rows()[0]["state"] == "active" and len(w.audit.events) == 1,
        )
        # FTF-0802-F1: a release is bound to the lease's holder AND fencing epoch
        before = w.rows()
        for label, holder, epoch in (
            ("an empty holder", "", got.fencing_epoch),
            ("a non-str holder", 5, got.fencing_epoch),
            ("a zero epoch", "j1", 0),
            ("a negative epoch", "j1", -1),
            ("a bool epoch", "j1", True),
            ("a str epoch", "j1", str(got.fencing_epoch)),
            ("a float epoch", "j1", float(got.fencing_epoch)),
            ("a None epoch", "j1", None),
        ):
            check(
                "J8",
                f"release with {label} is invalid_request",
                code_of(
                    lambda holder=holder, epoch=epoch: store.release_device_lease(
                        w.session, w.ctx1, ACTOR, got.id, holder_ref=holder, fencing_epoch=epoch
                    )
                )
                == "invalid_request",
            )
        _release_refusals(w, got, "j1", "active lease")
        check(
            "J8",
            "no refused release changed the row or wrote an audit event",
            w.rows() == before and len(w.audit.events) == 1,
        )

        done = store.release_device_lease(
            w.session, w.ctx1, ACTOR, got.id, holder_ref="j1", fencing_epoch=got.fencing_epoch
        )
        check("J4", "release is not a replay the first time", done.already_released is False)
        check(
            "J4",
            "state released with a release time",
            done.lease.state == "released" and done.lease.released_at is not None,
        )
        row = w.rows()[0]
        check(
            "J4",
            "the stored row is released and keeps its identity",
            row["state"] == "released"
            and row["released_at"] is not None
            and row["holder_ref"] == "j1"
            and row["fencing_epoch"] == got.fencing_epoch
            and row["device_uuid"] == got.device_uuid,
        )
        rel = [e for e in w.audit.events if e["action"] == "compute_device_lease.release"]
        check(
            "J5",
            f"one content-free release audit event ({rel})",
            len(rel) == 1
            and rel[0]["resource_id"] == str(got.id)
            and rel[0]["organization_id"] == ORG1
            and rel[0]["details"]
            == {
                "provider": "local_nvidia",
                "device_index": got.device_index,
                "fencing_epoch": got.fencing_epoch,
            }
            and rel[0]["actor_id"] == "training-worker",
        )
        released_at = row["released_at"]
        again = store.release_device_lease(
            w.session, w.ctx1, ACTOR, got.id, holder_ref="j1", fencing_epoch=got.fencing_epoch
        )
        check(
            "J6",
            "a second release is a replay with the SAME release time and no new audit",
            again.already_released is True
            and w.rows()[0]["released_at"] == released_at
            and len([e for e in w.audit.events if e["action"].endswith("release")]) == 1,
        )
        check(
            "J6",
            "get reads the released lease",
            store.get_device_lease(w.session, w.ctx1, got.id).state == "released",
        )
        # a released lease still refuses a foreign holder or a stale epoch (never a silent replay)
        released_rows = w.rows()
        _release_refusals(w, got, "j1", "released lease")
        check(
            "J8",
            "a refused release of a released lease changed nothing and wrote no audit event",
            w.rows() == released_rows
            and len([e for e in w.audit.events if e["action"].endswith("release")]) == 1,
        )

    # a release lost to a concurrent caller between the read and the update is a replay
    with sqlite_world() as w:
        got = w.acquire(w.ctx1, "j7", GIB, TWO).lease
        real = store.execute_tenant_scoped

        def lose_race(session: Session, org: uuid.UUID, statement: Any, params: Any = None) -> Any:
            if type(statement).__name__ == "Update":
                session.execute(
                    text(
                        "UPDATE compute_device_leases SET state = 'released', released_at = '2026-12-01 00:00:00'"
                    )
                )
            return real(session, org, statement, params)

        store.execute_tenant_scoped = lose_race
        try:
            lost = store.release_device_lease(
                w.session, w.ctx1, ACTOR, got.id, holder_ref="j7", fencing_epoch=got.fencing_epoch
            )
        finally:
            store.execute_tenant_scoped = real
        check(
            "J7",
            "a release lost to a concurrent caller reads as a replay",
            lost.already_released is True and lost.lease.state == "released",
        )
        check(
            "J7",
            "and writes no release audit event",
            [e for e in w.audit.events if e["action"].endswith("release")] == [],
        )


def _release_refusals(w: World, lease: Any, holder: str, label: str) -> None:
    """A wrong holder is lease_holder_mismatch and a stale epoch is stale_epoch (FTF-0802-F1)."""
    for what, h, epoch, code in (
        ("another holder", holder + "-other", lease.fencing_epoch, "lease_holder_mismatch"),
        (
            "a holder differing only in case",
            holder.upper(),
            lease.fencing_epoch,
            "lease_holder_mismatch",
        ),
        (
            "another holder at a stale epoch",
            holder + "-other",
            lease.fencing_epoch + 1,
            "lease_holder_mismatch",
        ),
        ("a newer epoch", holder, lease.fencing_epoch + 1, "stale_epoch"),
        (
            "an older epoch",
            holder,
            max(lease.fencing_epoch - 1, 1) if lease.fencing_epoch > 1 else lease.fencing_epoch + 2,
            "stale_epoch",
        ),
    ):
        check(
            "J8",
            f"{label}: release by {what} is {code}",
            code_of(
                lambda h=h, epoch=epoch: store.release_device_lease(
                    w.session, w.ctx1, ACTOR, lease.id, holder_ref=h, fencing_epoch=epoch
                )
            )
            == code,
        )


def part_k_binding() -> None:
    with sqlite_world() as w:
        calls: list[tuple[Any, ...]] = []

        @contextlib.contextmanager
        def scoped(factory: Any, ctx: TenantContext) -> Iterator[Session]:
            calls.append((factory, ctx))
            try:
                yield w.session
                w.session.commit()
            except BaseException:
                w.session.rollback()
                raise

        saved = binding.tenant_scoped_session_for
        binding.tenant_scoped_session_for = scoped
        try:
            sql = binding.SqlLeaseStore(lambda: w.session, ORG1, request_id="req-k")
            devices = (
                lp.InventoryDevice(
                    0, "NVIDIA TEST-0", "GPU-t-0001", "535", 80 * GIB, 79 * GIB, (8, 0), True
                ),
                lp.InventoryDevice(
                    1, "NVIDIA TEST-1", "GPU-t-0002", "535", 80 * GIB, 79 * GIB, (8, 0), True
                ),
            )
            row, replayed = sql.acquire("k1", 10 * GIB, devices)
            check(
                "K1",
                "acquire returns the provider's LeaseRow",
                isinstance(row, lp.LeaseRow) and replayed is False,
            )
            stored = w.rows()[0]
            check(
                "K1",
                f"the LeaseRow mirrors the stored lease field for field ({row})",
                row.lease_id == str(uuid.UUID(stored["id"]))
                and row.holder_ref == "k1"
                and row.state == "active"
                and row.device_index == 0
                and row.device_uuid == "GPU-t-0001"
                and row.device_name == "NVIDIA TEST-0"
                and row.device_memory_total_bytes == 80 * GIB
                and row.min_vram_bytes == 10 * GIB
                and row.fencing_epoch == stored["fencing_epoch"]
                and isinstance(row.acquired_at, str)
                and row.acquired_at
                and row.released_at is None,
            )
            check(
                "K2",
                "every call ran in the organization's own tenant context",
                calls and all(c[1] == TenantContext(ORG1) for c in calls),
            )
            check(
                "K2",
                "the audit actor is the worker with this store's request id",
                w.audit.events[0]["actor_id"] == "training-worker"
                and w.audit.events[0]["request_id"] == "req-k"
                and w.audit.events[0]["actor_type"] == "worker",
            )
            again, replayed2 = sql.acquire("k1", 10 * GIB, devices)
            check(
                "K3",
                "a replay is reported as one",
                replayed2 is True and again.lease_id == row.lease_id,
            )
            fetched = sql.get(uuid.UUID(row.lease_id))
            check("K3", "get returns the same row", fetched == row)
            released, already = sql.release(
                uuid.UUID(row.lease_id), holder_ref="k1", fencing_epoch=row.fencing_epoch
            )
            check(
                "K4",
                "release returns the released row with its time",
                already is False
                and released.state == "released"
                and isinstance(released.released_at, str)
                and released.released_at,
            )
            _, already2 = sql.release(
                uuid.UUID(row.lease_id), holder_ref="k1", fencing_epoch=row.fencing_epoch
            )
            check("K4", "a second release is a replay", already2 is True)
            for label, fn, code in (
                (
                    "acquire busy",
                    lambda: sql.acquire("k2", 200 * GIB, devices),
                    "no_device_with_capacity",
                ),
                ("acquire invalid", lambda: sql.acquire("", GIB, devices), "invalid_request"),
                ("get unknown", lambda: sql.get(uuid.uuid4()), "lease_not_found"),
                (
                    "release unknown",
                    lambda: sql.release(uuid.uuid4(), holder_ref="k1", fencing_epoch=1),
                    "lease_not_found",
                ),
                (
                    "release by another holder",
                    lambda: sql.release(
                        uuid.UUID(row.lease_id),
                        holder_ref="k-other",
                        fencing_epoch=row.fencing_epoch,
                    ),
                    "lease_holder_mismatch",
                ),
                (
                    "release at a stale epoch",
                    lambda: sql.release(
                        uuid.UUID(row.lease_id),
                        holder_ref="k1",
                        fencing_epoch=row.fencing_epoch + 1,
                    ),
                    "stale_epoch",
                ),
            ):
                try:
                    fn()
                    got = None
                except lp.LeaseStoreRefused as refused:
                    got = refused.code
                check(
                    "K5",
                    f"{label}: the store's refusal becomes LeaseStoreRefused({code}) (got {got})",
                    got == code,
                )
            holder_busy = sql.acquire("k3", 10 * GIB, devices[:1])[0]
            try:
                sql.acquire("k4", 10 * GIB, devices[:1])
                got = None
            except lp.LeaseStoreRefused as refused:
                got = refused.code
            check(
                "K5",
                f"acquire busy: device_busy (got {got})",
                got == "device_busy" and holder_busy.state == "active",
            )

            class Boom(Exception):
                pass

            def broken(*_a: Any, **_k: Any) -> Any:
                raise Boom("database down")

            saved_acquire = binding.acquire_device_lease
            binding.acquire_device_lease = broken
            try:
                sql.acquire("k9", GIB, devices)
                faulted = "returned"
            except Boom:
                faulted = "propagated"
            except lp.LeaseStoreRefused:
                faulted = "became a refusal"
            finally:
                binding.acquire_device_lease = saved_acquire
            check(
                "K6",
                f"a database fault propagates untouched (got {faulted})",
                faulted == "propagated",
            )
        finally:
            binding.tenant_scoped_session_for = saved

    check(
        "K7", "_iso refuses a non-datetime", _raises(TypeError, lambda: binding._iso("2026-12-01"))
    )
    check(
        "K7",
        "_iso renders a datetime",
        binding._iso(
            __import__("datetime").datetime(2026, 12, 1, 10, 0, tzinfo=__import__("datetime").UTC)
        )
        == "2026-12-01T10:00:00+00:00",
    )
    check(
        "K8",
        "from_environment without a URL is a ValueError",
        _raises(
            ValueError, lambda: binding.SqlLeaseStore.from_environment({}, ORG1, request_id="r")
        ),
    )
    check(
        "K8",
        "from_environment with an empty URL is a ValueError",
        _raises(
            ValueError,
            lambda: binding.SqlLeaseStore.from_environment(
                {"SOVRA_DATABASE_URL": ""}, ORG1, request_id="r"
            ),
        ),
    )
    guarded: list[Any] = []
    saved_guard = binding.install_tenant_pool_reset_guard
    binding.install_tenant_pool_reset_guard = lambda engine: guarded.append(engine)
    try:
        built = binding.SqlLeaseStore.from_environment(
            {"SOVRA_DATABASE_URL": "sqlite://"}, ORG1, request_id="r"
        )
    finally:
        binding.install_tenant_pool_reset_guard = saved_guard
    check(
        "K8",
        "from_environment builds a store and installs the pool reset guard on its engine",
        isinstance(built, binding.SqlLeaseStore) and len(guarded) == 1,
    )
    check(
        "K9",
        "the store refuses a non-UUID organization at construction",
        _raises(
            TypeError, lambda: binding.SqlLeaseStore(lambda: None, "not-a-uuid", request_id="r")
        ),
    )
    check(
        "K9",
        "the binding names the database URL variable the API uses",
        binding.DATABASE_URL_ENV == "SOVRA_DATABASE_URL",
    )
    check("K9", "the worker actor id", binding.WORKER_ACTOR_ID == "training-worker")
    try:
        store.DeviceLeaseError("made_up")
        check("K10", "an unknown store error code is refused at construction", False)
    except ValueError:
        check("K10", "an unknown store error code is refused at construction", True)
    check(
        "K10",
        "every store error code is a provider refusal code",
        set(store.ERROR_CODES) <= set(lp.LEASE_REFUSAL_CODES),
    )


def _pending_lease(session: Session) -> bool:
    return any(isinstance(o, store.ComputeDeviceLease) for o in session.new)


def _raises(kind: type[BaseException], fn: Any) -> bool:
    try:
        fn()
    except kind:
        return True
    except BaseException:  # noqa: BLE001
        return False
    return False


# --------------------------------------------------------------------------------------------
# M: migration 0044, as the SQL it renders (alembic --sql, offline: no server needed)
# --------------------------------------------------------------------------------------------

EXPECTED_UP: tuple[str, ...] = (
    "CREATE SEQUENCE compute_device_lease_epoch_seq AS bigint START 1 INCREMENT 1 NO CYCLE;",
    "CREATE TABLE compute_device_leases ( id UUID DEFAULT gen_random_uuid() NOT NULL, organization_id UUID NOT NULL, provider VARCHAR(32) NOT NULL, device_uuid VARCHAR(64) NOT NULL, device_index INTEGER NOT NULL, device_name VARCHAR(200) NOT NULL, device_memory_total_bytes BIGINT NOT NULL, holder_ref VARCHAR(128) NOT NULL, min_vram_bytes BIGINT NOT NULL, fencing_epoch BIGINT DEFAULT nextval('compute_device_lease_epoch_seq') NOT NULL, state VARCHAR(16) NOT NULL, acquired_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, released_at TIMESTAMP WITH TIME ZONE, created_by VARCHAR(200) NOT NULL, PRIMARY KEY (id), CONSTRAINT uq_compute_device_leases_org_id UNIQUE (organization_id, id), CONSTRAINT uq_compute_device_leases_epoch UNIQUE (fencing_epoch), CONSTRAINT ck_compute_device_leases_provider CHECK (provider = 'local_nvidia'), CONSTRAINT ck_compute_device_leases_state CHECK (state IN ('active', 'released')), CONSTRAINT ck_compute_device_leases_release CHECK ((state = 'active' AND released_at IS NULL) OR (state = 'released' AND released_at IS NOT NULL)), CONSTRAINT ck_compute_device_leases_numbers CHECK (device_index >= 0 AND min_vram_bytes > 0 AND device_memory_total_bytes >= min_vram_bytes AND fencing_epoch > 0), CONSTRAINT ck_compute_device_leases_identity CHECK (length(device_uuid) > 0 AND length(holder_ref) > 0), CONSTRAINT fk_compute_device_leases_org FOREIGN KEY(organization_id) REFERENCES organizations (id) ON DELETE RESTRICT );",
    "CREATE INDEX ix_compute_device_leases_organization_id ON compute_device_leases (organization_id);",
    "CREATE UNIQUE INDEX uq_compute_device_leases_active_device ON compute_device_leases (provider, device_uuid) WHERE state = 'active';",
    "CREATE UNIQUE INDEX uq_compute_device_leases_active_holder ON compute_device_leases (organization_id, holder_ref) WHERE state = 'active';",
    "CREATE FUNCTION compute_device_leases_one_way() RETURNS trigger AS $$ BEGIN IF OLD.state <> 'active' OR NEW.state <> 'released' OR NEW.id <> OLD.id OR NEW.organization_id <> OLD.organization_id OR NEW.provider <> OLD.provider OR NEW.device_uuid <> OLD.device_uuid OR NEW.device_index <> OLD.device_index OR NEW.device_name <> OLD.device_name OR NEW.device_memory_total_bytes <> OLD.device_memory_total_bytes OR NEW.holder_ref <> OLD.holder_ref OR NEW.min_vram_bytes <> OLD.min_vram_bytes OR NEW.fencing_epoch <> OLD.fencing_epoch OR NEW.acquired_at <> OLD.acquired_at OR NEW.created_by <> OLD.created_by THEN RAISE EXCEPTION 'compute_device_lease_immutable' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$ LANGUAGE plpgsql;",
    "CREATE TRIGGER compute_device_leases_one_way BEFORE UPDATE ON compute_device_leases FOR EACH ROW EXECUTE FUNCTION compute_device_leases_one_way();",
    'GRANT SELECT, INSERT ON compute_device_leases TO "sovra_app";',
    'GRANT UPDATE (state, released_at) ON compute_device_leases TO "sovra_app";',
    'GRANT USAGE ON SEQUENCE compute_device_lease_epoch_seq TO "sovra_app";',
    "ALTER TABLE compute_device_leases ENABLE ROW LEVEL SECURITY;",
    "ALTER TABLE compute_device_leases FORCE ROW LEVEL SECURITY;",
    "CREATE POLICY tenant_isolation ON compute_device_leases FOR ALL USING (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid) WITH CHECK (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid);",
    "UPDATE alembic_version SET version_num='0044_compute_device_leases' WHERE alembic_version.version_num = '0043_review_queues';",
)

EXPECTED_DOWN: tuple[str, ...] = (
    "DROP POLICY IF EXISTS tenant_isolation ON compute_device_leases;",
    'REVOKE ALL ON compute_device_leases FROM "sovra_app";',
    'REVOKE ALL ON SEQUENCE compute_device_lease_epoch_seq FROM "sovra_app";',
    "DROP TRIGGER IF EXISTS compute_device_leases_one_way ON compute_device_leases;",
    "DROP FUNCTION IF EXISTS compute_device_leases_one_way();",
    "DROP INDEX uq_compute_device_leases_active_holder;",
    "DROP INDEX uq_compute_device_leases_active_device;",
    "DROP INDEX ix_compute_device_leases_organization_id;",
    "DROP TABLE compute_device_leases;",
    "DROP SEQUENCE IF EXISTS compute_device_lease_epoch_seq;",
    "UPDATE alembic_version SET version_num='0043_review_queues' WHERE alembic_version.version_num = '0044_compute_device_leases';",
)


def rendered(action: str, revisions: str) -> list[str]:
    env = {**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost:5432/z"}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env=env,
    )
    check("M0", f"alembic {action} --sql exits 0 ({result.stderr[-200:]})", result.returncode == 0)
    blocks = [" ".join(b.split()) for b in result.stdout.split("\n\n")]
    return [b for b in blocks if b and not b.startswith("--") and b not in ("BEGIN;", "COMMIT;")]


def part_m_migration() -> None:
    up = rendered("upgrade", "0043_review_queues:0044_compute_device_leases")
    check(
        "M1",
        f"upgrade renders exactly the reviewed statements (got {len(up)})",
        tuple(up) == EXPECTED_UP,
    )
    for want, got in zip(EXPECTED_UP, up, strict=False):
        if want != got:
            check(
                "M1", f"first differing statement: wanted {want[:160]!r} got {got[:160]!r}", False
            )
            break
    down = rendered("downgrade", "0044_compute_device_leases:0043_review_queues")
    check(
        "M2",
        f"downgrade renders exactly the reviewed statements (got {len(down)})",
        tuple(down) == EXPECTED_DOWN,
    )
    check(
        "M3",
        "the chain is 0043_review_queues -> 0044",
        "'0044_compute_device_leases' WHERE alembic_version.version_num = '0043_review_queues'"
        in up[-1],
    )
    flat = " ".join(up)
    # Law 18, stated independently of the literals above: RLS enabled + forced, a tenant policy,
    # no allow-all, no DELETE/TRUNCATE grant, UPDATE only on the two lifecycle columns.
    check(
        "M4",
        "RLS is enabled and forced",
        "ENABLE ROW LEVEL SECURITY" in flat and "FORCE ROW LEVEL SECURITY" in flat,
    )
    check(
        "M4",
        "the policy is tenant-scoped, not allow-all",
        "USING (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid)"
        in flat
        and "USING (true)" not in flat
        and "WITH CHECK (true)" not in flat,
    )
    check(
        "M4",
        "no DELETE / TRUNCATE / table-wide UPDATE grant",
        not re.search(r"GRANT [^;]*(DELETE|TRUNCATE|ALL)", flat)
        and "GRANT SELECT, INSERT ON compute_device_leases" in flat
        and 'GRANT UPDATE (state, released_at) ON compute_device_leases TO "sovra_app"' in flat,
    )
    check(
        "M4",
        "no DATA-EXPOSURE-REVIEWED escape marker",
        "DATA-EXPOSURE-REVIEWED"
        not in (
            ROOT / "apps" / "api" / "alembic" / "versions" / "0044_compute_device_leases.py"
        ).read_text(),
    )


def part_n_boundaries_and_variants() -> None:
    # error codes are exact: no case or whitespace tolerance
    for variant in (
        "DEVICE_BUSY",
        " device_busy",
        "device_busy ",
        "Device_Busy",
        "device_busy\n",
        "",
    ):
        check(
            "N1",
            f"DeviceLeaseError refuses the code variant {variant!r}",
            _raises(ValueError, lambda v=variant: store.DeviceLeaseError(v)),
        )
        check(
            "N1",
            f"LeaseStoreRefused refuses the code variant {variant!r}",
            _raises(ValueError, lambda v=variant: lp.LeaseStoreRefused(v)),
        )
    for code in store.ERROR_CODES:
        check("N1", f"DeviceLeaseError accepts {code}", store.DeviceLeaseError(code).code == code)
    for code in lp.LEASE_REFUSAL_CODES:
        check("N1", f"LeaseStoreRefused accepts {code}", lp.LeaseStoreRefused(code).code == code)

    with sqlite_world() as w:
        # request bounds are inclusive at their edge
        top = 2**50
        got = code_of(lambda: w.acquire(w.ctx1, "n1", top, cands((0, "GPU-n-0001", top, top))))
        check("N2", f"a request of exactly 2**50 bytes is accepted (got {got})", got is None)
        got = code_of(
            lambda: w.acquire(
                w.ctx1,
                "n2",
                GIB,
                tuple(cands((i, f"GPU-n-{i:04d}", GIB, GIB))[0] for i in range(64)),
            )
        )
        check("N2", f"exactly 64 devices are accepted (got {got})", got is None)
        got = code_of(lambda: w.acquire(w.ctx1, "n3", GIB, cands((0, "GPU-n-9001", GIB, 0))))
        check(
            "N2",
            f"a device with 0 bytes free is a valid candidate (ineligible, not malformed) (got {got})",
            got == "no_device_with_capacity",
        )
        got = code_of(lambda: w.acquire(w.ctx1, "n4", GIB, cands((0, "GPU-n-9002", GIB, GIB))))
        check(
            "N2",
            f"a device whose total == free == the request is eligible (got {got})",
            got is None,
        )
        # holders are exact strings: case matters, nothing is normalized
        three = cands(
            (0, "GPU-n-9003", GIB, GIB), (1, "GPU-n-9004", GIB, GIB), (2, "GPU-n-9005", GIB, GIB)
        )
        a = w.acquire(w.ctx1, "Job-X", GIB, three)
        b = w.acquire(w.ctx1, "job-x", GIB, three)
        check(
            "N3",
            "Job-X and job-x are different holders (the second is not a replay)",
            a.replayed is False and b.replayed is False and a.lease.id != b.lease.id,
        )
        check(
            "N3",
            "and each replays only itself",
            w.acquire(w.ctx1, "Job-X", GIB, ONE).lease.id == a.lease.id
            and w.acquire(w.ctx1, "job-x", GIB, ONE).lease.id == b.lease.id,
        )
        # a replay is decided before any insert is attempted (no savepoint, no failed INSERT)
        before = w.session.savepoints
        again = w.acquire(w.ctx1, "Job-X", GIB, ONE)
        check(
            "N4",
            "a replay opens no savepoint (no write is attempted)",
            again.replayed is True and w.session.savepoints == before,
        )
        # the constraint name is matched exactly: variants are not the exclusivity indexes
        original = PgLikeSession.flush
        for n, variant in enumerate(
            (
                "UQ_COMPUTE_DEVICE_LEASES_ACTIVE_DEVICE",
                " uq_compute_device_leases_active_device",
                "uq_compute_device_leases_active_holder ",
                "UQ_compute_device_leases_active_holder",
            )
        ):

            def fail(self, objects=None, variant=variant):
                if not _pending_lease(self):
                    return original(self, objects)
                raise IntegrityError("INSERT", {}, PgOrig(variant))

            # the holder really holds a lease by now (a race), so a tolerant name match would
            # turn the fault into a replay / conflict instead of letting it propagate
            holder = f"n-var-{n}"
            w.session.rivals = [lambda s, h=holder, d=f"GPU-n-rival-{n}": w.insert(ORG1, d, h)]
            PgLikeSession.flush = fail
            try:
                got = code_of(lambda holder=holder: w.acquire(w.ctx1, holder, GIB, ONE))
            finally:
                PgLikeSession.flush = original
            check(
                "N5",
                f"constraint name {variant!r} is not an exclusivity index: the error propagates (got {got})",
                got is not None and got.startswith("IntegrityError"),
            )
        # release validates its id like get does
        for bad in ("x", None, 5, a.lease.id.hex, str(a.lease.id)):
            check(
                "N6",
                f"release with a non-UUID {bad!r} is invalid_request",
                code_of(
                    lambda bad=bad: store.release_device_lease(
                        w.session, w.ctx1, ACTOR, bad, holder_ref="n", fencing_epoch=1
                    )
                )
                == "invalid_request",
            )
        check("N6", "and released nothing", all(r["state"] == "active" for r in w.rows()))

    # binding details
    check(
        "N7",
        "_iso's refusal names the problem",
        _message(TypeError, lambda: binding._iso("2026-12-01"))
        == "lease timestamp is not a datetime",
    )
    check(
        "N7",
        "_iso refuses None",
        _message(TypeError, lambda: binding._iso(None)) == "lease timestamp is not a datetime",
    )
    built = binding.SqlLeaseStore(lambda: None, ORG1, request_id="req-n")
    check(
        "N8",
        "the store keeps its request id for the audit actor",
        built._actor.request_id == "req-n"
        and built._actor.actor_id == "training-worker"
        and built._actor.actor_type == "worker",
    )
    saved = binding.install_tenant_pool_reset_guard
    binding.install_tenant_pool_reset_guard = lambda engine: None
    try:
        env_built = binding.SqlLeaseStore.from_environment(
            {"SOVRA_DATABASE_URL": "sqlite://"}, ORG1, request_id="req-env"
        )
    finally:
        binding.install_tenant_pool_reset_guard = saved
    check(
        "N8",
        "from_environment passes the request id through",
        env_built._actor.request_id == "req-env",
    )

    # the worker entry builds the durable store for the organization with a fresh request id
    from workers.training import __main__ as entry

    captured: list[tuple[Any, ...]] = []

    def fake_from_environment(cls, env, organization_id, *, request_id):
        captured.append((dict(env), organization_id, request_id))
        return "store"

    saved_fe = binding.SqlLeaseStore.from_environment
    binding.SqlLeaseStore.from_environment = classmethod(fake_from_environment)
    try:
        got1 = entry._sql_lease_store({"X": "1"}, ORG2)
        got2 = entry._sql_lease_store({"X": "1"}, ORG2)
    finally:
        binding.SqlLeaseStore.from_environment = saved_fe
    check(
        "N9",
        "the entry hands the environment and organization to the store",
        got1 == "store" and captured[0][:2] == ({"X": "1"}, ORG2) and got2 == "store",
    )
    check(
        "N9",
        "every call uses a fresh, labelled request id",
        captured[0][2].startswith("device-lease-")
        and captured[0][2] != captured[1][2]
        and len(captured[0][2]) > len("device-lease-") + 8,
    )
    api_root = str(ROOT / "apps" / "api")
    check("N9", "apps/api is importable for the lease commands", api_root in sys.path)


def _message(kind: type[BaseException], fn: Any) -> str | None:
    try:
        fn()
    except kind as exc:
        return str(exc)
    except BaseException as exc:  # noqa: BLE001
        return f"other: {type(exc).__name__}"
    return None


def main() -> None:
    part_g_requests_and_happy_path()
    part_h_eligibility()
    part_i_races()
    part_j_get_and_release()
    part_k_binding()
    part_m_migration()
    part_n_boundaries_and_variants()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
