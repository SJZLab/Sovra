#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-1003-P2 -- serving deployment record, local-provider serving controller, CLI (no network,
no database, no engine).

Isolated tests of the real modules: the record store and its binding run on a real SQLite
database built with the migration's partial unique indexes and an equivalent lifecycle trigger;
the approval gate's database reads are scenario doubles (the real gate on Postgres is
tests/integration/test_ftf_1003_p2_serving.py); the controller runs the REAL local provider
(FTF-0803) on FTF-0705's recorded host double (simulated GPU, CLAUDE.md "GPU evidence until
release"), launches a REAL process -- the stand-in engine (tests/tasks/ftf_1003_stand_in_engine.py)
-- and supervises it through its real HTTP API, signals and exit. The pinned engine itself is
launched by the integration test.

Acceptance (P2 part): "Deploy actual pinned private vLLM from approved artifact with controlled
lifecycle and resources." Negative (P2 part): "arbitrary remote code/model load are denied" (an
unapproved, unverified or foreign version never starts a process).

Run: uv run python3 tests/tasks/test_ftf_1003_p2.py
"""

# mypy: disable-error-code="misc,arg-type,assignment,return-value,method-assign,union-attr,index"
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]

import ftf_1003_mutant_exit as mutant_exit  # noqa: E402
import ftf_1003_serving_harness as harness  # noqa: E402
import test_ftf_0705 as t5  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import DBAPIError, IntegrityError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.deploy import __main__ as cli  # noqa: E402
from workers.deploy import serving_store_binding as binding  # noqa: E402
from workers.deploy.adapters.vllm_adapter import serving_config_compiler as sc  # noqa: E402
from workers.deploy.adapters.vllm_adapter import vllm_serving_controller as vc  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402

from app.db.tenant_context import TenantContext  # noqa: E402
from app.serving import serving_deployment_store as store  # noqa: E402


def _load(name: str, path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


p1 = _load("ftf1003p1_for_p2", "tests/tasks/test_ftf_1003_p1.py")
t803 = _load("ftf0803_for_1003", "tests/tasks/test_ftf_0803.py")

CID = "FTF-1003-P2"
FAILURES: list[str] = []
ORG = uuid.UUID("1a1a1a1a-2b2b-4c3c-8d4d-5e5e5e5e5e5e")
ORG2 = uuid.UUID("2a2a2a2a-3b3b-4c3c-8d4d-6e6e6e6e6e6e")
PROJECT = uuid.UUID("3a3a3a3a-4b4b-4c4c-8d4d-7e7e7e7e7e7e")
PROJECT2 = uuid.UUID("4a4a4a4a-5b5b-4c4c-8d4d-8e8e8e8e8e8e")
VERSION = uuid.UUID("5a5a5a5a-6b6b-4c4c-8d4d-9e9e9e9e9e9e")
ACTOR = store.ServingDeploymentActor("worker", "vllm-serving-controller", "req-p2")
STAND_IN = ROOT / "tests" / "tasks" / "ftf_1003_stand_in_engine.py"
DIGEST = "sha256:" + "a" * 64
CONFIG_SHA = "b" * 64


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if mutant_exit.mutant_run():
            # the mutation gate's marker (set only for a mutant run, never a baseline): the
            # first failed check already kills the mutant; stop here, ending every process this
            # proof started so none keeps the gate's output pipe open
            mutant_exit.end_mutant_run(f"FAIL [{CID}] {description}")


def code_of(action: Callable[[], object]) -> str | None:
    try:
        action()
    except store.ServingDeploymentError as exc:
        check(f"refusal text is its code ({exc})", str(exc) == exc.code)
        return exc.code
    return None


# -- the record store on SQLite ----------------------------------------------------------------

DDL = """
CREATE TABLE serving_deployments (
  id CHAR(32) PRIMARY KEY, organization_id CHAR(32) NOT NULL, project_id CHAR(32) NOT NULL,
  model_version_id CHAR(32) NOT NULL, deployment_key VARCHAR(64) NOT NULL,
  serving_provider VARCHAR(32) NOT NULL, serving_config_sha256 VARCHAR(64) NOT NULL,
  weights_digest VARCHAR(71) NOT NULL, vllm_version VARCHAR(32) NOT NULL,
  endpoint VARCHAR(128) NOT NULL, health_endpoint VARCHAR(128) NOT NULL,
  provider_ref VARCHAR(128) NOT NULL, state VARCHAR(16) NOT NULL, failure_code VARCHAR(64),
  created_by VARCHAR(200) NOT NULL, created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, terminated_at DATETIME,
  engine_key_ref VARCHAR(512), tool_call_parser VARCHAR(32))
"""
TRIGGER = """
CREATE TRIGGER serving_deployments_lifecycle BEFORE UPDATE ON serving_deployments
WHEN NOT ((OLD.state = NEW.state AND OLD.state IN ('ready', 'unknown', 'starting'))
  OR (OLD.state = 'starting' AND NEW.state IN ('ready', 'failed', 'unknown', 'terminated'))
  OR (OLD.state = 'ready' AND NEW.state IN ('failed', 'unknown', 'terminated'))
  OR (OLD.state = 'unknown' AND NEW.state IN ('ready', 'failed', 'terminated'))
  OR (OLD.state = 'failed' AND NEW.state = 'terminated'))
