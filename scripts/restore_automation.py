#!/usr/bin/env python3
"""Restore automation: a restored system starts PAUSED (FTF-1603-P1, Sections 48, 71, 77, 81).

`restore` runs the two existing restores and holds the result:

1. the target database must be clean (no table in any user schema), the restoring role must
   see every tenant (superuser or BYPASSRLS) and be able to act as the restore operator,
   otherwise nothing is touched;
2. FTF-1601 `restore_backup` rebuilds the database from the encrypted backup and must validate;
3. a hold (`restore_effect_holds`, migration 0074) is written for EVERY organisation, each in its
   own tenant-scoped transaction as `sovra_restore_operator`, before the object restore starts and
   before any worker is pointed at the database;
4. FTF-1602 `restore_backup` rebuilds each organisation's objects into the clean bucket.

Every effect-launching entry point reads the hold (`workers/effect_gate.py`), so the restored
system launches nothing until the holds are released. A failure in step 4 leaves the holds in
place: the database is already restored, so it is already paused.

`status` reads every organisation's holds back (read-back before any resume).

The restoring DSN names the migration-owner role (pg_restore needs it); that login must be a member
of `sovra_restore_operator`. Releasing a hold and resuming work is FTF-1603-P2.

CLI:
    python scripts/restore_automation.py restore --dsn postgresql+psycopg://owner@host/db \\
        --backup-file b.sql.enc --metadata-file b.metadata.json --database-name db \\
        [--object-backups org=backup_id ...] [--backup-bucket B --restore-bucket R]
    python scripts/restore_automation.py status --dsn postgresql+psycopg://owner@host/db

Exit: 0 restored (and paused) or status read, 3 refused or blocked, 2 usage.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
for _entry in (ROOT, ROOT / "apps" / "api"):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.operations import effect_hold_store as holds  # noqa: E402
from scripts import object_storage_backup as osb  # noqa: E402
from scripts import postgres_backup as pgb  # noqa: E402

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_BLOCKED = 3
OPERATOR_ROLE = "sovra_restore_operator"
OPERATOR_ACTOR = "restore-automation"
HOLD_TABLE = "restore_effect_holds"
STATUS_PAUSED = "RESTORED_PAUSED"


class RestoreRefused(Exception):
    """A typed refusal; the text is the stable code only (nothing was restored by this step)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class ObjectRestorePlan:
    """What FTF-1602 restores: the organisation's backup id on the store the backups live on,
    rebuilt into the clean `destination`."""

    backup_store: osb.ObjectStore
    destination: osb.ObjectStore
    backup_ids: Mapping[str, str]  # organisation id -> object backup id
    expected_manifest_sha256: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RestoreResult:
    status: str
    restore_id: str
    backup_id: str
    organizations: tuple[str, ...]
    holds: tuple[dict[str, object], ...]
    database: dict[str, object]
    objects: tuple[dict[str, object], ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "restore_id": self.restore_id,
            "backup_id": self.backup_id,
            "organizations": list(self.organizations),
            "holds": list(self.holds),
            "database": self.database,
            "objects": list(self.objects),
        }


def _engine(dsn: str, *, as_operator: bool = False) -> Engine:
    options = {"connect_args": {"options": f"-c role={OPERATOR_ROLE}"}} if as_operator else {}
    return create_engine(dsn, **options)


def assert_target_clean(dsn: str) -> None:
    """Nothing in a user schema: a restore into a used database mixes two systems."""
    engine = _engine(dsn)
    try:
        with engine.connect() as conn:
            found = conn.execute(
                text(
                    "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f') "
                    "AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
                    "AND n.nspname NOT LIKE 'pg\\_toast%'"
                )
            ).scalar_one()
    except SQLAlchemyError as exc:
        raise RestoreRefused("target_database_unreadable") from exc
    finally:
        engine.dispose()
    if found:
        raise RestoreRefused("target_database_not_clean", f"{found} relations")


