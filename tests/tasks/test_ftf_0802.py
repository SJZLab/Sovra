# ruff: noqa: E501
"""FTF-0802 task proof: the worker heartbeat (no database, no network, no GPU).

Parts (each check is bound to the criterion it proves):
K  the signed message (`packages.component_contracts.lease_heartbeat`): every field bounded, the
   per-lease key, sign / verify, tamper / splice / other key / other epoch refused, only the one
   canonical encoding accepted, the token length bound;
G  the server's interval and expiry settings (`app.compute.lease_heartbeat_store.HeartbeatSettings`);
S  the store (`app.compute.lease_heartbeat_store`) over a recording session: each statement pinned
   as compiled PostgreSQL, every refusal and its precedence, the insert race, the trigger's codes,
   the reap claim, the audit rows;
B  the worker's SQL binding (`workers.training.heartbeat_binding`);
W  the worker (`workers.training.worker_heartbeat`): beats, fencing, misses, the unconfirmed
   deadline, the BYOC state map, the reaper;
C  the CLI verbs (`workers.training.__main__`: `device-lease heartbeat|reap-expired`,
   `byoc-kubernetes heartbeat|reap-expired`) with injected doubles;
M  the migration text (offline);
F  fault-injected copies of the modules turn the suite RED.

Simulated GPU per CLAUDE.md "GPU evidence until release": no part touches a GPU; the device
leases here are rows, not devices.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from packages.component_contracts import lease_heartbeat as codec  # noqa: E402
from sqlalchemy.dialects import postgresql  # noqa: E402
from sqlalchemy.exc import DBAPIError, IntegrityError  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training import heartbeat_binding as binding_mod  # noqa: E402
from workers.training import verified_termination as vt  # noqa: E402
from workers.training import worker_heartbeat as wh  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sup  # noqa: E402
from workers.training.byoc_kubernetes_provider import KubernetesJobStatus  # noqa: E402

from app.compute import lease_heartbeat_store as store  # noqa: E402
from app.compute.device_lease_store import DeviceLeaseActor  # noqa: E402

CID = "FTF-0802"
MIGRATION = ROOT / "apps/api/alembic/versions/0056_compute_lease_heartbeats.py"
MODULE_CODEC = ROOT / "packages/component_contracts/lease_heartbeat.py"
MODULE_STORE = ROOT / "apps/api/app/compute/lease_heartbeat_store.py"
MODULE_WORKER = ROOT / "workers/training/worker_heartbeat.py"
FAILURES: list[str] = []
CHECKS = [0]

KEY = bytes(range(32))
OTHER_KEY = bytes(range(1, 33))
ORG = uuid.UUID("a1111111-1111-4111-8111-11111111111a")
ORG_B = uuid.UUID("b2222222-2222-4222-8222-22222222222b")
PROJECT = uuid.UUID("c3333333-3333-4333-8333-33333333333c")
JOB = uuid.UUID("d4444444-4444-4444-8444-44444444444d")
LEASE = uuid.UUID("e5555555-5555-4555-8555-55555555555e")
KUBE = "f6666666-6666-4666-8666-66666666666f"
T0 = datetime(2026, 12, 2, 10, 0, 0, 123456, tzinfo=UTC)
NOW = T0 + timedelta(seconds=1)
ACTOR = DeviceLeaseActor(actor_type="worker", actor_id="training-worker", request_id="req-0802")


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if condition is not True:
        FAILURES.append(f"FAIL [{CID}-{tag}] {description}")


def code_of(fn: Any) -> str | None:
    """The stable code of whichever typed refusal `fn` raises, or None."""
    try:
        fn()
    except (codec.HeartbeatError, store.LeaseHeartbeatError, wh.HeartbeatRefused) as exc:
        return exc.code
    except wh.LeaseLost as exc:
        return "LOST:" + exc.code
    return None


# ---------------------------------------------------------------------------------------------
# K: the signed message
# ---------------------------------------------------------------------------------------------


def fields(**over: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "organization_id": str(ORG),
        "project_id": str(PROJECT),
        "job_id": str(JOB),
        "lease_id": str(LEASE),
        "provider": "local_nvidia",
        "holder_ref": "holder-1",
        "fencing_epoch": 7,
        "worker_id": "worker-1",
        "seq": 100,
        "last_state": "running",
        "sent_at": T0,
        "valid_until": T0 + timedelta(seconds=90),
    }
    values.update(over)
    return values


def beat(m: Any = codec, **over: Any) -> Any:
    return m.make_heartbeat(**fields(**over))


def lease_key(
    m: Any = codec, org: uuid.UUID = ORG, lease: uuid.UUID = LEASE, epoch: int = 7, key: bytes = KEY
) -> bytes:
    return m.derive_lease_key(key, org, lease, epoch)


def token(m: Any = codec, key: bytes = KEY, **over: Any) -> str:
    b = beat(m, **over)
    return m.sign_heartbeat(
        b, m.derive_lease_key(key, b.organization_id, b.lease_id, b.fencing_epoch)
    )


def raw_token(
    payload: bytes, key: bytes, org: str = str(ORG), lease: str = str(LEASE), epoch: int = 7
) -> str:
    lk = codec.derive_lease_key(key, uuid.UUID(org), uuid.UUID(lease), epoch)
    mac = hmac.new(lk, payload, hashlib.sha256).digest()
    enc = lambda raw: base64.urlsafe_b64encode(raw).decode().replace("=", "")  # noqa: E731
    return f"{enc(payload)}.{enc(mac)}"


def part_k(m: Any = codec) -> None:
    b = beat(m)
    check(
        "K1",
        "a valid message keeps every field exactly",
        (b.organization_id, b.project_id, b.job_id, b.lease_id) == (ORG, PROJECT, JOB, LEASE)
        and (b.provider, b.holder_ref, b.fencing_epoch, b.worker_id, b.seq, b.last_state)
        == ("local_nvidia", "holder-1", 7, "worker-1", 100, "running")
        and (b.sent_at, b.valid_until) == (T0, T0 + timedelta(seconds=90))
        and b.sent_at.tzinfo is UTC,
    )
    check(
        "K1",
        "UUID objects are accepted as they are",
        beat(m, organization_id=ORG).organization_id == ORG,
    )
    plus3 = timezone(timedelta(hours=3))
    shifted = beat(
        m, sent_at=T0.astimezone(plus3), valid_until=(T0 + timedelta(seconds=90)).astimezone(plus3)
    )
    check(
        "K1",
        "times are normalized to UTC (same instant)",
        shifted.sent_at == T0
        and shifted.sent_at.tzinfo is UTC
        and shifted.valid_until.tzinfo is UTC,
    )
    iso = beat(m, sent_at=T0.isoformat(), valid_until=(T0 + timedelta(seconds=90)).isoformat())
    check("K1", "ISO strings are parsed", iso.sent_at == T0)
    check(
        "K1",
        "the other provider, every state and the epoch / seq bounds are accepted",
        all(
            beat(m, provider="byoc_kubernetes", last_state=s).last_state == s
            for s in sorted(m.LAST_STATES)
        )
        and beat(m, fencing_epoch=1, seq=1).seq == 1
        and beat(m, fencing_epoch=2**63 - 1, seq=2**63 - 1).fencing_epoch == 2**63 - 1,
    )
    check(
        "K1",
        "a 128-character holder and worker are accepted",
        beat(m, holder_ref="h" * 128, worker_id="w" * 128).holder_ref == "h" * 128,
    )
    check(
        "K1",
        "the sets are exactly the closed ones",
        m.LAST_STATES == frozenset({"starting", "running", "checkpointing", "finishing", "failed"})
        and m.PROVIDERS == frozenset({"local_nvidia", "byoc_kubernetes"})
        and m.MAX_VALIDITY_SECONDS == 1800,
    )
    bad: list[tuple[str, dict[str, Any]]] = [
        ("an upper-case UUID", {"organization_id": str(ORG).upper()}),
        ("a UUID without dashes", {"lease_id": LEASE.hex}),
        ("a non-UUID", {"job_id": "job-1"}),
        ("an int id", {"project_id": 5}),
        ("an unknown provider", {"provider": "aws"}),
        ("an upper-case provider", {"provider": "LOCAL_NVIDIA"}),
        ("a padded provider", {"provider": " local_nvidia"}),
        ("an unknown state", {"last_state": "done"}),
        ("a capitalized state", {"last_state": "Running"}),
        ("an empty holder", {"holder_ref": ""}),
        ("a 129-character holder", {"holder_ref": "h" * 129}),
        ("a holder with a space", {"holder_ref": "a b"}),
        ("a non-string holder", {"holder_ref": 5}),
        ("a 129-character worker", {"worker_id": "w" * 129}),
        ("epoch 0", {"fencing_epoch": 0}),
        ("a negative epoch", {"fencing_epoch": -1}),
        ("a bool epoch", {"fencing_epoch": True}),
        ("an epoch past int64", {"fencing_epoch": 2**63}),
        ("a string epoch", {"fencing_epoch": "7"}),
        ("seq 0", {"seq": 0}),
        ("a seq past int64", {"seq": 2**63}),
        ("a float seq", {"seq": 1.0}),
        ("a naive sent_at", {"sent_at": T0.replace(tzinfo=None)}),
        ("an unparsable sent_at", {"sent_at": "yesterday"}),
        ("a numeric sent_at", {"sent_at": 5}),
        ("valid_until equal to sent_at", {"valid_until": T0}),
        ("valid_until before sent_at", {"valid_until": T0 - timedelta(seconds=1)}),
        (
            "valid_until past the maximum validity",
            {"valid_until": T0 + timedelta(seconds=1800, microseconds=1)},
        ),
    ]
    for name, over in bad:
        check(
            "K1",
            f"{name} is malformed_heartbeat",
            code_of(lambda over=over: beat(m, **over)) == "malformed_heartbeat",
        )
    check(
        "K1",
        "valid_until one microsecond after sent_at and exactly at the maximum are accepted",
        beat(m, valid_until=T0 + timedelta(microseconds=1)).valid_until
        == T0 + timedelta(microseconds=1)
        and beat(m, valid_until=T0 + timedelta(seconds=1800)).seq == 100,
    )

    # the per-lease key
    k = lease_key(m)
    material = b"|".join(
        (b"sovra-lease-heartbeat-v1", str(ORG).encode(), str(LEASE).encode(), b"7")
    )
    check(
        "K2",
        "the lease key is HMAC-SHA256 of the server key over the label, organization, lease and epoch",
        k == hmac.new(KEY, material, hashlib.sha256).digest(),
    )
    check(
        "K2",
        "it differs per organization, lease, epoch and server key",
        len(
            {
                k,
                lease_key(m, org=ORG_B),
                lease_key(m, lease=JOB),
                lease_key(m, epoch=8),
                lease_key(m, key=OTHER_KEY),
            }
        )
        == 5,
    )
    check(
        "K2",
        "a 31-byte or text server key is key_not_configured, a 32-byte one works",
        code_of(lambda: m.derive_lease_key(KEY[:31], ORG, LEASE, 7)) == "key_not_configured"
        and code_of(lambda: m.derive_lease_key("k" * 40, ORG, LEASE, 7)) == "key_not_configured"
        and len(m.derive_lease_key(KEY, ORG, LEASE, 7)) == 32,
    )
    check(
        "K2",
        "an epoch of 0 or a non-canonical id cannot derive a key",
        code_of(lambda: m.derive_lease_key(KEY, ORG, LEASE, 0)) == "malformed_heartbeat"
        and code_of(lambda: m.derive_lease_key(KEY, str(ORG).upper(), LEASE, 7))
        == "malformed_heartbeat",
    )

    # sign / verify
    t = m.sign_heartbeat(b, k)
    payload_b64, mac_b64 = t.split(".")
    check(
        "K3",
        "the token is two unpadded base64url parts",
        t.count(".") == 1
        and "=" not in t
        and set(t) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_."),
    )
    canonical = json.dumps(
        {
            "fencing_epoch": 7,
            "holder_ref": "holder-1",
            "job_id": str(JOB),
            "last_state": "running",
            "lease_id": str(LEASE),
            "organization_id": str(ORG),
            "project_id": str(PROJECT),
            "provider": "local_nvidia",
            "sent_at": T0.isoformat(),
            "seq": 100,
            "valid_until": (T0 + timedelta(seconds=90)).isoformat(),
            "worker_id": "worker-1",
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    check(
        "K3",
        "the payload is the canonical JSON and the MAC is over it under the lease key",
        base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)) == canonical
        and base64.urlsafe_b64decode(mac_b64 + "=" * (-len(mac_b64) % 4))
        == hmac.new(k, canonical, hashlib.sha256).digest(),
    )
    check("K3", "verify returns the same message", m.verify_heartbeat(t, KEY) == b)
    check(
        "K3",
        "a token under another server key is bad_signature",
        code_of(lambda: m.verify_heartbeat(m.sign_heartbeat(b, lease_key(m, key=OTHER_KEY)), KEY))
        == "bad_signature",
    )
    check(
        "K3",
        "a token signed with the key of another epoch is bad_signature",
        code_of(lambda: m.verify_heartbeat(m.sign_heartbeat(b, lease_key(m, epoch=8)), KEY))
        == "bad_signature",
    )
    check(
        "K3",
        "a token signed with the server key itself is bad_signature",
        code_of(lambda: m.verify_heartbeat(m.sign_heartbeat(b, KEY), KEY)) == "bad_signature",
    )
    for name, value in (
        ("organization_id", str(ORG_B)),
        ("lease_id", str(JOB)),
        ("fencing_epoch", 8),
        ("seq", 101),
        ("worker_id", "worker-2"),
        ("holder_ref", "holder-2"),
        ("last_state", "failed"),
        ("provider", "byoc_kubernetes"),
        ("valid_until", (T0 + timedelta(seconds=91)).isoformat()),
        ("job_id", str(LEASE)),
        ("project_id", str(JOB)),
        ("sent_at", (T0 - timedelta(seconds=1)).isoformat()),
    ):
        doc = json.loads(canonical)
        doc[name] = value
        forged_payload = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
        forged = base64.urlsafe_b64encode(forged_payload).decode().replace("=", "") + "." + mac_b64
        check(
            "K3",
            f"a token with a changed {name} is bad_signature",
            code_of(lambda forged=forged: m.verify_heartbeat(forged, KEY)) == "bad_signature",
        )
    other = m.sign_heartbeat(beat(m, seq=101), k)
    check(
        "K3",
        "a splice of two tokens is bad_signature",
        code_of(lambda: m.verify_heartbeat(payload_b64 + "." + other.split(".")[1], KEY))
        == "bad_signature",
    )
    spaced = json.dumps(json.loads(canonical), sort_keys=True).encode()
    check(
        "K3",
        "a correctly signed but non-canonical encoding is malformed_heartbeat",
        code_of(lambda: m.verify_heartbeat(raw_token(spaced, KEY), KEY)) == "malformed_heartbeat",
    )
    check(
        "K3",
        "the canonical encoding signed directly verifies (control)",
        m.verify_heartbeat(raw_token(canonical, KEY), KEY) == b and spaced != canonical,
    )
    extra = json.loads(canonical)
    extra["x"] = 1
    missing = json.loads(canonical)
    del missing["seq"]
    for name, payload in (
        ("not JSON", b"{nope"),
        ("a JSON list", b"[]"),
        ("an extra field", json.dumps(extra, sort_keys=True, separators=(",", ":")).encode()),
        ("a missing field", json.dumps(missing, sort_keys=True, separators=(",", ":")).encode()),
    ):
        check(
            "K3",
            f"a signed payload that is {name} is malformed_heartbeat",
            code_of(lambda payload=payload: m.verify_heartbeat(raw_token(payload, KEY), KEY))
            == "malformed_heartbeat",
        )
    bad_epoch = json.loads(canonical)
    bad_epoch["fencing_epoch"] = 0
    check(
        "K3",
        "a payload whose epoch cannot derive a key is malformed_heartbeat",
        code_of(
            lambda: m.verify_heartbeat(
                raw_token(
                    json.dumps(bad_epoch, sort_keys=True, separators=(",", ":")).encode(),
                    KEY,
                    epoch=1,
                ),
                KEY,
            )
        )
        == "malformed_heartbeat",
    )
    for name, value in (
        ("not a string", 5),
        ("no dot", payload_b64 + mac_b64),
        ("two dots", t + ".x"),
        ("non-base64 characters", payload_b64 + "!." + mac_b64),
        ("an impossible base64 length", "A." + mac_b64),
        ("empty parts", "."),
    ):
        check(
            "K3",
            f"a token that is {name} is malformed_heartbeat",
            code_of(lambda value=value: m.verify_heartbeat(value, KEY)) == "malformed_heartbeat",
        )
    check(
        "K3",
        "a short server key cannot verify",
        code_of(lambda: m.verify_heartbeat(t, KEY[:16])) == "key_not_configured",
    )
    check(
        "K3",
        "only a LeaseHeartbeat is signed; a short lease key is refused",
        code_of(lambda: m.sign_heartbeat(SimpleNamespace(**fields()), k)) == "malformed_heartbeat"
        and code_of(lambda: m.sign_heartbeat(b, k[:31])) == "key_not_configured",
    )
    far = datetime(9999, 12, 30, 23, 59, 59, 999999, tzinfo=UTC) - timedelta(seconds=1800)
    longest = m.make_heartbeat(
        **fields(
            provider="byoc_kubernetes",
            holder_ref="h" * 128,
            worker_id="w" * 128,
            fencing_epoch=2**63 - 1,
            seq=2**63 - 1,
            last_state="checkpointing",
            sent_at=far,
            valid_until=far + timedelta(seconds=1800),
        )
    )
    lt = m.sign_heartbeat(longest, m.derive_lease_key(KEY, ORG, LEASE, 2**63 - 1))
    check(
        "K4",
        f"the longest well-formed token ({len(lt)} chars) is exactly the bound and verifies",
        len(lt) == m.MAX_TOKEN_CHARS == 990 and m.verify_heartbeat(lt, KEY) == longest,
    )
    check(
        "K4",
        "one character more is malformed_heartbeat",
        code_of(lambda: m.verify_heartbeat(lt + "A", KEY)) == "malformed_heartbeat",
    )
    check(
        "K4",
        "the error codes are the closed set",
        set(m.ERROR_CODES) == {"malformed_heartbeat", "bad_signature", "key_not_configured"}
        and str(m.HeartbeatError("bad_signature")) == "bad_signature",
    )


# ---------------------------------------------------------------------------------------------
# G: the server's settings
# ---------------------------------------------------------------------------------------------


def part_g(m: Any = store) -> None:
    s = m.HeartbeatSettings()
    interval: Any
    expiry: Any
    check(
        "G1",
        "defaults are 30 s and 90 s (three missed beats)",
        (s.interval_seconds, s.expiry_seconds) == (30, 90)
        and (m.DEFAULT_INTERVAL_SECONDS, m.DEFAULT_EXPIRY_SECONDS) == (30, 90),
    )
    for interval, expiry in ((5, 10), (300, 1800), (5, 1800), (30, 60), (299, 1800)):
        check(
            "G1",
            f"{interval}/{expiry} is accepted",
            m.HeartbeatSettings(interval, expiry).expiry_seconds == expiry,
        )
    for interval, expiry in (
        (4, 10),
        (301, 1800),
        (5, 9),
        (300, 1801),
        (30, 59),
        (0, 90),
        (True, 90),
        (30, 90.0),
        (30.0, 90),
        (-5, 90),
    ):
        check(
            "G1",
            f"{interval!r}/{expiry!r} is invalid_heartbeat_settings",
            code_of(lambda i=interval, e=expiry: m.HeartbeatSettings(i, e))
            == "invalid_heartbeat_settings",
        )
    env = m.HeartbeatSettings.from_environment
    check("G2", "no variables give the defaults", env({}) == m.HeartbeatSettings(30, 90))
    check(
        "G2",
        "each variable is read on its own",
        env({m.INTERVAL_ENV: "10"}) == m.HeartbeatSettings(10, 90)
        and env({m.EXPIRY_ENV: "120"}) == m.HeartbeatSettings(30, 120)
        and env({m.INTERVAL_ENV: "15", m.EXPIRY_ENV: "045"}) == m.HeartbeatSettings(15, 45),
    )
    check(
        "G2",
        "the variable names",
        (m.INTERVAL_ENV, m.EXPIRY_ENV)
        == ("SOVRA_HEARTBEAT_INTERVAL_SECONDS", "SOVRA_HEARTBEAT_EXPIRY_SECONDS"),
    )
    for raw in ("", " 30", "30s", "1e2", "-1", "3.5", "123456", "0x1f"):
        check(
            "G2",
            f"interval {raw!r} is invalid_heartbeat_settings",
            code_of(lambda raw=raw: env({m.INTERVAL_ENV: raw})) == "invalid_heartbeat_settings",
        )
    check(
        "G2",
        "an expiry the CHECK would refuse is refused here too",
        code_of(lambda: env({m.INTERVAL_ENV: "60", m.EXPIRY_ENV: "90"}))
        == "invalid_heartbeat_settings",
    )


# ---------------------------------------------------------------------------------------------
# S: the store over a recording session
# ---------------------------------------------------------------------------------------------


class Result:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar_one(self) -> Any:
        return self.value

    def scalars(self) -> Result:
        return self

    def first(self) -> Any:
        return self.value

    def all(self) -> Any:
        return self.value


class FakeDB:
    """Answers each statement by its compiled SQL and records (organization, sql, params)."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, str, dict[str, Any]]] = []
        self.now = NOW
        self.lease: Any = lease_row()
        self.locked: list[Any] = [None]
        self.expired: list[Any] = []
        self.unbeaten: list[Any] = []

    def execute(self, session: Any, org: Any, statement: Any) -> Result:
        compiled = statement.compile(dialect=postgresql.dialect())
        sql, params = str(compiled), dict(compiled.params)
        self.calls.append((org, sql, params))
        if sql.endswith("FOR UPDATE"):
            return Result(self.locked.pop(0) if len(self.locked) > 1 else self.locked[0])
        if "LEFT OUTER JOIN" in sql:
            return Result(self.unbeaten)
        if "JOIN compute_device_leases" in sql:
            return Result(self.expired)
        if "FROM compute_device_leases" in sql:
            return Result(self.lease)
        if sql == "SELECT now() AS now_1":
            return Result(self.now)
        raise AssertionError(f"unexpected statement {sql}")

    def sql(self, needle: str) -> list[tuple[Any, str, dict[str, Any]]]:
        return [c for c in self.calls if needle in c[1]]


