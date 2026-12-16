"""Binds the worker heartbeat's ports to the durable tenant-scoped heartbeat store (FTF-0802;
`app.compute.lease_heartbeat_store`, migration `compute_lease_heartbeats`).

One `SqlHeartbeatStore` serves one organization: every call opens its own
`tenant_scoped_session_for` unit of work as the restricted `sovra_app` role (the same path the
lease store uses, FTF-0803-P2), so row-level security decides what a lease id can see. A store
refusal becomes `HeartbeatRefused` with the same code; anything else (a database fault) propagates
untouched and is a missed beat to the caller, never an accepted one.

Importing this module needs `apps/api` on `sys.path`; `workers.training.__main__` adds it for the
heartbeat and reap commands only.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence

from packages.security.boundary_database import create_platform_engine
from sqlalchemy.orm import Session, sessionmaker

from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
from app.compute.device_lease_store import DeviceLeaseActor
from app.compute.lease_heartbeat_store import (
    AcceptedHeartbeat,
    ExpiredLease,
    HeartbeatSettings,
    LeaseFacts,
    LeaseHeartbeatError,
    claim_reap,
    expired_leases,
    lease_binding,
    lease_facts,
    lease_reap_due,
    record_heartbeat,
    unbeaten_leases,
)
from app.compute.lease_trainer_store import LeaseTrainerError, record_trainer, trainers_for
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.training.run_metrics_store import (
    EvalMetric,
    MemoryMetric,
    RunMetricsError,
    TrainMetric,
    record_run_metrics,
)
from workers.training.process_identity import TrainerIdentity
from workers.training.worker_heartbeat import HeartbeatRefused

__all__ = [
    "DATABASE_URL_ENV",
    "STORE_CONNECT_ARGS",
    "WORKER_ACTOR_ID",
    "SqlHeartbeatStore",
    "SqlTrainerFacts",
]

DATABASE_URL_ENV = "SOVRA_DATABASE_URL"
WORKER_ACTOR_ID = "training-worker"
# FTF-0802-F1 (A4): a beat must not hang on the database. Connecting and every statement are
# bounded (5 s, never above the shortest allowed interval); the supervisor's deadline-bounded
# beat thread is the second, independent bound.
STORE_TIMEOUT_SECONDS = 5
STORE_CONNECT_ARGS: dict[str, object] = {
    "connect_timeout": STORE_TIMEOUT_SECONDS,
    "options": f"-c statement_timeout={STORE_TIMEOUT_SECONDS * 1000}",
}


class SqlHeartbeatStore:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        organization_id: uuid.UUID,
        *,
        settings: HeartbeatSettings,
        server_key: bytes | None,
        request_id: str,
    ) -> None:
        self._session_factory = session_factory
        self._context = TenantContext(organization_id=organization_id)
        self.settings = settings
        self._server_key = server_key
        self._actor = DeviceLeaseActor(
            actor_type="worker", actor_id=WORKER_ACTOR_ID, request_id=request_id
        )

    @classmethod
    def from_environment(
        cls,
        env: Mapping[str, str],
        organization_id: uuid.UUID,
        *,
        server_key: bytes | None,
        request_id: str,
    ) -> SqlHeartbeatStore:
        url = env.get(DATABASE_URL_ENV, "")
        if not url:
            raise ValueError(f"{DATABASE_URL_ENV} is not set")
        try:
            settings = HeartbeatSettings.from_environment(env)
        except LeaseHeartbeatError as refused:
            raise ValueError(refused.code) from None
        engine = create_platform_engine(url, connect_args=STORE_CONNECT_ARGS)
        install_tenant_pool_reset_guard(engine)
        return cls(
            sessionmaker(bind=engine),
            organization_id,
            settings=settings,
            server_key=server_key,
            request_id=request_id,
        )

    def _run(self, work: Callable[[Session], object]) -> object:
        try:
            with tenant_scoped_session_for(self._session_factory, self._context) as session:
                return work(session)
        except (LeaseHeartbeatError, RunMetricsError) as refused:
            raise HeartbeatRefused(refused.code) from None

    def beat(self, token: str) -> AcceptedHeartbeat:
        if self._server_key is None:
            raise HeartbeatRefused("key_not_configured")
        key = self._server_key
        accepted = self._run(
            lambda s: record_heartbeat(
                s, self._context, token, server_key=key, settings=self.settings, actor=self._actor
            )
        )
        assert isinstance(accepted, AcceptedHeartbeat)
        return accepted

    def lease(self, lease_id: uuid.UUID) -> LeaseFacts:
        facts = self._run(lambda s: lease_facts(s, self._context, lease_id))
        assert isinstance(facts, LeaseFacts)
        return facts

    def binding(self, lease_id: uuid.UUID) -> tuple[str, str, str] | None:
        """The project, job and worker the lease's first beat bound it to (read only), or None."""
        found = self._run(lambda s: lease_binding(s, self._context, lease_id))
        assert found is None or isinstance(found, tuple)
        return found

    def recorder(
        self, lease_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int
    ) -> Callable[[TrainerIdentity], None]:
        """The supervisor's `record_trainer` for a lease `training-job run` beats through this
        store (FTF-R003-P5b: the command's store had none, so a real launch could not record its
        trainer): `SqlTrainerFacts.recorder`, in this store's organization and sessions."""
        facts = SqlTrainerFacts(
            self._session_factory,
            self._context.organization_id,
            settings=self.settings,
            request_id=self._actor.request_id,
        )
        return facts.recorder(lease_id, holder_ref=holder_ref, fencing_epoch=fencing_epoch)

    def record_run_metrics(
        self,
        lease_id: uuid.UUID,
        *,
        project_id: uuid.UUID,
        job_id: uuid.UUID,
        holder_ref: str,
        fencing_epoch: int,
        publication_generation: int,
        attempt_id: uuid.UUID,
        train: Sequence[tuple[int, float, float, float, float, int]],
        evals: Sequence[tuple[int, float]],
        memory: Sequence[tuple[int, int]],
        end_step: int | None = None,
    ) -> int:
        """FTF-0711-P1: one completed run's numbers for one publication generation, written as
        `sovra_app` under the lease the run held (`app.training.run_metrics_store`). `train` is
        (step, epoch, loss, learning_rate, grad_norm, trainable_tokens), `evals` (step,
        eval_loss), `memory` (device_index, peak_memory_bytes). A refusal raises
        `HeartbeatRefused` with the store's code; nothing is written."""
        written = self._run(
            lambda s: record_run_metrics(
                s,
                self._context,
                project_id=project_id,
                job_id=job_id,
                lease_id=lease_id,
                holder_ref=holder_ref,
                fencing_epoch=fencing_epoch,
                publication_generation=publication_generation,
                attempt_id=attempt_id,
                end_step=end_step,
                train=[TrainMetric(*point) for point in train],
                evals=[EvalMetric(*point) for point in evals],
                memory=[MemoryMetric(*point) for point in memory],
                actor=self._actor,
            )
        )
        assert isinstance(written, int)
        return written

    def expired(self, provider: str) -> list[ExpiredLease]:
        found = self._run(lambda s: expired_leases(s, self._context, provider=provider))
        assert isinstance(found, list)
        return found

    def unbeaten(self, provider: str) -> list[str]:
        found = self._run(
            lambda s: unbeaten_leases(s, self._context, provider=provider, settings=self.settings)
        )
        assert isinstance(found, list)
        return found

    def claim(self, lease_id: uuid.UUID, provider: str) -> ExpiredLease:
        claimed = self._run(
            lambda s: claim_reap(s, self._context, lease_id, provider=provider, actor=self._actor)
        )
        assert isinstance(claimed, ExpiredLease)
        return claimed


