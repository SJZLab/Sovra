# ruff: noqa: E501
"""FTF-1603-P1 -- the paused restore, without a database (its behaviour on PostgreSQL and SeaweedFS is
tests/integration/test_ftf_1603_p1_restore_holds.py and test_ftf_1603_p1_restore_automation.py).

  A  every effect-launching entry point reads the hold FIRST and, while the organization is paused,
     answers BLOCKED `effects_paused_after_restore` (exit 3) with nothing launched: `device-lease
     provision`, `training-job run` (and `prepare`), `byoc-kubernetes submit`, `serving start`,
     `serving register` and `run-development-suite` with a model route. A hold that cannot be read is
     BLOCKED `effect_hold_unreadable`. A released organization passes the gate, so the gate is not a
     blanket refusal. The commands that stop, read or clean up (`serving stop`, `device-lease
     terminate`, `byoc-kubernetes cancel`, ...) are never gated, and a suite without a route is not.
  B  the real default reader: with an unreachable database every gated entry point is BLOCKED
     `effect_hold_unreadable` (never a launch), and with no database there is no hold to read.
  C  the hold store: `assert_effects_released` raises for any unreleased hold and for none other,
     a duplicate hold is refused, a release needs a SHA-256, an unreadable database is
     `effect_hold_unreadable`.
  D  `scripts/restore_automation.py`: the order (clean target, tenants, operator role, database
     restore, holds for EVERY organization, then the object restore), a non-clean target, a role
     that cannot see every tenant or act as the operator and an unvalidated restore each refuse
     before anything is written or held, a failing object restore leaves the holds in place, an
     object backup for an unknown organization is refused before any write, and `status` reads
     every organization back.
  E  migration 0074 (offline SQL): the table, the guard, the grants (`sovra_app` SELECT only, no
     DELETE for anyone), ENABLE + FORCE row-level security with one tenant policy, and a downgrade that
     refuses while a hold is active.

Run: python3 tests/tasks/test_ftf_1603_p1.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api")]

from scripts import postgres_backup as pgb  # noqa: E402
from scripts import restore_automation as ra  # noqa: E402
from sqlalchemy.exc import IntegrityError, OperationalError  # noqa: E402
from workers import effect_gate  # noqa: E402
from workers.deploy import __main__ as deploy_main  # noqa: E402
from workers.evaluation import __main__ as evaluation_main  # noqa: E402
from workers.training import __main__ as training_main  # noqa: E402

from app.operations import effect_hold_store as eh  # noqa: E402

CRITERION = "FTF-1603-P1"
FAILURES: list[str] = []
PAUSED = "effects_paused_after_restore"
UNREADABLE = "effect_hold_unreadable"
ORG = uuid.uuid4()
PROJECT, JOB, LEASE, DEPLOYMENT, SUITE = (uuid.uuid4() for _ in range(5))
ENTRY_WINDOW = 3


def check(description: str, condition: object) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


class Tripwire:
    """Anything that would launch an effect: touching it at all is the failure."""

    touched: list[str] = []

    def __getattr__(self, name: str) -> Any:
        Tripwire.touched.append(name)
        raise AssertionError(f"launched: {name}")


@contextlib.contextmanager
def reader(behaviour: Callable[[Any, uuid.UUID], None]) -> Iterator[list[uuid.UUID]]:
    """Swap the gate's one seam; yields the organizations it was asked about."""
    asked: list[uuid.UUID] = []
    original = effect_gate.READER

    def read(environ: Any, organization_id: uuid.UUID) -> None:
        asked.append(organization_id)
        behaviour(environ, organization_id)

    effect_gate.READER = read
    try:
        yield asked
    finally:
        effect_gate.READER = original


def paused(_: Any, organization_id: uuid.UUID) -> None:
    raise eh.EffectsPaused(organization_id, (uuid.uuid4(),))


def unreadable(_: Any, __: uuid.UUID) -> None:
    raise eh.EffectHoldUnreadable


def released(_: Any, __: uuid.UUID) -> None:
    return None


def call(fn: Callable[[], Any]) -> tuple[Any, str, BaseException | None]:
    out = io.StringIO()
    err = io.StringIO()
    raised: BaseException | None = None
    result: Any = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            result = fn()
        except BaseException as exc:  # noqa: BLE001 -- what happens after the gate is not under test
            raised = exc
    return result, out.getvalue(), raised