class FakeSession:
    def __init__(self, db: FakeDB) -> None:
        self.db = db
        self.added: list[Any] = []
        self.flushes = 0
        self.errors: list[BaseException | None] = []
        self.nested = 0
        self.refreshed: list[Any] = []
        self.expunged: list[Any] = []
        self.drop_on_rollback = False

    @contextlib.contextmanager
    def begin_nested(self) -> Any:
        self.nested += 1
        before = list(self.added)
        try:
            yield
        except BaseException:
            if self.drop_on_rollback:
                self.added = before
            raise

    def add(self, row: Any) -> None:
        self.added.append(row)

    def flush(self) -> None:
        self.flushes += 1
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error

    def refresh(self, row: Any) -> None:
        # What the trigger did: the database's own clock, the row's own expiry.
        self.refreshed.append(row)
        if getattr(row, "reaped_at", None) is None:
            row.received_at = self.db.now
            row.expires_at = self.db.now + timedelta(seconds=row.expiry_seconds)

    def __contains__(self, row: Any) -> bool:
        return any(r is row for r in self.added)

    def expunge(self, row: Any) -> None:
        self.expunged.append(row)
        self.added = [r for r in self.added if r is not row]


def lease_row(**over: Any) -> Any:
    values: dict[str, Any] = {
        "id": LEASE,
        "organization_id": ORG,
        "provider": "local_nvidia",
        "holder_ref": "holder-1",
        "fencing_epoch": 7,
        "state": "active",
        "resource_id": None,
    }
    values.update(over)
    return SimpleNamespace(**values)


def hb_row(m: Any = store, **over: Any) -> Any:
    values: dict[str, Any] = {
        "lease_id": LEASE,
        "organization_id": ORG,
        "project_id": PROJECT,
        "job_id": JOB,
        "provider": "local_nvidia",
        "holder_ref": "holder-1",
        "fencing_epoch": 7,
        "worker_id": "worker-1",
        "seq": 50,
        "last_state": "running",
        "sent_at": T0,
        "valid_until": T0 + timedelta(seconds=90),
        "interval_seconds": 30,
        "expiry_seconds": 90,
        "beat_sha256": "0" * 64,
        "received_at": T0,
        "expires_at": NOW + timedelta(seconds=30),
        "reaped_at": None,
        "reap_request_id": None,
    }
    values.update(over)
    return m.LeaseHeartbeatRow(**values)


class Harness:
    def __init__(self, m: Any) -> None:
        self.m = m
        self.db = FakeDB()
        self.audits: list[dict[str, Any]] = []
        self.saved = {
            "execute_tenant_scoped": m.execute_tenant_scoped,
            "write_audit_event": m.write_audit_event,
        }

    def __enter__(self) -> Harness:
        self.m.execute_tenant_scoped = self.db.execute
        self.m.write_audit_event = lambda session, **kw: self.audits.append(kw)
        return self

    def __exit__(self, *exc: Any) -> None:
        for name, value in self.saved.items():
            setattr(self.m, name, value)

    def session(self) -> FakeSession:
        return FakeSession(self.db)


CTX = SimpleNamespace(organization_id=ORG)
CTX_B = SimpleNamespace(organization_id=ORG_B)
WHERE_LEASE = "WHERE compute_device_leases.organization_id = %(organization_id_1)s::UUID AND compute_device_leases.id = %(id_1)s::UUID"
WHERE_LOCKED = "WHERE compute_lease_heartbeats.organization_id = %(organization_id_1)s::UUID AND compute_lease_heartbeats.lease_id = %(lease_id_1)s::UUID FOR UPDATE"
EXPIRED_TAIL = (
    "\nFROM compute_lease_heartbeats JOIN compute_device_leases ON compute_device_leases.id = compute_lease_heartbeats.lease_id "
    "\nWHERE compute_lease_heartbeats.organization_id = %(organization_id_1)s::UUID AND compute_device_leases.organization_id = %(organization_id_2)s::UUID "
    "AND compute_device_leases.state IN (__[POSTCOMPILE_state_1]) AND compute_lease_heartbeats.provider = %(provider_1)s "
    # FTF-0809-P2: a claim row of a lease that never beat (no job) is the orphan sweep's, never the reaper's.
    "AND compute_lease_heartbeats.job_id IS NOT NULL "
    # FTF-0802-F1: a further grace of one interval (the row's own) past the expiry.
    "AND (compute_lease_heartbeats.reaped_at IS NOT NULL OR compute_lease_heartbeats.expires_at + make_interval(%(make_interval_1)s, %(make_interval_2)s, %(make_interval_3)s, %(make_interval_4)s, %(make_interval_5)s, %(make_interval_6)s, compute_lease_heartbeats.interval_seconds) <= now()) "
    "ORDER BY compute_lease_heartbeats.expires_at, compute_lease_heartbeats.lease_id"
)
UNBEATEN_SQL = (
    "SELECT compute_device_leases.id \nFROM compute_device_leases LEFT OUTER JOIN compute_lease_heartbeats ON compute_lease_heartbeats.lease_id = compute_device_leases.id "
    "\nWHERE compute_device_leases.organization_id = %(organization_id_1)s::UUID AND compute_device_leases.provider = %(provider_1)s "
    "AND compute_device_leases.state IN (__[POSTCOMPILE_state_1]) AND compute_lease_heartbeats.lease_id IS NULL "
    "AND compute_device_leases.acquired_at + make_interval(%(make_interval_1)s, %(make_interval_2)s, %(make_interval_3)s, %(make_interval_4)s, %(make_interval_5)s, %(make_interval_6)s, %(make_interval_7)s) <= now() "
    "ORDER BY compute_device_leases.id"
)


def trigger_error(code: str) -> DBAPIError:
    return DBAPIError(
        "UPDATE compute_lease_heartbeats ...", {}, Exception(f"{code}\nCONTEXT: PL/pgSQL function")
    )