def assert_sees_every_tenant(dsn: str) -> None:
    """Holds are written for the organisations the restoring role can read; a role that
    row-level security filters would silently hold fewer organisations than the restore has."""
    engine = _engine(dsn)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user")
            ).scalar_one_or_none()
    except SQLAlchemyError as exc:
        raise RestoreRefused("target_database_unreadable") from exc
    finally:
        engine.dispose()
    if row is not True:
        raise RestoreRefused("restore_role_cannot_see_all_tenants")


def assert_operator_role(dsn: str) -> None:
    """The restoring login can act as the restore operator. Checked before the data is touched:
    a restore whose holds cannot be written would leave a live, unpaused copy."""
    engine = _engine(dsn)
    try:
        with engine.connect() as conn:
            usable = conn.execute(
                text(
                    "SELECT pg_has_role(current_user, oid, 'USAGE') FROM pg_roles "
                    "WHERE rolname = :r"
                ),
                {"r": OPERATOR_ROLE},
            ).scalar_one_or_none()
    except SQLAlchemyError as exc:
        raise RestoreRefused("target_database_unreadable") from exc
    finally:
        engine.dispose()
    if usable is not True:
        raise RestoreRefused("restore_operator_role_unavailable")


def _organizations(dsn: str) -> list[uuid.UUID]:
    engine = _engine(dsn)
    try:
        with engine.connect() as conn:
            if not conn.execute(
                text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"public.{HOLD_TABLE}"}
            ).scalar_one():
                raise RestoreRefused("restore_hold_table_missing")
            rows = conn.execute(text("SELECT id FROM organizations ORDER BY id")).all()
    except SQLAlchemyError as exc:
        raise RestoreRefused("target_database_unreadable") from exc
    finally:
        engine.dispose()
    return [row[0] for row in rows]


def place_holds(
    dsn: str, organizations: Sequence[uuid.UUID], *, restore_id: uuid.UUID, backup_id: str
) -> list[holds.EffectHold]:
    """One hold per organisation, each in its own tenant-scoped transaction as the restore
    operator role. A refusal of any one leaves the restore reported as blocked."""
    engine = _engine(dsn, as_operator=True)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    placed: list[holds.EffectHold] = []
    try:
        for organization_id in organizations:
            with tenant_scoped_session_for(
                factory, TenantContext(organization_id=organization_id)
            ) as session:
                placed.append(
                    holds.place_hold(
                        session,
                        organization_id,
                        restore_id=restore_id,
                        backup_id=backup_id,
                        actor=OPERATOR_ACTOR,
                    )
                )
    except (SQLAlchemyError, holds.EffectsPaused) as exc:
        raise RestoreRefused("hold_not_placed") from exc
    finally:
        engine.dispose()
    return placed


def read_holds(dsn: str, organizations: Sequence[uuid.UUID]) -> list[holds.EffectHold]:
    engine = _engine(dsn, as_operator=True)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    out: list[holds.EffectHold] = []
    try:
        for organization_id in organizations:
            with tenant_scoped_session_for(
                factory, TenantContext(organization_id=organization_id)
            ) as session:
                out.extend(holds.holds_of(session, organization_id))
    except SQLAlchemyError as exc:
        raise RestoreRefused("target_database_unreadable") from exc
    finally:
        engine.dispose()
    return out


