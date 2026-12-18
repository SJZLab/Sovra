#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="misc,attr-defined,arg-type,union-attr,index"
"""FTF-0712-P2 -- the checkpoint pointer on real PostgreSQL 16 as the restricted `sovra_app` role
(migration 0072 `training_checkpoint_publications`, its guard, CHECKs, privileges and row-level
security), through `apps/api/app/training/checkpoint_pointer_store.py`.

Leases are real rows (an ACTIVE `compute_device_leases` row and the heartbeat row that binds it to
a project and job, seeded as the migration owner); every write under test is made by the store as
`sovra_app` in a tenant-scoped session.

  - L1 the pointer: a first row with no previous digest, then a later step, then a new generation
    each become the head, each with the previous row's digest; `published_at` is the database's
    clock; another organization reads no head.
  - L2 the database refuses, as `sovra_app`, each typed and each writing nothing: a stale epoch
    (another holder; another epoch), a replaced worker (a lease of a larger epoch bound to the
    job), a released lease, a lease claimed for reaping, an expired heartbeat, an unknown lease,
    another organization's lease, a lease bound to another job, an older generation, a
    non-increasing step (equal, lower), a previous digest that is not the head's (wrong, missing,
    given for a first row).
  - L3 as `sovra_app`: UPDATE, DELETE, and an INSERT naming `published_at` are refused by the
    database's privileges; the stored rows are unchanged.
  - L4 row-level security: another organization cannot read the rows and cannot write a row for
    this organization.
  - L5 the CHECKs, as the migration owner with the guard off: a digest that is not 64 lower-case
    hex, a previous digest equal to the new one, step 0, an empty prefix and generation 0.
  - L6 two writers that saw the same head: exactly one advances it; the other is
    `previous_mismatch` (the advisory lock).
  - L7 (FTF-0712-P3, migration 0076) the guard reads the lease FOR SHARE, live in two sessions: a
    pointer insert that meets an uncommitted release waits for it and is then `lease_not_active`;
    a release waits for an open pointer insert to commit or abort, and the lease then takes no
    further row. The guard function's search path is pinned to `pg_catalog, public`.
  - L8 the replaced-worker rule is scoped: a larger epoch of ANOTHER organization's lease bound to
    the same job id, or a smaller epoch of this organization's, never refuses the writer.

Requires SOVRA_DATABASE_URL (migration-owner role) and SOVRA_APP_DB_PASSWORD.
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_0712_p2_pointer.py
"""

from __future__ import annotations

import importlib.util
import io
import sys
import threading
import time
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

# The production modules this proof exercises (job selection runs it when one of them changes).
EXERCISES = (
    "apps.api.app.training.checkpoint_pointer_store",
    "apps.api.alembic.versions.0072_checkpoint_publications",
    "apps.api.alembic.versions.0076_checkpoint_pointer_share",
)


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


p2 = _load("ftf0803p2_for_0712p2", "tests/integration/test_ftf_0803_p2_device_leases.py")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.compute.device_lease_store import DeviceLeaseActor  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.training import checkpoint_pointer_store as cp  # noqa: E402

CID = "FTF-0712-P2"
FAILURES: list[str] = []
CHECKS = [0]
TABLE = "training_checkpoint_publications"
ACTOR = DeviceLeaseActor(actor_type="worker", actor_id="training-worker", request_id="req-0712p2")


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def finish() -> None:
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} of {CHECKS[0]} {CID} check(s) failed")
        sys.exit(1)
    print(
        f"{CID} the checkpoint pointer on PostgreSQL 16 as sovra_app: all {CHECKS[0]} checks passed"
    )
    sys.exit(0)


def sha(n: int) -> str:
    return f"{n:064x}"


