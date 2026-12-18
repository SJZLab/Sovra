#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-1008-P1 -- the staging record on real PostgreSQL 16 (migration 0073 `deployment_stagings`, its
guard, CHECKs, privileges and row-level security), through
`apps/api/app/serving/deployment_staging_store.py` as the restricted `sovra_app` role.

Deployments, connections and gateway alias bindings are real rows seeded as the migration owner.

  - S1 the store, as `sovra_app`: a staging copies its deployment's and binding's identity, moves
    `created -> staging -> qualified` (with smoke evidence) `-> withdrawn`, audits each step, and
    `staging_still_valid` holds while the deployment is ready and the binding registered, and stops
    holding (with its reason) once the deployment is terminated or the binding unregistered; a
    second live staging of the deployment is `staging_in_use`; a binding of another deployment is
    `binding_not_of_deployment`; a failed or blocked staging carries its code.
  - S2 the guard, as `sovra_app`: every transition outside the chain is refused
    (`transition_refused`, nothing changed); an insert whose identity is not the deployment's and
    binding's, or that starts beyond `created`, is refused. FTF-1008-P1-F1: every edge out of
    `failed`, `blocked` and `withdrawn` (to each of the six states) is refused by the guard; a
    second staging while the first is `staging` or `qualified` is `staging_in_use` (store) and a
    live-index violation (SQL); a terminal staging leaves room for a new one.
  - S3 privileges, as `sovra_app`: UPDATE of an identity column and DELETE are refused by the
    database's privileges; as the owner the guard still refuses both.
  - S4 row-level security: another organization cannot read the row and cannot write one for this
    organization.
  - S5 the CHECKs, as the owner with the guard off: an approval, canary or production state, a
    failed staging without a code, a qualified one without smoke evidence, a malformed evidence
    digest, a second live staging of a deployment, and a reference to another organization's
    deployment or binding are each refused.
  - S6 the fault list (each applied inside a rolled-back owner transaction, then the same probe
    run as `sovra_app`): transition trigger removed; identity-column UPDATE allowed; allow-all
    policy; DELETE granted; `production` state accepted; second live staging accepted;
    cross-organisation FK accepted; FTF-1008-P1-F1: `failed -> staging` admitted, the live
    predicate shrunk to ('created', 'staging'). Each turns its probe RED.

