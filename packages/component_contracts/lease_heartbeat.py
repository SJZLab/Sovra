"""FTF-0802 -- the signed worker heartbeat message (Sections 18-20, 65.2, 70.2, 77.5).

A heartbeat says: "worker W, holding lease L of job J at fencing epoch E, is alive, in state S; this
message is good until T". It is the one wire form both sides share (the training worker signs it,
the lease heartbeat store verifies it), so the two can never drift on what "signed" means. Pure and
stdlib-only, like `job_identity.py` next to it.

Signing. A beat is never signed with the server's identity key, only with a per-lease key derived
from it (`derive_lease_key`: HMAC-SHA256 of the server key over a fixed label plus the
organization, lease and fencing epoch), so a key leaked from one job signs nothing for another
lease, another epoch or another tenant. The message is HMAC-SHA256 over its canonical bytes under
that key.
`verify_heartbeat` re-derives the key from the server key and the message's own organization,
lease and epoch, compares in constant time, and only then trusts any field. Any change to any
field, a key of another lease or epoch, or a splice of two tokens fails as `bad_signature`.

What the message does NOT decide: whether the lease is still active, still at that epoch, still
this worker's, or already expired. The store decides all of that against the database (migration
`compute_lease_heartbeats`), with the database's clock; the message's own `valid_until` can only
shorten a beat's life, never lengthen a lease.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

__all__ = [
    "ERROR_CODES",
    "LAST_STATES",
    "MAX_TOKEN_CHARS",
    "MAX_VALIDITY_SECONDS",
    "PROVIDERS",
    "HeartbeatError",
    "LeaseHeartbeat",
    "derive_lease_key",
    "make_heartbeat",
    "sign_heartbeat",
    "verify_heartbeat",
]

LAST_STATES: Final = frozenset({"starting", "running", "checkpointing", "finishing", "failed"})
PROVIDERS: Final = frozenset({"local_nvidia", "byoc_kubernetes"})
# The longest well-formed token: every bounded field at its longest (128-character holder and
# worker, 2**63-1 epoch and seq, "byoc_kubernetes", "checkpointing", microsecond timestamps).
MAX_TOKEN_CHARS: Final = 990
MAX_VALIDITY_SECONDS: Final = 1800
MAX_INT64: Final = 2**63 - 1
MIN_KEY_BYTES: Final = 32
_LABEL: Final = b"sovra-lease-heartbeat-v1"
_TEXT: Final = re.compile(r"[\x21-\x7e]{1,128}")
_FIELDS: Final = frozenset(
    {
        "organization_id",
        "project_id",
        "job_id",
        "lease_id",
        "provider",
        "holder_ref",
        "fencing_epoch",
        "worker_id",
        "seq",
        "last_state",
        "sent_at",
        "valid_until",
    }
)

ERROR_CODES: Final = {
    "malformed_heartbeat": "the heartbeat is not a well-formed, bounded, signed message",
    "bad_signature": "the heartbeat's signature does not verify for its lease and epoch",
    "key_not_configured": "no usable server identity key is configured",
}


class HeartbeatError(Exception):
    """A refusal; its text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class LeaseHeartbeat:
    organization_id: uuid.UUID
    project_id: uuid.UUID
    job_id: uuid.UUID
    lease_id: uuid.UUID
    provider: str
    holder_ref: str
    fencing_epoch: int
    worker_id: str
    seq: int
    last_state: str
    sent_at: datetime
    valid_until: datetime


def _fail(code: str = "malformed_heartbeat") -> HeartbeatError:
    return HeartbeatError(code)


def _uuid(value: object) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    if type(value) is not str:
        raise _fail()
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise _fail() from None
    if str(parsed) != value:
        raise _fail()
    return parsed


def _int(value: object, low: int) -> int:
    if type(value) is not int or not low <= value <= MAX_INT64:
        raise _fail()
    return value


def _text(value: object) -> str:
    if type(value) is not str or not _TEXT.fullmatch(value):
        raise _fail()
    return value


def _aware(value: object) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            value = None  # refused just below, like any other non-datetime
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise _fail()
    return value.astimezone(UTC)