def answer(stdout: str) -> dict[str, Any]:
    try:
        parsed = json.loads(stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ------------------------------------------------------------------------------ entry points


def lease_provision(tripwire: Any, env: dict[str, str] | None = None) -> Callable[[], Any]:
    return lambda: training_main.main(
        [
            "device-lease",
            "provision",
            "--organization-id",
            str(ORG),
            "--holder-ref",
            "holder",
            "--min-vram-gb",
            "8",
            "--min-free-storage-gb",
            "1",
        ],
        env or {},
        tripwire,
        tripwire,
    )


def lease_terminate(tripwire: Any) -> Callable[[], Any]:
    return lambda: training_main.main(
        [
            "device-lease",
            "status",
            "--organization-id",
            str(ORG),
            "--lease-id",
            str(LEASE),
        ],
        {},
        tripwire,
        tripwire,
    )


def job_args(command: str) -> list[str]:
    flags = [
        "--job-directory",
        "/nonexistent/job",
        "--inputs-sha256",
        "a" * 64,
        "--organization-id",
        str(ORG),
        "--project-id",
        str(PROJECT),
        "--job-id",
        str(JOB),
        "--lease-id",
        str(LEASE),
        "--holder-ref",
        "holder",
        "--worker-id",
        "worker",
        "--device",
        "cpu",
    ]
    return ["training-job", command, *flags]


def prepare_args() -> list[str]:
    return [
        "training-job",
        "prepare",
        "--organization-id",
        str(ORG),
        "--project-id",
        str(PROJECT),
        "--experiment-id",
        str(uuid.uuid4()),
        "--job-id",
        str(JOB),
        "--lease-id",
        str(LEASE),
        "--holder-ref",
        "holder",
        "--worker-id",
        "worker",
        "--artifact-bucket",
        "bucket",
        "--tenant-key-prefix",
        "prefix",
        "--device",
        "cpu",
    ]


def prepare_environment() -> dict[str, str]:
    """What `training-job prepare` validates before the gate: a work directory and the
    SOVRA_STORAGE_S3_* connection (never contacted)."""
    from workers.training.object_store_probe import ENV_VARS

    values = {var: "9000" if key == "port" else "x" for key, var in ENV_VARS.items()}
    values["SOVRA_TRAINING_WORK_DIR"] = tempfile.gettempdir()
    return values


def training_job(command: str, env: dict[str, str] | None = None) -> Callable[[], Any]:
    if command == "prepare":
        return lambda: training_main.main(prepare_args(), {**prepare_environment(), **(env or {})})
    return lambda: training_main.main(job_args(command), env or {})


def byoc(command: str, env: dict[str, str] | None = None) -> Callable[[], Any]:
    scope = [
        "--context",
        "ctx",
        "--namespace",
        "ns",
        "--organization-id",
        str(ORG),
        "--project-id",
        str(PROJECT),
    ]
    if command == "submit":
        rest = [
            "--service-account",
            "sa",
            "--job-label",
            "a=b",
            "--probe-image",
            "img@sha256:" + "1" * 64,
            "--allowed-egress",
            "h:1",
            "--denied-egress",
            "h:2",
            "--holder-ref",
            "holder",
            "--image",
            "img@sha256:" + "2" * 64,
            "--command-json",
            '["true"]',
            "--cpu-millicores",
            "1",
            "--memory-mib",
            "1",
            "--ephemeral-storage-mib",
            "1",
            "--gpu-count",
            "0",
            "--active-deadline-seconds",
            "60",
        ]
    else:
        rest = ["--lease-id", str(LEASE)]
    return lambda: training_main.main(["byoc-kubernetes", command, *scope, *rest], env or {})


def serving(command: str, tripwire: Any, env: dict[str, str] | None = None) -> Callable[[], Any]:
    scope = ["--organization-id", str(ORG), "--project-id", str(PROJECT)]
    if command == "start":
        rest = [
            "--model-version-id",
            str(uuid.uuid4()),
            "--deployment-key",
            "key",
            "--config",
            "/nonexistent/config.json",
        ]
    elif command == "register":
        rest = [
            "--deployment-id",
            str(DEPLOYMENT),
            "--connection-id",
            str(uuid.uuid4()),
            "--alias",
            "staging/x",
        ]
    else:
        rest = ["--deployment-id", str(DEPLOYMENT)]
    return lambda: deploy_main.main(
        ["serving", command, *scope, *rest],
        env or {},
        host=tripwire,
        lease_store=tripwire,
        store=tripwire,
        secrets_source=tripwire,
        object_store=tripwire,
        termination_facts=tripwire,
    )


def suite(with_route: bool, env: dict[str, str] | None = None) -> Callable[[], Any]:
    argv = [
        "run-development-suite",
        "--organization-id",
        str(ORG),
        "--project-id",
        str(PROJECT),
        "--suite-id",
        str(SUITE),
        "--model-version-id",
        str(uuid.uuid4()),
        "--adapter",
        "a",
        "--expected-source-fingerprint",
        "f",
        "--tenant-namespace",
        "n",
        "--bridge-run-id",
        "b",
        "--max-steps",
        "1",
        "--case-seconds",
        "1",
        "--run-seconds",
        "1",
        "--allowed-tool",
        "t",
    ]
    if with_route:
        argv += ["--model-route", "alias", "--gateway-connection-id", str(uuid.uuid4())]
    return lambda: evaluation_main.main(argv, env or {})


def entries(
    tripwire: Any, env: dict[str, str] | None = None
) -> list[tuple[str, Callable[[], Any]]]:
    return [
        ("device-lease provision", lease_provision(tripwire, env)),
        ("training-job run", training_job("run", env)),
        ("training-job prepare", training_job("prepare", env)),
        ("byoc-kubernetes submit", byoc("submit", env)),
        ("serving start", serving("start", tripwire, env)),
        ("serving register", serving("register", tripwire, env)),
        ("run-development-suite with a route", suite(True, env)),
    ]


def part_a_entry_points() -> None:
    for name, fn in entries(Tripwire()):
        Tripwire.touched.clear()
        with reader(paused) as asked:
            code, out, raised = call(fn)
        said = answer(out)
        check(
            f"A: {name} while paused: BLOCKED {PAUSED}, exit 3, one JSON answer, nothing launched",
            code == 3
            and raised is None
            and said == {"status": "BLOCKED", "code": PAUSED}
            and not Tripwire.touched
            and asked == [ORG],
        )
        with reader(unreadable):
            code, out, raised = call(fn)
        check(
            f"A: {name} with an unreadable hold: BLOCKED {UNREADABLE}, exit 3",
            code == 3
            and raised is None
            and answer(out) == {"status": "BLOCKED", "code": UNREADABLE},
        )
        with reader(released) as asked:
            code, out, raised = call(fn)
        check(
            f"A: {name} with the hold released passes the gate (asked once, about this organization)",
            asked == [ORG] and answer(out).get("code") not in (PAUSED, UNREADABLE),
        )
    for name, fn in (
        ("serving stop", serving("stop", Tripwire())),
        ("serving status", serving("status", Tripwire())),
        ("device-lease status", lease_terminate(Tripwire())),
        ("byoc-kubernetes status", byoc("status")),
        ("byoc-kubernetes cancel", byoc("cancel")),
        ("run-development-suite without a route", suite(False)),
    ):
        with reader(paused) as asked:
            code, out, raised = call(fn)
        check(
            f"A: {name} is not gated: a paused system can still stop, read and clean up",
            not asked and answer(out).get("code") != PAUSED,
        )


def part_b_default_reader() -> None:
    unreachable = {"SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@127.0.0.1:1/z?connect_timeout=2"}
    for name, fn in (
        (
            "device-lease provision",
            lambda: training_main.main(
                [
                    "device-lease",
                    "provision",
                    "--organization-id",
                    str(ORG),
                    "--holder-ref",
                    "holder",
                    "--min-vram-gb",
                    "8",
                    "--min-free-storage-gb",
                    "1",
                ],
                unreachable,
                Tripwire(),
                Tripwire(),
            ),
        ),
        ("training-job run", lambda: training_main.main(job_args("run"), unreachable)),
        ("byoc-kubernetes submit", lambda: _byoc_with_env("submit", unreachable)),
        (
            "serving start",
            lambda: deploy_main.main(
                [
                    "serving",
                    "start",
                    "--organization-id",
                    str(ORG),
                    "--project-id",
                    str(PROJECT),
                    "--model-version-id",
                    str(uuid.uuid4()),
                    "--deployment-key",
                    "k",
                    "--config",
                    "/nonexistent",
                ],
                unreachable,
                host=Tripwire(),
                lease_store=Tripwire(),
                store=Tripwire(),
            ),
        ),
    ):
        code, out, raised = call(fn)
        check(
            f"B: {name} with the default reader and an unreachable database: BLOCKED {UNREADABLE}",
            code == 3
            and raised is None
            and answer(out) == {"status": "BLOCKED", "code": UNREADABLE},
        )
    check(
        "B: with no database configured there is no hold to read (the gate returns)",
        effect_gate.refusal_code({}, ORG) is None,
    )


def _byoc_with_env(command: str, env: dict[str, str]) -> Any:
    args = byoc(command)
    saved = training_main.main
    try:
        training_main.main = lambda argv, environ=None, *a, **k: saved(argv, env, *a, **k)
        return args()
    finally:
        training_main.main = saved


# ------------------------------------------------------------------------------ the hold store


class FakeRows:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def scalars(self) -> FakeRows:
        return self

    def all(self) -> list[Any]:
        return self.rows

    def first(self) -> Any:
        return self.rows[0] if self.rows else None


def hold_row(*, released: bool, restore: uuid.UUID | None = None) -> Any:
    return SimpleNamespace(
        organization_id=ORG,
        restore_id=restore or uuid.uuid4(),
        backup_id="b-1",
        created_by="op",
        created_at=1,
        released_at=2 if released else None,
        released_by="op" if released else None,
        release_evidence_sha256="ab" * 32 if released else None,
    )


@contextlib.contextmanager
def store_rows(rows: list[Any]) -> Iterator[list[Any]]:
    ran: list[Any] = []
    original = eh.execute_tenant_scoped

    def execute(session: Any, organization_id: Any, statement: Any) -> Any:
        ran.append((organization_id, statement))
        return FakeRows(rows)

    eh.execute_tenant_scoped = execute
    try:
        yield ran
    finally:
        eh.execute_tenant_scoped = original


class FlushSession:
    def __init__(self, error: Exception | None = None) -> None:
        self.error, self.added = error, []

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def flush(self) -> None:
        if self.error:
            raise self.error

    def refresh(self, obj: Any) -> None:
        return None


def part_c_store() -> None:
    def gate(rows: list[Any]) -> str | None:
        with store_rows(rows) as ran:
            try:
                eh.assert_effects_released(Tripwire(), ORG)
            except eh.EffectsPaused as exc:
                return f"{exc.code}:{len(exc.restore_ids)}:{len(ran)}"
        return None

    check("C: no hold: the gate passes", gate([]) is None)
    check("C: only released holds: the gate passes", gate([hold_row(released=True)]) is None)
    check(
        "C: one unreleased hold among released ones: effects_paused_after_restore naming it once",
        gate([hold_row(released=True), hold_row(released=False)]) == f"{PAUSED}:1:1",
    )
    check(
        "C: two unreleased holds name both restores",
        gate([hold_row(released=False), hold_row(released=False)]) == f"{PAUSED}:2:1",
    )
    check(
        "C: the gate's refusal text is the stable code alone",
        str(eh.EffectsPaused(ORG, ())) == PAUSED and str(eh.EffectHoldUnreadable()) == UNREADABLE,
    )
    with store_rows([hold_row(released=True)]):
        views = eh.holds_of(Tripwire(), ORG)
    check(
        "C: holds_of shows the release (who, and the evidence digest)",
        len(views) == 1 and views[0].released and views[0].release_evidence_sha256 == "ab" * 32,
    )
    session = FlushSession()
    view = eh.place_hold(session, ORG, restore_id=JOB, backup_id="b-1", actor="op")
    check(
        "C: place_hold inserts one unreleased row for this organization and restore",
        len(session.added) == 1
        and session.added[0].organization_id == ORG
        and session.added[0].restore_id == JOB
        and session.added[0].created_by == "op"
        and not view.released,
    )
    try:
        eh.place_hold(
            FlushSession(IntegrityError("s", {}, Exception("dup"))),
            ORG,
            restore_id=JOB,
            backup_id="b",
            actor="op",
        )
        duplicate = None
    except eh.EffectsPaused as exc:
        duplicate = exc.restore_ids
    check("C: a hold already placed for the restore is refused as paused", duplicate == (JOB,))
    for bad in ("", "AB" * 32, "ab" * 31, "zz" * 32):
        try:
            eh.release_hold(Tripwire(), ORG, restore_id=JOB, actor="op", evidence_sha256=bad)
            refused = False
        except ValueError:
            refused = True
        check(
            f"C: a release with evidence {bad[:6]!r}... that is not a lower-case SHA-256 is refused",
            refused,
        )
    with store_rows([]):
        try:
            eh.release_hold(Tripwire(), ORG, restore_id=JOB, actor="op", evidence_sha256="ab" * 32)
            missing = None
        except ValueError as exc:
            missing = str(exc)
    check("C: releasing a hold that is not active is hold_not_active", missing == "hold_not_active")

    def broken_factory() -> Any:
        raise OperationalError("s", {}, Exception("down"))

    try:
        eh.assert_effects_released_from_environment({}, ORG, session_factory=broken_factory)
        code = None
    except eh.EffectHoldUnreadable as exc:
        code = exc.code
    check(
        "C: a database that cannot be reached is effect_hold_unreadable, never released",
        code == UNREADABLE,
    )
    check(
        "C: no SOVRA_DATABASE_URL: no hold to read",
        eh.assert_effects_released_from_environment({}, ORG) is None,
    )


# --------------------------------------------------------------------- restore_automation


class Calls:
    def __init__(self) -> None:
        self.order: list[str] = []


@contextlib.contextmanager
def orchestrator(
    *,
    clean: Exception | None = None,
    tenants: Exception | None = None,
    role: Exception | None = None,
    orgs: list[uuid.UUID] | None = None,
    place: Exception | None = None,
) -> Iterator[Calls]:
    calls = Calls()
    saved = (
        ra.assert_target_clean,
        ra.assert_sees_every_tenant,
        ra.assert_operator_role,
        ra._organizations,
        ra.place_holds,
    )

    def step(name: str, error: Exception | None) -> Callable[..., None]:
        def run(*_: Any, **__: Any) -> None:
            calls.order.append(name)
            if error:
                raise error

        return run

    organizations = [ORG] if orgs is None else orgs
    ra.assert_target_clean = step("clean", clean)
    ra.assert_sees_every_tenant = step("tenants", tenants)
    ra.assert_operator_role = step("role", role)

    def list_orgs(_: str) -> list[uuid.UUID]:
        calls.order.append("organizations")
        return organizations

    def place_holds(dsn: str, orgs_: Any, *, restore_id: uuid.UUID, backup_id: str) -> list[Any]:
        calls.order.append(f"holds:{len(list(orgs_))}")
        if place:
            raise place
        return [eh.EffectHold(o, restore_id, backup_id, False, None, None) for o in orgs_]

    ra._organizations = list_orgs  # type: ignore[assignment]
    ra.place_holds = place_holds  # type: ignore[assignment]
    try:
        yield calls
    finally:
        (
            ra.assert_target_clean,
            ra.assert_sees_every_tenant,
            ra.assert_operator_role,
            ra._organizations,
            ra.place_holds,
        ) = saved  # type: ignore[assignment]


def run_restore(
    calls: Calls,
    *,
    validated: bool = True,
    objects: Any = None,
    object_error: Exception | None = None,
) -> tuple[Any, str | None]:
    with tempfile.TemporaryDirectory() as tmp:
        meta = Path(tmp) / "m.json"
        meta.write_text(json.dumps({"backup_id": "b-1"}), encoding="utf-8")

        def pg(dsn: str, backup: Path, metadata: Path, key: str, *, database_name: str) -> Any:
            calls.order.append("pg_restore")
            return SimpleNamespace(
                restoration_validated=validated, to_dict=lambda: {"db": database_name}
            )

        def obj(store: Any, destination: Any, backup_id: str, **kw: Any) -> Any:
            calls.order.append(f"objects:{kw['organization_id']}")
            if object_error:
                raise object_error
            return SimpleNamespace(
                to_json=lambda: json.dumps({"organization_id": kw["organization_id"]})
            )

        try:
            result = ra.restore(
                "postgresql+psycopg://x@h/d",
                Path(tmp) / "b.enc",
                meta,
                "key",
                database_name="d",
                objects=objects,
                restore_id=JOB,
                postgres_restore=pg,
                object_restore=obj,
            )
            return result, None
        except ra.RestoreRefused as exc:
            return None, exc.code
        except Exception as exc:  # noqa: BLE001
            return None, type(exc).__name__


def part_d_orchestrator() -> None:
    other = uuid.uuid4()
    plan = ra.ObjectRestorePlan(Tripwire(), Tripwire(), {str(ORG): "ob-1"})
    with orchestrator(orgs=[ORG, other]) as calls:
        result, refused = run_restore(
            calls,
            objects=ra.ObjectRestorePlan(
                Tripwire(), Tripwire(), {str(ORG): "ob-1", str(other): "ob-2"}
            ),
        )
    check(
        "D: the order is clean target, tenants, operator role, database restore, organizations, holds for both, then the object restores",
        calls.order
        == [
            "clean",
            "tenants",
            "role",
            "pg_restore",
            "organizations",
            "holds:2",
            f"objects:{ORG}",
            f"objects:{other}",
        ]
        or calls.order
        == [
            "clean",
            "tenants",
            "role",
            "pg_restore",
            "organizations",
            "holds:2",
            *sorted([f"objects:{ORG}", f"objects:{other}"]),
        ],
    )
    check(
        "D: the result is RESTORED_PAUSED with a hold per organization, the backup id and both object records",
        result is not None
        and result.status == "RESTORED_PAUSED"
        and result.restore_id == str(JOB)
        and result.backup_id == "b-1"
        and len(result.holds) == 2
        and all(h["released"] is False for h in result.holds)
        and len(result.objects) == 2
        and result.database == {"db": "d"},
    )
    for label, kwargs, code in (
        (
            "a non-clean target",
            {"clean": ra.RestoreRefused("target_database_not_clean")},
            "target_database_not_clean",
        ),
        (
            "a role that cannot see every tenant",
            {"tenants": ra.RestoreRefused("restore_role_cannot_see_all_tenants")},
            "restore_role_cannot_see_all_tenants",
        ),
        (
            "a login that cannot act as the restore operator",
            {"role": ra.RestoreRefused("restore_operator_role_unavailable")},
            "restore_operator_role_unavailable",
        ),
    ):
        with orchestrator(**kwargs) as calls:
            result, refused = run_restore(calls)
        check(
            f"D: {label} is refused as {code} before the database restore and before any hold",
            result is None
            and refused == code
            and "pg_restore" not in calls.order
            and not any(c.startswith("holds") for c in calls.order),
        )
    with orchestrator() as calls:
        result, refused = run_restore(calls, validated=False)
    check(
        "D: a database restore that does not validate is refused and holds nothing it cannot read",
        result is None
        and refused == "database_restore_not_validated"
        and not any(c.startswith(("holds", "objects")) for c in calls.order),
    )
    with orchestrator() as calls:
        result, refused = run_restore(calls, objects=plan, object_error=RuntimeError("bucket down"))
    check(
        "D: an object restore that fails leaves the holds already placed (the database is paused)",
        result is None
        and refused == "RuntimeError"
        and calls.order.index("holds:1") < calls.order.index(f"objects:{ORG}"),
    )
    with orchestrator() as calls:
        result, refused = run_restore(
            calls, objects=ra.ObjectRestorePlan(Tripwire(), Tripwire(), {str(uuid.uuid4()): "ob-x"})
        )
    check(
        "D: an object backup for an organization the database does not hold is refused before any hold or write",
        result is None
        and refused == "object_backup_for_unknown_organization"
        and not any(c.startswith(("holds", "objects")) for c in calls.order),
    )
    with orchestrator(place=ra.RestoreRefused("hold_not_placed")) as calls:
        result, refused = run_restore(calls, objects=plan)
    check(
        "D: a hold that cannot be placed stops the restore before the object restore",
        result is None
        and refused == "hold_not_placed"
        and not any(c.startswith("objects") for c in calls.order),
    )
    with orchestrator(orgs=[]) as calls:
        result, refused = run_restore(calls)
    check(
        "D: a database with no organizations restores paused with no holds to write",
        result is not None and result.holds == () and result.organizations == (),
    )
    # status
    saved = (ra._organizations, ra.read_holds)
    ra._organizations = lambda dsn: [ORG, uuid.UUID(int=1)]  # type: ignore[assignment]
    ra.read_holds = lambda dsn, orgs: [  # type: ignore[assignment]
        eh.EffectHold(ORG, JOB, "b-1", False, None, None),
        eh.EffectHold(uuid.UUID(int=1), JOB, "b-1", True, "op", "ab" * 32),
    ]
    try:
        report = ra.status("postgresql+psycopg://x@h/d")
    finally:
        ra._organizations, ra.read_holds = saved
    orgs_view: Any = report["organizations"]
    check(
        "D: status reads every organization back: paused where a hold is unreleased, not where released",
        report["paused"] is True
        and orgs_view[str(ORG)]["paused"] is True
        and orgs_view[str(uuid.UUID(int=1))]["paused"] is False
        and len(orgs_view[str(ORG)]["holds"]) == 1,
    )
    ra._organizations = lambda dsn: [ORG]  # type: ignore[assignment]
    ra.read_holds = lambda dsn, orgs: [  # type: ignore[assignment]
        eh.EffectHold(ORG, JOB, "b-1", True, "op", "ab" * 32),
    ]
    try:
        released_report = ra.status("postgresql+psycopg://x@h/d")
    finally:
        ra._organizations, ra.read_holds = saved
    check(
        "D: status reports not paused once every hold is released",
        released_report["paused"] is False,
    )
    # the command line
    out = io.StringIO()
    saved_restore = ra.restore
    ra.restore = lambda *a, **k: (_ for _ in ()).throw(
        ra.RestoreRefused("target_database_not_clean")
    )  # type: ignore[assignment]
    os.environ["SOVRA_BACKUP_ENCRYPTION_KEY"] = "k" * 32
    try:
        with contextlib.redirect_stdout(out):
            code = ra.main(
                [
                    "restore",
                    "--dsn",
                    "d",
                    "--backup-file",
                    "b",
                    "--metadata-file",
                    "m",
                    "--database-name",
                    "d",
                ]
            )
    finally:
        ra.restore = saved_restore
        os.environ.pop("SOVRA_BACKUP_ENCRYPTION_KEY", None)
    check(
        "D: the command line prints the typed refusal and exits 3",
        code == 3
        and answer(out.getvalue()) == {"status": "BLOCKED", "code": "target_database_not_clean"},
    )
    check(
        "D: a missing option is a usage error (exit 2)", call(lambda: ra.main(["restore"]))[0] == 2
    )


# ------------------------------------------------------------- the database helpers (doubles)


class FakeResult:
    def __init__(self, scalar: Any = None, rows: list[Any] | None = None) -> None:
        self.scalar, self.rows = scalar, rows or []

    def scalar_one(self) -> Any:
        return self.scalar

    def scalar_one_or_none(self) -> Any:
        return self.scalar

    def all(self) -> list[Any]:
        return self.rows


class FakeConn:
    def __init__(self, script: list[Any]) -> None:
        self.script, self.ran = list(script), []

    def __enter__(self) -> FakeConn:
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def execute(self, statement: Any, params: Any = None) -> Any:
        self.ran.append((str(statement), params))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class FakeEngine:
    def __init__(self, conn: FakeConn, connect_error: Exception | None = None) -> None:
        self.conn, self.connect_error, self.disposed = conn, connect_error, False

    def connect(self) -> FakeConn:
        if self.connect_error:
            raise self.connect_error
        return self.conn

    def dispose(self) -> None:
        self.disposed = True


@contextlib.contextmanager
def engines(*made: FakeEngine) -> Iterator[list[tuple[str, dict[str, Any]]]]:
    asked: list[tuple[str, dict[str, Any]]] = []
    queue = list(made)
    original = ra.create_engine

    def create(dsn: str, **kw: Any) -> FakeEngine:
        asked.append((dsn, kw))
        return queue.pop(0)

    ra.create_engine = create  # type: ignore[assignment]
    try:
        yield asked
    finally:
        ra.create_engine = original  # type: ignore[assignment]


def refusal(fn: Callable[[], Any]) -> str | None:
    try:
        fn()
    except ra.RestoreRefused as exc:
        return exc.code
    return None


DSN = "postgresql+psycopg://owner@h/d"
DOWN = OperationalError("s", {}, Exception("down"))


def part_f_helpers() -> None:
    # _engine: the operator role is requested at connection time, never for the plain owner read
    with engines(FakeEngine(FakeConn([])), FakeEngine(FakeConn([]))) as asked:
        ra._engine(DSN)
        ra._engine(DSN, as_operator=True)
    check(
        "F: _engine adds `-c role=sovra_restore_operator` for the operator and nothing for the owner",
        asked[0] == (DSN, {})
        and asked[1] == (DSN, {"connect_args": {"options": "-c role=sovra_restore_operator"}}),
    )
    # assert_target_clean
    for relations, code in ((0, None), (3, "target_database_not_clean")):
        engine = FakeEngine(FakeConn([FakeResult(relations)]))
        with engines(engine):
            got = refusal(lambda: ra.assert_target_clean(DSN))
        sql = engine.conn.ran[0][0] if engine.conn.ran else ""
        check(
            f"F: assert_target_clean with {relations} relations: {code or 'passes'}; counts user schemas only; disposes the engine",
            got == code
            and engine.disposed
            and "n.nspname NOT IN ('pg_catalog', 'information_schema')" in sql
            and "pg\\_toast%" in sql
            and "relkind IN ('r', 'p', 'v', 'm', 'S', 'f')" in sql,
        )
    engine = FakeEngine(FakeConn([]), connect_error=DOWN)
    with engines(engine):
        got = refusal(lambda: ra.assert_target_clean(DSN))
    check(
        "F: an unreadable target is target_database_unreadable (engine disposed)",
        got == "target_database_unreadable" and engine.disposed,
    )
    try:
        with engines(FakeEngine(FakeConn([FakeResult(2)]))):
            ra.assert_target_clean(DSN)
        detail = ""
    except ra.RestoreRefused as exc:
        detail = exc.detail
    check("F: the refusal says how many relations were found", detail == "2 relations")
    # assert_sees_every_tenant
    for value, code in (
        (True, None),
        (False, "restore_role_cannot_see_all_tenants"),
        (None, "restore_role_cannot_see_all_tenants"),
    ):
        engine = FakeEngine(FakeConn([FakeResult(value)]))
        with engines(engine):
            got = refusal(lambda: ra.assert_sees_every_tenant(DSN))
        check(
            f"F: assert_sees_every_tenant with rolsuper/bypassrls={value}: {code or 'passes'}",
            got == code
            and engine.disposed
            and "rolsuper OR rolbypassrls" in engine.conn.ran[0][0]
            and "current_user" in engine.conn.ran[0][0],
        )
    engine = FakeEngine(FakeConn([]), connect_error=DOWN)
    with engines(engine):
        got = refusal(lambda: ra.assert_sees_every_tenant(DSN))
    check(
        "F: assert_sees_every_tenant on an unreadable target is target_database_unreadable",
        got == "target_database_unreadable" and engine.disposed,
    )
    # assert_operator_role
    for value, code in (
        (True, None),
        (False, "restore_operator_role_unavailable"),
        (None, "restore_operator_role_unavailable"),
    ):
        engine = FakeEngine(FakeConn([FakeResult(value)]))
        with engines(engine):
            got = refusal(lambda: ra.assert_operator_role(DSN))
        check(
            f"F: assert_operator_role with usable={value}: {code or 'passes'}; asks about sovra_restore_operator",
            got == code
            and engine.disposed
            and engine.conn.ran[0][1] == {"r": "sovra_restore_operator"},
        )
    engine = FakeEngine(FakeConn([]), connect_error=DOWN)
    with engines(engine):
        got = refusal(lambda: ra.assert_operator_role(DSN))
    check(
        "F: assert_operator_role on an unreadable target is target_database_unreadable",
        got == "target_database_unreadable" and engine.disposed,
    )
    # _organizations
    one, two = uuid.UUID(int=7), uuid.UUID(int=9)
    engine = FakeEngine(FakeConn([FakeResult(True), FakeResult(rows=[(one,), (two,)])]))
    with engines(engine):
        found = ra._organizations(DSN)
    check(
        "F: _organizations checks the hold table exists, then lists every organization in order",
        found == [one, two]
        and engine.disposed
        and engine.conn.ran[0][1] == {"t": "public.restore_effect_holds"}
        and "FROM organizations ORDER BY id" in engine.conn.ran[1][0],
    )
    engine = FakeEngine(FakeConn([FakeResult(False)]))
    with engines(engine):
        got = refusal(lambda: ra._organizations(DSN))
    check(
        "F: a database without the hold table (a backup older than migration 0074) is restore_hold_table_missing, before any organization is read",
        got == "restore_hold_table_missing" and len(engine.conn.ran) == 1 and engine.disposed,
    )
    engine = FakeEngine(FakeConn([]), connect_error=DOWN)
    with engines(engine):
        got = refusal(lambda: ra._organizations(DSN))
    check(
        "F: _organizations on an unreadable target is target_database_unreadable",
        got == "target_database_unreadable" and engine.disposed,
    )
    part_f_holds(one, two)
    part_f_results_and_cli(one, two)


@contextlib.contextmanager
def tenant_sessions() -> Iterator[list[uuid.UUID]]:
    """Replace the tenant-scoped session and the sessionmaker: record which organization each
    transaction was opened for."""
    opened: list[uuid.UUID] = []
    saved = (ra.tenant_scoped_session_for, ra.sessionmaker)

    @contextlib.contextmanager
    def scoped(factory: Any, context: Any) -> Iterator[Any]:
        opened.append(context.organization_id)
        yield SimpleNamespace(for_org=context.organization_id)

    ra.tenant_scoped_session_for = scoped  # type: ignore[assignment]
    ra.sessionmaker = lambda **kw: SimpleNamespace(**kw)  # type: ignore[assignment]
    try:
        yield opened
    finally:
        ra.tenant_scoped_session_for, ra.sessionmaker = saved  # type: ignore[assignment]


def part_f_holds(one: uuid.UUID, two: uuid.UUID) -> None:
    placed: list[Any] = []
    saved = ra.holds.place_hold

    def place(session: Any, organization_id: uuid.UUID, **kw: Any) -> Any:
        assert session.for_org == organization_id
        placed.append((organization_id, kw))
        return eh.EffectHold(organization_id, kw["restore_id"], kw["backup_id"], False, None, None)

    ra.holds.place_hold = place  # type: ignore[assignment]
    engine = FakeEngine(FakeConn([]))
    try:
        with engines(engine) as asked, tenant_sessions() as opened:
            got = ra.place_holds(DSN, [one, two], restore_id=JOB, backup_id="b-9")
    finally:
        ra.holds.place_hold = saved
    check(
        "F: place_holds opens one tenant-scoped transaction per organization as the restore operator and places each hold for this restore, backup and actor",
        [h.organization_id for h in got] == [one, two]
        and opened == [one, two]
        and placed
        == [
            (one, {"restore_id": JOB, "backup_id": "b-9", "actor": "restore-automation"}),
            (two, {"restore_id": JOB, "backup_id": "b-9", "actor": "restore-automation"}),
        ]
        and asked == [(DSN, {"connect_args": {"options": "-c role=sovra_restore_operator"}})]
        and engine.disposed,
    )
    for error in (OperationalError("s", {}, Exception("x")), eh.EffectsPaused(one, (JOB,))):
        ra.holds.place_hold = lambda *a, error=error, **k: (_ for _ in ()).throw(error)  # type: ignore[assignment]
        engine = FakeEngine(FakeConn([]))
        try:
            with engines(engine), tenant_sessions():
                code = refusal(lambda: ra.place_holds(DSN, [one], restore_id=JOB, backup_id="b"))
        finally:
            ra.holds.place_hold = saved
        check(
            f"F: a hold that cannot be placed ({type(error).__name__}) is hold_not_placed and the engine is disposed",
            code == "hold_not_placed" and engine.disposed,
        )
    with engines(FakeEngine(FakeConn([]))), tenant_sessions() as opened:
        none = ra.place_holds(DSN, [], restore_id=JOB, backup_id="b")
    check("F: no organizations place no hold", none == [] and opened == [])
    # read_holds
    saved_of = ra.holds.holds_of
    ra.holds.holds_of = lambda session, org: [eh.EffectHold(org, JOB, "b", False, None, None)]  # type: ignore[assignment]
    engine = FakeEngine(FakeConn([]))
    try:
        with engines(engine) as asked, tenant_sessions() as opened:
            read = ra.read_holds(DSN, [one, two])
    finally:
        ra.holds.holds_of = saved_of
    check(
        "F: read_holds reads each organization's holds in its own tenant-scoped transaction as the operator",
        [h.organization_id for h in read] == [one, two]
        and opened == [one, two]
        and asked == [(DSN, {"connect_args": {"options": "-c role=sovra_restore_operator"}})]
        and engine.disposed,
    )
    ra.holds.holds_of = lambda session, org: (_ for _ in ()).throw(
        OperationalError("s", {}, Exception("x"))
    )  # type: ignore[assignment]
    engine = FakeEngine(FakeConn([]))
    try:
        with engines(engine), tenant_sessions():
            code = refusal(lambda: ra.read_holds(DSN, [one]))
    finally:
        ra.holds.holds_of = saved_of
    check(
        "F: an unreadable hold table is target_database_unreadable",
        code == "target_database_unreadable" and engine.disposed,
    )


def part_f_results_and_cli(one: uuid.UUID, two: uuid.UUID) -> None:
    result = ra.RestoreResult(
        status="S",
        restore_id="r",
        backup_id="b",
        organizations=("o1", "o2"),
        holds=({"h": 1},),
        database={"d": 1},
        objects=({"o": 1},),
    )
    check(
        "F: RestoreResult.to_dict carries every field",
        result.to_dict()
        == {
            "status": "S",
            "restore_id": "r",
            "backup_id": "b",
            "organizations": ["o1", "o2"],
            "holds": [{"h": 1}],
            "database": {"d": 1},
            "objects": [{"o": 1}],
        },
    )
    hold = eh.EffectHold(one, JOB, "b-1", True, "op", "ab" * 32)
    check(
        "F: EffectHold.to_dict carries the organization, restore, backup, release state, releaser and evidence digest",
        hold.to_dict()
        == {
            "organization_id": str(one),
            "restore_id": str(JOB),
            "backup_id": "b-1",
            "released": True,
            "released_by": "op",
            "release_evidence_sha256": "ab" * 32,
        },
    )

    # _object_plan
    def args(**kw: Any) -> Any:
        base = {"object_backup": [], "backup_bucket": None, "restore_bucket": None}
        return SimpleNamespace(**{**base, **kw})

    check("F: no --object-backup means no object plan", ra._object_plan(args()) is None)
    for label, bad in (
        ("no buckets", args(object_backup=["o=b"])),
        ("only the backup bucket", args(object_backup=["o=b"], backup_bucket="B")),
        ("only the restore bucket", args(object_backup=["o=b"], restore_bucket="R")),
        ("no equals sign", args(object_backup=["ob"], backup_bucket="B", restore_bucket="R")),
        ("no organization", args(object_backup=["=b"], backup_bucket="B", restore_bucket="R")),
        ("no backup id", args(object_backup=["o="], backup_bucket="B", restore_bucket="R")),
    ):
        try:
            ra._object_plan(bad)
            raised = False
        except ValueError:
            raised = True
        check(f"F: an object plan with {label} is a usage error", raised)
    saved_client, saved_store = ra.osb._client_from_env, ra.osb.S3ObjectStore
    ra.osb._client_from_env = lambda: "client"  # type: ignore[assignment]
    ra.osb.S3ObjectStore = lambda client, bucket: (client, bucket)  # type: ignore[assignment]
    try:
        plan = ra._object_plan(
            args(object_backup=["o1=b1", "o2=b2"], backup_bucket="B", restore_bucket="R")
        )
    finally:
        ra.osb._client_from_env, ra.osb.S3ObjectStore = saved_client, saved_store
    check(
        "F: the object plan reads the backups from the backup bucket and rebuilds into the restore bucket",
        plan is not None
        and plan.backup_ids == {"o1": "b1", "o2": "b2"}
        and plan.backup_store == ("client", "B")
        and plan.destination == ("client", "R"),
    )
    # the command line
    saved_restore, saved_status = ra.restore, ra.status
    ra.status = lambda dsn: {"paused": True, "dsn": dsn}  # type: ignore[assignment]
    code, out, _ = call(lambda: ra.main(["status", "--dsn", "D"]))
    check(
        "F: `status` prints the read-back and exits 0",
        code == 0 and answer(out) == {"paused": True, "dsn": "D"},
    )
    ra.status = saved_status  # type: ignore[assignment]
    ra.restore = lambda *a, **k: result  # type: ignore[assignment]
    os.environ["SOVRA_BACKUP_ENCRYPTION_KEY"] = "k" * 32
    base = [
        "restore",
        "--dsn",
        "D",
        "--backup-file",
        "b",
        "--metadata-file",
        "m",
        "--database-name",
        "d",
    ]
    try:
        code, out, _ = call(lambda: ra.main(base))
        check(
            "F: a restore prints its result and exits 0",
            code == 0 and answer(out) == result.to_dict(),
        )
        for error, want in (
            (pgb.BackupError("x"), {"status": "FAILED", "code": "BackupError"}),
            (
                ra.osb.ObjectStorageBackupError("x"),
                {"status": "FAILED", "code": "ObjectStorageBackupError"},
            ),
        ):
            ra.restore = lambda *a, error=error, **k: (_ for _ in ()).throw(error)  # type: ignore[assignment]
            code, out, _ = call(lambda: ra.main(base))
            check(
                f"F: a {type(error).__name__} is reported FAILED with exit 3",
                code == 3 and answer(out) == want,
            )
        code, out, _ = call(lambda: ra.main([*base, "--object-backup", "o=b"]))
        check(
            "F: an object backup without its buckets is a usage error (exit 2), nothing restored",
            code == 2,
        )
        os.environ.pop("SOVRA_BACKUP_ENCRYPTION_KEY")
        code, out, _ = call(lambda: ra.main(base))
        check(
            "F: no encryption key in the environment is reported FAILED, never a traceback",
            code == 3 and answer(out).get("status") == "FAILED",
        )
    finally:
        ra.restore, ra.status = saved_restore, saved_status  # type: ignore[assignment]
        os.environ.pop("SOVRA_BACKUP_ENCRYPTION_KEY", None)
    code, _, _ = call(lambda: ra.main(["--help"]))
    check("F: --help exits 0", code == 0)
    code, _, _ = call(lambda: ra.main(["status"]))
    check("F: a missing option is a usage error (exit 2)", code == 2)


def part_g_store_extras() -> None:
    # holds_of / release_hold: the statements are scoped to this organization (and restore)
    other = uuid.UUID(int=5)
    seen: list[Any] = []
    original = eh.execute_tenant_scoped

    def capture(session: Any, organization_id: Any, statement: Any) -> Any:
        seen.append(
            (organization_id, str(statement.compile(compile_kwargs={"literal_binds": True})))
        )
        return FakeRows([hold_row(released=False, restore=JOB)])

    eh.execute_tenant_scoped = capture
    try:
        eh.holds_of(Tripwire(), ORG)
        listed = seen[0]
        seen.clear()
        eh.release_hold(Tripwire(), ORG, restore_id=JOB, actor="op", evidence_sha256="ab" * 32)
    finally:
        eh.execute_tenant_scoped = original
    check(
        "G: holds_of selects only this organization's holds, oldest first",
        listed[0] == ORG
        and f"WHERE restore_effect_holds.organization_id = '{ORG.hex}' ORDER BY"
        in " ".join(listed[1].split())
        and "ORDER BY restore_effect_holds.created_at, restore_effect_holds.restore_id"
        in " ".join(listed[1].split()),
    )
    update = " ".join(seen[0][1].split())
    check(
        "G: release_hold updates only an unreleased hold of this organization and restore, with the actor and the evidence",
        f"WHERE restore_effect_holds.organization_id = '{ORG.hex}' AND restore_effect_holds.restore_id = '{JOB.hex}' AND restore_effect_holds.released_at IS NULL"
        in update
        and "released_by='op'" in update
        and f"release_evidence_sha256='{'ab' * 32}'" in update
        and seen[0][0] == ORG,
    )
    # release_hold returns the released hold, not another of the organization's
    mine, theirs = (
        hold_row(released=True, restore=JOB),
        hold_row(released=True, restore=uuid.uuid4()),
    )

    def two_rows(session: Any, organization_id: Any, statement: Any) -> Any:
        return (
            FakeRows([theirs, mine])
            if "SELECT" in str(statement)
            else FakeRows([hold_row(released=False, restore=JOB)])
        )

    eh.execute_tenant_scoped = two_rows
    try:
        got = eh.release_hold(
            Tripwire(), ORG, restore_id=JOB, actor="op", evidence_sha256="ab" * 32
        )
    finally:
        eh.execute_tenant_scoped = original
    check(
        "G: release_hold returns the hold it released, not another of the organization's",
        got.restore_id == JOB and got.released,
    )
    del other
    # the environment gate calls the gate with the session it opened, about this organization
    calls: list[tuple[Any, uuid.UUID]] = []
    saved = (eh.tenant_scoped_session_for, eh.assert_effects_released)

    @contextlib.contextmanager
    def scoped(factory: Any, context: Any) -> Iterator[Any]:
        yield ("session", context.organization_id, factory)

    eh.tenant_scoped_session_for = scoped  # type: ignore[assignment]
    eh.assert_effects_released = lambda session, org: calls.append((session, org))  # type: ignore[assignment]
    try:
        eh.assert_effects_released_from_environment({}, ORG, session_factory="factory")  # type: ignore[arg-type]
    finally:
        eh.tenant_scoped_session_for, eh.assert_effects_released = saved  # type: ignore[assignment]
    check(
        "G: the environment gate runs the hold check in a tenant-scoped session for this organization",
        calls == [(("session", ORG, "factory"), ORG)],
    )
    factory = eh._session_factory("postgresql+psycopg://u:p@127.0.0.1:1/d")
    check(
        "G: the production reader's sessions never expire their rows on commit",
        factory.kw["expire_on_commit"] is False,
    )  # type: ignore[attr-defined]


# ----------------------------------------------------------------------------- migration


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


def part_e_migration() -> None:
    up = alembic_sql("upgrade", "0073_deployment_stagings:0074_restore_effect_holds")
    down = alembic_sql("downgrade", "0074_restore_effect_holds:0073_deployment_stagings")
    flat_up = re.sub(r"\s+", " ", up)
    flat_down = re.sub(r"\s+", " ", down)
    table = re.search(r"CREATE TABLE restore_effect_holds \((.*?)\n\);", up, re.S)
    lines = [ln.strip() for ln in table.group(1).strip().splitlines()] if table else []
    check(
        "E: the table's columns, keys and CHECKs exactly",
        [ln for ln in lines if not ln.startswith("CONSTRAINT")]
        == [
            "organization_id UUID NOT NULL,",
            "restore_id UUID NOT NULL,",
            "backup_id VARCHAR(128) NOT NULL,",
            "created_by VARCHAR(200) NOT NULL,",
            "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,",
            "released_at TIMESTAMP WITH TIME ZONE,",
            "released_by VARCHAR(200),",
            "release_evidence_sha256 VARCHAR(64),",
        ]
        and "CONSTRAINT pk_restore_effect_holds PRIMARY KEY (organization_id, restore_id)," in lines
        and any(
            "fk_restore_effect_holds_organization FOREIGN KEY(organization_id) REFERENCES organizations (id)"
            in ln
            for ln in lines
        )
        and any(
            "(released_at IS NULL) = (released_by IS NULL) AND (released_at IS NULL) = (release_evidence_sha256 IS NULL)"
            in ln
            and "~ '^[0-9a-f]{64}$'" in ln
            for ln in lines
        ),
    )
    check(
        "E: sovra_app is granted SELECT and nothing else; the operator SELECT, INSERT and UPDATE of the three release columns; nobody DELETE",
        'GRANT SELECT ON restore_effect_holds TO "sovra_app";' in flat_up
        and 'GRANT SELECT, INSERT ON restore_effect_holds TO "sovra_restore_operator";' in flat_up
        and 'GRANT UPDATE (released_at, released_by, release_evidence_sha256) ON restore_effect_holds TO "sovra_restore_operator";'
        in flat_up
        and not re.search(r"GRANT[^;]*DELETE", flat_up)
        and not re.search(r'GRANT[^;]*(INSERT|UPDATE)[^;]*TO "sovra_app"', flat_up),
    )
    check(
        "E: the operator role is NOLOGIN and created only when absent",
        "IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sovra_restore_operator')" in flat_up
        and 'CREATE ROLE "sovra_restore_operator" NOLOGIN;' in flat_up,
    )
    check(
        "E: ENABLE + FORCE row-level security with exactly one tenant policy, never an allow-all",
        "ALTER TABLE restore_effect_holds ENABLE ROW LEVEL SECURITY;" in flat_up
        and "ALTER TABLE restore_effect_holds FORCE ROW LEVEL SECURITY;" in flat_up
        and flat_up.count("CREATE POLICY") == 1
        and "CREATE POLICY tenant_isolation ON restore_effect_holds FOR ALL USING (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid) WITH CHECK (organization_id = NULLIF(current_setting('app.current_organization_id', true), '')::uuid);"
        in flat_up
        and "USING (true)" not in flat_up,
    )
    guard = re.search(
        r"CREATE FUNCTION restore_effect_holds_guard\(\).*?LANGUAGE plpgsql;", flat_up
    )
    body = guard.group(0) if guard else ""
    check(
        "E: the guard refuses DELETE, an insert that is already released, a second release and any identity change",
        "IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'restore_effect_hold_immutable'" in body
        and "IF NEW.released_at IS NOT NULL OR NEW.released_by IS NOT NULL OR NEW.release_evidence_sha256 IS NOT NULL THEN RAISE EXCEPTION 'restore_effect_hold_release_refused'"
        in body
        and "OR OLD.released_at IS NOT NULL OR NEW.released_at IS NULL THEN RAISE EXCEPTION 'restore_effect_hold_release_refused'"
        in body
        and all(
            f"NEW.{c} IS DISTINCT FROM OLD.{c}" in body
            for c in ("organization_id", "restore_id", "backup_id", "created_by", "created_at")
        ),
    )
    check(
        "E: the trigger fires before every INSERT, UPDATE and DELETE, per row",
        "CREATE TRIGGER restore_effect_holds_guard BEFORE INSERT OR UPDATE OR DELETE ON restore_effect_holds FOR EACH ROW EXECUTE FUNCTION restore_effect_holds_guard();"
        in flat_up,
    )
    check(
        "E: the downgrade refuses while a hold is active, then removes everything the upgrade added",
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM restore_effect_holds WHERE released_at IS NULL) THEN RAISE EXCEPTION 'restore_effect_holds_active';"
        in flat_down
        and flat_down.find("restore_effect_holds_active")
        < flat_down.find("DROP TABLE restore_effect_holds")
        and "DROP POLICY IF EXISTS tenant_isolation ON restore_effect_holds;" in flat_down
        and 'REVOKE ALL ON restore_effect_holds FROM "sovra_app";' in flat_down
        and 'REVOKE ALL ON restore_effect_holds FROM "sovra_restore_operator";' in flat_down
        and "DROP TRIGGER IF EXISTS restore_effect_holds_guard ON restore_effect_holds;"
        in flat_down
        and "DROP FUNCTION IF EXISTS restore_effect_holds_guard();" in flat_down,
    )


def main() -> None:
    part_a_entry_points()
    part_b_default_reader()
    part_c_store()
    part_d_orchestrator()
    part_f_helpers()
    part_g_store_extras()
    part_e_migration()
    if FAILURES:
        print(f"{CRITERION}: {len(FAILURES)} failure(s)")
        sys.exit(1)
    print(f"{CRITERION}: all checks passed")


if __name__ == "__main__":
    main()
