#!/usr/bin/env python3
# ruff: noqa: E501, I001
"""FTF-1603-P1 -- the paused restore against real PostgreSQL AND the live SeaweedFS S3 fixture.

`scripts/restore_automation.py restore` rebuilds a migrated database with two organisations and
each organisation's backed-up objects (FTF-1602) into a clean database and a clean bucket:

  A  every organisation is held BEFORE the first bucket restore starts (read from the restored
     database inside the object restore itself), and every restored object's bytes equal the backup;
  B  the command line (`restore` then `restore-status`) answers RESTORED_PAUSED and reads every
     hold back as `held`;
  C  a second restore into the now-dirty database is refused `target_not_clean` and a restore whose
     object backups lack one organisation writes nothing to the bucket.

Requires SOVRA_DATABASE_URL (superuser migration role with CREATEDB), SOVRA_APP_DB_PASSWORD,
SOVRA_BACKUP_ENCRYPTION_KEY, and the S3 fixture of tests/integration/test_ftf_1602_object_storage_backup.py
(Docker with registry egress; same documented limit). CI job: `restore-automation-integration`.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path[:0] = [str(ROOT), str(API_ROOT), str(ROOT / "scripts")]

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

import restore_automation as ra  # noqa: E402
from app.auth.organization_workspace_schema import Organization  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402
from scripts import object_storage_backup as osb  # noqa: E402
from scripts import postgres_backup as pgb  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "t1602", ROOT / "tests" / "integration" / "test_ftf_1602_object_storage_backup.py"
)
assert spec and spec.loader
t1602 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t1602)

FAILURES: list[str] = []


def check(description: str, condition: object) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


def need(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(f"BLOCKED_EXTERNAL: {name} is not set", file=sys.stderr)
        sys.exit(1)
    return value


def with_database(dsn: str, name: str) -> str:
    p = urlsplit(dsn)
    return urlunsplit((p.scheme, p.netloc, f"/{name}", p.query, p.fragment))


def main() -> None:
    migration_url = need("SOVRA_DATABASE_URL")
    need("SOVRA_APP_DB_PASSWORD")
    key = need("SOVRA_BACKUP_ENCRYPTION_KEY")
    endpoint, credentials = t1602._load_endpoint_and_credentials()
    booted = False
    try:
        t1602._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        t1602.compose("up", "-d", "s3")
        booted = True
        t1602._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    t1602._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    client = S3Client(endpoint, credentials)
    os.environ.update(
        SOVRA_STORAGE_S3_SCHEME=endpoint.scheme,
        SOVRA_STORAGE_S3_HOST=endpoint.host,
        SOVRA_STORAGE_S3_PORT=str(endpoint.port),
        SOVRA_STORAGE_S3_REGION=endpoint.region,
        SOVRA_STORAGE_S3_ACCESS_KEY=credentials.access_key,
        SOVRA_STORAGE_S3_SECRET_KEY=credentials.secret_key,
    )

    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(API_ROOT), check=True
    )
    source_db = urlsplit(migration_url.replace("+psycopg", "")).path.lstrip("/")
    owner = create_engine(migration_url)
    with Session(owner) as session:
        orgs = [
            Organization(name=f"objects {i}", slug=f"r1603o-{uuid.uuid4().hex[:8]}")
            for i in range(2)
        ]
        session.add_all(orgs)
        session.commit()
    with Session(owner) as session:
        org_ids = [r[0] for r in session.execute(text("SELECT id::text FROM organizations")).all()]

    # each organisation's objects, backed up (FTF-1602) into an object-lock target bucket
    source_bucket, target_bucket, src, dst = t1602._setup(client)
    bodies: dict[tuple[str, str], bytes] = {}
    backups: dict[str, dict[str, str]] = {}
    for org in org_ids:
        key_name = f"tenants/{org}/datasets/d1.jsonl"
        body = f'{{"org":"{org}"}}\n'.encode()
        put = client.put_object(source_bucket, key_name, body, retention_headers=dict(t1602.META))
        ref = osb.BlobRef(
            kind="dataset",
            key=key_name,
            version_id=put["version_id"],
            sha256=t1602._sha(body),
            size_bytes=len(body),
            artifact_id="d1",
            organization_id=org,
            shard_index=0,
            shard_count=1,
        )
        record = t1602._backup(src, dst, [ref])
        backups[org] = {"backup_id": record.backup_id, "manifest_sha256": record.manifest_sha256}
        bodies[(org, key_name)] = body

    admin = create_engine(with_database(migration_url, "postgres"), isolation_level="AUTOCOMMIT")
    scratch = f"sovra_ftf1603o_{uuid.uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.exec_driver_sql(f'CREATE DATABASE "{scratch}"')
    restore_dsn = with_database(migration_url, scratch)
    restore_bucket, clean = t1602._clean_bucket(client)
    rid = uuid.uuid4()

    with tempfile.TemporaryDirectory() as tmp:
        record = pgb.create_backup(migration_url, Path(tmp), key, database_name=source_db)
        files = {
            "backup_file": Path(tmp) / f"{record.backup_id}.sql.enc",
            "metadata_file": Path(tmp) / f"{record.backup_id}.metadata.json",
        }
        held_at_object_restore: list[int] = []

        def restore_objects(org: str, entry: dict[str, str]) -> object:
            held_at_object_restore.append(
                len([h for h in ra.read_holds(restore_dsn, rid) if h["state"] == "held"])
            )
            return osb.restore_backup(
                dst,
                clean,
                entry["backup_id"],
                organization_id=org,
                expected_manifest_sha256=entry["manifest_sha256"],
            )

        # C1 first: a missing organisation backup writes nothing to the bucket
        scratch_m = f"sovra_ftf1603om_{uuid.uuid4().hex[:8]}"
        with admin.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{scratch_m}"')
        try:
            ra.restore(
                dsn=with_database(migration_url, scratch_m),
                encryption_key=key,
                database_name=scratch_m,
                object_backups={org_ids[0]: backups[org_ids[0]]},
                restore_id=uuid.uuid4(),
                ports=ra.Ports(restore_objects=restore_objects),
                **files,
            )
            check("C: a missing organisation backup is refused", False)
        except ra.RestoreAutomationError as exc:
            check("C: refused `object_backup_missing`", exc.code == "object_backup_missing")
        check(
            "C: nothing was written to the clean bucket",
            [v for v in t1602._all_keys(client, restore_bucket) if "VersionId" in v] == [],
        )

        result = ra.restore(
            dsn=restore_dsn,
            encryption_key=key,
            database_name=scratch,
            object_backups=backups,
            restore_id=rid,
            ports=ra.Ports(restore_objects=restore_objects),
            **files,
        )
        check(
            "B: RESTORED_PAUSED with every organisation's objects restored",
            result["status"] == "RESTORED_PAUSED" and result["object_restores"] == len(org_ids),
        )
        check(
            "A: every organisation was already held when each object restore started",
            held_at_object_restore == [len(org_ids)] * len(org_ids),
        )
        for (org, key_name), body in bodies.items():
            restored, _ = client.get_object(restore_bucket, key_name)
            check(f"A: {org} object bytes equal the backup", restored == body)

        status = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "restore_automation.py"),
                "restore-status",
                "--dsn",
                restore_dsn,
                "--restore-id",
                str(rid),
            ],
            capture_output=True,
            text=True,
        )
        holds = json.loads(status.stdout)["holds"] if status.returncode == 0 else []
        check(
            "B: `restore-status` reads every hold back as held",
            len(holds) == len(org_ids) and all(h["state"] == "held" for h in holds),
        )
        try:
            ra.restore(
                dsn=restore_dsn,
                encryption_key=key,
                database_name=scratch,
                object_backups=backups,
                restore_id=uuid.uuid4(),
                ports=ra.Ports(restore_objects=restore_objects),
                **files,
            )
            check("C: a second restore into the restored database is refused", False)
        except ra.RestoreAutomationError as exc:
            check(
                "C: a second restore is refused `target_not_clean`", exc.code == "target_not_clean"
            )

    if booted:
        t1602.compose("stop", "s3", check_exit=False)
    if FAILURES:
        print(f"FTF-1603-P1 restore objects real proof: {len(FAILURES)} failed")
        sys.exit(1)
    print("FTF-1603-P1 restore objects real proof: all passed")


if __name__ == "__main__":
    main()