def record(
    h: Harness,
    session: FakeSession,
    tok: str,
    settings: Any = None,
    ctx: Any = CTX,
    key: bytes = KEY,
) -> Any:
    return h.m.record_heartbeat(
        session, ctx, tok, server_key=key, settings=settings or h.m.HeartbeatSettings(), actor=ACTOR
    )


def part_s(m: Any = store) -> None:
    # --- the first beat: an INSERT, computed by the database, one audit row ---
    with Harness(m) as h:
        session = h.session()
        tok = token(seq=100)
        got = record(h, session, tok, m.HeartbeatSettings(15, 45))
        row = session.added[0] if session.added else None
        check(
            "S1",
            "the first beat of a lease is accepted as first",
            isinstance(got, m.AcceptedHeartbeat)
            and got.first is True
            and got.lease_id == str(LEASE)
            and got.seq == 100,
        )
        check(
            "S1",
            "its expiry and interval are the database's / server's (refreshed row)",
            got.expires_at == NOW + timedelta(seconds=45)
            and got.interval_seconds == 15
            and session.refreshed == [row],
        )
        check(
            "S1",
            "the inserted row is the message's identity under this organization",
            row is not None
            and (row.lease_id, row.organization_id, row.project_id, row.job_id)
            == (LEASE, ORG, PROJECT, JOB)
            and (row.provider, row.holder_ref, row.fencing_epoch, row.worker_id)
            == ("local_nvidia", "holder-1", 7, "worker-1")
            and (row.seq, row.last_state, row.sent_at, row.valid_until)
            == (100, "running", T0, T0 + timedelta(seconds=90))
            and (row.interval_seconds, row.expiry_seconds) == (15, 45)
            and row.beat_sha256 == hashlib.sha256(tok.encode()).hexdigest()
            and row.reaped_at is None,
        )
        check("S1", "one flush inside one savepoint", session.flushes == 1 and session.nested == 1)
        check(
            "S1",
            "one content-free start audit row",
            h.audits
            == [
                {
                    "organization_id": ORG,
                    "actor_type": "worker",
                    "actor_id": "training-worker",
                    "action": "compute_lease_heartbeat.start",
                    "resource_type": "compute_lease_heartbeat",
                    "resource_id": str(LEASE),
                    "request_id": "req-0802",
                    "details": {
                        "provider": "local_nvidia",
                        "job_id": str(JOB),
                        "fencing_epoch": 7,
                        "interval_seconds": 15,
                        "expiry_seconds": 45,
                    },
                }
            ],
        )
        lease_calls, locked_calls, now_calls = (
            h.db.sql("FROM compute_device_leases"),
            h.db.sql("FOR UPDATE"),
            h.db.sql("now()"),
        )
        check(
            "S1",
            "the lease is read by this organization and id only",
            len(lease_calls) == 1
            and lease_calls[0][1].endswith(WHERE_LEASE)
            and lease_calls[0][2] == {"organization_id_1": ORG, "id_1": LEASE}
            and lease_calls[0][0] == ORG,
        )
        check(
            "S1",
            "the heartbeat row is read FOR UPDATE by this organization and lease",
            len(locked_calls) == 1
            and locked_calls[0][1].endswith(WHERE_LOCKED)
            and locked_calls[0][2] == {"organization_id_1": ORG, "lease_id_1": LEASE}
            and locked_calls[0][0] == ORG,
        )
        check(
            "S1",
            "the time comes from the database (SELECT now())",
            len(now_calls) == 1 and now_calls[0][0] == ORG,
        )
        check(
            "S1",
            "to_dict is exact",
            got.to_dict()
            == {
                "status": "ACCEPTED",
                "lease_id": str(LEASE),
                "seq": 100,
                "expires_at": (NOW + timedelta(seconds=45)).isoformat(),
                "interval_seconds": 15,
                "first": True,
            },
        )

    # --- a later beat: an UPDATE of the locked row, no audit ---
    with Harness(m) as h:
        existing = hb_row(m)
        h.db.locked = [existing]
        session = h.session()
        tok = token(seq=101, last_state="checkpointing", valid_until=T0 + timedelta(seconds=60))
        got = record(h, session, tok, m.HeartbeatSettings(20, 40))
        check(
            "S2",
            "a higher seq from the same worker is accepted, not first",
            got.first is False
            and got.seq == 101
            and got.expires_at == NOW + timedelta(seconds=40)
            and got.interval_seconds == 20,
        )
        check(
            "S2",
            "the locked row is updated with the message and the setting in force",
            (
                existing.seq,
                existing.last_state,
                existing.valid_until,
                existing.interval_seconds,
                existing.expiry_seconds,
            )
            == (101, "checkpointing", T0 + timedelta(seconds=60), 20, 40)
            and existing.beat_sha256 == hashlib.sha256(tok.encode()).hexdigest()
            and existing.sent_at == T0,
        )
        check(
            "S2",
            "nothing is added, one flush, no audit row",
            session.added == []
            and session.flushes == 1
            and session.nested == 1
            and h.audits == []
            and session.refreshed == [existing],
        )
        check("S2", "the update flush runs inside a savepoint", session.nested == 1)

    def refused(
        over_db: dict[str, Any] | None = None,
        tok: str | None = None,
        *,
        settings: Any = None,
        ctx: Any = CTX,
        key: bytes = KEY,
        row: Any = "none",
    ) -> tuple[str | None, Harness, FakeSession]:
        with Harness(m) as h:
            for name, value in (over_db or {}).items():
                setattr(h.db, name, value)
            if row != "none":
                h.db.locked = [row]
            session = h.session()
            code = code_of(lambda: record(h, session, tok or token(seq=100), settings, ctx, key))
            return code, h, session

    code, h, session = refused(
        settings=SimpleNamespace(interval_seconds=30, expiry_seconds=90), tok="garbage"
    )
    check(
        "S3",
        "settings that are not HeartbeatSettings are refused first",
        code == "invalid_heartbeat_settings" and h.db.calls == [],
    )
    code, h, _ = refused(tok="garbage")
    check(
        "S3",
        "a malformed token is refused before any statement",
        code == "malformed_heartbeat" and h.db.calls == [],
    )
    code, h, _ = refused(tok=token(key=OTHER_KEY))
    check(
        "S3",
        "a token under another server key is bad_signature, before any statement",
        code == "bad_signature" and h.db.calls == [],
    )
    code, h, _ = refused(key=KEY[:8])
    check(
        "S3",
        "a short server key is key_not_configured",
        code == "key_not_configured" and h.db.calls == [],
    )
    code, h, _ = refused(ctx=CTX_B)
    check(
        "S3",
        "another tenant's valid beat is lease_not_found before any statement",
        code == "lease_not_found" and h.db.calls == [],
    )
    code, h, session = refused({"lease": None})
    check(
        "S3",
        "an unknown lease is lease_not_found and nothing is written",
        code == "lease_not_found" and session.added == [] and session.flushes == 0,
    )
    code, _, _ = refused({"now": T0 + timedelta(seconds=90)})
    check("S3", "a message at its valid_until is beat_expired", code == "beat_expired")
    code, _, _ = refused({"now": T0 + timedelta(seconds=90) - timedelta(microseconds=1)})
    check("S3", "one microsecond before its valid_until it is accepted", code is None)
    over: Any
    for name, over in (("released", {"state": "released"}), ("capitalized", {"state": "Active"})):
        code, _, session = refused({"lease": lease_row(**over)})
        check(
            "S3",
            f"a {name} lease state is lease_not_active",
            code == "lease_not_active" and session.flushes == 0,
        )
    for name, over in (
        ("provider", {"provider": "byoc_kubernetes"}),
        ("holder", {"holder_ref": "holder-2"}),
        ("epoch", {"fencing_epoch": 8}),
    ):
        code, _, session = refused({"lease": lease_row(**over)})
        check(
            "S3",
            f"another stored {name} is stale_epoch",
            code == "stale_epoch" and session.flushes == 0,
        )
    code, _, session = refused(row=hb_row(m, reaped_at=T0, reap_request_id="r"))
    check(
        "S3",
        "a beat of a claimed lease is lease_reaped",
        code == "lease_reaped" and session.flushes == 0,
    )
    for name, over in (
        ("worker", {"worker_id": "worker-2"}),
        ("project", {"project_id": JOB}),
        ("job", {"job_id": PROJECT}),
    ):
        code, _, session = refused(row=hb_row(m, **over))
        check(
            "S3",
            f"a row beaten for another {name} is worker_mismatch",
            code == "worker_mismatch" and session.flushes == 0,
        )
    code, _, _ = refused(row=hb_row(m, expires_at=NOW))
    check("S3", "a beat at the row's expiry is lease_expired", code == "lease_expired")
    code, _, _ = refused(row=hb_row(m, expires_at=NOW + timedelta(microseconds=1)))
    check("S3", "one microsecond before the row's expiry it is accepted", code is None)
    for seq, expected in ((50, "stale_seq"), (49, "stale_seq"), (51, None)):
        code, _, _ = refused(tok=token(seq=seq), row=hb_row(m))
        check("S3", f"seq {seq} against a stored 50 is {expected}", code == expected)

    # --- the trigger's refusals surface as stable codes ---
    for trig, expected in (
        ("lease_heartbeat_expired", "lease_expired"),
        ("lease_heartbeat_reaped", "lease_reaped"),
        ("lease_heartbeat_immutable", "worker_mismatch"),
        ("lease_heartbeat_stale_seq", "stale_seq"),
        ("lease_heartbeat_stale_epoch", "stale_epoch"),
        ("lease_heartbeat_lease_not_found", "lease_not_found"),
        ("lease_heartbeat_lease_not_active", "lease_not_active"),
        ("lease_heartbeat_not_expired", "not_expired"),
    ):
        refusal = m._trigger_refusal(trigger_error(trig))
        check(
            "S4",
            f"trigger {trig} -> {expected}",
            isinstance(refusal, m.LeaseHeartbeatError) and refusal.code == expected,
        )
    check(
        "S4",
        "an unknown trigger code and a foreign error are not refusals",
        m._trigger_refusal(trigger_error("lease_heartbeat_bogus")) is None
        and m._trigger_refusal(trigger_error("duplicate key value")) is None,
    )
    for name, error, expected in (
        ("a trigger refusal on insert", trigger_error("lease_heartbeat_expired"), "lease_expired"),
        ("a trigger refusal on update", trigger_error("lease_heartbeat_stale_seq"), "stale_seq"),
    ):
        with Harness(m) as h:
            if "update" in name:
                h.db.locked = [hb_row(m)]
            session = h.session()
            session.errors = [error]
            check(
                "S4",
                f"{name} is the code {expected}, no audit",
                code_of(lambda session=session: record(h, session, token(seq=100))) == expected
                and h.audits == [],
            )
    with Harness(m) as h:
        session = h.session()
        session.errors = [trigger_error("some other failure")]
        try:
            record(h, session, token(seq=100))
            outcome: Any = None
        except DBAPIError as exc:
            outcome = exc
        except Exception as exc:  # noqa: BLE001
            outcome = exc
        check("S4", "any other database error propagates as itself", type(outcome) is DBAPIError)

    # --- the first-beat insert race ---
    def race(drop: bool, second: Any, seq: int = 100) -> tuple[Any, Any, FakeSession, Harness]:
        with Harness(m) as h:
            h.db.locked = [None, second]
            session = h.session()
            session.drop_on_rollback = drop
            session.errors = [
                IntegrityError(
                    "INSERT", {}, Exception("duplicate key value violates unique constraint")
                )
            ]
            try:
                got: Any = record(h, session, token(seq=seq))
            except Exception as exc:  # noqa: BLE001
                got = exc
            return got, None, session, h

    winner = hb_row(m, seq=60)
    got, _, session, h = race(False, winner)
    check(
        "S5",
        "a lost insert race is judged against the winner's row as an update",
        isinstance(got, m.AcceptedHeartbeat)
        and got.first is False
        and winner.seq == 100
        and h.audits == [],
    )
    check(
        "S5",
        "...the loser's object is expunged (still in the session)",
        len(session.expunged) == 1 and session.expunged[0].seq == 100 and session.flushes == 2,
    )
    check("S5", "...and the row is locked again", len(h.db.sql("FOR UPDATE")) == 2)
    got, _, session, _ = race(True, hb_row(m, seq=60))
    check(
        "S5",
        "an object the savepoint already dropped is not expunged twice",
        isinstance(got, m.AcceptedHeartbeat) and session.expunged == [],
    )
    got, _, _, _ = race(False, hb_row(m, seq=200))
    check(
        "S5",
        "a racing winner with a higher seq makes this beat stale_seq",
        isinstance(got, m.LeaseHeartbeatError) and got.code == "stale_seq",
    )
    got, _, _, _ = race(False, None)
    check(
        "S5",
        "a unique violation with no row to judge against propagates",
        isinstance(got, IntegrityError),
    )

    # --- lease facts ---
    with Harness(m) as h:
        h.db.lease = lease_row(
            provider="byoc_kubernetes",
            resource_id="res-9",
            state="released",
            fencing_epoch=12,
            holder_ref="h-9",
        )
        facts = m.lease_facts(h.session(), CTX, LEASE)
        check(
            "S6",
            "lease_facts returns the stored lease exactly",
            facts
            == m.LeaseFacts(
                lease_id=str(LEASE),
                provider="byoc_kubernetes",
                holder_ref="h-9",
                fencing_epoch=12,
                resource_id="res-9",
                state="released",
            ),
        )
        check(
            "S6",
            "...read by organization and id",
            h.db.calls[0][1].endswith(WHERE_LEASE)
            and h.db.calls[0][2] == {"organization_id_1": ORG, "id_1": LEASE},
        )
        check(
            "S6",
            "a text id is lease_not_found even when a lease would match",
            code_of(lambda: m.lease_facts(h.session(), CTX, str(LEASE))) == "lease_not_found",
        )
        h.db.lease = None
        check(
            "S6",
            "an unknown lease and a non-UUID id are lease_not_found",
            code_of(lambda: m.lease_facts(h.session(), CTX, LEASE)) == "lease_not_found"
            and code_of(lambda: m.lease_facts(h.session(), CTX, str(LEASE))) == "lease_not_found",
        )

    # --- expired / unbeaten ---
    with Harness(m) as h:
        a = hb_row(m, expires_at=T0, reaped_at=None)
        b = hb_row(
            m,
            lease_id=JOB,
            project_id=JOB,
            job_id=PROJECT,
            provider="byoc_kubernetes",
            holder_ref="h-b",
            fencing_epoch=9,
            expires_at=T0 + timedelta(seconds=1),
            reaped_at=T0,
            reap_request_id="r",
        )
        h.db.expired = [(a, None), (b, "res-b")]
        found = m.expired_leases(h.session(), CTX, provider="Local_NVIDIA ")
        sql, params = h.db.calls[0][1], h.db.calls[0][2]
        check(
            "S7",
            "the expired query is pinned (organization on both tables, live lease, provider, expired or claimed, ordered)",
            sql.endswith(EXPIRED_TAIL)
            and sql.startswith("SELECT compute_lease_heartbeats.lease_id,")
            and ", compute_device_leases.resource_id \nFROM" in sql,
        )
        check(
            "S7",
            "...with exactly these parameters (the provider as given)",
            params
            == {
                "organization_id_1": ORG,
                "organization_id_2": ORG,
                "state_1": ["active"],
                "provider_1": "Local_NVIDIA ",
                **{f"make_interval_{i}": 0 for i in range(1, 7)},
            }
            and h.db.calls[0][0] == ORG,
        )
        check(
            "S7",
            "each row maps to an ExpiredLease, claimed when reaped",
            found
            == [
                m.ExpiredLease(
                    lease_id=str(LEASE),
                    project_id=str(PROJECT),
                    job_id=str(JOB),
                    provider="local_nvidia",
                    holder_ref="holder-1",
                    fencing_epoch=7,
                    expires_at=T0,
                    resource_id=None,
                    claimed=False,
                ),
                m.ExpiredLease(
                    lease_id=str(JOB),
                    project_id=str(JOB),
                    job_id=str(PROJECT),
                    provider="byoc_kubernetes",
                    holder_ref="h-b",
                    fencing_epoch=9,
                    expires_at=T0 + timedelta(seconds=1),
                    resource_id="res-b",
                    claimed=True,
                ),
            ],
        )
        check(
            "S7",
            "ExpiredLease.to_dict is exact (no holder)",
            found[1].to_dict()
            == {
                "lease_id": str(JOB),
                "project_id": str(JOB),
                "job_id": str(PROJECT),
                "provider": "byoc_kubernetes",
                "fencing_epoch": 9,
                "expires_at": (T0 + timedelta(seconds=1)).isoformat(),
                "resource_id": "res-b",
                "claimed": True,
            },
        )
        h.db.unbeaten = [LEASE, JOB]
        ids = m.unbeaten_leases(
            h.session(), CTX, provider="Byoc ", settings=m.HeartbeatSettings(10, 25)
        )
        sql, params = h.db.calls[1][1], h.db.calls[1][2]
        check(
            "S7",
            "the unbeaten query is pinned (no heartbeat row, past acquired_at + expiry + grace)",
            sql == UNBEATEN_SQL,
        )
        check(
            "S7",
            "F1: ...its parameters carry the provider as given and the server expiry plus one "
            "interval of grace (25 + 10)",
            params
            == {
                "organization_id_1": ORG,
                "provider_1": "Byoc ",
                "state_1": ["active"],
                "make_interval_1": 0,
                "make_interval_2": 0,
                "make_interval_3": 0,
                "make_interval_4": 0,
                "make_interval_5": 0,
                "make_interval_6": 0,
                "make_interval_7": 35,
            },
        )
        check("S7", "...and returns the ids as text", ids == [str(LEASE), str(JOB)])

    # --- the reap claim ---
    def claim(
        row: Any,
        provider: str = "local_nvidia",
        lease_id: Any = LEASE,
        actor: Any = ACTOR,
        error: Any = None,
        lease: Any = None,
    ) -> tuple[Any, Harness, FakeSession]:
        with Harness(m) as h:
            h.db.locked = [row]
            if lease is not None:
                h.db.lease = lease
            session = h.session()
            if error is not None:
                session.errors = [error]
            try:
                got: Any = m.claim_reap(session, CTX, lease_id, provider=provider, actor=actor)
            except m.LeaseHeartbeatError as exc:
                got = exc.code
            return got, h, session

    row = hb_row(m, expires_at=T0)
    got, h, session = claim(row, lease=lease_row(resource_id="res-1"))
    check(
        "S8",
        "an expired row is claimed with this request and the database's time",
        row.reap_request_id == "req-0802"
        and row.reaped_at == NOW
        and session.flushes == 1
        and session.nested == 1
        and session.refreshed == [row],
    )
    check(
        "S8",
        "the claim returns the lease with its resource, claimed",
        isinstance(got, m.ExpiredLease)
        and got.claimed is True
        and got.resource_id == "res-1"
        and got.lease_id == str(LEASE)
        and got.holder_ref == "holder-1",
    )
    check(
        "S8",
        "one content-free reap audit row",
        h.audits
        == [
            {
                "organization_id": ORG,
                "actor_type": "worker",
                "actor_id": "training-worker",
                "action": "compute_lease_heartbeat.reap",
                "resource_type": "compute_lease_heartbeat",
                "resource_id": str(LEASE),
                "request_id": "req-0802",
                "details": {"provider": "local_nvidia", "job_id": str(JOB), "fencing_epoch": 7},
            }
        ],
    )
    check(
        "S8",
        "the row is locked by organization and lease, the lease read by organization and id",
        h.db.sql("FOR UPDATE")[0][1].endswith(WHERE_LOCKED)
        and h.db.sql("FROM compute_device_leases")[0][1].endswith(WHERE_LEASE),
    )
    got, _, _ = claim(hb_row(m, provider=" Mixed_Case"), provider=" Mixed_Case")
    check(
        "S8",
        "the provider is compared exactly (an exact odd spelling matches)",
        isinstance(got, m.ExpiredLease),
    )
    for name, args, expected in (
        ("no row", {"row": None}, "lease_not_found"),
        (
            "another provider's row",
            {"row": hb_row(m), "provider": "byoc_kubernetes"},
            "lease_not_found",
        ),
        (
            "a differently cased provider",
            {"row": hb_row(m), "provider": "LOCAL_NVIDIA"},
            "lease_not_found",
        ),
        (
            "an already claimed row",
            {"row": hb_row(m, reaped_at=T0, reap_request_id="r")},
            "lease_reaped",
        ),
        (
            "a still-beating row (the trigger)",
            {"row": hb_row(m), "error": trigger_error("lease_heartbeat_not_expired")},
            "not_expired",
        ),
        ("a text lease id", {"row": hb_row(m), "lease_id": str(LEASE)}, "invalid_request"),
        (
            "a request id with a space",
            {"row": hb_row(m), "actor": DeviceLeaseActor("worker", "w", "a b")},
            "invalid_request",
        ),
        (
            "an empty request id",
            {"row": hb_row(m), "actor": DeviceLeaseActor("worker", "w", "")},
            "invalid_request",
        ),
    ):
        got, h, session = claim(**args)
        check("S8", f"{name} is {expected}, no audit", got == expected and h.audits == [])
    check(
        "S8",
        "a 128-character request id is accepted",
        isinstance(
            claim(hb_row(m), actor=DeviceLeaseActor("worker", "w", "r" * 128))[0], m.ExpiredLease
        )
        and claim(hb_row(m), actor=DeviceLeaseActor("worker", "w", "r" * 129))[0]
        == "invalid_request",
    )
    check(
        "S9",
        "the error codes are the documented set",
        set(m.ERROR_CODES)
        == {
            "invalid_heartbeat_settings",
            "malformed_heartbeat",
            "bad_signature",
            "key_not_configured",
            "beat_expired",
            "lease_not_found",
            "lease_not_active",
            "stale_epoch",
            "worker_mismatch",
            "lease_expired",
            "stale_seq",
            "lease_reaped",
            "not_expired",
            "invalid_request",
        }
        and str(m.LeaseHeartbeatError("x")) == "x",
    )


