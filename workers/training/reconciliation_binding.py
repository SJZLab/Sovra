"""Binds FTF-0808's `ReconciliationStore` port to the durable tenant-scoped store (FTF-0808-P2;
`app.compute.reconciliation_store`, migration 0054).

One `SqlReconciliationStore` serves one organization and one activity run. Every call opens its
own `tenant_scoped_session_for` unit of work, so row-level security decides what a key can see:
an unknown key and another organization's key both read `None`.

Fenced writes. The port's `write(record)` carries no generation, so the store remembers, per key,
the generation it last read or wrote. The first write of a key it saw absent is an INSERT
(generation 1); every later write is an UPDATE of exactly that generation to the next one. A
concurrent run that changed the record in between leaves this one's UPDATE matching nothing, and
the write raises: `terminate_and_verify` then never reports a state it could not store (the
write-ahead intent becomes `REFUSED reconciliation_store_unavailable`, nothing is terminated; a
final write becomes `reconciliation_record_unwritten`). A write for a key this store never read is
refused the same way: the activity always reads before it writes.

The port is async; each call runs its blocking database work in a worker thread. A database fault
propagates (the activity turns it into the stable codes above). The worker connects as the
restricted `sovra_app` role (`SOVRA_DATABASE_URL`), never the migration owner.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Callable, Mapping

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
from app.compute.reconciliation_store import (
    ComputeReconciliationRecord,
    ReconciliationActor,
    ReconciliationRecordError,
    RecordValues,
    insert_record,
    read_record,
    update_record,
)
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from workers.training.verified_termination import ReconciliationRecord

__all__ = [
    "DATABASE_URL_ENV",
    "WORKER_ACTOR_ID",
    "ScopeMismatchError",
    "SqlReconciliationStore",
    "StaleRecordError",
    "scope_digest",
]

DATABASE_URL_ENV = "SOVRA_DATABASE_URL"
WORKER_ACTOR_ID = "training-worker"


class StaleRecordError(RuntimeError):
    """This store's view of the record is not the stored one; the text is a stable code."""


class ScopeMismatchError(RuntimeError):
    """The stored record belongs to another scope (provider, cluster context or namespace) than
    this run's; the text is the stable code `reconciliation_scope_mismatch`."""

    def __init__(self) -> None:
        super().__init__("reconciliation_scope_mismatch")


def scope_digest(provider: str, *parts: str) -> str:
    """Where a resource lives, as a content-free digest: the provider, then (BYOC) the cluster
    context and namespace. Newline-joined; no part may contain a newline."""
    if any("\n" in part for part in (provider, *parts)):
        raise ValueError("a scope part cannot contain a newline")
    return hashlib.sha256("\n".join((provider, *parts)).encode("utf-8")).hexdigest()


def _record(row: ComputeReconciliationRecord) -> ReconciliationRecord:
    return ReconciliationRecord(
        key=row.record_key,
        organization_id=str(row.organization_id),
        project_id=row.project_id,
        job_id=row.job_id,
        lease_id=row.lease_id,
        provider=row.provider,
        state=row.state,
        attempts=row.attempts,
        last_code=row.last_code,
        pending_charges_open=row.pending_charges_open,
        request_id=row.request_id,
    )


class SqlReconciliationStore:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        organization_id: uuid.UUID,
        *,
        scope: str,
        request_id: str,
    ) -> None:
        if not isinstance(organization_id, uuid.UUID):
            raise TypeError("organization_id must be a UUID")
        self._scope = scope
        self._session_factory = session_factory
        self._context = TenantContext(organization_id=organization_id)
        self._actor = ReconciliationActor(
            actor_type="worker", actor_id=WORKER_ACTOR_ID, request_id=request_id
        )
        # key -> the generation this store last saw (0: read and found absent).
        self._seen: dict[str, int] = {}

    @classmethod
    def from_environment(
        cls,
        env: Mapping[str, str],
        organization_id: uuid.UUID,
        *,
        scope: str,
        request_id: str,
    ) -> SqlReconciliationStore:
        url = env.get(DATABASE_URL_ENV, "")
        if not url:
            raise ValueError(f"{DATABASE_URL_ENV} is not set")
        engine = create_engine(url)
        install_tenant_pool_reset_guard(engine)
        return cls(sessionmaker(bind=engine), organization_id, scope=scope, request_id=request_id)

    async def read(self, key: str) -> ReconciliationRecord | None:
        return await asyncio.to_thread(self._read, key)

    async def write(self, record: ReconciliationRecord) -> None:
        await asyncio.to_thread(self._write, record)

    def _read(self, key: str) -> ReconciliationRecord | None:
        with tenant_scoped_session_for(self._session_factory, self._context) as session:
            row = read_record(session, self._context, key)
            if row is None:
                self._seen[key] = 0
                return None
            if (row.scope_digest,) != (self._scope,):
                raise ScopeMismatchError()
            self._seen[key] = row.generation
            return _record(row)

    def _write(self, record: ReconciliationRecord) -> None:
        if not isinstance(record, ReconciliationRecord):
            raise TypeError("a ReconciliationRecord is required")
        if record.organization_id != str(self._context.organization_id):
            raise ReconciliationRecordError("invalid_request")
        seen = self._seen.get(record.key)
        if seen is None:
            raise StaleRecordError("record_not_read")
        values = RecordValues(
            record_key=record.key,
            project_id=record.project_id,
            job_id=record.job_id,
            lease_id=record.lease_id,
            provider=record.provider,
            scope_digest=self._scope,
            state=record.state,
            attempts=record.attempts,
            last_code=record.last_code,
            pending_charges_open=record.pending_charges_open,
            request_id=record.request_id,
        )
        with tenant_scoped_session_for(self._session_factory, self._context) as session:
            if seen == 0:
                row = insert_record(session, self._context, self._actor, values)
            else:
                row = update_record(
                    session, self._context, self._actor, values, expected_generation=seen
                )
            generation = row.generation
        self._seen[record.key] = generation