class World:
    """Two organizations; leases and the heartbeats that bind them to a job, as the owner."""

    def __init__(self, env: Any) -> None:
        self.env = env
        self.n = 0
        self.org_a, self.org_b = uuid.uuid4(), uuid.uuid4()
        suffix = uuid.uuid4().hex[:8]
        for org, name in ((self.org_a, "a"), (self.org_b, "b")):
            self.owner(
                "INSERT INTO organizations (id, name, slug) VALUES (:i, :n, :s)",
                i=org, n=f"p2-{name}-{suffix}", s=f"p2-{name}-{suffix}",
            )  # fmt: skip
        self.ctx_a, self.ctx_b = TenantContext(self.org_a), TenantContext(self.org_b)
        self.project = uuid.uuid4()

    def owner(self, sql: str, **params: Any) -> None:
        """One statement as the migration owner with the triggers off (seeding only)."""
        with self.env.owner.begin() as connection:
            connection.execute(text("SET LOCAL session_replication_role = replica"))
            connection.execute(text(sql), params)

    def lease(self, org: uuid.UUID, job: uuid.UUID, holder: str, **beat: Any) -> dict[str, Any]:
        """An ACTIVE lease of `org` for `holder`, beaten for `job` (unless `beat['none']`)."""
        self.n += 1
        lease_id = uuid.uuid4()
        self.owner(
            "INSERT INTO compute_device_leases (id, organization_id, provider, device_uuid, "
            "device_index, device_name, device_memory_total_bytes, holder_ref, min_vram_bytes, "
            "state, created_by) VALUES (:i, :o, 'local_nvidia', :d, 0, 'simulated', 1000, :h, 10, "
            "'active', 'ftf-0712-p2')",
            i=lease_id, o=org, d=f"GPU-p2-{lease_id}", h=holder,
        )  # fmt: skip
        epoch = int(
            self.env.rows(
                "SELECT fencing_epoch FROM compute_device_leases WHERE id = :i", i=lease_id
            )[0]["fencing_epoch"]
        )
        if not beat.get("none"):
            expires = (
                "now() - interval '1 minute'"
                if beat.get("expired")
                else "now() + interval '1 hour'"
            )
            self.owner(
                "INSERT INTO compute_lease_heartbeats (lease_id, organization_id, project_id, "
                "job_id, provider, holder_ref, fencing_epoch, worker_id, seq, last_state, sent_at, "
                "valid_until, interval_seconds, expiry_seconds, beat_sha256, expires_at) VALUES "
                "(:l, :o, :p, :j, 'local_nvidia', :h, :e, 'worker-p2', 1, 'running', now(), "
                f"now() + interval '1 hour', 5, 60, repeat('a', 64), {expires})",
                l=lease_id, o=org, p=beat.get("project", self.project), j=beat.get("bound_job", job), h=holder, e=epoch,
            )  # fmt: skip
        return {"lease_id": lease_id, "holder_ref": holder, "fencing_epoch": epoch, "job": job}

    def set_state(self, lease_id: uuid.UUID, state: str) -> None:
        self.owner(
            "UPDATE compute_device_leases SET state = :s, released_at = now() WHERE id = :i",
            s=state,
            i=lease_id,
        )

    def reap(self, lease_id: uuid.UUID) -> None:
        self.owner(
            "UPDATE compute_lease_heartbeats SET reaped_at = now(), reap_request_id = 'req-reap' "
            "WHERE lease_id = :i",
            i=lease_id,
        )


def advance(
    w: World, lease: dict[str, Any], ctx: TenantContext | None = None, **over: Any
) -> tuple[Any, BaseException | None]:
    ctx = ctx or w.ctx_a
    kwargs: dict[str, Any] = {
        "project_id": w.project,
        "job_id": lease["job"],
        "lease_id": lease["lease_id"],
        "holder_ref": lease["holder_ref"],
        "fencing_epoch": lease["fencing_epoch"],
        "generation": 1,
        "step": 4,
        "manifest_prefix": f"organizations/{ctx.organization_id}/checkpoints/{lease['job']}/1/1/step-{over.get('step', 4)}",
        "manifest_sha256": sha(1),
        "previous_manifest_sha256": None,
        "actor": ACTOR,
    }
    kwargs.update(over)
    try:
        with tenant_scoped_session_for(w.env.factory, ctx) as session:
            return cp.advance_pointer(session, ctx, **kwargs), None
    except BaseException as error:  # noqa: BLE001
        return None, error


def head(w: World, ctx: TenantContext, job: uuid.UUID) -> Any:
    with tenant_scoped_session_for(w.env.factory, ctx) as session:
        return cp.checkpoint_head(session, ctx, job)


def code_of(error: BaseException | None) -> str | None:
    return (
        error.code
        if isinstance(error, cp.CheckpointPointerError)
        else (type(error).__name__ if error else None)
    )


def count(w: World, job: uuid.UUID) -> int:
    return int(w.env.rows(f"SELECT count(*) AS n FROM {TABLE} WHERE job_id = :j", j=job)[0]["n"])