# ---------------------------------------------------------------------------------------------
# B: the worker's SQL binding
# ---------------------------------------------------------------------------------------------


def part_b() -> None:
    sessions: list[Any] = []
    FACTORY: Any = "FACTORY"

    @contextlib.contextmanager
    def scoped(factory: Any, context: Any) -> Any:
        sessions.append((factory, context))
        yield "SESSION"

    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def recorder(name: str, result: Any) -> Any:
        def fn(*args: Any, **kwargs: Any) -> Any:
            calls.append((name, args, kwargs))
            if isinstance(result, BaseException):
                raise result
            return result

        return fn

    saved = {
        n: getattr(binding_mod, n)
        for n in (
            "tenant_scoped_session_for",
            "record_heartbeat",
            "lease_facts",
            "expired_leases",
            "unbeaten_leases",
            "claim_reap",
        )
    }
    settings = store.HeartbeatSettings(10, 30)
    accepted = store.AcceptedHeartbeat(
        lease_id=str(LEASE), seq=1, expires_at=T0, interval_seconds=10, first=True
    )
    facts = store.LeaseFacts(
        lease_id=str(LEASE),
        provider="local_nvidia",
        holder_ref="h",
        fencing_epoch=1,
        resource_id=None,
        state="active",
    )
    stopped = store.ExpiredLease(
        lease_id=str(LEASE),
        project_id=str(PROJECT),
        job_id=str(JOB),
        provider="local_nvidia",
        holder_ref="h",
        fencing_epoch=1,
        expires_at=T0,
        resource_id=None,
        claimed=True,
    )
    try:
        binding_mod.tenant_scoped_session_for = scoped  # type: ignore[assignment]
        bs = binding_mod.SqlHeartbeatStore(
            FACTORY, ORG, settings=settings, server_key=KEY, request_id="req-b"
        )
        check(
            "B1",
            "the store keeps its organization, settings and worker actor",
            bs._context.organization_id == ORG
            and bs.settings is settings
            and bs._actor == DeviceLeaseActor("worker", "training-worker", "req-b")
            and binding_mod.WORKER_ACTOR_ID == "training-worker",
        )
        binding_mod.record_heartbeat = recorder("record", accepted)
        out = bs.beat("tok")
        check(
            "B1",
            "beat records through one tenant-scoped session with the server key, settings and actor",
            out is accepted
            and calls[-1]
            == (
                "record",
                ("SESSION", bs._context, "tok"),
                {"server_key": KEY, "settings": settings, "actor": bs._actor},
            )
            and sessions[-1] == (FACTORY, bs._context),
        )
        binding_mod.record_heartbeat = recorder("record", store.LeaseHeartbeatError("stale_epoch"))
        check(
            "B1",
            "a store refusal becomes HeartbeatRefused with the same code",
            code_of(lambda: bs.beat("tok")) == "stale_epoch",
        )
        binding_mod.record_heartbeat = recorder("record", RuntimeError("db down"))
        try:
            bs.beat("tok")
            other: Any = None
        except RuntimeError as exc:
            other = exc
        check("B1", "any other failure propagates as itself", isinstance(other, RuntimeError))
        n = len(calls)
        keyless = binding_mod.SqlHeartbeatStore(
            FACTORY, ORG, settings=settings, server_key=None, request_id="req-b"
        )
        check(
            "B1",
            "without a server key the beat is key_not_configured and nothing is recorded",
            code_of(lambda: keyless.beat("tok")) == "key_not_configured" and len(calls) == n,
        )
        binding_mod.lease_facts = recorder("facts", facts)
        binding_mod.expired_leases = recorder("expired", [stopped])
        binding_mod.unbeaten_leases = recorder("unbeaten", ["U"])
        binding_mod.claim_reap = recorder("claim", stopped)
        check(
            "B2",
            "lease reads the facts by id",
            bs.lease(LEASE) is facts
            and calls[-1] == ("facts", ("SESSION", bs._context, LEASE), {}),
        )
        check(
            "B2",
            "expired passes the provider",
            bs.expired("byoc_kubernetes") == [stopped]
            and calls[-1] == ("expired", ("SESSION", bs._context), {"provider": "byoc_kubernetes"}),
        )
        check(
            "B2",
            "unbeaten passes the provider and the settings",
            bs.unbeaten("local_nvidia") == ["U"]
            and calls[-1]
            == (
                "unbeaten",
                ("SESSION", bs._context),
                {"provider": "local_nvidia", "settings": settings},
            ),
        )
        check(
            "B2",
            "claim passes the lease, provider and actor",
            bs.claim(LEASE, "local_nvidia") is stopped
            and calls[-1]
            == (
                "claim",
                ("SESSION", bs._context, LEASE),
                {"provider": "local_nvidia", "actor": bs._actor},
            ),
        )
        binding_mod.claim_reap = recorder("claim", store.LeaseHeartbeatError("not_expired"))
        check(
            "B2",
            "a claim refusal becomes HeartbeatRefused",
            code_of(lambda: bs.claim(LEASE, "local_nvidia")) == "not_expired",
        )
    finally:
        for name, value in saved.items():
            setattr(binding_mod, name, value)
    try:
        binding_mod.SqlHeartbeatStore.from_environment({}, ORG, server_key=KEY, request_id="r")
        missing: Any = None
    except ValueError as exc:
        missing = str(exc)
    check(
        "B3",
        "from_environment needs SOVRA_DATABASE_URL",
        missing == "SOVRA_DATABASE_URL is not set",
    )
    url = "postgresql+psycopg://sovra_app:x@127.0.0.1:1/none"
    try:
        binding_mod.SqlHeartbeatStore.from_environment(
            {"SOVRA_DATABASE_URL": url, "SOVRA_HEARTBEAT_INTERVAL_SECONDS": "0"},
            ORG,
            server_key=KEY,
            request_id="r",
        )
        bad: Any = None
    except ValueError as exc:
        bad = str(exc)
    check(
        "B3",
        "an out-of-bounds setting is a ValueError with its code",
        bad == "invalid_heartbeat_settings",
    )
    built = binding_mod.SqlHeartbeatStore.from_environment(
        {"SOVRA_DATABASE_URL": url, "SOVRA_HEARTBEAT_EXPIRY_SECONDS": "120"},
        ORG,
        server_key=KEY,
        request_id="req-env",
    )
    check(
        "B3",
        "from_environment reads the settings, keeps the key and the request id",
        built.settings == store.HeartbeatSettings(30, 120)
        and built._server_key == KEY
        and built._actor.request_id == "req-env"
        and built._context.organization_id == ORG,
    )