BEGIN SELECT RAISE(ABORT, 'serving_deployment_transition_refused'); END
"""


class PgOrig:
    def __init__(self, name: str | None, message: str) -> None:
        self.diag = type("Diag", (), {"constraint_name": name})()
        self.message = message

    def __str__(self) -> str:
        return self.message


def pg_name(message: str) -> str | None:
    if "serving_deployments.deployment_key" in message:
        return "uq_serving_deployments_live_key"
    if "serving_deployments.endpoint" in message:
        return "uq_serving_deployments_live_endpoint"
    if "serving_deployments.health_endpoint" in message:
        return "uq_serving_deployments_live_health_endpoint"
    if message.endswith("serving_deployments.id"):
        return "serving_deployments_pkey"
    return None


class PgLikeSession(Session):
    """A real SQLite session whose refused flush reports its index the way psycopg does."""

    def flush(self, objects: Any = None) -> None:
        try:
            super().flush(objects)
        except IntegrityError as exc:
            message = str(exc.orig)
            raise IntegrityError(
                exc.statement, exc.params, PgOrig(pg_name(message), message)
            ) from None


def passthrough(
    session: Session, organization_id: uuid.UUID, statement: Any, params: Any = None
) -> Any:
    return session.execute(statement)


class Audit:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def __call__(self, session: Session, **kwargs: Any) -> None:
        self.events.append(kwargs)


class Gate:
    """Scenario doubles for the approval gate's database reads (each from model_role_crud /
    model_version_crud); the real reads run on Postgres in the integration test."""

    def __init__(self) -> None:
        self.version = types.SimpleNamespace(
            id=VERSION,
            project_id=PROJECT,
            import_kind="full_weight",
            adapter_only=False,
            trainable_artifact_id=uuid.uuid4(),
            weights_digest=DIGEST,
            tool_call_parser=None,
        )
        self.artifact = types.SimpleNamespace(source_type="local_filesystem", source_uri="m/x")
        self.missing = False
        self.validated = True
        self.roles: frozenset[str] = frozenset({"candidate"})
        self.usable = True
        self.license = True
        self.artifact_found = True
        self.calls: list[tuple[Any, ...]] = []

    def install(self) -> Callable[[], None]:
        saved = {
            n: getattr(store, n)
            for n in (
                "get_model_version",
                "is_validated",
                "_active_roles",
                "_artifact_of",
                "_weights_artifact_usable",
                "_license_accepted",
            )
        }

        def get_model_version(session: Any, context: Any, project_id: Any, version_id: Any) -> Any:
            self.calls.append(("get", context.organization_id, project_id, version_id))
            if self.missing or project_id != PROJECT or version_id != VERSION:
                raise store.ModelVersionNotFoundError("x")
            return self.version

        store.get_model_version = get_model_version
        store.is_validated = lambda s, c, v: self.validated and v is self.version
        store._active_roles = lambda s, c, v: self.roles if v is self.version else frozenset()
        store._artifact_of = lambda s, c, i: (
            self.artifact
            if self.artifact_found and i == self.version.trainable_artifact_id
            else None
        )
        store._weights_artifact_usable = lambda v, a: self.usable and a is self.artifact
        store._license_accepted = lambda a: self.license and a is self.artifact

        def restore() -> None:
            for name, value in saved.items():
                setattr(store, name, value)

        return restore


@contextlib.contextmanager
def sqlite_world() -> Iterator[tuple[sessionmaker[Session], Audit, Gate]]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=__import__("sqlalchemy.pool", fromlist=["StaticPool"]).StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(text(DDL))
        conn.execute(text(TRIGGER))
        conn.execute(
            text(
                "CREATE UNIQUE INDEX uq_key ON serving_deployments "
                "(organization_id, project_id, deployment_key) WHERE state <> 'terminated'"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX uq_endpoint ON serving_deployments (endpoint) "
                "WHERE state <> 'terminated'"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX uq_health ON serving_deployments (health_endpoint) "
                "WHERE state <> 'terminated'"
            )
        )
    audit, gate = Audit(), Gate()
    saved = (store.execute_tenant_scoped, store.write_audit_event)
    store.execute_tenant_scoped = passthrough
    store.write_audit_event = audit
    restore = gate.install()
    try:
        yield sessionmaker(bind=engine, class_=PgLikeSession, expire_on_commit=False), audit, gate
    finally:
        store.execute_tenant_scoped, store.write_audit_event = saved
        restore()
        engine.dispose()


def fields(**over: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "project_id": PROJECT,
        "model_version_id": VERSION,
        "deployment_key": "support-prod",
        "serving_provider": "local_nvidia",
        "serving_config_sha256": CONFIG_SHA,
        "weights_digest": DIGEST,
        "vllm_version": "0.34.0",
        "endpoint": "127.0.0.1:8100",
        "health_endpoint": "127.0.0.1:8101",
        "provider_ref": "lease-1",
    }
    values.update(over)
    return values


def store_suite() -> None:
    check(
        "error codes are declared",
        set(store.ERROR_CODES)
        >= {
            "model_version_not_found",
            "model_version_not_approved",
            "artifact_not_usable",
            "license_not_accepted",
            "transition_refused",
            "state_changed",
        },
    )
    try:
        store.ServingDeploymentError("nope")
        check("unknown code refused", False)
    except ValueError:
        pass
    for spelled in (" deployment_not_found", "Deployment_Not_Found", "deployment_not_found "):
        try:
            store.ServingDeploymentError(spelled)
            check(f"code {spelled!r} is not folded", False)
        except ValueError:
            pass
    check("states", store.STATES == ("starting", "ready", "failed", "unknown", "terminated"))
    check("providers", store.PROVIDERS == ("local_nvidia", "byoc_kubernetes"))
    ctx = TenantContext(organization_id=ORG)
    with sqlite_world() as (factory, audit, gate):
        s = factory()
        # approval gate
        approve = lambda: store.approve_for_serving(s, ctx, PROJECT, VERSION)  # noqa: E731
        approved = approve()
        check(
            "approved version",
            approved.version is gate.version and approved.artifact is gate.artifact,
        )
        check("gate reads this org", gate.calls[-1] == ("get", ORG, PROJECT, VERSION))
        check(
            "invalid ids",
            code_of(lambda: store.approve_for_serving(s, ctx, str(PROJECT), VERSION))
            == "invalid_request",
        )
        check(
            "invalid version id",
            code_of(lambda: store.approve_for_serving(s, ctx, PROJECT, str(VERSION)))
            == "invalid_request",
        )
        check(
            "other project = missing",
            code_of(lambda: store.approve_for_serving(s, ctx, PROJECT2, VERSION))
            == "model_version_not_found",
        )
        for attr, value, code in (
            ("missing", True, "model_version_not_found"),
            ("validated", False, "model_version_not_approved"),
            ("roles", frozenset(), "model_version_not_approved"),
            ("usable", False, "artifact_not_usable"),
            ("artifact_found", False, "artifact_not_usable"),
            ("license", False, "license_not_accepted"),
        ):
            saved = getattr(gate, attr)
            setattr(gate, attr, value)
            check(f"gate {attr}={value!r} -> {code}", code_of(approve) == code)
            setattr(gate, attr, saved)
        for attr, value, code in (
            ("import_kind", "adapter", "not_weight_backed"),
            ("adapter_only", True, "not_weight_backed"),
            ("import_kind", "endpoint", "not_weight_backed"),
            ("trainable_artifact_id", None, "not_weight_backed"),
            ("import_kind", "Adapter", "not_weight_backed"),
            ("import_kind", " adapter", "not_weight_backed"),
            ("import_kind", "Full_Weight", "not_weight_backed"),
            ("import_kind", "full_weight ", "not_weight_backed"),
        ):
            saved = getattr(gate.version, attr)
            setattr(gate.version, attr, value)
            check(f"version {attr}={value!r} -> {code}", code_of(approve) == code)
            setattr(gate.version, attr, saved)
        for source in (
            "private_s3",
            "huggingface",
            "private_registry",
            "Local_Filesystem",
            " local_filesystem",
        ):
            gate.artifact.source_type = source
            check(
                f"source {source} not served here",
                code_of(approve) == "artifact_source_not_supported",
            )
        gate.artifact.source_type = "local_filesystem"

        # create
        for name, value in (
            ("deployment_key", "Bad"),
            ("deployment_key", 1),
            ("deployment_key", "x" * 65),
            ("serving_config_sha256", "B" * 64),
            ("serving_config_sha256", "b" * 63),
            ("weights_digest", "a" * 64),
            ("vllm_version", ""),
            ("vllm_version", "a b"),
            ("endpoint", ""),
            ("endpoint", "x" * 129),
            ("health_endpoint", " "),
            ("provider_ref", "l\x00"),
            ("provider_ref", ""),
            ("serving_provider", "local"),
        ):
            check(
                f"create {name}={value!r} invalid",
                code_of(
                    lambda n=name, v=value: store.create_deployment(
                        s, ctx, ACTOR, **fields(**{n: v})
                    )
                )
                == "invalid_request",
            )
        check(
            "create re-runs the gate",
            code_of(lambda: store.create_deployment(s, ctx, ACTOR, **fields(project_id=PROJECT2)))
            == "model_version_not_found",
        )
        check(
            "create refuses a digest other than the version's",
            code_of(
                lambda: store.create_deployment(
                    s, ctx, ACTOR, **fields(weights_digest="sha256:" + "c" * 64)
                )
            )
            == "artifact_not_usable",
        )
        for recorded in (
            DIGEST.upper(),
            None,
            "sha256:" + "\u00e9" * 64,
            DIGEST.removeprefix("sha256:"),
        ):
            gate.version.weights_digest = recorded
            check(
                f"create refuses the recorded digest {str(recorded)[:12]!r}",
                code_of(lambda: store.create_deployment(s, ctx, ACTOR, **fields()))
                == "artifact_not_usable",
            )
        gate.version.weights_digest = DIGEST
        row = store.create_deployment(s, ctx, ACTOR, **fields())
        check("created starting", row.state == "starting" and row.failure_code is None)
        check(
            "created identity",
            (
                row.organization_id,
                row.project_id,
                row.model_version_id,
                row.deployment_key,
                row.serving_provider,
                row.serving_config_sha256,
                row.weights_digest,
                row.vllm_version,
                row.endpoint,
                row.health_endpoint,
                row.provider_ref,
                row.created_by,
            )
            == (
                ORG,
                PROJECT,
                VERSION,
                "support-prod",
                "local_nvidia",
                CONFIG_SHA,
                DIGEST,
                "0.34.0",
                "127.0.0.1:8100",
                "127.0.0.1:8101",
                "lease-1",
                "vllm-serving-controller",
            ),
        )
        event = audit.events[-1]
        check(
            "create audit",
            event["action"] == "serving_deployment.create"
            and event["resource_type"] == "serving_deployment"
            and event["resource_id"] == str(row.id)
            and event["organization_id"] == ORG
            and event["actor_id"] == "vllm-serving-controller"
            and event["actor_type"] == "worker"
            and event["request_id"] == "req-p2"
            and event["details"]
            == {
                "model_version_id": str(VERSION),
                "serving_provider": "local_nvidia",
                "serving_config_sha256": CONFIG_SHA,
            },
        )
        s.commit()
        check(
            "live key in use",
            code_of(
                lambda: store.create_deployment(
                    s,
                    ctx,
                    ACTOR,
                    **fields(endpoint="127.0.0.1:9100", health_endpoint="127.0.0.1:9101"),
                )
            )
            == "deployment_key_in_use",
        )
        check(
            "live endpoint in use",
            code_of(
                lambda: store.create_deployment(
                    s,
                    ctx,
                    ACTOR,
                    **fields(deployment_key="other", health_endpoint="127.0.0.1:9102"),
                )
            )
            == "endpoint_in_use",
        )
        check(
            "live health endpoint in use",
            code_of(
                lambda: store.create_deployment(
                    s, ctx, ACTOR, **fields(deployment_key="other2", endpoint="127.0.0.1:9200")
                )
            )
            == "endpoint_in_use",
        )
        named = uuid.uuid4()
        chosen = store.create_deployment(
            s,
            ctx,
            ACTOR,
            **fields(deployment_key="named", endpoint="e-named", health_endpoint="h-named"),
            deployment_id=named,
        )
        s.commit()
        check("a controller-chosen id names the record (FTF-1003-P4)", chosen.id == named)
        check(
            "the same id again -> deployment_id_in_use",
            code_of(
                lambda: store.create_deployment(
                    s,
                    ctx,
                    ACTOR,
                    **fields(deployment_key="named2", endpoint="e-n2", health_endpoint="h-n2"),
                    deployment_id=named,
                )
            )
            == "deployment_id_in_use",
        )
        check(
            "an id that is not a UUID -> invalid_request",
            code_of(
                lambda: store.create_deployment(
                    s,
                    ctx,
                    ACTOR,
                    **fields(deployment_key="named3", endpoint="e-n3", health_endpoint="h-n3"),
                    deployment_id=str(named),
                )
            )
            == "invalid_request",
        )
        s.execute(text("DELETE FROM serving_deployments WHERE deployment_key = 'named'"))
        s.commit()
        check(
            "the refused inserts left one row",
            s.execute(text("SELECT count(*) FROM serving_deployments")).scalar() == 1,
        )
        original_flush = PgLikeSession.flush

        def unrelated(self: Session, objects: Any = None) -> None:
            raise IntegrityError("x", {}, PgOrig("fk_serving_deployments_project", "fk"))

        PgLikeSession.flush = unrelated  # type: ignore[method-assign]
        try:
            store.create_deployment(s, ctx, ACTOR, **fields(deployment_key="k2", endpoint="e2"))
            check("an unrelated integrity error propagates", False)
        except IntegrityError:
            pass
        finally:
            PgLikeSession.flush = original_flush  # type: ignore[method-assign]
        s.rollback()

        # get
        got = store.get_deployment(s, ctx, PROJECT, row.id)
        check("get", got.id == row.id)
        check(
            "get invalid",
            code_of(lambda: store.get_deployment(s, ctx, PROJECT, str(row.id)))
            == "invalid_request",
        )
        check(
            "get invalid project",
            code_of(lambda: store.get_deployment(s, ctx, "p", row.id)) == "invalid_request",
        )
        check(
            "get other project = missing",
            code_of(lambda: store.get_deployment(s, ctx, PROJECT2, row.id))
            == "deployment_not_found",
        )
        other = TenantContext(organization_id=ORG2)
        check(
            "get other org = missing",
            code_of(lambda: store.get_deployment(s, other, PROJECT, row.id))
            == "deployment_not_found",
        )
        check(
            "get unknown id",
            code_of(lambda: store.get_deployment(s, ctx, PROJECT, uuid.uuid4()))
            == "deployment_not_found",
        )

        # transitions
        def move(observed: str, state: str, code: str | None = None, deployment: Any = row) -> Any:
            return store.transition_deployment(
                s,
                ctx,
                ACTOR,
                project_id=PROJECT,
                deployment_id=deployment.id,
                observed=observed,
                state=state,
                failure_code=code,
            )

        for observed, state, code in (
            ("nope", "ready", None),
            ("starting", "gone", None),
            ("starting", "failed", None),
            ("starting", "ready", "x"),
            ("starting", "unknown", "engine_exited"),
            ("starting", "failed", "Bad"),
            ("starting", "failed", "_x"),
            ("starting", "failed", "a" * 65),
            (" starting", "ready", None),
            ("Starting", "ready", None),
            ("starting", "Ready", None),
            ("starting", " ready", None),
            ("starting", "Failed", "engine_exited"),
        ):
            check(
                f"transition {observed}->{state} ({code}) invalid",
                code_of(lambda o=observed, st=state, c=code: move(o, st, c)) == "invalid_request",
            )
        check(
            "observed state must match",
            code_of(lambda: move("ready", "unknown")) == "state_changed",
        )
        ready = move("starting", "ready")
        check("starting -> ready", ready.state == "ready" and ready.terminated_at is None)
        check(
            "transition audit",
            audit.events[-1]["action"] == "serving_deployment.transition"
            and audit.events[-1]["details"]
            == {"from": "starting", "to": "ready", "failure_code": None}
            and audit.events[-1]["resource_id"] == str(row.id),
        )
        check(
            "ready -> starting refused",
            code_of(lambda: move("ready", "starting")) == "transition_refused",
        )
        s.rollback()
        unknown = move("ready", "unknown")
        check("ready -> unknown", unknown.state == "unknown")
        check("unknown -> ready", move("unknown", "ready").state == "ready")
        failed = move("ready", "failed", "engine_exited")
        check(
            "ready -> failed with its code",
            failed.state == "failed" and failed.failure_code == "engine_exited",
        )
        check(
            "failed -> ready refused",
            code_of(lambda: move("failed", "ready")) == "transition_refused",
        )
        s.rollback()
        done = move("failed", "terminated")
        check(
            "failed -> terminated keeps the code",
            done.state == "terminated"
            and done.failure_code == "engine_exited"
            and done.terminated_at is not None,
        )
        check(
            "terminated is final",
            code_of(lambda: move("terminated", "ready")) == "transition_refused",
        )
        s.rollback()
        second = store.create_deployment(s, ctx, ACTOR, **fields())
        check("a terminated deployment frees its key and endpoint", second.state == "starting")
        closed = move("starting", "terminated", "controller_lost", second)
        check("starting -> terminated may carry a code", closed.failure_code == "controller_lost")
        original_execute = PgLikeSession.execute

        def other_error(self: Session, statement: Any, *a: Any, **k: Any) -> Any:
            if getattr(statement, "is_dml", False) and statement.is_update:
                raise DBAPIError("x", {}, PgOrig(None, "deadlock detected"))
            return original_execute(self, statement, *a, **k)

        third = store.create_deployment(s, ctx, ACTOR, **fields())
        PgLikeSession.execute = other_error  # type: ignore[method-assign]
        try:
            store.transition_deployment(
                s,
                ctx,
                ACTOR,
                project_id=PROJECT,
                deployment_id=third.id,
                observed="starting",
                state="ready",
            )
            check("an unrelated database error propagates", False)
        except (DBAPIError, store.ServingDeploymentError) as exc:
            check(
                "an unrelated database error propagates as itself",
                isinstance(exc, DBAPIError) and not isinstance(exc, store.ServingDeploymentError),
            )
        finally:
            PgLikeSession.execute = original_execute  # type: ignore[method-assign]
        s.close()


def binding_suite() -> None:
    try:
        binding.SqlServingStore.from_environment({}, ORG, request_id="r")
        check("from_environment needs a URL", False)
    except ValueError as exc:
        check("from_environment names the variable", "SOVRA_DATABASE_URL" in str(exc))
    check("binding variable", binding.DATABASE_URL_ENV == "SOVRA_DATABASE_URL")
    with sqlite_world() as (factory, _audit, gate):
        contexts: list[Any] = []

        @contextlib.contextmanager
        def scoped(session_factory: Any, context: Any) -> Iterator[Session]:
            contexts.append(context)
            session = session_factory()
            try:
                yield session
                session.commit()
            finally:
                session.close()

        saved = binding.tenant_scoped_session_for
        binding.tenant_scoped_session_for = scoped
        try:
            sql = binding.SqlServingStore(factory, ORG, request_id="req-b")
            env_store = binding.SqlServingStore.from_environment(
                {"SOVRA_DATABASE_URL": "sqlite://"}, ORG, request_id="req-env"
            )
            check(
                "from_environment keeps the request id for the audit actor",
                env_store._actor.request_id == "req-env" and sql._actor.request_id == "req-b",
            )
            approved = sql.approve(PROJECT, VERSION)
            check(
                "binding approve",
                approved == vc.ApprovedVersion(str(ORG), str(PROJECT), str(VERSION), DIGEST, "m/x"),
            )
            row = sql.create(**fields())
            check(
                "binding create row",
                isinstance(row, vc.DeploymentRow)
                and row.state == "starting"
                and row.project_id == str(PROJECT)
                and row.model_version_id == str(VERSION)
                and row.deployment_key == "support-prod"
                and row.serving_provider == "local_nvidia"
                and row.serving_config_sha256 == CONFIG_SHA
                and row.weights_digest == DIGEST
                and row.vllm_version == "0.34.0"
                and row.endpoint == "127.0.0.1:8100"
                and row.health_endpoint == "127.0.0.1:8101"
                and row.provider_ref == "lease-1"
                and row.failure_code is None,
            )
            got = sql.get(PROJECT, uuid.UUID(row.id))
            check("binding get", got == row)
            moved = sql.transition(
                PROJECT,
                uuid.UUID(row.id),
                observed="starting",
                state="failed",
                failure_code="engine_exited",
            )
            check(
                "binding transition",
                moved.state == "failed" and moved.failure_code == "engine_exited",
            )
            check(
                "binding uses the org context",
                all(c.organization_id == ORG for c in contexts) and len(contexts) == 4,
            )
            check(
                "binding actor",
                sql._actor
                == store.ServingDeploymentActor("worker", "vllm-serving-controller", "req-b"),
            )
        finally:
            binding.tenant_scoped_session_for = saved


# -- the controller ----------------------------------------------------------------------------


_ISSUED_PORTS: set[int] = set()


def free_port() -> int:
    """A free port never handed out before in this run: records left live by earlier cases keep
    their endpoints, so a port the kernel reissues would collide (`endpoint_in_use`)."""
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if port not in _ISSUED_PORTS:
            _ISSUED_PORTS.add(port)
            return port


def recorded_engines(run_dir: Path) -> set[tuple[int, int]]:
    """(engine pid, engine start time) of every run file in the run directory."""
    found: set[tuple[int, int]] = set()
    for path in run_dir.glob("*.json"):
        with contextlib.suppress(OSError, ValueError):
            doc = json.loads(path.read_text())
            if isinstance(doc.get("engine_pid"), int) and isinstance(
                doc.get("engine_start_time"), int
            ):
                found.add((doc["engine_pid"], doc["engine_start_time"]))
    return found


def compute_lease(**kw: Any) -> lp.ComputeLease:
    """The ComputeLease the provider grants for `t803.lease_row()` (holder job-1, epoch 7)."""
    row = t803.lease_row(**kw)
    return lp.ComputeLease(
        provider="local_nvidia",
        status="LEASED",
        lease_id=row.lease_id,
        holder_ref=row.holder_ref,
        state="active",
        device_index=row.device_index,
        device_uuid=row.device_uuid,
        device_name=row.device_name,
        device_memory_total_bytes=row.device_memory_total_bytes,
        min_vram_bytes=row.min_vram_bytes,
        fencing_epoch=row.fencing_epoch,
        acquired_at=row.acquired_at,
        replayed=False,
    )


HOLDER = t803.lease_row().holder_ref
EPOCH = t803.lease_row().fencing_epoch


def check_bound_release(
    label: str, case: Any, *, engine: bool, prefix: tuple[str, ...] = ("acquire",)
) -> None:
    """FTF-0802-F1: the lease was released through ONE kill-and-verify terminate bound to the
    lease's holder and fencing epoch: started=() when no engine ran, started=(the engine's group
    identity,) once it was stopped (never still alive), after nvidia-smi listed the device on this
    host and no compute app on it; the store release carries the same holder and epoch."""
    calls = [c[0] for c in case.leases.calls]
    check(
        f"{label}: lease read back, then released ({calls})",
        calls == [*prefix, "get", "release"],
    )
    release = case.leases.calls[-1][1] if case.leases.calls else ()
    check(
        f"{label}: the store release is bound to holder and epoch ({release})",
        len(release) == 3
        and str(release[0]) == t803.LEASE_A
        and release[1] == HOLDER
        and release[2] == EPOCH,
    )
    check(
        f"{label}: exactly one terminate_now ({len(case.terminations)})",
        len(case.terminations) == 1,
    )
    if len(case.terminations) != 1:
        return
    done = case.terminations[0]
    check(
        f"{label}: terminate_now bound to the lease's holder and epoch ({done['holder_ref']} {done['fencing_epoch']})",
        done["lease_id"] == t803.LEASE_A
        and done["holder_ref"] == HOLDER
        and done["fencing_epoch"] == EPOCH,
    )
    check(
        f"{label}: TERMINATED released ({done['result']})",
        isinstance(done["result"], lp.TerminationResult)
        and done["result"].status == "TERMINATED"
        and done["result"].state == "released",
    )
    started = done["started"]
    if not engine:
        check(f"{label}: started=() (no engine ran) ({started})", started == ())
    else:
        from workers.training import process_identity as pi

        ident = started[0] if started else None
        check(
            f"{label}: started=(the engine group it stopped,) ({started})",
            ident is not None
            and len(started) == 1
            and ident.pgid == ident.leader_pid
            and (ident.leader_pid, ident.leader_start_ticks) in done["recorded_engines"]
            and ident.host_id == pi.current_host_id()
            and ident.boot_id == pi.current_boot_id(),
        )
        check(
            f"{label}: the engine was gone before the release ({done['alive_at_call']})",
            done["alive_at_call"] == [False],
        )
    check(
        f"{label}: nvidia-smi device list then compute apps ({case.host.termination_calls})",
        case.host.termination_calls == [harness.GPU_QUERY, harness.APPS_QUERY],
    )
    check(
        f"{label}: no recorded trainer read, the expiry rule waived by `started`",
        [c[0] for c in case.facts.calls] == ["trainers"],
    )


def check_lease_held(
    label: str, case: Any, code: str, prefix: tuple[str, ...] = ("acquire",)
) -> None:
    """The provider refused to release: TerminationBlocked `code`, no store release call."""
    calls = [c[0] for c in case.leases.calls]
    check(f"{label}: the lease stays held ({calls})", calls == [*prefix, "get"])
    results = [t["result"] for t in case.terminations]
    check(
        f"{label}: the provider answered BLOCKED {code} ({results})",
        len(results) == 1
        and isinstance(results[0], lp.TerminationBlocked)
        and results[0].code == code,
    )


class MemoryStore:
    """The `ServingStore` port over the REAL store module on SQLite (via the real binding)."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        @contextlib.contextmanager
        def scoped(session_factory: Any, context: Any) -> Iterator[Session]:
            session = session_factory()
            try:
                yield session
                session.commit()
            finally:
                session.close()

        binding.tenant_scoped_session_for = scoped
        self.inner = binding.SqlServingStore(factory, ORG, request_id="req-c")
        # the fixture's database is ONE in-memory SQLite connection (StaticPool) shared by every
        # thread: two sessions interleaving their transactions on it can miss committed rows (a
        # CI flake: a test thread's transition read deployment_not_found while the controller
        # polled). Postgres gives each session its own connection; here calls take turns.
        self._lock = threading.RLock()
        self.approve_error: str | None = None
        self.create_error: str | None = None
        # the database becoming unreachable, per call kind
        self.unreachable: set[str] = set()

    def approve(self, project_id: uuid.UUID, version_id: uuid.UUID) -> vc.ApprovedVersion:
        if "approve" in self.unreachable:
            raise vc.StoreUnavailable
        if self.approve_error:
            raise store.ServingDeploymentError(self.approve_error)
        with self._lock:
            return self.inner.approve(project_id, version_id)

    def create(self, **kw: Any) -> vc.DeploymentRow:
        if "create" in self.unreachable:
            raise vc.StoreUnavailable
        if self.create_error:
            raise store.ServingDeploymentError(self.create_error)
        with self._lock:
            return self.inner.create(**kw)

    def get(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> vc.DeploymentRow:
        with self._lock:
            return self.inner.get(project_id, deployment_id)

    def transition(self, *a: Any, **kw: Any) -> vc.DeploymentRow:
        if "transition" in self.unreachable:
            raise vc.StoreUnavailable
        with self._lock:
            return self.inner.transition(*a, **kw)


class Secret:
    def __init__(self, value: str | Exception = "sk-test-key") -> None:
        self.value = value
        self.asked: list[str] = []

    def resolve(self, reference: str) -> str:
        self.asked.append(reference)
        if isinstance(self.value, Exception):
            raise self.value
        return self.value

    # FTF-1006-P3a: the per-deployment key, here the double's own value under a reference at the
    # host reference's `deployments/<id>` path (read through `resolve`, so a double that
    # overrides `resolve` fails minting the same way)
    def deployment_key(self, reference: str, deployment_id: str) -> tuple[str, str]:
        head, _, field = reference.rpartition("/")
        return f"{head}/deployments/{deployment_id}/{field}", self.resolve(reference)

    def delete(self, reference: str) -> None:
        self.deleted = [*getattr(self, "deleted", []), reference]


class Case:
    """One controller under test: real provider on the host double, real compile, real process."""

    def __init__(
        self,
        fx: Any,
        gate: Gate,
        factory: sessionmaker[Session],
        *,
        mode: str = "serve",
        host: Any = None,
        lease_store: Any = None,
        secret: Secret | None = None,
        validate: Callable[[Any], object] | None = None,
        startup: float = 5.0,
        grace: float = 0.5,
        command: list[str] | None = None,
    ) -> None:
        gate.artifact.source_uri = fx.model_uri
        gate.version.weights_digest = fx.artifact.registry_weights_digest
        self.store = MemoryStore(factory)
        self.run_dir = Path(tempfile.mkdtemp(dir=fx.base))
        self.port, self.health_port, self.engine_port = free_port(), free_port(), free_port()
        self.settings = vc.ServingSettings(
            bind_host="127.0.0.1",
            port=self.port,
            health_port=self.health_port,
            engine_port=self.engine_port,
            api_key_secret_ref=p1.SECRET_REF,
            approved_roots=(fx.root,),
            run_dir=self.run_dir,
            min_vram_bytes=8 << 30,
            startup_timeout_s=startup,
            probe_interval_s=0.05,
            stop_grace_s=grace,
        )
        base_host = host or t5.Host()
        base_host.work_dirs.add(os.path.realpath(self.run_dir))
        base_host.existing.add(os.path.realpath(self.run_dir))
        # FTF-0802-F1: the release is a kill-and-verify terminate; nvidia-smi's two termination
        # queries are simulated (CLAUDE.md "GPU evidence until release"): the device list is the
        # recorded host's, the compute apps are the engines in this run directory still alive.
        self.host = harness.ServingHost(base_host, self.run_dir)
        self.leases = lease_store or t803.FakeLeaseStore()
        # no recorded trainer and NOT reap-due: a release is only possible through what the
        # controller itself started (`started`), never through the expiry rule
        self.facts = t803.FakeFacts()
        self.facts.trainer_list = []
        self.facts.due = False
        self.provider = lp.LocalNvidiaProvider(
            approved_paths=lp.ApprovedLocalPaths((str(fx.base),)),
            work_dir=str(self.run_dir),
            min_free_storage_bytes=1,
            object_store=t5.Store(),
            host=self.host,
            lease_store=self.leases,
            termination_facts=self.facts,
        )
        # every terminate_now the controller makes: its arguments, the engines recorded in the
        # run directory at that moment, whether any started group was still alive, the answer
        self.terminations: list[dict[str, Any]] = []
        real_terminate = self.provider.terminate_now

        def recording_terminate(lease_id: str, **kw: Any) -> Any:
            started = kw.get("started")
            entry: dict[str, Any] = {
                "lease_id": lease_id,
                "holder_ref": kw.get("holder_ref"),
                "fencing_epoch": kw.get("fencing_epoch"),
                "started": None if started is None else tuple(started),
                "recorded_engines": recorded_engines(self.run_dir),
                "alive_at_call": [
                    vc._alive(i.leader_pid, i.leader_start_ticks) for i in (started or ())
                ],
            }
            entry["result"] = real_terminate(lease_id, **kw)
            self.terminations.append(entry)
            return entry["result"]

        self.provider.terminate_now = recording_terminate
        self.secret = secret or Secret()
        self.events: list[dict[str, object]] = []
        self.validated: list[Any] = []

        def default_validate(compiled: Any) -> None:
            self.validated.append(compiled)

        self.controller = vc.ServingController(
            organization_id=ORG,
            settings=self.settings,
            store=self.store,
            secrets_source=self.secret,
            provider=self.provider,
            engine_command=command or [sys.executable, str(STAND_IN), mode],
            validate=validate or default_validate,
            emit=self.events.append,
        )
        self.result: Any = None

    def start(self, key: str = "support-prod", serving: dict[str, object] | None = None) -> Any:
        return self.controller.start(
            project_id=PROJECT,
            model_version_id=VERSION,
            deployment_key=key,
            serving=serving if serving is not None else SERVING,
        )

    def start_async(self, key: str = "support-prod") -> threading.Thread:
        thread = threading.Thread(
            target=lambda: setattr(self, "result", self.start(key)), daemon=True
        )
        thread.start()
        return thread

    def start_bounded(self, key: str, timeout: float = 20.0) -> Any:
        """`start` for an outcome that must come back at once (a refusal): one that launches and
        supervises instead would block for good, so it is stopped and reported HUNG after
        `timeout` -- the proof fails in seconds, not at the mutation gate's per-mutant limit."""
        thread = self.start_async(key)
        thread.join(timeout)
        if thread.is_alive():
            self.controller.request_stop()
            thread.join(30)
            return vc.ServingOutcome("HUNG", "start_did_not_return")
        return self.result

    def wait_event(self, name: str, timeout: float = 15.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(e.get("event") == name for e in self.events):
                return True
            time.sleep(0.02)
        return False

    def record(self, deployment_id: str) -> dict[str, Any]:
        path = self.run_dir / deployment_id / "stand-in-record.json"
        for _ in range(100):
            if path.exists():
                with contextlib.suppress(ValueError):
                    return json.loads(path.read_text())
            time.sleep(0.02)
        return {}


SERVING: dict[str, object] = {
    "served_model_name": "support-agent-v7",
    "max_model_len": 4096,
    "max_num_seqs": 16,
    "max_num_queued_reqs": 64,
    "max_request_bytes": 65536,
    "max_output_tokens": 512,
    "max_response_s": 120,
    "gpu_memory_utilization": 0.85,
    "dtype": "bfloat16",
    "tensor_parallel_size": 1,
    "seed": 7,
}


def get_status(url: str) -> int:
    return vc._http("GET", url)[0]


def eventually(probe: Any, timeout: float = 5.0) -> bool:
    """True once `probe()` is truthy, polled for at most `timeout` seconds.

    For waits that are genuinely about startup. Readiness itself is asserted at the sampled
    instant: since FTF-1003-P2-F1 the controller stays ready for one whole probe round
    (`readiness_window_s`), so a healthy engine never lapses between probes.
    """
    deadline = time.monotonic() + timeout
    while True:
        if probe():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


def controller_suite() -> None:
    fx = p1.Fixture()
    try:
        with sqlite_world() as (factory, _audit, gate):
            happy_path(fx, gate, factory)
            failure_modes(fx, gate, factory)
            refusals_before_launch(fx, gate, factory)
            stop_paths(fx, gate, factory)
            review_fixes(fx, gate, factory)
            boundary_pins(fx, gate, factory)
            group_termination(fx, gate, factory)
            unverified_termination(fx, gate, factory)
            store_loss_and_run_file(fx, gate, factory)
            review_round_one(fx, gate, factory)
            readiness_window(fx, gate, factory)
    finally:
        fx.close()


def happy_path(fx: Any, gate: Gate, factory: Any) -> None:
    case = Case(fx, gate, factory)
    thread = case.start_async()
    check("happy: starting emitted", case.wait_event("starting"))
    check("happy: ready emitted", case.wait_event("ready"))
    first = case.events[0]["deployment"]
    assert isinstance(first, dict)
    deployment_id = str(first["id"])
    check(
        "happy: starting row",
        first["state"] == "starting"
        and first["provider_ref"] == t803.LEASE_A
        and first["endpoint"] == f"127.0.0.1:{case.port}"
        and first["health_endpoint"] == f"127.0.0.1:{case.health_port}"
        and first["vllm_version"] == "0.34.0"
        and first["serving_provider"] == "local_nvidia"
        and first["weights_digest"] == fx.artifact.registry_weights_digest,
    )
    compiled = case.validated[0]
    check(
        "happy: pinned validation ran on the compiled inputs",
        len(case.validated) == 1
        and first["serving_config_sha256"] == compiled.serving_config_sha256,
    )
    check("happy: the key reference was resolved", case.secret.asked == [p1.SECRET_REF])
    holder = f"serving:{PROJECT}:support-prod"
    check(
        "happy: one GPU lease for this deployment",
        [c[0] for c in case.leases.calls] == ["acquire"]
        and case.leases.calls[0][1][0] == holder
        and case.leases.calls[0][1][1] == 8 << 30,
    )
    seen = case.record(deployment_id)
    env = seen.get("env", {})
    allowed = set(sc.ENGINE_ENVIRONMENT) | set(vc.LAUNCH_VARIABLES)
    check(
        f"happy: engine environment is exactly the allow-list ({sorted(set(env) - allowed)})",
        set(env) - {"PWD", "SHLVL", "_", "LC_CTYPE"} == allowed,
    )
    base = case.run_dir / deployment_id
    check(
        "happy: launch variables",
        env.get("VLLM_API_KEY") == "sk-test-key"
        and env.get("CUDA_VISIBLE_DEVICES") == t803.REAL_UUID
        and env.get("PATH") == "/usr/bin:/bin"
        and env.get("HOME") == str(base / "home")
        and env.get("TMPDIR") == str(base / "tmp")
        and env.get("XDG_CACHE_HOME") == str(base / "cache"),
    )
    check(
        "happy: compiled engine variables",
        all(env.get(k) == v for k, v in sc.ENGINE_ENVIRONMENT.items()),
    )
    check("happy: argv is exactly the compiled argv", seen.get("argv") == list(compiled.argv))
    check("happy: the engine runs in its own directory", seen.get("cwd") == str(base))
    for sub in ("home", "tmp", "cache"):
        check(f"happy: private {sub} is 0700", (base / sub).stat().st_mode & 0o777 == 0o700)
    run_file = case.run_dir / f"{deployment_id}.json"
    doc = json.loads(run_file.read_text())
    check(
        "happy: run file",
        doc["deployment_id"] == deployment_id
        and doc["lease_id"] == t803.LEASE_A
        and doc["controller_pid"] == os.getpid()
        and doc["controller_start_time"] == vc.process_start_time(os.getpid())
        and vc.process_start_time(doc["engine_pid"]) == doc["engine_start_time"]
        and doc["project_id"] == str(PROJECT),
    )
    check("happy: run file is private", run_file.stat().st_mode & 0o777 == 0o600)
    requests = seen.get("requests", [])
    paths = [
        (r["method"], r["path"], r["auth"]) for r in case.record(deployment_id).get("requests", [])
    ]
    check(
        "happy: probe order: health, unauthenticated models, models, completion",
        paths[:4]
        == [
            ("GET", "/health", False),
            ("GET", "/v1/models", False),
            ("GET", "/v1/models", True),
            ("POST", "/v1/chat/completions", True),
        ],
    )
    posts = [r for r in case.record(deployment_id)["requests"] if r["method"] == "POST"]
    bodies = [p["body"] for p in posts]
    check(
        "happy: bounded uncached probe",
        bodies
        and all(
            b["max_tokens"] == 1 and b["temperature"] == 0 and b["model"] == "support-agent-v7"
            for b in bodies
        )
        and len({b["messages"][0]["content"] for b in bodies}) == len(bodies),
    )
    del requests
    base_url = f"http://127.0.0.1:{case.health_port}"

    # Readiness is fresh for one whole probe round after the last good probe (readiness_window_s:
    # 0.05 s + 50 s here), so every read below is an assertion at the sampled instant -- the
    # P2-F1 window fix, not a wait, is what keeps a healthy engine ready on a loaded runner
    # (readiness_window: ready on every read while each probe takes 3 x the interval).
    check("happy: /health/live 200", get_status(f"{base_url}/health/live") == 200)
    check(
        "happy: /health/ready 200",
        get_status(f"{base_url}/health/ready") == 200,
    )
    check("happy: other paths 404", get_status(f"{base_url}/admin") == 404)
    for path in ("/HEALTH/LIVE", "/health/ready/", "/health/live ", "/Health/Ready"):
        check(
            f"happy: {path!r} is not a health path",
            get_status(f"{base_url}{path.replace(' ', '%20')}") == 404,
        )
    live, ready = case.controller.health()
    check("happy: health() live and ready", live and ready)
    status = case.controller.status(PROJECT, uuid.UUID(deployment_id))
    check(
        "happy: status observes the controller",
        isinstance(status, vc.ServingStatus)
        and status.observed_state == "ready"
        and status.observation == "controller_ready"
        and status.to_dict()["status"] == "STATUS",
    )
    row = status.deployment
    check(
        "happy: status dict carries the whole record and the observation",
        status.to_dict()
        == {
            "provider": "local_nvidia",
            "status": "STATUS",
            "deployment": {
                "id": row.id,
                "project_id": str(PROJECT),
                "model_version_id": row.model_version_id,
                "deployment_key": row.deployment_key,
                "serving_provider": "local_nvidia",
                "serving_config_sha256": row.serving_config_sha256,
                "weights_digest": row.weights_digest,
                "vllm_version": "0.34.0",
                "endpoint": row.endpoint,
                "health_endpoint": row.health_endpoint,
                "provider_ref": row.provider_ref,
                "state": "ready",
                "failure_code": None,
            },
            "observed_state": "ready",
            "observation": "controller_ready",
        }
        and row.id == deployment_id
        and row.model_version_id
        and row.deployment_key,
    )
    health = case.controller.observe_health(PROJECT, uuid.UUID(deployment_id))
    check(
        "happy: observe_health",
        isinstance(health, vc.ServingHealth)
        and health.to_dict()
        == {
            "provider": "local_nvidia",
            "status": "HEALTH",
            "deployment_id": deployment_id,
            "live": True,
            "ready": True,
            "live_status": 200,
            "ready_status": 200,
        },
    )
    engine_pid = doc["engine_pid"]
    # the simulated compute-apps answer is live: the running engine is listed on its device
    apps = case.host.run(harness.APPS_QUERY, 5.0)
    check(
        f"happy: while serving, nvidia-smi lists the engine on the leased device ({apps.stdout!r})",
        apps.returncode == 0 and apps.stdout == f"{t803.REAL_UUID}, {engine_pid}\n",
    )
    case.host.termination_calls.clear()
    case.controller.request_stop()
    thread.join(20)
    result = case.result
    check(
        "happy: stop -> TERMINATED",
        isinstance(result, vc.ServingOutcome)
        and result.status == "TERMINATED"
        and result.code is None
        and result.ok
        and result.deployment is not None
        and result.deployment.state == "terminated",
    )
    check("happy: engine is gone", vc.process_start_time(engine_pid) is None)
    check_bound_release("happy", case, engine=True)
    check(
        "happy: the released engine group is the recorded engine",
        bool(case.terminations)
        and bool(case.terminations[0]["started"])
        and case.terminations[0]["started"][0].leader_pid == engine_pid
        and case.terminations[0]["started"][0].leader_start_ticks == doc["engine_start_time"],
    )
    check("happy: run file removed", not run_file.exists())
    check("happy: health endpoint closed", get_status(f"{base_url}/health/live") == 0)
    check("happy: events", [e["event"] for e in case.events] == ["starting", "ready", "terminated"])
    final = case.controller.status(PROJECT, uuid.UUID(deployment_id))
    check(
        "happy: status of a terminated deployment is recorded",
        isinstance(final, vc.ServingStatus)
        and final.observed_state == "terminated"
        and final.observation == "recorded",
    )
    check("happy: health after stop", case.controller.health() == (False, False))
    # (only once the record is closed: a stop of a still-open record would signal the recorded
    # controller, which is this very test process)
    replay = (
        case.controller.stop(PROJECT, uuid.UUID(deployment_id))
        if case.store.get(PROJECT, uuid.UUID(deployment_id)).state == "terminated"
        else None
    )
    check(
        "happy: stop replay",
        replay is not None and replay.status == "TERMINATED" and replay.deployment is not None,
    )
    check(
        "happy: outcome dict",
        result.to_dict()["status"] == "TERMINATED"
        and "code" not in result.to_dict()
        and result.to_dict()["deployment"]["state"] == "terminated",
    )


def run_mode(fx: Any, gate: Gate, factory: Any, mode: str, **kw: Any) -> tuple[Case, Any]:
    case = Case(fx, gate, factory, mode=mode, **kw)
    thread = case.start_async()
    thread.join(30)
    check(f"{mode}: controller returned", not thread.is_alive())
    return case, case.result


def failure_modes(fx: Any, gate: Gate, factory: Any) -> None:
    for mode, code, events in (
        ("exit", "engine_exited", ["starting", "failed", "terminated"]),
        ("no_auth", "authentication_not_enforced", ["starting", "failed", "terminated"]),
        ("wrong_model", "startup_timeout", ["starting", "failed", "terminated"]),
        ("never_ready", "startup_timeout", ["starting", "failed", "terminated"]),
    ):
        case, result = run_mode(fx, gate, factory, mode, startup=0.5)
        check(
            f"{mode}: FAILED {code} (got {getattr(result, 'code', None)})",
            isinstance(result, vc.ServingOutcome)
            and result.status == "FAILED"
            and result.code == code
            and not result.ok,
        )
        check(
            f"{mode}: record failed then terminated with the code",
            result.deployment is not None
            and result.deployment.state == "terminated"
            and result.deployment.failure_code == code,
        )
        check(f"{mode}: events {events}", [e["event"] for e in case.events] == events)
        check_bound_release(mode, case, engine=True)
        check(f"{mode}: never reported ready", not any(e["event"] == "ready" for e in case.events))
        check(f"{mode}: outcome dict", result.to_dict()["code"] == code)
    # flap: ready, then the engine stops answering -> unknown, never failed while it runs
    case = Case(fx, gate, factory, mode="flap", startup=5.0)
    thread = case.start_async()
    check("flap: ready", case.wait_event("ready"))
    check("flap: unknown after the engine stops answering", case.wait_event("unknown"))
    live, ready = case.controller.health()
    check("flap: live but not ready", live and not ready)
    case.controller.request_stop()
    thread.join(20)
    check("flap: stop -> TERMINATED", case.result.status == "TERMINATED")
    check(
        "flap: events",
        [e["event"] for e in case.events] == ["starting", "ready", "unknown", "terminated"],
    )
    # ignore_term: TERM is ignored, KILL after the grace
    case = Case(fx, gate, factory, mode="ignore_term", grace=0.3)
    thread = case.start_async()
    check("ignore_term: ready", case.wait_event("ready"))
    case.controller.request_stop()
    thread.join(20)
    check("ignore_term: killed after the grace -> TERMINATED", case.result.status == "TERMINATED")
    check_bound_release("ignore_term", case, engine=True)
    # launch failure: no process at all
    case, result = run_mode(fx, gate, factory, "serve", command=[str(fx.base / "no-such-engine")])
    check(
        "launch failure: FAILED engine_launch_failed",
        result.status == "FAILED"
        and result.code == "engine_launch_failed"
        and result.deployment.state == "terminated",
    )
    check_bound_release("launch failure", case, engine=False)
    check(
        "launch failure: no starting event",
        [e["event"] for e in case.events] == ["failed", "terminated"],
    )
    # lease release failure is visible
    case = Case(fx, gate, factory, mode="exit")
    case.leases.release_result = lp.LeaseStoreRefused("lease_not_found")
    thread = case.start_async()
    thread.join(30)
    check(
        "release failure: FAILED lease_release_failed",
        case.result.status == "FAILED"
        and case.result.code == "lease_release_failed"
        and case.result.deployment.state == "failed",
    )
    # FTF-0802-F1: the device still busy on this host, or a device this host does not list, or an
    # unreadable probe: the provider refuses to release, the lease stays held and the outcome is
    # FAILED lease_release_failed (the record keeps the first failure)
    for label, field, answer, code in (
        (
            "device still busy",
            "apps",
            t5.nv.CommandResult(0, f"{t803.REAL_UUID}, 4242\n", ""),
            "device_still_in_use",
        ),
        (
            "device not on this host",
            "gpus",
            t5.nv.CommandResult(0, f"{t803.OTHER_UUID}\n", ""),
            "lease_on_another_host",
        ),
        (
            "device list unreadable",
            "gpus",
            t5.nv.CommandResult(9, "", "nvidia-smi failed"),
            "gpu_probe_unreadable",
        ),
    ):
        case = Case(fx, gate, factory, mode="exit")
        setattr(case.host, field, answer)
        thread = case.start_async(f"exit-held-{field}-{code.replace('_', '-')}")
        thread.join(30)
        check(
            f"{label}: FAILED lease_release_failed, record failed engine_exited ({case.result})",
            case.result is not None
            and case.result.status == "FAILED"
            and case.result.code == "lease_release_failed"
            and case.result.deployment.state == "failed"
            and case.result.deployment.failure_code == "engine_exited",
        )
        check_lease_held(label, case, code)
        check(
            f"{label}: the run file stays (the deployment is not closed)",
            any(case.run_dir.glob("*.json")),
        )


def refusals_before_launch(fx: Any, gate: Gate, factory: Any) -> None:
    def refused(
        label: str,
        case: Case,
        status: str,
        code: str,
        *,
        key: str = "support-prod",
        serving: dict[str, object] | None = None,
        leased: bool = False,
        calls_expected: list[str] | None = None,
    ) -> None:
        result = case.start(key, serving)
        check(
            f"{label}: {status} {code} (got {result.status} {result.code})",
            isinstance(result, vc.ServingOutcome)
            and result.status == status
            and result.code == code
            and not result.ok,
        )
        check(
            f"{label}: no process, no event", case.events == [] and not any(case.run_dir.iterdir())
        )
        calls = [c[0] for c in case.leases.calls]
        expected = (
            calls_expected
            if calls_expected is not None
            else (["acquire", "get", "release"] if leased else [])
        )
        check(f"{label}: lease calls {calls}", calls == expected)

    for key in ("Bad", "", "a" * 65, "with_underscore", "dot.ted"):
        refused(f"key {key!r}", Case(fx, gate, factory), "REFUSED", "invalid_request", key=key)
    case = Case(fx, gate, factory)
    case.store.approve_error = "model_version_not_approved"
    refused("unapproved version", case, "REFUSED", "model_version_not_approved")
    saved_digest = gate.version.weights_digest
    case = Case(fx, gate, factory)
    gate.version.weights_digest = "sha256:" + "0" * 64
    refused("digest differs from the registry", case, "REFUSED", "artifact_digest_mismatch")
    gate.version.weights_digest = saved_digest
    case = Case(fx, gate, factory)
    gate.artifact.source_uri = "models/absent"
    refused("artifact under no approved root", case, "REFUSED", "path_not_approved")
    case = Case(fx, gate, factory)
    case.settings = vc.ServingSettings(
        **{**case.settings.__dict__, "approved_roots": (fx.root, fx.root)}
    )
    case.controller._settings = case.settings
    refused("artifact under two roots", case, "REFUSED", "path_not_approved")
    refused(
        "remote code key in the serving config",
        Case(fx, gate, factory),
        "REFUSED",
        "remote_code_refused",
        serving={**SERVING, "trust_remote_code": True},
    )
    refused(
        "arbitrary flag in the serving config",
        Case(fx, gate, factory),
        "REFUSED",
        "serving_flag_not_allowed",
        serving={**SERVING, "extra_args": ["--x"]},
    )
    refused(
        "runtime adapter flag in the serving config",
        Case(fx, gate, factory),
        "REFUSED",
        "adapter_not_approved",
        serving={**SERVING, "--enable-lora": True},
    )
    for key, value in (
        ("host", "0.0.0.0"),
        ("port", 80),
        ("organization_id", str(ORG2)),
        ("project_id", str(PROJECT2)),
        ("model_version_id", "x"),
        ("deployment_id", "x"),
    ):
        refused(
            f"serving config cannot set {key}",
            Case(fx, gate, factory),
            "REFUSED",
            "serving_flag_not_allowed",
            serving={**SERVING, key: value},
        )

    def blocked_validate(compiled: Any) -> None:
        raise sc.VllmServingConfigError("vllm_engine_not_installed", "x", state="blocked")

    def refused_validate(compiled: Any) -> None:
        raise sc.VllmServingConfigError("vllm_config_drifted", "x")

    refused(
        "no engine environment",
        Case(fx, gate, factory, validate=blocked_validate),
        "BLOCKED",
        "vllm_engine_not_installed",
    )
    result = Case(fx, gate, factory, validate=blocked_validate).start()
    check(
        "no engine environment is blocked_external",
        result.blocked_external and result.to_dict()["blocked_external"] is True,
    )
    refused(
        "pinned parser drift",
        Case(fx, gate, factory, validate=refused_validate),
        "REFUSED",
        "vllm_config_drifted",
    )
    check(
        "drift is not blocked_external",
        not Case(fx, gate, factory, validate=refused_validate).start().blocked_external,
    )
    refused(
        "secret backend failure",
        Case(fx, gate, factory, secret=Secret(RuntimeError("down"))),
        "BLOCKED",
        "secret_unavailable",
    )
    refused(
        "empty secret", Case(fx, gate, factory, secret=Secret("")), "BLOCKED", "secret_unavailable"
    )
    for blank in (" ", "\t\n  "):
        refused(
            f"whitespace-only secret {blank!r}",
            Case(fx, gate, factory, secret=Secret(blank)),
            "BLOCKED",
            "secret_unavailable",
        )
    for label, secret in (("backend failure", Secret(RuntimeError("down"))), ("empty", Secret(""))):
        outcome = Case(fx, gate, factory, secret=secret).start()
        check(
            f"secret {label}: BLOCKED is blocked_external ({outcome.to_dict()})",
            outcome.blocked_external is True and outcome.to_dict()["blocked_external"] is True,
        )
    import dataclasses

    case = Case(fx, gate, factory)
    original_compile = case.controller._compile

    def tampered(*args: Any) -> Any:
        compiled = original_compile(*args)
        return dataclasses.replace(compiled, argv=(*compiled.argv, "--trust-remote-code"))

    case.controller._compile = tampered
    refused(
        "argv tampered after compile: re-checked before anything is leased",
        case,
        "REFUSED",
        "remote_code_refused",
    )
    no_gpu = t5.Host()
    no_gpu.commands["nvidia-smi"] = t5.nv.CommandResult(127, "", "nvidia-smi: not found")
    case = Case(fx, gate, factory, host=no_gpu)
    result = case.start()
    check(
        f"no GPU: BLOCKED nvidia_smi_failed (got {result.status} {result.code})",
        result.status == "BLOCKED" and result.code == "nvidia_smi_failed",
    )
    check(
        f"no GPU: the provider's own blocked_external is carried ({result.to_dict()})",
        result.blocked_external is False,
    )
    for external in (True, False):
        case = Case(fx, gate, factory)
        blocked = lp.ProviderBlocked(
            "local_nvidia", "BLOCKED", "probe", "gpu_absent", "d", external, ("probe",)
        )
        case.controller._provider = type(
            "Blocked", (), {"provision_now": lambda self, request, b=blocked: b}
        )()
        result = case.start()
        check(
            f"provider BLOCKED blocked_external={external} carried ({result.to_dict()})",
            result.status == "BLOCKED"
            and result.code == "gpu_absent"
            and result.blocked_external is external
            and ("blocked_external" in result.to_dict()) is external,
        )
    check("no GPU: no process, no record", case.events == [] and not any(case.run_dir.iterdir()))
    busy = t803.FakeLeaseStore()
    busy.acquire_result = lp.LeaseStoreRefused("device_busy")
    refused(
        "device busy",
        Case(fx, gate, factory, lease_store=busy),
        "REFUSED",
        "device_busy",
        calls_expected=["acquire"],
    )
    case = Case(fx, gate, factory)
    case.store.create_error = "deployment_key_in_use"
    refused(
        "live key in use: the lease is released",
        case,
        "REFUSED",
        "deployment_key_in_use",
        leased=True,
    )
    check_bound_release("live key in use", case, engine=False)
    case = Case(fx, gate, factory)
    case.store.create_error = "deployment_key_in_use"
    case.host.apps = t5.nv.CommandResult(0, f"{t803.REAL_UUID}, 4242\n", "")
    result = case.start()
    check(
        f"live key in use, device busy: still REFUSED deployment_key_in_use ({result.status} {result.code})",
        result.status == "REFUSED" and result.code == "deployment_key_in_use",
    )
    check_lease_held("live key in use, device busy", case, "device_still_in_use")
    # a launched engine whose identity cannot be read is ended, never supervised blind
    from unittest import mock

    case = Case(fx, gate, factory)
    began = time.monotonic()
    with mock.patch.object(vc, "process_start_time", lambda pid: None):
        thread = case.start_async("no-identity")
        thread.join(15)
    record = case.record(str(case.result.deployment.id)) if case.result is not None else {}
    check(
        f"no start time: the child is killed and the record closed engine_exited ({case.result})",
        not thread.is_alive()
        and case.result.code == "engine_exited"
        and case.result.deployment.state == "terminated"
        and time.monotonic() - began < 10,
    )
    del record
    check_bound_release("no start time", case, engine=False)


def stop_paths(fx: Any, gate: Gate, factory: Any) -> None:
    # unknown deployment / other project
    case = Case(fx, gate, factory)
    for action in (case.controller.stop, case.controller.status, case.controller.observe_health):
        result = action(PROJECT, uuid.uuid4())
        check(
            f"{action.__name__}: unknown deployment refused",
            isinstance(result, vc.ServingOutcome)
            and result.status == "REFUSED"
            and result.code == "deployment_not_found",
        )
    # a live record whose controller and engine are gone: stop needs the run file
    row = case.store.create(
        **fields(
            serving_config_sha256=CONFIG_SHA,
            weights_digest=gate.version.weights_digest,
            endpoint=f"127.0.0.1:{case.port}",
            health_endpoint=f"127.0.0.1:{case.health_port}",
            provider_ref=t803.LEASE_A,
            deployment_key="orphan",
        )
    )
    deployment_id = uuid.UUID(row.id)
    status = case.controller.status(PROJECT, deployment_id)
    check(
        "status: no controller answering -> unknown",
        isinstance(status, vc.ServingStatus)
        and status.observed_state == "unknown"
        and status.observation == "controller_unreachable"
        and status.deployment.state == "starting",
    )
    health = case.controller.observe_health(PROJECT, deployment_id)
    check(
        "health: no answer",
        isinstance(health, vc.ServingHealth)
        and health.to_dict()["live"] is False
        and health.live_status == 0
        and health.ready_status == 0,
    )
    blocked = case.controller.stop(PROJECT, deployment_id)
    check(
        "stop without a run file: engine_state_unknown, lease kept",
        blocked.status == "BLOCKED"
        and blocked.code == "engine_state_unknown"
        and case.leases.calls == [],
    )
    run_file = case.run_dir / f"{row.id}.json"
    run_file.write_text("{not json")
    check(
        "stop with a broken run file: engine_state_unknown",
        case.controller.stop(PROJECT, deployment_id).code == "engine_state_unknown",
    )
    run_file.write_text(json.dumps({"deployment_id": str(uuid.uuid4()), "lease_id": t803.LEASE_A}))
    check(
        "stop with another deployment's run file: engine_state_unknown",
        case.controller.stop(PROJECT, deployment_id).code == "engine_state_unknown",
    )
    run_file.write_text(json.dumps({"deployment_id": row.id.upper(), "lease_id": t803.LEASE_A}))
    check(
        "stop with an upper-cased deployment id in the run file: engine_state_unknown",
        case.controller.stop(PROJECT, deployment_id).code == "engine_state_unknown",
    )
    run_file.write_text(json.dumps({"deployment_id": row.id, "lease_id": t803.LEASE_A.upper()}))
    check(
        "stop with an upper-cased lease id in the run file: engine_state_unknown",
        case.controller.stop(PROJECT, deployment_id).code == "engine_state_unknown",
    )
    run_file.write_text(json.dumps({"deployment_id": row.id, "lease_id": "other"}))
    check(
        "stop with another lease's run file: engine_state_unknown",
        case.controller.stop(PROJECT, deployment_id).code == "engine_state_unknown",
    )
    run_file.write_text(
        json.dumps(
            {
                "deployment_id": row.id,
                "lease_id": t803.LEASE_A,
                "controller_pid": 1,
                "controller_start_time": -1,
            }
        )
    )
    check(
        "stop with no engine identity: engine_state_unknown",
        case.controller.stop(PROJECT, deployment_id).code == "engine_state_unknown",
    )
    # the run file's identity and engine fields gate the kill: a live process stays untouched
    bystander = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    bystander_start = vc.process_start_time(bystander.pid)
    for label, document in (
        (
            "another deployment's run file with a live engine",
            {"deployment_id": str(uuid.uuid4()), "engine_start_time": bystander_start},
        ),
        (
            "an engine start time that is not a number",
            {"deployment_id": row.id, "engine_start_time": "x"},
        ),
        (
            "an engine pid that is not a number",
            {
                "deployment_id": row.id,
                "engine_pid": str(bystander.pid),
                "engine_start_time": bystander_start,
            },
        ),
    ):
        run_file.write_text(
            json.dumps(
                {
                    "lease_id": t803.LEASE_A,
                    "controller_pid": 1,
                    "controller_start_time": -1,
                    "engine_pid": bystander.pid,
                    **document,
                }
            )
        )
        answer = case.controller.stop(PROJECT, deployment_id)
        check(
            f"stop with {label}: engine_state_unknown, the process untouched ({answer.code})",
            answer.code == "engine_state_unknown" and bystander.poll() is None,
        )
    bystander.kill()
    bystander.wait()
    # an orphaned engine (its controller died): stop kills the recorded group, releases, closes
    orphan = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    start_time = vc.process_start_time(orphan.pid)
    run_file.write_text(
        json.dumps(
            {
                "deployment_id": row.id,
                "lease_id": t803.LEASE_A,
                "controller_pid": 1,
                "controller_start_time": -1,
                "engine_pid": orphan.pid,
                "engine_start_time": start_time,
            }
        )
    )
    # FTF-0802-F1: the lease's holder and epoch are read back (get_status_now) before the
    # release; an unreadable status leaves the lease held and the record open, even though the
    # engine itself was stopped
    case.leases.get_result = lp.LeaseStoreRefused("lease_not_found")
    result = case.controller.stop(PROJECT, deployment_id)
    orphan.wait(10)
    check(
        f"orphan stop, lease status unreadable: BLOCKED engine_state_unknown ({result.status} {result.code})",
        result.status == "BLOCKED"
        and result.code == "engine_state_unknown"
        and result.deployment.state == "starting",
    )
    check(
        f"orphan stop, lease status unreadable: the lease stays held, nothing terminated ({case.leases.calls})",
        [c[0] for c in case.leases.calls] == ["get"]
        and case.terminations == []
        and run_file.exists()
        and case.store.get(PROJECT, deployment_id).state == "starting",
    )
    check(
        "orphan stop, lease status unreadable: the engine was stopped",
        orphan.returncode is not None,
    )
    case.leases.get_result = t803.lease_row()
    case.leases.calls.clear()
    orphan = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    start_time = vc.process_start_time(orphan.pid)
    run_file.write_text(
        json.dumps(
            {
                "deployment_id": row.id,
                "lease_id": t803.LEASE_A,
                "controller_pid": 1,
                "controller_start_time": -1,
                "engine_pid": orphan.pid,
                "engine_start_time": start_time,
            }
        )
    )
    result = case.controller.stop(PROJECT, deployment_id)
    orphan.wait(10)
    check(
        f"orphan stop: FAILED controller_lost (got {result.status} {result.code})",
        result.status == "FAILED"
        and result.code == "controller_lost"
        and result.deployment.state == "terminated",
    )
    check(
        "orphan stop: process gone, run file removed",
        orphan.returncode is not None and not run_file.exists(),
    )
    # the lease read back by get_status_now, then the terminate's own read, then the bound release
    check_bound_release("orphan stop", case, engine=True, prefix=("get",))
    check(
        "orphan stop: the released group is the recorded orphan",
        bool(case.terminations)
        and bool(case.terminations[0]["started"])
        and case.terminations[0]["started"][0].leader_pid == orphan.pid
        and case.terminations[0]["started"][0].leader_start_ticks == start_time,
    )
    # a reused pid (start time differs) is never signalled
    row2 = case.store.create(
        **fields(
            weights_digest=gate.version.weights_digest,
            endpoint="127.0.0.1:1",
            health_endpoint="127.0.0.1:2",
            deployment_key="reused",
            provider_ref=t803.LEASE_A,
        )
    )
    bystander = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    run2 = case.run_dir / f"{row2.id}.json"
    run2.write_text(
        json.dumps(
            {
                "deployment_id": row2.id,
                "lease_id": t803.LEASE_A,
                "engine_pid": bystander.pid,
                "engine_start_time": (vc.process_start_time(bystander.pid) or 0) + 1,
            }
        )
    )
    result = case.controller.stop(PROJECT, uuid.UUID(row2.id))
    check(
        "reused pid: the bystander is not signalled",
        bystander.poll() is None and result.status == "FAILED" and result.code == "controller_lost",
    )
    bystander.kill()
    bystander.wait()
    # a live controller is signalled and stop waits for the record
    row3 = case.store.create(
        **fields(
            weights_digest=gate.version.weights_digest,
            endpoint="127.0.0.1:3",
            health_endpoint="127.0.0.1:4",
            deployment_key="live",
            provider_ref=t803.LEASE_A,
        )
    )
    controller = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    run3 = case.run_dir / f"{row3.id}.json"
    run3.write_text(
        json.dumps(
            {
                "deployment_id": row3.id,
                "lease_id": t803.LEASE_A,
                "controller_pid": controller.pid,
                "controller_start_time": vc.process_start_time(controller.pid),
            }
        )
    )

    def close_when_signalled() -> None:
        controller.wait(20)
        case.store.transition(PROJECT, uuid.UUID(row3.id), observed="starting", state="terminated")

    closer = threading.Thread(target=close_when_signalled, daemon=True)
    closer.start()
    result = case.controller.stop(PROJECT, uuid.UUID(row3.id), wait_s=20)
    closer.join(20)
    check(
        f"live controller: SIGTERM, then TERMINATED from the record ({controller.returncode} {result.status} {result.code} {result.deployment and result.deployment.state})",
        controller.returncode == -signal.SIGTERM
        and result.status == "TERMINATED"
        and result.deployment.state == "terminated",
    )
    row4 = case.store.create(
        **fields(
            weights_digest=gate.version.weights_digest,
            endpoint="127.0.0.1:5",
            health_endpoint="127.0.0.1:6",
            deployment_key="stuck",
            provider_ref=t803.LEASE_A,
        )
    )
    stuck = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
        ]
    )
    time.sleep(0.3)
    run4 = case.run_dir / f"{row4.id}.json"
    run4.write_text(
        json.dumps(
            {
                "deployment_id": row4.id,
                "lease_id": t803.LEASE_A,
                "controller_pid": stuck.pid,
                "controller_start_time": vc.process_start_time(stuck.pid),
            }
        )
    )
    result = case.controller.stop(PROJECT, uuid.UUID(row4.id), wait_s=0.5)
    check(
        "a controller that does not close the record: stop_unconfirmed",
        result.status == "BLOCKED"
        and result.code == "stop_unconfirmed"
        and result.deployment.state == "starting",
    )
    stuck.kill()
    stuck.wait()