def refuses(w: World, label: str, expected: str, lease: dict[str, Any], **over: Any) -> None:
    """A write that must be refused with `expected`, leaving the job's rows and head as they were."""
    job = lease["job"]
    before = count(w, job)
    before_head = head(w, w.ctx_a, job)
    got, error = advance(w, lease, **over)
    check(f"{label}: {expected} (got {code_of(error)})", got is None and code_of(error) == expected)
    check(f"{label}: nothing stored", count(w, job) == before)
    check(f"{label}: the head is unchanged", head(w, w.ctx_a, job) == before_head)


def section_pointer(w: World) -> None:
    job = uuid.uuid4()
    lease = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    check("no head before anything is published", head(w, w.ctx_a, job) is None)
    first, error = advance(w, lease, step=4, manifest_sha256=sha(1))
    check(f"a first row with no previous digest is accepted ({code_of(error)})", first is not None)
    now = w.env.rows("SELECT now() AS t")[0]["t"]
    stamped = w.env.rows(f"SELECT published_at FROM {TABLE} WHERE job_id = :j", j=job)
    check(
        f"published_at is the database clock ({stamped})",
        len(stamped) == 1 and abs((now - stamped[0]["published_at"]).total_seconds()) < 60,
    )
    got = head(w, w.ctx_a, job)
    check(
        f"the head is step 4 with the manifest's digest ({got})",
        got is not None
        and (got.generation, got.step, got.manifest_sha256, got.previous_manifest_sha256)
        == (1, 4, sha(1), None),
    )
    second, error = advance(
        w, lease, step=8, manifest_sha256=sha(2), previous_manifest_sha256=sha(1)
    )
    check(
        f"a later step with the head's digest as previous is accepted ({code_of(error)})",
        second is not None,
    )
    got = head(w, w.ctx_a, job)
    check(
        "the head moved to step 8",
        got is not None
        and (got.step, got.manifest_sha256, got.previous_manifest_sha256) == (8, sha(2), sha(1)),
    )
    third, error = advance(
        w, lease, generation=2, step=1, manifest_sha256=sha(3), previous_manifest_sha256=sha(2)
    )
    check(f"a new generation (its step restarts) is accepted ({code_of(error)})", third is not None)
    got = head(w, w.ctx_a, job)
    check(
        "the head is generation 2 step 1 although step 8 is larger",
        got is not None and (got.generation, got.step, got.manifest_sha256) == (2, 1, sha(3)),
    )
    check("another organization reads no head for this job", head(w, w.ctx_b, job) is None)
    audits = w.env.rows(
        "SELECT count(*) AS n FROM audit_events WHERE organization_id = :o AND action = 'training_checkpoint_pointer.advance' AND resource_id = :j",
        o=w.org_a, j=str(job),
    )  # fmt: skip
    check(f"one audit event per advance ({audits})", audits[0]["n"] == 3)