Requires SOVRA_DATABASE_URL (migration-owner role) and SOVRA_APP_DB_PASSWORD.
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_1008_p1_staging_record.py
"""

from __future__ import annotations

import importlib.util
import io
import secrets
import sys
import uuid
from collections.abc import Callable
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

# The production modules this proof exercises (job selection runs it when one of them changes).
EXERCISES = (
    "apps.api.app.serving.deployment_staging_store",
    "apps.api.alembic.versions.0073_deployment_stagings",
)


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


p2 = _load("ftf0803p2_for_1008p1", "tests/integration/test_ftf_0803_p2_device_leases.py")
MIG = _load("mig0073_for_1008p1", "apps/api/alembic/versions/0073_deployment_stagings.py")
TRANSITION_REFUSED = "deployment_staging_transition_refused"
MISMATCH = "deployment_staging_identity_mismatch"

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Connection, Engine  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.serving import deployment_staging_store as ds  # noqa: E402
from app.serving.serving_deployment_store import ServingDeploymentActor  # noqa: E402

CID = "FTF-1008-P1"
FAILURES: list[str] = []
CHECKS = [0]
TABLE = "deployment_stagings"
ACTOR = ServingDeploymentActor(actor_type="worker", actor_id="staging", request_id="req-1008p1")
SMOKE = "ab" * 32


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


class World:
    """Two organizations, each with a project, a model version, deployments, a connection and
    registered bindings, seeded as the migration owner."""

    def __init__(self, owner: Engine, factory: sessionmaker[Session]) -> None:
        self.owner = owner
        self.factory = factory
        self.tag = secrets.token_hex(4)
        self.org: dict[str, uuid.UUID] = {}
        self.project: dict[str, uuid.UUID] = {}
        self.version: dict[str, uuid.UUID] = {}
        self.connection: dict[str, uuid.UUID] = {}
        with Session(owner) as s:
            for label in ("a", "b"):
                org = Organization(name=f"{label} 1008 {self.tag}", slug=f"{label}-1008-{self.tag}")
                s.add(org)
                s.flush()
                ws = Workspace(organization_id=org.id, name="Main", slug="main")
                s.add(ws)
                s.flush()
                project = Project(
                    organization_id=org.id, workspace_id=ws.id, name="p",
                    project_type="generic_model_tuning", status="active",
                    security_profile="standard", row_version=1, created_by="seed",
                )  # fmt: skip
                s.add(project)
                s.flush()
                version = uuid.uuid4()
                s.execute(
                    text(
                        "INSERT INTO model_versions (id, organization_id, project_id, version_number, import_kind, origin, "
                        "created_by, adapter_only, external_provider_model_ref) "
                        "VALUES (:id, :o, :p, 1, 'endpoint', 'external_endpoint', 'seed', false, 'provider/model')"
                    ),
                    {"id": str(version), "o": str(org.id), "p": str(project.id)},
                )
                connection = uuid.uuid4()
                s.execute(
                    text(
                        "INSERT INTO litellm_connections (id, organization_id, name, base_url, secret_ref) "
                        "VALUES (:i, :o, :n, 'https://litellm.invalid', 'vault://sovra/1008')"
                    ),
                    {"i": str(connection), "o": str(org.id), "n": f"c-{self.tag}-{label}"},
                )
                if label == "a":
                    # a second project of org a (same organization, so no foreign key refuses it)
                    other_project = Project(
                        organization_id=org.id, workspace_id=ws.id, name="p2",
                        project_type="generic_model_tuning", status="active",
                        security_profile="standard", row_version=1, created_by="seed",
                    )  # fmt: skip
                    s.add(other_project)
                    s.flush()
                    self.project2 = other_project.id
                self.org[label], self.project[label] = org.id, project.id
                self.version[label], self.connection[label] = version, connection
            # another version of org a's project (an insert or update naming it is a mismatch)
            self.version2 = uuid.uuid4()
            s.execute(
                text(
                    "INSERT INTO model_versions (id, organization_id, project_id, version_number, import_kind, origin, "
                    "created_by, adapter_only, external_provider_model_ref) "
                    "VALUES (:id, :o, :p, 2, 'endpoint', 'external_endpoint', 'seed', false, 'provider/model')"
                ),
                {"id": str(self.version2), "o": str(self.org["a"]), "p": str(self.project["a"])},
            )
            s.commit()

    def ctx(self, label: str = "a") -> TenantContext:
        return TenantContext(organization_id=self.org[label])

    def deployment(self, label: str = "a", *, with_key: bool = True) -> uuid.UUID:
        deployment = uuid.uuid4()
        with self.owner.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO serving_deployments (id, organization_id, project_id, model_version_id, deployment_key, "
                    "serving_provider, serving_config_sha256, weights_digest, vllm_version, endpoint, health_endpoint, "
                    "provider_ref, state, created_by, engine_key_ref) VALUES (:id, :o, :p, :v, :k, 'local_nvidia', :sha, "
                    ":wd, '0.11.0', :ep, :hep, 'proof', 'ready', 'seed', :ref)"
                ),
                {
                    "id": str(deployment), "o": str(self.org[label]), "p": str(self.project[label]),
                    "v": str(self.version[label]), "k": f"d-{secrets.token_hex(4)}", "sha": "1" * 64,
                    "wd": "sha256:" + "2" * 64, "ep": f"127.0.0.1:{20000 + secrets.randbelow(40000)}",
                    "hep": f"h-{secrets.token_hex(4)}",
                    "ref": f"openbao://kv/serving/deployments/{deployment}/key" if with_key else None,
                },
            )  # fmt: skip
        return deployment

    def binding(self, deployment: uuid.UUID, label: str = "a") -> uuid.UUID:
        binding = uuid.uuid4()
        with self.owner.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO gateway_alias_bindings (id, organization_id, project_id, deployment_id, connection_id, "
                    "alias, engine_endpoint, gateway_model_id, state, created_by) VALUES (:i, :o, :p, :d, :c, :a, :e, "
                    ":g, 'registering', 'seed')"
                ),
                {
                    "i": str(binding), "o": str(self.org[label]), "p": str(self.project[label]),
                    "d": str(deployment), "c": str(self.connection[label]),
                    "a": f"staging/{self.tag}-{secrets.token_hex(3)}", "e": "127.0.0.1:1",
                    "g": f"sovra-{binding}",
                },
            )  # fmt: skip
            conn.execute(
                text("UPDATE gateway_alias_bindings SET state = 'registered' WHERE id = :i"),
                {"i": str(binding)},
            )
        return binding

    def store(self, fn: Callable[..., Any], label: str = "a", **kw: Any) -> Any:
        """One store call as `sovra_app` in the organization's tenant session; a refusal is
        returned as its code."""
        try:
            with tenant_scoped_session_for(self.factory, self.ctx(label)) as session:
                result = fn(session, self.ctx(label), **kw)
                # a staging leaves the session as its id (the row is read back by `row`)
                return result.id if isinstance(result, ds.DeploymentStaging) else result
        except ds.DeploymentStagingError as exc:
            return exc.code
        except DBAPIError as exc:  # an unmapped database refusal: reported, never a code
            return f"unmapped {type(exc).__name__}"

    def staged(self, state: str = "created") -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
        """A fresh deployment, its registered binding, and a staging moved to `state`."""
        deployment = self.deployment()
        binding = self.binding(deployment)
        staging = self.store(
            ds.create_staging, actor=ACTOR, deployment_id=deployment, binding_id=binding
        )
        plan: dict[str, list[tuple[str, str, dict[str, str]]]] = {
            "created": [],
            "staging": [("created", "staging", {})],
            "qualified": [
                ("created", "staging", {}),
                ("staging", "qualified", {"smoke_evidence_sha256": SMOKE}),
            ],
            "failed": [
                ("created", "staging", {}),
                ("staging", "failed", {"failure_code": "x_code"}),
            ],
            "blocked": [
                ("created", "staging", {}),
                ("staging", "blocked", {"failure_code": "x_code"}),
            ],
            "withdrawn": [
                ("created", "staging", {}),
                ("staging", "qualified", {"smoke_evidence_sha256": SMOKE}),
                ("qualified", "withdrawn", {}),
            ],
        }
        steps = plan[state]
        for observed, new, extra in steps:
            self.store(
                ds.transition_staging, actor=ACTOR, staging_id=staging, observed=observed,
                state=new, **extra,
            )  # fmt: skip
        return deployment, binding, staging

    def row(self, staging: uuid.UUID) -> dict[str, Any] | None:
        with self.owner.connect() as conn:
            found = (
                conn.execute(text(f"SELECT * FROM {TABLE} WHERE id = :i"), {"i": str(staging)})
                .mappings()
                .first()
            )
            return dict(found) if found is not None else None


# --- probes: each runs as sovra_app inside the given owner connection's transaction ------------


def as_app(conn: Connection, org: uuid.UUID) -> None:
    conn.execute(text('SET LOCAL ROLE "sovra_app"'))
    conn.execute(
        text("SELECT set_config('app.current_organization_id', :o, true)"), {"o": str(org)}
    )


def refused(conn: Connection, sql: str, params: dict[str, Any]) -> bool:
    """True when the statement is refused (any database error) or changes no row."""
    try:
        with conn.begin_nested():
            result = conn.execute(text(sql), params)
            return result.rowcount == 0
    except Exception:  # noqa: BLE001 -- any refusal by the database counts
        return True


def refused_by(conn: Connection, sql: str, params: dict[str, Any], marker: str) -> bool:
    """True only when the database refuses the statement for the guard's own reason `marker` (a
    privilege, CHECK or key refusal does not count)."""
    try:
        with conn.begin_nested():
            conn.execute(text(sql), params)
        return False
    except Exception as exc:  # noqa: BLE001 -- the marker decides
        return marker in str(exc)


def probe(w: World, fault: str | None, run: Callable[[Connection], bool]) -> bool:
    """Run `run` (True = the database refused) as the owner's transaction, after the optional
    fault DDL; the transaction is always rolled back."""
    with w.owner.connect() as conn:
        tx = conn.begin()
        try:
            if fault:
                conn.execute(text(fault))
            return run(conn)
        finally:
            tx.rollback()


def section_store(w: World) -> None:
    deployment = w.deployment()
    binding = w.binding(deployment)
    staging = w.store(ds.create_staging, actor=ACTOR, deployment_id=deployment, binding_id=binding)
    row = w.row(staging) if isinstance(staging, uuid.UUID) else None
    check(
        f"S1: a staging copies its deployment's and binding's identity and starts created ({row and row['state']})",
        row is not None
        and row["state"] == "created"
        and row["serving_deployment_id"] == deployment
        and row["gateway_alias_binding_id"] == binding
        and row["gateway_model_id"] == f"sovra-{binding}"
        and row["serving_config_sha256"] == "1" * 64
        and row["weights_digest"] == "sha256:" + "2" * 64
        and row["serving_provider"] == "local_nvidia"
        and row["vllm_version"] == "0.11.0"
        and row["engine_key_ref"] == f"openbao://kv/serving/deployments/{deployment}/key"
        and row["model_version_id"] == w.version["a"],
    )
    second = w.store(ds.create_staging, actor=ACTOR, deployment_id=deployment, binding_id=binding)
    check(
        f"S1: a second live staging of the deployment is staging_in_use ({second})",
        second == "staging_in_use",
    )
    other = w.binding(w.deployment())
    check(
        "S1: a binding of another deployment is binding_not_of_deployment",
        w.store(ds.create_staging, actor=ACTOR, deployment_id=deployment, binding_id=other)
        == "binding_not_of_deployment",
    )
    sid = staging
    for observed, new, extra in (
        ("created", "staging", {}),
        ("staging", "qualified", {"smoke_evidence_sha256": SMOKE}),
    ):
        w.store(
            ds.transition_staging,
            actor=ACTOR,
            staging_id=sid,
            observed=observed,
            state=new,
            **extra,
        )
    row = w.row(sid)
    check(
        "S1: created -> staging -> qualified, the smoke evidence recorded",
        row is not None and row["state"] == "qualified" and row["smoke_evidence_sha256"] == SMOKE,
    )
    valid = w.store(ds.staging_still_valid, staging_id=sid)
    check(
        f"S1: staging_still_valid while the deployment is ready and the binding registered ({valid})",
        valid == (True, None),
    )
    with w.owner.begin() as conn:
        conn.execute(
            text("UPDATE gateway_alias_bindings SET state = 'unregistered' WHERE id = :i"),
            {"i": str(binding)},
        )
    check(
        "S1: ... not once the binding is unregistered (binding_not_registered)",
        w.store(ds.staging_still_valid, staging_id=sid) == (False, "binding_not_registered"),
    )
    d2, _b2, s2 = w.staged("qualified")
    with w.owner.begin() as conn:
        conn.execute(
            text(
                "UPDATE serving_deployments SET state = 'terminated', terminated_at = now() WHERE id = :i"
            ),
            {"i": str(d2)},
        )
    check(
        "S1: ... nor once the deployment is terminated (deployment_not_ready)",
        w.store(ds.staging_still_valid, staging_id=s2) == (False, "deployment_not_ready"),
    )
    _d3, _b3, s3 = w.staged("created")
    check(
        "S1: a staging not qualified is not valid (not_qualified)",
        w.store(ds.staging_still_valid, staging_id=s3) == (False, "not_qualified"),
    )
    w.store(
        ds.transition_staging, actor=ACTOR, staging_id=sid, observed="qualified", state="withdrawn"
    )
    check("S1: qualified -> withdrawn", (w.row(sid) or {}).get("state") == "withdrawn")
    _d4, _b4, s4 = w.staged("staging")
    w.store(
        ds.transition_staging,
        actor=ACTOR,
        staging_id=s4,
        observed="staging",
        state="blocked",
        failure_code="gateway_unavailable",
    )
    row = w.row(s4)
    check(
        "S1: a blocked staging carries its typed code",
        row is not None
        and row["state"] == "blocked"
        and row["failure_code"] == "gateway_unavailable",
    )
    lost = w.store(
        ds.transition_staging,
        actor=ACTOR,
        staging_id=s4,
        observed="staging",
        state="failed",
        failure_code="smoke_failed",
    )
    check(
        f"S1: a transition from a state the row has left is state_changed ({lost})",
        lost == "state_changed",
    )
    with w.owner.connect() as conn:
        actions = [
            a for (a,) in conn.execute(
                text("SELECT action FROM audit_events WHERE resource_id = :r ORDER BY created_at"),
                {"r": str(sid)},
            )
        ]  # fmt: skip
    check(
        f"S1: every step is audited ({actions})",
        actions
        == [
            "deployment_staging.created",
            "deployment_staging.staging",
            "deployment_staging.qualified",
            "deployment_staging.withdrawn",
        ],
    )


TRANSITIONS_REFUSED = (
    ("created", "qualified"),
    ("created", "withdrawn"),
    ("staging", "withdrawn"),
    ("staging", "created"),
    ("qualified", "staging"),
    ("qualified", "failed"),
    ("qualified", "qualified"),
)


def bad_transition(w: World, staging: uuid.UUID, new: str) -> Callable[[Connection], bool]:
    def run(conn: Connection) -> bool:
        as_app(conn, w.org["a"])
        extra = ", smoke_evidence_sha256 = :e" if new in ("qualified", "withdrawn") else ""
        code = ", failure_code = 'x_code'" if new in ("failed", "blocked") else ""
        return refused(
            conn, f"UPDATE {TABLE} SET state = :s{extra}{code} WHERE id = :i",
            {"s": new, "i": str(staging), "e": SMOKE},
        )  # fmt: skip

    return run


TERMINAL = ("failed", "blocked", "withdrawn")
STATES = ("created", "staging", "qualified", "failed", "blocked", "withdrawn")
TRANSITION_REFUSED = "deployment_staging_transition_refused"
LIVE_INDEX = f"uq_{TABLE}_live_deployment"


def terminal_transition(w: World, staging: uuid.UUID, new: str) -> Callable[[Connection], bool]:
    """As sovra_app, move a staging to `new` with the code and evidence `new` itself would carry
    (so no CHECK refuses it first); True only when the guard refuses it as a transition."""

    def run(conn: Connection) -> bool:
        as_app(conn, w.org["a"])
        return refused_by(
            conn,
            f"UPDATE {TABLE} SET state = :s, failure_code = :c, "
            "smoke_evidence_sha256 = CAST(:e AS varchar) WHERE id = :i",
            {
                "s": new,
                "c": "x_code" if new in ("failed", "blocked") else None,
                # the evidence a staging in `new` carries: the row's own (immutable) or none
                "e": SMOKE if new in ("qualified", "withdrawn") else None,
                "i": str(staging),
            },
            TRANSITION_REFUSED,
        )

    return run


def section_guard(w: World) -> None:
    stagings = {state: w.staged(state)[2] for state in ("created", "staging", "qualified")}
    for observed, new in TRANSITIONS_REFUSED:
        check(
            f"S2: {observed} -> {new} is refused, nothing changed",
            probe(w, None, bad_transition(w, stagings[observed], new))
            and (w.row(stagings[observed]) or {}).get("state") == observed,
        )
    # FTF-1008-P1-F1: no edge leaves a terminal state, to any state
    ended = {state: w.staged(state)[2] for state in TERMINAL}
    for observed in TERMINAL:
        for new in STATES:
            check(
                f"S2: {observed} -> {new} is refused by the guard, nothing changed",
                probe(w, None, terminal_transition(w, ended[observed], new))
                and (w.row(ended[observed]) or {}).get("state") == observed,
            )
    # FTF-1008-P1-F1: one live staging per deployment, whichever live state the first is in
    for state in ("staging", "qualified"):
        first_deployment, first_binding, _ = w.staged(state)
        second = w.store(
            ds.create_staging, actor=ACTOR, deployment_id=first_deployment, binding_id=first_binding
        )
        check(
            f"S2: a second staging while the first is {state} is staging_in_use ({second})",
            second == "staging_in_use",
        )
        check(
            f"S2: a second insert while the first is {state} is refused by the live index (SQL, as sovra_app)",
            probe(w, None, app_insert(w, first_deployment, first_binding, marker=LIVE_INDEX)),
        )
    for state in TERMINAL:
        done_deployment, done_binding, _ = w.staged(state)
        check(
            f"S2: a new staging after one ended {state} is admitted (the live index covers live states only)",
            not probe(w, None, app_insert(w, done_deployment, done_binding, marker=LIVE_INDEX)),
        )
    deployment = w.deployment()
    binding = w.binding(deployment)

    def insert(
        state: str = "created", alias_suffix: str = "", digest: str = "sha256:" + "2" * 64
    ) -> Callable[[Connection], bool]:
        def run(conn: Connection) -> bool:
            alias = conn.execute(
                text("SELECT alias FROM gateway_alias_bindings WHERE id = :i"), {"i": str(binding)}
            ).scalar()
            as_app(conn, w.org["a"])
            return refused(
                conn,
                f"INSERT INTO {TABLE} (organization_id, project_id, model_version_id, serving_deployment_id, "
                "gateway_alias_binding_id, alias, gateway_model_id, serving_config_sha256, weights_digest, "
                "serving_provider, vllm_version, engine_key_ref, state, smoke_evidence_sha256, failure_code, created_by) "
                "VALUES (:o, :p, :v, :d, :b, :a, :g, :sha, :wd, 'local_nvidia', '0.11.0', :ref, :st, :ev, :fc, 'probe')",
                {
                    "o": str(w.org["a"]), "p": str(w.project["a"]), "v": str(w.version["a"]),
                    "d": str(deployment), "b": str(binding), "a": f"{alias}{alias_suffix}",
                    "g": f"sovra-{binding}", "sha": "1" * 64, "wd": digest,
                    "ref": f"openbao://kv/serving/deployments/{deployment}/key", "st": state,
                    "ev": SMOKE if state == "qualified" else None,
                    "fc": "x_code" if state in ("failed", "blocked") else None,
                },
            )  # fmt: skip

        return run

    check(
        "S2: an insert with exactly the deployment's and binding's identity is admitted (probe baseline)",
        not probe(w, None, insert()),
    )
    check(
        "S2: an insert whose alias is not the binding's is refused",
        probe(w, None, insert(alias_suffix="-x")),
    )
    check(
        "S2: an insert whose weights digest is not the deployment's is refused",
        probe(w, None, insert(digest="sha256:" + "3" * 64)),
    )
    check(
        "S2: an insert that starts qualified is refused", probe(w, None, insert(state="qualified"))
    )


def identity_update(
    w: World, staging: uuid.UUID, as_owner: bool = False
) -> Callable[[Connection], bool]:
    def run(conn: Connection) -> bool:
        if not as_owner:
            as_app(conn, w.org["a"])
        return refused(
            conn, f"UPDATE {TABLE} SET alias = 'staging/other' WHERE id = :i", {"i": str(staging)}
        )

    return run


def delete(w: World, staging: uuid.UUID, as_owner: bool = False) -> Callable[[Connection], bool]:
    def run(conn: Connection) -> bool:
        if not as_owner:
            as_app(conn, w.org["a"])
        return refused(conn, f"DELETE FROM {TABLE} WHERE id = :i", {"i": str(staging)})

    return run


def no_delete_grant(conn: Connection) -> bool:
    """True when sovra_app holds no DELETE privilege on the table."""
    return not conn.execute(
        text("SELECT has_table_privilege('sovra_app', :t, 'DELETE')"), {"t": TABLE}
    ).scalar()


def section_privileges(w: World) -> None:
    staging = w.staged("staging")[2]
    check(
        "S3: sovra_app cannot UPDATE an identity column (privileges)",
        probe(w, None, identity_update(w, staging)),
    )
    check(
        "S3: as the owner the guard still refuses an identity change",
        probe(w, None, identity_update(w, staging, as_owner=True)),
    )
    check("S3: sovra_app cannot DELETE a staging (privileges)", probe(w, None, delete(w, staging)))
    check(
        "S3: as the owner the guard still refuses a DELETE",
        probe(w, None, delete(w, staging, as_owner=True)),
    )
    check(
        "S3: sovra_app holds no DELETE privilege on deployment_stagings",
        probe(w, None, no_delete_grant),
    )
    check(
        "S3: the staging is unchanged",
        (w.row(staging) or {}).get("alias", "").startswith("staging/"),
    )


def other_org_reads(w: World, staging: uuid.UUID) -> Callable[[Connection], bool]:
    def run(conn: Connection) -> bool:
        as_app(conn, w.org["b"])
        return (
            conn.execute(
                text(f"SELECT count(*) FROM {TABLE} WHERE id = :i"), {"i": str(staging)}
            ).scalar()
            == 0
        )

    return run


def section_isolation(w: World) -> None:
    staging = w.staged("created")[2]
    check(
        "S4: another organization cannot read the staging (row-level security)",
        probe(w, None, other_org_reads(w, staging)),
    )

    def other_org_writes(conn: Connection) -> bool:
        as_app(conn, w.org["b"])
        return refused(
            conn, f"UPDATE {TABLE} SET state = 'staging' WHERE id = :i", {"i": str(staging)}
        )

    check("S4: another organization cannot change it", probe(w, None, other_org_writes))
    check("S4: it is unchanged", (w.row(staging) or {}).get("state") == "created")


def raw_insert(w: World, *, state: str, deployment: uuid.UUID, binding: uuid.UUID, org: str = "a",
               failure: str | None = None, evidence: str | None = None) -> str:  # fmt: skip
    return (
        f"INSERT INTO {TABLE} (organization_id, project_id, model_version_id, serving_deployment_id, "
        "gateway_alias_binding_id, alias, gateway_model_id, serving_config_sha256, weights_digest, "
        "serving_provider, vllm_version, engine_key_ref, state, failure_code, smoke_evidence_sha256, created_by) "
        f"VALUES ('{w.org[org]}', '{w.project[org]}', '{w.version[org]}', '{deployment}', '{binding}', "
        f"'staging/raw-{secrets.token_hex(3)}', 'sovra-raw', '{'1' * 64}', 'sha256:{'2' * 64}', 'local_nvidia', "
        f"'0.11.0', 'openbao://raw', '{state}', {repr(failure) if failure else 'NULL'}, "
        f"{repr(evidence) if evidence else 'NULL'}, 'probe')"
    )


def owner_guard_off(sql: str) -> Callable[[Connection], bool]:
    def run(conn: Connection) -> bool:
        conn.execute(text(f"ALTER TABLE {TABLE} DISABLE TRIGGER deployment_stagings_guard"))
        return refused(conn, sql, {})

    return run


def section_checks(w: World) -> None:
    deployment = w.deployment()
    binding = w.binding(deployment)
    b_deployment = w.deployment("b")
    b_binding = w.binding(b_deployment, "b")
    for state in ("approval_pending", "approved", "canary_5", "production"):
        check(
            f"S5: the CHECK refuses the state {state} (owner, guard off)",
            probe(
                w,
                None,
                owner_guard_off(raw_insert(w, state=state, deployment=deployment, binding=binding)),
            ),
        )
    check(
        "S5: a failed staging without a code is refused",
        probe(
            w,
            None,
            owner_guard_off(raw_insert(w, state="failed", deployment=deployment, binding=binding)),
        ),
    )
    check(
        "S5: a qualified staging without smoke evidence is refused",
        probe(
            w,
            None,
            owner_guard_off(
                raw_insert(w, state="qualified", deployment=deployment, binding=binding)
            ),
        ),
    )
    check(
        "S5: smoke evidence on a staging that is not qualified is refused",
        probe(
            w,
            None,
            owner_guard_off(
                raw_insert(
                    w, state="staging", deployment=deployment, binding=binding, evidence=SMOKE
                )
            ),
        ),
    )
    check(
        "S5: a malformed smoke evidence digest is refused",
        probe(
            w,
            None,
            owner_guard_off(
                raw_insert(
                    w, state="qualified", deployment=deployment, binding=binding, evidence="ZZ" * 32
                )
            ),
        ),
    )
    check(
        "S5: a reference to another organization's deployment is refused (composite FK)",
        probe(
            w,
            None,
            owner_guard_off(
                raw_insert(w, state="created", deployment=b_deployment, binding=binding)
            ),
        ),
    )
    check(
        "S5: a reference to another organization's binding is refused (composite FK)",
        probe(
            w,
            None,
            owner_guard_off(
                raw_insert(w, state="created", deployment=deployment, binding=b_binding)
            ),
        ),
    )

    def two_live(conn: Connection) -> bool:
        conn.execute(text(f"ALTER TABLE {TABLE} DISABLE TRIGGER deployment_stagings_guard"))
        conn.execute(text(raw_insert(w, state="created", deployment=deployment, binding=binding)))
        return refused(
            conn, raw_insert(w, state="created", deployment=deployment, binding=binding), {}
        )

    check(
        "S5: a second live staging of a deployment is refused (partial unique index)",
        probe(w, None, two_live),
    )
    check(
        "S5: the guard-off baseline admits a well-formed created row (the probes refuse for their own reason)",
        not probe(
            w,
            None,
            owner_guard_off(raw_insert(w, state="created", deployment=deployment, binding=binding)),
        ),
    )


def owner_identity_change(
    staging: uuid.UUID, column: str, value_sql: str
) -> Callable[[Connection], bool]:
    """As the owner (no privilege in the way), a LEGAL transition (staging -> qualified) that also
    changes one identity column: only the guard's identity clause can refuse it."""

    def run(conn: Connection) -> bool:
        return refused_by(
            conn,
            f"UPDATE {TABLE} SET state = 'qualified', smoke_evidence_sha256 = :e, {column} = {value_sql} WHERE id = :i",
            {"e": SMOKE, "i": str(staging)},
            TRANSITION_REFUSED,
        )

    return run


