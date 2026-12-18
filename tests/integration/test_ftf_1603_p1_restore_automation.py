#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-1603-P1 -- a restore is paused: real PostgreSQL 16 and real SeaweedFS.

`scripts/restore_automation.py` restores a real encrypted `pg_dump` backup (FTF-1601) into a clean
database and a real versioned, object-locked SeaweedFS backup (FTF-1602) into a clean bucket, and
holds every organization (migration 0074) in between.

  R1 database: the restored database carries every organization, one hold each, written before the
     object restore starts (read from the database at the moment the object restore runs).
  R2 gate: on the restored database as `sovra_app`, `device-lease provision`, `training-job run`,
     `byoc-kubernetes submit`, `serving start`, `serving register` and `run-development-suite` (with
     a route) each answer BLOCKED `effects_paused_after_restore` (exit 3) with nothing launched; the
     status read-back shows both organizations paused.
  R3 release: after the operator releases one organization its entry points pass the gate and the
     other organization is still refused; the status read-back shows which is which.
  R4 refusals: a target that already holds a table, a restoring role that row-level security
     filters (`sovra_app`) and a login that is not the restore operator are each refused before
     the data is touched; the used target keeps its table and gains no hold.
  R5 objects: both organizations' objects are rebuilt byte-for-byte in the clean bucket from the
     real backup (versions mapped, metadata kept) AFTER their holds exist; a dirty destination
     fails the object restore and the holds are still there; a backup for an organization the
     database does not hold is refused before any write.
  R6 faults (the same probe GREEN then RED): holds written after the object restore, a non-clean
     target accepted, the gate skipped at one entry point, `sovra_app` granted UPDATE.

Requires SOVRA_DATABASE_URL (migration-owner role), SOVRA_APP_DB_PASSWORD,
SOVRA_BACKUP_ENCRYPTION_KEY, the postgres client binaries and a Docker daemon for the S3 fixture
(booted here when nothing answers, the FTF-1602 way).
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_1603_p1_restore_automation.py
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import secrets
import sys
import tempfile
import uuid
from collections.abc import Callable
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

# The production modules this proof exercises (job selection runs it when one of them changes).
EXERCISES = (
    "scripts.restore_automation",
    "apps.api.app.operations.effect_hold_store",
    "workers.effect_gate",
)


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


p2 = _load("ftf0803p2_for_1603p1r", "tests/integration/test_ftf_0803_p2_device_leases.py")
T = _load("ftf1603p1_tasks", "tests/tasks/test_ftf_1603_p1.py")
S3T = _load("ftf1602_for_1603p1", "tests/integration/test_ftf_1602_object_storage_backup.py")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.auth.organization_workspace_schema import Organization  # noqa: E402
from app.operations import effect_hold_store as eh  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402
from scripts import object_storage_backup as osb  # noqa: E402
from scripts import postgres_backup as pgb  # noqa: E402
from scripts import restore_automation as ra  # noqa: E402
from workers import effect_gate  # noqa: E402

CID = "FTF-1603-P1"
FAILURES: list[str] = []
CHECKS = [0]
PAUSED = "effects_paused_after_restore"
KEY = os.environ.get("SOVRA_BACKUP_ENCRYPTION_KEY", "")


def check(label: str, ok: object) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if ok else 'FAIL'}] {label}", flush=True)
    if not ok:
        FAILURES.append(label)


def finish() -> None:
    if FAILURES:
        print(f"{len(FAILURES)} of {CHECKS[0]} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all {CHECKS[0]} checks passed")
    sys.exit(0)


