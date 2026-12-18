"""Paused restore (FTF-1603-P1, Sections 48-49, 77, 81): rebuild a clean system with every
organisation's effects held.

`restore` runs, in this order, and stops at the first refusal:

1. the target database must be CLEAN (no user table) and the restore connection must bypass
   row-level security (a superuser or BYPASSRLS role), or the hold below could silently cover
   nobody -- `target_not_clean`, `restore_role_cannot_bypass_rls`;
2. every organisation named by the object-storage backups file is checked against the restored
   data later, so the file is parsed first (a malformed file stops before anything is written);
3. the FTF-1601 `restore_backup` into the clean database (verified checksums, schema, RLS);
4. a HOLD for every organisation, in one statement (all or none), read back and compared with the
   organisation count -- before any bucket is touched and before this command returns, so no
   worker can be pointed at a restored database that is not held;
5. the FTF-1602 `restore_backup` into a clean bucket, once per organisation, which must be named
   in the backups file (an organisation without a backup is `object_backup_missing`, refused
   after the hold is written and before any bucket is touched).

`restore-status` reads every hold of one restore id back. Releasing is `restore resume` (P2).
The restore connection is the privileged one that runs `pg_restore`; the application role
(`sovra_app`) can only read the hold table (migration 0074).

Run: python3 scripts/restore_automation.py restore --dsn ... --backup-file ... --metadata-file ...
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path[:0] = [str(Path(__file__).resolve().parent)]

import postgres_backup as pgb  # noqa: E402
from object_storage_backup import ObjectStorageBackupError  # noqa: E402

HOLD_ACTOR = "restore-operator"
TABLE = "restore_effect_holds"


class RestoreAutomationError(RuntimeError):
    """A refusal; the first word of the text is the stable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _psql(dsn: str, sql: str) -> list[list[str]]:
    result = pgb._run(["psql", pgb._libpq_dsn(dsn), "-q", "-v", "ON_ERROR_STOP=1", "-tAc", sql])
    if result.returncode != 0:
        raise RestoreAutomationError(
            "restore_sql_failed", result.stderr.decode(errors="replace").strip()
        )
    out = result.stdout.decode(errors="replace").strip("\n")
    return [line.split("|") for line in out.split("\n")] if out else []


def assert_restore_role(dsn: str) -> None:
    rows = _psql(
        dsn,
        "SELECT (rolsuper OR rolbypassrls)::text FROM pg_roles WHERE rolname = current_user",
    )
    if rows != [["true"]]:
        raise RestoreAutomationError("restore_role_cannot_bypass_rls")


def assert_clean_target(dsn: str) -> None:
    rows = _psql(
        dsn,
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema NOT IN ('pg_catalog', 'information_schema')",
    )
    if rows != [["0"]]:
        raise RestoreAutomationError("target_not_clean", "the database already holds tables")


def hold_every_organization(dsn: str, restore_id: uuid.UUID) -> int:
    """One statement: a `held` row for every organisation, or none. Returns the count held."""
    rows = _psql(
        dsn,
        f"WITH held AS (INSERT INTO {TABLE} (organization_id, restore_id, state, created_by) "
        f"SELECT id, '{restore_id}'::uuid, 'held', '{HOLD_ACTOR}' FROM organizations "
        "RETURNING 1) SELECT count(*) FROM held",
    )
    return int(rows[0][0])


def organization_count(dsn: str) -> int:
    return int(_psql(dsn, "SELECT count(*) FROM organizations")[0][0])


def read_holds(dsn: str, restore_id: uuid.UUID) -> list[dict[str, str]]:
    rows = _psql(
        dsn,
        f"SELECT organization_id, state FROM {TABLE} "
        f"WHERE restore_id = '{restore_id}'::uuid ORDER BY organization_id",
    )
    return [{"organization_id": r[0], "state": r[1]} for r in rows]


def organization_ids(dsn: str) -> list[str]:
    return [r[0] for r in _psql(dsn, "SELECT id FROM organizations ORDER BY id")]


@dataclass
class Ports:
    """Every effect the orchestrator performs; a proof swaps them for recording doubles."""

    assert_role: Callable[[str], None] = assert_restore_role
    assert_clean: Callable[[str], None] = assert_clean_target
    restore_database: Callable[..., Any] = pgb.restore_backup
    organizations: Callable[[str], list[str]] = organization_ids
    hold: Callable[[str, uuid.UUID], int] = hold_every_organization
    holds: Callable[[str, uuid.UUID], list[dict[str, str]]] = read_holds
    restore_objects: Callable[[str, dict[str, str]], Any] | None = None