def owner_legal(staging: uuid.UUID) -> Callable[[Connection], bool]:
    def run(conn: Connection) -> bool:
        return not refused(
            conn,
            f"UPDATE {TABLE} SET state = 'qualified', smoke_evidence_sha256 = :e WHERE id = :i",
            {"e": SMOKE, "i": str(staging)},
        )

    return run


def evidence_change(staging: uuid.UUID) -> Callable[[Connection], bool]:
    """As the owner, qualified -> withdrawn (legal) with the smoke evidence changed."""

    def run(conn: Connection) -> bool:
        return refused_by(
            conn,
            f"UPDATE {TABLE} SET state = 'withdrawn', smoke_evidence_sha256 = :e WHERE id = :i",
            {"e": "cd" * 32, "i": str(staging)},
            TRANSITION_REFUSED,
        )

    return run


def updated_at_forced(staging: uuid.UUID) -> Callable[[Connection], bool]:
    """As the owner, a legal transition that names an old updated_at: the guard writes now()."""

    def run(conn: Connection) -> bool:
        conn.execute(
            text(
                f"UPDATE {TABLE} SET state = 'qualified', smoke_evidence_sha256 = :e, "
                "updated_at = '2000-01-01T00:00:00Z' WHERE id = :i"
            ),
            {"e": SMOKE, "i": str(staging)},
        )
        stamped = conn.execute(
            text(f"SELECT updated_at FROM {TABLE} WHERE id = :i"), {"i": str(staging)}
        ).scalar()
        return stamped is not None and stamped.year > 2000

    return run