# ---------------------------------------------------------------------------------------------
# W: the worker
# ---------------------------------------------------------------------------------------------


def lb(**over: Any) -> Any:
    values: dict[str, Any] = {
        "organization_id": str(ORG),
        "project_id": str(PROJECT),
        "job_id": str(JOB),
        "lease_id": str(LEASE),
        "provider": "local_nvidia",
        "holder_ref": "holder-1",
        "fencing_epoch": 7,
        "worker_id": "worker-1",
    }
    values.update(over)
    return wh.LeaseBinding(**values)


class Port:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.tokens: list[str] = []

    def beat(self, tok: str) -> Any:
        self.tokens.append(tok)
        answer = self.answers.pop(0) if self.answers else "ok"
        if isinstance(answer, BaseException):
            raise answer
        return answer


class Clock:
    def __init__(self, *values: float) -> None:
        self.values = list(values)

    def __call__(self) -> float:
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]


def heartbeater(
    m: Any, port: Port, mono: Clock, walls: list[datetime] | None = None, **over: Any
) -> Any:
    seq = iter(walls or [T0])
    last = [T0]

    def wall() -> datetime:
        last[0] = next(seq, last[0])
        return last[0]

    args: dict[str, Any] = {
        "interval_seconds": 30,
        "expiry_seconds": 90,
        "monotonic": mono,
        "wall": wall,
    }
    args.update(over)
    return m.Heartbeater(lb(), lease_key(), port, **args)


def part_w(m: Any = wh) -> None:
    for name, args in (
        ("a non-binding", {"binding": SimpleNamespace()}),
        ("interval 0", {"interval_seconds": 0}),
        ("a bool interval", {"interval_seconds": True}),
        ("a float expiry", {"expiry_seconds": 90.0}),
        ("expiry below twice the interval", {"expiry_seconds": 59}),
        ("a negative interval", {"interval_seconds": -1, "expiry_seconds": 10}),
    ):
        kwargs: dict[str, Any] = {
            "binding": lb(),
            "lease_key": lease_key(),
            "port": Port(),
            "interval_seconds": 30,
            "expiry_seconds": 90,
        }
        kwargs.update(args)
        try:
            m.Heartbeater(
                kwargs.pop("binding"), kwargs.pop("lease_key"), kwargs.pop("port"), **kwargs
            )
            raised: Any = None
        except (TypeError, ValueError) as exc:
            raised = exc
        check("W1", f"{name} is refused", raised is not None)
    check(
        "W1",
        "an expiry of exactly twice the interval is accepted",
        isinstance(
            m.Heartbeater(lb(), lease_key(), Port(), interval_seconds=30, expiry_seconds=60),
            m.Heartbeater,
        ),
    )

    port = Port()
    hb = heartbeater(m, port, Clock(0.0, 10.0, 39.999, 40.0, 40.0))
    check("W2", "nothing sent yet: a beat is due", hb.due() is True)
    out = hb.beat("running")
    sent = codec.verify_heartbeat(port.tokens[0], KEY)
    check(
        "W2",
        "an accepted beat is ACCEPTED with its seq",
        out
        == m.BeatOutcome(
            status="ACCEPTED", lease_id=str(LEASE), seq=int(T0.timestamp() * 1_000_000)
        )
        and out.ok is True,
    )
    check(
        "W2",
        "...to_dict carries no code",
        out.to_dict()
        == {"status": "ACCEPTED", "lease_id": str(LEASE), "seq": int(T0.timestamp() * 1_000_000)},
    )
    check(
        "W2",
        "the signed message is the binding, the state, the wall time and valid_until = sent + expiry",
        (
            sent.organization_id,
            sent.lease_id,
            sent.fencing_epoch,
            sent.worker_id,
            sent.holder_ref,
            sent.provider,
            sent.project_id,
            sent.job_id,
        )
        == (ORG, LEASE, 7, "worker-1", "holder-1", "local_nvidia", PROJECT, JOB)
        and sent.last_state == "running"
        and sent.sent_at == T0
        and sent.valid_until == T0 + timedelta(seconds=90),
    )
    check("W2", "not due before the interval, due at it", hb.due() is False and hb.due() is True)

    port = Port()
    back = [T0, T0 - timedelta(seconds=5), T0 + timedelta(seconds=10)]
    hb = heartbeater(m, port, Clock(0.0), back)
    seqs = [hb.beat("running").seq for _ in range(3)]
    base = int(T0.timestamp() * 1_000_000)
    check(
        "W2",
        "the seq only grows, even when the wall clock steps back",
        seqs == [base, base + 1, base + 10_000_000],
    )

    for code in sorted(m.FENCED_CODES):
        hb = heartbeater(m, Port(wh.HeartbeatRefused(code)), Clock(0.0))
        check(
            "W3",
            f"a {code} refusal stops the worker (LeaseLost)",
            code_of(lambda hb=hb: hb.beat("running")) == "LOST:" + code,
        )
    check(
        "W3",
        "the fenced set is exactly the stop codes",
        m.FENCED_CODES
        == frozenset(
            {
                "lease_not_found",
                "lease_not_active",
                "stale_epoch",
                "worker_mismatch",
                "lease_expired",
                "lease_reaped",
                "bad_signature",
                "key_not_configured",
                "malformed_heartbeat",
                "invalid_heartbeat_settings",
            }
        ),
    )
    hb = heartbeater(m, Port(wh.HeartbeatRefused("Lease_Expired")), Clock(0.0, 5.0))
    out = hb.beat("running")
    check(
        "W3",
        "a code that is not exactly a stop code is a miss",
        out.status == "MISSED" and out.code == "Lease_Expired",
    )
    hb = heartbeater(
        m, Port(wh.HeartbeatRefused("stale_seq"), RuntimeError("down")), Clock(0.0, 5.0, 6.0)
    )
    a, b = hb.beat("running"), hb.beat("running")
    check(
        "W4",
        "a non-fencing refusal and an unreachable store are MISSED with the code and the seq",
        (a.status, a.code, a.lease_id, a.ok) == ("MISSED", "stale_seq", str(LEASE), False)
        and (b.status, b.code) == ("MISSED", "store_unavailable")
        and b.seq == a.seq + 1
        and a.seq == base,
    )
    check(
        "W4",
        "...MISSED to_dict carries the code",
        a.to_dict()
        == {"status": "MISSED", "lease_id": str(LEASE), "seq": base, "code": "stale_seq"},
    )
    hb = heartbeater(m, Port(RuntimeError(), RuntimeError()), Clock(0.0, 59.999, 60.0))
    first_miss = hb.beat("running")
    check(
        "W4",
        "F1: misses are tolerated until the worker deadline: last confirmation + expiry - interval "
        "(90 - 30 = 60 s), strictly before the server expiry",
        first_miss.status == "MISSED"
        and code_of(lambda: hb.beat("running")) == "LOST:heartbeat_unconfirmed",
    )
    port = Port()
    hb = heartbeater(m, port, Clock(0.0, 60.0))
    check(
        "W4",
        "F1: at the deadline the worker stops BEFORE sending (no beat is signed or stored)",
        code_of(lambda: hb.beat("running")) == "LOST:heartbeat_unconfirmed" and port.tokens == [],
    )
    hb = heartbeater(m, Port(), Clock(10.0), granted_at=4.0)
    check(
        "W4",
        "F1: the first deadline counts from the grant (granted_at), never from later: 4 + 90 - 30",
        hb.deadline() == 64.0,
    )
    hb = heartbeater(m, Port(), Clock(10.0), granted_at=99.0)
    check("W4", "F1: a grant time in the future is clamped to now", hb.deadline() == 70.0)
    hb = heartbeater(m, Port("ok", RuntimeError(), RuntimeError()), Clock(0.0, 50.0, 109.0, 110.0))
    hb.beat("running")
    check(
        "W4",
        "an accepted beat restarts the deadline",
        hb.beat("running").status == "MISSED"
        and code_of(lambda: hb.beat("running")) == "LOST:heartbeat_unconfirmed",
    )
    hb = heartbeater(m, Port(), Clock(0.0))
    check(
        "W4",
        "an unknown state cannot be signed: the worker stops",
        code_of(lambda: hb.beat("done")) == "LOST:malformed_heartbeat",
    )
    dflt = m.Heartbeater(lb(), lease_key(), Port(), interval_seconds=30, expiry_seconds=90)
    before = datetime.now(UTC)
    out = dflt.beat("running")
    check(
        "W4",
        "the default clocks are the real UTC wall clock",
        out.ok
        and before.timestamp() * 1_000_000 - 1
        <= out.seq
        <= datetime.now(UTC).timestamp() * 1_000_000 + 1,
    )

    check(
        "W5",
        "BYOC states map to beat states",
        {
            s: m.byoc_beat_state(s)
            for s in ("pending", "running", "succeeding", "failing", "terminating")
        }
        == {
            "pending": "starting",
            "running": "running",
            "succeeding": "finishing",
            "failing": "finishing",
            "terminating": "finishing",
        },
    )
    check(
        "W5",
        "a finished, unknown or non-text state is not beaten",
        [m.byoc_beat_state(s) for s in ("succeeded", "failed", "Running", None, 3)] == [None] * 5,
    )

    # --- the reaper ---
    class Reaper:
        def __init__(self, stopped: list[Any], claims: dict[str, Any], unbeaten: list[str]) -> None:
            self.stopped, self.claims, self.unbeat = stopped, claims, unbeaten
            self.claimed: list[tuple[Any, str]] = []
            self.asked: list[str] = []

        def expired(self, provider: str) -> list[Any]:
            self.asked.append(provider)
            return self.stopped

        def unbeaten(self, provider: str) -> list[str]:
            self.asked.append(provider)
            return self.unbeat

        def claim(self, lease_id: Any, provider: str) -> Any:
            self.claimed.append((lease_id, provider))
            answer = self.claims[str(lease_id)]
            if isinstance(answer, BaseException):
                raise answer
            return answer

    def st(i: int, project: str = "p-1", claimed: bool = False) -> Any:
        return SimpleNamespace(lease_id=str(uuid.UUID(int=i)), project_id=project, claimed=claimed)

    terminated: list[Any] = []

    def terminate(status: str) -> Any:
        def fn(target: Any) -> Any:
            terminated.append(target)
            return SimpleNamespace(
                status=status, code="c-" + status, to_dict=lambda: {"status": status}
            )

        return fn

    s1, s2, s3, s4 = st(1), st(2, claimed=True), st(3), st(4)
    claimed1 = SimpleNamespace(
        lease_id=s1.lease_id, project_id="p-1", claimed=True, marker="claimed"
    )
    reaper = Reaper(
        [s1, s2, s3, s4],
        {
            s1.lease_id: claimed1,
            s3.lease_id: wh.HeartbeatRefused("not_expired"),
            s4.lease_id: wh.HeartbeatRefused("lease_reaped"),
        },
        ["u-1"],
    )
    report = m.reap_expired(reaper, "local_nvidia", terminate("CLEARED"))
    check(
        "W6",
        "an unclaimed stopped lease is claimed, then the CLAIMED lease is terminated",
        reaper.claimed[0] == (uuid.UUID(int=1), "local_nvidia") and terminated[0] is claimed1,
    )
    check(
        "W6",
        "an already claimed lease is terminated again without a new claim",
        (uuid.UUID(int=2), "local_nvidia") not in reaper.claimed
        and terminated[1] is s2
        and len(terminated) == 2,
    )
    check(
        "W6",
        "a lease that beat in time or is claimed elsewhere is LEFT_ALONE with its code",
        [(e.lease_id, e.status, e.code) for e in report.entries[2:]]
        == [
            (s3.lease_id, "LEFT_ALONE", "not_expired"),
            (s4.lease_id, "LEFT_ALONE", "lease_reaped"),
        ],
    )
    check(
        "W6",
        "the report: provider, entries in order, the unbeaten ids, ok",
        report.provider == "local_nvidia"
        and [e.lease_id for e in report.entries]
        == [s1.lease_id, s2.lease_id, s3.lease_id, s4.lease_id]
        and report.unbeaten == ("u-1",)
        and report.ok is True
        and reaper.asked == ["local_nvidia", "local_nvidia"],
    )
    check(
        "W6",
        "a terminated entry carries the termination's status, code and dict",
        (report.entries[0].status, report.entries[0].code, report.entries[0].termination)
        == ("CLEARED", "c-CLEARED", {"status": "CLEARED"}),
    )
    check(
        "W6",
        "to_dict is exact",
        report.to_dict()
        == {
            "status": "REAPED",
            "provider": "local_nvidia",
            "entries": [
                {
                    "lease_id": s1.lease_id,
                    "status": "CLEARED",
                    "code": "c-CLEARED",
                    "termination": {"status": "CLEARED"},
                },
                {
                    "lease_id": s2.lease_id,
                    "status": "CLEARED",
                    "code": "c-CLEARED",
                    "termination": {"status": "CLEARED"},
                },
                {"lease_id": s3.lease_id, "status": "LEFT_ALONE", "code": "not_expired"},
                {"lease_id": s4.lease_id, "status": "LEFT_ALONE", "code": "lease_reaped"},
            ],
            "unbeaten": ["u-1"],
        },
    )
    check(
        "W6",
        "an entry with neither code nor termination is just its lease and status",
        m.ReapEntry(lease_id="l", status="CLEARED").to_dict()
        == {"lease_id": "l", "status": "CLEARED"},
    )
    for status in ("RECONCILIATION_REQUIRED", "REFUSED", "cleared"):
        terminated.clear()
        r = m.reap_expired(Reaper([st(5, claimed=True)], {}, []), "local_nvidia", terminate(status))
        check(
            "W6",
            f"a {status} termination leaves the reap unresolved",
            r.ok is False and r.to_dict()["status"] == "RECONCILIATION_REQUIRED",
        )
    check(
        "W6",
        "an empty reap is ok",
        m.reap_expired(Reaper([], {}, []), "local_nvidia", terminate("CLEARED")).ok is True,
    )
    for code in ("Not_Expired", "invalid_request"):
        try:
            m.reap_expired(
                Reaper([st(6)], {str(uuid.UUID(int=6)): wh.HeartbeatRefused(code)}, []),
                "local_nvidia",
                terminate("CLEARED"),
            )
            raised = None
        except wh.HeartbeatRefused as exc:
            raised = exc.code
        check("W6", f"any other claim refusal ({code}) propagates", raised == code)
    terminated.clear()
    mixed = Reaper(
        [st(7, "P-1"), st(8, "p-2"), st(9, "p-1", claimed=True), st(10, " p-1")],
        {str(uuid.UUID(int=7)): st(7, "P-1")},
        [],
    )
    r = m.reap_expired(mixed, "byoc_kubernetes", terminate("CLEARED"), project_id="p-1")
    check(
        "W7",
        "with a project, only that exact project's leases are claimed or terminated",
        [e.lease_id for e in r.entries] == [str(uuid.UUID(int=9))] and mixed.claimed == [],
    )
    terminated.clear()
    r = m.reap_expired(
        Reaper(
            [st(7, "P-1"), st(8, "p-2", claimed=True)], {str(uuid.UUID(int=7)): st(7, "P-1")}, []
        ),
        "byoc_kubernetes",
        terminate("CLEARED"),
        project_id="P-1",
    )
    check(
        "W7",
        "an exact odd project spelling matches",
        [e.lease_id for e in r.entries] == [str(uuid.UUID(int=7))],
    )
    r = m.reap_expired(
        Reaper(
            [st(7, "P-1"), st(8, "p-2", claimed=True)], {str(uuid.UUID(int=7)): st(7, "P-1")}, []
        ),
        "byoc_kubernetes",
        terminate("CLEARED"),
    )
    check(
        "W7",
        "without a project, every lease of the provider is reaped",
        len(r.entries) == 2 and r.provider == "byoc_kubernetes",
    )
    check(
        "W8",
        "LAST_STATES is the codec's",
        m.LAST_STATES is codec.LAST_STATES
        and str(m.LeaseLost("x")) == "x"
        and str(m.HeartbeatRefused("y")) == "y",
    )


