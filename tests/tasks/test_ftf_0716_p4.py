#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0716-P4 -- the adapter reload record: written by every reload probe that ran, read by the
newest-record rule, never a qualification.

Run: `uv run --no-sync python3 tests/tasks/test_ftf_0716_p4.py`. The database's own rules (append
only, binding, statuses, newest decides, tenants, downgrade) and the live commands are
tests/integration/test_ftf_0716_p4_records.py on real PostgreSQL.

- W: `probe_reload_version` writes one record with its audit event in ONE transaction: a pass
  (`smoke_passed`, the change, both answers, the adapted ids), a probe that ran and failed
  (`smoke_failed`, its code, no answers); a refusal before the child ran writes none; a record that
  cannot be written fails the pass (`registry_unavailable`) and never leaves a record without its
  audit event or the reverse.
- S: `reload_status_version`: the version's registered base digest and the serving probe's binding
  are what is read; not an adapter / no parent / not visible -> `not_a_factory_adapter`; the
  reader's codes pass through; an outage is `registry_unavailable`.
- X: `training-job reload-status` (outcomes, exit codes, usage, binding) and the ORM model against
  migration 0075.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

from sqlalchemy.exc import OperationalError  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training import adapter_reload_probe as arp  # noqa: E402

from app.model_versions import adapter_reload_record as arr  # noqa: E402

CID = "FTF-0716-P4"
FAILURES: list[str] = []


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def expect(label: str, action: Callable[[], object], code: str, reason: str | None) -> None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = (getattr(exc, "code", type(exc).__name__), getattr(exc, "reason", None))
        want_reason = got[1] if reason is None else reason
        check(f"{label}: {code}/{reason} (got {got})", got == (code, want_reason))
        return
    check(f"{label}: {code}/{reason} (got no refusal)", False)


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # helpers only; its suites do not run
    return module


p2: Any = _load("ftf_0716_p2_for_p4", ROOT / "tests" / "tasks" / "test_ftf_0716_p2.py")


# -- W: the writer ---------------------------------------------------------------------------------


class Transactions:
    """Each `tenant_scoped_session_for` block is one transaction: what it wrote is kept only when
    the block exits cleanly."""

    def __init__(self, registry: Any) -> None:
        self.registry = registry
        self.committed: list[list[tuple[str, Any]]] = []
        self.fail_record = False

    def install(self) -> Any:
        registry = self.registry

        @contextlib.contextmanager
        def session(factory: Any, context: Any) -> Iterator[Any]:
            pending: list[tuple[str, Any]] = []
            yield SimpleNamespace(pending=pending)
            if pending:  # a read-only block (the registry reads) commits nothing
                self.committed.append(pending)

        def add_reload_record(session: Any, context: Any, **fields: Any) -> None:
            if self.fail_record:
                raise OperationalError("insert", {}, Exception("down"))
            session.pending.append(("record", fields))

        def write_audit_event(session: Any, **kwargs: Any) -> None:
            if registry.audit_fails:
                raise OperationalError("insert", {}, Exception("down"))
            session.pending.append(("audit", kwargs["action"]))

        return {
            "tenant_scoped_session_for": session,
            "add_reload_record": add_reload_record,
            "write_audit_event": write_audit_event,
        }


@contextlib.contextmanager
def writer_world() -> Iterator[tuple[Any, Any, Transactions]]:
    world = p2.World()
    registry = p2.Registry(world)
    tx = Transactions(registry)
    try:
        with registry.install():
            arp_any: Any = arp
            saved = {name: getattr(arp, name) for name in tx.install()}
            for name, value in tx.install().items():
                setattr(arp_any, name, value)
            try:
                yield world, registry, tx
            finally:
                for name, value in saved.items():
                    setattr(arp_any, name, value)
    finally:
        world.close()


def records_of(tx: Transactions) -> list[dict[str, Any]]:
    return [fields for block in tx.committed for kind, fields in block if kind == "record"]