def app_insert(
    w: World, deployment: uuid.UUID, binding: uuid.UUID, *, marker: str = "", **over: str
) -> Callable[[Connection], bool]:
    """As sovra_app, a `created` insert whose identity is the deployment's and binding's except for
    `over`; True when the guard refuses it as an identity mismatch."""

    def run(conn: Connection) -> bool:
        alias, gateway_model_id = conn.execute(
            text("SELECT alias, gateway_model_id FROM gateway_alias_bindings WHERE id = :i"),
            {"i": str(binding)},
        ).one()
        values = {
            "o": str(w.org["a"]), "p": str(w.project["a"]), "v": str(w.version["a"]), "d": str(deployment),
            "b": str(binding), "a": alias, "g": gateway_model_id, "sha": "1" * 64, "wd": "sha256:" + "2" * 64,
            "prov": "local_nvidia", "vllm": "0.11.0", "ref": f"openbao://kv/serving/deployments/{deployment}/key",
        }  # fmt: skip
        values.update(over)
        as_app(conn, w.org["a"])
        return refused_by(
            conn,
            f"INSERT INTO {TABLE} (organization_id, project_id, model_version_id, serving_deployment_id, "
            "gateway_alias_binding_id, alias, gateway_model_id, serving_config_sha256, weights_digest, "
            "serving_provider, vllm_version, engine_key_ref, created_by) "
            "VALUES (:o, :p, :v, :d, :b, :a, :g, :sha, :wd, :prov, :vllm, :ref, 'probe')",
            values,
            marker or MISMATCH,
        )

    return run