def restore(
    dsn: str,
    backup_file: Path,
    metadata_file: Path,
    encryption_key: str,
    *,
    database_name: str,
    objects: ObjectRestorePlan | None = None,
    restore_id: uuid.UUID | None = None,
    postgres_restore: Callable[..., Any] = pgb.restore_backup,
    object_restore: Callable[..., Any] = osb.restore_backup,
) -> RestoreResult:
    """Restore the database, hold every organisation, then restore the objects."""
    restore_id = restore_id or uuid.uuid4()
    assert_target_clean(dsn)
    assert_sees_every_tenant(dsn)
    assert_operator_role(dsn)
    backup_id = str(json.loads(metadata_file.read_text(encoding="utf-8"))["backup_id"])
    database = postgres_restore(
        dsn, backup_file, metadata_file, encryption_key, database_name=database_name
    )
    if not database.restoration_validated:
        raise RestoreRefused("database_restore_not_validated")
    organizations = _organizations(dsn)
    if objects is not None:
        unknown = sorted(set(objects.backup_ids) - {str(o) for o in organizations})
        if unknown:
            # nothing is written to the bucket for an organisation the database does not hold
            raise RestoreRefused("object_backup_for_unknown_organization")
    # The pause comes before the bucket restore and before any worker could be pointed here.
    placed = place_holds(dsn, organizations, restore_id=restore_id, backup_id=backup_id)
    results: list[dict[str, object]] = []
    if objects is not None:
        for organization_id, object_backup_id in sorted(objects.backup_ids.items()):
            record = object_restore(
                objects.backup_store,
                objects.destination,
                object_backup_id,
                organization_id=organization_id,
                expected_manifest_sha256=objects.expected_manifest_sha256.get(organization_id),
            )
            results.append(json.loads(record.to_json()))
    return RestoreResult(
        status=STATUS_PAUSED,
        restore_id=str(restore_id),
        backup_id=backup_id,
        organizations=tuple(str(o) for o in organizations),
        holds=tuple(h.to_dict() for h in placed),
        database=database.to_dict(),
        objects=tuple(results),
    )


def status(dsn: str) -> dict[str, object]:
    """Every organisation's holds, read back (`paused` while any is unreleased)."""
    organizations = _organizations(dsn)
    found = read_holds(dsn, organizations)
    by_org: dict[str, list[dict[str, object]]] = {str(o): [] for o in organizations}
    for hold in found:
        by_org[str(hold.organization_id)].append(hold.to_dict())
    return {
        "organizations": {
            org: {"paused": any(not h["released"] for h in rows), "holds": rows}
            for org, rows in by_org.items()
        },
        "paused": any(not h.released for h in found),
    }


def _object_plan(args: argparse.Namespace) -> ObjectRestorePlan | None:
    if not args.object_backup:
        return None
    if not (args.backup_bucket and args.restore_bucket):
        raise ValueError("--backup-bucket and --restore-bucket are required with --object-backup")
    ids: dict[str, str] = {}
    for item in args.object_backup:
        org, sep, backup_id = item.partition("=")
        if not sep or not org or not backup_id:
            raise ValueError("--object-backup must be ORGANIZATION=BACKUP_ID")
        ids[org] = backup_id
    client = osb._client_from_env()
    return ObjectRestorePlan(
        backup_store=osb.S3ObjectStore(client, args.backup_bucket),
        destination=osb.S3ObjectStore(client, args.restore_bucket),
        backup_ids=ids,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else "")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("restore")
    run.set_defaults(reading=False)
    run.add_argument("--dsn", required=True)
    run.add_argument("--backup-file", required=True, type=Path)
    run.add_argument("--metadata-file", required=True, type=Path)
    run.add_argument("--database-name", required=True)
    run.add_argument("--object-backup", action="append", default=[])
    run.add_argument("--backup-bucket")
    run.add_argument("--restore-bucket")
    read = commands.add_parser("status")
    read.set_defaults(reading=True)
    read.add_argument("--dsn", required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else EXIT_OK
    try:
        if args.reading:
            print(json.dumps(status(args.dsn), sort_keys=True))
            return EXIT_OK
        key = pgb.required_env(pgb.ENCRYPTION_KEY_ENV_VAR)
        result = restore(
            args.dsn,
            args.backup_file,
            args.metadata_file,
            key,
            database_name=args.database_name,
            objects=_object_plan(args),
        )
    except RestoreRefused as exc:
        print(json.dumps({"status": "BLOCKED", "code": exc.code}, sort_keys=True))
        return EXIT_BLOCKED
    except ValueError as exc:
        print(json.dumps({"status": "USAGE_ERROR", "detail": str(exc)}), file=sys.stderr)
        return EXIT_USAGE
    except (pgb.BackupError, osb.ObjectStorageBackupError) as exc:
        # the database may already be restored (and held); the restore is reported failed
        print(json.dumps({"status": "FAILED", "code": type(exc).__name__}, sort_keys=True))
        return EXIT_BLOCKED
    print(json.dumps(result.to_dict(), sort_keys=True))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
