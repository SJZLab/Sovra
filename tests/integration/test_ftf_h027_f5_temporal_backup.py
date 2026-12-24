#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-H027-F5 -- backups of the Temporal databases inspected for content (H027 C11; §12, §48).

The Temporal server keeps workflow histories in two PostgreSQL databases, `temporal` and
`temporal_visibility` (infra/internal/dependency-inventory.yaml: "backup: Postgres databases
temporal and temporal_visibility"). This proof backs both up through the FTF-1601 tool
(scripts/postgres_backup.py: pg_dump, AES-256 encryption, self-verification), restores them, and
inspects the dumps for content, against the same real Temporal server as FTF-H027-P2 (the pinned
temporalio/auto-setup on Postgres 16, CI job temporal-history-integration):

  B1 a clean workflow (W1, started, signalled and terminated through the codec with a failure
     whose message carries canary C1) and a raw bypass (W2, whose input holds canary C2) are
     written for real.
  B2 both databases are backed up by the FTF-1601 tool; each backup self-verifies and records the
     database's real tables (Temporal's executions and history tables in `temporal`, its
     visibility table in `temporal_visibility`).
  B3 the encrypted backup files hold neither canary in any FTF-0905 encoding.
  B4 the decrypted dumps, rendered to plain SQL, hold W2's canary C2 (positive control: the
     inspection sees the plaintext the store really holds) and W1's canary C1 in NO encoding, with
     complete coverage.
  B5 each backup restores into a fresh database with the same tables and the same row counts as
     the source.
  B6 (ruling 2026-12-18) the pinned temporalio/server image, through the shipped
     infra/internal/temporal/start.sh's archival-off block and the image's own template rendering,
     runs with cluster archival (history, visibility) and the namespace defaults disabled. The
     running placements read the same from their live server (test_internal_placement.py P19,
     test_internal_production.py L26).

Exclusions (the 2026-12-17 ruling, pinned by tests/tasks/test_ftf_h027_f5.py): no dead-letter
queue, Temporal UI or archival export ships. When FTF-0801 runs the product's own workflows, this
proof is re-run over their histories (follow-up in the H027 closure table).

The Temporal Postgres is --pg-dsn, or SOVRA_TEMPORAL_PG_DSN, or (CI) the running postgres service
container found by its POSTGRES_USER=temporal environment and reached at its container address.
A missing server, database or tool FAILS this script, never skips it.

Run as CI does: uv run python3 tests/integration/test_ftf_h027_f5_temporal_backup.py
"""

from __future__ import annotations

import argparse
import atexit
import importlib.util
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

CID = "FTF-H027-F5"
FAILURES: list[str] = []
CHECKS = [0]
DATABASES = ("temporal", "temporal_visibility")
# Tables the Temporal 1.24 Postgres schema creates in each database (the backup must carry them).
EXPECTED_TABLES = {
    "temporal": {"executions", "history_node", "history_tree", "namespaces"},
    "temporal_visibility": {"executions_visibility"},
}


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


p2 = _load("ftf_h027_p2_history", "tests/integration/test_ftf_h027_p2_temporal_history.py")
backup = _load("ftf_1601_postgres_backup", "scripts/postgres_backup.py")


def check(check_id: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {check_id} {description}")


def discover_dsn() -> str:
    """The CI job's postgres service: the container whose environment sets POSTGRES_USER=temporal,
    at its own address on the job's docker network (the service publishes no port)."""
    ids = subprocess.run(
        ["docker", "ps", "--format", "{{.ID}}"], capture_output=True, text=True, check=True
    ).stdout.split()
    for cid in ids:
        inspected = json.loads(
            subprocess.run(
                ["docker", "inspect", cid], capture_output=True, text=True, check=True
            ).stdout
        )[0]
        env = dict(e.split("=", 1) for e in inspected["Config"].get("Env") or [] if "=" in e)
        if env.get("POSTGRES_USER") == "temporal" and env.get("POSTGRES_PASSWORD"):
            networks = inspected["NetworkSettings"]["Networks"]
            address = next((n["IPAddress"] for n in networks.values() if n.get("IPAddress")), None)
            if address:
                return f"postgresql://temporal:{env['POSTGRES_PASSWORD']}@{address}:5432/postgres"
    print(
        f"{CID}: no Temporal postgres found (no --pg-dsn, no SOVRA_TEMPORAL_PG_DSN, no service container) -- FAILING, not skipping"
    )
    sys.exit(1)


def with_database(dsn: str, name: str) -> str:
    head, _, _ = dsn.rpartition("/")
    return f"{head}/{name}"


def psql(dsn: str, sql: str) -> str:
    done = subprocess.run(
        ["psql", backup._libpq_dsn(dsn), "-Atqc", sql], capture_output=True, text=True, timeout=120
    )
    if done.returncode != 0:
        raise RuntimeError(f"psql failed: {done.stderr.strip()[:300]}")
    return done.stdout.strip()