def section_refusals(w: World) -> None:
    job = uuid.uuid4()
    lease = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    ok, error = advance(w, lease, step=4, manifest_sha256=sha(1))
    check(f"the base row is accepted ({code_of(error)})", ok is not None)
    nxt: dict[str, Any] = {"step": 8, "manifest_sha256": sha(2), "previous_manifest_sha256": sha(1)}

    refuses(w, "another holder", "stale_epoch", lease, holder_ref="someone-else", **nxt)
    refuses(
        w,
        "another fencing epoch",
        "stale_epoch",
        lease,
        fencing_epoch=lease["fencing_epoch"] + 1000,
        **nxt,
    )
    refuses(
        w,
        "the same step again",
        "stale_step",
        lease,
        step=4,
        manifest_sha256=sha(6),
        previous_manifest_sha256=sha(1),
    )
    refuses(
        w,
        "a lower step",
        "stale_step",
        lease,
        step=2,
        manifest_sha256=sha(7),
        previous_manifest_sha256=sha(1),
    )
    refuses(
        w,
        "a wrong previous digest",
        "previous_mismatch",
        lease,
        step=8,
        manifest_sha256=sha(2),
        previous_manifest_sha256=sha(99),
    )
    refuses(
        w,
        "no previous digest although a head exists",
        "previous_mismatch",
        lease,
        step=8,
        manifest_sha256=sha(2),
        previous_manifest_sha256=None,
    )
    refuses(w, "an unknown lease", "lease_not_found", {**lease, "lease_id": uuid.uuid4()}, **nxt)
    other_org = w.lease(w.org_b, job, "holder-of-b")
    refuses(w, "another organization's lease", "lease_not_found", other_org, **nxt)
    elsewhere = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}", bound_job=uuid.uuid4())
    refuses(w, "a lease bound to another job", "not_this_job", elsewhere, **nxt)
    unbound = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}", none=True)
    refuses(w, "a lease that never beat", "not_this_job", unbound, **nxt)
    other_project = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}", project=uuid.uuid4())
    refuses(w, "a lease bound to another project", "not_this_job", other_project, **nxt)
    expired = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}", expired=True)
    refuses(w, "a lease whose heartbeat expired", "lease_not_active", expired, **nxt)
    reaped = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    w.reap(reaped["lease_id"])
    refuses(w, "a lease claimed for reaping", "lease_not_active", reaped, **nxt)
    released = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    w.set_state(released["lease_id"], "released")
    refuses(w, "a released lease", "lease_not_active", released, **nxt)

    # a first row never carries a previous digest
    fresh_job = uuid.uuid4()
    fresh = w.lease(w.org_a, fresh_job, f"holder-{uuid.uuid4().hex[:6]}")
    refuses(
        w,
        "a first row naming a previous digest",
        "previous_mismatch",
        fresh,
        step=4,
        manifest_sha256=sha(1),
        previous_manifest_sha256=sha(9),
    )

    # an older generation: the head is generation 2
    gen = uuid.uuid4()
    glease = w.lease(w.org_a, gen, f"holder-{uuid.uuid4().hex[:6]}")
    one, error = advance(w, glease, generation=1, step=4, manifest_sha256=sha(1))
    two, error2 = advance(
        w, glease, generation=2, step=1, manifest_sha256=sha(2), previous_manifest_sha256=sha(1)
    )
    check(
        f"generations 1 then 2 are accepted ({code_of(error)} {code_of(error2)})",
        one is not None and two is not None,
    )
    refuses(
        w,
        "an older generation",
        "stale_generation",
        glease,
        generation=1,
        step=9,
        manifest_sha256=sha(3),
        previous_manifest_sha256=sha(2),
    )

    # a replaced worker: a larger epoch is bound to the same job
    rjob = uuid.uuid4()
    old = w.lease(w.org_a, rjob, f"holder-{uuid.uuid4().hex[:6]}")
    fine, error = advance(w, old, step=4, manifest_sha256=sha(1))
    check(f"the worker is accepted before it is replaced ({code_of(error)})", fine is not None)
    replacement = w.lease(w.org_a, rjob, f"holder-{uuid.uuid4().hex[:6]}")
    check("the replacement's epoch is larger", replacement["fencing_epoch"] > old["fencing_epoch"])
    refuses(
        w,
        "the replaced worker (its lease is still active)",
        "stale_epoch",
        old,
        step=8,
        manifest_sha256=sha(2),
        previous_manifest_sha256=sha(1),
    )
    moved, error = advance(
        w,
        replacement,
        generation=2,
        step=1,
        manifest_sha256=sha(3),
        previous_manifest_sha256=sha(1),
    )
    check(f"the replacement advances the pointer ({code_of(error)})", moved is not None)


def section_privileges(w: World) -> None:
    job = uuid.uuid4()
    lease = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    ok, error = advance(w, lease, step=4, manifest_sha256=sha(1))
    check(f"the base row is accepted ({code_of(error)})", ok is not None)
    before = w.env.rows(f"SELECT * FROM {TABLE} WHERE job_id = :j ORDER BY step", j=job)
    base = {"j": job}
    for label, sql in {
        "UPDATE of the digest": f"UPDATE {TABLE} SET manifest_sha256 = repeat('c', 64) WHERE job_id = :j",
        "UPDATE of the step": f"UPDATE {TABLE} SET step = 5 WHERE job_id = :j",
        "DELETE": f"DELETE FROM {TABLE} WHERE job_id = :j",
        "TRUNCATE": f"TRUNCATE {TABLE}",
    }.items():
        error_text = w.env.app_fails(w.org_a, sql, **(base if ":j" in sql else {}))
        check(
            f"{label} as sovra_app is refused by privilege ({error_text and error_text[:80]})",
            error_text is not None and "permission denied" in error_text,
        )
    stamp = (
        f"INSERT INTO {TABLE} (organization_id, project_id, job_id, lease_id, holder_ref, fencing_epoch, "
        "generation, step, manifest_prefix, manifest_sha256, previous_manifest_sha256, published_at) "
        "VALUES (:o, :p, :j, :l, :h, :e, 1, 9, 'p', repeat('d', 64), :prev, '2000-01-01T00:00:00Z')"
    )
    error_text = w.env.app_fails(
        w.org_a, stamp, o=w.org_a, p=w.project, j=job, l=lease["lease_id"], h=lease["holder_ref"],
        e=lease["fencing_epoch"], prev=sha(1),
    )  # fmt: skip
    check(
        f"an INSERT naming published_at is refused by privilege ({error_text and error_text[:80]})",
        error_text is not None and "permission denied" in error_text,
    )
    after = w.env.rows(f"SELECT * FROM {TABLE} WHERE job_id = :j ORDER BY step", j=job)
    check("every stored row is exactly as it was", before == after)