# ---------------------------------------------------------------------------------------------
# C: the CLI verbs
# ---------------------------------------------------------------------------------------------


class CliStore:
    def __init__(
        self,
        facts: Any = None,
        answer: Any = "ok",
        settings: Any = None,
        expired: list[Any] | None = None,
    ) -> None:
        self.facts = facts or SimpleNamespace(
            provider="local_nvidia", resource_id=None, holder_ref="holder-1", fencing_epoch=7
        )
        self.answer = answer
        self.settings = settings or store.HeartbeatSettings(15, 45)
        self.tokens: list[str] = []
        self.asked: list[Any] = []
        self.stopped = expired or []
        self.claims: list[Any] = []

    def lease(self, lease_id: Any) -> Any:
        self.asked.append(lease_id)
        if isinstance(self.facts, BaseException):
            raise self.facts
        return self.facts

    def beat(self, tok: str) -> Any:
        self.tokens.append(tok)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    def expired(self, provider: str) -> list[Any]:
        self.asked.append(provider)
        return self.stopped

    def unbeaten(self, provider: str) -> list[str]:
        return ["u-9"]

    def claim(self, lease_id: Any, provider: str) -> Any:
        self.claims.append((lease_id, provider))
        return next(s for s in self.stopped if s.lease_id == str(lease_id))


def run_cli(
    argv: list[str],
    *,
    hb_store: Any = None,
    key: Any = KEY,
    byoc: Any = None,
    verified: Any = None,
    live: Any = "LIVE-SCOPE",
    lease_scopes: dict[str, str] | None = None,
    store_configured: bool = True,
) -> tuple[int, Any, str, dict[str, Any]]:
    seen: dict[str, Any] = {"stores": [], "records": [], "runs": [], "providers": [], "scopes": []}

    def hb_factory(environ: Any, org: Any, server_key: Any) -> Any:
        seen["stores"].append((org, server_key))
        return hb_store

    def records(environ: Any, org: Any, scope: str) -> Any:
        seen["records"].append((org, scope))
        return "RECORDS"

    def verified_run(port: Any, recs: Any, request: Any, **kw: Any) -> Any:
        seen["runs"].append((port, recs, request))
        return verified or vt.TerminationResult(
            status="CLEARED", code="verified_absent", attempts=1
        )

    class FakeByoc:
        def __init__(self, **kwargs: Any) -> None:
            seen["providers"].append(kwargs)
            self.status = byoc

        def get_status_now(self, lease_id: str) -> Any:
            seen["status_for"] = lease_id
            return self.status

        @property
        def lease_store_configured(self) -> bool:
            return store_configured

        def cluster_scope_now(self) -> Any:
            return live

        def lease_scope_now(self, lease_id: str, scope: str) -> str:
            seen["scopes"].append((lease_id, scope))
            return (lease_scopes or {}).get(lease_id, "match")

    patches = {
        "HEARTBEAT_STORE": hb_factory,
        "BYOC_IDENTITY_KEY": lambda environ: key,
        "RECONCILIATION_STORE": records,
        "_verified_run": verified_run,
        "LEASE_STORE": lambda environ, org: "LEASE_STORE",
        "BYOCKubernetesProvider": FakeByoc,
        "KUBECTL_FACTORY": lambda context: ("KUBECTL", context),
        "BYOC_JOB_LEASES": lambda environ, org: ("JOB_LEASES", org),
    }
    saved = {name: getattr(cli, name) for name in patches}
    out, err = io.StringIO(), io.StringIO()
    try:
        for name, value in patches.items():
            setattr(cli, name, value)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv, {})
    finally:
        for name, value in saved.items():
            setattr(cli, name, value)
    try:
        payload: Any = json.loads(out.getvalue())
    except ValueError:
        payload = None
    return rc, payload, err.getvalue(), seen


BEAT_LOCAL = [
    "device-lease",
    "heartbeat",
    "--organization-id",
    str(ORG),
    "--project-id",
    str(PROJECT),
    "--job-id",
    str(JOB),
    "--lease-id",
    str(LEASE),
    "--worker-id",
    "worker-1",
    "--state",
    "running",
]
SCOPE = [
    "--context",
    "kind-x",
    "--namespace",
    "tenant-a",
    "--organization-id",
    str(ORG),
    "--project-id",
    str(PROJECT),
]
BEAT_BYOC = [
    "byoc-kubernetes",
    "heartbeat",
    *SCOPE,
    "--job-id",
    str(JOB),
    "--lease-id",
    KUBE,
    "--worker-id",
    "worker-1",
    "--lease-record-id",
    str(LEASE),
]


def job_status(state: str) -> Any:
    return KubernetesJobStatus(
        provider="byoc_kubernetes",
        status="STATUS",
        lease_id=KUBE,
        job_name="j",
        job_uid="u",
        state=state,
        active=1,
        ready=1,
        succeeded=0,
        failed=0,
        start_time=None,
        completion_time=None,
        observed_at="t",
    )


