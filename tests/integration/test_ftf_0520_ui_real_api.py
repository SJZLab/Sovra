#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-0520-P1 UI -- the real dataset report against the REAL read routers on PostgreSQL 16.

`apps/web/tests/ftf_0520.spec.ts` drives the report against a route-table `fetch`. This suite
mounts every router the report reads -- datasets (FTF-0501), upload sessions (FTF-0501), dataset
sources (FTF-0500), quality (FTF-0516), mappings (FTF-H011), split manifests (FTF-0519), review
queues and exports (FTF-R006) -- on a real uvicorn server over PostgreSQL 16 as the restricted
`sovra_app` role, seeds real datasets, quality reports and a split proposal through the real
stores (the FTF-0519 helpers), then runs `apps/web/tests/real_api/ftf_0520_ui_real_api.realapi.ts`
(Vitest + jsdom, the real component and real `fetch`) against it:

R1  a training dataset with a clean report in a proposed split: every count and hash on screen is
    the database's (checked again here, independently); the split reads Validation required
R2  no quality report recorded: Validation required, and still after a reload
R3  the source connection revoked after the upload: Blocked -- the source connection is revoked
R4  a report with blocking issues: Blocked with the database's blocking count
R5  ml_engineer: the held-out dataset is the same 404 as a missing one; on R1's split the
    final_qualification group count reads Hidden for your role
R6  another organization's dataset under this organization's path: 404, nothing shown

The report only reads: afterwards this file checks that no table the report's routes own gained or
changed a row while it ran.

Requires SOVRA_DATABASE_URL (migration owner), SOVRA_APP_DB_PASSWORD, and Node with
`pnpm install` done.
Run: python3 tests/integration/test_ftf_0520_ui_real_api.py
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))

from fastapi import FastAPI  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from test_ftf_0516_p1_quality_issues import _extra  # noqa: E402
from test_ftf_0519_p1_split_manifests import (  # noqa: E402
    Env,
    _alembic,
    _app_role_url,
    _required_env,
    seed,
)
from test_ftf_0519_routes_postgres import Fixture, running_app  # noqa: E402

from app.auth.rbac_middleware import Role  # noqa: E402
from app.datasets.dataset_mapping_routes import build_dataset_mapping_router  # noqa: E402
from app.datasets.dataset_quality_routes import build_dataset_quality_router  # noqa: E402
from app.datasets.dataset_routes import build_dataset_router  # noqa: E402
from app.datasets.dataset_source_connection_routes import (  # noqa: E402
    build_dataset_source_connection_router,
)
from app.datasets.dataset_split_manifest_routes import (  # noqa: E402
    build_dataset_split_manifest_router,
)
from app.datasets.direct_object_storage_upload_routes import (  # noqa: E402
    build_direct_upload_router,
)
from app.reviews.review_export_routes import build_review_export_router  # noqa: E402
from app.reviews.review_queue_routes import build_review_queue_router  # noqa: E402

CID = "FTF-0520-UI-F"

# CI-SELECT-1: what this job's UI run exercises, in the dotted form scripts/ci_policy.py
# `select_jobs` reads, so that a change to a shared web module (components/ui, a strings table, a
# sibling the component imports) selects this job, not only a change to dataset_report_ui
# itself. The run renders the real component (jsdom, not the Next pages), so pages and lib are not
# named. The selector's module regex stops at a hyphen, so a component under a hyphenated package
# cannot be named more narrowly than apps.web.components.
EXERCISES = ("apps.web.components",)
FAILURES: list[str] = []
OWNED_TABLES = (
    "datasets",
    "dataset_upload_sessions",
    "dataset_source_connections",
    "dataset_quality_reports",
    "dataset_quality_issues",
    "dataset_mappings",
    "dataset_split_manifests",
    "dataset_split_manifest_roles",
    "dataset_split_manifest_sources",
    "review_queues",
    "review_exports",
    "audit_events",
)


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def table_fingerprint(env: Env) -> dict[str, str]:
    out: dict[str, str] = {}
    for table in OWNED_TABLES:
        exists = env.scalar("SELECT to_regclass(:t) IS NOT NULL", t=f"public.{table}")
        check(f"the fingerprinted table {table} exists", bool(exists))
        if not exists:
            continue
        out[table] = str(
            env.scalar(
                f"SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) FROM {table} t"
            )
        )
    return out