def write_workflows() -> tuple[Any, Any]:
    """W1 clean (C1 only in the codec's refused content and the sanitized failure), W2 raw (C2)."""
    c1, c2 = p2.generate_canary(), p2.generate_canary()
    fields = {"dataset_id": str(uuid.uuid4()), "source_sha256": "0" * 64, "rows": 1}
    w1 = p2.declared_workflow_id(p2.CONTRACT, str(uuid.uuid4()))
    started, _ = p2.call(
        "POST",
        f"/workflows/{w1}",
        p2.build_start_request(
            p2.CONTRACT, w1, str(uuid.uuid4()), fields, {"project_id": str(uuid.uuid4())}
        ),
    )
    terminated, _ = p2.call(
        "POST",
        f"/workflows/{w1}/terminate",
        p2.build_terminate_request(
            p2._Coded(f"row 1: {c1.value}"), correlation_id=str(uuid.uuid4())
        ),
    )
    w2 = p2.declared_workflow_id(p2.CONTRACT, str(uuid.uuid4()))
    raw, _ = p2.call(
        "POST",
        f"/workflows/{w2}",
        {
            "workflowId": w2,
            "workflowType": {"name": "dataset_import"},
            "taskQueue": {"name": "ftf-h027-p2"},
            "identity": "sovra-boundary",
            "requestId": str(uuid.uuid4()),
            "input": {"payloads": [{"example": json.dumps({"text": f"note {c2.value}"})}]},
        },
    )
    status1, history1 = p2.history(w1)
    status2, history2 = p2.history(w2)
    check(
        "B1",
        f"W1 (clean) and W2 (raw bypass) were really written ({started} {terminated} {raw}; histories {status1} {status2})",
        (started, terminated, raw, status1, status2) == (200, 200, 200, 200, 200),
    )
    in1, _ = p2.scan(history1, c1)
    in2, _ = p2.scan(history2, c2)
    check(
        "B1",
        f"...and the server's own histories agree: C1 absent from W1's, C2 present in W2's ({in1}, {in2})",
        not in1 and in2,
    )
    return c1, c2


def plain_sql(dump: Path) -> bytes:
    """A custom-format dump is compressed: render it to plain SQL before any content scan."""
    done = subprocess.run(
        ["pg_restore", "--file", "-", str(dump)], capture_output=True, timeout=300
    )
    if done.returncode != 0:
        raise RuntimeError(f"pg_restore -f - failed: {done.stderr.decode(errors='replace')[:300]}")
    return done.stdout


TEMPORAL_SERVER_IMAGE = (
    "temporalio/server@sha256:16de74d893e813053b82551eb4463c795b368d2029520b4c8fe2e47e1c336bb9"
)


START_MARK = "=====temporal-server start====="