def writer_suite() -> None:
    with writer_world() as (world, _registry, tx):
        done = p2.probe(world)
        written = records_of(tx)
        check(
            f"W1 a pass writes one smoke_passed record with its audit event, in one transaction "
            f"({tx.committed})",
            [[kind for kind, _ in block] for block in tx.committed] == [["record", "audit"]]
            and len(written) == 1,
        )
        record = written[0] if written else {}
        check(
            f"W1 the record: the binding, the change, both answers and the adapted ids ({record})",
            record
            == {
                "project_id": p2.PROJECT,
                "model_version_id": p2.VERSION,
                "base_model_version_id": p2.BASE_VERSION,
                "adapter_weights_digest": world.adapter_digest,
                "base_weights_digest": world.base_digest,
                "probe_prompt_sha256": arp.PROBE_PROMPT_SHA256,
                "decoding_sha256": arp.DECODING_SHA256,
                "serving_profile": "cpu-peft",
                "simulated": False,
                "status": "smoke_passed",
                "failure_code": None,
                "max_logit_delta": 0.25,
                "answer_sha256": done.answer_sha256,
                "base_answer_sha256": done.base_answer_sha256,
                "answer_token_ids": [5, 6],
                "created_by": "training-worker",
            },
        )
        tx.committed.clear()

        def child_refuses(**_: Any) -> Any:
            raise arp.ReloadProbeError("adapter_not_applied", "adapter_does_not_change_the_model")

        expect(
            "W2 a probe that ran and failed",
            lambda: p2.probe(world, run=child_refuses),
            "adapter_not_applied",
            "adapter_does_not_change_the_model",
        )
        failed = records_of(tx)
        check(
            f"W2 ...writes one smoke_failed record with its code and no answers, with its audit "
            f"event ({tx.committed})",
            len(failed) == 1
            and [[kind for kind, _ in block] for block in tx.committed] == [["record", "audit"]]
            and {k: failed[0][k] for k in ("status", "failure_code", "max_logit_delta",
                                           "answer_sha256", "base_answer_sha256",
                                           "answer_token_ids")}
            == {"status": "smoke_failed", "failure_code": "adapter_not_applied",
                "max_logit_delta": None, "answer_sha256": None, "base_answer_sha256": None,
                "answer_token_ids": None}
            and failed[0]["base_weights_digest"] == world.base_digest,
        )  # fmt: skip
        tx.committed.clear()
        adapter_file = world.root / world.location / "adapter_config.json"
        kept = adapter_file.read_bytes()

        def tamper(**_: Any) -> Any:
            adapter_file.write_bytes(kept + b" ")
            return p2.run_ok()

        expect(
            "W3 a copy changed while the child read it",
            lambda: p2.probe(world, run=tamper),
            "package_verify_failed",
            "copy_changed_during_the_reload",
        )
        adapter_file.write_bytes(kept)
        check(
            f"W3 ...is a probe that ran: recorded smoke_failed ({records_of(tx)})",
            [r["failure_code"] for r in records_of(tx)] == ["package_verify_failed"],
        )
        tx.committed.clear()
        expect(
            "W4 a refusal before the child ran",
            lambda: p2.probe(world, roots=(Path("/nowhere"),), run=p2._never),
            "materialised_copy_missing",
            "no_copy_under_a_serving_root",
        )
        check(
            f"W4 ...writes no record, only its audit event ({tx.committed})",
            records_of(tx) == [] and [[k for k, _ in b] for b in tx.committed] == [["audit"]],
        )
        tx.committed.clear()
        tx.fail_record = True
        expect(
            "W5 a pass whose record cannot be written",
            lambda: p2.probe(world),
            "registry_unavailable",
            "audit_event_not_written",
        )
        check(
            f"W5 ...leaves neither the record nor the audit event ({tx.committed})",
            tx.committed == [],
        )
        expect(
            "W5 a failure whose record cannot be written stands as itself",
            lambda: p2.probe(world, run=child_refuses),
            "adapter_not_applied",
            "adapter_does_not_change_the_model",
        )
        check("W5 ...and leaves nothing half-written", tx.committed == [])


# -- S: the status reader ----------------------------------------------------------------------


