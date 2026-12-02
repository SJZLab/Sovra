"""Binds the orphan sweep's local-lease claims to the durable heartbeat table (FTF-0809-P2;
`app.compute.unbeaten_claim_store`, migration 0057).

`SqlUnbeatenClaims` is FTF-0802's `SqlHeartbeatStore` (the same organization, unit of work,
`sovra_app` role and server heartbeat settings) plus the two calls the sweep needs: claim one
never-beaten lease, and list the claimed ones still active. A store refusal becomes
`HeartbeatRefused` with the same code; anything else propagates as itself.
"""

from __future__ import annotations

import uuid

from app.compute.unbeaten_claim_store import (
    ClaimedLease,
    UnbeatenClaimError,
    claim_unbeaten,
    claimed_unbeaten,
)
from workers.training.heartbeat_binding import SqlHeartbeatStore
from workers.training.worker_heartbeat import HeartbeatRefused

__all__ = ["SqlUnbeatenClaims"]


class SqlUnbeatenClaims(SqlHeartbeatStore):
    def claim_unbeaten(self, lease_id: uuid.UUID, provider: str) -> ClaimedLease:
        try:
            claimed = self._run(
                lambda s: claim_unbeaten(
                    s,
                    self._context,
                    lease_id,
                    provider=provider,
                    settings=self.settings,
                    actor=self._actor,
                )
            )
        except UnbeatenClaimError as refused:
            raise HeartbeatRefused(refused.code) from None
        assert isinstance(claimed, ClaimedLease)
        return claimed

    def claimed_unbeaten(self, provider: str) -> list[ClaimedLease]:
        try:
            found = self._run(lambda s: claimed_unbeaten(s, self._context, provider=provider))
        except UnbeatenClaimError as refused:
            raise HeartbeatRefused(refused.code) from None
        assert isinstance(found, list)
        return found