def section_trigger(w: World) -> None:
    """The guard's own clauses, each probed so that only that clause can refuse."""
    staging = w.staged("staging")[2]
    other_deployment = w.deployment()
    other_binding = w.binding(other_deployment)
    check(
        "S7: baseline: a legal transition with no identity change is admitted (as the owner)",
        probe(w, None, owner_legal(staging)),
    )
    changes = {
        "id": f"'{uuid.uuid4()}'",
        "organization_id": f"'{w.org['b']}'",
        "project_id": f"'{w.project['b']}'",
        "model_version_id": f"'{w.version2}'",
        "serving_deployment_id": f"'{other_deployment}'",
        "gateway_alias_binding_id": f"'{other_binding}'",
        "alias": "'staging/other'",
        "gateway_model_id": "'sovra-other'",
        "serving_config_sha256": f"'{'3' * 64}'",
        "weights_digest": f"'sha256:{'3' * 64}'",
        "serving_provider": "'byoc_kubernetes'",
        "vllm_version": "'0.12.0'",
        "engine_key_ref": "'openbao://other'",
        "created_by": "'other'",
        "created_at": "created_at - interval '1 day'",
    }
    check(
        "S7: every immutable identity column of the migration is probed",
        set(changes) == set(MIG.IDENTITY),
    )
    for column, value in changes.items():
        check(
            f"S7: a legal transition that also changes {column} is refused by the guard (transition_refused), as the owner",
            probe(w, None, owner_identity_change(staging, column, value)),
        )
    qualified = w.staged("qualified")[2]
    check(
        "S7: qualified -> withdrawn is admitted with the evidence unchanged (baseline)",
        not probe(
            w,
            None,
            lambda conn: refused(
                conn, f"UPDATE {TABLE} SET state = 'withdrawn' WHERE id = :i", {"i": str(qualified)}
            ),
        ),
    )
    check(
        "S7: ... and refused when it changes the smoke evidence",
        probe(w, None, evidence_change(qualified)),
    )
    check(
        "S7: the guard stamps updated_at itself (a written old value is replaced by now())",
        probe(w, None, updated_at_forced(staging)),
    )

    deployment = w.deployment()
    binding = w.binding(deployment)
    sibling = w.binding(w.deployment())
    with w.owner.connect() as conn:
        sibling_alias, sibling_model = conn.execute(
            text("SELECT alias, gateway_model_id FROM gateway_alias_bindings WHERE id = :i"),
            {"i": str(sibling)},
        ).one()
    check(
        "S7: baseline: the exact identity is admitted as sovra_app",
        not probe(w, None, app_insert(w, deployment, binding)),
    )
    for label, over in (
        ("another model version", {"v": str(w.version2)}),
        ("another serving config", {"sha": "3" * 64}),
        ("another weights digest", {"wd": "sha256:" + "3" * 64}),
        ("another serving provider", {"prov": "byoc_kubernetes"}),
        ("another vLLM version", {"vllm": "0.12.0"}),
        ("another engine key reference", {"ref": "openbao://other"}),
        ("another gateway model id", {"g": "sovra-other"}),
        ("another alias", {"a": "staging/other"}),
        ("another project of the same organization", {"p": str(w.project2)}),
        (
            "a binding of another deployment (its own alias and model id)",
            {"b": str(sibling), "a": sibling_alias, "g": sibling_model},
        ),
    ):
        check(
            f"S7: an insert with {label} is refused as an identity mismatch",
            probe(w, None, app_insert(w, deployment, binding, **over)),
        )

    # a deployment with no engine key reference (NULL): a staging naming one is still a mismatch
    keyless = w.deployment(with_key=False)
    keyless_binding = w.binding(keyless)
    check(
        "S7: an insert naming an engine key reference its keyless deployment does not have is refused (NULL-safe compare)",
        probe(w, None, app_insert(w, keyless, keyless_binding, ref="openbao://other")),
    )

    # the store maps that refusal (a check violation, an IntegrityError on the driver) to its code
    store_module: Any = ds  # the proof swaps the store's binding read for a doctored one
    real = store_module._binding

    def loose(session: Any, ctx: Any, binding_id: uuid.UUID) -> Any:
        found: Any = real(session, ctx, binding_id)
        return SimpleNamespace(
            id=found.id, deployment_id=found.deployment_id, alias=f"{found.alias}-x",
            gateway_model_id=found.gateway_model_id, state=found.state,
        )  # fmt: skip

    fresh = w.deployment()
    fresh_binding = w.binding(fresh)
    store_module._binding = loose
    try:
        got = w.store(ds.create_staging, actor=ACTOR, deployment_id=fresh, binding_id=fresh_binding)
    finally:
        store_module._binding = real
    check(
        f"S7: through the store, the guard's identity refusal is identity_mismatch ({got})",
        got == "identity_mismatch",
    )


