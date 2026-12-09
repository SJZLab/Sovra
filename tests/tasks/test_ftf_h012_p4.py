"""FTF-H012-P4 task proof (no database, no object store, no network): REST import controls.

FINE_TUNING_FACTORY_RELEASE_1.md Section 67.1, REST JSON/JSONL row: "Bounded pagination/cursors,
429 backoff, version/ETag or content snapshot, cancellation"; agent traces: "Explicit export of
approved fields/time range". Control-plane rulings for FTF-H012-P4 (2026-12-08):

C  cancel: an ingestion no step holds ends `cancelled` at once (its partial extract removed); a
   running step ends it at its next page boundary; nothing partial is published; a second cancel
   or a cancel of a final ingestion is `ingestion_not_cancellable`; exactly one of `completed` and
   `cancelled` wins, both orders (the access-control half runs on PostgreSQL in
   tests/integration/test_ftf_h012_p4_rest_controls.py).
D  de-duplication on a declared record key: same key and content dropped and counted, same key
   and other content `source_changed`, none without a record key, bounded (`MAX_KEY_DIGESTS`);
   the state rides in the committed position, so a resume rebuilds it exactly; a cursor the
   export already followed -- in this step or an earlier one -- is `source_cursor_loop`.
T  traces: a typed time range, its query parameters, a declared schema; records outside either
   are refused with typed codes.
R  429: the wait is on the step clock, after the stream is closed, at most `MAX_STEP_WAIT_S`; a
   longer Retry-After ends the step blocked with `not_before` (no step calls the source before
   it); a hostile Retry-After is a typed failure, never a long block.

F  FTF-H012-P4-F1: the ingestion handlers run off the event loop (a `/run` or a create in flight
   never stops another request, on a real uvicorn loop); tests/security/async_handler_check.py
   finds no unexcepted await-less `async def` handler in the real app; a CHECK or trigger
   refusal on a cancel's write is the typed `ingestion_not_cancellable`; the three default-budget
   callers' deadline and body budget are pinned (the row-lock race runs on PostgreSQL, L9).

Every behaviour is checked here by assertion (fast, so a mutant fails in seconds); the live
proofs are in tests/integration/test_ftf_h012_p4_rest_controls.py.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import importlib.util
import json
import logging
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy.orm import Session  # noqa: E402

from app.datasets import dataset_source_ingestion_routes as routes  # noqa: E402
from app.datasets import dataset_source_ingestion_service as service  # noqa: E402
from app.datasets import dataset_source_ingestion_store as store  # noqa: E402
from app.datasets import source_ingestion as si  # noqa: E402
from app.datasets import source_rest as rest  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "h012p3", ROOT / "tests" / "tasks" / "test_ftf_h012_p3.py"
)
assert _spec is not None and _spec.loader is not None
p3 = importlib.util.module_from_spec(_spec)
sys.modules["h012p3"] = p3
_spec.loader.exec_module(p3)
h1 = p3.h1

CID = "FTF-H012-P4"
FAILURES: list[str] = []
NOW = h1.NOW


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}", flush=True)
    if not ok:
        FAILURES.append(f"[{CID} {part}] {label}")


code_of = h1.code_of


def Paged(n: int = 120, page: int = 50) -> Any:  # noqa: N802 -- a fake API, as P3's
    """P3's fake API, paging by its own `page` whatever page size the grant asks for."""
    api = p3.FakeAPI(n=n, page=page)
    served = api.handle

    def handle(url: str, headers: dict[str, str]) -> Any:
        parts = urlsplit(url)
        kept = [kv for kv in parts.query.split("&") if kv and not kv.startswith("limit=")]
        return served(urlunsplit(parts._replace(query="&".join(kept))), headers)

    api.handle = handle
    return api


def api_grant(**changes: Any) -> rest.RestSourceGrant:
    return p3.grant("api", **changes)


def trace_grant(**changes: Any) -> rest.RestSourceGrant:
    # The declared trace keys given here win over P3's defaults.
    return rest.parse_rest_source_grant(
        {**p3.traced({**p3.CONFIG}), **changes}, p3.CREDENTIAL, source_type="agent_traces"
    )


def pin(g: rest.RestSourceGrant, api: Any) -> rest.RestSnapshot:
    with h1.wire(api):
        return rest.snapshot_rest_source(g, p3.transport(), sleep=lambda s: None, clock=lambda: NOW)


def chunks(
    g: rest.RestSourceGrant, snap: rest.RestSnapshot, api: Any, position: object = None, **kw: Any
) -> list[si.ExtractChunk]:
    with h1.wire(api):
        return list(rest.rest_extract_chunks(g, snap, p3.transport(), position, **kw))


class Clock:
    """A step clock's time, moved only by the waits it is asked for."""

    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


# -- R: 429 back-off on the step clock ----------------------------------------------------------