def make_heartbeat(
    *,
    organization_id: object,
    project_id: object,
    job_id: object,
    lease_id: object,
    provider: object,
    holder_ref: object,
    fencing_epoch: object,
    worker_id: object,
    seq: object,
    last_state: object,
    sent_at: object,
    valid_until: object,
) -> LeaseHeartbeat:
    """A validated message; every field is checked, nothing is defaulted."""
    if provider not in PROVIDERS or last_state not in LAST_STATES:
        raise _fail()
    sent, until = _aware(sent_at), _aware(valid_until)
    if not sent < until <= sent + timedelta(seconds=MAX_VALIDITY_SECONDS):
        raise _fail()
    return LeaseHeartbeat(
        organization_id=_uuid(organization_id),
        project_id=_uuid(project_id),
        job_id=_uuid(job_id),
        lease_id=_uuid(lease_id),
        provider=str(provider),
        holder_ref=_text(holder_ref),
        fencing_epoch=_int(fencing_epoch, 1),
        worker_id=_text(worker_id),
        seq=_int(seq, 1),
        last_state=str(last_state),
        sent_at=sent,
        valid_until=until,
    )


def _check_key(key: object) -> bytes:
    if type(key) is not bytes or len(key) < MIN_KEY_BYTES:
        raise _fail("key_not_configured")
    return key


def derive_lease_key(
    server_key: bytes, organization_id: uuid.UUID, lease_id: uuid.UUID, fencing_epoch: int
) -> bytes:
    """The per-lease signing key handed to the worker (never the server key itself)."""
    material = b"|".join(
        (
            _LABEL,
            str(_uuid(organization_id)).encode(),
            str(_uuid(lease_id)).encode(),
            str(_int(fencing_epoch, 1)).encode(),
        )
    )
    return hmac.new(_check_key(server_key), material, hashlib.sha256).digest()


def _canonical(beat: LeaseHeartbeat) -> bytes:
    fields = {
        "organization_id": str(beat.organization_id),
        "project_id": str(beat.project_id),
        "job_id": str(beat.job_id),
        "lease_id": str(beat.lease_id),
        "provider": beat.provider,
        "holder_ref": beat.holder_ref,
        "fencing_epoch": beat.fencing_epoch,
        "worker_id": beat.worker_id,
        "seq": beat.seq,
        "last_state": beat.last_state,
        "sent_at": beat.sent_at.isoformat(),
        "valid_until": beat.valid_until.isoformat(),
    }
    return json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()


def _b64(raw: bytes) -> str:
    # Unpadded: "=" only ever appears as trailing padding.
    return base64.urlsafe_b64encode(raw).decode("ascii").replace("=", "")


def _unb64(text: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise _fail()
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        raise _fail() from None


def sign_heartbeat(beat: LeaseHeartbeat, lease_key: bytes) -> str:
    """`<payload>.<mac>`, base64url; the key never travels in the token."""
    if type(beat) is not LeaseHeartbeat:
        raise _fail()
    payload = _canonical(beat)
    mac = hmac.new(_check_key(lease_key), payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(mac)}"


def verify_heartbeat(token: object, server_key: bytes) -> LeaseHeartbeat:
    """The verified message, or `HeartbeatError`. The MAC is checked before any field is used for
    anything but deriving the key it must verify under."""
    key = _check_key(server_key)
    if type(token) is not str or len(token) > MAX_TOKEN_CHARS or token.count(".") != 1:
        raise _fail()
    payload_b64, mac_b64 = token.split(".")
    payload, mac = _unb64(payload_b64), _unb64(mac_b64)
    try:
        fields = json.loads(payload)
    except ValueError:
        raise _fail() from None
    if type(fields) is not dict or set(fields) != _FIELDS:
        raise _fail()
    lease_key = derive_lease_key(
        key,
        _uuid(fields["organization_id"]),
        _uuid(fields["lease_id"]),
        _int(fields["fencing_epoch"], 1),
    )
    expected = hmac.new(lease_key, payload, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected):
        raise _fail("bad_signature")
    beat = make_heartbeat(**fields)
    if _canonical(beat) != payload:
        # Only the one canonical encoding is accepted (no reordered or re-spaced twin).
        raise _fail()
    return beat