def archival_rendered() -> tuple[dict[str, object], str, str]:
    """B6 (A): the pinned temporalio/server image with the SHIPPED compact start.sh's archival-off
    block, then the image's own entrypoint rendering (dockerize over config_template.yaml), read
    back: the effective config a started server runs with. Then the real `temporal-server` is
    started on it with no reachable database: Temporal validates its config (archival included)
    before any database call, so a config it refuses ends there, and a valid one reaches the
    database step (CI run of #1455 at bdafb181: the two state lines alone were refused)."""
    import yaml

    text = (ROOT / "infra/internal/temporal/start.sh").read_text(encoding="utf-8")
    start = text.index("TEMPORAL_TEMPLATE_SHA256=")
    block = text[start : text.index("\n}\n", start) + 3]
    script = (
        block
        + "disable_archival /etc/temporal/config\n"
        + "mkdir -p /tmp/c\n"
        + "dockerize -template /etc/temporal/config/config_template.yaml:/tmp/c/docker.yaml\n"
        + "cat /tmp/c/docker.yaml\n"
        + f"echo {START_MARK}\n"
        + "timeout 30 temporal-server --root / --config /tmp/c --env docker start 2>&1 | tail -n 40\n"
    )
    env = [
        "-e", "BIND_ON_IP=127.0.0.1", "-e", "TEMPORAL_ADDRESS=127.0.0.1:7233", "-e", "DB=postgres12",
        "-e", "POSTGRES_SEEDS=127.0.0.1", "-e", "POSTGRES_USER=temporal", "-e", "POSTGRES_PWD=unused",
    ]  # fmt: skip
    done = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            *env,
            "--entrypoint",
            "sh",
            TEMPORAL_SERVER_IMAGE,
            "-c",
            script,
        ],
        capture_output=True,
        text=True,
        timeout=600,
    )
    if done.returncode != 0 or START_MARK not in done.stdout:
        return {}, "", done.stderr[-400:]
    rendered, started = done.stdout.split(START_MARK, 1)
    doc = yaml.safe_load(rendered) or {}
    archival = doc.get("archival") or {}
    defaults = (doc.get("namespaceDefaults") or {}).get("archival") or {}
    return (
        {
            "history": (archival.get("history") or {}).get("state"),
            "visibility": (archival.get("visibility") or {}).get("state"),
            "history_read": (archival.get("history") or {}).get("enableRead"),
            "visibility_read": (archival.get("visibility") or {}).get("enableRead"),
            "providers": [
                k for k in ("history", "visibility") if (archival.get(k) or {}).get("provider")
            ],
            "namespace_history": (defaults.get("history") or {}).get("state"),
            "namespace_visibility": (defaults.get("visibility") or {}).get("state"),
        },
        started,
        "",
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pg-dsn", default=os.environ.get("SOVRA_TEMPORAL_PG_DSN"))
    options = parser.parse_args()
    dsn = options.pg_dsn or discover_dsn()
    p2.wait_ready()
    c1, c2 = write_workflows()
    key = secrets.token_hex(32)
    work = Path(tempfile.mkdtemp(prefix="ftfh027f5-"))
    # The decrypted dumps live here: removed however the run ends (a failure or an exception too).
    atexit.register(shutil.rmtree, work, True)
    plain: dict[str, bytes] = {}
    for database in DATABASES:
        source = with_database(dsn, database)
        record = backup.create_backup(source, work / database, key, database_name=database)
        meta = work / database / f"{record.backup_id}.metadata.json"
        cipher = work / database / f"{record.backup_id}.sql.enc"
        check(
            "B2",
            f"{database}: the FTF-1601 backup self-verified and records Temporal's tables ({sorted(set(record.tables) & EXPECTED_TABLES[database])})",
            cipher.is_file()
            and meta.is_file()
            and record.plaintext_sha256 != record.ciphertext_sha256
            and EXPECTED_TABLES[database] <= set(record.tables),
        )
        encrypted = cipher.read_bytes()
        for label, marker in (("C1", c1), ("C2", c2)):
            found, complete = p2.scan(encrypted, marker)
            check(
                "B3",
                f"{database}: the encrypted backup holds no {label} in any encoding ({found}, coverage {complete})",
                not found and complete,
            )
        dump = work / database / "dump.custom"
        backup.decrypt_file(cipher, dump, key)
        plain[database] = plain_sql(dump)
        dump.unlink()
        restored = f"ftfh027f5_{database}_{uuid.uuid4().hex[:8]}"
        psql(dsn, f'CREATE DATABASE "{restored}"')
        try:
            target = with_database(dsn, restored)
            result = backup.restore_backup(target, cipher, meta, key, database_name=restored)
            source_counts = {
                t: int(psql(source, f'SELECT count(*) FROM "{t}"'))
                for t in sorted(EXPECTED_TABLES[database])
            }
            restored_counts = {
                t: result.row_counts.get(t) for t in sorted(EXPECTED_TABLES[database])
            }
            check(
                "B5",
                f"{database}: restored into a fresh database with the same tables and row counts ({restored_counts} vs {source_counts})",
                result.restoration_validated
                and set(record.tables) <= set(result.tables_restored)
                and restored_counts == source_counts,
            )
        finally:
            psql(dsn, f'DROP DATABASE IF EXISTS "{restored}" WITH (FORCE)')
    both = plain["temporal"] + plain["temporal_visibility"]
    found2, _ = p2.scan(both, c2)
    check(
        "B4",
        "the decrypted dumps hold W2's canary C2: the inspection sees the plaintext the store holds (positive control)",
        found2,
    )
    found1, complete1 = p2.scan(both, c1)
    check(
        "B4",
        f"the decrypted dumps hold W1's canary C1 in no encoding, coverage complete ({found1}, {complete1})",
        not found1 and complete1,
    )
    check(
        "B4",
        f"the dumps are real: the history table's rows are in them ({len(plain['temporal'])} bytes)",
        b"history_node" in plain["temporal"]
        and b"executions_visibility" in plain["temporal_visibility"],
    )
    states, started, error = archival_rendered()
    check(
        "B6",
        f"the pinned Temporal server image, through the shipped start.sh's archival-off block and its own template rendering, has archival disabled: cluster history and visibility (read off, no provider) and the namespace defaults ({states or error})",
        bool(states)
        and {
            states[k]
            for k in ("history", "visibility", "namespace_history", "namespace_visibility")
        }
        == {"disabled"}
        and states["history_read"] is False
        and states["visibility_read"] is False
        and states["providers"] == [],
    )
    check(
        "B6",
        f"...and the real temporal-server accepts that config: it passes config validation and stops only at the (absent) database ({started.strip().splitlines()[-1][:160] if started.strip() else error})",
        bool(started)
        and "config validation error" not in started
        and ("dial tcp" in started or "connection refused" in started),
    )
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{CID}: {len(FAILURES)} of {CHECKS[0]} check(s) failed")
        sys.exit(1)
    print(
        f"{CID} Temporal backups through FTF-1601, inspected and restored: all {CHECKS[0]} checks passed"
    )


if __name__ == "__main__":
    main()