GUARD = MIG.GUARD_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
_EVIDENCE_CLAUSE = (
    "OR (OLD.smoke_evidence_sha256 IS NOT NULL "
    "AND NEW.smoke_evidence_sha256 IS DISTINCT FROM OLD.smoke_evidence_sha256) "
)
_MISMATCH_RAISE = "RAISE EXCEPTION 'deployment_staging_identity_mismatch' USING ERRCODE = '23514';"


def _without(fragment: str, replacement: str = "") -> str:
    assert GUARD.count(fragment) == 1, fragment
    return GUARD.replace(fragment, replacement)


def section_faults(w: World) -> None:
    """Each fault from the FTF-1008-P1 list, applied in a rolled-back owner transaction: the same
    probe that is GREEN above turns RED."""
    created = w.staged("created")[2]
    staging = w.staged("staging")[2]
    deployment = w.deployment()
    binding = w.binding(deployment)
    b_deployment = w.deployment("b")
    b_binding = w.binding(b_deployment, "b")
    qualified = w.staged("qualified")[2]
    failed = w.staged("failed")[2]
    live_deployment, live_binding, _ = w.staged("qualified")
    faults: list[tuple[str, str, Callable[[Connection], bool]]] = [
        (
            "failed -> staging admitted (FTF-1008-P1-F1)",
            _without(
                "(OLD.state = 'created' AND NEW.state = 'staging')",
                "(OLD.state IN ('created', 'failed') AND NEW.state = 'staging')",
            ),
            terminal_transition(w, failed, "staging"),
        ),
        (
            "the live predicate shrunk to ('created', 'staging') (FTF-1008-P1-F1)",
            f"DROP INDEX {LIVE_INDEX}; CREATE UNIQUE INDEX {LIVE_INDEX} ON {TABLE} "
            "(serving_deployment_id) WHERE state IN ('created', 'staging')",
            app_insert(w, live_deployment, live_binding, marker=LIVE_INDEX),
        ),
        (
            "transition trigger removed",
            f"DROP TRIGGER deployment_stagings_guard ON {TABLE}",
            bad_transition(w, staging, "withdrawn"),
        ),
        (
            "the guard's identity clause removed",
            _without(f"IF {MIG._CHANGED} OR NOT", "IF NOT"),
            owner_identity_change(staging, "alias", "'staging/other'"),
        ),
        (
            "identity-column UPDATE granted to sovra_app",
            f'GRANT UPDATE ON {TABLE} TO "sovra_app"',
            lambda conn: not conn.execute(
                text("SELECT has_column_privilege('sovra_app', :t, 'alias', 'UPDATE')"),
                {"t": TABLE},
            ).scalar(),
        ),
        (
            "smoke evidence immutability removed",
            _without(_EVIDENCE_CLAUSE),
            evidence_change(qualified),
        ),
        (
            "the insert identity check removed",
            _without(_MISMATCH_RAISE, "NULL;"),
            app_insert(w, deployment, binding, a="staging/other"),
        ),
        (
            "updated_at not stamped by the guard",
            _without("NEW.updated_at := now(); "),
            updated_at_forced(staging),
        ),
        (
            "cross-organisation binding FK accepted",
            f"ALTER TABLE {TABLE} DROP CONSTRAINT fk_deployment_stagings_binding",
            owner_guard_off(
                raw_insert(w, state="created", deployment=deployment, binding=b_binding)
            ),
        ),
        (
            "allow-all policy",
            f"CREATE POLICY allow_all ON {TABLE} FOR ALL USING (true) WITH CHECK (true)",
            other_org_reads(w, created),
        ),
        ("DELETE granted", f'GRANT DELETE ON {TABLE} TO "sovra_app"', no_delete_grant),
        (
            "production state accepted",
            f"ALTER TABLE {TABLE} DROP CONSTRAINT ck_deployment_stagings_state",
            owner_guard_off(
                raw_insert(w, state="production", deployment=deployment, binding=binding)
            ),
        ),
        (
            "second live staging accepted",
            f"DROP INDEX uq_{TABLE}_live_deployment",
            lambda conn: (
                conn.execute(
                    text(f"ALTER TABLE {TABLE} DISABLE TRIGGER deployment_stagings_guard")
                ),
                conn.execute(
                    text(raw_insert(w, state="created", deployment=deployment, binding=binding))
                ),
                refused(
                    conn, raw_insert(w, state="created", deployment=deployment, binding=binding), {}
                ),
            )[-1],
        ),
        (
            "cross-organisation FK accepted",
            f"ALTER TABLE {TABLE} DROP CONSTRAINT fk_deployment_stagings_deployment",
            owner_guard_off(
                raw_insert(w, state="created", deployment=b_deployment, binding=binding)
            ),
        ),
    ]
    for label, ddl, run in faults:
        baseline = probe(w, None, run)
        faulted = probe(w, ddl, run)
        check(
            f"S6 fault '{label}': its probe is GREEN unfaulted and RED with the fault",
            baseline and not faulted,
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
    world = World(owner, factory)
    section_store(world)
    section_guard(world)
    section_privileges(world)
    section_isolation(world)
    section_checks(world)
    section_trigger(world)
    section_faults(world)
    finish()


if __name__ == "__main__":
    main()
