#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,misc,assignment,no-untyped-call"
# ruff: noqa: E501
"""FTF-1006-P2a real proof: `model_versions.tool_call_parser` (migration 0062) on a live
PostgreSQL 16, read and written as `sovra_app` with row-level security on.

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
  uv run --no-sync python3 tests/integration/test_ftf_1006_p2a_tool_call_parser.py

- migration: upgrade head, downgrade to 0061 and back run cleanly on a database with no recorded
  parser; the column comes and goes; exactly one head;
- access control unchanged (Law 18): `model_versions` keeps ENABLE + FORCE row-level security and
  its one `tenant_isolation` policy; `sovra_app` keeps SELECT and INSERT and has no UPDATE on the
  new column (a recorded parser cannot be rewritten by the application);
- the CHECK, as `sovra_app` inside its own tenant: every pinned parser name and NULL are accepted;
  a parser that is not pinned, an empty text and a differently cased name are refused by
  `ck_model_versions_tool_call_parser`;
- tenant isolation: another organization cannot read a version's parser, cannot insert a version
  carrying one into this organization, and with no tenant context nothing is visible;
- the recorded parser reaches the ORM read path (`ModelVersion.tool_call_parser`) as `sovra_app`;
- downgrade is refused while a parser is recorded, leaving the schema at head.
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path[:0] = [str(ROOT), str(API_ROOT), str(ROOT / "tests" / "tasks")]

from sqlalchemy import create_engine, select, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.model_versions.model_version_schema import ModelVersion  # noqa: E402
from app.model_versions.tool_call_parser import TOOL_CALL_PARSERS  # noqa: E402


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


p2i = _load("ftf1003p2i_for_1006p2a", "tests/integration/test_ftf_1003_p2_serving.py")

CID = "FTF-1006-P2a-INTEGRATION"
FAILURES: list[str] = []
CHECKS = [0]
TABLE = "model_versions"
COLUMN = "tool_call_parser"
CHECK_NAME = "ck_model_versions_tool_call_parser"
HEAD = "0062_tool_call_parser"
PARENT = "0061_ingestion_cancel"
COUNTER = [5000]


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def column_type(owner: Any) -> str | None:
    with owner.connect() as conn:
        return conn.execute(
            text(
                "SELECT data_type || '(' || character_maximum_length || ') nullable=' || is_nullable "
                "FROM information_schema.columns WHERE table_name = :t AND column_name = :c"
            ),
            {"t": TABLE, "c": COLUMN},
        ).scalar_one_or_none()


def version_num(owner: Any) -> str:
    with owner.connect() as conn:
        return str(conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one())


def recorded(owner: Any) -> int:
    """Rows with a parser, across every tenant (the owner's FORCE is lifted for the count)."""
    with owner.begin() as conn:
        conn.execute(text(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY"))
        try:
            return int(
                conn.execute(
                    text(f"SELECT count(*) FROM {TABLE} WHERE {COLUMN} IS NOT NULL")
                ).scalar_one()
            )
        finally:
            conn.execute(text(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY"))


def migration(migration_url: str, owner: Any) -> None:
    up = p2i._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head runs cleanly\n{up.stderr[-1500:]}", up.returncode == 0)
    if up.returncode != 0:
        return
    heads = p2i._alembic(["heads"], migration_url).stdout
    history = p2i._alembic(["history"], migration_url).stdout
    check(
        f"exactly one head, with 0062 directly on 0061 ({heads.strip()!r})",
        heads.count("(head)") == 1 and f"{PARENT} -> {HEAD}" in history,
    )
    check(
        f"the column is nullable text ({column_type(owner)})",
        column_type(owner) == "character varying(32) nullable=YES",
    )
    if recorded(owner):
        check(
            "the downgrade round trip needs a database with no recorded parser (reused database)",
            False,
        )
        return
    down = p2i._alembic(["downgrade", PARENT], migration_url)
    gone = column_type(owner)
    with owner.connect() as conn:
        check_gone = conn.execute(
            text("SELECT count(*) FROM pg_constraint WHERE conname = :n"), {"n": CHECK_NAME}
        ).scalar_one()
    again = p2i._alembic(["upgrade", "head"], migration_url)
    check(
        f"downgrade to 0061 drops the column and the CHECK; upgrade brings them back ({down.returncode}, {gone}, {check_gone}, {again.returncode})",
        down.returncode == 0
        and gone is None
        and check_gone == 0
        and again.returncode == 0
        and column_type(owner) == "character varying(32) nullable=YES"
        and version_num(owner) == p2i._alembic(["heads"], migration_url).stdout.split()[0],
    )


def access_control(owner: Any) -> None:
    with owner.connect() as conn:
        flags = conn.execute(
            text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t"),
            {"t": TABLE},
        ).one()
        check(
            f"model_versions keeps row-level security ENABLED and FORCED ({tuple(flags)})",
            flags[0] is True and flags[1] is True,
        )
        policies = conn.execute(
            text("SELECT policyname, cmd, qual, with_check FROM pg_policies WHERE tablename = :t"),
            {"t": TABLE},
        ).all()
        check(
            f"its one policy is tenant_isolation on the organization, for reads and writes ({[p[0] for p in policies]})",
            len(policies) == 1
            and policies[0][0] == "tenant_isolation"
            and policies[0][1] == "ALL"
            and "app.current_organization_id" in policies[0][2]
            and "app.current_organization_id" in (policies[0][3] or policies[0][2]),
        )
        privileges = {
            p: conn.execute(
                text("SELECT has_column_privilege('sovra_app', :t, :c, :p)"),
                {"t": TABLE, "c": COLUMN, "p": p},
            ).scalar_one()
            for p in ("SELECT", "INSERT", "UPDATE")
        }
        check(
            f"sovra_app can read and insert the column and cannot update it ({privileges})",
            privileges == {"SELECT": True, "INSERT": True, "UPDATE": False},
        )
        definition = conn.execute(
            text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": CHECK_NAME},
        ).scalar_one_or_none()
        check(
            f"the CHECK names NULL and exactly the pinned parsers ({definition})",
            definition is not None
            and "IS NULL" in definition
            and all(f"'{parser}'" in definition for parser in TOOL_CALL_PARSERS)
            and definition.count("'::") == len(TOOL_CALL_PARSERS),
        )


def insert(
    session: Any, org: Any, project: Any, artifact: Any, digest: str, parser: object
) -> uuid.UUID:
    COUNTER[0] += 1
    vid = uuid.uuid4()
    session.execute(
        text(
            "INSERT INTO model_versions (id, organization_id, project_id, version_number, import_kind, origin, "
            "trainable_artifact_id, weights_digest, base_model_revision, created_by, tool_call_parser) "
            "VALUES (:id, :o, :p, :n, 'full_weight', 'imported_weights', :a, :d, 'a1b2c3d4e5f6', 'seed', :parser)"
        ),
        {
            "id": str(vid),
            "o": str(org),
            "p": str(project),
            "n": COUNTER[0],
            "a": str(artifact),
            "d": digest,
            "parser": parser,
        },
    )
    return vid


def refused_by(run: Any) -> str | None:
    try:
        run()
    except DBAPIError as exc:
        return str(getattr(exc.orig, "diag", None) and exc.orig.diag.constraint_name or exc.orig)
    return None


def as_app(factory: Any, owner: Any, ids: dict[str, Any]) -> None:
    ctx1, ctx2 = TenantContext(ids["org1"]), TenantContext(ids["org2"])
    with owner.connect() as conn:
        artifact1 = conn.execute(
            text("SELECT trainable_artifact_id FROM model_versions WHERE id = :v"),
            {"v": str(ids["approved"])},
        ).scalar_one_or_none()
    if artifact1 is None:
        # the owner is under FORCE too: read the seeded artifact as the tenant
        with tenant_scoped_session_for(factory, ctx1) as s:
            artifact1 = s.execute(
                text("SELECT trainable_artifact_id FROM model_versions WHERE id = :v"),
                {"v": str(ids["approved"])},
            ).scalar_one()
    digest = ids["digest"]
    written: dict[str, uuid.UUID] = {}
    for parser in (*TOOL_CALL_PARSERS, None):
        with tenant_scoped_session_for(factory, ctx1) as s:
            written[str(parser)] = insert(s, ids["org1"], ids["p1"], artifact1, digest, parser)
    with tenant_scoped_session_for(factory, ctx1) as s:
        rows = {
            str(v.tool_call_parser): v.id
            for v in s.execute(
                select(ModelVersion).where(ModelVersion.id.in_(list(written.values())))
            ).scalars()
        }
    check(
        f"as sovra_app in its tenant: every pinned parser and NULL are stored and read back through the ORM ({sorted(rows)})",
        rows == written,
    )
    for bad in ("pythonic", "", "Hermes", "hermes ", "hermes,mistral"):

        def attempt(value: str = bad) -> None:
            with tenant_scoped_session_for(factory, ctx1) as s:
                insert(s, ids["org1"], ids["p1"], artifact1, digest, value)

        got = refused_by(attempt)
        check(
            f"as sovra_app: parser {bad!r} is refused by the CHECK ({got})",
            got == CHECK_NAME,
        )

    def rewrite() -> None:
        with tenant_scoped_session_for(factory, ctx1) as s:
            s.execute(
                text("UPDATE model_versions SET tool_call_parser = 'mistral' WHERE id = :v"),
                {"v": str(written["hermes"])},
            )

    got = refused_by(rewrite)
    check(
        f"as sovra_app: a recorded parser cannot be rewritten ({got})",
        got is not None and "permission denied" in got,
    )
    # tenant isolation
    with tenant_scoped_session_for(factory, ctx2) as s:
        seen = s.execute(
            text("SELECT count(*) FROM model_versions WHERE id = ANY(:ids)"),
            {"ids": [str(v) for v in written.values()]},
        ).scalar_one()
        parsers = s.execute(
            text("SELECT count(*) FROM model_versions WHERE tool_call_parser IS NOT NULL")
        ).scalar_one()
    check(
        f"another organization reads none of these versions and no parser at all ({seen}, {parsers})",
        seen == 0 and parsers == 0,
    )

    def cross_insert() -> None:
        with tenant_scoped_session_for(factory, ctx2) as s:
            insert(s, ids["org1"], ids["p1"], artifact1, digest, "hermes")

    got = refused_by(cross_insert)
    check(
        f"another organization cannot insert a version with a parser into this one ({got})",
        got is not None and "row-level security" in got,
    )
    with factory() as s:
        visible = s.execute(text("SELECT count(*) FROM model_versions")).scalar_one()
    check(f"with no tenant context nothing is visible ({visible})", visible == 0)


def downgrade_guard(migration_url: str, owner: Any) -> None:
    before = version_num(owner)
    down = p2i._alembic(["downgrade", PARENT], migration_url)
    check(
        f"downgrade with a recorded parser is refused and leaves the schema where it was ({down.returncode}, {version_num(owner)})",
        down.returncode != 0
        and "model_versions_tool_call_parser_present" in down.stderr
        and version_num(owner) == before
        and column_type(owner) == "character varying(32) nullable=YES",
    )
    with owner.connect() as conn:
        forced = conn.execute(
            text("SELECT relforcerowsecurity FROM pg_class WHERE relname = :t"), {"t": TABLE}
        ).scalar_one()
    check("after the refused downgrade row-level security is still FORCED", forced is True)


def main() -> None:
    migration_url = p2i._required_env("SOVRA_DATABASE_URL")
    app_password = p2i._required_env("SOVRA_APP_DB_PASSWORD")
    owner = create_engine(migration_url)
    migration(migration_url, owner)
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    access_control(owner)
    factory = sessionmaker(bind=create_engine(p2i._app_role_url(migration_url, app_password)))
    fx = p2i.p1.Fixture()
    try:
        ids = p2i.seed(owner, fx)
        ids["digest"] = fx.artifact.registry_weights_digest
        as_app(factory, owner, ids)
        downgrade_guard(migration_url, owner)
    finally:
        fx.close()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    _ = Session
    main()