class FakeHealth:
    """A controller-shaped HTTP answerer on a port (isolated fault test for status/health)."""

    def __init__(self, port: int, answers: dict[str, tuple[int, object]]) -> None:
        import http.server

        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                status, body = outer.answers.get(self.path, (404, {}))
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self.answers = answers
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def review_fixes(fx: Any, gate: Gate, factory: Any) -> None:
    # (1) a replayed lease belongs to a live deployment of this key: refused, never released
    replaying = t803.FakeLeaseStore()
    replaying.acquire_result = (t803.lease_row(), True)
    case = Case(fx, gate, factory, lease_store=replaying)
    result = case.start_bounded("replayed")
    check(
        f"replayed lease: REFUSED deployment_key_in_use (got {result.status} {result.code})",
        result.status == "REFUSED" and result.code == "deployment_key_in_use",
    )
    check(
        "replayed lease: never released, no record, no process",
        [c[0] for c in replaying.calls] == ["acquire"]
        and case.events == []
        and not any(case.run_dir.iterdir()),
    )
    # (2a) the health port is taken: nothing is leased, recorded or launched
    case = Case(fx, gate, factory)
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", case.health_port))
    blocker.listen(1)
    try:
        result = case.start("health-port-taken")
    finally:
        blocker.close()
    check(
        f"health port taken: REFUSED health_port_unavailable (got {result.status} {result.code})",
        result.status == "REFUSED" and result.code == "health_port_unavailable",
    )
    check(
        "health port taken: no lease, no record, no process",
        case.leases.calls == [] and case.events == [] and not any(case.run_dir.iterdir()),
    )
    # (2b) status / health answer only from THIS deployment's controller
    case = Case(fx, gate, factory)
    row = case.store.create(
        **fields(
            weights_digest=gate.version.weights_digest,
            endpoint="127.0.0.1:41",
            health_endpoint=f"127.0.0.1:{case.health_port}",
            deployment_key="probe-fix",
            provider_ref=t803.LEASE_A,
        )
    )
    rid = uuid.UUID(row.id)
    own = {"deployment_id": row.id}
    fake = FakeHealth(
        case.health_port,
        {
            "/health/live": (200, {"deployment_id": str(uuid.uuid4())}),
            "/health/ready": (200, {"deployment_id": str(uuid.uuid4())}),
        },
    )
    try:
        status = case.controller.status(PROJECT, rid)
        check(
            "foreign controller: unknown, health_endpoint_foreign",
            status.observed_state == "unknown" and status.observation == "health_endpoint_foreign",
        )
        health = case.controller.observe_health(PROJECT, rid)
        check(
            "foreign controller: health is neither live nor ready",
            health.to_dict()["live"] is False
            and health.to_dict()["ready"] is False
            and health.live_status == -1
            and health.ready_status == -1,
        )
        fake.answers = {"/health/live": (200, own), "/health/ready": (200, {"deployment_id": None})}
        check(
            "ready answered by a controller without this id: foreign",
            case.controller.status(PROJECT, rid).observation == "health_endpoint_foreign",
        )
        fake.answers = {"/health/live": (200, own), "/health/ready": (200, ["x"])}
        check(
            "ready body not an object: foreign",
            case.controller.status(PROJECT, rid).observation == "health_endpoint_foreign",
        )
        fake.answers = {"/health/live": (200, own), "/health/ready": (503, own)}
        status = case.controller.status(PROJECT, rid)
        check(
            f"own controller live, not ready, record starting -> starting ({status.observed_state})",
            status.observed_state == "starting" and status.observation == "controller_live_200",
        )
        moved = case.store.transition(PROJECT, rid, observed="starting", state="ready")
        status = case.controller.status(PROJECT, rid)
        check(
            "own controller live, not ready, record ready -> unknown (never the recorded ready)",
            status.observed_state == "unknown" and status.deployment.state == "ready",
        )
        fake.answers = {"/health/live": (503, own), "/health/ready": (503, own)}
        status = case.controller.status(PROJECT, rid)
        check(
            "own controller not live -> unknown",
            status.observed_state == "unknown" and status.observation == "controller_live_503",
        )
        fake.answers = {"/health/live": (200, own), "/health/ready": (200, own)}
        status = case.controller.status(PROJECT, rid)
        check(
            "own controller ready -> ready",
            status.observed_state == "ready" and status.observation == "controller_ready",
        )
        health = case.controller.observe_health(PROJECT, rid)
        check("own controller health", health.live_status == 200 and health.ready_status == 200)
        del moved
    finally:
        fake.close()
    # (3) a stop before the lease starts nothing; a stop between record and launch closes cleanly
    case = Case(fx, gate, factory)
    case.controller.request_stop()
    result = case.start()
    check(
        "stop before the lease: REFUSED stop_requested, nothing leased",
        result.status == "REFUSED" and result.code == "stop_requested" and case.leases.calls == [],
    )
    case = Case(fx, gate, factory)
    original_create = case.store.create

    def create_then_stop(**kw: Any) -> Any:
        created = original_create(**kw)
        case.controller.request_stop()
        return created

    case.store.create = create_then_stop
    result = case.start("stop-before-launch")
    check(
        f"stop before the launch: TERMINATED, lease released, no process ({result.status} {result.code} {case.events})",
        result.status == "TERMINATED"
        and result.deployment.state == "terminated"
        and result.deployment.failure_code is None
        and [e["event"] for e in case.events] == ["terminated"]
        and not (case.run_dir / result.deployment.id / "stand-in-record.json").exists(),
    )
    check_bound_release("stop before the launch", case, engine=False)
    # (4) a failed lease release after a clean stop is recorded as failed, never left ready
    case = Case(fx, gate, factory)
    case.leases.release_result = lp.LeaseStoreRefused("lease_not_found")
    thread = case.start_async("release-fails-after-stop")
    check(
        f"release failure after stop: ready first ({case.events[:2]} {case.result})",
        case.wait_event("ready"),
    )
    case.controller.request_stop()
    thread.join(20)
    check(
        "release failure after stop: FAILED lease_release_failed, record failed",
        case.result.status == "FAILED"
        and case.result.code == "lease_release_failed"
        and case.result.deployment.state == "failed"
        and case.result.deployment.failure_code == "lease_release_failed",
    )
    # (4b) FTF-0802-F1: after a clean stop, a device still busy (another compute process) or a
    # device this host does not list keeps the lease held: FAILED lease_release_failed
    for label, field, answer, code in (
        (
            "busy device after stop",
            "apps",
            t5.nv.CommandResult(0, f"{t803.OTHER_UUID}, 1\n{t803.REAL_UUID}, 4242\n", ""),
            "device_still_in_use",
        ),
        (
            "foreign device after stop",
            "gpus",
            t5.nv.CommandResult(0, f"{t803.OTHER_UUID}\n", ""),
            "lease_on_another_host",
        ),
        (
            "malformed compute apps after stop",
            "apps",
            t5.nv.CommandResult(0, "garbage\n", ""),
            "gpu_probe_unreadable",
        ),
    ):
        case = Case(fx, gate, factory)
        thread = case.start_async(f"held-{field}-{code.replace('_', '-')}")
        check(f"{label}: ready first", case.wait_event("ready"))
        setattr(case.host, field, answer)
        case.controller.request_stop()
        thread.join(20)
        check(
            f"{label}: FAILED lease_release_failed, record failed ({case.result})",
            case.result is not None
            and case.result.status == "FAILED"
            and case.result.code == "lease_release_failed"
            and case.result.deployment.state == "failed"
            and case.result.deployment.failure_code == "lease_release_failed",
        )
        check_lease_held(label, case, code)
        check(
            f"{label}: the engine itself was stopped and verified gone",
            len(case.terminations) == 1 and case.terminations[0]["alive_at_call"] == [False],
        )
    # (5) readiness is fresh only within one probe round of the last full probe
    #     (readiness_window_s: 0.05 + 50 = 50.05 s here)
    case = Case(fx, gate, factory)
    now = [100.0]
    case.controller._clock = lambda: now[0]
    alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        case.controller._supervision = vc._Supervision(
            row, alive, 0, compute_lease(), last_ready_at=50.0, ready=True, ever_ready=True
        )
        check("fresh within one probe round", case.controller.health() == (True, True))
        case.controller._supervision.last_ready_at = 49.9
        check("stale beyond one probe round", case.controller.health() == (True, False))
        case.controller._supervision.last_ready_at = 100.0
        case.controller._supervision.ready = False
        check("not ready when the latest probe failed", case.controller.health() == (True, False))
        case.controller._supervision.last_ready_at = None
        case.controller._supervision.ready = True
        check("never probed is not ready", case.controller.health() == (True, False))
        check("serving id", case.controller.serving_id() == row.id)
    finally:
        alive.kill()
        alive.wait()
    check("dead engine is not live", case.controller.health() == (False, False))
    check("no supervision, no id", Case(fx, gate, factory).controller.serving_id() is None)