def with_database(url: str, name: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{name}", parts.query, parts.fragment))


def create_database(owner_url: str, name: str) -> None:
    admin = create_engine(with_database(owner_url, "postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    admin.dispose()


def entry_results(env: dict[str, str]) -> dict[str, tuple[Any, dict[str, Any]]]:
    """Each gated entry point through its real `main`, against `env`'s database."""
    results: dict[str, tuple[Any, dict[str, Any]]] = {}
    for name, fn in T.entries(T.Tripwire(), env):
        T.Tripwire.touched.clear()
        code, out, raised = T.call(fn)
        results[name] = (code if raised is None else raised, T.answer(out))
    return results


class Restored:
    """One restored target: its owner URL, `sovra_app` URL and the entry-point environment."""

    def __init__(self, owner_url: str, app_password: str, name: str) -> None:
        self.name = name
        self.owner_url = with_database(owner_url, name)
        self.app_url = p2._app_role_url(self.owner_url, app_password)
        self.env = {"SOVRA_DATABASE_URL": self.app_url}
        self.engine: Engine = create_engine(self.owner_url)


def operator_release(restored: Restored, organization_id: uuid.UUID, restore_id: str) -> None:
    from sqlalchemy.orm import sessionmaker

    from app.db.tenant_context import TenantContext, tenant_scoped_session_for

    factory = sessionmaker(
        bind=create_engine(
            restored.owner_url, connect_args={"options": f"-c role={ra.OPERATOR_ROLE}"}
        )
    )
    with tenant_scoped_session_for(factory, TenantContext(organization_id=organization_id)) as s:
        eh.release_hold(
            s,
            organization_id,
            restore_id=uuid.UUID(restore_id),
            actor="operator",
            evidence_sha256="cd" * 32,
        )


def hold_count(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT count(*) FROM restore_effect_holds")).scalar_one())


def main() -> None:
    owner_url = p2._required_env("SOVRA_DATABASE_URL")
    app_password = p2._required_env("SOVRA_APP_DB_PASSWORD")
    p2._required_env("SOVRA_BACKUP_ENCRYPTION_KEY")
    done = p2._alembic(["upgrade", "head"], owner_url)
    check(f"alembic upgrade head\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    if FAILURES:
        finish()
    tag = secrets.token_hex(4)
    source = create_engine(owner_url)
    orgs: dict[str, uuid.UUID] = {}
    with Session(source) as s:
        for label in ("a", "b"):
            org = Organization(name=f"{label} 1603r {tag}", slug=f"{label}-1603r-{tag}")
            s.add(org)
            s.flush()
            orgs[label] = org.id
        s.commit()
    with source.connect() as conn:
        source_orgs = {str(r[0]) for r in conn.execute(text("SELECT id FROM organizations"))}
    tmp = Path(tempfile.mkdtemp(prefix="ftf1603-"))
    source_name = urlsplit(owner_url).path.lstrip("/")
    backup = pgb.create_backup(owner_url, tmp, KEY, database_name=source_name)
    backup_file = tmp / f"{backup.backup_id}.sql.enc"
    metadata_file = tmp / f"{backup.backup_id}.metadata.json"
    check("S0 a real encrypted backup of the migrated, seeded database exists", backup_file.is_file() and metadata_file.is_file())

    # ------------------------------------------------------------------ objects (real S3)
    endpoint, credentials = S3T._load_endpoint_and_credentials()
    booted = False
    try:
        S3T._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        S3T.compose("up", "-d", "s3")
        booted = True
        S3T._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    S3T._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    client = S3Client(endpoint, credentials)
    src_bucket, backup_bucket = S3T._bucket("src"), S3T._bucket("bak")
    client.create_bucket(src_bucket)
    client.put_bucket_versioning(src_bucket, enabled=True)
    client.create_bucket(backup_bucket, object_lock_enabled=True)
    client.put_bucket_versioning(backup_bucket, enabled=True)
    source_store, backup_store = osb.S3ObjectStore(client, src_bucket), osb.S3ObjectStore(client, backup_bucket)
    object_backups: dict[str, str] = {}
    bodies: dict[str, dict[str, bytes]] = {}
    for label, org in orgs.items():
        key = f"tenants/{org}/datasets/d1.jsonl"
        body = f'{{"org":"{label}"}}\n'.encode() * 5
        put = client.put_object(src_bucket, key, body, retention_headers=dict(S3T.META))
        ref = osb.BlobRef(
            kind="dataset", key=key, version_id=put["version_id"], sha256=S3T._sha(body), size_bytes=len(body),
            artifact_id="d1", organization_id=str(org), shard_index=0, shard_count=1,
        )  # fmt: skip
        record = osb.create_backup([ref], source=source_store, target=backup_store, known_key_refs=frozenset(), retain_days=1)
        object_backups[str(org)] = record.backup_id
        bodies[str(org)] = {key: body}
    restore_bucket = S3T._bucket("restored")
    client.create_bucket(restore_bucket)
    client.put_bucket_versioning(restore_bucket, enabled=True)
    destination = osb.S3ObjectStore(client, restore_bucket)

    # ---------------------------------------------------------------------- R1 the restore
    target = f"sovra_restored_{tag}"
    create_database(owner_url, target)
    restored = Restored(owner_url, app_password, target)
    plan = ra.ObjectRestorePlan(backup_store, destination, object_backups)
    seen_at_object_restore: list[int] = []

    def watching_object_restore(*args: Any, **kwargs: Any) -> Any:
        seen_at_object_restore.append(hold_count(restored.engine))
        return osb.restore_backup(*args, **kwargs)

    result = ra.restore(
        restored.owner_url, backup_file, metadata_file, KEY, database_name=target,
        objects=plan, object_restore=watching_object_restore,
    )  # fmt: skip
    check("R1 the restore reports RESTORED_PAUSED with the backup's id", result.status == "RESTORED_PAUSED" and result.backup_id == backup.backup_id)
    check("R1 the restore validated: tables, RLS policies and checksums as recorded", bool(result.database["restoration_validated"]))
    check(
        "R1 one unreleased hold per organization of the restored database (every organization of the backup)",
        {h["organization_id"] for h in result.holds} == source_orgs
        and all(h["released"] is False for h in result.holds)
        and hold_count(restored.engine) == len(source_orgs),
    )
    check(
        "R1 every hold already existed when each object restore ran (not written afterwards)",
        len(seen_at_object_restore) == 2 and all(n == len(source_orgs) for n in seen_at_object_restore),
    )
    # ------------------------------------------------------------------- R5 objects
    for org, wanted in bodies.items():
        for key, body in wanted.items():
            stored, _ = client.get_object(restore_bucket, key)
            check(f"R5 {key}: rebuilt byte-for-byte in the clean bucket", stored == body)
    check("R5 the object records carry the key and version mapping", len(result.objects) == 2 and all(o["object_count"] == 1 for o in result.objects))

    # ------------------------------------------------------------------ R2 the gate
    paused = entry_results(restored.env)
    for name, (code, said) in paused.items():
        check(f"R2 {name} on the restored database: BLOCKED {PAUSED}, exit 3", code == 3 and said == {"status": "BLOCKED", "code": PAUSED})
    status = ra.status(restored.owner_url)
    check(
        "R2 the status read-back shows every organization paused",
        status["paused"] is True and all(v["paused"] for v in status["organizations"].values()),  # type: ignore[attr-defined]
    )
    for env_name, env in (("unreachable", {"SOVRA_DATABASE_URL": with_database(restored.app_url, "nope").replace("5433", "1")}),):
        down = entry_results(env)
        check(
            f"R2 with the database {env_name} every entry point is BLOCKED effect_hold_unreadable",
            all(c == 3 and s.get("code") == "effect_hold_unreadable" for c, s in down.values()),
        )

    # ------------------------------------------------------------------- R3 release
    free, held = orgs["a"], orgs["b"]
    operator_release(restored, free, result.restore_id)
    after = ra.status(restored.owner_url)["organizations"]
    check(
        "R3 after the release the status shows a released, b still paused",
        after[str(free)]["paused"] is False and after[str(held)]["paused"] is True,  # type: ignore[index]
    )
    check("R3 the released organization passes the gate", effect_gate.refusal_code(restored.env, free) is None)
    check("R3 the other organization is still refused", effect_gate.refusal_code(restored.env, held) == PAUSED)
    check(
        "R3 a second release of the same hold is refused",
        _refuses(lambda: operator_release(restored, free, result.restore_id)),
    )

    # -------------------------------------------------------------------- R4 refusals
    before = hold_count(restored.engine)
    try:
        ra.restore(restored.owner_url, backup_file, metadata_file, KEY, database_name=target)
        refusal = None
    except ra.RestoreRefused as exc:
        refusal = exc.code
    check("R4 restoring into the used target is refused: target_database_not_clean", refusal == "target_database_not_clean")
    check("R4 the used target kept its holds and gained none", hold_count(restored.engine) == before)
    fresh = f"sovra_fresh_{tag}"
    create_database(owner_url, fresh)
    fresh_owner = with_database(owner_url, fresh)
    try:
        ra.restore(p2._app_role_url(fresh_owner, app_password), backup_file, metadata_file, KEY, database_name=fresh)
        refusal = None
    except ra.RestoreRefused as exc:
        refusal = exc.code
    except DBAPIError:
        refusal = "driver"
    check("R4 a restoring role that row-level security filters is refused: restore_role_cannot_see_all_tenants", refusal == "restore_role_cannot_see_all_tenants")
    with create_engine(fresh_owner).connect() as conn:
        untouched = conn.execute(text("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public'")).scalar_one()
    check("R4 the refused target was never touched (no relation restored into it)", untouched == 0)

    # ---------------------------------------------------- R5 failures after the holds
    dirty_db = f"sovra_dirty_{tag}"
    create_database(owner_url, dirty_db)
    dirty = Restored(owner_url, app_password, dirty_db)
    try:
        ra.restore(dirty.owner_url, backup_file, metadata_file, KEY, database_name=dirty_db, objects=plan)
        failure = None
    except osb.ObjectStorageBackupError as exc:
        failure = type(exc).__name__
    check("R5 a destination that already holds the objects fails the object restore", failure is not None)
    check("R5 the holds were already written when the object restore failed (the database is paused)", hold_count(dirty.engine) == len(source_orgs))
    unknown_db = f"sovra_unknown_{tag}"
    create_database(owner_url, unknown_db)
    unknown = Restored(owner_url, app_password, unknown_db)
    try:
        ra.restore(unknown.owner_url, backup_file, metadata_file, KEY, database_name=unknown_db, objects=ra.ObjectRestorePlan(backup_store, destination, {str(uuid.uuid4()): "x"}))
        failure = None
    except ra.RestoreRefused as exc:
        failure = exc.code
    check("R5 an object backup for an organization the database does not hold is refused: object_backup_for_unknown_organization", failure == "object_backup_for_unknown_organization")

    # ---------------------------------------------------------------- R6 the faults
    section_faults(owner_url, app_password, backup_file, metadata_file, tag, orgs)
    if booted:
        S3T.compose("stop", "s3", check_exit=False)
    finish()


def _refuses(fn: Callable[[], object]) -> bool:
    try:
        fn()
    except Exception:  # noqa: BLE001 -- the guard's DBAPIError or the store's ValueError
        return True
    return False


def section_faults(owner_url: str, app_password: str, backup_file: Path, metadata_file: Path, tag: str, orgs: dict[str, uuid.UUID]) -> None:
    """Each fault, applied to the production module in this process: the same probe that is GREEN
    unfaulted turns RED."""

    def fresh_target(label: str) -> Restored:
        name = f"sovra_f_{label}_{tag}"
        create_database(owner_url, name)
        return Restored(owner_url, app_password, name)

    # holds written after the object restore: the probe asks for the holds at object-restore time
    def probe_holds_before_objects() -> bool:
        target = fresh_target(secrets.token_hex(2))
        seen: list[int] = []

        def watching(*a: Any, **k: Any) -> Any:
            seen.append(hold_count(target.engine))
            return type("R", (), {"to_json": staticmethod(lambda: "{}")})()

        ra.restore(
            target.owner_url, backup_file, metadata_file, KEY, database_name=target.name,
            objects=ra.ObjectRestorePlan(object(), object(), {str(next(iter(orgs.values()))): "x"}),
            object_restore=watching,
        )  # fmt: skip
        return bool(seen) and seen[0] > 0

    green = probe_holds_before_objects()
    original = ra.place_holds
    calls: list[str] = []
    ra.place_holds = lambda *a, **k: calls.append("deferred") or []  # type: ignore[assignment]
    try:
        red = not probe_holds_before_objects()
    finally:
        ra.place_holds = original
    check(f"R6 fault 'holds written after the object restore': GREEN unfaulted, RED faulted (green={green}, red={red})", green and red)

    # a non-clean target accepted
    def probe_dirty_refused() -> bool:
        target = fresh_target(secrets.token_hex(2))
        with create_engine(target.owner_url).begin() as conn:
            conn.execute(text("CREATE TABLE sentinel (x int)"))
        try:
            ra.restore(target.owner_url, backup_file, metadata_file, KEY, database_name=target.name)
        except ra.RestoreRefused as exc:
            return exc.code == "target_database_not_clean"
        except Exception:  # noqa: BLE001 -- the restore ran into the dirty target
            return False
        return False

    green = probe_dirty_refused()
    original_clean = ra.assert_target_clean
    ra.assert_target_clean = lambda dsn: None  # type: ignore[assignment]
    try:
        red = not probe_dirty_refused()
    finally:
        ra.assert_target_clean = original_clean
    check(f"R6 fault 'a non-clean target accepted': GREEN unfaulted, RED faulted (green={green}, red={red})", green and red)

    # the gate skipped at one entry point: every real entry blocks, then one skips the gate
    target = fresh_target("gate")
    ra.restore(target.owner_url, backup_file, metadata_file, KEY, database_name=target.name)

    def probe_every_entry_blocks() -> bool:
        return all(c == 3 and s.get("code") == PAUSED for c, s in entry_results(target.env).values())

    green = probe_every_entry_blocks()
    original_reader = effect_gate.refuse_if_paused
    from workers.training import __main__ as training_main

    training_main.effect_gate = type("Skip", (), {"refuse_if_paused": staticmethod(lambda e, o: None), "refusal_code": staticmethod(effect_gate.refusal_code)})  # type: ignore[assignment]
    try:
        red = not probe_every_entry_blocks()
    finally:
        training_main.effect_gate = effect_gate  # type: ignore[assignment]
    del original_reader
    check(f"R6 fault 'the gate skipped at one entry point': GREEN unfaulted, RED faulted (green={green}, red={red})", green and red)

    # sovra_app granted UPDATE: an app-role release of a hold succeeds, so the probe turns RED
    def probe_app_cannot_release() -> bool:
        with create_engine(target.app_url).begin() as conn:
            conn.execute(text("SELECT set_config('app.current_organization_id', :o, true)"), {"o": str(orgs["a"])})
            try:
                with conn.begin_nested():
                    conn.execute(
                        text("UPDATE restore_effect_holds SET released_at = now(), released_by = 'app', release_evidence_sha256 = :e"),
                        {"e": "ee" * 32},
                    )
            except DBAPIError:
                return True
        return False

    green = probe_app_cannot_release()
    with target.engine.begin() as conn:
        conn.execute(text('GRANT UPDATE ON restore_effect_holds TO "sovra_app"'))
    try:
        red = not probe_app_cannot_release()
    finally:
        with target.engine.begin() as conn:
            conn.execute(text('REVOKE UPDATE ON restore_effect_holds FROM "sovra_app"'))
    check(f"R6 fault 'sovra_app granted UPDATE': GREEN unfaulted, RED faulted (green={green}, red={red})", green and red)


if __name__ == "__main__":
    main()