def part_c() -> None:
    parser = cli._parser()
    args = parser.parse_args(BEAT_LOCAL)
    check(
        "C1",
        "device-lease heartbeat runs under its own handler",
        args.handler is cli._heartbeat_command and args.lease_run is cli._lease_heartbeat,
    )
    reap = parser.parse_args(["device-lease", "reap-expired", "--organization-id", str(ORG)])
    check(
        "C1",
        "reap-expired has the verified-termination limits",
        reap.handler is cli._heartbeat_command
        and reap.lease_run is cli._lease_reap
        and (reap.max_attempts, reap.deadline_seconds)
        == (vt.DEFAULT_MAX_ATTEMPTS, vt.DEFAULT_DEADLINE_SECONDS),
    )
    b = parser.parse_args(BEAT_BYOC)
    check(
        "C1",
        "byoc-kubernetes heartbeat / reap-expired run under the same handler",
        b.handler is cli._heartbeat_command
        and b.byoc_run is cli._byoc_heartbeat
        and parser.parse_args(["byoc-kubernetes", "reap-expired", *SCOPE]).byoc_run
        is cli._byoc_reap,
    )
    check(
        "C1",
        "the existing verbs keep their handlers",
        parser.parse_args(
            ["device-lease", "status", "--organization-id", str(ORG), "--lease-id", str(LEASE)]
        ).handler
        is cli._device_lease
        and parser.parse_args(["byoc-kubernetes", "status", *SCOPE, "--lease-id", "x"]).handler
        is cli._byoc_kubernetes,
    )
    check(
        "C1",
        "logs keeps --limit-bytes, status does not take it",
        parser.parse_args(
            ["byoc-kubernetes", "logs", *SCOPE, "--lease-id", "x", "--limit-bytes", "9"]
        ).limit_bytes
        == 9
        and cli.main(
            ["byoc-kubernetes", "status", *SCOPE, "--lease-id", "x", "--limit-bytes", "9"], {}
        )
        == cli.EXIT_USAGE,
    )
    check(
        "C1",
        "an unknown state is a usage error",
        cli.main([*BEAT_LOCAL[:-1], "done"], {}) == cli.EXIT_USAGE,
    )

    st = CliStore()
    rc, out, err, seen = run_cli(BEAT_LOCAL, hb_store=st)
    sent = codec.verify_heartbeat(st.tokens[0], KEY) if st.tokens else None
    check(
        "C2",
        f"device-lease heartbeat: exit 0, ACCEPTED ({rc} {out} {err[-200:]})",
        rc == cli.EXIT_SUPPORTED
        and out is not None
        and out["status"] == "ACCEPTED"
        and out["lease_id"] == str(LEASE),
    )
    check(
        "C2",
        "the beat carries the STORED holder and epoch, the arguments' ids and the state",
        sent is not None
        and (sent.holder_ref, sent.fencing_epoch, sent.provider) == ("holder-1", 7, "local_nvidia")
        and (
            sent.organization_id,
            sent.project_id,
            sent.job_id,
            sent.lease_id,
            sent.worker_id,
            sent.last_state,
        )
        == (ORG, PROJECT, JOB, LEASE, "worker-1", "running"),
    )
    check(
        "C2",
        "valid_until uses the server's expiry from the store",
        sent is not None and sent.valid_until - sent.sent_at == timedelta(seconds=45),
    )
    check(
        "C2",
        "the store is built for the organization with the server key; the lease is read by id",
        seen["stores"] == [(ORG, KEY)] and st.asked == [LEASE],
    )
    for name, store_obj, key, expected in (
        ("no identity key", CliStore(), None, ("REFUSED", "key_not_configured")),
        ("no heartbeat store", None, KEY, ("REFUSED", "heartbeat_store_not_configured")),
        (
            "an unknown lease",
            CliStore(facts=wh.HeartbeatRefused("lease_not_found")),
            KEY,
            ("REFUSED", "lease_not_found"),
        ),
        (
            "a BYOC lease named as a device",
            CliStore(
                facts=SimpleNamespace(
                    provider="byoc_kubernetes", resource_id=None, holder_ref="h", fencing_epoch=7
                )
            ),
            KEY,
            ("REFUSED", "lease_not_found"),
        ),
        (
            "a device lease with a resource id",
            CliStore(
                facts=SimpleNamespace(
                    provider="local_nvidia", resource_id="r", holder_ref="h", fencing_epoch=7
                )
            ),
            KEY,
            ("REFUSED", "lease_not_found"),
        ),
        (
            "a fenced store answer",
            CliStore(answer=wh.HeartbeatRefused("stale_epoch")),
            KEY,
            ("LEASE_LOST", "stale_epoch"),
        ),
    ):
        rc, out, _, seen = run_cli(BEAT_LOCAL, hb_store=store_obj, key=key)
        check(
            "C2",
            f"{name}: exit 3, {expected}",
            rc == cli.EXIT_BLOCKED and out == {"status": expected[0], "code": expected[1]},
        )
        if key is None:
            check("C2", "...and no store is built without a key", seen["stores"] == [])
    rc, out, _, _ = run_cli(BEAT_LOCAL, hb_store=CliStore(answer=RuntimeError("down")))
    check(
        "C2",
        "a missed beat exits 3 with MISSED",
        rc == cli.EXIT_BLOCKED
        and out is not None
        and out["status"] == "MISSED"
        and out["code"] == "store_unavailable",
    )
    for flag in ("--organization-id", "--project-id", "--job-id", "--lease-id"):
        argv = list(BEAT_LOCAL)
        argv[argv.index(flag) + 1] = argv[argv.index(flag) + 1].upper()
        rc, out, err, _ = run_cli(argv, hb_store=CliStore())
        check(
            "C2",
            f"a non-canonical {flag} is a usage error",
            rc == cli.EXIT_USAGE and out is None and "USAGE_ERROR" in err,
        )
    calls: list[Any] = []
    saved_from = binding_mod.SqlHeartbeatStore.from_environment
    try:
        target: Any = binding_mod.SqlHeartbeatStore

        def fake_from_environment(cls: Any, env: Any, org: Any, **kw: Any) -> str:
            calls.append((env, org, kw))
            return "BUILT"

        target.from_environment = classmethod(fake_from_environment)
        none = cli._sql_heartbeat_store({}, ORG, KEY)
        built = cli._sql_heartbeat_store({"SOVRA_DATABASE_URL": "u"}, ORG, KEY)
    finally:
        target.from_environment = saved_from
    check("C3", "without a database there is no heartbeat store", none is None)
    check(
        "C3",
        "with one, the binding is built with the key and a heartbeat- request id",
        built == "BUILT"
        and len(calls) == 1
        and calls[0][1] == ORG
        and calls[0][2]["server_key"] == KEY
        and calls[0][2]["request_id"].startswith("heartbeat-")
        and len(calls[0][2]["request_id"]) == len("heartbeat-") + 36,
    )
    check(
        "C3",
        "the module's default factories are the real ones",
        cli.HEARTBEAT_STORE is cli._sql_heartbeat_store and cli.LEASE_STORE is cli._sql_lease_store,
    )

    # --- local reap ---
    stopped = [
        SimpleNamespace(
            lease_id=str(LEASE),
            project_id=str(PROJECT),
            job_id=str(JOB),
            holder_ref="holder-1",
            fencing_epoch=7,
            resource_id=None,
            claimed=False,
        )
    ]
    st = CliStore(expired=stopped)
    rc, out, err, seen = run_cli(
        [
            "device-lease",
            "reap-expired",
            "--organization-id",
            str(ORG),
            "--max-attempts",
            "2",
            "--deadline-seconds",
            "30",
        ],
        hb_store=st,
    )
    req = seen["runs"][0][2] if seen["runs"] else None
    check(
        "C4",
        f"device-lease reap-expired: exit 0, REAPED ({rc} {err[-200:]})",
        rc == cli.EXIT_SUPPORTED
        and out is not None
        and out["status"] == "REAPED"
        and out["unbeaten"] == ["u-9"],
    )
    check(
        "C4",
        "the reap store is built without a key; the records under the local scope",
        seen["stores"] == [(ORG, None)]
        and seen["records"] == [(ORG, cli._local_scope())]
        and st.claims == [(LEASE, "local_nvidia")],
    )
    check(
        "C4",
        "the termination request is the stopped lease, its holder, the limits, a reap- request id",
        req is not None
        and (
            req.organization_id,
            req.project_id,
            req.job_id,
            req.lease_id,
            req.provider,
            req.holder_ref,
            req.fencing_epoch,
        )
        == (str(ORG), str(PROJECT), str(JOB), str(LEASE), "local_nvidia", "holder-1", 7)
        and (req.max_attempts, req.deadline_seconds) == (2, 30.0)
        and req.request_id.startswith("reap-")
        and len(req.request_id) == 5 + 36
        and seen["runs"][0][1] == "RECORDS",
    )
    rc, out, _, _ = run_cli(
        ["device-lease", "reap-expired", "--organization-id", str(ORG)],
        hb_store=CliStore(expired=list(stopped)),
        verified=vt.TerminationResult(
            status="RECONCILIATION_REQUIRED",
            code="attempts_exhausted",
            attempts=3,
            pending_charges_open=True,
        ),
    )
    check(
        "C4",
        "an unverified termination exits 3, RECONCILIATION_REQUIRED",
        rc == cli.EXIT_BLOCKED and out is not None and out["status"] == "RECONCILIATION_REQUIRED",
    )
    rc, out, _, _ = run_cli(
        ["device-lease", "reap-expired", "--organization-id", str(ORG)], hb_store=None
    )
    check(
        "C4",
        "no heartbeat store: exit 3, REFUSED",
        rc == cli.EXIT_BLOCKED
        and out == {"status": "REFUSED", "code": "heartbeat_store_not_configured"},
    )
    rc, out, err, _ = run_cli(
        ["device-lease", "reap-expired", "--organization-id", str(ORG), "--max-attempts", "0"],
        hb_store=CliStore(),
    )
    check(
        "C4",
        "out-of-bounds limits are a usage error",
        rc == cli.EXIT_USAGE and "USAGE_ERROR" in err,
    )

    # --- BYOC heartbeat ---
    byoc_facts = SimpleNamespace(
        provider="byoc_kubernetes", resource_id=KUBE, holder_ref="holder-b", fencing_epoch=11
    )
    st = CliStore(facts=byoc_facts)
    rc, out, err, seen = run_cli(BEAT_BYOC, hb_store=st, byoc=job_status("pending"))
    sent = codec.verify_heartbeat(st.tokens[0], KEY) if st.tokens else None
    prov = seen["providers"][0] if seen["providers"] else {}
    check(
        "C5",
        f"byoc heartbeat after a verified read-back: exit 0 ({rc} {err[-200:]})",
        rc == cli.EXIT_SUPPORTED and out is not None and out["status"] == "ACCEPTED",
    )
    check(
        "C5",
        "the Job's own lease id is read back; the beat is the record's lease and the mapped state",
        seen.get("status_for") == KUBE
        and sent is not None
        and (sent.lease_id, sent.provider, sent.holder_ref, sent.fencing_epoch, sent.last_state)
        == (LEASE, "byoc_kubernetes", "holder-b", 11, "starting"),
    )
    check(
        "C5",
        "the provider: no job leases and the identity key for a beat; the scope as given",
        prov.get("job_leases") is None
        and prov.get("identity_key") == KEY
        and prov.get("admission") is None
        and prov.get("kubectl") == ("KUBECTL", "kind-x")
        and (prov.get("organization_id"), prov.get("project_id"), prov.get("namespace"))
        == (str(ORG), str(PROJECT), "tenant-a")
        and prov.get("gpu_toleration_keys") == ("nvidia.com/gpu",)
        and prov.get("controls") is cli.BYOC_CONTROLS
        and prov.get("events") is cli._event_to_stderr,
    )
    _, _, _, seen = run_cli(
        [*BEAT_BYOC, "--gpu-toleration-key", "a", "--gpu-toleration-key", "b"],
        hb_store=CliStore(facts=byoc_facts),
        byoc=job_status("running"),
    )
    check(
        "C5",
        "toleration keys are passed through",
        seen["providers"][0]["gpu_toleration_keys"] == ("a", "b"),
    )
    status: Any
    for label, status, want in (
        ("a finished Job", job_status("succeeded"), "job_finished"),
        ("a Job the provider cannot see", SimpleNamespace(code="job_not_found"), "job_not_found"),
        ("a blocked read-back", SimpleNamespace(code="cluster_unreachable"), "cluster_unreachable"),
        ("a read-back with no code", object(), "job_not_found"),
    ):
        st = CliStore(facts=byoc_facts)
        rc, out, _, _ = run_cli(BEAT_BYOC, hb_store=st, byoc=status)
        check(
            "C5",
            f"{label}: exit 3, no beat, {want}",
            rc == cli.EXIT_BLOCKED
            and out == {"status": "REFUSED", "code": want}
            and st.tokens == []
            and st.asked == [],
        )
    for name, facts in (
        (
            "another Job's lease record",
            SimpleNamespace(
                provider="byoc_kubernetes", resource_id="other", holder_ref="h", fencing_epoch=1
            ),
        ),
        (
            "a device lease",
            SimpleNamespace(
                provider="local_nvidia", resource_id=KUBE, holder_ref="h", fencing_epoch=1
            ),
        ),
    ):
        rc, out, _, _ = run_cli(
            BEAT_BYOC, hb_store=CliStore(facts=facts), byoc=job_status("running")
        )
        check(
            "C5",
            f"{name}: lease_not_found",
            rc == cli.EXIT_BLOCKED and out == {"status": "REFUSED", "code": "lease_not_found"},
        )
    rc, out, _, _ = run_cli(
        BEAT_BYOC, hb_store=CliStore(facts=byoc_facts), byoc=job_status("running"), key=None
    )
    check(
        "C5",
        "no identity key: REFUSED key_not_configured",
        rc == cli.EXIT_BLOCKED and out == {"status": "REFUSED", "code": "key_not_configured"},
    )
    rc, out, _, _ = run_cli(BEAT_BYOC, hb_store=None, byoc=job_status("running"))
    check(
        "C5",
        "no heartbeat store: REFUSED",
        out == {"status": "REFUSED", "code": "heartbeat_store_not_configured"},
    )

    # --- BYOC reap (FTF-0808-P2-F1 scope rules) ---
    mine = SimpleNamespace(
        lease_id=str(LEASE),
        project_id=str(PROJECT),
        job_id=str(JOB),
        holder_ref="holder-b",
        fencing_epoch=11,
        resource_id=KUBE,
        claimed=True,
    )
    theirs = SimpleNamespace(
        lease_id=str(JOB),
        project_id=str(ORG_B),
        job_id=str(JOB),
        holder_ref="h",
        fencing_epoch=12,
        resource_id="kube-2",
        claimed=True,
    )
    reap_byoc = ["byoc-kubernetes", "reap-expired", *SCOPE]
    rc, out, err, seen = run_cli(reap_byoc, hb_store=CliStore(expired=[mine, theirs]))
    req = seen["runs"][0][2] if seen["runs"] else None
    check(
        "C6",
        f"byoc reap-expired: exit 0, only this project's lease ({rc} {err[-200:]})",
        rc == cli.EXIT_SUPPORTED
        and len(seen["runs"]) == 1
        and out is not None
        and [e["lease_id"] for e in out["entries"]] == [str(LEASE)],
    )
    check(
        "C6",
        "the request names the Job's own lease id, no holder, the BYOC provider",
        req is not None
        and (req.lease_id, req.holder_ref, req.provider, req.project_id)
        == (KUBE, None, "byoc_kubernetes", str(PROJECT)),
    )
    check(
        "C6",
        "the records are under the LIVE cluster scope; the stored scope of the Job's lease is checked first",
        seen["records"] == [(ORG, "LIVE-SCOPE")] and seen["scopes"] == [(KUBE, "LIVE-SCOPE")],
    )
    check(
        "C6",
        "the provider has the job leases and the key",
        seen["providers"][0]["job_leases"] == ("JOB_LEASES", ORG)
        and seen["providers"][0]["identity_key"] == KEY,
    )
    for scope, want in (
        ("mismatch", "reconciliation_scope_mismatch"),
        ("unverified", cli.SCOPE_UNVERIFIED),
        ("unknown", cli.LEASE_STORE_UNAVAILABLE),
    ):
        rc, out, _, seen = run_cli(
            reap_byoc, hb_store=CliStore(expired=[mine]), lease_scopes={KUBE: scope}
        )
        entry = (out or {}).get("entries", [{}])[0]
        check(
            "C6",
            f"a {scope} lease scope is refused {want} before any termination (exit 3)",
            rc == cli.EXIT_BLOCKED
            and seen["runs"] == []
            and (entry.get("status"), entry.get("code")) == ("REFUSED", want)
            and out["status"] == "RECONCILIATION_REQUIRED",
        )
    rc, out, _, seen = run_cli(
        reap_byoc, hb_store=CliStore(expired=[mine]), lease_scopes={KUBE: "absent"}
    )
    check(
        "C6",
        "an absent lease (already released elsewhere) still goes to verified termination",
        rc == cli.EXIT_SUPPORTED and len(seen["runs"]) == 1,
    )
    rc, out, _, seen = run_cli(
        reap_byoc, hb_store=CliStore(expired=[mine]), live=SimpleNamespace(code="x")
    )
    check(
        "C6",
        "an unreadable cluster identity refuses the whole reap before any claim",
        rc == cli.EXIT_BLOCKED
        and out == {"status": "REFUSED", "code": cli.CLUSTER_IDENTITY_UNAVAILABLE}
        and seen["runs"] == []
        and seen["stores"] == [],
    )
    rc, out, _, seen = run_cli(reap_byoc, hb_store=CliStore(expired=[mine]), store_configured=False)
    check(
        "C6",
        "without a lease store the reap is refused (no cluster call)",
        rc == cli.EXIT_BLOCKED
        and out == {"status": "REFUSED", "code": cli.STORE_NOT_CONFIGURED}
        and seen["runs"] == [],
    )
    rc, out, _, seen = run_cli(
        ["device-lease", "reap-expired", "--organization-id", str(ORG)],
        hb_store=CliStore(
            expired=[
                SimpleNamespace(
                    lease_id=str(LEASE),
                    project_id=str(PROJECT),
                    job_id=str(JOB),
                    holder_ref="holder-1",
                    fencing_epoch=7,
                    resource_id=None,
                    claimed=True,
                )
            ]
        ),
    )
    check(
        "C6",
        "the local reap has no scope pre-check",
        rc == cli.EXIT_SUPPORTED and seen["scopes"] == [] and len(seen["runs"]) == 1,
    )
    argv = list(reap_byoc)
    argv[argv.index("--project-id") + 1] = str(PROJECT).upper()
    rc, _, err, _ = run_cli(argv, hb_store=CliStore())
    check(
        "C6",
        "a non-canonical project is a usage error",
        rc == cli.EXIT_USAGE and "USAGE_ERROR" in err,
    )
    rc, out, _, _ = run_cli(["device-lease", "heartbeat", *BEAT_LOCAL[2:]], hb_store=CliStore())
    check(
        "C7",
        "HeartbeatRefusal.to_dict is exactly status and code",
        cli.HeartbeatRefusal("REFUSED", "x").to_dict() == {"status": "REFUSED", "code": "x"}
        and cli.HeartbeatRefusal("A", "b").ok is False
        and rc == 0,
    )


# ---------------------------------------------------------------------------------------------
# H: the supervisor hook (real child processes, no GPU)
# ---------------------------------------------------------------------------------------------


def far() -> float:
    return time.monotonic() + 3600.0


def run_child(
    argv: list[str], seconds: float, hook: Any = None, record: Any = None
) -> tuple[Any, float]:
    """`supervisor._run_child` on a real process group, with or without the heartbeat set."""
    work = Path(tempfile.mkdtemp(prefix="ftf0802-h-"))
    if hook is not None and len(hook) == 2:
        hook = (*hook, far)
    token = wh.RUN_HEARTBEAT.set(hook)
    recorded = wh.RUN_TRAINER_RECORD.set(record)
    started = time.monotonic()
    try:
        result: Any = sup._run_child(
            argv,
            environment={"PATH": os.environ.get("PATH", "")},
            cwd=work,
            log_path=work / "log",
            seconds=seconds,
        )
    except sup.AxolotlRunError as exc:
        result = exc
    finally:
        wh.RUN_TRAINER_RECORD.reset(recorded)
        wh.RUN_HEARTBEAT.reset(token)
    return result, time.monotonic() - started


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie is dead for our purposes
        with open(f"/proc/{pid}/stat") as handle:
            return handle.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