@contextlib.contextmanager
def status_world(adapter: Any, base: Any, newest: Any) -> Iterator[list[dict[str, Any]]]:
    asked: list[dict[str, Any]] = []

    @contextlib.contextmanager
    def session(factory: Any, context: Any) -> Iterator[Any]:
        yield object()

    def get_model_version(session: Any, context: Any, project: Any, version: Any) -> Any:
        found = {p2.VERSION: adapter, p2.BASE_VERSION: base}.get(version)
        if found is None:
            raise arp.ModelVersionNotFoundError("no such version")
        return found

    def latest(session: Any, context: Any, project: Any, version: Any, **binding: Any) -> Any:
        asked.append({"project": project, "version": version, **binding})
        if isinstance(newest, Exception):
            raise newest
        return newest

    arp_any: Any = arp
    swaps = {"tenant_scoped_session_for": session, "get_model_version": get_model_version,
             "latest_reload_record": latest}  # fmt: skip
    saved = {name: getattr(arp, name) for name in swaps}
    for name, value in swaps.items():
        setattr(arp_any, name, value)
    try:
        yield asked
    finally:
        for name, value in saved.items():
            setattr(arp_any, name, value)


ADAPTER = SimpleNamespace(adapter_only=True, parent_model_version_id=p2.BASE_VERSION)


def _adapter(**over: Any) -> Any:
    return SimpleNamespace(**{**vars(ADAPTER), **over})


BASE = SimpleNamespace(weights_digest="sha256:" + "b" * 64)
NEWEST = SimpleNamespace(
    id=uuid.UUID("0f0f0f0f-0000-4000-8000-0000000000aa"),
    serving_profile="cpu-peft",
    status="smoke_passed",
    max_logit_delta=0.125,
    answer_sha256="c" * 64,
    simulated=False,
)


def read_status(**over: Any) -> Any:
    return arp.reload_status_version(
        None, organization_id=p2.ORG, project_id=p2.PROJECT, model_version_id=p2.VERSION, **over
    )


def status_suite() -> None:
    with status_world(ADAPTER, BASE, NEWEST) as asked:
        got = read_status()
        check(
            f"S1 the newest record of the version's binding is read: its registered base's digest, "
            f"the serving probe's prompt and decoding, cpu-peft ({asked})",
            asked
            == [
                {
                    "project": p2.PROJECT,
                    "version": p2.VERSION,
                    "serving_profile": "cpu-peft",
                    "probe_prompt_sha256": arp.PROBE_PROMPT_SHA256,
                    "decoding_sha256": arp.DECODING_SHA256,
                    "base_weights_digest": BASE.weights_digest,
                }
            ],
        )
        check(
            f"S1 the status carries the record's decision ({got})",
            (got.status, got.max_logit_delta, got.answer_sha256, got.simulated, got.record_id,
             got.serving_profile, got.model_version_id)
            == ("smoke_passed", 0.125, "c" * 64, False, NEWEST.id, "cpu-peft", p2.VERSION),
        )  # fmt: skip
        read_status(serving_profile="vllm-0.34.0:nvidia-l4")
        check(
            "S1 another profile is asked for that profile's binding only",
            asked[-1]["serving_profile"] == "vllm-0.34.0:nvidia-l4",
        )
    not_adapter = ("not_a_factory_adapter", "no_factory_adapter_package_version")
    for label, adapter, base in (
        ("not adapter-only", _adapter(adapter_only=False), BASE),
        ("no parent", _adapter(parent_model_version_id=None), BASE),
        ("a parent the tenant cannot read", _adapter(parent_model_version_id=uuid.uuid4()), BASE),
        ("a base with no digest", ADAPTER, SimpleNamespace(weights_digest=None)),
    ):  # fmt: skip
        with status_world(adapter, base, NEWEST) as asked:
            expect(f"S2 {label}", read_status, *not_adapter)
            check(f"S2 {label}: no record is read", asked == [])
    with status_world(ADAPTER, BASE, NEWEST):
        expect(
            "S2 a version the tenant cannot read",
            lambda: arp.reload_status_version(
                None, organization_id=p2.ORG, project_id=p2.PROJECT,
                model_version_id=uuid.uuid4(),
            ),
            *not_adapter,
        )  # fmt: skip
    for code in arr.READ_ERROR_CODES:
        with status_world(ADAPTER, BASE, arr.AdapterReloadRecordError(code)):
            expect(f"S3 the reader's {code}", read_status, code, "newest_record_of_the_binding")
    with status_world(ADAPTER, BASE, OperationalError("select", {}, Exception("down"))):
        expect("S4 an outage", read_status, "registry_unavailable", "registry_read_failed")


# -- X: the command and the model ------------------------------------------------------------------