def main() -> None:
    migration_url = _required_env("SOVRA_DATABASE_URL")
    app_password = _required_env("SOVRA_APP_DB_PASSWORD")
    migrated = _alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head ({migrated.stdout}{migrated.stderr})", migrated.returncode == 0)
    if migrated.returncode != 0:
        return _finish()

    env = Env()
    env.owner = create_engine(migration_url)
    app_engine = create_engine(_app_role_url(migration_url, app_password))
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    seed(env)

    # ---- R1 / R5: four real sources, a clean report each, one proposed split ------------------
    w = env.world("ui0520")
    train = env.dataset(w, "ui0520-train", "training", 60)
    val = env.dataset(w, "ui0520-val", "validation", 20)
    dev = env.dataset(w, "ui0520-dev", "candidate_development", 6)
    held = env.dataset(w, "ui0520-held", "held_out_evaluation", 6)
    manifest, error = env.propose(w, "ui0520-split", [train, val, dev, held])
    check(f"R1: the split proposal is stored: {error!r}", error is None and manifest is not None)
    if manifest is None:
        return _finish()
    manifest_id = env.scalar(
        "SELECT id FROM dataset_split_manifests WHERE project_id=:p ORDER BY created_at DESC LIMIT 1",
        p=w.project_id,
    )

    # ---- R2: no report; R3: revoked source; R4: blocking issues -------------------------------
    # No approved mapping: the page's "no mapping" state is proven here (FTF-0513-F1b: every
    # split source, the training dataset of R1 included, has its own approved mapping).
    pending = env.dataset(w, "ui0520-pending", "training", 6, report=False, mapped=False)
    revoked = env.dataset(w, "ui0520-revoked", "training", 6, connection="train")
    env.execute(
        "UPDATE dataset_source_connections SET connection_status='revoked', revoked_at=now() WHERE id=:c",
        c=w.conns["train"],
    )
    blocking = env.dataset(w, "ui0520-blocking", "training", 6, report=False)
    # Two extra warnings, so the blocking, warning and issue counts all differ (a swapped field reddens).
    env.quality(
        w,
        blocking,
        clean=False,
        extra=(_extra("ui0520_warn_a", (0,)), _extra("ui0520_warn_b", (1,))),
    )

    # ---- R6: a dataset of the other organization ----------------------------------------------
    w2 = env.world("ui0520-foreign", org=2)
    foreign = env.dataset(w2, "ui0520-foreign", "training", 6)

    def db_report(dataset_id: Any) -> dict[str, Any] | None:
        row = env.rows(
            "SELECT report_sha256, issue_count, blocking_count, warning_count FROM dataset_quality_reports "
            "WHERE dataset_id=:d ORDER BY report_seq DESC LIMIT 1",
            d=dataset_id,
        )
        if not row:
            return None
        r = row[0]
        return {"sha": r[0], "issues": r[1], "blocking": r[2], "warnings": r[3]}

    roles = {
        r[0]: {"records": r[1], "groups": r[2], "sha": r[3]}
        for r in env.rows(
            "SELECT role, record_count, group_count, role_sha256 FROM dataset_split_manifest_roles "
            "WHERE manifest_id=:m",
            m=manifest_id,
        )
    }
    manifest_sha = env.scalar(
        "SELECT split_manifest_sha256 FROM dataset_split_manifests WHERE id=:m", m=manifest_id
    )
    check(f"R1: four role rows in the database (got {sorted(roles)})", len(roles) == 4)
    check(
        "R4: the blocking dataset's report has blocking issues",
        (db_report(blocking.id) or {}).get("blocking", 0) > 0,
    )

    seeds = {
        "org": str(env.org1),
        "project": str(w.project_id),
        "train": {
            "id": str(train.id),
            "name": train.name,
            "version": train.version,
            "sha": train.verified_sha256,
            "size": train.verified_size_bytes,
            "upload": str(train.upload_session_id),
            "report": db_report(train.id),
            "mapping": {
                key: value
                for key, value in zip(
                    ("version", "sha", "approvedBy"),
                    env.rows(
                        "SELECT mapping_version, mapping_sha256, approved_by FROM dataset_mappings "
                        "WHERE dataset_id=:d AND status='approved'",
                        d=train.id,
                    )[0],
                    strict=True,
                )
            },
        },
        "manifest": {"id": str(manifest_id), "sha": manifest_sha, "roles": roles},
        "held": str(held.id),
        "pending": str(pending.id),
        "revoked": str(revoked.id),
        "blocking": {"id": str(blocking.id), "report": db_report(blocking.id)},
        "foreign": str(foreign.id),
    }

    fx = Fixture(env.org1, env.org2)
    app = FastAPI()
    for router in (
        build_dataset_router(
            env.factory, principal_resolver=fx.principal_resolver, role_lookup=fx.role_lookup
        ),
        build_direct_upload_router(
            env.factory, principal_resolver=fx.principal_resolver, role_lookup=fx.role_lookup
        ),
        build_dataset_source_connection_router(
            env.factory, principal_resolver=fx.principal_resolver, role_lookup=fx.role_lookup
        ),
        build_dataset_quality_router(
            env.factory, principal_resolver=fx.principal_resolver, role_lookup=fx.role_lookup
        ),
        build_dataset_mapping_router(
            env.factory, principal_resolver=fx.principal_resolver, role_lookup=fx.role_lookup
        ),
        build_dataset_split_manifest_router(
            env.factory, principal_resolver=fx.principal_resolver, role_lookup=fx.role_lookup
        ),
        build_review_queue_router(
            env.factory, principal_resolver=fx.principal_resolver, role_lookup=fx.role_lookup
        ),
        build_review_export_router(
            env.factory, principal_resolver=fx.principal_resolver, role_lookup=fx.role_lookup
        ),
    ):
        app.include_router(router)

    before = table_fingerprint(env)
    with running_app(app) as base:
        run_env = dict(os.environ)
        run_env.update(
            {
                "FTF_0520_UI_API_BASE": base,
                "FTF_0520_UI_SEEDS": json.dumps(seeds),
                "FTF_0520_UI_PRINCIPAL_ADMIN": Fixture.header("org1", Role.WORKSPACE_ADMIN),
                "FTF_0520_UI_PRINCIPAL_ML": Fixture.header("org1", Role.ML_ENGINEER),
            }
        )
        ran = subprocess.run(
            [
                "pnpm",
                "exec",
                "vitest",
                "run",
                "--reporter=verbose",
                "--config",
                "vitest.real-api.config.ts",
                "ftf_0520_ui_real_api",
            ],
            cwd=ROOT,
            env=run_env,
            capture_output=True,
            text=True,
            timeout=900,
        )
        print(ran.stdout[-8000:])
        print(ran.stderr[-3000:])
        check(f"the Vitest real-API run exits 0 (got {ran.returncode})", ran.returncode == 0)
        plain = re.sub(r"\x1b\[[0-9;]*m", "", ran.stdout)
        for name in ("R1", "R2", "R3", "R4", "R5", "R6"):
            check(
                f"the Vitest run executed and passed {name}",
                re.search(rf"✓.*\b{name} real\b", plain) is not None,
            )
    after = table_fingerprint(env)
    for table, digest in before.items():
        check(f"the report wrote nothing to {table}", after.get(table) == digest)

    app_engine.dispose()
    env.owner.dispose()
    _finish()


def _finish() -> None:
    if FAILURES:
        print(f"FTF-0520 UI real API (PG16): {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print("FTF-0520 UI real API (PG16): all checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
