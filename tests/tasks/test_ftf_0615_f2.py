#!/usr/bin/env python3
# mypy: disable-error-code="assignment,method-assign,index,attr-defined,arg-type,name-defined,misc"
# ruff: noqa: E501
"""FTF-0615 F2 -- the owed gateway proof, the store going away, the loop detector's state.

* GATEWAY: tests/integration/test_ftf_0615_f2_gateway.py with no gateway (no env, part of it, a
  non-https URL) prints BLOCKED_EXTERNAL and exits 2, never 0. Its checks are shown able to
  fail: run with a scripted model behind the real hook they pass for identical answers and fail
  for answers that never repeat, and for a gateway that fails every request.
* STORE: PostgreSQL unreachable (`OperationalError` / `InterfaceError`) while the suite is read,
  while the route is resolved, or when the run is recorded -> `blocked`,
  `evaluation_store_unavailable`, nothing recorded (Law 17); any other database error is not
  hidden behind that code (it propagates).
* LOOP STATE: an idempotent write repeated (one idempotency key): the first call changes the
  state and is never counted, so the fourth -- the third in the unchanged state -- is the loop.

No database, gateway or object store is needed (the FTF-0614-P2 harness); the real-service
halves are tests/integration/test_ftf_0615_f2_real_store.py and the gateway proof.

Run: uv run python3 tests/tasks/test_ftf_0615_f2.py
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError  # noqa: E402
from workers.evaluation import gateway_route as gr  # noqa: E402
from workers.evaluation import job_runner as jr  # noqa: E402

CID = "FTF-0615-F2"
FAILURES: list[str] = []
CHECKS = [0]
GATEWAY = ROOT / "tests" / "integration" / "test_ftf_0615_f2_gateway.py"


def check(area: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID} {area}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


t15 = _load("ftf_0615_task", ROOT / "tests" / "tasks" / "test_ftf_0615.py")
s3 = _load("ftf_0615_s3_task", ROOT / "tests" / "tasks" / "test_ftf_0615_s3.py")
p2 = t15.p2
adapters = _load(
    "sovra_test_support_runaway_adapters", ROOT / "tests" / "support" / "runaway_adapters.py"
)
gateway = _load("ftf_0615_f2_gateway", GATEWAY)
ROUTE = gr.GatewayRoute(
    alias="eval-route",
    scheme="https",
    host="gateway.example",
    port=443,
    address="203.0.113.7",
    base_path="",
    connection_id=uuid.uuid4(),
    credential="x",
)


# ---------------------------------------------------------------------------------------- GATEWAY


def part_gateway_blocked() -> None:
    base = {k: v for k, v in os.environ.items() if k not in gateway.NEEDS}
    for label, extra in (
        ("no gateway env at all", {}),
        (
            "no key",
            {"SOVRA_LITELLM_GATEWAY_URL": "https://gw.example", "SOVRA_LITELLM_MODEL_ROUTE": "r"},
        ),
        (
            "a blank route",
            {
                "SOVRA_LITELLM_GATEWAY_URL": "https://gw.example",
                "SOVRA_LITELLM_GATEWAY_KEY": "k",
                "SOVRA_LITELLM_MODEL_ROUTE": "  ",
            },
        ),
        (
            "a plain-http gateway",
            {
                "SOVRA_LITELLM_GATEWAY_URL": "http://gw.example",
                "SOVRA_LITELLM_GATEWAY_KEY": "k",
                "SOVRA_LITELLM_MODEL_ROUTE": "r",
            },
        ),
    ):
        done = subprocess.run(
            [sys.executable, str(GATEWAY)],
            cwd=str(ROOT),
            env={**base, **extra},
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        check(
            "GATEWAY",
            f"{label}: BLOCKED_EXTERNAL, exit 2, never a pass ({done.returncode}, {done.stdout.strip()[:160]!r})",
            done.returncode == 2 and done.stdout.startswith("BLOCKED_EXTERNAL"),
        )


def _scripted(mode: str) -> Any:
    sent: list[int] = []

    def transport(_route: Any, _body: dict[str, object]) -> object:
        sent.append(1)
        n = len(sent)
        if mode == "fails":
            raise ConnectionError("the gateway is down")
        answer = dict(t15._ANSWER, id=f"chatcmpl-{n}", created=n)
        if mode == "vary":
            answer["choices"] = [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": f"answer {n}"},
                }
            ]
        if mode == "abab":
            answer["choices"] = [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "ab"[n % 2]},
                }
            ]
        return answer

    return transport


def part_gateway_logic() -> None:
    failures, count = gateway.prove(ROUTE, _scripted("same"))
    check(
        "GATEWAY",
        f"its checks pass for a model that answers identically ({count} checks, {failures[:2]})",
        failures == [] and count >= 7,
    )
    failures, _ = gateway.prove(ROUTE, _scripted("abab"))
    check(
        "GATEWAY",
        f"... and for two alternating answers (the loop at the fifth turn, the third 'a') ({failures[:2]})",
        failures == [],
    )
    failures, _ = gateway.prove(ROUTE, _scripted("vary"))
    check(
        "GATEWAY",
        f"they fail for a model whose answers never repeat (no loop is no pass) ({len(failures)})",
        any("a. a turn is refused as the loop" in f for f in failures),
    )
    failures, _ = gateway.prove(ROUTE, _scripted("fails"))
    check(
        "GATEWAY",
        f"they fail for a gateway that fails every request ({len(failures)})",
        any("no request failed" in f for f in failures)
        and any("b. exactly 2 + 1 + 1 requests" in f for f in failures),
    )


# ------------------------------------------------------------------------------------------ STORE


def _run(h: Any, *args: Any) -> Any:
    """The run's result; an exception that escaped it (an untyped crash) as a result that fails
    every check by name."""
    from types import SimpleNamespace

    try:
        return h.run(*args)
    except Exception as exc:  # noqa: BLE001 -- the escaped exception is the evidence
        return SimpleNamespace(
            status=f"raised {type(exc).__name__}",
            code=None,
            evaluation_run_id=None,
            run_status=None,
            case_outcomes=(),
        )


def _down(kind: type) -> BaseException:
    return kind("SELECT 1", {}, Exception("connection refused"))


def part_store() -> None:
    for kind in (OperationalError, InterfaceError):
        h = p2.Harness(load_error=_down(kind))
        result = _run(h)
        check(
            "STORE",
            f"{kind.__name__} reading the suite -> blocked evaluation_store_unavailable, nothing recorded ({result.status}, {result.code})",
            (result.status, result.code) == ("blocked", jr.CODE_STORE_UNAVAILABLE)
            and h.sink == []
            and result.evaluation_run_id is None,
        )
    check(
        "STORE",
        "the code is evaluation_store_unavailable",
        jr.CODE_STORE_UNAVAILABLE == "evaluation_store_unavailable",
    )

    for kind in (OperationalError, InterfaceError):
        h = p2.Harness()
        saved = jr.record_bridge_run

        def failing(*_a: Any, kind: type = kind, **_k: Any) -> Any:
            raise _down(kind)

        jr.record_bridge_run = failing
        try:
            result = _run(h)
        finally:
            jr.record_bridge_run = saved
        check(
            "STORE",
            f"{kind.__name__} recording the run -> blocked evaluation_store_unavailable, never recorded ({result.status}, {result.code}, {dict(result.case_outcomes)})",
            (result.status, result.code) == ("blocked", jr.CODE_STORE_UNAVAILABLE)
            and result.evaluation_run_id is None
            and result.run_status is None
            and dict(result.case_outcomes) == dict.fromkeys(("c-01", "c-02", "c-03"), "completed"),
        )

    saved_route = jr._resolve_route

    def route_down(*_a: Any, **_k: Any) -> Any:
        raise _down(OperationalError)

    jr._resolve_route = route_down
    try:
        h = p2.Harness()
        result = _run(h, p2.request(model_route="eval-route", gateway_connection_id=uuid.uuid4()))
    finally:
        jr._resolve_route = saved_route
    check(
        "STORE",
        f"OperationalError resolving the route -> blocked evaluation_store_unavailable, nothing runs ({result.status}, {result.code}, {h.events})",
        (result.status, result.code) == ("blocked", jr.CODE_STORE_UNAVAILABLE)
        and "record" not in h.events,
    )

    # any other database error is not hidden behind the store-down code
    for where in ("load", "record"):
        h = p2.Harness(load_error=_down(IntegrityError) if where == "load" else None)
        saved = jr.record_bridge_run
        if where == "record":

            def integrity(*_a: Any, **_k: Any) -> Any:
                raise _down(IntegrityError)

            jr.record_bridge_run = integrity
        try:
            try:
                result = h.run()
                got: str = f"returned {result.status}/{result.code}"
            except IntegrityError:
                got = "raised IntegrityError"
        finally:
            jr.record_bridge_run = saved
        check(
            "STORE",
            f"an IntegrityError while {where}ing is not reported as the store being down ({got})",
            got == "raised IntegrityError",
        )


# ------------------------------------------------------------------------------------- LOOP STATE


def part_loop_state() -> None:
    adapter = adapters.build(adapters.IdempotentWrite)
    h = p2.Harness()
    result = h.run(
        p2.request(
            expected_source_fingerprint=adapter.attest().source_fingerprint,
            limits=p2.limits(
                max_steps=6, allowed_tools=frozenset({"search_records", "create_note"})
            ),
        ),
        adapter=adapter,
    )
    check(
        "LOOP STATE",
        f"the first idempotent write changes the state and is not counted: the fourth is the loop ({adapter.refusals})",
        adapter.refusals == [None, None, None, "loop_detected", "loop_detected"],
    )
    terms = s3._terminations(h) if h.sink else {}
    got = terms.get("c-01")
    check(
        "LOOP STATE",
        f"the case ends loop_detected, model_fail, 4 real calls ({result.status}, {h.categories().get('c-01')}, {got})",
        result.status == "recorded"
        and h.categories().get("c-01") == "model_fail"
        and got is not None
        and (got.reason, got.steps_used, got.step_unit) == ("loop_detected", 4, "tool_dispatch"),
    )


class _SweepS3:
    """A scripted evaluation bucket for the sweep: ListObjectsV2 pages of `page` keys under the
    asked prefix only (as S3 does), deletes recorded; `fail` makes listing or deleting raise."""

    def __init__(self, objects: dict[str, str], page: int = 2) -> None:
        self.objects, self.page, self.fail = dict(objects), page, ""
        self.prefixes: list[str] = []
        self.deleted: list[str] = []

    def list_objects_page(self, bucket: str, *, prefix: str, token: str = "") -> Any:
        from app.services.storage_semantics_client import S3Error

        if self.fail == "list":
            raise S3Error(503, "SlowDown", "down", "")
        self.prefixes.append(prefix)
        keys = sorted(k for k in self.objects if k.startswith(prefix))
        start = int(token or 0)
        chunk = keys[start : start + self.page]
        more = start + self.page < len(keys)
        return [{"Key": k, "LastModified": self.objects[k]} for k in chunk], (
            str(start + self.page) if more else None
        )

    def delete_object(self, bucket: str, key: str) -> None:
        from app.services.storage_semantics_client import S3Error

        if self.fail == "delete":
            raise S3Error(503, "SlowDown", "down", "")
        self.deleted.append(key)
        del self.objects[key]


def part_sweep() -> None:
    """FTF-0615-F2-D: the sweep of case artifacts no recorded run references."""
    import contextlib
    from datetime import UTC, datetime, timedelta

    from workers.evaluation import artifact_sweep as sw
    from workers.evaluation.case_artifact_writer import CaseArtifactStorage

    org, other = uuid.uuid4(), uuid.uuid4()
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    old = (now - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    fresh = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    edge = (now - timedelta(seconds=sw.GRACE_FLOOR_SECONDS - 1)).isoformat()

    def key(o: uuid.UUID, kind: str = "raw_output", run: str = "") -> str:
        run = run or uuid.uuid4().hex
        return f"organizations/{o}/evaluation-case-artifacts/{uuid.uuid4()}/{run}.{kind}.json"

    orphan, young, recorded, near = key(org), key(org, "tool_trace"), key(org), key(org)
    stray = f"organizations/{org}/evaluation-case-artifacts/{uuid.uuid4()}/notes.txt"
    foreign = key(other)
    objects = {orphan: old, young: fresh, recorded: old, near: edge, stray: old, foreign: old}
    storage = CaseArtifactStorage.__new__(CaseArtifactStorage)
    object.__setattr__(storage, "bucket", "sovra-evaluation")

    def session(rows: Any, tenant: str | None = None) -> Any:
        """A session over case rows `(uri, uri)` (this organization's) or `(org, uri, uri)`, which
        applies the query's own organization predicate, so a reader that filtered wrongly sees
        another organization's rows."""

        def execute(_self: Any, query: Any) -> Any:
            if "current_setting" in str(query):
                return type("R", (), {"scalar": lambda _s: tenant})()
            compiled = query.compile()
            sql, params = str(compiled), compiled.params
            want = next(v for k, v in params.items() if k.startswith("organization_id"))
            full = [r if len(r) == 3 else (org, *r) for r in rows]
            if "organization_id = " in sql:
                kept = [r[1:] for r in full if r[0] == want]
            elif "organization_id != " in sql:
                kept = [r[1:] for r in full if r[0] != want]
            else:
                kept = [r[1:] for r in full]
            return type("R", (), {"all": lambda _s: kept})()

        tenant = str(org) if tenant is None else tenant

        @contextlib.contextmanager
        def open_session() -> Any:
            if isinstance(rows, BaseException):
                raise rows
            yield type("S", (), {"execute": execute})()

        return open_session

    rows = [(f"s3://sovra-evaluation/{recorded}", None)]
    s3 = _SweepS3(objects)
    got = sw.sweep_orphan_artifacts(storage, session(rows), org, now=now, client=s3)
    check("SWEEP", f"a full sweep: swept ({got.document()})", got.status == "swept")
    check(
        "SWEEP", "(a) an unrecorded artifact past the grace period is deleted", orphan in s3.deleted
    )
    check(
        "SWEEP", "(b) an unrecorded artifact inside the grace period is kept", young in s3.objects
    )
    check("SWEEP", "(b) ... one second inside the grace period is kept too", near in s3.objects)
    check("SWEEP", "(c) an artifact a recorded case row references is kept", recorded in s3.objects)
    check(
        "SWEEP",
        "(d) another organization's prefix is never listed nor touched",
        foreign in s3.objects and set(s3.prefixes) == {sw.artifact_prefix(org)},
    )
    check(
        "SWEEP", "a key under the prefix that is not a case artifact is kept", stray in s3.objects
    )
    check(
        "SWEEP",
        f"the counts: 5 listed over 3 pages, 1 referenced, 2 within grace, 1 other, 1 deleted ({got.document()})",
        (got.listed, got.referenced, got.within_grace, got.not_an_artifact, got.deleted)
        == (5, 1, 2, 1, 1)
        and len(s3.prefixes) == 3,
    )
    for label, fail, rows_now, code in (
        ("the store's listing fails", "list", rows, sw.CODE_STORAGE_UNAVAILABLE),
        (
            "the database is unreachable",
            "",
            OperationalError("x", {}, Exception()),
            sw.CODE_STORE_UNAVAILABLE,
        ),
    ):
        s3 = _SweepS3(objects)
        s3.fail = fail
        got = sw.sweep_orphan_artifacts(storage, session(rows_now), org, now=now, client=s3)
        check(
            "SWEEP",
            f"(e) {label}: blocked {code}, nothing deleted ({got.document()})",
            got.status == "blocked"
            and got.code == code
            and not s3.deleted
            and got.deleted == 0
            and got.listed == (0 if fail == "list" else 5),
        )
    s3 = _SweepS3(objects)
    s3.fail = "delete"
    got = sw.sweep_orphan_artifacts(storage, session(rows), org, now=now, client=s3)
    check(
        "SWEEP",
        f"(e) a delete that fails stops the sweep, blocked, visible ({got.document()})",
        got.status == "blocked"
        and got.code == sw.CODE_STORAGE_UNAVAILABLE
        and orphan in s3.objects
        and got.listed == 5,
    )
    for grace in (sw.GRACE_FLOOR_SECONDS - 1, 3600, 0):
        s3 = _SweepS3(objects)
        got = sw.sweep_orphan_artifacts(
            storage, session(rows), org, grace_seconds=grace, now=now, client=s3
        )
        check(
            "SWEEP",
            f"a grace of {grace}s below the {sw.GRACE_FLOOR_SECONDS}s floor is refused, nothing listed",
            got.code == sw.CODE_GRACE_BELOW_FLOOR and not s3.prefixes and not s3.deleted,
        )
    s3 = _SweepS3({k: v for k, v in objects.items() if k != recorded} | {recorded: "garbled"})
    got = sw.sweep_orphan_artifacts(storage, session([]), org, now=now, client=s3)
    check("SWEEP", "an unreadable LastModified is never old enough", recorded in s3.objects)
    # the in-flight guard: a run is judged by its NEWEST artifact (it is recorded right after it)
    run = uuid.uuid4().hex
    first, latest = key(org, run=run), key(org, "tool_trace", run=run)
    done = uuid.uuid4().hex
    done_a, done_b = key(org, run=done), key(org, "tool_trace", run=done)
    s3 = _SweepS3({first: old, latest: fresh, done_a: old, done_b: old}, page=10)
    got = sw.sweep_orphan_artifacts(storage, session([]), org, now=now, client=s3)
    check(
        "SWEEP",
        f"a run still writing (one artifact past the grace, its newest inside it): both kept ({got.document()})",
        first in s3.objects and latest in s3.objects,
    )
    check(
        "SWEEP",
        "a run whose newest artifact is past the grace and never recorded: all of it deleted",
        done_a not in s3.objects and done_b not in s3.objects and got.deleted == 2,
    )
    rec = uuid.uuid4().hex
    rec_a, rec_b = key(org, run=rec), key(org, "tool_trace", run=rec)
    s3 = _SweepS3({rec_a: old, rec_b: old})
    sw.sweep_orphan_artifacts(
        storage, session([(f"s3://sovra-evaluation/{rec_a}", None)]), org, now=now, client=s3
    )
    check(
        "SWEEP",
        "a run a recorded row references is kept whole",
        rec_a in s3.objects and rec_b in s3.objects,
    )
    # another organization's row naming this organization's object is not this organization's
    mine = key(org)
    s3 = _SweepS3({mine: old})
    got = sw.sweep_orphan_artifacts(
        storage, session([(other, f"s3://sovra-evaluation/{mine}", None)]), org, now=now, client=s3
    )
    check(
        "SWEEP",
        f"the rows read are this organization's only ({got.document()})",
        mine not in s3.objects,
    )
    # an object written exactly at the cutoff is past it; a later one is not
    at, after = key(org), key(org)
    cut = now - timedelta(seconds=sw.GRACE_FLOOR_SECONDS)
    s3 = _SweepS3({at: cut.isoformat(), after: (cut + timedelta(seconds=1)).isoformat()})
    sw.sweep_orphan_artifacts(storage, session([]), org, now=now, client=s3)
    check(
        "SWEEP",
        "written exactly at the cutoff: deleted; a second later: kept",
        at not in s3.objects and after in s3.objects,
    )
    # malformed listing entries are kept and never crash the sweep
    odd = _SweepS3({})
    odd.list_objects_page = lambda bucket, *, prefix, token="": (  # type: ignore[method-assign]
        [{"Key": 5, "LastModified": old}, {"Key": key(org), "LastModified": 5}, {"Key": key(org)}],
        None,
    )
    got = sw.sweep_orphan_artifacts(storage, session([]), org, now=now, client=odd)
    check(
        "SWEEP",
        f"a non-text key, a non-text or missing time: kept, counted, no crash ({got.document()})",
        (got.status, got.not_an_artifact, got.within_grace, got.deleted) == ("swept", 1, 2, 0),
    )
    check(
        "SWEEP",
        "the result document carries every count",
        sw.SweepResult("swept", None, 7, 1, 2, 3, 1).document()
        == {
            "status": "swept",
            "code": None,
            "listed": 7,
            "referenced": 1,
            "within_grace": 2,
            "not_an_artifact": 3,
            "deleted": 1,
        },
    )
    # a run split across list pages, its fresh artifact on the later page: kept whole
    split = uuid.uuid4().hex
    early = f"organizations/{org}/evaluation-case-artifacts/{'0' * 8}-0000-4000-8000-{'0' * 12}/{split}.raw_output.json"
    late = f"organizations/{org}/evaluation-case-artifacts/{'f' * 8}-ffff-4fff-8fff-{'f' * 12}/{split}.tool_trace.json"
    filler = {key(org): old for _ in range(4)}
    s3 = _SweepS3({early: old, late: fresh, **filler}, page=2)
    got = sw.sweep_orphan_artifacts(storage, session([]), org, now=now, client=s3)
    check(
        "SWEEP",
        f"a run split across pages, its fresh artifact on the last page: kept whole ({len(s3.prefixes)} pages, {got.document()})",
        early in s3.objects and late in s3.objects and len(s3.prefixes) == 3 and got.deleted == 4,
    )
    # a session scoped to another organization (or none) would read no rows: refused, nothing deleted
    for label, scoped in (
        ("another organization's", str(other)),
        ("no organization's", ""),
        ("not exactly this organization's (capitals, a space)", f" {str(org).upper()}"),
    ):
        s3 = _SweepS3(objects)
        got = sw.sweep_orphan_artifacts(storage, session(rows, scoped), org, now=now, client=s3)
        check(
            "SWEEP",
            f"a session that is {label}: blocked {sw.CODE_TENANT_MISMATCH}, nothing deleted ({got.document()})",
            got.code == sw.CODE_TENANT_MISMATCH and not s3.deleted and got.listed == 5,
        )
    # the key must be exactly an artifact's: a suffix after `.json` is not one
    tail = key(org) + ".bak"
    s3 = _SweepS3({tail: old})
    got = sw.sweep_orphan_artifacts(storage, session([]), org, now=now, client=s3)
    check(
        "SWEEP",
        f"a key with a suffix after the artifact name is kept ({got.document()})",
        tail in s3.objects,
    )
    many = {key(org): old for _ in range(7)}
    s3 = _SweepS3(many, page=2)
    got = sw.sweep_orphan_artifacts(storage, session([]), org, now=now, client=s3)
    check(
        "SWEEP",
        f"a listing over the page size covers every page: 7 objects, 4 pages, all 7 judged ({got.document()})",
        got.listed == 7 and got.deleted == 7 and len(s3.prefixes) == 4 and not s3.objects,
    )


def part_list_page() -> None:
    """FTF-0615-F2-D: the client's ListObjectsV2 page (the sweep's only listing)."""
    from app.services.storage_semantics_client import S3Client, S3Credentials, S3Endpoint, S3Error

    def client(body: str) -> Any:
        c = S3Client(S3Endpoint("http", "127.0.0.1", 9, "us-east-1"), S3Credentials("a", "b"))
        sent: list[Any] = []

        def request(method: str, bucket: str, key: str = "", **kw: Any) -> Any:
            sent.append((method, bucket, key, kw.get("query")))
            return 200, {}, body.encode()

        c._request = request
        return c, sent

    ns = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'
    two = f"<ListBucketResult {ns}><IsTruncated>true</IsTruncated><NextContinuationToken>t2</NextContinuationToken><Contents><Key>p/a</Key><LastModified>2026-12-01T00:00:00.000Z</LastModified></Contents><Contents><Key>p/b</Key><LastModified>2026-12-02T00:00:00.000Z</LastModified></Contents></ListBucketResult>"
    c, sent = client(two)
    page, token = c.list_objects_page("bkt", prefix="p/", token="t1", max_keys=2)
    check(
        "LIST",
        f"a truncated page: its objects and the next token ({page}, {token})",
        [o.get("Key") for o in page] == ["p/a", "p/b"]
        and page[0].get("LastModified") == "2026-12-01T00:00:00.000Z"
        and token == "t2",
    )
    check(
        "LIST",
        f"the request: GET the bucket, ListObjectsV2 by prefix, the token carried ({sent})",
        sent
        == [
            (
                "GET",
                "bkt",
                "",
                {"list-type": "2", "prefix": "p/", "max-keys": "2", "continuation-token": "t1"},
            )
        ],
    )
    c, sent = client(two)
    c.list_objects_page("bkt", prefix="p/")
    check("LIST", "the first page sends no token", "continuation-token" not in sent[0][3])
    one = f"<ListBucketResult {ns}><IsTruncated>false</IsTruncated><Contents><Key>p/z</Key></Contents></ListBucketResult>"
    page, token = client(one)[0].list_objects_page("bkt", prefix="p/")
    check(
        "LIST",
        "the last page (one object): no next token",
        token is None and [o["Key"] for o in page] == ["p/z"],
    )
    empty = f"<ListBucketResult {ns}><IsTruncated>false</IsTruncated></ListBucketResult>"
    check(
        "LIST",
        "an empty listing",
        client(empty)[0].list_objects_page("bkt", prefix="p/") == ([], None),
    )
    check(
        "LIST",
        "a body that is no listing at all",
        client("<x>text</x>")[0].list_objects_page("bkt", prefix="p/") == ([], None),
    )
    for given, following in (("t1", "T1"), ("T1", "t1")):
        body = two.replace("<NextContinuationToken>t2", f"<NextContinuationToken>{following}")
        page, token = client(body)[0].list_objects_page("bkt", prefix="p/", token=given)
        check(
            "LIST",
            f"tokens are opaque and case-sensitive: {given!r} then {following!r} advances",
            token == following,
        )
    for label, body in (
        (
            "truncated with no token",
            f"<ListBucketResult {ns}><IsTruncated>true</IsTruncated></ListBucketResult>",
        ),
        ("truncated with the same token", two.replace("t2", "t1")),
    ):
        try:
            client(body)[0].list_objects_page("bkt", prefix="p/", token="t1")
            outcome = "no error"
        except S3Error as exc:
            outcome = exc.code
        check(
            "LIST",
            f"{label}: refused, never paged forever ({outcome})",
            outcome == "MalformedResponse",
        )


def part_cli() -> None:
    """FTF-0615-F2-D: `python -m workers.evaluation sweep-artifacts` (the sweep itself replaced)."""
    import base64
    import contextlib
    import io
    import json as _json

    from workers.evaluation import __main__ as cli
    from workers.evaluation import artifact_sweep as sw

    org = uuid.uuid4()
    s3_env = {
        "SOVRA_EVALUATION_S3_ENDPOINT": "http://127.0.0.1:9",
        "SOVRA_EVALUATION_S3_BUCKET": "sovra-evaluation",
        "SOVRA_EVALUATION_S3_ACCESS_KEY": "a",
        "SOVRA_EVALUATION_S3_SECRET_KEY": "b",
        "SOVRA_EVALUATION_S3_SSE_C_KEY": base64.b64encode(b"k" * 32).decode(),
    }
    calls: list[dict[str, Any]] = []
    outcome = {"result": sw.SweepResult("swept", None, 3, 1, 1, 0, 1)}
    real = sw.sweep_orphan_artifacts

    def fake(storage: Any, open_session: Any, organization_id: Any, **kw: Any) -> Any:
        calls.append({"bucket": storage.bucket, "org": organization_id, **kw})
        return outcome["result"]

    def run(argv: list[str], environ: dict[str, str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, environ)
        return code, out.getvalue(), err.getvalue()

    sw.sweep_orphan_artifacts = fake
    try:
        base = ["sweep-artifacts", "--organization-id", str(org)]
        code, out, err = run(base, dict(s3_env))
        check(
            "CLI",
            f"no database URL: a usage error, exit 2 ({code}, {err!r})",
            code == 2 and "SOVRA_DATABASE_URL" in err and not calls,
        )
        code, out, _ = run(base, {"SOVRA_DATABASE_URL": "sqlite://"})
        check(
            "CLI",
            f"no evaluation store configured: blocked, exit 3 ({code}, {out!r})",
            code == 3
            and _json.loads(out)["code"] == "case_artifact_storage_not_configured"
            and not calls,
        )
        env = {"SOVRA_DATABASE_URL": "sqlite://", **s3_env}
        code, out, _ = run(base, env)
        check(
            "CLI",
            f"a sweep: exit 0, the result document printed, the floor as the default grace ({code}, {calls})",
            code == 0
            and _json.loads(out) == outcome["result"].document()
            and calls[-1]["grace_seconds"] == sw.GRACE_FLOOR_SECONDS
            and calls[-1]["org"] == org
            and calls[-1]["bucket"] == "sovra-evaluation",
        )
        run([*base, "--grace-seconds", "200000"], env)
        check("CLI", "a grace given is passed on", calls[-1]["grace_seconds"] == 200000)
        outcome["result"] = sw.SweepResult("blocked", sw.CODE_STORE_UNAVAILABLE)
        code, out, _ = run(base, env)
        check(
            "CLI",
            f"a blocked sweep: exit 3 ({code})",
            code == 3 and _json.loads(out)["status"] == "blocked",
        )
    finally:
        sw.sweep_orphan_artifacts = real
    seen: list[str] = []
    original = cli.run_development_suite_command

    def stand_in(args: Any, environ: Any) -> tuple[int, dict[str, object]]:
        seen.append(args.command)
        return 0, {"ok": 1}

    cli.run_development_suite_command = stand_in
    try:
        ids = ["--organization-id", str(org), "--project-id", str(org), "--suite-id", str(org)]
        rest = [
            "--model-version-id",
            str(org),
            "--adapter",
            "a",
            "--expected-source-fingerprint",
            "f",
        ]
        more = ["--tenant-namespace", "t", "--bridge-run-id", "b", "--max-steps", "1"]
        last = ["--case-seconds", "1", "--run-seconds", "1", "--allowed-tool", "x"]
        code, out, _ = run(["run-development-suite", *ids, *rest, *more, *last], {})
        check(
            "CLI",
            f"run-development-suite still reaches its own command ({seen})",
            seen == ["run-development-suite"] and code == 0,
        )
    finally:
        cli.run_development_suite_command = original


def main() -> None:
    part_gateway_blocked()
    part_gateway_logic()
    part_store()
    part_loop_state()
    part_sweep()
    part_list_page()
    part_cli()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} gateway, store and loop state: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