def part_r() -> None:
    c = Clock()
    step = si.StepClock(240.0, now=c.now, sleep=c.sleep)
    check("R", "the longest wait a step spends on its own clock is 5 s", si.MAX_STEP_WAIT_S == 5.0)
    waited = [step.wait(5.0), step.wait(5.0001), step.wait(-0.1), step.wait(0.0)]
    check(
        "R",
        f"StepClock.wait: up to 5 s waits on the clock, more or less than 0 does not ({waited}, "
        f"{c.sleeps})",
        waited == [True, False, False, True] and c.sleeps == [5.0, 0.0],
    )
    tight = Clock()
    short = si.StepClock(3.0, now=tight.now, sleep=tight.sleep)
    edge = [short.wait(2.999), short.wait(0.001)]
    check(
        "R",
        f"StepClock.wait: a wait the step has no time left for is not taken ({edge}, "
        f"{tight.sleeps})",
        edge == [True, False] and tight.sleeps == [2.999],
    )

    # A Retry-After within the step's wait: waited on the clock, after the 429's stream closed.
    api = Paged(n=10, page=5)
    api.statuses = [(429, {"Retry-After": "2"})]
    c = Clock()
    seen_open: list[bool] = []
    with h1.wire(api) as streams:

        def sleep(seconds: float) -> None:
            seen_open.append(any(not s.closed for s in streams))
            c.sleep(seconds)

        step = si.StepClock(240.0, now=c.now, sleep=sleep)
        snap = rest.snapshot_rest_source(api_grant(), p3.transport(), clock=lambda: NOW, step=step)
    check(
        "R",
        f"a 2 s Retry-After is waited on the step clock with no stream open ({c.sleeps}, "
        f"{seen_open})",
        c.sleeps == [2.0] and seen_open == [False] and snap.version == "snap-1",
    )

    # A Retry-After past the step's wait: no wait; transient, carrying its seconds.
    api = Paged(n=10, page=5)
    api.statuses = [(429, {"Retry-After": "6"})]
    c = Clock()
    with h1.wire(api):
        try:
            rest.snapshot_rest_source(
                api_grant(),
                p3.transport(),
                clock=lambda: NOW,
                step=si.StepClock(240.0, now=c.now, sleep=c.sleep),
            )
            limited: Any = None
        except si.SourceIngestionError as exc:
            limited = exc
    check(
        "R",
        f"a 6 s Retry-After is not waited: transient source_rate_limited with 6 s "
        f"({getattr(limited, 'code', None)}, {getattr(limited, 'retry_after', None)}, {c.sleeps})",
        limited is not None
        and (limited.code, limited.transient, limited.retry_after)
        == ("source_rate_limited", True, 6.0)
        and c.sleeps == []
        and len(api.requests) == 1,
    )

    # Hostile Retry-After values are typed failures, never a block.
    http_date = (NOW + timedelta(seconds=120)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    past_date = (NOW - timedelta(days=1)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    far_date = (NOW + timedelta(days=7)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    for value, want in {
        None: 1.0,
        "0": 0.0,
        " 7 ": 7.0,
        "900": 900.0,
        http_date: 120.0,
        past_date: 0.0,
        "901": "source_retry_after_excessive",
        "604800": "source_retry_after_excessive",
        "9999999999": "source_retry_after_excessive",
        far_date: "source_retry_after_excessive",
        "-1": "source_retry_after_invalid",
        "1.5": "source_retry_after_invalid",
        "1e9": "source_retry_after_invalid",
        "NaN": "source_retry_after_invalid",
        "inf": "source_retry_after_invalid",
        "": "source_retry_after_invalid",
        "soon": "source_retry_after_invalid",
        "Wed, 21 Oct 2015 07:28:00": "source_retry_after_invalid",
    }.items():
        got: object = code_of(lambda value=value: rest._retry_after(value, NOW))
        if got is None:
            got = rest._retry_after(value, NOW)
        check("R", f"Retry-After {value!r} -> {want} (got {got})", got == want)
    check(
        "R",
        "the longest back-off a source may ask for is 15 minutes, in the connector and the store",
        rest.MAX_RETRY_AFTER_S == 900.0 and store.MAX_NOT_BEFORE == timedelta(minutes=15),
    )

    # The watermark carries `not_before` only as a UTC instant.
    base = si.ExtractProgress(position=None).to_json()
    for label, value, ok in (
        ("a UTC instant", (NOW + timedelta(seconds=5)).isoformat(), True),
        ("a non-UTC offset", "2026-12-02T12:00:00+03:00", False),
        ("no offset", "2026-12-02T12:00:00", False),
        ("not a time", "soon", False),
        ("a number", 5, False),
        ("too long", "2026-12-02T12:00:00+00:00" + " " * 30, False),
    ):
        parsed = code_of(
            lambda value=value: si.ExtractProgress.from_json({**base, "not_before": value})
        )
        check(
            "R",
            f"a watermark not_before that is {label}: {'kept' if ok else 'watermark_invalid'}",
            (parsed is None) if ok else parsed == "watermark_invalid",
        )
    kept = si.ExtractProgress.from_json({**base, "not_before": NOW.isoformat()})
    check(
        "R",
        "not_before round-trips through the watermark and is dropped when a part is stored",
        kept.not_before == NOW.isoformat()
        and kept.to_json()["not_before"] == NOW.isoformat()
        and "not_before" not in si.ExtractProgress(position=None).to_json(),
    )
    stored: list[dict] = []
    progress = si.ExtractProgress(position=None, not_before=NOW.isoformat())
    si.advance_extract(
        lambda _p: iter([si.ExtractChunk(b"x" * 10, None)]),
        progress,
        part_bytes=si.MIN_PART_BYTES,
        max_parts=1,
        upload_part=lambda n, d: "e",
        commit=lambda p: stored.append(p.to_json()),
    )
    check(
        "R",
        f"a step that stores a part drops not_before ({stored[-1:]})",
        stored and "not_before" not in stored[-1],
    )

    # The store: `not_before` from the source's seconds, bounded; a back-off is not a stall.
    started: dict[str, Any] = {
        "position": None,
        "skip": 0,
        "parts": [],
        "bytes_written": 0,
        "done": False,
    }
    same = store._stalled(dict(started), started, NOW, 60.0)
    capped = store._stalled(dict(started), started, NOW, 10**9)
    stalled_twice = store._stalled({**started, "stalled_steps": 2}, started, NOW, 60.0)
    plain = store._stalled({**started, "stalled_steps": 2}, started, NOW, None)
    moved = {**started, "parts": [[1, 5, "e"]], "bytes_written": 5}
    reset = store._stalled({**moved, "stalled_steps": 3}, started, NOW, 60.0)
    check(
        "R",
        f"a back-off sets not_before = now + Retry-After ({same.get('not_before')})",
        same.get("not_before") == (NOW + timedelta(seconds=60)).isoformat()
        and "stalled_steps" not in same,
    )
    check(
        "R",
        f"not_before is never more than 15 minutes out ({capped.get('not_before')})",
        capped.get("not_before") == (NOW + timedelta(minutes=15)).isoformat(),
    )
    check(
        "R",
        f"a back-off neither grows nor resets the stall count; a plain block grows it "
        f"({stalled_twice.get('stalled_steps')}, {plain.get('stalled_steps')}, "
        f"{reset.get('stalled_steps')})",
        stalled_twice.get("stalled_steps") == 2
        and plain.get("stalled_steps") == 3
        and "stalled_steps" not in reset
        and "not_before" not in plain,
    )

    # Live through the step: blocked with not_before, no source call before it, then resumed.
    with h1_world() as w:
        api = Paged(n=30, page=10)
        w.source = api
        runtime = w.runtime(private_networks=p3.NETS, sleep=lambda s: None)
        cid = rest_connect(w, {**p3.CONFIG, "fields": None})
        view, _ = w.start(cid, "k-429", runtime=runtime)
        api.statuses = [(429, {"Retry-After": "60"})]
        blocked = w.run(cid, view["id"], runtime=runtime)
        asked = len(api.requests)
        early = w.run(cid, view["id"], runtime=runtime)
        w.clock[0] += timedelta(seconds=59)
        still = w.run(cid, view["id"], runtime=runtime)
        check(
            "R",
            f"a step past its wait ends blocked, not_before = now + 60 s ({blocked['status']}, "
            f"{blocked['last_error']}, {blocked['not_before']}, {blocked['stalled_steps']})",
            (blocked["status"], blocked["last_error"]) == ("blocked", "source_rate_limited")
            and blocked["not_before"] == (NOW + timedelta(seconds=60)).isoformat()
            and blocked["stalled_steps"] == 0,
        )
        check(
            "R",
            f"before not_before a run answers unchanged and calls no source "
            f"({len(api.requests) - asked} calls)",
            early == blocked and still == blocked and len(api.requests) == asked,
        )
        w.clock[0] += timedelta(seconds=1)
        done = w.run_to_end(cid, view["id"], runtime=runtime)[-1]
        check(
            "R",
            f"at not_before the next step calls the source and completes ({done['status']})",
            done["status"] == "completed" and done["not_before"] is None,
        )
        # A hostile Retry-After fails the ingestion, typed.
        cid2 = rest_connect(w, {**p3.CONFIG, "fields": None})
        view2, _ = w.start(cid2, "k-429x", runtime=runtime)
        api.statuses = [(429, {"Retry-After": "604800"})]
        hostile = w.run(cid2, view2["id"], runtime=runtime)
        check(
            "R",
            f"a week-long Retry-After fails the ingestion, never blocks it "
            f"({hostile['status']}, {hostile['failure_code']})",
            (hostile["status"], hostile["failure_code"])
            == ("failed", "source_retry_after_excessive")
            and hostile["not_before"] is None,
        )


# -- D: de-duplication and page cycles ------------------------------------------------------------


def dup_api(n: int = 9, page: int = 3) -> Any:
    api = Paged(n=n, page=page)
    # Records 4..6 repeat 1..3 (same key, same content): a source paging over a moving window.
    for i in range(3, 6):
        api.records[i] = dict(api.records[i - 3])
    return api


def part_d() -> None:
    api = dup_api()
    g = api_grant(record_key="id", fields=None)
    snap = pin(g, api)
    got = chunks(g, snap, api)
    data = b"".join(c.data for c in got)
    expected = p3.expected_lines(api.records[:3] + api.records[6:], None)
    last = at(got[-1])
    check(
        "D",
        f"same key, same content: dropped and counted ({rest.duplicates_dropped(last.to_json())} "
        f"before the last page)",
        data == expected and rest.duplicates_dropped(last.to_json()) == 3,
    )
    check(
        "D",
        "the pin states the record key",
        snap.to_json()["record_key"] == "id" and snap.record_key == "id",
    )
    plain = api_grant(fields=None)
    psnap = pin(plain, api)
    pdata = b"".join(c.data for c in chunks(plain, psnap, api))
    check(
        "D",
        "without a record key nothing is de-duplicated (and the pin says record_key: null)",
        pdata == p3.expected_lines(api.records, None) and psnap.to_json()["record_key"] is None,
    )
    drift = dup_api()
    drift.records[4]["label"] = "changed"
    check(
        "D",
        "same key, other content: source_changed (the source drifted under the export)",
        code_of(lambda: chunks(g, pin(g, drift), drift)) == "source_changed",
    )
    in_page = Paged(n=4, page=4)
    in_page.records[1] = dict(in_page.records[0])
    one = b"".join(c.data for c in chunks(g, pin(g, in_page), in_page))
    check(
        "D",
        "a duplicate inside one page is dropped too",
        one == p3.expected_lines([in_page.records[0], *in_page.records[2:]], None),
    )
    for label, key, want in (
        ("a boolean key", True, "source_contract_unknown"),
        ("a float key", 1.5, "source_contract_unknown"),
        ("a null key", None, "source_contract_unknown"),
        ("an object key", {"a": 1}, "source_contract_unknown"),
        ("a missing key", ..., "source_contract_unknown"),
        ("a string key", "k-1", None),
    ):
        bad = Paged(n=2, page=2)
        if key is ...:
            del bad.records[0]["id"]
        else:
            bad.records[0]["id"] = key
        check(
            "D",
            f"{label}: {want}",
            code_of(lambda bad=bad: chunks(g, dataclasses.replace(snap, trace=None), bad)) == want,
        )
    same_text = Paged(n=2, page=2)
    same_text.records[0]["id"], same_text.records[1]["id"] = 1, "1"
    distinct = chunks(g, snap, same_text)
    check(
        "D",
        "the key 1 and the key '1' are distinct",
        b"".join(c.data for c in distinct).count(b"\n") == 2,
    )
    saved = rest.MAX_KEY_DIGESTS
    try:
        rest.MAX_KEY_DIGESTS = 3
        full = Paged(n=3, page=3)
        at_cap = code_of(lambda: chunks(g, snap, full))
        over = Paged(n=4, page=4)
        past_cap = code_of(lambda: chunks(g, snap, over))
        dup_at_cap = Paged(n=4, page=4)
        dup_at_cap.records[3] = dict(dup_at_cap.records[0])
        dup_ok = code_of(lambda: chunks(g, snap, dup_at_cap))
    finally:
        rest.MAX_KEY_DIGESTS = saved
    check(
        "D",
        f"at most MAX_KEY_DIGESTS keys; one more is dedup_capacity_exceeded ({at_cap}, "
        f"{past_cap}, {dup_ok})",
        at_cap is None and past_cap == "dedup_capacity_exceeded" and dup_ok is None,
    )
    check(
        "D",
        "MAX_KEY_DIGESTS is 50,000: 16 bytes each, at most 800,000 bytes in the watermark",
        rest.MAX_KEY_DIGESTS == 50_000 and 2 * rest._DIGEST_BYTES * rest.MAX_KEY_DIGESTS == 800_000,
    )

    # The state rides in the position: a resume from any committed position yields exactly the
    # rest of the export, duplicates spanning the resume included.
    api = dup_api(n=12, page=2)
    snap = pin(g, api)
    whole = committed(g, snap, api)
    for k, (_data, stored) in enumerate(whole):
        resumed = committed(g, snap, api, json.loads(json.dumps(stored)))
        check(
            "D",
            f"a resume from page {k}'s committed position yields exactly the rest",
            resumed == whole[k:],
        )
    doc = whole[-1][1]
    reported: list[int] = []
    with h1.wire(api):
        list(rest.rest_extract_chunks(g, snap, p3.transport(), None, on_end=reported.append))
    with h1.wire(api):
        partial: Any = rest.rest_extract_chunks(
            g, snap, p3.transport(), None, on_end=reported.append
        )
        next(partial)
        partial.close()
    check(
        "D",
        f"the export's whole dropped count is reported once, when it ends ({reported})",
        reported == [3] and rest.duplicates_dropped(doc) == doc["duplicates_dropped"],
    )
    base_wm = si.ExtractProgress(position=None, done=True).to_json()
    for label, wm, ok in (
        ("a done watermark with a total", {**base_wm, "duplicates_total": 3}, True),
        ("a total before done", {**base_wm, "done": False, "duplicates_total": 3}, False),
        ("a negative total", {**base_wm, "duplicates_total": -1}, False),
        ("a total a bool", {**base_wm, "duplicates_total": True}, False),
    ):
        got_wm = code_of(lambda wm=wm: si.ExtractProgress.from_json(wm))
        check(
            "D",
            f"{label}: {'kept' if ok else 'watermark_invalid'} ({got_wm})",
            (got_wm is None) if ok else got_wm == "watermark_invalid",
        )
    kept_total = si.ExtractProgress.from_json({**base_wm, "duplicates_total": 3})
    check(
        "D",
        "the total round-trips, survives a blocked finalize and is shown",
        kept_total.duplicates_total == 3
        and kept_total.to_json()["duplicates_total"] == 3
        and store._stalled({**base_wm, "duplicates_total": 3}, base_wm).get("duplicates_total")
        == 3,
    )
    check(
        "D",
        f"the position names its cursor, the dropped count and both digest sets ({sorted(doc)})",
        set(doc) == {"cursor", "duplicates_dropped", "keys", "pages"}
        and len(base64.b64decode(str(doc["keys"]))) == 16 * 7  # keys 1-3, 7-10 before page 6
        and len(base64.b64decode(str(doc["pages"]))) % 8 == 0,
    )
    for label, bad in {
        "an extra key": {**doc, "x": 1},
        "a missing key": {k: v for k, v in doc.items() if k != "pages"},
        "keys not base64": {**doc, "keys": "!!"},
        "keys of a wrong length": {**doc, "keys": base64.b64encode(b"x" * 15).decode()},
        "pages of a wrong length": {**doc, "pages": base64.b64encode(b"x" * 7).decode()},
        "a negative dropped count": {**doc, "duplicates_dropped": -1},
        "a dropped count a bool": {**doc, "duplicates_dropped": True},
        "a cursor a number": {**doc, "cursor": 5},
        "a list": [doc],
    }.items():
        check(
            "D",
            f"a position with {label}: watermark_invalid",
            code_of(lambda bad=bad: chunks(g, snap, api, bad)) == "watermark_invalid",
        )
    check(
        "D",
        "a pre-FTF-H012-P4 cursor string or None still resumes (no state)",
        code_of(lambda: chunks(g, snap, api, "4")) is None
        and code_of(lambda: chunks(g, snap, api, None)) is None,
    )

    # Page cycles across steps: a cursor followed in an earlier step is a loop; the page a
    # resume re-reads is the position itself and is not one.
    cyc = Paged(n=12, page=2)
    plain_snap = pin(plain, cyc)
    at_four = next(pos for _d, pos in committed(plain, plain_snap, cyc) if pos["cursor"] == "4")
    cyc.cursor_override["6"] = "2"
    cyc.requests.clear()
    looped = code_of(lambda: chunks(plain, plain_snap, cyc, json.loads(json.dumps(at_four))))
    check(
        "D",
        f"a cursor followed before the committed position (another step) is source_cursor_loop, "
        f"before it is fetched again ({looped}, {len(cyc.requests)} requests)",
        looped == "source_cursor_loop" and len(cyc.requests) == 2,
    )
    cyc.cursor_override = {"6": "6"}
    check(
        "D",
        "a page pointing at itself is source_cursor_loop",
        code_of(lambda: chunks(plain, plain_snap, cyc, at_four)) == "source_cursor_loop",
    )
    cyc.cursor_override = {}
    replay = chunks(plain, plain_snap, cyc, at_four)
    check(
        "D",
        "the page a resume re-reads (the position's own cursor) is not a loop",
        replay and at(replay[0]).cursor == "4",
    )
    saved_pages = rest.MAX_PAGES
    try:
        rest.MAX_PAGES = 3
        three = Paged(n=3, page=1)
        four = Paged(n=4, page=1)
        bounded = [
            code_of(lambda: chunks(plain, pin(plain, three), three)),
            code_of(lambda: chunks(plain, pin(plain, four), four)),
        ]
        four_snap = pin(plain, four)
        two_in: list[tuple[bytes, dict[str, object]]] = []
        with h1.wire(four):
            try:
                for chunk in rest.rest_extract_chunks(plain, four_snap, p3.transport(), None):
                    two_in.append((chunk.data, at(chunk).to_json()))
            except si.SourceIngestionError:
                pass
        resumed_bound = code_of(
            lambda: chunks(plain, four_snap, four, json.loads(json.dumps(two_in[2][1])))
        )
        four.requests.clear()
        code_of(lambda: chunks(plain, four_snap, four))
        read = len(four.requests)
    finally:
        rest.MAX_PAGES = saved_pages
    check(
        "D",
        f"at most MAX_PAGES pages per export: 3 of 3 read, a 4th refused without fetching it, also "
        f"across steps ({bounded}, {read} requests, {resumed_bound})",
        bounded == [None, "source_too_many_pages"]
        and read == 3
        and resumed_bound == "source_too_many_pages",
    )
    check(
        "D",
        "the cursor digests cover every page an export may read (MAX_PAGES * 8 bytes)",
        rest.MAX_PAGES == 100_000 and rest._DIGEST_BYTES == 8,
    )

    # A grant that changes what the export pinned is refused.
    changed = api_grant(record_key="label", fields=None)
    check(
        "D",
        "a record key other than the pinned one: source_config_changed",
        code_of(lambda: chunks(changed, snap, api)) == "source_config_changed",
    )
    check(
        "D",
        "a record key that is not one top-level field: source_config_invalid",
        code_of(lambda: api_grant(record_key="a.b")) == "source_config_invalid"
        and code_of(lambda: api_grant(record_key=5)) == "source_config_invalid",
    )

    # The view shows what was dropped.
    with h1_world() as w:
        api = dup_api(n=9, page=3)
        w.source = api
        runtime = w.runtime(private_networks=p3.NETS, sleep=lambda s: None)
        cid = rest_connect(w, {**p3.CONFIG, "fields": None, "record_key": "id"})
        view, _ = w.start(cid, "k-dedup", runtime=runtime)
        done = w.run_to_end(cid, view["id"], runtime=runtime)[-1]
        check(
            "D",
            f"the ingestion completes with the duplicates dropped ({done['duplicates_dropped']})",
            done["status"] == "completed"
            and done["duplicates_dropped"] == 3
            and w.storage.objects
            and list(w.storage.objects.values())[-1]
            == p3.expected_lines(api.records[:3] + api.records[6:], None),
        )


# -- T: trace scope ------------------------------------------------------------------------------


def part_t() -> None:
    g = trace_grant()
    trace = g.trace
    check(
        "T",
        "a trace grant carries its time field, range, parameters and schema",
        trace is not None
        and trace.time_field == "at"
        and (trace.start, trace.end)
        == (datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC))
        and (trace.start_param, trace.end_param) == ("since", "until")
        and dict(trace.schema)["at"] == frozenset({"string"}),
    )
    url = rest._url(g, None)
    check(
        "T",
        f"the range travels as the declared parameters ({url.split('?', 1)[1]})",
        "since=2026-11-01T00%3A00%3A00Z" in url and "until=2026-12-01T00%3A00%3A00Z" in url,
    )
    base = p3.traced({**p3.CONFIG})
    for label, config, want in (
        (
            "an end before its start",
            {
                **base,
                "time_range": {"start": "2026-12-01T00:00:00Z", "end": "2026-11-01T00:00:00Z"},
            },
            "trace_time_range_invalid",
        ),
        (
            "an empty range",
            {
                **base,
                "time_range": {"start": "2026-11-01T00:00:00Z", "end": "2026-11-01T00:00:00Z"},
            },
            "trace_time_range_invalid",
        ),
        (
            "a range over 366 days",
            {
                **base,
                "time_range": {"start": "2025-01-01T00:00:00Z", "end": "2026-01-02T00:00:01Z"},
            },
            "trace_time_range_invalid",
        ),
        (
            "a time with no offset",
            {**base, "time_range": {"start": "2026-11-01T00:00:00", "end": "2026-12-01T00:00:00Z"}},
            "trace_time_range_invalid",
        ),
        (
            "a time that is not one",
            {**base, "time_range": {"start": "yesterday", "end": "2026-12-01T00:00:00Z"}},
            "trace_time_range_invalid",
        ),
        (
            "a range with an extra key",
            {**base, "time_range": {**p3.TRACE_RANGE, "tz": "UTC"}},
            "trace_time_range_invalid",
        ),
        (
            "a range that is a list",
            {**base, "time_range": ["2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z"]},
            "trace_time_range_invalid",
        ),
        (
            "exactly 366 days",
            {
                **base,
                "time_range": {"start": "2025-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"},
            },
            None,
        ),
        (
            "an offset range (normalized to UTC)",
            {
                **base,
                "time_range": {"start": "2026-11-01T03:00:00+03:00", "end": "2026-12-01T00:00:00Z"},
            },
            None,
        ),
        (
            "no time_field",
            {k: v for k, v in base.items() if k != "time_field"},
            "source_config_invalid",
        ),
        (
            "no time_range",
            {k: v for k, v in base.items() if k != "time_range"},
            "source_config_invalid",
        ),
        (
            "no time_params",
            {k: v for k, v in base.items() if k != "time_params"},
            "source_config_invalid",
        ),
        (
            "no trace_schema",
            {k: v for k, v in base.items() if k != "trace_schema"},
            "source_config_invalid",
        ),
        (
            "time params equal",
            {**base, "time_params": {"start": "t", "end": "t"}},
            "source_config_invalid",
        ),
        (
            "a time param shadowing the cursor",
            {**base, "time_params": {"start": "after", "end": "until"}},
            "source_config_invalid",
        ),
        (
            "a time param shadowing the page size",
            {**base, "time_params": {"start": "limit", "end": "until"}},
            "source_config_invalid",
        ),
        (
            "a time param shadowing a fixed param",
            {**base, "time_params": {"start": "from", "end": "until"}},
            "source_config_invalid",
        ),
        (
            "an unknown schema type",
            {**base, "trace_schema": {**base["trace_schema"], "label": "date"}},
            "source_config_invalid",
        ),
        (
            "an exported field missing from the schema",
            {**base, "trace_schema": {"at": "string", "id": "integer"}},
            "source_config_invalid",
        ),
        (
            "a time field not declared a string",
            {**base, "trace_schema": {**base["trace_schema"], "at": ["string", "null"]}},
            "source_config_invalid",
        ),
        (
            "an empty schema type list",
            {**base, "trace_schema": {**base["trace_schema"], "label": []}},
            "source_config_invalid",
        ),
    ):
        got = code_of(
            lambda config=config: rest.parse_rest_source_grant(
                config, p3.CREDENTIAL, source_type="agent_traces"
            )
        )
        check("T", f"{label}: {want}", got == want)
    check(
        "T",
        "an api grant with a trace key is source_config_invalid",
        code_of(lambda: api_grant(time_field="at")) == "source_config_invalid",
    )
    api = Paged(n=6, page=3)
    snap = pin(g, api)
    check(
        "T",
        "the pin carries the trace scope",
        snap.to_json()["trace"]
        == {"time_field": "at", "start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
    )

    def one(change: Any) -> str | None:
        bad = Paged(n=2, page=2)
        change(bad.records[1])
        return code_of(lambda: chunks(g, snap, bad))

    for label, change, want in (
        ("a record at the range's start", lambda r: r.update(at="2026-11-01T00:00:00Z"), None),
        ("a record just before the end", lambda r: r.update(at="2026-11-30T23:59:59Z"), None),
        (
            "a record at the range's end",
            lambda r: r.update(at="2026-12-01T00:00:00Z"),
            "trace_record_outside_range",
        ),
        (
            "a record before the start",
            lambda r: r.update(at="2026-10-31T23:59:59Z"),
            "trace_record_outside_range",
        ),
        (
            "a record in range by its offset",
            lambda r: r.update(at="2026-12-01T02:00:00+03:00"),
            None,
        ),
        ("a record with no time", lambda r: r.pop("at"), "trace_schema_violation"),
        (
            "a record time with no offset",
            lambda r: r.update(at="2026-11-02T00:00:00"),
            "trace_schema_violation",
        ),
        ("a record time a number", lambda r: r.update(at=1764547200), "trace_schema_violation"),
        ("a record missing a declared field", lambda r: r.pop("label"), "trace_schema_violation"),
        ("a declared field of a wrong type", lambda r: r.update(id=True), None),
    ):
        check("T", f"{label}: {want}", one(change) == want)
    typed = trace_grant(
        trace_schema={
            "at": "string",
            "id": "number",
            "messages": "array",
            "label": ["string", "null"],
        }
    )
    tsnap = pin(typed, Paged(n=2, page=2))

    def typed_one(change: Any) -> str | None:
        bad = Paged(n=2, page=2)
        change(bad.records[1])
        return code_of(lambda: chunks(typed, tsnap, bad))

    for label, change, want in (
        ("an integer where a number is declared", lambda r: r.update(id=7), None),
        ("a float where a number is declared", lambda r: r.update(id=7.5), None),
        (
            "a boolean where a number is declared",
            lambda r: r.update(id=True),
            "trace_schema_violation",
        ),
        (
            "a string where a number is declared",
            lambda r: r.update(id="7"),
            "trace_schema_violation",
        ),
        ("null where null is allowed", lambda r: r.update(label=None), None),
        (
            "an object where an array is declared",
            lambda r: r.update(messages={}),
            "trace_schema_violation",
        ),
    ):
        check("T", f"{label}: {want}", typed_one(change) == want)
    outside = Paged(n=2, page=2)
    outside.records[0]["at"] = "2025-01-01T00:00:00Z"
    check(
        "T",
        "a first page outside the range is refused when the ingestion starts",
        code_of(lambda: pin(g, outside)) == "trace_record_outside_range",
    )
    narrowed = trace_grant(
        time_range={"start": "2026-11-02T00:00:00Z", "end": "2026-12-01T00:00:00Z"}
    )
    check(
        "T",
        "a grant whose range changed since the pin: source_config_changed",
        code_of(lambda: chunks(narrowed, snap, api)) == "source_config_changed",
    )


# -- C: cancel -------------------------------------------------------------------------------------


def h1_world() -> Any:
    return h1.sqlite_world()


def rest_connect(w: Any, config: dict[str, Any], source_type: str = "api") -> uuid.UUID:
    cid = w.connect(source_type, config=config)
    w.secrets[w.connections[cid].credential_secret_ref] = p3.CREDENTIAL
    return cid


def cancel(w: Any, cid: uuid.UUID, ingestion: str, **kw: Any) -> Any:
    """The view after a cancel, or the refusal code."""
    box: dict[str, Any] = {}
    code = code_of(lambda: box.setdefault("view", _cancel(w, cid, ingestion, **kw)))
    return code or box["view"]


def _cancel(
    w: Any, cid: uuid.UUID, ingestion: str, *, include_held_out: bool = True, runtime: Any = "w"
) -> Any:
    return service.cancel_ingestion(
        cast(Any, None),
        w.ctx,
        project_id=h1.PROJECT,
        connection_id=cid,
        ingestion_id=uuid.UUID(ingestion),
        include_held_out=include_held_out,
        runtime=w.runtime() if runtime == "w" else runtime,
        actor=h1.ACTOR,
        now=w.clock[0],
    )


def committed(
    g: rest.RestSourceGrant, snap: rest.RestSnapshot, api: Any, position: object = None
) -> list[tuple[bytes, dict[str, object]]]:
    """Each chunk with its position as a step commits it: serialized when it is yielded."""
    out = []
    with h1.wire(api):
        for chunk in rest.rest_extract_chunks(g, snap, p3.transport(), position):
            out.append((chunk.data, at(chunk).to_json()))
    return out


def at(chunk: si.ExtractChunk) -> Any:
    """A REST chunk's position (`source_rest._RestPosition`)."""
    return chunk.position


@contextlib.contextmanager
def logged() -> Any:
    """The error records the ingestion service logs inside the block."""
    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.levelno >= logging.ERROR:
                records.append(record)

    handler = Keep()
    service._log.addHandler(handler)
    try:
        yield records
    finally:
        service._log.removeHandler(handler)


def held_by_storage(w: Any) -> tuple[int, int]:
    return len(w.storage.uploads), len(w.storage.objects)


def part_c() -> None:
    # The page boundary: asked before every page.
    api = Paged(n=10, page=2)
    g = api_grant(fields=None)
    snap = pin(g, api)
    asked: list[int] = []

    def after(n: int) -> Any:
        def cancelled() -> bool:
            asked.append(len(api.requests))
            return len(asked) > n

        return cancelled

    api.requests.clear()
    got = code_of(lambda: chunks(g, snap, api, cancelled=after(0)))
    check(
        "C",
        f"a cancel before the first page: ingestion_cancelled, no request ({got}, "
        f"{len(api.requests)})",
        got == "ingestion_cancelled" and api.requests == [],
    )
    asked.clear()
    api.requests.clear()
    got = code_of(lambda: chunks(g, snap, api, cancelled=after(2)))
    check(
        "C",
        f"a cancel after two pages stops at the third page's boundary ({got}, "
        f"{len(api.requests)} requests)",
        got == "ingestion_cancelled" and len(api.requests) == 2,
    )

    with h1_world() as w:
        api = Paged(n=40, page=4)
        w.source = api
        runtime = w.runtime(private_networks=p3.NETS, sleep=lambda s: None)

        def connect() -> uuid.UUID:
            return rest_connect(w, {**p3.CONFIG, "fields": None})

        # Not held by any step: cancelled now; nothing stored, nothing published.
        cid = connect()
        view, _ = w.start(cid, "k-c1", runtime=runtime)
        ended = cancel(w, cid, view["id"])
        row = w.rows()[-1]
        check(
            "C",
            f"an ingestion no step holds is cancelled at once ({ended['status']}, "
            f"{ended['cancel_requested']})",
            ended["status"] == "cancelled"
            and ended["cancel_requested"] is True
            and ended["dataset_id"] is None
            and ended["failure_code"] is None
            and row.cancel_requested_at is not None
            and row.completed_at is None,
        )
        check(
            "C",
            "a second cancel is ingestion_not_cancellable, not a second transition",
            cancel(w, cid, view["id"]) == "ingestion_not_cancellable",
        )
        events = len(w.audit.events)
        again = w.run(cid, view["id"], runtime=runtime)
        check(
            "C",
            "a run of a cancelled ingestion answers it unchanged (no step, no audit, no storage)",
            again == ended and len(w.audit.events) == events,
        )
        check(
            "C",
            "an unknown ingestion is not_found",
            cancel(w, cid, str(uuid.uuid4())) == "not_found",
        )
        check(
            "C",
            "the audit names the cancel",
            "dataset_source_ingestion.cancel" in w.audit.actions(),
        )

        # A step part-way through: its multipart upload is removed, nothing is published.
        cid = connect()
        view, _ = w.start(cid, "k-c2", runtime=runtime)
        big = Paged(n=4000, page=1000)
        for r in big.records:
            r["messages"][0]["content"] += " " + "ق" * 1400
        w.source = big
        bview, _ = w.start(cid, "k-c2b", runtime=runtime)
        first = w.run(cid, bview["id"], runtime=runtime)
        uploads_before = held_by_storage(w)
        ended = cancel(w, cid, bview["id"])
        check(
            "C",
            f"a part-way ingestion is cancelled and its multipart upload removed "
            f"({first['parts_stored']} part, uploads {uploads_before} -> {held_by_storage(w)})",
            first["parts_stored"] >= 1
            and uploads_before[0] >= 1
            and ended["status"] == "cancelled"
            and not any(
                u["key"].endswith("/source") and u["key"] == store.extract_object_key(w.rows()[-1])
                for u in w.storage.uploads.values()
            ),
        )
        w.source = api

        # Running: the cancel lands while the step holds the lease; the step ends it at the next
        # page boundary and removes what it stored.
        cid = connect()
        view, _ = w.start(cid, "k-c3", runtime=runtime)
        original = api.handle
        fired: list[Any] = []

        def handle(url: str, headers: dict[str, str]) -> Any:
            if not fired:
                fired.append(cancel(w, cid, view["id"]))
            return original(url, headers)

        api.handle = handle
        api.requests.clear()
        c3_calls = len(w.storage.calls)
        with logged() as c3_errors:
            try:
                ran = w.run(cid, view["id"], runtime=runtime)
            finally:
                api.handle = original
        c3_deletes = w.storage.calls[c3_calls:].count("delete")
        key = store.extract_object_key(w.rows()[-1])
        check(
            "C",
            f"a cancel while the step runs is recorded, the step ends it at the next page "
            f"({fired[0]['status'] if fired and isinstance(fired[0], dict) else fired}, "
            f"{ran['status']}, {len(api.requests)} request)",
            fired
            and isinstance(fired[0], dict)
            and fired[0]["status"] == "capturing"
            and fired[0]["cancel_requested"] is True
            and ran["status"] == "cancelled"
            and len(api.requests) == 1
            # Ended as a cancel, not as a failure: the extract removed once, no error logged.
            and c3_deletes == 1
            and c3_errors == []
            and key not in w.storage.objects
            and all(u["key"] != key for u in w.storage.uploads.values()),
        )

        # The race at completion, cancel first: the step finished the object, the cancel holds
        # the row first -> cancelled, the object removed, no dataset version.
        cid = connect()
        view, _ = w.start(cid, "k-c4", runtime=runtime)
        saved = service._finalize

        def finalize_then_cancel(*a: Any, **k: Any) -> Any:
            result = saved(*a, **k)
            cancel(w, cid, view["id"])
            return result

        service._finalize = finalize_then_cancel
        c4_calls = len(w.storage.calls)
        with logged() as c4_errors:
            try:
                raced = w.run_to_end(cid, view["id"], runtime=runtime)[-1]
            finally:
                service._finalize = saved
        c4_deletes = w.storage.calls[c4_calls:].count("delete")
        key = store.extract_object_key(w.rows()[-1])
        with Session(w.engine) as session:
            datasets = session.query(h1.ustore.Dataset).count()
        check(
            "C",
            f"cancel before completion wins: cancelled, the finished object removed, no dataset "
            f"({raced['status']}, {raced['dataset_id']}, object kept: {key in w.storage.objects})",
            raced["status"] == "cancelled"
            and c4_deletes == 1
            and c4_errors == []
            and raced["dataset_id"] is None
            and key not in w.storage.objects,
        )
        # The race at completion, completion first: completed with its dataset; the cancel after
        # it is refused and changes nothing.
        cid = connect()
        view, _ = w.start(cid, "k-c5", runtime=runtime)
        finished = w.run_to_end(cid, view["id"], runtime=runtime)[-1]
        late = cancel(w, cid, view["id"])
        key = store.extract_object_key(w.rows()[-1])
        with Session(w.engine) as session:
            after_count = session.query(h1.ustore.Dataset).count()
        check(
            "C",
            f"completion before the cancel wins: completed with its dataset, the cancel refused "
            f"({finished['status']}, {late})",
            finished["status"] == "completed"
            and finished["dataset_id"] is not None
            and late == "ingestion_not_cancellable"
            and key in w.storage.objects
            and after_count == datasets + 1
            and w.rows()[-1].cancel_requested_at is None,
        )

        # A failed ingestion is final too.
        cid = connect()
        view, _ = w.start(cid, "k-c6", runtime=runtime)
        api.statuses = [(401, {})]
        failed = w.run(cid, view["id"], runtime=runtime)
        check(
            "C",
            f"a failed ingestion is ingestion_not_cancellable ({failed['status']})",
            failed["status"] == "failed"
            and cancel(w, cid, view["id"]) == "ingestion_not_cancellable",
        )

        # A held lease that expired: the next claim ends it cancelled.
        cid = connect()
        view, _ = w.start(cid, "k-c7", runtime=runtime)
        with Session(w.engine) as session:
            row, token = store.claim_step(
                session,
                w.ctx,
                project_id=h1.PROJECT,
                connection_id=cid,
                ingestion_id=uuid.UUID(view["id"]),
                include_held_out=True,
                now=w.clock[0],
                actor=h1.ACTOR,
            )
            session.commit()
        assert token is not None
        requested = cancel(w, cid, view["id"])
        check(
            "C",
            "a cancel while a lease is held only records the request; a second one is refused",
            isinstance(requested, dict)
            and requested["status"] == "capturing"
            and requested["cancel_requested"] is True
            and cancel(w, cid, view["id"]) == "ingestion_not_cancellable",
        )
        with Session(w.engine) as session:
            fenced = code_of(
                lambda: store.commit_progress(
                    session,
                    w.ctx,
                    row_ids=(h1.PROJECT, cid, uuid.UUID(view["id"])),
                    token=token,
                    watermark={},
                    upload_id="u",
                    now=w.clock[0],
                )
            )
            released = code_of(
                lambda: store.release(
                    session,
                    w.ctx,
                    row_ids=(h1.PROJECT, cid, uuid.UUID(view["id"])),
                    token=token,
                    now=w.clock[0],
                )
            )
            session.rollback()
        check(
            "C",
            f"with a cancel requested, the step can neither store nor release "
            f"({fenced}, {released})",
            fenced == "ingestion_cancelled" and released == "ingestion_cancelled",
        )
        w.clock[0] += store.LEASE_TTL + timedelta(seconds=1)
        api.requests.clear()
        storage_calls = len(w.storage.calls)
        expired = w.run(cid, view["id"], runtime=runtime)
        opened = "create" in w.storage.calls[storage_calls:]
        check(
            "C",
            f"once that lease expired, the next step ends it cancelled without calling the source "
            f"or opening an upload ({expired['status']}, {len(api.requests)} requests, {opened})",
            expired["status"] == "cancelled" and api.requests == [] and not opened,
        )
        # finish_cancelled on a real leased row with no cancel requested: refused, row unchanged.
        cid = connect()
        view, _ = w.start(cid, "k-c7b", runtime=runtime)
        ids = (h1.PROJECT, cid, uuid.UUID(view["id"]))
        with Session(w.engine) as session:
            _row, held = store.claim_step(
                session,
                w.ctx,
                project_id=h1.PROJECT,
                connection_id=cid,
                ingestion_id=ids[2],
                include_held_out=True,
                now=w.clock[0],
                actor=h1.ACTOR,
            )
            session.commit()
        assert held is not None
        with Session(w.engine) as session:
            unrequested = code_of(
                lambda: store.finish_cancelled(
                    session, w.ctx, row_ids=ids, token=held, now=w.clock[0], actor=h1.ACTOR
                )
            )
            session.rollback()
        check(
            "C",
            f"finish_cancelled needs a requested cancel ({unrequested}, {w.rows()[-1].status})",
            unrequested == "lease_lost" and w.rows()[-1].status == "capturing",
        )

        # Review r1 B1: a cancel that lands while the step fails still ends it `cancelled`, in
        # that same run, with no lease left -- transient (503, a long 429) or terminal (404).
        for label, answer in (
            ("a 503", (503, {})),
            ("a long 429", (429, {"Retry-After": "60"})),
            ("a 404 verdict", (404, {})),
        ):
            cid = connect()
            view, _ = w.start(cid, f"k-b1-{label[2:5]}", runtime=runtime)
            served = api.handle
            landed: list[Any] = []

            def failing(
                url: str,
                headers: dict[str, str],
                cid: Any = cid,
                view: Any = view,
                landed: list[Any] = landed,
                answer: Any = answer,
                served: Any = served,
            ) -> Any:
                if not landed:
                    landed.append(cancel(w, cid, view["id"]))
                    return answer[0], answer[1], b"{}"
                return served(url, headers)

            api.handle = failing
            try:
                ran = w.run(cid, view["id"], runtime=runtime)
            finally:
                api.handle = served
            row = w.rows()[-1]
            check(
                "C",
                f"a cancel landing as the step meets {label} ends it cancelled in that run "
                f"({ran.get('status') if isinstance(ran, dict) else ran}, lease {row.lease_token})",
                isinstance(ran, dict)
                and ran["status"] == "cancelled"
                and row.lease_token is None
                and row.failure_code is None
                and store.extract_object_key(row) not in w.storage.objects,
            )

        # Review r1 S1: a cancel whose step died ends `cancelled` even past the ingestion's
        # window or with its grant revoked -- never failed.
        for label in ("expired", "revoked"):
            cid = connect()
            view, _ = w.start(cid, f"k-s1-{label}", runtime=runtime)
            with Session(w.engine) as session:
                store.claim_step(
                    session,
                    w.ctx,
                    project_id=h1.PROJECT,
                    connection_id=cid,
                    ingestion_id=uuid.UUID(view["id"]),
                    include_held_out=True,
                    now=w.clock[0],
                    actor=h1.ACTOR,
                )
                session.commit()
            cancel(w, cid, view["id"])
            saved_clock = w.clock[0]
            if label == "expired":
                w.clock[0] += store.INGESTION_TTL + timedelta(minutes=1)
            else:
                w.clock[0] += store.LEASE_TTL + timedelta(seconds=1)
                w.connections[cid].connection_status = "revoked"
            api.requests.clear()
            calls_before = len(w.storage.calls)
            ended = w.run(cid, view["id"], runtime=runtime)
            during = w.storage.calls[calls_before:]
            opened = "create" in during
            w.clock[0] = saved_clock
            check(
                "C",
                f"a cancel whose step died ends cancelled when {label}, calling no source and "
                f"opening no upload ({ended['status']}, {ended['failure_code']}, "
                f"{len(api.requests)} requests, {opened})",
                ended["status"] == "cancelled"
                and ended["failure_code"] is None
                and api.requests == []
                and not opened
                # The cancel is ended straight away: the extract is removed once, not after a
                # failed attempt at the step.
                and during.count("delete") == 1,
            )

        # Held-out rows stay invisible to a caller without held-out access.
        cid = connect()
        view, _ = w.start(cid, "k-c8", purpose="held_out_evaluation", runtime=runtime)
        check(
            "C",
            "a held-out ingestion the caller may not see is not_found, and stays as it was",
            cancel(w, cid, view["id"], include_held_out=False) == "not_found"
            and w.rows()[-1].status == "capturing",
        )
        # Without storage configured the cancel still ends the row (the sweeper removes parts).
        cid = connect()
        view, _ = w.start(cid, "k-c9", runtime=runtime)
        check(
            "C",
            "a cancel without storage configured still ends the ingestion",
            cancel(w, cid, view["id"], runtime=None)["status"] == "cancelled",
        )
    check(
        "C",
        "the routes map ingestion_not_cancellable to 409",
        routes._REFUSAL_STATUS.get("ingestion_not_cancellable") == 409,
    )


# -- G: boundaries, the pin, the migration and the route (fast, by assertion) --------------------


def part_g() -> None:
    c = Clock()
    exact = si.StepClock(4.0, now=c.now, sleep=c.sleep)
    check(
        "G",
        "StepClock.wait: a wait of exactly the time left is not taken; just under it is",
        exact.wait(4.0) is False and c.sleeps == [] and exact.wait(3.999) is True,
    )
    cased = trace_grant(time_params={"start": "Since", "end": "Until"})
    url = rest._url(cased, None)
    check(
        "G",
        f"the time parameters are sent exactly as declared, case kept ({url.split('?', 1)[1]})",
        "Since=2026-11-01T00%3A00%3A00Z" in url
        and "Until=2026-12-01T00%3A00%3A00Z" in url
        and "until=" not in url
        and "since=" not in url,
    )
    base_trace = p3.traced({**p3.CONFIG})
    for label, sent, want in (
        ("a list of the two names", ["start", "end"], "source_config_invalid"),
        ("only a start", {"start": "since"}, "source_config_invalid"),
        ("an extra key", {"start": "since", "end": "until", "step": "x"}, "source_config_invalid"),
        ("two names differing only in case", {"start": "since", "end": "Since"}, None),
    ):
        got_params = code_of(
            lambda sent=sent: rest.parse_rest_source_grant(
                {**base_trace, "time_params": sent}, p3.CREDENTIAL, source_type="agent_traces"
            )
        )
        check("G", f"time_params as {label}: {want} ({got_params})", got_params == want)
    mixed = trace_grant(
        fields=["id", "Label"],
        trace_schema={
            "at": "string",
            "id": sorted(rest.TRACE_TYPES),
            "Label": sorted(rest.TRACE_TYPES),
        },
    )
    labelled = Paged(n=3, page=3)
    for r in labelled.records:
        r["Label"] = r.pop("label")
    check(
        "G",
        "schema fields are matched exactly as declared (a mixed-case field)",
        code_of(lambda: chunks(mixed, pin(mixed, labelled), labelled)) is None,
    )
    check(
        "G",
        "a one-field trace schema (the exported time field) is accepted",
        code_of(lambda: trace_grant(fields=["at"], trace_schema={"at": "string"})) is None,
    )
    check(
        "G",
        "an empty or non-string time is not one",
        rest._utc("") is None and rest._utc(5) is None,
    )
    keyed = api_grant(record_key="id", fields=None)
    doc = pin(keyed, Paged(n=4, page=4)).to_json()
    traced_doc: dict[str, Any] = pin(trace_grant(), Paged(n=4, page=4)).to_json()
    for label, bad in {
        "a record key that is not one field": {**doc, "record_key": "a.b"},
        "a record key a number": {**doc, "record_key": 5},
        "a record key empty": {**doc, "record_key": ""},
        "a trace missing its range": {**traced_doc, "trace": {"time_field": "at"}},
        "a trace with an extra key": {**traced_doc, "trace": {**traced_doc["trace"], "x": 1}},
        "a trace that is a string": {**traced_doc, "trace": "at"},
        "only one of the two new keys": {k: v for k, v in doc.items() if k != "trace"},
    }.items():
        check(
            "G",
            f"a stored pin with {label} (digest recomputed): snapshot_invalid",
            code_of(lambda bad=bad: rest.rest_snapshot_from_json(bad, rest._digest(bad), "t"))
            == "snapshot_invalid",
        )
    check(
        "G",
        "a well-formed keyed and traced pin reloads",
        code_of(lambda: rest.rest_snapshot_from_json(doc, rest._digest(doc), "t")) is None
        and code_of(lambda: rest.rest_snapshot_from_json(traced_doc, rest._digest(traced_doc), "t"))
        is None,
    )

    def state(keys: int, pages: int) -> str | None:
        position = {
            "cursor": "c",
            "duplicates_dropped": 0,
            "keys": base64.b64encode(b"k" * keys).decode(),
            "pages": base64.b64encode(b"p" * pages).decode(),
        }
        return code_of(lambda: rest._state(position))

    full_keys = rest.MAX_KEY_DIGESTS * 2 * rest._DIGEST_BYTES
    full_pages = rest.MAX_PAGES * rest._DIGEST_BYTES
    check(
        "G",
        "a position holds at most MAX_KEY_DIGESTS keys and MAX_PAGES cursors, exactly",
        state(full_keys, 0) is None
        and state(full_keys + 16, 0) == "watermark_invalid"
        and state(0, full_pages) is None
        and state(0, full_pages + 8) == "watermark_invalid",
    )

    # Migration 0061, its statements exactly (the live proof runs them on PostgreSQL).
    spec = importlib.util.spec_from_file_location(
        "m0061", ROOT / "apps" / "api" / "alembic" / "versions" / "0061_ingestion_cancel.py"
    )
    assert spec is not None and spec.loader is not None
    m0061: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m0061)
    calls: list[tuple[str, tuple[Any, ...]]] = []

    class Op:
        def __getattr__(self, name: str) -> Any:
            return lambda *a, **k: calls.append((name, a))

    saved_op = m0061.op
    m0061.op = Op()
    try:
        m0061.upgrade()
        up = list(calls)
        calls.clear()
        m0061.downgrade()
        down = list(calls)
    finally:
        m0061.op = saved_op
    check("G", "0061's IN list", m0061._in(("a", "b")) == "('a', 'b')")
    up_text = " ".join(str(a) for _n, args in up for a in args)
    down_text = " ".join(str(a) for _n, args in down for a in args)
    check(
        "G",
        f"0061 upgrade: the column, the status CHECK with cancelled, the cancel CHECK, the guard "
        f"({[n for n, _a in up]})",
        [n for n, _a in up]
        == [
            "add_column",
            "drop_constraint",
            "create_check_constraint",
            "create_check_constraint",
            "execute",
        ]
        and "('capturing', 'blocked', 'completed', 'failed', 'cancelled')" in up_text
        and "status <> 'completed' OR cancel_requested_at IS NULL" in up_text
        and "IF OLD.status IN ('completed', 'failed', 'cancelled')" in up_text
        and "'cancel_requested_at'" in up_text,
    )
    check(
        "G",
        f"0061 downgrade: refuses while cancelled rows exist (FORCE RLS lifted for the scan only), "
        f"then restores 0050 exactly ({[n for n, _a in down]})",
        [n for n, _a in down]
        == [
            "execute",
            "execute",
            "execute",
            "execute",
            "drop_constraint",
            "drop_constraint",
            "create_check_constraint",
            "drop_column",
        ]
        and "NO FORCE ROW LEVEL SECURITY" in str(down[0][1][0])
        and "dataset_source_ingestions_cancelled_present" in str(down[1][1][0])
        and str(down[2][1][0]).endswith("FORCE ROW LEVEL SECURITY")
        and "NO FORCE" not in str(down[2][1][0])
        and "IF OLD.status IN ('completed', 'failed') THEN" in str(down[3][1][0])
        and "a completed or failed ingestion is immutable" in str(down[3][1][0])
        and "'cancel_requested_at'" not in str(down[3][1][0])
        and "('capturing', 'blocked', 'completed', 'failed')" in down_text,
    )

    # The route: roles, refusals and a misconfigured storage.
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role

    roles = {"user-admin": Role.WORKSPACE_ADMIN, "user-viewer": Role.VIEWER}

    def resolver(request: Any) -> Any:
        subject = request.headers.get("x-test-principal")
        return AuthenticatedPrincipal(issuer="https://issuer.example", subject=subject)

    def lookup(issuer: str, subject: str, organization_id: uuid.UUID) -> Any:
        return roles.get(subject) if organization_id == h1.ORG else None

    with h1_world() as w:
        api = Paged(n=10, page=5)
        w.source = api
        box: dict[str, Any] = {"runtime": w.runtime(private_networks=p3.NETS, sleep=lambda s: None)}

        def factory() -> Any:
            if box["runtime"] is None:
                raise HTTPException(status_code=503, detail="storage_not_configured")
            return box["runtime"]

        app = FastAPI()
        app.include_router(
            routes.build_dataset_source_ingestion_router(
                cast(Any, None),
                principal_resolver=resolver,
                role_lookup=lookup,
                runtime_factory=factory,
            )
        )
        client = TestClient(app)
        cid = rest_connect(w, {**p3.CONFIG, "fields": None})
        first, _ = w.start(cid, "k-g1", runtime=box["runtime"])
        second, _ = w.start(cid, "k-g2", runtime=box["runtime"])
        base = (
            f"/api/v1/organizations/{h1.ORG}/projects/{h1.PROJECT}/dataset-sources/{cid}/ingestions"
        )

        def post(ingestion: str, who: str = "user-admin") -> tuple[int, Any]:
            response = client.post(f"{base}/{ingestion}/cancel", headers={"x-test-principal": who})
            return response.status_code, response.json()

        viewer = post(first["id"], "user-viewer")
        ok = post(first["id"])
        again = post(first["id"])
        missing = post(str(uuid.uuid4()))
        box["runtime"] = None
        unconfigured = post(second["id"])
        from app.auth.tenant_isolation_query_guards import TenantContextError

        saved_cancel = routes.cancel_ingestion

        def no_tenant(*_a: Any, **_k: Any) -> Any:
            raise TenantContextError("no tenant")

        routes.cancel_ingestion = no_tenant
        try:
            tenantless = post(str(uuid.uuid4()))
        finally:
            routes.cancel_ingestion = saved_cancel
        check(
            "G",
            f"route: a tenant context error is the same 404 as a missing ingestion ({tenantless})",
            tenantless == (404, {"detail": "not_found"}),
        )
        check(
            "G",
            f"route: a viewer 403, the admin 200 cancelled, again 409, unknown 404 "
            f"({viewer[0]}, {ok[0]}, {again}, {missing})",
            viewer[0] == 403
            and ok[0] == 200
            and ok[1]["status"] == "cancelled"
            and again == (409, {"detail": "ingestion_not_cancellable"})
            and missing == (404, {"detail": "not_found"}),
        )
        check(
            "G",
            f"route: misconfigured storage never blocks a cancel ({unconfigured[0]}, "
            f"{unconfigured[1].get('status')})",
            unconfigured[0] == 200 and unconfigured[1]["status"] == "cancelled",
        )


# -- F: FTF-H012-P4-F1 -- the handlers off the event loop, the typed race, the caller budgets ------

IN_FLIGHT_S = 3.0


def _serve(app: Any) -> Any:
    """A real uvicorn server (one event loop, as in production) on a free port."""
    import threading
    import time

    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]

    def request(
        method: str,
        path: str,
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float = IN_FLIGHT_S,
    ) -> tuple[Any, Any, float]:
        import http.client

        began = time.monotonic()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            data = None if body is None else json.dumps(body).encode()
            conn.request(method, path, body=data, headers=headers or {})
            response = conn.getresponse()
            raw = response.read()
            return response.status, json.loads(raw or b"null"), time.monotonic() - began
        except TimeoutError:
            return "timeout", None, time.monotonic() - began
        finally:
            conn.close()

    return server, thread, request


def part_f() -> None:
    import asyncio
    import threading

    from fastapi import APIRouter, FastAPI, Request
    from fastapi.concurrency import run_in_threadpool
    from sqlalchemy.exc import IntegrityError

    def tenant_scoped_session_for() -> contextlib.nullcontext[None]:
        """A typed stand-in: the classifier reads call names, so the demo handlers below only
        need a call named like the app's session entry point, never a real session."""
        return contextlib.nullcontext()

    def secret_manager_config_factory() -> str:
        return "a stand-in named like a NET_CALLS entry"

    # F1: the security-suite check, on the real app and on a demo app.
    sys.path.insert(0, str(ROOT / "tests" / "security"))
    import async_handler_check as ahc

    real = ahc._real_app()
    walked, problems = ahc.violations(real)
    check(
        "F",
        f"the real app: {walked} routes walked (pinned {ahc.EXPECTED_ROUTES}), every async "
        f"handler listed with the class its body has {problems[:3]}",
        walked == ahc.EXPECTED_ROUTES == 150 and problems == [] and len(ahc.ASYNC_HANDLERS) == 131,
    )
    ingestion = {
        r.endpoint.__name__: ahc.classify(r.endpoint)
        for r in ahc.routes_of(real)
        if ahc._module_of(r.endpoint) == "app/datasets/dataset_source_ingestion_routes.py"
    }
    check(
        "F",
        f"the five ingestion handlers: four plain def, create truly_async ({ingestion})",
        ingestion
        == {
            "cancel": None,
            "create": "truly_async",
            "list_all": None,
            "read_one": None,
            "run": None,
        },
    )
    included_only = sum(1 for r in real.routes if type(r).__name__ == "_IncludedRouter")
    flat = [r for r in real.routes if type(r).__name__ == "APIRoute"]
    check(
        "F",
        f"the walk descends into included routers: {included_only} of them, {len(flat)} routes "
        f"at the top level, {walked} walked",
        included_only > 10 and walked > len(flat) + 100,
    )

    demo = FastAPI()

    @demo.get("/a")
    async def awaitless() -> dict[str, Any]:
        with tenant_scoped_session_for():
            return {}

    @demo.get("/b")
    def plain() -> dict[str, Any]:
        return {}

    @demo.get("/c")
    async def awaiting(request: Request) -> dict[str, Any]:
        await request.body()
        await run_in_threadpool(lambda: tenant_scoped_session_for())
        return {}

    @demo.get("/d")
    async def nested(request: Request) -> dict[str, Any]:
        async def inner() -> None:
            await asyncio.sleep(0)

        del inner
        return {"open": secret_manager_config_factory()}

    @demo.get("/e")
    async def then_blocks(request: Request) -> dict[str, Any]:
        async for _ in request.stream():
            break
        tenant_scoped_session_for()
        return {}

    sub = APIRouter()

    @sub.get("/f")
    async def included() -> dict[str, Any]:
        return {"x": 1}

    demo.include_router(sub, prefix="/x")
    here = ahc._module_of(awaitless)
    found = ahc.async_handlers(demo)
    want = {
        (here, "awaitless"): "no_await_db",
        (here, "awaiting"): "truly_async",
        (here, "nested"): "no_await_net",
        (here, "then_blocks"): "awaits_then_blocks",
        (here, "included"): "unknown",
    }
    check(
        "F",
        f"classify: db, net (an await only in a nested function does not count), awaits then "
        f"blocks, truly async, unknown; an included router's handler is found; a def is not "
        f"({sorted(found.items())})",
        found == want,
    )
    listed = {k: v for k, v in want.items() if v != "unknown"}
    _, unknown_only = ahc.violations(demo, listed, None)
    _, new = ahc.violations(demo, {k: v for k, v in listed.items() if k[1] != "awaitless"}, None)
    _, reclassified = ahc.violations(demo, {**listed, (here, "nested"): "no_await_db"}, None)
    _, stale = ahc.violations(demo, {**listed, (here, "plain"): "no_await_db"}, None)
    _, bogus = ahc.violations(demo, {**listed, (here, "included"): "unknown"}, None)
    count, miscounted = ahc.violations(demo, listed, 99)
    check(
        "F",
        f"each fault is RED: an unlisted (new) handler, a silently reclassified one, a stale "
        f"line, an invented class, a route count that moved ({unknown_only}, {new}, "
        f"{reclassified}, {stale}, {bogus}, {miscounted})",
        len(unknown_only) == 1
        and "`async def included` (unknown) is not listed" in unknown_only[0]
        and any("`async def awaitless` (no_await_db) is not listed" in p for p in new)
        and any("`nested` listed no_await_db, its body is no_await_net" in p for p in reclassified)
        and any("`plain` is listed but is no longer an async handler" in p for p in stale)
        and any("unknown class 'unknown'" in p for p in bogus)
        and any(f"walked {count} routes, expected 99" in p for p in miscounted),
    )
    _, blocking = ahc.violations(
        real,
        {
            **ahc.ASYNC_HANDLERS,
            ("app/datasets/dataset_source_ingestion_routes.py", "create"): "awaits_then_blocks",
        },
    )
    check(
        "F",
        f"an ingestion handler may only be truly_async ({blocking})",
        any("may only be truly_async" in p for p in blocking),
    )

    # F2: on one event loop, a /run (and a create) in flight never stops another request.
    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role

    def resolver(request: Any) -> Any:
        return AuthenticatedPrincipal(
            issuer="https://issuer.example", subject=request.headers.get("x-test-principal")
        )

    def lookup(issuer: str, subject: str, organization_id: uuid.UUID) -> Any:
        return Role.WORKSPACE_ADMIN if organization_id == h1.ORG else None

    app = FastAPI()
    app.include_router(
        routes.build_dataset_source_ingestion_router(
            cast(Any, None),
            principal_resolver=resolver,
            role_lookup=lookup,
            runtime_factory=lambda: cast(Any, "runtime"),
        )
    )

    @app.get("/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    base = (
        f"/api/v1/organizations/{h1.ORG}/projects/{h1.PROJECT}/dataset-sources/"
        f"{uuid.uuid4()}/ingestions"
    )
    ing = str(uuid.uuid4())
    admin = {"x-test-principal": "user-admin"}
    entered, released = threading.Event(), threading.Event()

    def blocking_step(*a: Any, **k: Any) -> dict[str, Any]:
        entered.set()
        released.wait(10)
        return {"status": "cancelled"}

    def cancel_arrives(*a: Any, **k: Any) -> dict[str, Any]:
        released.set()
        return {"status": "capturing", "cancel_requested": True}

    saved = routes.run_ingestion_step, routes.cancel_ingestion, routes.start_ingestion
    server, thread, request = _serve(app)
    try:
        routes.run_ingestion_step, routes.cancel_ingestion = blocking_step, cancel_arrives
        ran: list[Any] = []
        runner = threading.Thread(
            target=lambda: ran.append(
                request("POST", f"{base}/{ing}/run", headers=admin, timeout=30)
            )
        )
        runner.start()
        entered.wait(5)
        other = request("GET", "/health", headers={"x-test-principal": "user-other"})
        cancelled = request("POST", f"{base}/{ing}/cancel", headers=admin)
        released.set()
        runner.join(15)
        check(
            "F",
            f"while /run is in flight, another principal's request is answered "
            f"({other[0]}, {other[2]:.2f} s) and the cancel over HTTP too ({cancelled[0]}, "
            f"{cancelled[2]:.2f} s); the step then ends ({ran[0][:2] if ran else None})",
            other[0] == 200
            and other[2] < IN_FLIGHT_S
            and cancelled[:2] == (200, {"status": "capturing", "cancel_requested": True})
            and ran
            and ran[0][:2] == (200, {"status": "cancelled"}),
        )
        entered.clear()
        released.clear()

        def blocking_start(*a: Any, **k: Any) -> tuple[dict[str, Any], bool]:
            entered.set()
            released.wait(10)
            return {"status": "capturing"}, True

        routes.start_ingestion = blocking_start
        created: list[Any] = []
        starter = threading.Thread(
            target=lambda: created.append(
                request(
                    "POST",
                    base,
                    body={"purpose": "training", "dataset_name": "f2"},
                    headers={
                        **admin,
                        "Idempotency-Key": "f2-key-0001",
                        "Content-Type": "application/json",
                    },
                    timeout=30,
                )
            )
        )
        starter.start()
        entered.wait(5)
        during = request("GET", "/health")
        released.set()
        starter.join(15)
        check(
            "F",
            f"while a create pins its snapshot, another request is answered ({during[0]}, "
            f"{during[2]:.2f} s); the create then answers ({created[0][:2] if created else None})",
            during[0] == 200
            and during[2] < IN_FLIGHT_S
            and created
            and created[0][:2] == (201, {"status": "capturing"}),
        )
    finally:
        released.set()
        routes.run_ingestion_step, routes.cancel_ingestion, routes.start_ingestion = saved
        server.should_exit = True
        thread.join(10)

    # F3: a CHECK or trigger refusal on the cancel's write is the typed refusal, never a 500.
    class _Diag:
        def __init__(self, constraint: str | None) -> None:
            self.constraint_name = constraint

    class _PgError(Exception):
        def __init__(self, sqlstate: str, constraint: str | None) -> None:
            super().__init__(sqlstate)
            self.sqlstate = sqlstate
            self.diag = _Diag(constraint)

    cases = {
        "final trigger": ("23514", "tr_dataset_source_ingestions_update_guard_final"),
        "cancel CHECK": ("23514", "ck_dataset_source_ingestions_cancel"),
        "frozen-column guard": ("23514", "tr_dataset_source_ingestions_update_guard_frozen"),
        "status CHECK": ("23514", "ck_dataset_source_ingestions_status"),
        "no constraint name": ("23514", None),
        "a unique violation": ("23505", "ck_dataset_source_ingestions_cancel"),
    }
    with h1_world() as w:
        w.source = Paged(n=10, page=5)
        cid = rest_connect(w, {**p3.CONFIG, "fields": None})
        view, _ = w.start(cid, "k-f3", runtime=w.runtime(private_networks=p3.NETS))
        saved_request = store.request_cancel
        got: dict[str, Any] = {}
        try:
            for label, (state, constraint) in cases.items():

                def refused(
                    *a: Any, state: str = state, constraint: Any = constraint, **k: Any
                ) -> Any:
                    raise IntegrityError("UPDATE", {}, _PgError(state, constraint))

                store.request_cancel = refused
                got[label] = cancel(w, cid, view["id"])
        finally:
            store.request_cancel = saved_request
    typed = {k for k, v in got.items() if v == "ingestion_not_cancellable"}
    raised = {k for k, v in got.items() if str(v).startswith("IntegrityError: (")}
    check(
        "F",
        f"only the already-final refusals (the final-state trigger, the cancel CHECK) on the "
        f"cancel's write are ingestion_not_cancellable; every other integrity error propagates "
        f"(typed {sorted(typed)}, raised {sorted(raised)})",
        typed == {"final trigger", "cancel CHECK"}
        and raised == set(cases) - typed
        and service.CHECK_VIOLATION == "23514",
    )

    # F4: the deadline and body budget each default-budget caller reaches the transport with.
    import inspect
    import urllib.request

    from packages.litellm_client import secret_manager_integration as secrets_mod
    from packages.security import privacy_boundary as pb
    from packages.security.outbound_guard import BodyBudget
    from workers.training import object_store_probe

    from app.auth import oidc_login

    class _Stop(Exception):
        pass

    seen: dict[str, Any] = {}
    real = pb.urlopen_in_boundary
    signature = inspect.signature(real)

    def recording(name: str) -> Any:
        def wrapper(*a: Any, **k: Any) -> Any:
            bound = signature.bind(*a, **k)
            bound.apply_defaults()
            seen[name] = (
                bound.arguments["timeout"],
                bound.arguments["deadline"],
                bound.arguments["body_budget"],
            )
            raise _Stop

        return wrapper

    request_ = urllib.request.Request("https://budget.example/x")
    saved_boundary = pb.runtime_private_boundary
    pb.runtime_private_boundary = lambda: cast(Any, object())
    try:
        for name, call in (
            ("oidc_login", lambda: oidc_login.identity_provider_opener(request_)),
            ("secret_manager_integration", lambda: secrets_mod._open(request_, 7.0)),
            ("object_store_probe", lambda: object_store_probe._open(request_, 7.0)),
        ):
            pb.urlopen_in_boundary = recording(name)
            with contextlib.suppress(_Stop):
                call()
    finally:
        pb.urlopen_in_boundary = real
        pb.runtime_private_boundary = saved_boundary
    stream = BodyBudget(total_s=300.0, min_rate_bps=None, window_s=20.0)
    check(
        "F",
        f"the three default-budget callers reach the transport with a 60 s header deadline and "
        f"the 300 s stream body budget, exactly ({seen})",
        seen
        == {
            "oidc_login": (10.0, 60.0, stream),
            "secret_manager_integration": (7.0, 60.0, stream),
            "object_store_probe": (7.0, 60.0, stream),
        },
    )


def main() -> int:
    for part in (part_r, part_d, part_t, part_c, part_g, part_f):
        part()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