def part_h(m: Any = wh) -> None:
    result, took = run_child(["sh", "-c", "exit 3"], 30.0)
    check(
        "H1",
        "without the heartbeat the supervisor waits as before (exit code, no beat)",
        isinstance(result, tuple) and result[0] == 3 and took < 5,
    )
    beats: list[float] = []

    def ok() -> bool:
        beats.append(time.monotonic())
        return True

    result, took = run_child(["sh", "-c", "sleep 1.1; exit 0"], 30.0, (ok, 0.25))
    check(
        "H2",
        f"with the heartbeat the trainer runs to its exit and is beaten every period ({len(beats)} beats)",
        isinstance(result, tuple) and result[0] == 0 and 3 <= len(beats) <= 5 and took < 5,
    )
    pidfile = Path(tempfile.mkdtemp(prefix="ftf0802-pid-")) / "grandchild"
    calls: list[int] = []

    def lost() -> bool:
        calls.append(1)
        return len(calls) < 2

    result, took = run_child(
        ["sh", "-c", f"sleep 30 & echo $! > {pidfile}; sleep 30"], 60.0, (lost, 0.2)
    )
    grandchild = int(pidfile.read_text().strip()) if pidfile.exists() else -1
    check(
        "H3",
        f"a lost lease ends the run failed lease_lost, at the second beat ({result!r}, {len(calls)} beats, {took:.1f}s)",
        isinstance(result, sup.AxolotlRunError)
        and (result.code, result.state) == ("lease_lost", sup.STATE_FAILED)
        and len(calls) == 2
        and took < 5,
    )
    check(
        "H3",
        "lease_lost is one of the supervisor's declared run error codes",
        "lease_lost" in sup.AXOLOTL_RUN_ERROR_CODES,
    )
    time.sleep(0.2)
    check(
        "H3",
        "...and the whole process group is killed (the trainer's own child too)",
        grandchild > 0 and not alive(grandchild),
    )
    beats.clear()
    result, took = run_child(["sh", "-c", "sleep 30"], 0.7, (ok, 0.25))
    check(
        "H4",
        f"the wall-clock budget still holds with the heartbeat ({result!r}, {took:.1f}s)",
        isinstance(result, sup.AxolotlRunError)
        and result.code == "time_limit_exceeded"
        and 0.6 <= took < 3
        and 1 <= len(beats) <= 3,
    )
    beats.clear()
    result, took = run_child(["sh", "-c", "sleep 30"], 0.5, (ok, 10.0))
    check(
        "H4",
        f"a beat period longer than the budget does not stretch it ({took:.1f}s)",
        isinstance(result, sup.AxolotlRunError)
        and result.code == "time_limit_exceeded"
        and took < 3
        and beats == [],
    )
    result, took = run_child(["sh", "-c", "sleep 30"], 0.0, (ok, 0.25))
    check(
        "H4",
        "a spent budget times out at once",
        isinstance(result, sup.AxolotlRunError)
        and result.code == "time_limit_exceeded"
        and took < 2,
    )

    # beating(): the heartbeater's beats through the supervisor's hook
    port = Port("ok", RuntimeError("down"), wh.HeartbeatRefused("lease_reaped"))
    hb = m.Heartbeater(
        lb(),
        lease_key(),
        port,
        interval_seconds=7,
        expiry_seconds=90,
        monotonic=Clock(0.0),
        wall=lambda: T0,
    )
    check("H5", "outside beating() no heartbeat is set", m.RUN_HEARTBEAT.get() is None)
    with m.beating(hb, "checkpointing"):
        hook = m.RUN_HEARTBEAT.get()
        answers = [hook[0](), hook[0](), hook[0]()] if hook else []
    check(
        "H5",
        "inside beating() the hook beats on the heartbeater's interval",
        hook is not None and hook[1] == 7.0 and type(hook[1]) is float and hook[2] == hb.deadline,
    )
    check(
        "H5",
        "accepted and missed beats keep the trainer running; a lost lease stops it",
        answers == [True, True, False],
    )
    check(
        "H5",
        "the beats carry the given state",
        [codec.verify_heartbeat(t, KEY).last_state for t in port.tokens] == ["checkpointing"] * 3,
    )
    check("H5", "after the block the hook is unset again", m.RUN_HEARTBEAT.get() is None)
    try:
        with m.beating(hb):
            raise KeyError("boom")
    except KeyError:
        pass
    check("H5", "...also when the block raises", m.RUN_HEARTBEAT.get() is None)
    port2 = Port()
    hb2 = m.Heartbeater(
        lb(),
        lease_key(),
        port2,
        interval_seconds=30,
        expiry_seconds=90,
        monotonic=Clock(0.0),
        wall=lambda: T0,
    )
    with m.beating(hb2):
        m.RUN_HEARTBEAT.get()[0]()
    check(
        "H5",
        "the default state is running",
        codec.verify_heartbeat(port2.tokens[0], KEY).last_state == "running"
        and hb2.interval_seconds == 30,
    )


# ---------------------------------------------------------------------------------------------
# M: the migration (offline)
# ---------------------------------------------------------------------------------------------


class OpRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any, Any]] = []

    def __getattr__(self, name: str) -> Any:
        return lambda *args, **kwargs: self.calls.append((name, args, kwargs))


def migration(fn: str) -> tuple[Any, list[tuple[str, Any, Any]]]:
    spec = importlib.util.spec_from_file_location("mig0802", MIGRATION)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    recorder = OpRecorder()
    module.op = recorder
    getattr(module, fn)()
    return module, recorder.calls


def part_m() -> None:
    module, up = migration("upgrade")
    sqls = [args[0] for name, args, _ in up if name == "execute"]
    check(
        "M1",
        "revision and parent pin the chain (0056 on 0055)",
        (module.revision, module.down_revision)
        == ("0056_compute_lease_heartbeats", "0055_serving_deployments"),
    )
    check(
        "M1",
        "one table, two indexes",
        [args[0] for name, args, _ in up if name == "create_table"] == ["compute_lease_heartbeats"]
        and [args[0] for name, args, _ in up if name == "create_index"]
        == [
            "ix_compute_lease_heartbeats_organization_id",
            "ix_compute_lease_heartbeats_unreaped_expiry",
        ],
    )
    guard = module.GUARD_SQL
    check(
        "M1",
        "the guard is created first, then its trigger on INSERT OR UPDATE",
        sqls[0] == guard
        and sqls[1]
        == "CREATE TRIGGER compute_lease_heartbeats_guard BEFORE INSERT OR UPDATE ON compute_lease_heartbeats FOR EACH ROW EXECUTE FUNCTION compute_lease_heartbeats_guard()",
    )
    for fragment in (
        "FROM compute_device_leases WHERE id = NEW.lease_id;",
        "IF NOT FOUND OR l.organization_id IS DISTINCT FROM NEW.organization_id THEN RAISE EXCEPTION 'lease_heartbeat_lease_not_found' USING ERRCODE = '23514';",
        "IF OLD.reaped_at IS NOT NULL THEN RAISE EXCEPTION 'lease_heartbeat_reaped'",
        "OR NEW.fencing_epoch <> OLD.fencing_epoch OR NEW.worker_id <> OLD.worker_id THEN RAISE EXCEPTION 'lease_heartbeat_immutable'",
        "IF l.state <> 'active' THEN RAISE EXCEPTION 'lease_heartbeat_lease_not_active'",
        "OR l.fencing_epoch <> NEW.fencing_epoch THEN RAISE EXCEPTION 'lease_heartbeat_stale_epoch'",
        "IF now() >= l.acquired_at + make_interval(secs => NEW.expiry_seconds) THEN RAISE EXCEPTION 'lease_heartbeat_expired'",
        "IF now() >= OLD.expires_at THEN RAISE EXCEPTION 'lease_heartbeat_expired'",
        "IF NEW.seq <= OLD.seq THEN RAISE EXCEPTION 'lease_heartbeat_stale_seq'",
        "IF now() < OLD.expires_at THEN RAISE EXCEPTION 'lease_heartbeat_not_expired'",
        "NEW.received_at := OLD.received_at; NEW.expires_at := OLD.expires_at; NEW.reaped_at := now(); RETURN NEW;",
        "NEW.received_at := now(); NEW.expires_at := now() + make_interval(secs => NEW.expiry_seconds); RETURN NEW; END; $$ LANGUAGE plpgsql",
    ):
        check("M2", f"the guard holds: {fragment[:60]}", fragment in guard)
    check(
        "M2",
        "_raise renders a check-violation refusal",
        module._raise("x") == "RAISE EXCEPTION 'x' USING ERRCODE = '23514';",
    )
    check(
        "M3",
        "grants, RLS and the tenant policy",
        sqls[2:]
        == [
            'GRANT SELECT, INSERT ON compute_lease_heartbeats TO "sovra_app"',
            'GRANT UPDATE (seq, last_state, sent_at, valid_until, interval_seconds, expiry_seconds, beat_sha256, received_at, expires_at, reaped_at, reap_request_id) ON compute_lease_heartbeats TO "sovra_app"',
            "ALTER TABLE compute_lease_heartbeats ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE compute_lease_heartbeats FORCE ROW LEVEL SECURITY",
            "CREATE POLICY tenant_isolation ON compute_lease_heartbeats FOR ALL USING (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid) WITH CHECK (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid)",
        ],
    )
    _, down = migration("downgrade")
    check(
        "M4",
        "downgrade drops the policy, grant, trigger, function, indexes and table",
        [(name, args) for name, args, _ in down]
        == [
            ("execute", ("DROP POLICY IF EXISTS tenant_isolation ON compute_lease_heartbeats",)),
            ("execute", ('REVOKE ALL ON compute_lease_heartbeats FROM "sovra_app"',)),
            (
                "execute",
                (
                    "DROP TRIGGER IF EXISTS compute_lease_heartbeats_guard ON compute_lease_heartbeats",
                ),
            ),
            ("execute", ("DROP FUNCTION IF EXISTS compute_lease_heartbeats_guard()",)),
            ("drop_index", ("ix_compute_lease_heartbeats_unreaped_expiry",)),
            ("drop_index", ("ix_compute_lease_heartbeats_organization_id",)),
            ("drop_table", ("compute_lease_heartbeats",)),
        ],
    )


# ---------------------------------------------------------------------------------------------
# F: faults
# ---------------------------------------------------------------------------------------------


def load_copy(
    path: Path, patches: list[tuple[str, str]], name: str, share: dict[str, Any]
) -> ModuleType:
    source = path.read_text(encoding="utf-8")
    for old, new in patches:
        if source.count(old) != 1:
            raise AssertionError(f"{name}: patch occurs {source.count(old)} times: {old!r}")
        source = source.replace(old, new)
    module = ModuleType(f"fault_{name}")
    sys.modules[module.__name__] = module
    try:
        exec(compile(source, f"<{name}>", "exec"), module.__dict__)  # noqa: S102
    finally:
        del sys.modules[module.__name__]
    module.__dict__.update(share)
    return module


CODEC_FAULTS = [
    ("mac_not_compared", [("    if not hmac.compare_digest(mac, expected):\n", "    if False:\n")]),
    ("epoch_not_in_key", [("            str(_int(fencing_epoch, 1)).encode(),\n", "")]),
    ("any_encoding_accepted", [("    if _canonical(beat) != payload:\n", "    if False:\n")]),
]
STORE_FAULTS = [
    ("late_beat_revives", [("    if now >= row.expires_at:\n", "    if False:\n")]),
    (
        "epoch_not_checked",
        [
            (
                '        beat.fencing_epoch,\n    ):\n        raise _fail("stale_epoch")',
                '        lease.fencing_epoch,\n    ):\n        raise _fail("stale_epoch")',
            )
        ],
    ),
    (
        "tenant_not_checked",
        [("    if beat.organization_id != context.organization_id:\n", "    if False:\n")],
    ),
    (
        "reaped_beat_accepted",
        [
            (
                '    if row.reaped_at is not None:\n        raise _fail("lease_reaped")\n    if (row.worker_id',
                "    if (row.worker_id",
            )
        ],
    ),
]
WORKER_FAULTS = [
    (
        "fenced_treated_as_miss",
        [("            if refused.code in FENCED_CODES:\n", "            if False:\n")],
    ),
    (
        "beats_past_the_deadline",
        [
            (
                '        if now >= self.deadline():\n            raise LeaseLost("heartbeat_unconfirmed")\n        sent_at',
                '        if False:\n            raise LeaseLost("heartbeat_unconfirmed")\n        sent_at',
            )
        ],
    ),
    (
        "no_deadline_margin",
        [
            (
                "        return self._confirmed + self._expiry - self._interval\n",
                "        return self._confirmed + self._expiry\n",
            )
        ],
    ),
    (
        "other_project_reaped",
        [
            (
                "        if project_id is not None and stopped.project_id != project_id:\n",
                "        if False:\n",
            )
        ],
    ),
]


def run_parts(parts: list[Any], m: ModuleType) -> int:
    start = len(FAILURES)
    for part in parts:
        try:
            part(m)
        except Exception as exc:  # noqa: BLE001
            FAILURES.append(f"FAIL [{CID}-F] {part.__name__} raised {type(exc).__name__}: {exc}")
    caught = len(FAILURES) - start
    del FAILURES[start:]
    return caught


def part_f() -> None:
    for name, patches in CODEC_FAULTS:
        fault = load_copy(MODULE_CODEC, patches, name, {})
        check("F", f"fault {name} turns the suite RED", run_parts([part_k], fault) > 0)
    share = {
        "LeaseHeartbeatRow": store.LeaseHeartbeatRow,
        "HeartbeatSettings": store.HeartbeatSettings,
        "LeaseHeartbeatError": store.LeaseHeartbeatError,
        "AcceptedHeartbeat": store.AcceptedHeartbeat,
        "ExpiredLease": store.ExpiredLease,
        "LeaseFacts": store.LeaseFacts,
    }
    for name, patches in STORE_FAULTS:
        # The copy must not declare the ORM table a second time; the real mapped class is shared.
        fault = load_copy(
            MODULE_STORE,
            [("class LeaseHeartbeatRow(Base):", "class LeaseHeartbeatRow:"), *patches],
            name,
            share,
        )
        check("F", f"fault {name} turns the suite RED", run_parts([part_s], fault) > 0)
    for name, patches in WORKER_FAULTS:
        fault = load_copy(
            MODULE_WORKER,
            patches,
            name,
            {
                "HeartbeatRefused": wh.HeartbeatRefused,
                "LeaseLost": wh.LeaseLost,
                "LeaseBinding": wh.LeaseBinding,
                "BeatOutcome": wh.BeatOutcome,
                "ReapEntry": wh.ReapEntry,
            },
        )
        check("F", f"fault {name} turns the suite RED", run_parts([part_w], fault) > 0)


def main() -> None:
    part_k()
    part_g()
    part_s()
    part_b()
    part_w()
    part_c()
    part_h()
    part_m()
    part_f()
    if FAILURES:
        print(f"{CID} worker heartbeat proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} worker heartbeat proof: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