# -- probe, settings, helpers ------------------------------------------------------------------


def running(pid: int) -> bool:
    return vc.process_start_time(pid) is not None


def reap(pids: list[int]) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def group_termination(fx: Any, gate: Gate, factory: Any) -> None:
    """P2-F1 (1): the engine's whole process group -- not just its leader -- is verified gone
    before the lease is released (vLLM's EngineCore is a child in that group and holds the GPU)."""
    # repro A: the leader exits on its own, a same-group worker keeps running
    case = Case(fx, gate, factory, mode="orphan_exit", startup=5.0)
    thread = case.start_async("group-leader-exits")
    thread.join(30)
    result = case.result
    workers = case.record(result.deployment.id).get("workers", []) if result.deployment else []
    time.sleep(0.2)
    alive = [w for w in workers if running(w)]
    check(
        f"leader exits, worker runs: FAILED engine_exited only after the worker is gone ({result.status} {result.code} workers={workers} alive={alive})",
        result.status == "FAILED"
        and result.code == "engine_exited"
        and result.deployment.state == "terminated"
        and workers
        and not alive,
    )
    check(
        f"... and only then the lease is released (FTF-0802-F1: read back, then the bound release; "
        f"{[c[0] for c in case.leases.calls]})",
        [c[0] for c in case.leases.calls] == ["acquire", "get", "release"],
    )
    reap(alive)
    # repro B: a clean stop; the leader exits on TERM, a same-group worker ignores it
    case = Case(fx, gate, factory, mode="worker_ignores_term", grace=0.3)
    thread = case.start_async("group-worker-ignores-term")
    ready = case.wait_event("ready")
    check(f"worker ignores TERM: ready ({case.events} {case.result})", ready)
    if not case.events:
        case.controller.request_stop()
        thread.join(30)
        return
    row = case.store.get(PROJECT, uuid.UUID(case.events[0]["deployment"]["id"]))
    workers = case.record(row.id).get("workers", [])
    case.controller.request_stop()
    thread.join(30)
    time.sleep(0.2)
    alive = [w for w in workers if running(w)]
    check(
        f"stop, a worker ignoring TERM: the group is KILLed, then TERMINATED ({case.result.status} workers={workers} alive={alive})",
        case.result.status == "TERMINATED" and workers and not alive,
    )
    check(
        f"... and the lease released after it ({[c[0] for c in case.leases.calls]})",
        [c[0] for c in case.leases.calls] == ["acquire", "get", "release"],
    )
    reap(alive)
    # the orphan path (`stop` with the controller gone): the leader already exited, its worker runs
    case = Case(fx, gate, factory)
    row = case.store.create(
        **fields(
            serving_config_sha256=CONFIG_SHA,
            weights_digest=gate.version.weights_digest,
            endpoint=f"127.0.0.1:{case.port}",
            health_endpoint=f"127.0.0.1:{case.health_port}",
            provider_ref=t803.LEASE_A,
            deployment_key="orphan-group",
        )
    )
    leader = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, sys, time\n"
            "w = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            "print(w.pid, flush=True)\n"
            "time.sleep(0.5)\n",
        ],
        start_new_session=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    leader_start = vc.process_start_time(leader.pid)
    assert leader.stdout is not None
    worker = int(leader.stdout.readline())
    leader.wait(10)
    run_file = case.run_dir / f"{row.id}.json"
    run_file.write_text(
        json.dumps(
            {
                "deployment_id": row.id,
                "lease_id": t803.LEASE_A,
                "controller_pid": 1,
                "controller_start_time": -1,
                "engine_pid": leader.pid,
                "engine_start_time": leader_start,
            }
        )
    )
    check("orphan group: the worker outlived its leader", running(worker))
    result = case.controller.stop(PROJECT, uuid.UUID(row.id))
    time.sleep(0.2)
    check(
        f"orphan group: stop ends the worker, then FAILED controller_lost, lease released ({result.status} {result.code} {[c[0] for c in case.leases.calls]})",
        result.status == "FAILED"
        and result.code == "controller_lost"
        and not running(worker)
        and [c[0] for c in case.leases.calls] == ["get", "get", "release"],
    )
    reap([worker])
    # a reused pid as it really happens: the recorded engine started BEFORE the process that now
    # holds its pid (and leads its own group) -- that group is not the engine's, never signalled
    case = Case(fx, gate, factory)
    row = case.store.create(
        **fields(
            serving_config_sha256=CONFIG_SHA,
            weights_digest=gate.version.weights_digest,
            endpoint=f"127.0.0.1:{case.port}",
            health_endpoint=f"127.0.0.1:{case.health_port}",
            provider_ref=t803.LEASE_A,
            deployment_key="reused-older",
        )
    )
    newcomer = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    older = (vc.process_start_time(newcomer.pid) or 1) - 1
    (case.run_dir / f"{row.id}.json").write_text(
        json.dumps(
            {
                "deployment_id": row.id,
                "lease_id": t803.LEASE_A,
                "controller_pid": 1,
                "controller_start_time": -1,
                "engine_pid": newcomer.pid,
                "engine_start_time": older,
            }
        )
    )
    check(
        "a pid reused by a newer group leader: no member of the engine's group",
        vc.group_members(newcomer.pid, older) == [],
    )
    result = case.controller.stop(PROJECT, uuid.UUID(row.id))
    check(
        f"... stop never signals it ({result.status} {result.code} alive={newcomer.poll() is None})",
        newcomer.poll() is None and result.code == "controller_lost",
    )
    newcomer.kill()
    newcomer.wait()