class SqlTrainerFacts:
    """FTF-0802-F1: the local terminate's `TerminationFacts` and the supervisor's trainer record,
    for one organization (each call its own tenant-scoped unit of work as `sovra_app`)."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        organization_id: uuid.UUID,
        *,
        settings: HeartbeatSettings,
        request_id: str,
    ) -> None:
        self._session_factory = session_factory
        self._context = TenantContext(organization_id=organization_id)
        self._settings = settings
        self._actor = DeviceLeaseActor(
            actor_type="worker", actor_id=WORKER_ACTOR_ID, request_id=request_id
        )

    @classmethod
    def from_environment(
        cls, env: Mapping[str, str], organization_id: uuid.UUID, *, request_id: str
    ) -> SqlTrainerFacts:
        url = env.get(DATABASE_URL_ENV, "")
        if not url:
            raise ValueError(f"{DATABASE_URL_ENV} is not set")
        try:
            settings = HeartbeatSettings.from_environment(env)
        except LeaseHeartbeatError as refused:
            raise ValueError(refused.code) from None
        engine = create_platform_engine(url, connect_args=STORE_CONNECT_ARGS)
        install_tenant_pool_reset_guard(engine)
        return cls(
            sessionmaker(bind=engine), organization_id, settings=settings, request_id=request_id
        )

    def trainers(self, lease_id: uuid.UUID) -> list[TrainerIdentity]:
        with tenant_scoped_session_for(self._session_factory, self._context) as session:
            found = trainers_for(session, self._context, lease_id)
        return [
            TrainerIdentity(
                host_id=t.host_id,
                boot_id=t.boot_id,
                pgid=t.pgid,
                leader_pid=t.leader_pid,
                leader_start_ticks=t.leader_start_ticks,
            )
            for t in found
        ]

    def reap_due(self, lease_id: uuid.UUID) -> bool:
        with tenant_scoped_session_for(self._session_factory, self._context) as session:
            return lease_reap_due(session, self._context, lease_id, settings=self._settings)

    def recorder(
        self, lease_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int
    ) -> Callable[[TrainerIdentity], None]:
        """The supervisor's `record_trainer` for one lease: a refusal raises (no trainer starts)."""

        def record(identity: TrainerIdentity) -> None:
            try:
                with tenant_scoped_session_for(self._session_factory, self._context) as session:
                    record_trainer(
                        session,
                        self._context,
                        lease_id,
                        holder_ref=holder_ref,
                        fencing_epoch=fencing_epoch,
                        identity=identity,
                        actor=self._actor,
                    )
            except LeaseTrainerError as refused:
                raise HeartbeatRefused(refused.code) from None

        return record