def run_cli(argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(argv, env=env)
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue(), err.getvalue()


def command_suite() -> None:
    args = ["training-job", "reload-status", "--organization-id", str(p2.ORG), "--project-id",
            str(p2.PROJECT), "--model-version-id", str(p2.VERSION)]  # fmt: skip
    calls: list[dict[str, Any]] = []
    outcome: list[Any] = []
    factory = object()

    def fake(binding: Any, **kwargs: Any) -> Any:
        calls.append({"binding": binding, **kwargs})
        if outcome:
            raise outcome[0]
        return arp.ReloadStatus(p2.VERSION, "cpu-peft", "smoke_passed", 0.125, "c" * 64, False,
                                NEWEST.id)  # fmt: skip

    cli_any: Any = cli
    arp_any: Any = arp
    saved = (cli.RELOAD_BINDING, arp.reload_status_version)
    cli_any.RELOAD_BINDING = lambda env: factory
    arp_any.reload_status_version = fake
    try:
        code, out, _ = run_cli(args, {})
        check(
            f"X1 SMOKE_PASSED, exit 0, never a qualification ({code}, {out})",
            code == cli.EXIT_SUPPORTED
            and json.loads(out)
            == {
                "status": "SMOKE_PASSED",
                "serving_profile": "cpu-peft",
                "simulated": False,
                "max_logit_delta": 0.125,
                "answer_sha256": "c" * 64,
                "record_id": str(NEWEST.id),
                "qualification": "not_a_qualification",
            }
            and calls[-1]
            == {"binding": factory, "organization_id": p2.ORG, "project_id": p2.PROJECT,
                "model_version_id": p2.VERSION},
        )  # fmt: skip
        outcome.append(arp.ReloadProbeError("latest_reload_failed", "newest_record_of_the_binding"))
        code, out, _ = run_cli(args, {})
        check(
            f"X2 the newest record failed: REFUSED, exit 3 ({code}, {out})",
            code == cli.EXIT_BLOCKED
            and json.loads(out)
            == {"status": "REFUSED", "code": "latest_reload_failed",
                "reason": "newest_record_of_the_binding"},
        )  # fmt: skip
        outcome.clear()
        calls.clear()
        code, _out, _err = run_cli([*args[:-1], "v1"], {})
        check(f"X3 a version id that is not a uuid: usage error ({code})",
              code == cli.EXIT_USAGE and calls == [])  # fmt: skip
        cli_any.RELOAD_BINDING = lambda env: "database_not_configured"
        code, out, _ = run_cli(args, {})
        check(
            f"X4 no registry: BLOCKED, exit 3, nothing read ({code}, {out})",
            code == cli.EXIT_BLOCKED and json.loads(out)["code"] == "registry_unconfigured"
            and calls == [],
        )  # fmt: skip
    finally:
        cli_any.RELOAD_BINDING, arp_any.reload_status_version = saved


def model_suite() -> None:
    migration: Any = _load(
        "ftf_0075",
        ROOT / "apps" / "api" / "alembic" / "versions" / "0075_adapter_reload_records.py",
    )
    columns = {c.name for c in arr.AdapterReloadRecord.__table__.columns}
    check(
        "X5 the model's statuses are the migration's, and neither admits a qualification value",
        arr.STATUSES == migration.STATUSES == ("smoke_passed", "smoke_failed")
        and not any("qualif" in s for s in arr.STATUSES),
    )
    check(
        f"X5 the model maps exactly the migration's table ({sorted(columns)})",
        arr.AdapterReloadRecord.__tablename__ == migration.TABLE == "adapter_reload_records"
        and columns
        == {
            "id", "seq", "organization_id", "project_id", "model_version_id",
            "base_model_version_id", "adapter_weights_digest", "base_weights_digest",
            "probe_prompt_sha256", "decoding_sha256", "serving_profile", "simulated", "status",
            "failure_code", "max_logit_delta", "answer_sha256", "base_answer_sha256",
            "answer_token_ids", "created_by", "created_at",
        },
    )  # fmt: skip
    check(
        "X5 the migration points at a revision, never pins a head by equality",
        migration.revision == "0075_adapter_reload_records"
        and isinstance(migration.down_revision, str),
    )


def main() -> None:
    model_suite()
    writer_suite()
    status_suite()
    command_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