THREADED_LEADER = """
import ctypes, signal, sys, threading, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
threading.Thread(target=time.sleep, args=(120,)).start()
print("ready", flush=True)
time.sleep(0.3)
ctypes.CDLL(None).pthread_exit(None)
"""


class ShapedProbe:
    """The controller's real probe, shaped: `slow` adds a delay, `fail` answers not ready, `hang`
    blocks until released."""

    def __init__(self, real: Any, delay: float) -> None:
        self.real, self.delay, self.mode = real, delay, "slow"
        self.release = threading.Event()

    def probe(self, *args: Any, **kwargs: Any) -> Any:
        if self.mode == "fail":
            return vc.ProbeResult(False, "engine_health_unavailable")
        if self.mode == "hang":
            self.release.wait(30)
        time.sleep(self.delay)
        return self.real.probe(*args, **kwargs)


def readiness_window(fx: Any, gate: Gate, factory: Any) -> None:
    """P2-F1 (Control plane): readiness stays fresh for one whole probe round -- the interval plus
    the probe's own bound (`readiness_window_s`) -- so a healthy engine whose probe takes longer
    than the interval never flaps, and a probe that stops succeeding ends readiness within it."""
    from unittest import mock

    interval = 0.05
    from workers.deploy.adapters.vllm_adapter import serving_health_checks as shc

    check(
        "the window is one probe round: the interval plus every FTF-1005 probe request x the bound",
        vc.readiness_window_s(interval) == interval + len(shc.PROBE_STEPS) * vc._PROBE_TIMEOUT_S
        and vc.readiness_window_s(5.0) == 55.0,
    )
    # the count is the probe's own: a first round on a healthy engine makes exactly PROBE_STEPS
    answers = {
        "/health": (200, b""),
        "/v1/chat/completions": (
            200,
            json.dumps(
                {
                    "model": "m",
                    "choices": [{"message": {"role": "assistant"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1},
                }
            ).encode(),
        ),
    }

    def http(method: str, url: str, headers: Any = None, body: Any = None) -> tuple[int, bytes]:
        path = url.split("127.0.0.1:1", 1)[1]
        if path == "/v1/models":
            return (200, b'{"data": [{"id": "m"}]}') if headers else (401, b"")
        return answers.get(path, (404, b""))

    report = shc.ServingHealthChecks(http=http).check("127.0.0.1:1", "m", "k")
    check(
        f"a first healthy round makes exactly the PROBE_STEPS requests ({report.code} {report.steps})",
        report.ready and tuple(name for name, _ in report.steps) == shc.PROBE_STEPS,
    )
    case = Case(fx, gate, factory)
    shaped = ShapedProbe(case.controller._probe, 3 * interval)
    case.controller._probe = shaped
    thread = case.start_async("readiness-slow-probe")
    check("slow healthy probe: ready", case.wait_event("ready"))
    lapses, reads = 0, 0
    end = time.monotonic() + 1.5
    while time.monotonic() < end:
        reads += 1
        lapses += not case.controller.health()[1]
        time.sleep(0.01)
    check(
        f"a healthy engine whose probe takes 3 x the interval stays ready throughout ({lapses} lapses in {reads} reads)",
        lapses == 0 and reads > 50,
    )
    shaped.mode = "fail"
    began = time.monotonic()
    while case.controller.health()[1] and time.monotonic() - began < 5:
        time.sleep(0.01)
    took = time.monotonic() - began
    check(
        f"probes that stop succeeding: not ready within one round ({took:.2f}s)",
        not case.controller.health()[1] and took < 1.0,
    )
    case.controller.request_stop()
    thread.join(30)
    # a probe that hangs: readiness ends within the stated window (bound patched small to test it)
    with mock.patch.object(vc, "_PROBE_TIMEOUT_S", 0.1):
        window = vc.readiness_window_s(interval)
        case = Case(fx, gate, factory)
        shaped = ShapedProbe(case.controller._probe, 0.0)
        case.controller._probe = shaped
        thread = case.start_async("readiness-hung-probe")
        check("hung probe: ready first", case.wait_event("ready"))
        shaped.mode = "hang"
        began = time.monotonic()
        while case.controller.health()[1] and time.monotonic() - began < 5:
            time.sleep(0.01)
        took = time.monotonic() - began
        check(
            f"a hung probe: not ready within the window ({took:.2f}s, window {window:.2f}s)",
            not case.controller.health()[1] and took <= window + 0.3,
        )
        shaped.release.set()
        case.controller.request_stop()
        thread.join(30)


def review_round_one(fx: Any, gate: Gate, factory: Any) -> None:
    """P2-F1 review: a leader whose main thread exited while another thread runs is still a member;
    an engine whose identity cannot be read at launch has its whole GROUP killed and verified
    before the lease goes; the real binding turns an unreachable database into StoreUnavailable."""
    from unittest import mock

    # (3) zombie-looking leader, live thread, SIGTERM ignored: needs the group's KILL
    case = Case(fx, gate, factory)
    row = case.store.create(
        **fields(
            serving_config_sha256=CONFIG_SHA,
            weights_digest=gate.version.weights_digest,
            endpoint=f"127.0.0.1:{case.port}",
            health_endpoint=f"127.0.0.1:{case.health_port}",
            provider_ref=t803.LEASE_A,
            deployment_key="threaded-leader",
        )
    )
    leader = subprocess.Popen(
        [sys.executable, "-c", THREADED_LEADER],
        start_new_session=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert leader.stdout is not None
    leader.stdout.readline()
    started = vc.process_start_time(leader.pid)
    for _ in range(100):
        if vc.process_start_time(leader.pid) is None:
            break
        time.sleep(0.02)
    check(
        "threaded leader: its own stat reads as a zombie, yet it runs",
        vc.process_start_time(leader.pid) is None and leader.poll() is None,
    )
    check(
        "threaded leader: still a member of the engine's group",
        vc.group_members(leader.pid, started) == [leader.pid],
    )
    (case.run_dir / f"{row.id}.json").write_text(
        json.dumps(
            {
                "deployment_id": row.id,
                "lease_id": t803.LEASE_A,
                "controller_pid": 1,
                "controller_start_time": -1,
                "engine_pid": leader.pid,
                "engine_start_time": started,
            }
        )
    )
    result = case.controller.stop(PROJECT, uuid.UUID(row.id))
    try:
        leader.wait(10)
    except subprocess.TimeoutExpired:
        pass
    check(
        f"threaded leader: stop KILLs it before releasing ({result.status} {result.code} rc={leader.returncode} {[c[0] for c in case.leases.calls]})",
        leader.returncode is not None
        and result.code == "controller_lost"
        and [c[0] for c in case.leases.calls] == ["get", "get", "release"],
    )
    if leader.returncode is None:
        leader.kill()
        leader.wait()
    # (4) the engine's identity cannot be read at launch: its whole group is KILLed and verified
    seen: list[int] = []
    real = vc.process_start_time

    def unreadable(pid: int) -> int | None:
        if pid != os.getpid() and not seen:
            seen.append(pid)
            time.sleep(0.5)  # the engine has forked its worker meanwhile
            return None
        return real(pid)

    case = Case(fx, gate, factory, command=["/bin/sh", "-c", "sleep 120 & sleep 120"])
    with mock.patch.object(vc, "process_start_time", unreadable):
        result = case.start(key="identity-unreadable")
    left = vc.group_members(seen[0], None) if seen else [-1]
    check(
        f"identity unreadable at launch: the whole group is gone before the lease is released ({result.status} {result.code} left={left} {[c[0] for c in case.leases.calls]})",
        (result.status, result.code) == ("FAILED", "engine_exited")
        and left == []
        and [c[0] for c in case.leases.calls] == ["acquire", "get", "release"],
    )
    # ... and a group that does not empty after the KILL keeps the lease: FAILED
    # termination_unverified, the record failed, nothing released
    seen.clear()
    calls: list[str] = []
    case = Case(fx, gate, factory, command=["/bin/sh", "-c", "sleep 120 & sleep 120"])
    original_terminate = case.provider.terminate_now

    def terminate(lease_id: str, **bound: Any) -> Any:
        calls.append("terminate")
        return original_terminate(lease_id, **bound)

    def stuck(pgid: int, start: int | None) -> list[int]:
        calls.append("members")
        return [pgid]

    case.provider.terminate_now = terminate  # type: ignore[method-assign]
    # the kill-and-verify wait (10 s) passes on a virtual clock: each controller sleep advances
    # it, so the group is still checked many times but the proof does not wait out real seconds
    skew = [0.0]

    def advance(seconds: float) -> None:
        skew[0] += seconds

    with (
        mock.patch.object(vc, "process_start_time", unreadable),
        mock.patch.object(vc, "group_members", stuck),
        mock.patch.object(case.controller, "_clock", lambda: time.monotonic() + skew[0]),
        mock.patch.object(case.controller, "_sleep", advance),
    ):
        result = case.start(key="identity-unreadable-stuck")
    check(
        f"identity unreadable, group not emptied: FAILED termination_unverified, record failed, lease KEPT ({result.status} {result.code} {getattr(result.deployment, 'state', None)} {[c[0] for c in case.leases.calls]})",
        (result.status, result.code) == ("FAILED", "termination_unverified")
        and result.deployment.state == "failed"
        and result.deployment.failure_code == "termination_unverified"
        and [c[0] for c in case.leases.calls] == ["acquire"]
        and "terminate" not in calls
        and calls.count("members") > 1,
    )
    if seen:
        reap([seen[0]])
        for pid in vc.group_members(seen[0], None):
            reap([pid])
    # (2) the real binding: an unreachable database is StoreUnavailable on every call
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker as maker

    unreachable = binding.SqlServingStore(
        maker(bind=create_engine(f"postgresql+psycopg://x:y@127.0.0.1:{free_port()}/z")),
        ORG,
        request_id="req-down",
    )
    for name, call in (
        (
            "create",
            lambda: unreachable.create(
                **fields(
                    serving_config_sha256=CONFIG_SHA,
                    weights_digest=gate.version.weights_digest,
                    endpoint="127.0.0.1:1",
                    health_endpoint="127.0.0.1:2",
                    provider_ref=t803.LEASE_A,
                    deployment_key="unreachable",
                )
            ),
        ),
        ("get", lambda: unreachable.get(PROJECT, uuid.uuid4())),
        (
            "transition",
            lambda: unreachable.transition(
                PROJECT, uuid.uuid4(), observed="starting", state="ready"
            ),
        ),
    ):
        try:
            call()
            raised = "nothing"
        except vc.StoreUnavailable:
            raised = "StoreUnavailable"
        except Exception as exc:  # noqa: BLE001 -- the check names what was raised
            raised = type(exc).__name__
        check(
            f"real binding, database unreachable: {name} -> StoreUnavailable ({raised})",
            raised == "StoreUnavailable",
        )


def store_loss_and_run_file(fx: Any, gate: Gate, factory: Any) -> None:
    """P2-F1 A1/A3: a database that cannot be reached, before and during supervision; run files
    whose pids or start times are not plain integers."""
    for kind, label in (("approve", "before anything"), ("create", "after the lease")):
        case = Case(fx, gate, factory)
        case.store.unreachable = {kind}
        result = case.start(key=f"store-lost-{kind}")
        released = [c[0] for c in case.leases.calls]
        check(
            f"database unreachable {label}: BLOCKED store_unavailable, nothing launched, no lease left ({result.to_dict()} {released})",
            (result.status, result.code) == ("BLOCKED", "store_unavailable")
            and result.blocked_external
            # FTF-0802-F1: the bound release reads the lease back first
            and released in ([], ["acquire", "get", "release"])
            and (released == []) == (kind == "approve"),
        )
    # lost while supervising: the next write (ready -> unknown) fails
    case = Case(fx, gate, factory, mode="flap", startup=5.0)
    thread = case.start_async("store-lost-supervising")
    check("store lost while supervising: ready first", case.wait_event("ready"))
    row = case.store.get(PROJECT, uuid.UUID(case.events[0]["deployment"]["id"]))
    engine_pid = json.loads((case.run_dir / f"{row.id}.json").read_text())["engine_pid"]
    case.store.unreachable = {"transition"}
    thread.join(30)
    result = case.result
    health = get_status(f"http://127.0.0.1:{case.health_port}/health/live")
    check(
        f"store lost while supervising: the engine is stopped (no unwatched engine), BLOCKED store_unavailable ({result.to_dict()})",
        (result.status, result.code) == ("BLOCKED", "store_unavailable")
        and result.blocked_external is True
        and any(e["event"] == "store_unavailable" for e in case.events)
        and not thread.is_alive(),
    )
    check(
        f"... the engine group is gone, the lease released, the health endpoint closed ({health})",
        not running(engine_pid)
        and [c[0] for c in case.leases.calls] == ["acquire", "get", "release"]
        and health == 0,
    )
    case.store.unreachable = set()
    status = case.controller.status(PROJECT, uuid.UUID(row.id))
    check(
        f"... the record still says ready, but status reports unknown, never ready ({status.deployment.state} {status.observed_state} {status.observation})",
        status.deployment.state == "ready"
        and status.observed_state == "unknown"
        and status.observation == "controller_unreachable",
    )
    # status / stop with the database unreachable propagate the typed exception to the CLI
    case.store.unreachable = {"get"}
    case.store.get = lambda *a: (_ for _ in ()).throw(vc.StoreUnavailable())  # type: ignore[method-assign]
    for action in (case.controller.status, case.controller.stop):
        try:
            action(PROJECT, uuid.UUID(row.id))
            raised = False
        except vc.StoreUnavailable:
            raised = True
        check(f"{action.__name__} with the database unreachable: StoreUnavailable", raised)
    # A3: run files with a null start time, booleans as pids
    case = Case(fx, gate, factory)
    row = case.store.create(
        **fields(
            serving_config_sha256=CONFIG_SHA,
            weights_digest=gate.version.weights_digest,
            endpoint=f"127.0.0.1:{case.port}",
            health_endpoint=f"127.0.0.1:{case.health_port}",
            provider_ref=t803.LEASE_A,
            deployment_key="run-file-types",
        )
    )
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    for label, document in (
        (
            "a dead controller pid with a null start time",
            {"controller_pid": dead.pid, "controller_start_time": None},
        ),
        (
            "a boolean controller pid",
            {"controller_pid": True, "controller_start_time": vc.process_start_time(1)},
        ),
        ("a boolean engine pid", {"engine_pid": True, "engine_start_time": 1}),
        ("a boolean engine start time", {"engine_pid": dead.pid, "engine_start_time": True}),
        ("a null engine start time", {"engine_pid": dead.pid, "engine_start_time": None}),
    ):
        (case.run_dir / f"{row.id}.json").write_text(
            json.dumps({"deployment_id": row.id, "lease_id": t803.LEASE_A, **document})
        )
        try:
            result = case.controller.stop(PROJECT, uuid.UUID(row.id))
            answer = (result.status, result.code)
        except Exception as exc:  # noqa: BLE001 -- the check reports what was raised
            answer = ("raised", type(exc).__name__)
        check(
            f"run file with {label}: BLOCKED engine_state_unknown, nothing signalled, lease kept ({answer})",
            answer == ("BLOCKED", "engine_state_unknown") and case.leases.calls == [],
        )


def unverified_termination(fx: Any, gate: Gate, factory: Any) -> None:
    """P2-F1 (2): an engine group whose end cannot be verified keeps the lease, on both paths."""
    case = Case(fx, gate, factory, mode="exit")
    case.controller._stop_engine = lambda pid, start_time: False  # type: ignore[method-assign]
    thread = case.start_async("unverified-supervision")
    thread.join(30)
    result = case.result
    check(
        f"supervision: an unverifiable end -> FAILED termination_unverified, record failed, lease KEPT ({result.status} {result.code})",
        result.status == "FAILED"
        and result.code == "termination_unverified"
        and result.deployment.state == "failed"
        and result.deployment.failure_code == "termination_unverified"
        and [c[0] for c in case.leases.calls] == ["acquire"],
    )
    case = Case(fx, gate, factory)
    row = case.store.create(
        **fields(
            serving_config_sha256=CONFIG_SHA,
            weights_digest=gate.version.weights_digest,
            endpoint=f"127.0.0.1:{case.port}",
            health_endpoint=f"127.0.0.1:{case.health_port}",
            provider_ref=t803.LEASE_A,
            deployment_key="orphan-unverified",
        )
    )
    engine = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    (case.run_dir / f"{row.id}.json").write_text(
        json.dumps(
            {
                "deployment_id": row.id,
                "lease_id": t803.LEASE_A,
                "controller_pid": 1,
                "controller_start_time": -1,
                "engine_pid": engine.pid,
                "engine_start_time": vc.process_start_time(engine.pid),
            }
        )
    )
    case.controller._stop_engine = lambda pid, start_time: False  # type: ignore[method-assign]
    result = case.controller.stop(PROJECT, uuid.UUID(row.id))
    check(
        f"stop: an unverifiable end -> BLOCKED termination_unverified, lease KEPT, record open ({result.status} {result.code})",
        result.status == "BLOCKED"
        and result.code == "termination_unverified"
        and case.leases.calls == []
        and case.store.get(PROJECT, uuid.UUID(row.id)).state == "starting",
    )
    engine.kill()
    engine.wait()
    # P2-F2: the database lost mid-supervision AND the engine group cannot be verified empty: the
    # lease is KEPT (no release), the engine is not signalled further, BLOCKED
    # termination_unverified -- never store_unavailable with the lease gone under a running group
    case = Case(fx, gate, factory, mode="flap", startup=5.0)
    thread = case.start_async("store-lost-unverified")
    check("store lost + unverified: ready first", case.wait_event("ready"))
    row = case.store.get(PROJECT, uuid.UUID(case.events[0]["deployment"]["id"]))
    engine_pid = json.loads((case.run_dir / f"{row.id}.json").read_text())["engine_pid"]
    asked: list[tuple[int, object]] = []

    def unverifiable(pid: int, start_time: object) -> bool:
        asked.append((pid, start_time))
        return False

    try:
        case.controller._stop_engine = unverifiable  # type: ignore[method-assign]
        case.store.unreachable = {"transition"}
        thread.join(30)
        # without the branch the controller waits on an engine it never verified gone: no answer
        result = getattr(case, "result", None) if not thread.is_alive() else None
        outcome = (
            result.to_dict() if result is not None else "no answer (still waiting on the engine)"
        )
        check(
            f"store lost + unverifiable end: BLOCKED termination_unverified, lease KEPT, engine untouched ({outcome} {[c[0] for c in case.leases.calls]} {asked})",
            result is not None
            and (result.status, result.code) == ("BLOCKED", "termination_unverified")
            and result.deployment is not None
            and result.deployment.id == row.id
            and any(e["event"] == "store_unavailable" for e in case.events)
            and [c[0] for c in case.leases.calls] == ["acquire"]
            and [pid for pid, _ in asked] == [engine_pid]
            and running(engine_pid)
            and not thread.is_alive(),
        )
    finally:
        # also when a mutant run stops at the first failed check (MUTATION_GATE_MUTANT)
        with contextlib.suppress(OSError):
            os.killpg(engine_pid, signal.SIGKILL)


def scripted_stop(
    alive: list[bool], clock: list[float], grace: float
) -> tuple[bool, list[tuple[str, ...]]]:
    """`_stop_engine` with the process checks, signals, clock and sleep scripted: the exact call
    sequence pins the TERM wait, the early exit and the final verdict."""
    from unittest import mock

    calls: list[tuple[str, ...]] = []
    alive_it, clock_it = iter(alive), iter(clock)
    settings = vc.ServingSettings(
        "127.0.0.1", 1, 2, 3, p1.SECRET_REF, (Path("/srv"),), Path("/run"), 1, stop_grace_s=grace
    )
    controller = vc.ServingController(
        organization_id=ORG,
        settings=settings,
        store=None,  # type: ignore[arg-type]
        secrets_source=Secret(),
        provider=None,  # type: ignore[arg-type]
        clock=lambda: next(clock_it),
        sleep=lambda seconds: calls.append(("sleep",)),
    )

    def checked(pid: int, start_time: int) -> list[int]:
        calls.append(("alive",))
        return [pid] if next(alive_it) else []

    with (
        mock.patch.object(vc, "group_members", checked),
        mock.patch.object(vc.os, "killpg", lambda pid, sig: calls.append(("kill", sig.name))),
    ):
        verdict = controller._stop_engine(4242, 7)
    return verdict, calls


def scripted_group_emptied(members: list[bool], clock: list[float]) -> tuple[bool, list[str]]:
    """`_group_emptied` with the scans, clock and sleep scripted: the exact sequence pins the
    deadline (no scan after it) and the final verdict."""
    from unittest import mock

    calls: list[str] = []
    members_it, clock_it = iter(members), iter(clock)
    settings = vc.ServingSettings(
        "127.0.0.1", 1, 2, 3, p1.SECRET_REF, (Path("/srv"),), Path("/run"), 1
    )
    controller = vc.ServingController(
        organization_id=ORG,
        settings=settings,
        store=None,  # type: ignore[arg-type]
        secrets_source=Secret(),
        provider=None,  # type: ignore[arg-type]
        clock=lambda: next(clock_it),
        sleep=lambda seconds: calls.append("sleep"),
    )

    def scan(pgid: int, start: int | None) -> list[int]:
        calls.append("scan")
        return [pgid] if next(members_it) else []

    with mock.patch.object(vc, "group_members", scan):
        verdict = controller._group_emptied(4242, wait=10.0)
    return verdict, calls


def edge_suite() -> None:
    # _group_emptied: deadline at 0 + 10; the clock reads 0 (start), 5, then exactly 10
    verdict, calls = scripted_group_emptied([True, True], [0.0, 5.0, 10.0])
    check(
        f"group emptied: still a member at the deadline -> False, no scan or sleep past it ({verdict} {calls})",
        verdict is False and calls == ["scan", "sleep", "scan"],
    )
    verdict, calls = scripted_group_emptied([True, False], [0.0, 5.0, 9.0])
    check(
        f"group emptied: empty before the deadline -> True at once ({verdict} {calls})",
        verdict is True and calls == ["scan", "sleep", "scan"],
    )
    # /proc/<pid>/stat parsing: the start time is field 22; comm may hold spaces and ')'
    after = ["S"] + [str(i) for i in range(1, 19)] + ["987"]
    check(
        "stat: exactly 20 fields after comm",
        vc.stat_start_time("1 (a b) " + " ".join(after)) == 987,
    )
    check(
        "stat: 19 fields is too short", vc.stat_start_time("1 (a) " + " ".join(after[:-1])) is None
    )
    check("stat: comm with ') '", vc.stat_start_time("1 (x) y) " + " ".join(after)) == 987)
    for state in ("Z", "X"):
        check(
            f"stat: state {state} is not running",
            vc.stat_start_time("1 (a) " + " ".join([state, *after[1:]])) is None,
        )
    check("stat: own process has a start time", vc.process_start_time(os.getpid()) is not None)

    idle = vc.ServingController(
        organization_id=ORG,
        settings=vc.ServingSettings(
            "127.0.0.1", 1, 2, 3, p1.SECRET_REF, (Path("/srv"),), Path("/run"), 1
        ),
        store=None,  # type: ignore[arg-type]
        secrets_source=Secret(),
        provider=None,  # type: ignore[arg-type]
    )
    check("health before any launch: neither live nor ready", idle.health() == (False, False))
    # readiness is fresh for exactly one probe round (0.5 + 5 x 10 = 50.5 s) after the last ready
    # probe
    now = [0.0]
    timed = vc.ServingController(
        organization_id=ORG,
        settings=vc.ServingSettings(
            "127.0.0.1",
            1,
            2,
            3,
            p1.SECRET_REF,
            (Path("/srv"),),
            Path("/run"),
            1,
            probe_interval_s=0.5,
        ),
        store=None,  # type: ignore[arg-type]
        secrets_source=Secret(),
        provider=None,  # type: ignore[arg-type]
        clock=lambda: now[0],
    )
    running = type("Running", (), {"poll": lambda self: None, "pid": 1})()
    timed._supervision = vc._Supervision(
        None, running, 1, compute_lease(), last_ready_at=10.0, ready=True
    )
    for at, expected in ((10.0, (True, True)), (60.5, (True, True)), (60.5001, (True, False))):
        now[0] = at
        check(f"health freshness at {at}: {expected}", timed.health() == expected)
    timed._supervision.ready = False
    now[0] = 10.0
    check("health: a not-ready supervision is never ready", timed.health() == (True, False))
    check("serving id before any launch: none", idle.serving_id() is None)
    zombie = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])
    started = vc.process_start_time(zombie.pid)
    deadline = time.monotonic() + 5
    while vc.process_start_time(zombie.pid) is not None and time.monotonic() < deadline:
        time.sleep(0.05)
    check(
        "an exited, unreaped child reads as gone (zombie)",
        started is not None
        and vc.process_start_time(zombie.pid) is None
        and zombie.returncode is None,
    )
    zombie.wait()
    verdict, calls = scripted_stop([False], [], 5.0)
    check(f"stop: already gone -> True, no signal ({calls})", verdict and calls == [("alive",)])
    verdict, calls = scripted_stop([True, False], [0.0, 1.0], 5.0)
    check(
        f"stop: gone during the TERM wait -> True at once, no KILL ({calls})",
        verdict and calls == [("alive",), ("kill", "SIGTERM"), ("alive",)],
    )
    verdict, calls = scripted_stop([True, True, False], [0.0, 0.0, 0.0, 20.0], 0.0)
    check(
        f"stop: a zero grace never waits at its deadline; KILL follows ({calls})",
        verdict
        and calls == [("alive",), ("kill", "SIGTERM"), ("alive",), ("kill", "SIGKILL"), ("alive",)],
    )
    verdict, calls = scripted_stop([True, True, True], [0.0, 0.0, 0.0, 20.0], 0.0)
    check(f"stop: still there after KILL -> False ({calls})", verdict is False)
    verdict, calls = scripted_stop([True, True, True, False], [0.0, 1.0, 9.0, 0.0, 0.0], 5.0)
    check(
        f"stop: waits out the grace, sleeping between checks ({calls})",
        verdict
        and calls
        == [
            ("alive",),
            ("kill", "SIGTERM"),
            ("alive",),
            ("sleep",),
            ("alive",),
            ("kill", "SIGKILL"),
            ("alive",),
        ],
    )

    # the health answer must name this deployment's id exactly as recorded
    port = free_port()
    row = vc.DeploymentRow(
        id="Dep-Upper ",
        project_id=str(PROJECT),
        model_version_id=str(VERSION),
        deployment_key="k",
        serving_provider="local_nvidia",
        serving_config_sha256=CONFIG_SHA,
        weights_digest=DIGEST,
        vllm_version="0.34.0",
        endpoint="127.0.0.1:1",
        health_endpoint=f"127.0.0.1:{port}",
        provider_ref="lease-1",
        state="ready",
        failure_code=None,
    )
    fake = FakeHealth(port, {"/health/live": (200, {"deployment_id": "Dep-Upper "})})
    try:
        check("own health: the exact recorded id", vc._own_health(row, "live") == 200)
        fake.answers["/health/live"] = (200, {"deployment_id": "dep-upper"})
        check(
            "own health: a case/space variant is foreign",
            vc._own_health(row, "live") == vc._FOREIGN,
        )
    finally:
        fake.close()


def boundary_pins(fx: Any, gate: Gate, factory: Any) -> None:
    """Exact boundaries the uncapped mutation gate named (2026-12-02)."""
    # the startup timeout fires only once strictly MORE than the timeout has passed
    case = Case(fx, gate, factory, mode="never_ready", startup=1.0)
    reads = [0]

    def clock() -> float:
        reads[0] += 1
        return 0.0 if reads[0] == 1 else 1.0  # every later read: exactly the timeout

    case.controller._clock = clock
    thread = case.start_async("boundary-timeout")
    time.sleep(1.0)
    case.controller.request_stop()
    thread.join(30)
    check(
        f"startup timeout: elapsed == timeout is not yet a timeout ({case.result})",
        case.result is not None and case.result.status == "TERMINATED" and case.result.code is None,
    )

    # a stop that waits zero seconds for a live controller never polls the record
    case = Case(fx, gate, factory)
    row = case.store.create(
        project_id=PROJECT,
        model_version_id=VERSION,
        deployment_key="live-controller",
        serving_provider="local_nvidia",
        serving_config_sha256=CONFIG_SHA,
        weights_digest=gate.version.weights_digest,
        vllm_version="0.34.0",
        endpoint=f"127.0.0.1:{free_port()}",
        health_endpoint=f"127.0.0.1:{free_port()}",
        provider_ref=t803.LEASE_A,
    )
    dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    (case.run_dir / f"{row.id}.json").write_text(
        json.dumps(
            {
                "deployment_id": row.id,
                "lease_id": t803.LEASE_A,
                "controller_pid": dummy.pid,
                "controller_start_time": vc.process_start_time(dummy.pid),
            }
        )
    )
    polls: list[float] = []

    def sleep(seconds: float) -> None:
        polls.append(seconds)
        if len(polls) > 3:
            raise AssertionError("the zero-second stop wait polled")

    case.controller._clock = lambda: 5.0
    case.controller._sleep = sleep
    try:
        answer = case.controller.stop(PROJECT, uuid.UUID(row.id), wait_s=0)
    except AssertionError:
        answer = None
    dummy.wait(10)
    check(
        f"stop with a zero wait: the live controller is signalled, nothing polled, stop_unconfirmed ({answer})",
        answer is not None
        and answer.code == "stop_unconfirmed"
        and polls == []
        and dummy.returncode == -15,
    )


def probe_suite() -> None:
    def fake(answers: dict[tuple[str, str, bool], tuple[int, bytes]], calls: list[Any]) -> Any:
        def http(
            method: str, url: str, *, headers: Any = None, body: Any = None
        ) -> tuple[int, bytes]:
            auth = bool(headers and headers.get("Authorization") == "Bearer k")
            calls.append((method, url, auth, headers, body))
            return answers.get((method, url.split("127.0.0.1:1")[1], auth), (500, b""))

        return http

    good = {
        ("GET", "/health", False): (200, b""),
        ("GET", "/v1/models", False): (401, b""),
        ("GET", "/v1/models", True): (200, json.dumps({"data": [{"id": "m"}]}).encode()),
        ("POST", "/v1/chat/completions", True): (
            200,
            json.dumps({"choices": [{"index": 0}]}).encode(),
        ),
    }
    calls: list[Any] = []
    result = vc.HttpEngineProbe(fake(good, calls)).probe("127.0.0.1:1", "m", "k")
    check("probe: ready", result == vc.ProbeResult(True, "ready"))
    body = json.loads(calls[-1][4])
    check(
        "probe: completion request",
        calls[-1][3]["Content-Type"] == "application/json"
        and body["max_tokens"] == 1
        and body["temperature"] == 0
        and body["model"] == "m"
        and body["messages"][0]["role"] == "user"
        and body["messages"][0]["content"].startswith("readiness probe ")
        and len(body["messages"][0]["content"]) == len("readiness probe ") + 32,
    )
    for label, change, code in (
        ("health down", {("GET", "/health", False): (503, b"")}, "engine_health_unavailable"),
        ("no auth", {("GET", "/v1/models", False): (200, b"{}")}, "authentication_not_enforced"),
        ("api down", {("GET", "/v1/models", False): (0, b"")}, "engine_api_unavailable"),
        ("models fail", {("GET", "/v1/models", True): (500, b"")}, "served_model_missing"),
        ("models not json", {("GET", "/v1/models", True): (200, b"x")}, "served_model_missing"),
        ("models list", {("GET", "/v1/models", True): (200, b"[]")}, "served_model_missing"),
        (
            "two models",
            {
                ("GET", "/v1/models", True): (
                    200,
                    json.dumps({"data": [{"id": "m"}, {"id": "n"}]}).encode(),
                )
            },
            "served_model_missing",
        ),
        (
            "other model",
            {("GET", "/v1/models", True): (200, json.dumps({"data": [{"id": "n"}]}).encode())},
            "served_model_missing",
        ),
        (
            "completion fails",
            {("POST", "/v1/chat/completions", True): (500, b"")},
            "inference_probe_failed",
        ),
        (
            "completion not json",
            {("POST", "/v1/chat/completions", True): (200, b"x")},
            "inference_probe_failed",
        ),
        (
            "completion no choices",
            {("POST", "/v1/chat/completions", True): (200, b'{"choices": []}')},
            "inference_probe_failed",
        ),
        (
            "completion list",
            {("POST", "/v1/chat/completions", True): (200, b"[1]")},
            "inference_probe_failed",
        ),
        (
            "choices not list",
            {("POST", "/v1/chat/completions", True): (200, b'{"choices": {"a": 1}}')},
            "inference_probe_failed",
        ),
    ):
        got = vc.HttpEngineProbe(fake({**good, **change}, [])).probe("127.0.0.1:1", "m", "k")
        check(
            f"probe {label}: {code} (got {got.code})",
            got == vc.ProbeResult(False, code, unsafe=code == "authentication_not_enforced"),
        )
    # the real HTTP helper: no proxy, bounded, errors as status codes
    check(
        "http: refused connection is 0",
        vc._http("GET", f"http://127.0.0.1:{free_port()}/x")[0] == 0,
    )
    check("http: malformed URL is 0", vc._http("GET", "not a url")[0] == 0)
    # a recording proxy on a local port: the helper must never connect to it, whatever the env says
    proxy = socket.socket()
    proxy.bind(("127.0.0.1", 0))
    proxy.listen(8)
    proxy.settimeout(0.5)
    target = socket.socket()
    target.bind(("127.0.0.1", 0))
    target.listen(8)
    port = target.getsockname()[1]
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        os.environ[name] = f"http://127.0.0.1:{proxy.getsockname()[1]}"
    os.environ.pop("NO_PROXY", None)
    os.environ.pop("no_proxy", None)
    try:
        threading.Thread(
            target=lambda: vc._http("GET", f"http://127.0.0.1:{port}/x"), daemon=True
        ).start()
        try:
            proxy.accept()[0].close()
            proxied = True
        except TimeoutError:
            proxied = False
        direct = target.accept()[0]
        direct.close()
        check("http: never through a proxy, straight to the declared address", not proxied)
    finally:
        for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
            os.environ.pop(name, None)
        proxy.close()
        target.close()
    check("json helper", vc._json(b"{") is None and vc._json(b"[1]") == [1])
    check("address v4", vc._address("10.0.0.1", 80) == "10.0.0.1:80")
    check("address v6", vc._address("::1", 80) == "[::1]:80")
    check("address v4-mapped v6", vc._address("::ffff:10.0.0.1", 80) == "[::ffff:10.0.0.1]:80")
    for status, ok in (
        ("STARTED", True),
        ("TERMINATED", True),
        ("FAILED", False),
        ("BLOCKED", False),
        ("REFUSED", False),
        ("started", False),
        (" STARTED", False),
    ):
        check(f"outcome {status!r} ok is {ok}", vc.ServingOutcome(status).ok is ok)
    check("process start time of a missing pid", vc.process_start_time(2**22 + 1) is None)
    check("process start time of self", isinstance(vc.process_start_time(os.getpid()), int))
    check(
        "launch variables",
        vc.LAUNCH_VARIABLES
        == frozenset(
            {"VLLM_API_KEY", "CUDA_VISIBLE_DEVICES", "HOME", "TMPDIR", "XDG_CACHE_HOME", "PATH"}
        ),
    )
    check("engine module", vc.ENGINE_MODULE == ("-I", "-m", "vllm.entrypoints.cli.main", "serve"))
    check(
        "no launch variable overrides a compiled one",
        not vc.LAUNCH_VARIABLES & set(sc.ENGINE_ENVIRONMENT),
    )


def settings_suite() -> None:
    base = {
        "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
        "SOVRA_SERVING_PORT": "8100",
        "SOVRA_SERVING_HEALTH_PORT": "8101",
        "SOVRA_SERVING_ENGINE_PORT": "8102",
        "SOVRA_SERVING_API_KEY_REF": p1.SECRET_REF,
        "SOVRA_SERVING_APPROVED_ROOTS": f"/srv/a{os.pathsep}/srv/b",
        "SOVRA_SERVING_RUN_DIR": "/run/x",
        "SOVRA_SERVING_MIN_VRAM_GB": "8",
    }
    got = vc.ServingSettings.from_environment(base)
    check(
        "settings",
        got
        == vc.ServingSettings(
            "127.0.0.1",
            8100,
            8101,
            8102,
            p1.SECRET_REF,
            (Path("/srv/a"), Path("/srv/b")),
            Path("/run/x"),
            8 << 30,
            900.0,
            5.0,
            30.0,
        ),
    )
    declared = got.declaration()
    check(
        "declaration: the engine is declared on loopback and the engine port only",
        declared
        == sc.ServingDeclaration(
            "127.0.0.1", (8102,), p1.SECRET_REF, (Path("/srv/a"), Path("/srv/b"))
        )
        and vc.ServingSettings.from_environment({**base, "SOVRA_SERVING_BIND_HOST": "10.0.0.5"})
        .declaration()
        .bind_host
        == "127.0.0.1",
    )
    for clash in (
        {"SOVRA_SERVING_ENGINE_PORT": "8100"},
        {"SOVRA_SERVING_ENGINE_PORT": "8101"},
        {"SOVRA_SERVING_HEALTH_PORT": "8100"},
    ):
        try:
            vc.ServingSettings.from_environment({**base, **clash})
            check(f"settings: ports must differ {clash}", False)
        except ValueError:
            pass
    tuned = vc.ServingSettings.from_environment(
        {
            **base,
            "SOVRA_SERVING_STARTUP_TIMEOUT_S": "1",
            "SOVRA_SERVING_PROBE_INTERVAL_S": "60",
            "SOVRA_SERVING_STOP_GRACE_S": "600",
        }
    )
    check(
        "bounds inclusive",
        (tuned.startup_timeout_s, tuned.probe_interval_s, tuned.stop_grace_s) == (1.0, 60.0, 600.0),
    )
    for name in list(base):
        try:
            vc.ServingSettings.from_environment({k: v for k, v in base.items() if k != name})
            check(f"settings without {name} refused", False)
        except ValueError as exc:
            check(f"settings without {name} names it", name in str(exc))
    for name, value in (
        ("SOVRA_SERVING_APPROVED_ROOTS", "relative"),
        ("SOVRA_SERVING_RUN_DIR", "run"),
        ("SOVRA_SERVING_PORT", "x"),
        ("SOVRA_SERVING_STARTUP_TIMEOUT_S", "0.5"),
        ("SOVRA_SERVING_STARTUP_TIMEOUT_S", "7201"),
        ("SOVRA_SERVING_PROBE_INTERVAL_S", "0.01"),
        ("SOVRA_SERVING_STOP_GRACE_S", "601"),
        ("SOVRA_SERVING_MIN_VRAM_GB", "x"),
    ):
        try:
            vc.ServingSettings.from_environment({**base, name: value})
            check(f"settings {name}={value} refused", False)
        except ValueError:
            pass
    check("v6 health server class", vc._V6Server.address_family == socket.AF_INET6)
    for name in ("SOVRA_SERVING_PORT", "SOVRA_SERVING_HEALTH_PORT", "SOVRA_SERVING_ENGINE_PORT"):
        for value, ok in (
            ("0", False),
            ("65536", False),
            ("1", True),
            ("65535", True),
            ("-1", False),
        ):
            try:
                vc.ServingSettings.from_environment({**base, name: value})
                check(f"{name}={value} accepted", ok)
            except ValueError:
                check(f"{name}={value} refused", not ok)


# -- the CLI ------------------------------------------------------------------------------------


def cli_suite() -> None:
    org, project, other = str(ORG), str(PROJECT), str(uuid.uuid4())
    check("usage: no arguments", cli.main([], {}) == cli.EXIT_USAGE)
    check("usage: unknown command", cli.main(["serving", "restart"], {}) == cli.EXIT_USAGE)
    check(
        "usage: missing settings",
        cli.main(
            [
                "serving",
                "status",
                "--organization-id",
                org,
                "--project-id",
                project,
                "--deployment-id",
                other,
            ],
            {},
        )
        == cli.EXIT_USAGE,
    )
    fx = p1.Fixture()
    try:
        with sqlite_world() as (factory, _audit, gate):
            gate.artifact.source_uri = fx.model_uri
            gate.version.weights_digest = fx.artifact.registry_weights_digest
            run_dir = Path(tempfile.mkdtemp(dir=fx.base))
            port, health_port = free_port(), free_port()
            env = {
                "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
                "SOVRA_SERVING_PORT": str(port),
                "SOVRA_SERVING_HEALTH_PORT": str(health_port),
                "SOVRA_SERVING_ENGINE_PORT": str(free_port()),
                "SOVRA_SERVING_API_KEY_REF": p1.SECRET_REF,
                "SOVRA_SERVING_APPROVED_ROOTS": str(fx.root),
                "SOVRA_SERVING_RUN_DIR": str(run_dir),
                "SOVRA_SERVING_MIN_VRAM_GB": "8",
                "SOVRA_SERVING_PROBE_INTERVAL_S": "0.1",
                "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(fx.base),
            }
            config = fx.base / "serving.json"
            config.write_text(json.dumps(SERVING))
            base_host = t5.Host()
            base_host.work_dirs.add(os.path.realpath(run_dir))
            base_host.existing.add(os.path.realpath(run_dir))
            host = harness.ServingHost(base_host, run_dir)
            memory = MemoryStore(factory)
            leases = t803.FakeLeaseStore()
            facts = t803.FakeFacts()
            facts.trainer_list = []
            facts.due = False
            parts = {
                "host": host,
                "lease_store": leases,
                "termination_facts": facts,
                "store": memory,
                "secrets_source": Secret(),
                "object_store": t5.Store(),
                "controller_options": {
                    "engine_command": [sys.executable, str(STAND_IN), "serve"],
                    "validate": lambda compiled: None,
                },
            }
            start = [
                "serving",
                "start",
                "--organization-id",
                org,
                "--project-id",
                project,
                "--model-version-id",
                str(VERSION),
                "--deployment-key",
                "cli-prod",
                "--config",
                str(config),
            ]
            for index in (3, 5, 7):
                args = [
                    "serving",
                    "status",
                    "--organization-id",
                    org,
                    "--project-id",
                    project,
                    "--deployment-id",
                    other,
                ]
                args[index] = args[index].upper()
                check(
                    f"usage: non-canonical uuid at {args[index - 1]}",
                    cli.main(args, env, **parts) == cli.EXIT_USAGE,
                )
            upper_version = [*start]
            upper_version[7] = upper_version[7].upper()
            upper_version[9] = "Bad"  # were the id accepted, the controller would refuse (exit 3)
            check(
                "usage: non-canonical model version id",
                cli.main(upper_version, env, **parts) == cli.EXIT_USAGE,
            )
            check(
                "canonical ids reach the controller",
                cli.main(
                    [
                        "serving",
                        "status",
                        "--organization-id",
                        org,
                        "--project-id",
                        project,
                        "--deployment-id",
                        other,
                    ],
                    env,
                    **parts,
                )
                == cli.EXIT_BLOCKED,
            )
            bad = fx.base / "bad.json"
            bad.write_text("[1]")
            check(
                "usage: config not an object",
                cli.main([*start[:-1], str(bad)], env, **parts) == cli.EXIT_USAGE,
            )
            check(
                "usage: config missing",
                cli.main([*start[:-1], str(fx.base / "nope")], env, **parts) == cli.EXIT_USAGE,
            )
            # FTF-0802-F1: injected stores but no trainer facts and no database: the entry builds
            # the SQL trainer facts and fails closed as a usage error before anything is leased
            no_facts = {k: v for k, v in parts.items() if k != "termination_facts"}
            out = io_capture()
            with out:
                rc = cli.main(start, env, **no_facts)
            check(
                f"cli start without trainer facts or a database: usage error, nothing leased ({out.text()!r})",
                rc == cli.EXIT_USAGE
                and json.loads(out.text().splitlines()[-1])
                == {"status": "USAGE_ERROR", "detail": "ValueError"}
                and leases.calls == [],
            )
            out = io_capture()
            stopper = threading.Timer(1.5, lambda: os.kill(os.getpid(), signal.SIGTERM))
            stopper.start()
            with out:
                rc = cli.main(start, env, **parts)
            stopper.cancel()
            lines = [json.loads(line) for line in out.text().splitlines() if line.strip()]
            check(f"cli start: exit 0 after SIGTERM (got {rc})", rc == cli.EXIT_OK)
            check(
                "cli start: JSON event lines then the result",
                [line.get("event") for line in lines[:-1]] == ["starting", "ready", "terminated"]
                and lines[-1]["status"] == "TERMINATED",
            )
            check(
                "cli start: signal handlers restored",
                signal.getsignal(signal.SIGTERM) == signal.SIG_DFL,
            )
            release = [c for c in leases.calls if c[0] == "release"]
            check(
                f"cli start: the lease released once, bound to holder and epoch ({leases.calls})",
                [c[0] for c in leases.calls] == ["acquire", "get", "release"]
                and len(release) == 1
                and release[0][1][1:] == (HOLDER, EPOCH),
            )
            check(
                f"cli start: the release verified the device on this host ({host.termination_calls})",
                host.termination_calls == [harness.GPU_QUERY, harness.APPS_QUERY]
                and [c[0] for c in facts.calls] == ["trainers"],
            )
            deployment_id = lines[-1]["deployment"]["id"]
            ids = [
                "--organization-id",
                org,
                "--project-id",
                project,
                "--deployment-id",
                deployment_id,
            ]
            for command, status in (
                ("status", "STATUS"),
                ("health", "HEALTH"),
                ("stop", "TERMINATED"),
            ):
                if command == "stop" and lines[-1].get("status") != "TERMINATED":
                    # a stop of a record left open would signal its recorded controller: this
                    # very test process (the start above already failed its check)
                    check("cli stop: skipped, the start did not close the record", False)
                    continue
                out = io_capture()
                with out:
                    rc = cli.main(["serving", command, *ids], env, **parts)
                doc = json.loads(out.text())
                check(
                    f"cli {command}: exit 0 and {status}",
                    rc == cli.EXIT_OK and doc["status"] == status,
                )
            out = io_capture()
            with out:
                rc = cli.main(
                    [
                        "serving",
                        "status",
                        "--organization-id",
                        org,
                        "--project-id",
                        project,
                        "--deployment-id",
                        other,
                    ],
                    env,
                    **parts,
                )
            check(
                "cli status of an unknown deployment: exit 3",
                rc == cli.EXIT_BLOCKED and json.loads(out.text())["code"] == "deployment_not_found",
            )
            refused = dict(parts)
            refused["secrets_source"] = Secret("")
            out = io_capture()
            with out:
                rc = cli.main(
                    [*start[:8], "--deployment-key", "cli-two", *start[10:]], env, **refused
                )
            check(
                "cli start blocked: exit 3",
                rc == cli.EXIT_BLOCKED
                and json.loads(out.text().splitlines()[-1])["code"] == "secret_unavailable",
            )

            class LeaseStoreDown:
                def acquire(self, *a: Any, **k: Any) -> Any:
                    from sqlalchemy.exc import OperationalError

                    raise OperationalError("SELECT 1", {}, ConnectionRefusedError("refused"))

                def release(self, *a: Any, **k: Any) -> Any:
                    raise AssertionError("nothing was leased")

            down = {**parts, "lease_store": LeaseStoreDown()}
            out = io_capture()
            with out:
                rc = cli.main(
                    [*start[:8], "--deployment-key", "cli-lease-down", *start[10:]], env, **down
                )
            check(
                f"cli start with the lease store's database unreachable: BLOCKED store_unavailable, exit 3 ({rc} {out.text()[-120:]!r})",
                rc == cli.EXIT_BLOCKED
                and json.loads(out.text().splitlines()[-1])
                == {"status": "BLOCKED", "code": "store_unavailable"},
            )
            check(
                "cli secret source class",
                isinstance(cli.OpenBaoSecretSource(env), cli.OpenBaoSecretSource),
            )
            try:
                cli.OpenBaoSecretSource({}).resolve(p1.SECRET_REF)
                check("openbao source needs its configuration", False)
            except Exception as exc:  # noqa: BLE001
                check(
                    "openbao source refuses without SOVRA_OPENBAO_ADDR",
                    "SOVRA_OPENBAO_ADDR" in str(exc),
                )
    finally:
        fx.close()


class io_capture:  # noqa: N801
    def __enter__(self) -> io_capture:
        self._saved = sys.stdout
        self._buffer = __import__("io").StringIO()
        sys.stdout = self._buffer
        return self

    def __exit__(self, *exc: object) -> None:
        sys.stdout = self._saved

    def text(self) -> str:
        return self._buffer.getvalue()


# -- migration 0055, as the SQL it renders (alembic --sql, offline: no server needed) ------------

MIGRATION = ROOT / "apps/api/alembic/versions/0055_serving_deployments.py"
PARENT = next(
    line.split('"')[1]
    for line in MIGRATION.read_text().splitlines()
    if line.startswith("down_revision = ")
)

EXPECTED_UP: tuple[str, ...] = (
    "CREATE TABLE serving_deployments ( id UUID DEFAULT gen_random_uuid() NOT NULL, organization_id UUID NOT NULL, project_id UUID NOT NULL, model_version_id UUID NOT NULL, deployment_key VARCHAR(64) NOT NULL, serving_provider VARCHAR(32) NOT NULL, serving_config_sha256 VARCHAR(64) NOT NULL, weights_digest VARCHAR(71) NOT NULL, vllm_version VARCHAR(32) NOT NULL, endpoint VARCHAR(128) NOT NULL, health_endpoint VARCHAR(128) NOT NULL, provider_ref VARCHAR(128) NOT NULL, state VARCHAR(16) NOT NULL, failure_code VARCHAR(64), created_by VARCHAR(200) NOT NULL, created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, terminated_at TIMESTAMP WITH TIME ZONE, PRIMARY KEY (id), CONSTRAINT fk_serving_deployments_project FOREIGN KEY(organization_id, project_id) REFERENCES projects (organization_id, id) ON DELETE RESTRICT, CONSTRAINT fk_serving_deployments_model_version FOREIGN KEY(organization_id, model_version_id) REFERENCES model_versions (organization_id, id) ON DELETE RESTRICT, CONSTRAINT uq_serving_deployments_org_id UNIQUE (organization_id, id), CONSTRAINT ck_serving_deployments_provider CHECK (serving_provider IN ('local_nvidia', 'byoc_kubernetes')), CONSTRAINT ck_serving_deployments_state CHECK (state IN ('starting', 'ready', 'failed', 'unknown', 'terminated')), CONSTRAINT ck_serving_deployments_terminated CHECK ((state = 'terminated') = (terminated_at IS NOT NULL)), CONSTRAINT ck_serving_deployments_failure_code CHECK ((state = 'failed') <= (failure_code IS NOT NULL) AND (failure_code IS NULL OR state IN ('failed', 'terminated'))), CONSTRAINT ck_serving_deployments_digests CHECK (serving_config_sha256 ~ '^[0-9a-f]{64}$' AND weights_digest ~ '^sha256:[0-9a-f]{64}$'), CONSTRAINT ck_serving_deployments_identity CHECK (deployment_key ~ '^[a-z0-9][a-z0-9._-]{0,63}$' AND length(endpoint) > 0 AND length(health_endpoint) > 0 AND length(provider_ref) > 0 AND (failure_code IS NULL OR failure_code ~ '^[a-z][a-z0-9_]{0,63}$')), CONSTRAINT fk_serving_deployments_org FOREIGN KEY(organization_id) REFERENCES organizations (id) ON DELETE RESTRICT );",
    "CREATE INDEX ix_serving_deployments_organization_id ON serving_deployments (organization_id);",
    "CREATE UNIQUE INDEX uq_serving_deployments_live_key ON serving_deployments (organization_id, project_id, deployment_key) WHERE state <> 'terminated';",
    "CREATE UNIQUE INDEX uq_serving_deployments_live_endpoint ON serving_deployments (endpoint) WHERE state <> 'terminated';",
    "CREATE UNIQUE INDEX uq_serving_deployments_live_health_endpoint ON serving_deployments (health_endpoint) WHERE state <> 'terminated';",
    "CREATE FUNCTION serving_deployments_lifecycle() RETURNS trigger AS $$ BEGIN IF NEW.id <> OLD.id OR NEW.organization_id <> OLD.organization_id OR NEW.project_id <> OLD.project_id OR NEW.model_version_id <> OLD.model_version_id OR NEW.deployment_key <> OLD.deployment_key OR NEW.serving_provider <> OLD.serving_provider OR NEW.serving_config_sha256 <> OLD.serving_config_sha256 OR NEW.weights_digest <> OLD.weights_digest OR NEW.vllm_version <> OLD.vllm_version OR NEW.endpoint <> OLD.endpoint OR NEW.health_endpoint <> OLD.health_endpoint OR NEW.provider_ref <> OLD.provider_ref OR NEW.created_by <> OLD.created_by OR NEW.created_at <> OLD.created_at OR NOT ((OLD.state = NEW.state AND OLD.state IN ('ready', 'unknown', 'starting')) OR (OLD.state = 'starting' AND NEW.state IN ('ready', 'failed', 'unknown', 'terminated')) OR (OLD.state = 'ready' AND NEW.state IN ('failed', 'unknown', 'terminated')) OR (OLD.state = 'unknown' AND NEW.state IN ('ready', 'failed', 'terminated')) OR (OLD.state = 'failed' AND NEW.state = 'terminated')) OR (OLD.failure_code IS NOT NULL AND NEW.failure_code IS DISTINCT FROM OLD.failure_code) THEN RAISE EXCEPTION 'serving_deployment_transition_refused' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$ LANGUAGE plpgsql;",
    "CREATE TRIGGER serving_deployments_lifecycle BEFORE UPDATE ON serving_deployments FOR EACH ROW EXECUTE FUNCTION serving_deployments_lifecycle();",
    'GRANT SELECT, INSERT ON serving_deployments TO "sovra_app";',
    'GRANT UPDATE (state, failure_code, updated_at, terminated_at) ON serving_deployments TO "sovra_app";',
    "ALTER TABLE serving_deployments ENABLE ROW LEVEL SECURITY;",
    "ALTER TABLE serving_deployments FORCE ROW LEVEL SECURITY;",
    "CREATE POLICY tenant_isolation ON serving_deployments FOR ALL USING (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid) WITH CHECK (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid);",
    f"UPDATE alembic_version SET version_num='0055_serving_deployments' WHERE alembic_version.version_num = '{PARENT}';",
)

EXPECTED_DOWN: tuple[str, ...] = (
    "DROP POLICY IF EXISTS tenant_isolation ON serving_deployments;",
    'REVOKE ALL ON serving_deployments FROM "sovra_app";',
    "DROP TRIGGER IF EXISTS serving_deployments_lifecycle ON serving_deployments;",
    "DROP FUNCTION IF EXISTS serving_deployments_lifecycle();",
    "DROP INDEX uq_serving_deployments_live_health_endpoint;",
    "DROP INDEX uq_serving_deployments_live_endpoint;",
    "DROP INDEX uq_serving_deployments_live_key;",
    "DROP INDEX ix_serving_deployments_organization_id;",
    "DROP TABLE serving_deployments;",
    f"UPDATE alembic_version SET version_num='{PARENT}' WHERE alembic_version.version_num = '0055_serving_deployments';",
)


def cli_store_unreachable() -> None:
    """P2-F1 A1: with the database unreachable every `serving` command answers the typed BLOCKED
    JSON (`store_unavailable`, exit 3) through the REAL binding, never a driver traceback."""
    closed = free_port()  # nothing listens: the connection is refused
    fx = p1.Fixture()
    try:
        config = fx.base / "serving.json"
        config.write_text(json.dumps(SERVING))
        env = {
            "PATH": os.environ["PATH"],
            "SOVRA_DATABASE_URL": f"postgresql+psycopg://x:y@127.0.0.1:{closed}/z",
            "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
            "SOVRA_SERVING_PORT": str(free_port()),
            "SOVRA_SERVING_ENGINE_PORT": str(free_port()),
            "SOVRA_SERVING_HEALTH_PORT": str(free_port()),
            "SOVRA_SERVING_API_KEY_REF": p1.SECRET_REF,
            "SOVRA_SERVING_APPROVED_ROOTS": str(fx.root),
            "SOVRA_SERVING_RUN_DIR": str(Path(tempfile.mkdtemp(dir=fx.base))),
            "SOVRA_SERVING_MIN_VRAM_GB": "8",
            "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(fx.base),
        }
        scope = ["--organization-id", str(ORG), "--project-id", str(PROJECT)]
        target = ["--deployment-id", str(uuid.uuid4())]
        for command in (
            ["start", *scope, "--model-version-id", str(VERSION), "--deployment-key", "k",
             "--config", str(config)],
            ["status", *scope, *target],
            ["stop", *scope, *target],
            ["health", *scope, *target],
        ):  # fmt: skip
            done = subprocess.run(
                [sys.executable, "-m", "workers.deploy", "serving", *command],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
            answer = json.loads(lines[-1]) if lines else {}
            check(
                f"database unreachable: serving {command[0]} -> BLOCKED store_unavailable, exit 3, no traceback ({done.returncode} {answer} {done.stderr[-160:]!r})",
                done.returncode == cli.EXIT_BLOCKED
                and (answer.get("status"), answer.get("code")) == ("BLOCKED", "store_unavailable")
                and "Traceback" not in done.stderr,
            )
    finally:
        fx.close()


def rendered(action: str, revisions: str) -> list[str]:
    env = {**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost:5432/z"}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env=env,
    )
    check(f"alembic {action} --sql exits 0 ({result.stderr[-200:]})", result.returncode == 0)
    blocks = [" ".join(b.split()) for b in result.stdout.split("\n\n")]
    return [b for b in blocks if b and not b.startswith("--") and b not in ("BEGIN;", "COMMIT;")]


def migration_suite() -> None:
    parent = PARENT
    up = rendered("upgrade", f"{parent}:0055_serving_deployments")
    check(
        f"upgrade renders exactly the reviewed statements (got {len(up)})", tuple(up) == EXPECTED_UP
    )
    for want, got in zip(EXPECTED_UP, up, strict=False):
        if want != got:
            check(f"first differing statement: wanted {want[:160]!r} got {got[:160]!r}", False)
            break
    down = rendered("downgrade", f"0055_serving_deployments:{parent}")
    check(
        f"downgrade renders exactly the reviewed statements (got {len(down)})",
        tuple(down) == EXPECTED_DOWN,
    )
    flat = " ".join(up)
    check(
        "RLS is enabled and forced",
        "ENABLE ROW LEVEL SECURITY" in flat and "FORCE ROW LEVEL SECURITY" in flat,
    )
    check(
        "the policy is tenant-scoped, not allow-all",
        "USING (organization_id = NULLIF(current_setting("
        "'app.current_organization_id', true), '')::uuid)"
        in flat
        and "USING (true)" not in flat
        and "WITH CHECK (true)" not in flat,
    )
    check(
        "no DELETE / TRUNCATE / table-wide UPDATE grant",
        not re.search(r"GRANT [^;]*(DELETE|TRUNCATE|ALL)", flat)
        and "GRANT SELECT, INSERT ON serving_deployments" in flat
        and 'GRANT UPDATE (state, failure_code, updated_at, terminated_at) ON serving_deployments TO "sovra_app"'
        in flat,
    )
    check(
        "no DATA-EXPOSURE-REVIEWED escape marker",
        "DATA-EXPOSURE-REVIEWED"
        not in (ROOT / "apps/api/alembic/versions/0055_serving_deployments.py").read_text(),
    )


def main() -> None:
    migration_suite()
    store_suite()
    binding_suite()
    probe_suite()
    edge_suite()
    settings_suite()
    controller_suite()
    cli_suite()
    cli_store_unreachable()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
