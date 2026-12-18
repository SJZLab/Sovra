# ruff: noqa: E501
"""FTF-1008-P1 -- the staging record, without a database (its behaviour on PostgreSQL is
tests/integration/test_ftf_1008_p1_staging_record.py).

  A  `transition_staging` refuses every pair outside the chain, a code where none belongs or a
     missing one, smoke evidence anywhere but `qualified` and a malformed code or digest, before
     any statement runs.
  B  `create_staging` reads the deployment and the binding in this organization, refuses a
     missing one, a binding of another deployment, an unregistered binding and a deployment
     without its own engine key, copies their identity into a `created` row, maps the live index to
     `staging_in_use` and the guard's identity refusal to `identity_mismatch`, and audits.
  C  the statements: every read and the conditional UPDATE are scoped to this organization (and
     the observed state); a refused transition is `transition_refused`, a lost race
     `state_changed`; each step is audited.
  D  `staging_still_valid` answers each drift with its reason, and `(True, None)` only when
     nothing drifted.
  E  migration 0073 (offline SQL): the table's columns and constraints exactly, no approval,
     canary or production state, the live index, the guard's identity columns and transitions,
     the grants (no DELETE), ENABLE + FORCE row-level security with one tenant policy, and a
     downgrade that refuses while a staging is live.

Run: python3 tests/tasks/test_ftf_1008_p1.py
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
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api")]

from sqlalchemy.dialects import postgresql  # noqa: E402
from sqlalchemy.exc import DBAPIError, IntegrityError  # noqa: E402

from app.db.tenant_context import TenantContext  # noqa: E402
from app.serving import deployment_staging_store as staging_store  # noqa: E402
from app.serving.serving_deployment_store import ServingDeploymentActor  # noqa: E402

CRITERION = "FTF-1008-P1"
FAILURES: list[str] = []
ds: Any = staging_store  # bound untyped: the proof swaps module functions for recording doubles
ORG = uuid.uuid4()
CTX = TenantContext(organization_id=ORG)
ACTOR = ServingDeploymentActor(actor_type="worker", actor_id="staging", request_id="r-1008")
SMOKE = "ab" * 32


def check(description: str, condition: object) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


def render(statement: Any) -> str:
    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


class Result:
    def __init__(self, value: Any = None, rowcount: int = 1) -> None:
        self.value = value
        self.rowcount = rowcount

    def scalar_one_or_none(self) -> Any:
        return self.value


class Session:
    def __init__(self, flush_error: Exception | None = None) -> None:
        self.added: list[Any] = []
        self.flush_error = flush_error
        self.nested = 0

    @contextlib.contextmanager
    def begin_nested(self) -> Iterator[None]:
        self.nested += 1
        yield

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def flush(self) -> None:
        if self.flush_error is not None:
            raise self.flush_error


@contextlib.contextmanager
def doubles(results: list[Any]) -> Iterator[tuple[list[tuple[Any, Any]], list[dict[str, Any]]]]:
    """Replace the store's statement runner and audit writer; `results` answer the statements in
    order (an exception is raised instead of returned)."""
    ran: list[tuple[Any, Any]] = []
    audits: list[dict[str, Any]] = []
    queue = list(results)

    def execute(session: Any, organization_id: Any, statement: Any) -> Any:
        ran.append((organization_id, statement))
        answer = queue.pop(0) if queue else Result()
        if isinstance(answer, Exception):
            raise answer
        return answer

    def audit(session: Any, **fields: Any) -> None:
        audits.append(fields)

    saved = (ds.execute_tenant_scoped, ds.write_audit_event)
    ds.execute_tenant_scoped, ds.write_audit_event = execute, audit
    try:
        yield ran, audits
    finally:
        ds.execute_tenant_scoped, ds.write_audit_event = saved


def code_of(fn: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except ds.DeploymentStagingError as exc:
        return exc.code


def db_error(cls: type, message: str) -> Exception:
    return cls("SQL", {}, Exception(message))


# --- A ---------------------------------------------------------------------------------------------


def part_a_validation() -> None:
    allowed = {
        ("created", "staging", None, None),
        ("staging", "qualified", None, SMOKE),
        ("staging", "failed", "smoke_failed", None),
        ("staging", "blocked", "gateway_unavailable", None),
        ("qualified", "withdrawn", None, None),
    }
    states = (*ds.STATES, "approval_pending", "approved", "canary_5", "production", "")
    refused_all = True
    for observed in states:
        for new in states:
            for code in (None, "smoke_failed"):
                for evidence in (None, SMOKE):
                    if (observed, new, code, evidence) in allowed or (
                        (observed, new) in {("staging", "failed"), ("staging", "blocked")}
                        and code is not None
                        and evidence is None
                    ):
                        continue
                    with doubles([]) as (ran, _audits):
                        got = code_of(
                            ds.transition_staging, Session(), CTX, ACTOR, staging_id=uuid.uuid4(),
                            observed=observed, state=new, failure_code=code,
                            smoke_evidence_sha256=evidence,
                        )  # fmt: skip
                    if got != "invalid_request" or ran:
                        refused_all = False
                        print(
                            f"    not refused: {observed} -> {new} code={code} evidence={evidence}: {got}"
                        )
    check(
        "A: every pair outside the chain, and every misplaced or missing code or evidence, is invalid_request before any statement",
        refused_all,
    )
    for label, kwargs in (
        (
            "an upper-case code",
            {"observed": "staging", "state": "failed", "failure_code": "Smoke_failed"},
        ),
        (
            "a code with a space",
            {"observed": "staging", "state": "blocked", "failure_code": "smoke failed"},
        ),
        (
            "a short evidence digest",
            {"observed": "staging", "state": "qualified", "smoke_evidence_sha256": "ab" * 31},
        ),
        (
            "an upper-case evidence digest",
            {"observed": "staging", "state": "qualified", "smoke_evidence_sha256": "AB" * 32},
        ),
    ):
        with doubles([]) as (ran, _audits):
            got = code_of(
                ds.transition_staging, Session(), CTX, ACTOR, staging_id=uuid.uuid4(), **kwargs
            )
        check(f"A: {label} is invalid_request, nothing run", got == "invalid_request" and ran == [])
    check(
        "A: the store's states are the staging prefix only (no approval, canary or production)",
        ds.STATES == ("created", "staging", "qualified", "failed", "blocked", "withdrawn")
        and ds.LIVE_STATES == ("created", "staging", "qualified"),
    )


# --- B ---------------------------------------------------------------------------------------------


def deployment(**over: Any) -> Any:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(), "project_id": uuid.uuid4(), "model_version_id": uuid.uuid4(),
        "serving_config_sha256": "1" * 64, "weights_digest": "sha256:" + "2" * 64,
        "serving_provider": "local_nvidia", "vllm_version": "0.11.0",
        "engine_key_ref": "openbao://kv/serving/deployments/d/key", "state": "ready",
    }  # fmt: skip
    fields.update(over)
    return SimpleNamespace(**fields)


def binding(deployment_id: uuid.UUID, **over: Any) -> Any:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(), "deployment_id": deployment_id, "alias": "staging/acme-1",
        "gateway_model_id": "sovra-b", "state": "registered",
    }  # fmt: skip
    fields.update(over)
    return SimpleNamespace(**fields)


def part_b_create() -> None:
    d = deployment()
    b = binding(d.id)
    session = Session()
    with doubles([Result(d), Result(b)]) as (ran, audits):
        made = ds.create_staging(session, CTX, ACTOR, deployment_id=d.id, binding_id=b.id)
    reads = [render(s) for _o, s in ran]
    check(
        "B: the deployment and the binding are read in this organization, by id",
        len(reads) == 2
        and all(o == ORG for o, _s in ran)
        and f"serving_deployments.organization_id = '{ORG}'" in reads[0]
        and f"serving_deployments.id = '{d.id}'" in reads[0]
        and f"gateway_alias_bindings.organization_id = '{ORG}'" in reads[1]
        and f"gateway_alias_bindings.id = '{b.id}'" in reads[1],
    )
    check(
        "B: the staging copies their identity, starts created, and is added in a savepoint",
        session.added == [made]
        and session.nested == 1
        and (
            made.organization_id, made.project_id, made.model_version_id, made.serving_deployment_id,
            made.gateway_alias_binding_id, made.alias, made.gateway_model_id, made.serving_config_sha256,
            made.weights_digest, made.serving_provider, made.vllm_version, made.engine_key_ref, made.state,
            made.failure_code, made.smoke_evidence_sha256, made.created_by,
        )
        == (
            ORG, d.project_id, d.model_version_id, d.id, b.id, b.alias, b.gateway_model_id,
            d.serving_config_sha256, d.weights_digest, d.serving_provider, d.vllm_version,
            d.engine_key_ref, "created", None, None, "worker:staging",
        ),
    )  # fmt: skip
    check(
        "B: the creation is audited, content-free",
        audits
        == [
            {
                "organization_id": ORG, "actor_type": "worker", "actor_id": "staging",
                "action": "deployment_staging.created", "resource_type": "deployment_staging",
                "resource_id": str(made.id), "request_id": "r-1008",
            }
        ],
    )  # fmt: skip
    for label, answers, expected in (
        ("a missing deployment", [Result(None), Result(b)], "not_found"),
        ("a missing binding", [Result(d), Result(None)], "not_found"),
        (
            "a binding of another deployment",
            [Result(d), Result(binding(uuid.uuid4()))],
            "binding_not_of_deployment",
        ),
        (
            "a binding without a gateway model id",
            [Result(d), Result(binding(d.id, gateway_model_id=None))],
            "binding_not_registered",
        ),
        (
            "a deployment without its own engine key",
            [Result(deployment(id=d.id, engine_key_ref=None)), Result(b)],
            "engine_key_not_per_deployment",
        ),
    ):
        session = Session()
        with doubles(answers) as (_ran, audits):
            got = code_of(
                ds.create_staging, session, CTX, ACTOR, deployment_id=d.id, binding_id=b.id
            )
        check(
            f"B: {label} is {expected}, nothing written",
            got == expected and session.added == [] and audits == [],
        )
    for label, error, expected in (
        (
            "the live index",
            db_error(
                IntegrityError,
                'duplicate key value violates unique constraint "uq_deployment_stagings_live_deployment"',
            ),
            "staging_in_use",
        ),
        (
            # ERRCODE 23514 reaches psycopg as a CheckViolation: an IntegrityError, as on PostgreSQL
            "the guard's identity refusal",
            db_error(IntegrityError, "deployment_staging_identity_mismatch"),
            "identity_mismatch",
        ),
    ):
        with doubles([Result(d), Result(b)]) as (_ran, audits):
            got = code_of(
                ds.create_staging,
                Session(flush_error=error),
                CTX,
                ACTOR,
                deployment_id=d.id,
                binding_id=b.id,
            )
        check(f"B: {label} is {expected}, not audited", got == expected and audits == [])
    for label, error in (
        ("another integrity error", db_error(IntegrityError, "fk_deployment_stagings_project")),
        ("another database error", db_error(DBAPIError, "connection lost")),
    ):
        with doubles([Result(d), Result(b)]):
            try:
                ds.create_staging(
                    Session(flush_error=error), CTX, ACTOR, deployment_id=d.id, binding_id=b.id
                )
                raised = None
            except Exception as exc:  # noqa: BLE001
                raised = exc
        check(f"B: {label} is raised as is, never a staging code", raised is error)


# --- C ---------------------------------------------------------------------------------------------


def part_c_statements() -> None:
    sid = uuid.uuid4()
    session = Session()
    with doubles([Result(rowcount=1)]) as (ran, audits):
        ds.transition_staging(
            session, CTX, ACTOR, staging_id=sid, observed="staging", state="qualified",
            smoke_evidence_sha256=SMOKE,
        )  # fmt: skip
    sql = render(ran[0][1]) if ran else ""
    check(
        "C: qualifying is one UPDATE of this organization's row from the observed state, with the evidence",
        len(ran) == 1
        and ran[0][0] == ORG
        and sql.startswith("UPDATE deployment_stagings SET state='qualified'")
        and f"smoke_evidence_sha256='{SMOKE}'" in sql
        and "failure_code=NULL" in sql
        and f"deployment_stagings.organization_id = '{ORG}'" in sql
        and f"deployment_stagings.id = '{sid}'" in sql
        and "deployment_stagings.state = 'staging'" in sql
        and session.nested == 1,
    )
    check(
        "C: the step is audited",
        [a["action"] for a in audits] == ["deployment_staging.qualified"]
        and audits[0]["resource_id"] == str(sid)
        and audits[0]["resource_type"] == "deployment_staging",
    )
    with doubles([Result(rowcount=1)]) as (ran, _audits):
        ds.transition_staging(
            Session(),
            CTX,
            ACTOR,
            staging_id=sid,
            observed="staging",
            state="failed",
            failure_code="smoke_failed",
        )
    sql = render(ran[0][1])
    check(
        "C: failing writes the code and leaves the evidence alone",
        "failure_code='smoke_failed'" in sql
        and "smoke_evidence_sha256" not in sql.split("WHERE")[0],
    )
    with doubles([Result(rowcount=0), Result("ROW")]) as (ran, audits):
        lost = code_of(
            ds.transition_staging,
            Session(),
            CTX,
            ACTOR,
            staging_id=sid,
            observed="created",
            state="staging",
        )
    check(
        "C: a row of this organization no longer in the observed state is state_changed, not audited",
        lost == "state_changed"
        and audits == []
        and len(ran) == 2
        and f"deployment_stagings.id = '{sid}'" in render(ran[1][1])
        and f"deployment_stagings.organization_id = '{ORG}'" in render(ran[1][1]),
    )
    # FTF-1008-P2 (P1 advisory): an id this organization does not hold is not_found
    with doubles([Result(rowcount=0), Result(None)]) as (_ran, audits):
        unknown = code_of(
            ds.transition_staging,
            Session(),
            CTX,
            ACTOR,
            staging_id=uuid.uuid4(),
            observed="created",
            state="staging",
        )
    check(
        "C: an unknown (or another organization's) staging id is not_found, not audited",
        unknown == "not_found" and audits == [],
    )
    with doubles([db_error(DBAPIError, "deployment_staging_transition_refused")]) as (_ran, audits):
        refused = code_of(
            ds.transition_staging,
            Session(),
            CTX,
            ACTOR,
            staging_id=sid,
            observed="created",
            state="staging",
        )
    check(
        "C: the guard's refusal is transition_refused, not audited",
        refused == "transition_refused" and audits == [],
    )
    other = db_error(DBAPIError, "connection lost")
    with doubles([other]):
        try:
            ds.transition_staging(
                Session(), CTX, ACTOR, staging_id=sid, observed="created", state="staging"
            )
            raised = None
        except Exception as exc:  # noqa: BLE001
            raised = exc
    check("C: another database error is raised as is", raised is other)
    with doubles([Result("ROW")]) as (ran, _audits):
        got = ds.staging_of(Session(), CTX, sid)
    sql = render(ran[0][1])
    check(
        "C: staging_of reads this organization's staging by id",
        got == "ROW" and ran[0][0] == ORG and f"deployment_stagings.organization_id = '{ORG}'" in sql
        and f"deployment_stagings.id = '{sid}'" in sql,
    )  # fmt: skip
    dep = uuid.uuid4()
    with doubles([Result("LIVE")]) as (ran, _audits):
        got = ds.live_staging(Session(), CTX, dep)
    sql = render(ran[0][1])
    check(
        "C: live_staging reads this organization's live staging of the deployment",
        got == "LIVE" and ran[0][0] == ORG and f"deployment_stagings.organization_id = '{ORG}'" in sql
        and f"deployment_stagings.serving_deployment_id = '{dep}'" in sql
        and "deployment_stagings.state IN ('created', 'staging', 'qualified')" in sql,
    )  # fmt: skip


# --- D ---------------------------------------------------------------------------------------------


def part_d_validity() -> None:
    d = deployment()
    b = binding(d.id)

    def staged(**over: Any) -> Any:
        fields: dict[str, Any] = {
            "id": uuid.uuid4(), "state": "qualified", "serving_deployment_id": d.id,
            "gateway_alias_binding_id": b.id, "model_version_id": d.model_version_id,
            "serving_config_sha256": d.serving_config_sha256, "weights_digest": d.weights_digest,
            "serving_provider": d.serving_provider, "vllm_version": d.vllm_version,
            "engine_key_ref": d.engine_key_ref, "alias": b.alias, "gateway_model_id": b.gateway_model_id,
        }  # fmt: skip
        fields.update(over)
        return SimpleNamespace(**fields)

    cases: list[tuple[str, list[Any], tuple[bool, str | None]]] = [
        ("nothing drifted", [staged(), d, b], (True, None)),
        ("no such staging", [None], (False, "not_found")),
        ("a staging not qualified", [staged(state="staging")], (False, "not_qualified")),
        (
            "a state that only resembles qualified",
            [staged(state="Qualified ")],
            (False, "not_qualified"),
        ),
        (
            "a deployment state that only resembles ready",
            [staged(), deployment(id=d.id, state="READY")],
            (False, "deployment_not_ready"),
        ),
        (
            "a binding state that only resembles registered",
            [staged(), d, binding(d.id, id=b.id, state=" registered")],
            (False, "binding_not_registered"),
        ),
        ("a withdrawn staging", [staged(state="withdrawn")], (False, "not_qualified")),
        ("the deployment gone", [staged(), None], (False, "deployment_not_ready")),
        (
            "the deployment not ready",
            [staged(), deployment(id=d.id, state="unknown")],
            (False, "deployment_not_ready"),
        ),
    ]
    for field, value in (
        ("model_version_id", uuid.uuid4()),
        ("serving_config_sha256", "9" * 64),
        ("weights_digest", "sha256:" + "9" * 64),
        ("serving_provider", "byoc_kubernetes"),
        ("vllm_version", "0.12.0"),
        ("engine_key_ref", "openbao://other"),
    ):
        drifted = dict(vars(d))
        drifted[field] = value
        cases.append(
            (
                f"the deployment's {field} changed",
                [staged(), SimpleNamespace(**drifted), b],
                (False, "deployment_identity_changed"),
            )
        )
    cases += [
        ("the binding gone", [staged(), d, None], (False, "binding_not_registered")),
        (
            "the binding unregistered",
            [staged(), d, binding(d.id, id=b.id, state="unregistered")],
            (False, "binding_not_registered"),
        ),
        (
            "the binding moved to another deployment",
            [staged(), d, binding(uuid.uuid4(), id=b.id)],
            (False, "binding_identity_changed"),
        ),
        (
            "the binding's alias changed",
            [staged(), d, binding(d.id, id=b.id, alias="staging/other")],
            (False, "binding_identity_changed"),
        ),
        (
            "the binding's gateway model id changed",
            [staged(), d, binding(d.id, id=b.id, gateway_model_id="sovra-x")],
            (False, "binding_identity_changed"),
        ),
    ]
    for label, answers, expected in cases:
        with doubles([Result(a) for a in answers]) as (ran, _audits):
            got = ds.staging_still_valid(Session(), CTX, uuid.uuid4())
        check(f"D: {label} -> {expected}", got == expected and all(o == ORG for o, _s in ran))
    with doubles([Result(a) for a in (staged(), d, b)]) as (ran, _audits):
        ds.staging_still_valid(Session(), CTX, uuid.uuid4())
    reads = [render(s) for _o, s in ran]
    check(
        "D: the deployment and the binding are read by the staging's own references",
        len(reads) == 3
        and f"serving_deployments.id = '{d.id}'" in reads[1]
        and f"gateway_alias_bindings.id = '{b.id}'" in reads[2],
    )


# --- E ---------------------------------------------------------------------------------------------


def alembic_sql(action: str, revisions: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env={**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost/z"},
    )
    check(f"E: alembic {action} --sql exits 0 ({result.stderr[-300:]})", result.returncode == 0)
    return result.stdout


TABLE_LINES = [
    "id UUID DEFAULT gen_random_uuid() NOT NULL,",
    "organization_id UUID NOT NULL,",
    "project_id UUID NOT NULL,",
    "model_version_id UUID NOT NULL,",
    "serving_deployment_id UUID NOT NULL,",
    "gateway_alias_binding_id UUID NOT NULL,",
    "alias VARCHAR(128) NOT NULL,",
    "gateway_model_id VARCHAR(128) NOT NULL,",
    "serving_config_sha256 VARCHAR(64) NOT NULL,",
    "weights_digest VARCHAR(71) NOT NULL,",
    "serving_provider VARCHAR(32) NOT NULL,",
    "vllm_version VARCHAR(32) NOT NULL,",
    "engine_key_ref VARCHAR(512) NOT NULL,",
    "state VARCHAR(16) DEFAULT 'created' NOT NULL,",
    "failure_code VARCHAR(64),",
    "smoke_evidence_sha256 VARCHAR(64),",
    "created_by VARCHAR(200) NOT NULL,",
    "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,",
    "updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,",
    "PRIMARY KEY (id),",
    "CONSTRAINT fk_deployment_stagings_project FOREIGN KEY(organization_id, project_id) REFERENCES projects (organization_id, id) ON DELETE RESTRICT,",
    "CONSTRAINT fk_deployment_stagings_model_version FOREIGN KEY(organization_id, model_version_id) REFERENCES model_versions (organization_id, id) ON DELETE RESTRICT,",
    "CONSTRAINT fk_deployment_stagings_deployment FOREIGN KEY(organization_id, serving_deployment_id) REFERENCES serving_deployments (organization_id, id) ON DELETE RESTRICT,",
    "CONSTRAINT fk_deployment_stagings_binding FOREIGN KEY(organization_id, gateway_alias_binding_id) REFERENCES gateway_alias_bindings (organization_id, id) ON DELETE RESTRICT,",
    "CONSTRAINT ck_deployment_stagings_state CHECK (state IN ('created', 'staging', 'qualified', 'failed', 'blocked', 'withdrawn')),",
    "CONSTRAINT ck_deployment_stagings_failure CHECK ((state IN ('failed', 'blocked')) = (failure_code IS NOT NULL) AND (failure_code IS NULL OR failure_code ~ '^[a-z][a-z0-9_]{0,63}$')),",
    "CONSTRAINT ck_deployment_stagings_smoke CHECK ((state IN ('qualified', 'withdrawn')) = (smoke_evidence_sha256 IS NOT NULL) AND (smoke_evidence_sha256 IS NULL OR smoke_evidence_sha256 ~ '^[0-9a-f]{64}$')),",
    "CONSTRAINT ck_deployment_stagings_identity CHECK (serving_config_sha256 ~ '^[0-9a-f]{64}$' AND weights_digest ~ '^sha256:[0-9a-f]{64}$' AND alias ~ '^[a-z0-9][a-z0-9._/-]{0,127}$' AND length(gateway_model_id) > 0 AND length(engine_key_ref) > 0)",
]
IDENTITY = (
    "id", "organization_id", "project_id", "model_version_id", "serving_deployment_id",
    "gateway_alias_binding_id", "alias", "gateway_model_id", "serving_config_sha256",
    "weights_digest", "serving_provider", "vllm_version", "engine_key_ref", "created_by", "created_at",
)  # fmt: skip
TENANT = "organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid"


def part_e_migration() -> None:
    up = alembic_sql("upgrade", "0068_gateway_alias_bindings:0073_deployment_stagings")
    down = alembic_sql("downgrade", "0073_deployment_stagings:0068_gateway_alias_bindings")
    up = up[up.find("-- Running upgrade 0068_gateway_alias_bindings -> 0073_deployment_stagings") :]
    table = re.search(r"CREATE TABLE deployment_stagings \((.*?)\n\);", up, re.S)
    lines = [ln.strip() for ln in table.group(1).strip().splitlines()] if table else []
    check(
        f"E: the table's columns, keys and CHECKs exactly ({len(lines)} lines)",
        lines == TABLE_LINES,
    )
    if lines != TABLE_LINES:
        for got, want in zip(lines + [""] * 40, TABLE_LINES + [""] * 40, strict=False):
            if got != want:
                print(f"    got  {got}\n    want {want}")
                break
    check(
        "E: no approval, canary or production state anywhere in the table or the guard",
        not re.search(r"approval|approved|canary|production", up),
    )
    check(
        "E: the org-scoped key that the binding foreign key needs",
        "ALTER TABLE gateway_alias_bindings ADD CONSTRAINT uq_gateway_alias_bindings_org_id UNIQUE (organization_id, id);"
        in up,
    )
    check(
        "E: one live staging per deployment (partial unique index) and the organization index",
        "CREATE UNIQUE INDEX uq_deployment_stagings_live_deployment ON deployment_stagings (serving_deployment_id) WHERE state IN ('created', 'staging', 'qualified');"
        in up
        and "CREATE INDEX ix_deployment_stagings_organization_id ON deployment_stagings (organization_id);"
        in up,
    )
    guard = re.search(
        r"CREATE FUNCTION deployment_stagings_guard\(\).*?LANGUAGE plpgsql;", up, re.S
    )
    body = guard.group(0) if guard else ""
    update_part = body[body.find("RETURN NEW; END IF;") :]
    check(
        "E: the guard refuses DELETE, checks the inserted identity against the deployment and the binding, and starts every row created",
        "IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'deployment_staging_immutable'" in body
        and "IF NEW.state <> 'created' OR NEW.failure_code IS NOT NULL OR NEW.smoke_evidence_sha256 IS NOT NULL THEN RAISE EXCEPTION 'deployment_staging_transition_refused'"
        in body
        and all(
            f"{side} <> NEW.{col}" in body
            for side, col in (
                ("d.project_id", "project_id"),
                ("d.model_version_id", "model_version_id"),
                ("d.serving_config_sha256", "serving_config_sha256"),
                ("d.weights_digest", "weights_digest"),
                ("d.serving_provider", "serving_provider"),
                ("d.vllm_version", "vllm_version"),
                ("b.deployment_id", "serving_deployment_id"),
                ("b.project_id", "project_id"),
                ("b.alias", "alias"),
            )
        )  # fmt: skip
        and "d.engine_key_ref IS DISTINCT FROM NEW.engine_key_ref" in body
        and "b.gateway_model_id IS DISTINCT FROM NEW.gateway_model_id" in body
        and "d.id IS NULL OR b.id IS NULL" in body
        and "'deployment_staging_identity_mismatch'" in body,
    )
    check(
        "E: on UPDATE every identity column is immutable",
        all(f"NEW.{c} IS DISTINCT FROM OLD.{c}" in update_part for c in IDENTITY),
    )
    check(
        "E: on UPDATE only the chain's transitions pass, and the smoke evidence is immutable once set",
        "NOT ((OLD.state = 'created' AND NEW.state = 'staging') OR (OLD.state = 'staging' AND NEW.state IN ('qualified', 'failed', 'blocked')) OR (OLD.state = 'qualified' AND NEW.state = 'withdrawn'))"
        in update_part
        and "(OLD.smoke_evidence_sha256 IS NOT NULL AND NEW.smoke_evidence_sha256 IS DISTINCT FROM OLD.smoke_evidence_sha256)"
        in update_part
        and "NEW.updated_at := now()" in update_part,
    )
    check(
        "E: the guard runs before INSERT, UPDATE and DELETE",
        "CREATE TRIGGER deployment_stagings_guard BEFORE INSERT OR UPDATE OR DELETE ON deployment_stagings FOR EACH ROW EXECUTE FUNCTION deployment_stagings_guard();"
        in up,
    )
    grants = re.findall(r'GRANT [^;]* ON deployment_stagings TO "sovra_app"', up)
    check(
        f"E: sovra_app gets SELECT, INSERT and column UPDATE on state, failure_code, smoke_evidence_sha256, updated_at only ({grants})",
        grants
        == [
            'GRANT SELECT, INSERT ON deployment_stagings TO "sovra_app"',
            'GRANT UPDATE (state, failure_code, smoke_evidence_sha256, updated_at) ON deployment_stagings TO "sovra_app"',
        ],
    )
    policy = re.search(r"CREATE POLICY tenant_isolation ON deployment_stagings[^;]*;", up)
    check(
        "E: ENABLE + FORCE row-level security and one tenant policy on USING and WITH CHECK (never allow-all)",
        "ALTER TABLE deployment_stagings ENABLE ROW LEVEL SECURITY;" in up
        and "ALTER TABLE deployment_stagings FORCE ROW LEVEL SECURITY;" in up
        and policy is not None
        and policy.group(0)
        == f"CREATE POLICY tenant_isolation ON deployment_stagings FOR ALL USING ({TENANT}) WITH CHECK ({TENANT});"
        and len(re.findall(r"CREATE POLICY", up)) == 1,
    )
    flat_down = " ".join(down.split())
    check(
        "E: the downgrade refuses while a staging is staging or qualified, then removes everything the upgrade added",
        "ALTER TABLE deployment_stagings NO FORCE ROW LEVEL SECURITY;" in flat_down
        and "DO $$ BEGIN IF EXISTS (SELECT 1 FROM deployment_stagings WHERE state IN ('staging', 'qualified')) THEN RAISE EXCEPTION 'deployment_stagings_live'; END IF; END $$;"
        in flat_down
        and flat_down.find("deployment_stagings_live")
        < flat_down.find("DROP TABLE deployment_stagings")
        and "DROP POLICY IF EXISTS tenant_isolation ON deployment_stagings;" in flat_down
        and 'REVOKE ALL ON deployment_stagings FROM "sovra_app";' in flat_down
        and "DROP TRIGGER IF EXISTS deployment_stagings_guard ON deployment_stagings;" in flat_down
        and "DROP FUNCTION IF EXISTS deployment_stagings_guard();" in flat_down
        and "ALTER TABLE gateway_alias_bindings DROP CONSTRAINT uq_gateway_alias_bindings_org_id;"
        in flat_down,
    )


def main() -> None:
    part_a_validation()
    part_b_create()
    part_c_statements()
    part_d_validity()
    part_e_migration()
    if FAILURES:
        print(f"{CRITERION}: {len(FAILURES)} failure(s)")
        sys.exit(1)
    print(f"{CRITERION}: all checks passed")


if __name__ == "__main__":
    main()