def section_isolation(w: World) -> None:
    job = uuid.uuid4()
    lease = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    ok, error = advance(w, lease, step=4, manifest_sha256=sha(1))
    check(f"the base row is accepted ({code_of(error)})", ok is not None)
    seen_b = w.env.app_rows(w.org_b, f"SELECT * FROM {TABLE} WHERE job_id = :j", j=job)
    seen_a = w.env.app_rows(w.org_a, f"SELECT * FROM {TABLE} WHERE job_id = :j", j=job)
    seen_none = w.env.app_rows(None, f"SELECT * FROM {TABLE} WHERE job_id = :j", j=job)
    check(f"this organization reads its row ({len(seen_a)})", len(seen_a) == 1)
    check(f"another organization reads none ({len(seen_b)})", seen_b == [])
    check(f"no tenant context reads none ({len(seen_none)})", seen_none == [])
    cross = (
        f"INSERT INTO {TABLE} (organization_id, project_id, job_id, lease_id, holder_ref, fencing_epoch, "
        "generation, step, manifest_prefix, manifest_sha256, previous_manifest_sha256) "
        "VALUES (:o, :p, :j, :l, :h, :e, 1, 9, 'p', repeat('d', 64), :prev)"
    )
    error_text = w.env.app_fails(
        w.org_b, cross, o=w.org_a, p=w.project, j=job, l=lease["lease_id"], h=lease["holder_ref"],
        e=lease["fencing_epoch"], prev=sha(1),
    )  # fmt: skip
    check(
        f"another organization cannot write a row for this one ({error_text and error_text[:80]})",
        error_text is not None
        and (
            "row-level security" in error_text or "checkpoint_pointer_lease_not_found" in error_text
        ),
    )
    check("...and nothing was stored", count(w, job) == 1)
    # the table's own policy, read from the catalog: the guard's refusal above is the first
    # defence, this one stands alone when a lease is visible
    policy = w.env.rows(
        "SELECT cmd, qual, with_check, permissive FROM pg_policies WHERE tablename = :t", t=TABLE
    )
    forced = w.env.rows(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=TABLE
    )
    check(
        f"ENABLE and FORCE row-level security ({forced})",
        forced == [{"relrowsecurity": True, "relforcerowsecurity": True}],
    )
    check(
        f"one tenant policy on USING and WITH CHECK, never allow-all ({policy})",
        len(policy) == 1
        and policy[0]["permissive"] == "PERMISSIVE"
        and "current_organization_id" in policy[0]["qual"]
        and "current_organization_id" in policy[0]["with_check"],
    )