def parse_object_backups(raw: str) -> dict[str, dict[str, str]]:
    try:
        loaded = json.loads(raw)
    except ValueError:
        raise RestoreAutomationError("object_backups_malformed") from None
    if not isinstance(loaded, dict):
        raise RestoreAutomationError("object_backups_malformed")
    parsed: dict[str, dict[str, str]] = {}
    for organization, entry in loaded.items():
        try:
            canonical_form = str(uuid.UUID(organization)) == organization
        except (ValueError, TypeError, AttributeError):
            raise RestoreAutomationError("object_backups_malformed") from None
        if (
            not canonical_form
            or not isinstance(entry, dict)
            or not isinstance(entry.get("backup_id"), str)
            or not entry["backup_id"]
        ):
            raise RestoreAutomationError("object_backups_malformed")
        parsed[organization] = {k: str(v) for k, v in entry.items()}
    return parsed


def _hold_best_effort(ports: Ports, dsn: str, restore_id: uuid.UUID) -> None:
    try:
        ports.hold(dsn, restore_id)
    except Exception:  # noqa: BLE001 -- the original failure is the one reported
        pass


def restore(
    *,
    dsn: str,
    backup_file: Path,
    metadata_file: Path,
    encryption_key: str,
    database_name: str,
    object_backups: dict[str, dict[str, str]],
    restore_id: uuid.UUID,
    ports: Ports,
) -> dict[str, Any]:
    ports.assert_role(dsn)
    ports.assert_clean(dsn)
    try:
        record = ports.restore_database(
            dsn, backup_file, metadata_file, encryption_key, database_name=database_name
        )
    except Exception:
        # data may already be loaded when the restore fails: hold what is there, then re-raise
        _hold_best_effort(ports, dsn, restore_id)
        raise
    if not record.restoration_validated:
        # the data is in place but unverified: pause it as far as the database allows, then stop
        # (the operator discards this target; a worker must never find it unheld)
        _hold_best_effort(ports, dsn, restore_id)
        raise RestoreAutomationError("database_restore_unvalidated")
    organizations = ports.organizations(dsn)
    missing = sorted(set(organizations) - set(object_backups))
    if missing:
        # the hold below is still written, so the half-restored system stays paused
        held_now = ports.hold(dsn, restore_id)
        raise RestoreAutomationError(
            "object_backup_missing", f"{len(missing)} organization(s); {held_now} held"
        )
    held = ports.hold(dsn, restore_id)
    read_back = ports.holds(dsn, restore_id)
    if (
        held != len(organizations)
        or len(read_back) != len(organizations)
        or any(h["state"] != "held" for h in read_back)
    ):
        raise RestoreAutomationError("holds_incomplete", f"{held} of {len(organizations)}")
    restored_buckets: list[str] = []
    if ports.restore_objects is not None:
        for organization in organizations:
            ports.restore_objects(organization, object_backups[organization])
            restored_buckets.append(organization)
    return {
        "status": "RESTORED_PAUSED",
        "restore_id": str(restore_id),
        "organizations": len(organizations),
        "held": held,
        "object_restores": len(restored_buckets),
        "database_backup_id": record.backup_id,
    }


def _object_restorer(args: argparse.Namespace) -> Callable[[str, dict[str, str]], Any]:
    import object_storage_backup as osb

    client = osb._client_from_env()
    backup = osb.S3ObjectStore(client, args.target_bucket)
    destination = osb.S3ObjectStore(client, args.restore_bucket)

    def run(organization: str, entry: dict[str, str]) -> Any:
        return osb.restore_backup(
            backup,
            destination,
            entry["backup_id"],
            organization_id=organization,
            expected_manifest_sha256=entry.get("manifest_sha256"),
        )

    return run


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else "")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("restore")
    run.add_argument("--dsn", required=True)
    run.add_argument("--backup-file", type=Path, required=True)
    run.add_argument("--metadata-file", type=Path, required=True)
    run.add_argument("--database-name", required=True)
    run.add_argument("--object-backups", type=Path, required=True)
    run.add_argument("--target-bucket", required=True)
    run.add_argument("--restore-bucket", required=True)
    status = sub.add_parser("restore-status")
    status.add_argument("--dsn", required=True)
    status.add_argument("--restore-id", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "restore-status":
            rid = uuid.UUID(args.restore_id)
            holds = read_holds(args.dsn, rid)
            print(json.dumps({"restore_id": str(rid), "holds": holds}, sort_keys=True))
            return 0
        ports = Ports(restore_objects=_object_restorer(args))
        result = restore(
            dsn=args.dsn,
            backup_file=args.backup_file,
            metadata_file=args.metadata_file,
            encryption_key=pgb.required_env(pgb.ENCRYPTION_KEY_ENV_VAR),
            database_name=args.database_name,
            object_backups=parse_object_backups(args.object_backups.read_text(encoding="utf-8")),
            restore_id=uuid.uuid4(),
            ports=ports,
        )
    except (RestoreAutomationError, pgb.BackupError, ObjectStorageBackupError, ValueError) as exc:
        code = exc.code if isinstance(exc, RestoreAutomationError) else "restore_failed"
        print(json.dumps({"status": "BLOCKED", "code": code, "detail": str(exc)}), file=sys.stderr)
        return 3
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
