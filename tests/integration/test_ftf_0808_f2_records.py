#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,union-attr,index,no-untyped-def,var-annotated,call-arg"
# ruff: noqa: E501
"""FTF-0808-F2 real proof on a live PostgreSQL 16 (migration 0052): provision's own unverified
cleanup writes its reconciliation record through the REAL `SqlReconciliationStore` as sovra_app.

- the read-back/drift/fence paths of the real BYOC provider (scripted kubectl, FTF-0804's double;
  no cluster is needed for the record) leave the lease's record RECONCILIATION_REQUIRED, the charge
  open, in the lease's scope digest;
- the FTF-0808-F1 race: a CLEARED record of the lease (a verified termination in the
  acquire-to-create window) is never rewritten -- the 0052 trigger refuses it even as the owner,
  and the store refuses it as sovra_app -- and the open charge goes under ONE distinct key
  `org/<Job name>/<lease>`, which passes the record_key CHECK;
- a second unverified cleanup of the same Job and lease reuses that distinct record (a fenced
  update, generation 2); with both cleared no third key is written;
- tenant isolation of the distinct record, as the application role: another organization reads
  nothing, its UPDATE touches no row, it cannot insert a row for this organization (row-level
  security) nor one under this organization's key (CHECK);
- the real sweeper over the real store then clears the distinct record (the Job deleted and
  verified), the CLEARED lease record untouched.

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
`uv run python3 tests/integration/test_ftf_0808_f2_records.py`.
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import sys
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


p2 = _load("ftf0803p2_real_for_0808f2", "tests/integration/test_ftf_0803_p2_device_leases.py")
tf2 = _load("ftf0808f2_task_for_real", "tests/tasks/test_ftf_0808_f2.py")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.training import orphan_resource_sweeper as sw  # noqa: E402
from workers.training import verified_termination as vt  # noqa: E402
from workers.training.reconciliation_binding import SqlReconciliationStore  # noqa: E402

CID = "FTF-0808-F2"
TABLE = "compute_reconciliation_records"
t4, t9 = tf2.t4, tf2.t9
ORG, OTHER = uuid.UUID(t4.ORG), uuid.UUID(t4.OTHER_ORG)
FAILURES: list[str] = []
CHECKS = [0]


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}")
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} provision record real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} provision record real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def main() -> None:
    migration_url = p2._required_env("SOVRA_DATABASE_URL")
    app_password = p2._required_env("SOVRA_APP_DB_PASSWORD")
    done = p2._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stderr[-400:]}", done.returncode == 0)
    if FAILURES:
        _finish()
    owner = create_engine(migration_url)
    app_engine = create_engine(p2._app_role_url(migration_url, app_password), pool_size=8)
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    env = p2.Env(owner, factory)
    # The scripted cluster's tenant: FTF-0804's fixed organization ids, created once.
    for org, slug in ((ORG, "acme-0808-f2"), (OTHER, "globex-0808-f2")):
        env.owner_exec(
            "INSERT INTO organizations (id, name, slug) VALUES (CAST(:i AS uuid), :n, :s) "
            "ON CONFLICT (id) DO NOTHING",
            i=str(org),
            n=slug,
            s=slug,
        )

    def store(org: uuid.UUID, scope: str) -> SqlReconciliationStore:
        return SqlReconciliationStore(factory, org, scope=scope, request_id=f"req-{uuid.uuid4()}")

    def row(key: str) -> dict[str, Any] | None:
        got = env.rows(f"SELECT * FROM {TABLE} WHERE record_key = :k", k=key)
        return got[0] if got else None

    def lease_rows(lease: str) -> list[dict[str, Any]]:
        return env.rows(f"SELECT * FROM {TABLE} WHERE lease_id = :l ORDER BY record_key", l=lease)

    def provider(k: Any) -> Any:
        p = tf2.prov(k, "none")
        p._reconciliation_store_for = lambda scope: store(ORG, scope)
        return p

    # --- each unverified path, record absent --------------------------------------------------
    for label, make, _phrase in tf2.PATHS:
        k = make()
        result = provider(k).provision_now(t4.request())
        lease = tf2.lease_of(k)
        key = f"{ORG}/{lease}/{lease}"
        got = row(key)
        check(
            f"{label}: BLOCKED termination_unverified; the record RECONCILIATION_REQUIRED in "
            f"Postgres, charge open, the lease's scope, generation 1 ({got and got['state']})",
            t4.is_blocked(result, "termination_unverified", "provision")
            and tf2.ev(result)
            == {"key": key, "state": "RECONCILIATION_REQUIRED", "path": tf2.PATH_OF[label]}
            and got is not None
            and (got["state"], got["pending_charges_open"], got["attempts"], got["generation"])
            == ("RECONCILIATION_REQUIRED", True, 1, 1)
            and (got["job_id"], got["provider"], got["last_code"])
            == (lease, "byoc_kubernetes", "termination_blocked")
            and got["scope_digest"] == tf2.lease_scope(k, lease),
        )

    # --- the F1 race: the lease's record CLEARED in the window --------------------------------
    seeded: dict[str, Any] = {}

    def clear_in_window(lease: str) -> None:
        scope = tf2.lease_scope(k, lease)
        s = store(ORG, scope)
        request = f"req-window-{uuid.uuid4().hex[:8]}"
        asyncio.run(s.read(f"{ORG}/{lease}/{lease}"))
        for state, code in (("TERMINATING", "intent"), ("CLEARED", "verified_absent")):
            asyncio.run(
                s.write(tf2.rec(lease, state, attempts=1, last_code=code, request_id=request))
            )
        seeded["lease"], seeded["scope"] = lease, scope

    k = tf2.fenced_after_create(clear_in_window)
    p = provider(k)
    result = p.provision_now(t4.request())
    lease, name = tf2.lease_of(k), tf2.job_name(k)
    primary, distinct = f"{ORG}/{lease}/{lease}", f"{ORG}/{name}/{lease}"
    before = row(primary)
    got = row(distinct)
    check(
        f"F1 race: the CLEARED record untouched (generation 2, CLEARED) ({before and before['state']})",
        before is not None and (before["state"], before["generation"]) == ("CLEARED", 2),
    )
    check(
        f"...the open charge under the distinct key, which passes the record_key CHECK ({got and got['record_key']})",
        t4.is_blocked(result, "termination_unverified", "provision")
        and tf2.ev(result)
        == {"key": distinct, "state": "RECONCILIATION_REQUIRED", "path": "lease_fence"}
        and got is not None
        and (got["job_id"], got["lease_id"], got["state"], got["generation"])
        == (name, lease, "RECONCILIATION_REQUIRED", 1)
        and got["record_key"] == f"{got['organization_id']}/{got['job_id']}/{got['lease_id']}",
    )
    refused = env.owner_fails(
        f"UPDATE {TABLE} SET state = 'RECONCILIATION_REQUIRED', pending_charges_open = true, "
        "last_code = 'termination_blocked', generation = generation + 1 WHERE record_key = :k",
        k=primary,
    )
    check(
        f"even the owner: the 0052 trigger refuses rewriting the CLEARED record ({refused and refused[:120]})",
        refused is not None and "compute_reconciliation_record_fenced" in refused,
    )
    s = store(ORG, seeded["scope"])
    asyncio.run(s.read(primary))
    try:
        asyncio.run(
            s.write(tf2.rec(lease, "RECONCILIATION_REQUIRED", last_code="termination_blocked"))
        )
        rewrite: str | None = None
    except Exception as exc:  # noqa: BLE001
        rewrite = f"{type(exc).__name__}: {exc}"
    check(
        f"as sovra_app through the store: the CLEARED record cannot be rewritten ({rewrite and rewrite[:120]})",
        rewrite is not None and row(primary)["state"] == "CLEARED",
    )

    # --- tenant isolation of the distinct record (application role) ---------------------------
    other = store(OTHER, seeded["scope"])
    check(
        "another organization reads nothing under the distinct key",
        asyncio.run(other.read(distinct)) is None,
    )
    touched = env.app_rows(
        OTHER,
        f"UPDATE {TABLE} SET state = 'CLEARED', pending_charges_open = false, "
        "generation = generation + 1 WHERE record_key = :k RETURNING id",
        k=distinct,
    )
    check(f"...its UPDATE touches no row ({touched})", touched == [])
    insert = (
        f"INSERT INTO {TABLE} (id, organization_id, record_key, project_id, job_id, lease_id, "
        "provider, scope_digest, state, attempts, last_code, pending_charges_open, request_id, "
        "generation) VALUES (gen_random_uuid(), CAST(:o AS uuid), :k, :p, :j, :l, "
        "'byoc_kubernetes', :d, 'CLEARED', 1, 'verified_absent', false, 'req-hostile', 1)"
    )
    params = {"p": t4.PROJ, "j": name, "l": lease, "d": seeded["scope"]}
    hostile = {**params, "j": "f2-hostile"}
    denied = env.app_fails(OTHER, insert, o=str(ORG), k=f"{ORG}/f2-hostile/{lease}", **hostile)
    check(
        f"...it cannot insert a row for this organization (row-level security) ({denied and denied[:140]})",
        denied is not None and "row-level security" in denied,
    )
    denied = env.app_fails(OTHER, insert, o=str(OTHER), k=distinct, **params)
    check(
        f"...nor one of its own under this organization's key (CHECK) ({denied and denied[:140]})",
        denied is not None and "ck_compute_reconciliation_records" in denied,
    )
    check(
        "...and the distinct record is unchanged",
        row(distinct)["state"] == "RECONCILIATION_REQUIRED" and row(distinct)["generation"] == 1,
    )

    # --- a second unverified cleanup of the same Job and lease ---------------------------------
    held = [r for r in t4.leases_of(k).rows.values() if r.resource_id == lease][-1]
    record = p._write_unverified_record(name, lease, held)
    got = row(distinct)
    check(
        f"a second unverified cleanup reuses the distinct record (fenced update, generation 2) ({got and got['generation']})",
        record.key == distinct
        and got is not None
        and (got["state"], got["attempts"], got["generation"]) == ("RECONCILIATION_REQUIRED", 2, 2)
        and len(lease_rows(lease)) == 2,
    )

    # --- the real sweeper clears it under the distinct key -------------------------------------
    k.delete_keeps = False
    k.calls.clear()
    w = t9.world()
    w.k, w.leases, w.store = k, t9.with_list_active(t4.leases_of(k)), None
    swept = asyncio.run(
        sw.sweep_once(
            sw.SweepScope(organization_id=str(ORG), project_id=t4.PROJ, request_id="sweep-f2"),
            cluster=t4.provider(k),
            leases=w.leases,
            port=vt.adapt_byoc_provider(t4.provider(k)),
            reconciliation_store=lambda live: store(ORG, live),
            alerts=w.alerts,
            termination_alerts=w.termination_alerts,
            sleep=t9._no_sleep,
            now=lambda: t9.NOW,
        )
    )
    got, first = row(distinct), row(primary)
    check(
        f"the real sweeper over the real store: orphan_cleared, the Job gone, the distinct "
        f"record CLEARED with the charge closed ({swept.findings})",
        # (the three records above belong to other scripted clusters' Jobs: not this lease)
        [f.classification for f in swept.findings if f.lease_id == lease] == ["orphan_cleared"]
        and not k.jobs
        and got is not None
        and (got["state"], got["pending_charges_open"]) == ("CLEARED", False),
    )
    check(
        "...the lease's CLEARED record untouched, no third key",
        first is not None
        and (first["state"], first["generation"]) == ("CLEARED", 2)
        and len(lease_rows(lease)) == 2,
    )

    # --- both cleared: no third key ------------------------------------------------------------
    try:
        p._write_unverified_record(name, lease, held)
        third: str | None = None
    except Exception as exc:  # noqa: BLE001
        third = str(exc)
    check(
        f"both records cleared: no third key is written ({third})",
        third is not None and "already cleared" in third and len(lease_rows(lease)) == 2,
    )
    _finish()


if __name__ == "__main__":
    main()