def section_checks(w: World) -> None:
    job = uuid.uuid4()
    lease = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    base = {
        "o": w.org_a, "p": w.project, "j": job, "l": lease["lease_id"], "h": lease["holder_ref"],
        "e": lease["fencing_epoch"], "g": 1, "s": 4, "x": "p", "m": sha(1), "v": None,
    }  # fmt: skip
    insert = (
        f"INSERT INTO {TABLE} (organization_id, project_id, job_id, lease_id, holder_ref, fencing_epoch, "
        "generation, step, manifest_prefix, manifest_sha256, previous_manifest_sha256) "
        "VALUES (:o, :p, :j, :l, :h, :e, :g, :s, :x, :m, :v)"
    )

    def forced(**over: Any) -> str | None:
        try:
            w.owner(insert, **{**base, **over})
        except Exception as exc:  # noqa: BLE001
            return str(exc)
        return None

    # the guard is off for `forced` (replica role): only the CHECKs and keys are judged
    for label, over in {
        "an upper-case digest": {"m": "A" * 64},
        "a short digest": {"m": "a" * 63},
        "a non-hex digest": {"m": "g" * 64},
        "a digest with a trailing newline": {"m": "a" * 63 + "\n"},
        "a malformed previous digest": {"v": "xyz"},
        "a previous digest equal to the new one": {"v": sha(1)},
        "step 0": {"s": 0},
        "generation 0": {"g": 0},
        "an empty prefix": {"x": ""},
        "an empty holder": {"h": ""},
        "fencing epoch 0": {"e": 0},
    }.items():
        error_text = forced(**over)
        check(
            f"{label} is refused by a CHECK ({error_text and error_text[:90]})",
            error_text is not None and "check constraint" in error_text,
        )
    check("a well-formed row passes the CHECKs (the control)", forced() is None)
    check("the same primary key again is a conflict", (forced() or "").find("duplicate key") >= 0)


def section_guard_alone(w: World) -> None:
    """The guard's own checks, with row-level security and the column grants out of the way: the
    migration owner (a superuser) sees every lease and may name any column, and the guard is on."""
    job = uuid.uuid4()
    mine = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    theirs = w.lease(w.org_b, job, f"holder-{uuid.uuid4().hex[:6]}")
    insert = (
        f"INSERT INTO {TABLE} (organization_id, project_id, job_id, lease_id, holder_ref, fencing_epoch, "
        "generation, step, manifest_prefix, manifest_sha256, previous_manifest_sha256{extra}) "
        "VALUES (:o, :p, :j, :l, :h, :e, 1, :s, 'p', :m, :v{value})"
    )

    def owner_insert(lease: dict[str, Any], *, stamp: bool = False, **over: Any) -> str | None:
        params: dict[str, Any] = {
            "o": w.org_a, "p": w.project, "j": job, "l": lease["lease_id"], "h": lease["holder_ref"],
            "e": lease["fencing_epoch"], "s": 4, "m": sha(1), "v": None,
        }  # fmt: skip
        params.update(over)
        sql = insert.format(
            extra=", published_at" if stamp else "",
            value=", '2000-01-01T00:00:00Z'" if stamp else "",
        )
        try:
            with w.env.owner.begin() as connection:
                connection.execute(text(sql), params)
        except Exception as exc:  # noqa: BLE001
            return str(exc)
        return None

    error_text = owner_insert(theirs)
    check(
        f"a lease of another organization is lease_not_found even where it is visible ({error_text and error_text[:90]})",
        error_text is not None and "checkpoint_pointer_lease_not_found" in error_text,
    )
    check("...and nothing was stored", count(w, job) == 0)
    error_text = owner_insert(mine, stamp=True)
    check(
        f"a row that names its own timestamp is accepted by the owner ({error_text})",
        error_text is None,
    )
    rows = w.env.rows(f"SELECT published_at, now() AS t FROM {TABLE} WHERE job_id = :j", j=job)
    stored = rows[0] if len(rows) == 1 else {}
    check(
        f"...and the database overwrites the timestamp with its own clock ({rows})",
        bool(stored) and abs((stored["t"] - stored["published_at"]).total_seconds()) < 60,
    )


def section_race(w: World) -> None:
    job = uuid.uuid4()
    lease = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    ok, error = advance(w, lease, step=4, manifest_sha256=sha(1))
    check(f"the base row is accepted ({code_of(error)})", ok is not None)
    result: dict[str, Any] = {}
    first_written, may_commit = threading.Event(), threading.Event()

    def writer_a() -> None:
        try:
            with tenant_scoped_session_for(w.env.factory, w.ctx_a) as session:
                result["a"] = cp.advance_pointer(
                    session, w.ctx_a, project_id=w.project, job_id=job, lease_id=lease["lease_id"],
                    holder_ref=lease["holder_ref"], fencing_epoch=lease["fencing_epoch"], generation=1,
                    step=8, manifest_prefix="p/8", manifest_sha256=sha(2),
                    previous_manifest_sha256=sha(1), actor=ACTOR,
                )  # fmt: skip
                first_written.set()
                may_commit.wait(30)
        except BaseException as error:  # noqa: BLE001
            result["a"] = error
            first_written.set()

    def writer_b() -> None:
        first_written.wait(30)
        try:
            with tenant_scoped_session_for(w.env.factory, w.ctx_a) as session:
                result["b"] = cp.advance_pointer(
                    session, w.ctx_a, project_id=w.project, job_id=job, lease_id=lease["lease_id"],
                    holder_ref=lease["holder_ref"], fencing_epoch=lease["fencing_epoch"], generation=1,
                    step=12, manifest_prefix="p/12", manifest_sha256=sha(3),
                    previous_manifest_sha256=sha(1), actor=ACTOR,
                )  # fmt: skip
        except BaseException as error:  # noqa: BLE001
            result["b"] = error

    threads = [threading.Thread(target=writer_a), threading.Thread(target=writer_b)]
    for t in threads:
        t.start()
    first_written.wait(30)
    # B is now inside its own transaction, behind A's uncommitted row: it can only finish once A
    # commits, and then it sees A's row as the head.
    time.sleep(2.0)
    may_commit.set()
    for t in threads:
        t.join(60)
    check(
        f"writer A advanced the pointer ({code_of(result.get('a'))})",
        isinstance(result.get("a"), cp.CheckpointHead),
    )
    check(
        f"writer B, who saw the same head, is previous_mismatch ({code_of(result.get('b'))})",
        code_of(result.get("b")) == "previous_mismatch",
    )
    got = head(w, w.ctx_a, job)
    check(
        f"exactly one writer advanced: the head is step 8 ({got})",
        got is not None and got.step == 8 and got.manifest_sha256 == sha(2),
    )
    check("two rows are stored, never three", count(w, job) == 2)


def section_replaced_scope(w: World) -> None:
    """L8: only a larger epoch of THIS organization's lease bound to the job replaces the writer."""
    job = uuid.uuid4()
    smaller = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    writer = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    other = w.lease(w.org_b, job, f"holder-{uuid.uuid4().hex[:6]}")
    check(
        "the scope case is set up: this organization's smaller epoch, another organization's larger",
        smaller["fencing_epoch"] < writer["fencing_epoch"] < other["fencing_epoch"],
    )
    got, error = advance(w, writer, step=4, manifest_sha256=sha(1))
    check(
        f"a larger epoch of another organization's lease bound to the same job id, and a smaller one of this organization's, do not refuse the writer ({code_of(error)})",
        got is not None and code_of(error) is None,
    )
    # the guard's own predicate, where row-level security does not hide the other organization's
    # heartbeat (the migration owner sees every row)
    job = uuid.uuid4()
    writer = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    w.lease(w.org_b, job, f"holder-{uuid.uuid4().hex[:6]}")
    try:
        with w.env.owner.begin() as connection:
            connection.execute(
                text(
                    f"INSERT INTO {TABLE} (organization_id, project_id, job_id, lease_id, holder_ref, "
                    "fencing_epoch, generation, step, manifest_prefix, manifest_sha256) "
                    "VALUES (:o, :p, :j, :l, :h, :e, 1, 4, 'p', :m)"
                ),
                {"o": w.org_a, "p": w.project, "j": job, "l": writer["lease_id"], "h": writer["holder_ref"],
                 "e": writer["fencing_epoch"], "m": sha(1)},
            )  # fmt: skip
        owner_error = None
    except Exception as exc:  # noqa: BLE001
        owner_error = str(exc)[:120]
    check(
        f"the guard itself (as the owner, every heartbeat visible) ignores another organization's larger epoch ({owner_error})",
        owner_error is None and count(w, job) == 1,
    )


def _owner_release(w: World, lease_id: uuid.UUID) -> Any:
    """An open owner transaction that has released `lease_id` (not yet committed)."""
    connection = w.env.owner.connect()
    transaction = connection.begin()
    connection.execute(text("SET LOCAL session_replication_role = replica"))
    connection.execute(text("SET LOCAL lock_timeout = '30s'"))
    connection.execute(
        text(
            "UPDATE compute_device_leases SET state = 'released', released_at = now() WHERE id = :i"
        ),
        {"i": lease_id},
    )
    return connection, transaction


def section_lease_share(w: World) -> None:
    """L7: the guard's lease read takes FOR SHARE (migration 0076), live in two sessions."""
    proconfig = w.env.rows(
        "SELECT p.proconfig FROM pg_proc p WHERE p.proname = :n",
        n="training_checkpoint_publications_guard",
    )
    check(
        f"the guard resolves names through search_path pg_catalog, public ({proconfig})",
        len(proconfig) == 1
        and "search_path=pg_catalog, public" in (proconfig[0]["proconfig"] or []),
    )

    # (a) a release in flight: the insert waits for it, then reads the released lease
    job = uuid.uuid4()
    lease = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    connection, transaction = _owner_release(w, lease["lease_id"])
    outcome: dict[str, Any] = {}

    def write() -> None:
        outcome["got"], outcome["error"] = advance(w, lease, step=4, manifest_sha256=sha(1))

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    writer.join(1.5)
    waited = writer.is_alive()
    transaction.commit()
    connection.close()
    writer.join(30)
    check(
        f"a pointer insert waits for an uncommitted release of its lease (waited: {waited})", waited
    )
    check(
        f"...then reads the released lease: lease_not_active ({code_of(outcome.get('error'))})",
        outcome.get("got") is None and code_of(outcome.get("error")) == "lease_not_active",
    )
    check("...and nothing was stored", count(w, job) == 0)

    # (b) an open insert: the release waits for it to commit, then the lease takes no further row
    for end in ("commit", "abort"):
        _release_behind_open_insert(w, end)


class _Abort(Exception):
    pass


def _release_behind_open_insert(w: World, end: str) -> None:
    job = uuid.uuid4()
    lease = w.lease(w.org_a, job, f"holder-{uuid.uuid4().hex[:6]}")
    written, may_end = threading.Event(), threading.Event()
    result: dict[str, Any] = {}

    def open_insert() -> None:
        try:
            with tenant_scoped_session_for(w.env.factory, w.ctx_a) as session:
                result["row"] = cp.advance_pointer(
                    session, w.ctx_a, project_id=w.project, job_id=job, lease_id=lease["lease_id"],
                    holder_ref=lease["holder_ref"], fencing_epoch=lease["fencing_epoch"], generation=1,
                    step=4, manifest_prefix="p/4", manifest_sha256=sha(1),
                    previous_manifest_sha256=None, actor=ACTOR,
                )  # fmt: skip
                written.set()
                may_end.wait(30)
                if end == "abort":
                    raise _Abort
        except _Abort:
            result["aborted"] = True
        except BaseException as error:  # noqa: BLE001
            result["error"] = error
            written.set()

    def release() -> None:
        connection, transaction = _owner_release(w, lease["lease_id"])
        transaction.commit()
        connection.close()
        result["released"] = True

    inserter = threading.Thread(target=open_insert, daemon=True)
    inserter.start()
    written.wait(30)
    releaser = threading.Thread(target=release, daemon=True)
    releaser.start()
    releaser.join(1.5)
    blocked = releaser.is_alive()
    may_end.set()
    inserter.join(30)
    releaser.join(30)
    check(
        f"a release waits for an open pointer insert ({end}; blocked: {blocked}; {code_of(result.get('error'))})",
        blocked and "error" not in result,
    )
    check(f"...then the release completes ({end})", result.get("released") is True)
    check(
        f"...the pointer row is {'kept' if end == 'commit' else 'gone'} ({end})",
        count(w, job) == (1 if end == "commit" else 0),
    )
    later, error = advance(
        w, lease, step=8, manifest_sha256=sha(2),
        previous_manifest_sha256=sha(1) if end == "commit" else None,
    )  # fmt: skip
    check(
        f"...and the released lease takes no further row: lease_not_active ({end}; {code_of(error)})",
        later is None and code_of(error) == "lease_not_active",
    )


def main() -> None:
    migration_url = p2._required_env("SOVRA_DATABASE_URL")
    app_password = p2._required_env("SOVRA_APP_DB_PASSWORD")
    done = p2._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    if FAILURES:
        finish()
    owner = create_engine(migration_url)
    factory = sessionmaker(bind=create_engine(p2._app_role_url(migration_url, app_password)))
    env = p2.Env(owner, factory)
    world = World(env)
    section_pointer(world)
    section_refusals(world)
    section_privileges(world)
    section_isolation(world)
    section_checks(world)
    section_guard_alone(world)
    section_race(world)
    section_replaced_scope(world)
    section_lease_share(world)
    finish()


if __name__ == "__main__":
    main()
