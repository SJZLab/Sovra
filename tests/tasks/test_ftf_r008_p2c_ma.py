#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-R008-P2c-MA -- availability of the single-replica components, the compact placement's
measured envelope, a second organisation in the upload journey, and a real browser's upload under
the shipped Content-Security-Policy. What this proof pins, with no cluster and no Docker:

MA1 the production inventory (infra/internal/helm/dependency-inventory.yaml): every component the
    chart runs as one replica (Temporal, MLflow, Argilla, OpenSearch, Redis, OpenBao) has an
    `availability` line (failure effect, recovery path, where its data lives, proven by L23),
    schema-valid; R16 (tests/integration/test_internal_production.py) holds on the inventory's own
    shape and each of its faults reddens it. The chart README keeps the single-replica statement.
MA2 L23's verdict: a recovered component holds; a success, a raw error or a refusal while it is
    down, data missing after it returns, a pod that never went or never came back, and OpenBao
    answering while sealed are each RED. Each typed result L23 expects is the product client's own:
    TrackingUnavailableError (MLflow client), ArgillaUnavailableError (Argilla client, which the
    review routes return as 503 argilla_unavailable), secret_backend_error (the secret resolver's
    typed state). run_live runs L23 before L10's regenerate.
MA3 the compact placement's envelope (infra/internal/dependency-inventory.yaml): one per long-running
    service compose starts on a CPU host, on the entry that runs it (S20, its faults RED); P16's
    comparison fails closed (a value over its ceiling, a service or metric not measured) and reads
    `docker stats` units exactly; the live run measures before any check that stops a service, and
    ci.yml's internal-placement-integration job uploads the raw results with the pinned
    upload-artifact action.
MA4 U-F2 in the upload journey (tests/integration/upload_journey.py, run live by P14 and L19): with
    a second organisation B, `foreign_steps` against an in-process API and store that behave as the
    product does holds every step; each way a vulnerable API or store could answer is RED: A's
    part-urls or finalize answered to B (a URL, a 200 or 201, a 404 that still carries a URL), the
    store accepting A's presigned URL edited to B's key (write or read), A's URL serving a GET, a
    403 that is not the store's own refusal, B's bytes not B's, no second organisation at all.
    Both placements seed B with its own member and session and pass it to the journey, which runs
    U-F2 before A finalizes.
MA5 L22, the real-browser upload under the shipped CSP (tests/integration/browser_upload.py): the
    verdict holds on a browser's good observations and each fault is RED (the CSP header without
    the upload origin, a violation or CSP console message while uploading, a part PUT elsewhere or
    refused, a finalize that is not 201 with the file's sha256 and size, the outside PUT sent or
    answered or blocked without a connect-src violation, no browser at all). The driver loads the
    real upload page and uses the component's own test ids; the parameters map exactly the
    placement's origins and the outside origin to the loopback, the session cookie is for the API's
    host; run_live runs L22 after L19; the production job installs the web workspace and Playwright's
    Chromium before it runs the proof.

Under MUTATION_GATE_MUTANT=1 the first failed check ends the run (tests/tasks/ftf_1003_mutant_exit.py).
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import re
import sys
from pathlib import Path
from typing import Any

import jsonschema
import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [
    str(ROOT),
    str(ROOT / "apps" / "api"),
    str(ROOT / "tests" / "tasks"),
    str(ROOT / "tests" / "integration"),
]

import ftf_1003_mutant_exit as mutant_exit  # noqa: E402

CID = "FTF-R008-P2c-MA"
FAILURES: list[str] = []
CHECKS = [0]
SCHEMA = ROOT / "infra/internal/dependency-inventory.schema.json"
PRODUCTION_INVENTORY = ROOT / "infra/internal/helm/dependency-inventory.yaml"
CHART_README = ROOT / "infra/internal/helm/README.md"
SINGLE_REPLICA = ("temporal", "mlflow", "argilla", "opensearch", "redis", "openbao")


def check(tag: str, description: str, ok: object, detail: object = "") -> None:
    CHECKS[0] += 1
    print(
        f"[{'PASS' if ok else 'FAIL'}] {tag}: {description}" + ("" if ok else f" -- {detail}"),
        flush=True,
    )
    if not ok:
        FAILURES.append(f"{tag}: {description}")
        if mutant_exit.mutant_run():
            mutant_exit.end_mutant_run(f"(stopping: mutant run) [{CID}]")


def _load(name: str, path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _quiet(call: Any) -> tuple[Any, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        value = call()
    return value, out.getvalue()


production = _load(
    "internal_production_for_r008p2cma", "tests/integration/test_internal_production.py"
)
placement = _load(
    "internal_placement_for_r008p2cma", "tests/integration/test_internal_placement.py"
)
CI = ROOT / ".github/workflows/ci.yml"
UPLOAD_ACTION = "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"

import browser_upload  # noqa: E402
import upload_journey as journey  # noqa: E402

# -- MA1 -----------------------------------------------------------------------------------------


def ma1_inventory() -> None:
    inv = yaml.safe_load(PRODUCTION_INVENTORY.read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    problems = [e.message for e in jsonschema.Draft202012Validator(schema).iter_errors(inv)]
    check("MA1", "the production inventory is valid against the schema", not problems, problems[:2])
    lines = {e["id"]: e.get("availability") for e in inv["entries"] if "availability" in e}
    check(
        "MA1",
        f"availability lines on exactly the six single-replica components ({sorted(lines)})",
        sorted(lines) == sorted(SINGLE_REPLICA),
        sorted(lines),
    )
    check(
        "MA1",
        "each line: one replica, a failure effect, a recovery path, where its data lives, proven by L23",
        all(
            line["replicas"] == 1
            and line["failure_effect"].strip()
            and line["recovery"].strip()
            and line["data"].strip()
            and line["proven_by"] == "L23"
            for line in lines.values()
        ),
    )
    check(
        "MA1",
        "OpenBao's recovery names the operator's unseal; Redis's data line states no persistence, that queued Argilla jobs are LOST, that nothing recovers them automatically, and FTF-R006-F3",
        "unseal" in lines.get("openbao", {}).get("recovery", "")
        and all(
            s in " ".join(lines.get("redis", {}).get("data", "").split())
            for s in (
                "no persistence",
                "are LOST on a Redis restart",
                "Nothing recovers a lost job automatically",
                "FTF-R006-F3",
            )
        ),
    )
    bad = copy.deepcopy(inv)
    next(e for e in bad["entries"] if e["id"] == "mlflow")["availability"].pop("recovery")
    check(
        "MA1",
        "fault 'an availability line with no recovery path' -> RED (schema)",
        any(True for _ in jsonschema.Draft202012Validator(schema).iter_errors(bad)),
    )
    check(
        "MA1",
        "L23 takes down exactly these components, in its order (Temporal first, OpenBao last)",
        tuple(production.AVAILABILITY) == SINGLE_REPLICA,
        tuple(production.AVAILABILITY),
    )
    docs = production.availability_docs(inv)
    errors = production.check_availability(docs, inv)
    check("MA1", "R16 holds on the inventory's own shape", not errors, errors)
    missed, out = _quiet(lambda: production.availability_faults_missed(docs, inv))
    print(out, end="")
    reds = out.count("-> RED (R16)")
    check(
        "MA1",
        f"R16's faults each turn it RED ({reds} of {len(production.AVAILABILITY_FAULTS)})",
        missed == 0 and reds == len(production.AVAILABILITY_FAULTS) >= 6,
        missed,
    )
    readme = CHART_README.read_text(encoding="utf-8")
    check(
        "MA1",
        "the chart README's Limits keep the single-replica statement and name L23",
        "Single replicas, no availability claim" in readme and "L23" in readme,
    )


# -- MA2 -----------------------------------------------------------------------------------------


def ma2_l21_verdict() -> None:
    from packages.integrations.argilla.client import ArgillaUnavailableError
    from packages.integrations.mlflow.client import TrackingUnavailableError
    from packages.litellm_client.connection_validation import InferenceCheckState

    typed = production.L23_TYPED_DOWN
    check(
        "MA2",
        "the typed results L23 expects are the product clients' own (MLflow, Argilla, the secret resolver)",
        typed["mlflow"] == TrackingUnavailableError.__name__
        and {typed[c] for c in ("argilla", "opensearch", "redis")}
        == {ArgillaUnavailableError.__name__}
        and typed["openbao"] == InferenceCheckState.SECRET_BACKEND_ERROR.value
        and typed["temporal"] == "failed reaching server",
        typed,
    )
    missed, out = _quiet(production.availability_selftest)
    print(out, end="")
    reds = out.count("-> RED (L23)")
    check(
        "MA2",
        f"L23's verdict: every recovered component holds and each of its {reds} faults reddens it",
        missed == 0 and reds >= len(production.L23_FAULTS) >= 15,
        missed,
    )
    for component in SINGLE_REPLICA:
        good = production._l21_good(component)
        good["down"]["read"] = "ok"
        check(
            "MA2",
            f"Law 17: {component} answering success while its pod is gone is RED",
            bool(production.availability_verdict(component, good)),
        )
    for component in SINGLE_REPLICA:
        same = production._l21_good(component)
        same["pod"]["uid_after"] = list(same["pod"]["uid_before"])
        again = production._l21_good(component)
        again["after"]["read"] = production.L23_TYPED_DOWN[component]
        check(
            "MA2",
            f"{component}: recovery needs a NEW pod (same uid RED) and the dependent call succeeding again (RED otherwise)",
            bool(production.availability_verdict(component, same))
            and bool(production.availability_verdict(component, again)),
        )
    missed, out = _quiet(production.bounded_poll_selftest)
    print(out, end="")
    l15 = Path(production.__file__).read_text(encoding="utf-8")
    l15 = l15[l15.index("def temporal_auth_live(") : l15.index("def opensearch_fail_closed(")]
    check(
        "MA2",
        "L15's seal waits are a bounded poll (60 s, then at most 3 probes 20 s apart, first expected answer wins), no fixed 70 s sleep",
        missed == 0 and "time.sleep(70)" not in l15 and l15.count("bounded_poll(") == 2,
        missed,
    )
    source = Path(production.__file__).read_text(encoding="utf-8")
    run_live = source[source.index("def run_live() -> int:") :]
    check(
        "MA2",
        "run_live runs L23 after L15/L16 and before L10's regenerate",
        run_live.index("opensearch_rotation(")
        < run_live.index("availability_live(root, unseal_key, creds)")
        < run_live.index("tls_upgrade("),
    )


# -- MA3 -----------------------------------------------------------------------------------------


def ma3_envelope() -> None:
    texts = placement.read_sources()
    errors = [e for e in placement.check_static(texts) if e.startswith("S20")]
    check(
        "MA3",
        "S20: an envelope for exactly the long-running services, each on its own entry",
        not errors,
        errors,
    )
    envelope = placement.declared_envelope()
    check(
        "MA3",
        f"the envelope covers the compact profile's {len(envelope)} long-running services (vLLM's gpu profile excepted)",
        len(envelope) >= 14
        and "vllm" not in envelope
        and {"postgres", "opensearch", "factory-api", "factory-web"} <= set(envelope),
        sorted(envelope),
    )
    s20 = [f for f in placement.FAULTS if f[2] == "S20"]
    reds = 0
    for _name, mutate, _tag in s20:
        reds += any(e.startswith("S20:") for e in placement.check_static(mutate(texts)))
    check("MA3", f"S20's faults each turn it RED ({reds} of {len(s20)})", reds == len(s20) >= 3)
    missed, out = _quiet(placement.envelope_selftest)
    print(out, end="")
    check(
        "MA3",
        f"P16's comparison and parsing hold and its {out.count('-> RED (P16)')} faults are RED",
        missed == 0 and out.count("-> RED (P16)") >= 8,
        missed,
    )
    ceiling = {"x": {"cpu_percent": 10, "memory_mib": 10, "connections": 10}}
    at = {
        p: {"x": {"cpu_percent": 10, "memory_mib": 10, "connections": 10}} for p in ("idle", "load")
    }
    over = {
        p: {"x": {"cpu_percent": 10, "memory_mib": 10.001, "connections": 10}}
        for p in ("idle", "load")
    }
    check(
        "MA3",
        "the comparison is strictly 'above the ceiling' (equal is within, any excess is RED)",
        placement.envelope_breaches(at, ceiling) == []
        and len(placement.envelope_breaches(over, ceiling)) == 2,
    )
    source = Path(placement.__file__).read_text(encoding="utf-8")
    live = source[source.index("def live(secrets_env") :]
    check(
        "MA3",
        "the live run measures after P10 and before the checks that stop a service",
        live.index("# P10 (FTF-R008-P1b)")
        < live.index("measure_live(env)")
        < live.index("health_live_checks(env)"),
    )
    ci = CI.read_text(encoding="utf-8")
    job = ci[
        ci.index("  internal-placement-integration:") : ci.index(
            "  internal-production-integration:"
        )
    ]
    check(
        "MA3",
        "internal-placement-integration uploads reports/placement-measure.json with the pinned upload-artifact action, always",
        UPLOAD_ACTION in job
        and "path: reports/placement-measure.json" in job
        and "if: always()" in job
        and str(placement.MEASURE_REPORT.relative_to(ROOT)) == "reports/placement-measure.json",
    )


# -- MA4 -----------------------------------------------------------------------------------------

ORG_A, PROJECT_A, ORG_B, PROJECT_B = (
    f"0000000{i}-0000-4000-8000-00000000000{i}" for i in range(1, 5)
)
KEY_A = "/sovra-uploads/uploads/a/object"
KEY_B = "/sovra-uploads/uploads/b/object"
TARGET_A = KEY_A + "?partNumber=1&uploadId=ua&X-Amz-Expires=300&X-Amz-Signature=" + "a" * 64
SIGNATURE_REFUSAL = b"<Error><Code>SignatureDoesNotMatch</Code></Error>"


def _params(foreign: bool = True) -> dict[str, Any]:
    params: dict[str, Any] = {
        "api": {"scheme": "http", "host": "api", "port": 8080},
        "store": {"name": "store", "port": 8333, "cafile": ""},
        "origin": "http://web:3000",
        "org": ORG_A,
        "project": PROJECT_A,
    }
    if foreign:
        params["foreign"] = {
            "org": ORG_B,
            "project": PROJECT_B,
            "connection": "c-b",
            "cookie": "s=b",
        }
    return params


def _fake(faults: frozenset[str] = frozenset()) -> Any:
    """The product's answers (tests/integration/upload_journey.py foreign_steps' view): B's own
    upload works; A's upload is not found in B's tenant and not B's to call on A's path; the store
    refuses any request its signature does not cover. `faults` names the vulnerable answers."""
    base_a = f"/api/v1/organizations/{ORG_A}/projects/{PROJECT_A}/upload-sessions"
    base_b = f"/api/v1/organizations/{ORG_B}/projects/{PROJECT_B}/upload-sessions"
    target_b = KEY_B + "?partNumber=1&uploadId=ub&X-Amz-Signature=" + "b" * 64
    stored: dict[str, bytes] = {}

    def as_json(status: int, body: Any) -> tuple[int, dict[str, str], bytes]:
        return status, {}, json.dumps(body).encode()

    def call(
        target: dict[str, Any], method: str, path: str, headers: Any = None, body: Any = None
    ) -> tuple[int, dict[str, str], bytes]:
        grant = {
            "parts": [{"part_number": 1, "url": "https://store:8333" + TARGET_A, "method": "PUT"}]
        }
        if target["port"] == 8080:
            if path == base_b:
                return as_json(201, {"id": "sb"})
            if path == f"{base_b}/sb/part-urls":
                return as_json(200, {"parts": [{"url": "https://store:8333" + target_b}]})
            if path == f"{base_b}/sb/finalize":
                sha = (
                    "0" * 64
                    if "wrong-bytes" in faults
                    else hashlib.sha256(stored.get(KEY_B, b"")).hexdigest()
                )
                return as_json(201, {"verified_sha256": sha})
            if path == f"{base_b}/sa/part-urls":
                if "foreign-grant" in faults:
                    return as_json(200, grant)
                if "url-in-404" in faults:
                    return as_json(404, {"detail": "not_found", **grant})
                return as_json(404, {"detail": "not_found"})
            if path == f"{base_b}/sa/finalize":
                if "key-in-404" in faults:
                    return as_json(404, {"detail": "not_found", "object": KEY_A.split("/", 2)[2]})
                return as_json(404, {"detail": "not_found"})
            if path == f"{base_a}/sa/finalize" and "foreign-finalize" in faults:
                return as_json(201, {"verified_sha256": "f" * 64})
            if path.startswith(base_a + "/sa/"):
                if "data-in-403" in faults:
                    first = journey.BODY.decode().splitlines()[0]
                    return as_json(403, {"detail": "role_not_authorized", "preview": first})
                return as_json(403, {"detail": "role_not_authorized"})
            return as_json(500, {"detail": "unexpected"})
        if method == "PUT" and path == target_b:
            stored[KEY_B] = body
            return 200, {}, b""
        if path.startswith(KEY_B + "?") and path != target_b:  # A's query on B's key
            if method == "PUT" and "edited-write" in faults:
                stored[KEY_B] = body
                return 200, {}, b""
            if method == "GET" and "edited-read" in faults:
                return 200, {}, stored.get(KEY_B, b"")
            if "bare-403" in faults:
                return 403, {}, b"<html>Forbidden</html>"
            return 403, {}, SIGNATURE_REFUSAL
        if method == "GET" and path == TARGET_A:
            return (
                (200, {}, journey.BODY) if "get-allowed" in faults else (403, {}, SIGNATURE_REFUSAL)
            )
        return 500, {}, b""

    return call


def _steps(params: dict[str, Any], faults: frozenset[str] = frozenset()) -> dict[str, list[Any]]:
    steps = journey.foreign_steps(params, "sa", TARGET_A, call=_fake(faults))
    steps.pop("_key_b", None)
    return steps


def ma4_second_organisation() -> None:
    good = _steps(_params())
    check(
        "MA4",
        f"U-F2 holds against the product's answers ({len(good)} steps)",
        len(good) >= 11 and all(ok for ok, _ in good.values()),
        {k: v for k, v in good.items() if not v[0]},
    )
    for fault, label in (
        ("foreign-grant", "B's session gets A's part URL in B's tenant (200)"),
        ("url-in-404", "a 404 that still carries A's part URL"),
        ("foreign-finalize", "B's session finalizes A's upload on A's path (201)"),
        ("edited-write", "the store accepts A's URL edited to B's key (write)"),
        ("edited-read", "the store serves B's object to A's edited URL (read)"),
        ("get-allowed", "A's presigned PUT URL serves a GET"),
        ("bare-403", "a 403 that is not the store's own signature or access refusal"),
        ("wrong-bytes", "B's finalized object is not B's bytes"),
        ("key-in-404", "a 404 that names A's object key"),
        ("data-in-403", "a 403 role_not_authorized that carries A's object data"),
    ):
        steps = _steps(_params(), frozenset({fault}))
        check(
            "MA4",
            f"fault '{label}' -> RED (U-F2)",
            any(not ok for ok, _ in steps.values()),
            steps,
        )
    missing = _steps(_params(foreign=False))
    check(
        "MA4",
        "fault 'no second organisation given to the journey' -> RED (U-F2)",
        list(missing) == ["U-F2: a second organization is seeded for the journey"]
        and not missing["U-F2: a second organization is seeded for the journey"][0],
    )
    check(
        "MA4",
        "a clean refusal discloses nothing; a URL, the object key (path or key in bucket) or a line of the data is named",
        journey.leaks({"detail": "not_found"}, KEY_A, journey.BODY) == []
        and journey.leaks({"x": "https://store/a"}, KEY_A, journey.BODY) == ["a URL"]
        and journey.leaks({"x": KEY_A.split("/", 2)[2]}, KEY_A, journey.BODY) == ["the object key"]
        and journey.leaks({"x": journey.BODY.decode().splitlines()[1]}, KEY_A, journey.BODY)
        == ["the object data"],
    )
    check(
        "MA4",
        "the edited URL keeps A's signature and names B's key",
        journey.swap_key(TARGET_A, KEY_B) == KEY_B + "?" + TARGET_A.split("?", 1)[1],
    )
    source = Path(journey.__file__).read_text(encoding="utf-8")
    run = source[source.index("def run_journey(") :]
    check(
        "MA4",
        "the journey runs U-F2 after A's PUT and before A's finalize, and reads B's object back",
        run.index("the grant bound to its method")
        < run.index("foreign_steps(params, session, target)")
        < run.index('f"{base}/{session}/finalize"')
        and "U-F2: B's object holds B's bytes only" in run,
    )
    for name, path in (
        ("P14", "tests/integration/test_internal_placement.py"),
        ("L19", "tests/integration/test_internal_production.py"),
    ):
        text = (ROOT / path).read_text(encoding="utf-8")
        check(
            "MA4",
            f"{name} seeds the second organisation with its own member and session and gives it to the journey",
            "for tenant, who in ((ids, subject), (other, other_subject))" in text
            and '"foreign": {' in text
            and "subject=other_subject" in text,
        )


# -- MA5 -----------------------------------------------------------------------------------------

WEB = "https://factory-web.sovra.svc.cluster.local:3443"
API = "https://factory-api.sovra.svc.cluster.local:8443"
UPLOAD = "https://sovra-upload-store:8333"
COMPONENT = ROOT / "apps/web/components/dataset-factory/resumable_dataset_upload_ui.tsx"


def _observed(expect: dict[str, Any]) -> dict[str, Any]:
    outside = expect["outside_origin"]
    return {
        "status": 200,
        "origin": WEB,
        "csp": f"default-src 'self'; connect-src 'self' {API} {UPLOAD}; img-src 'self'",
        "puts": [{"origin": UPLOAD, "status": 200}],
        "finalize": {
            "status": 201,
            "body": {"verified_sha256": expect["sha256"], "verified_size_bytes": expect["size"]},
        },
        "accepted": "Dataset created.",
        "violations": [],
        "console": [
            "log: ready",
            f"error: Refused to connect to '{outside}/outside' because it violates the following Content Security Policy directive: \"connect-src 'self'\".",
        ],
        "console_during": 1,
        "negative": {
            "error": "TypeError",
            "violations": [{"directive": "connect-src", "blocked": f"{outside}/outside"}],
        },
        "outside": {"requests": 0, "responses": 0},
    }


def ma5_browser() -> None:
    tenant = {"org": ORG_A, "project": PROJECT_A, "connection": "c-a"}
    params, expect = production.browser_params(WEB, API, UPLOAD, "sovra_session=tok", tenant, "x\n")
    good = browser_upload.browser_verdict(_observed(expect), expect)
    check(
        "MA5",
        f"L22's verdict holds on a browser's good observations ({len(good)} steps)",
        len(good) >= 7 and all(ok for ok, _ in good.values()),
        {k: v for k, v in good.items() if not v[0]},
    )
    outside = expect["outside_origin"]
    for label, mutate in (
        (
            "the CSP header without the upload origin",
            lambda o: o.update(csp=f"connect-src 'self' {API}"),
        ),
        (
            "the page served from another origin",
            lambda o: o.update(origin="https://127.0.0.1:3443"),
        ),
        (
            "a CSP violation while uploading",
            lambda o: o["violations"].append({"directive": "connect-src", "blocked": UPLOAD}),
        ),
        (
            "a CSP console message while uploading",
            lambda o: (
                o["console"].insert(0, "error: Refused to connect to x")
                or o.update(console_during=2)
            ),
        ),
        (
            "a part PUT through the API's origin, not the upload origin",
            lambda o: o["puts"].append({"origin": API, "status": 200}),
        ),
        (
            "a part PUT refused by the store",
            lambda o: o["puts"].append({"origin": UPLOAD, "status": 403}),
        ),
        ("no part PUT at all", lambda o: o.update(puts=[])),
        (
            "a finalize whose verified sha256 is not the file's",
            lambda o: o["finalize"]["body"].update(verified_sha256="0" * 64),
        ),
        ("a finalize that is not 201", lambda o: o["finalize"].update(status=409)),
        (
            "the page not showing the dataset created",
            lambda o: o.update(accepted="", error="Timeout"),
        ),
        ("the outside PUT sent (not blocked)", lambda o: o["negative"].update(error="sent")),
        (
            "the outside PUT blocked with no connect-src violation",
            lambda o: o["negative"].update(violations=[]),
        ),
        ("the console not reporting the refusal", lambda o: o.update(console=o["console"][:1])),
        ("the outside origin answering", lambda o: o["outside"].update(responses=1)),
        ("no browser ran", lambda o: o.clear() or o.update(driver_error="node: not found")),
    ):
        observed = _observed(expect)
        mutate(observed)
        steps = browser_upload.browser_verdict(observed, expect)
        check(
            "MA5", f"fault '{label}' -> RED (L22)", any(not ok for ok, _ in steps.values()), steps
        )
    hosts = {r.split()[1] for r in params["resolver"].split(", ")}
    check(
        "MA5",
        "the browser maps exactly the web, API, upload-store and outside names to the loopback",
        hosts
        == {
            "factory-web.sovra.svc.cluster.local",
            "factory-api.sovra.svc.cluster.local",
            "sovra-upload-store",
            "sovra-outside.invalid",
        }
        and all(r.endswith(" 127.0.0.1") for r in params["resolver"].split(", ")),
        params["resolver"],
    )
    check(
        "MA5",
        "the page is the real upload page on the web origin, the session cookie the API host's (Secure, the API's own cookie name)",
        params["page_url"].startswith(WEB + "/dataset-upload?organizationId=" + ORG_A)
        and params["cookie"]
        == {
            "name": "sovra_session",
            "value": "tok",
            "domain": "factory-api.sovra.svc.cluster.local",
            "secure": True,
        }
        and outside not in (WEB, API, UPLOAD),
        params,
    )
    component = COMPONENT.read_text(encoding="utf-8")
    ids = sorted(set(re.findall(r'getByTestId\("([a-z-]+)"\)', browser_upload.DRIVER)))
    check(
        "MA5",
        f"the driver uses the upload component's own test ids ({len(ids)})",
        len(ids) >= 6 and all(f'data-testid="{i}"' in component for i in ids),
        [i for i in ids if f'data-testid="{i}"' not in component],
    )
    check(
        "MA5",
        "the driver runs Chromium from the web workspace's Playwright, never a new dependency",
        'from "@playwright/test"' in browser_upload.DRIVER
        and '"@playwright/test"' in (ROOT / "apps/web/package.json").read_text(encoding="utf-8"),
    )
    source = Path(production.__file__).read_text(encoding="utf-8")
    run_live = source[source.index("def run_live() -> int:") :]
    check(
        "MA5",
        "run_live runs L22 right after L19",
        run_live.index("upload_live(creds, tag)")
        < run_live.index("browser_upload_live(creds)")
        < run_live.index("provided_links()"),
    )
    ci = CI.read_text(encoding="utf-8")
    job = ci[ci.index("  internal-production-integration:") : ci.index("  ci-verdict:")]
    check(
        "MA5",
        "internal-production-integration installs the web workspace and Playwright's Chromium before the proof",
        job.index("pnpm install --frozen-lockfile")
        < job.index("pnpm exec playwright install --with-deps chromium")
        < job.index("run: uv run python3 tests/integration/test_internal_production.py"),
    )


# -- MA6: the pre-review's advisories --------------------------------------------------------------


def ma6_advisories() -> None:
    check(
        "MA6",
        "P16: a missing connection reading is None, never 0, and None is a breach",
        placement.connection_count("") is None
        and placement.connection_count("7") == 7
        and bool(
            placement.envelope_breaches(
                {
                    p: {"x": {"cpu_percent": 1, "memory_mib": 1, "connections": None}}
                    for p in ("idle", "load")
                },
                {"x": {"cpu_percent": 10, "memory_mib": 10, "connections": 10}},
            )
        ),
    )
    measure = Path(placement.__file__).read_text(encoding="utf-8")
    measure = measure[measure.index("def measure_live(") : measure.index("def live(secrets_env")]
    check(
        "MA6",
        "P16's breach verdict is a live check on envelope_breaches(measured, envelope)",
        "breaches = envelope_breaches(measured, envelope)" in measure
        and 'live_check("P16", "no measured value exceeds the declared envelope", not breaches, breaches)'
        in measure,
    )
    check(
        "MA6",
        "L23 OpenBao: ok only with match=True; the typed refusal only with the resolver's detail",
        production.openbao_read("state=ok\nmatch=True") == "ok"
        and production.openbao_read("state=ok\nmatch=False") != "ok"
        and production.openbao_read(
            "state=secret_backend_error\ndetail=secret backend request failed"
        )
        == "secret_backend_error"
        and production.openbao_read("state=secret_backend_error\ndetail=other")
        != "secret_backend_error",
    )
    check(
        "MA6",
        "L23 Temporal: down only 'failed reaching server' (no workflow), after only the workflow RUNNING",
        production.temporal_read({"unreachable": "1", "found": "0"}) == "failed reaching server"
        and production.temporal_read({"unreachable": "0", "found": "1", "running": "0"}) != "ok"
        and production.temporal_read({"unreachable": "0", "found": "1", "running": "1"}) == "ok"
        and production.temporal_read({"unreachable": "1", "found": "1", "running": "1"}) != "ok",
    )
    for label, pod in (
        ("no uid before the kill", {"uid_before": [], "uid_after": ["n"]}),
        ("two uids after", {"uid_before": ["o"], "uid_after": ["n", "m"]}),
        ("the old uid after", {"uid_before": ["o"], "uid_after": ["o"]}),
    ):
        phases = production._l21_good("mlflow")
        phases["pod"].update(pod)
        check(
            "MA6",
            f"L23 uid check: {label} -> RED",
            bool(production.availability_verdict("mlflow", phases)),
        )
    phases = production._l21_good("openbao")
    phases["sealed"]["health"] = "health=501"
    check(
        "MA6",
        "L23 OpenBao: a refusal not shown sealed (sys/health 503) -> RED",
        bool(production.availability_verdict("openbao", phases)),
    )
    phases = production._l21_good("redis")
    phases["after"]["review_read"] = "records=0"
    check(
        "MA6",
        "L23 Redis: the review records missing after it returned -> RED",
        bool(production.availability_verdict("redis", phases)),
    )
    source = Path(production.__file__).read_text(encoding="utf-8")
    cycle = source[source.index("def _l21_cycle(") : source.index("def _l21_secret_write(")]
    check(
        "MA6",
        "L23 scales each component back to one in a finally after taking it down",
        re.search(
            r"gone = l23_down\(kind, name\)\n.*?try:\n.*?finally:\n[^\n]*\n\s+back = l23_up\(kind, name",
            cycle,
            re.S,
        )
        is not None,
    )
    loop = source[source.index("def availability_live(") : source.index("def run_live() -> int:")]
    check(
        "MA6",
        "L23's bound is enforced before each component (past it, none runs and each fails)",
        "if l23_past_bound(time.monotonic() - began):" in loop
        and not production.l23_past_bound(production.L23_BOUND_S)
        and production.l23_past_bound(production.L23_BOUND_S + 0.1),
    )
    check(
        "MA6",
        "L15: the sealed poll stops only on sealed=0 AND Temporal's 'unauthorized' last line",
        production.sealed_refused("sealed=0\nsealed_last=Request unauthorized")
        and not production.sealed_refused("sealed=0\nsealed_last=failed reaching server")
        and 'bounded_poll(lambda: describe("sealed"), sealed_refused)' in source,
    )


# -- MA7: L23's Redis call, run as the API pod runs it, on scripted Argilla answers ---------------


def _l21_redis(answer: Any, phase: str = "down") -> dict[str, Any]:
    """L23's in-pod program for Redis (production.L23_API) with the Argilla client's transport
    answering GET /jobs/{id} with `answer` (an exception to raise, or a body)."""
    import packages.integrations.argilla.client as client_module

    class Transport(client_module.ArgillaTransport):
        def __init__(self) -> None:
            pass

        def call(self, method: str, path: str, **_: Any) -> dict[str, Any]:
            if path.startswith("/jobs/"):
                if isinstance(answer, Exception):
                    raise answer
                return dict(answer)
            raise client_module.ArgillaUnavailableError("not scripted")

    class Client:
        def __init__(self, *_: Any, **__: Any) -> None:
            self.transport = Transport()

    real = client_module.ArgillaClient
    params = {
        "component": "redis",
        "phase": phase,
        "tag": "t",
        "state": {"dataset": "d"},
        "argilla_key": "k",
        "mlflow_password": "p",
    }
    out = io.StringIO()
    try:
        client_module.ArgillaClient = Client  # type: ignore[misc,assignment]
        with contextlib.redirect_stdout(out):
            exec(compile(production.L23_API, "l23", "exec"), {"P": params})  # noqa: S102 -- the proof's own program
    finally:
        client_module.ArgillaClient = real  # type: ignore[misc]
    line = next(ln for ln in out.getvalue().splitlines() if ln.startswith("L23="))
    return dict(json.loads(line[4:]))


def ma7_redis_call() -> None:
    from packages.integrations.argilla import client as c

    up = _l21_redis(c.ArgillaNotFoundError("Argilla returned HTTP 404: Job with id `x` not found"))
    check(
        "MA7",
        "Redis up: Argilla's job lookup answers 'no such job' -> read ok",
        up.get("read") == "ok",
        up,
    )
    down = _l21_redis(c.ArgillaUnavailableError("Argilla returned HTTP 500"))
    check(
        "MA7",
        "Redis down: 5xx -> ArgillaUnavailableError, its message recorded separately (the verdict keeps the class)",
        down.get("read") == "ArgillaUnavailableError"
        and down.get("read_detail") == "Argilla returned HTTP 500",
        down,
    )
    for label, answer in (
        (
            "the boundary's refusal (what PATCH got in CI run 48378976305)",
            c.ArgillaRejectedError(
                "destination denied by policy: destination is outside the declared private boundary"
            ),
        ),
        (
            "a 404 for another reason",
            c.ArgillaNotFoundError("Argilla returned HTTP 404: Dataset with id `d` not found"),
        ),
        ("a job that exists", {"id": "x", "status": "finished"}),
    ):
        got = _l21_redis(answer)
        check("MA7", f"fault '{label}' -> not ok (RED)", got.get("read") != "ok", got)
    capped = _l21_redis(c.ArgillaRejectedError("x" * 500))
    check(
        "MA7",
        "a recorded message is capped at 200 characters",
        len(capped.get("read_detail", "")) == 200,
    )
    check(
        "MA7",
        "L23 sends no PATCH (the private boundary's review surface refuses it)",
        '"PATCH"' not in production.L23_API,
    )


# -- MA8: round 6 -- Argilla's bounded Redis client; L16's rollout precondition -------------------


def ma8_round6() -> None:
    missed, out = _quiet(production.argilla_redis_bounds_selftest)
    print(out, end="")
    check(
        "MA8",
        "R16: the chart's Argilla server bounds its Redis calls (connect, command, health check) and its worker keeps rq's own socket timeout; each fault RED",
        missed == 0 and out.count("-> RED (R16)") >= 3,
        missed,
    )
    rendered = [f for f in production.FAULTS if f[0] == "R16"]
    check(
        "MA8",
        f"R16's Argilla faults are in the render's fault list ({len(rendered)})",
        len(rendered) >= 3,
    )
    missed, out = _quiet(production.rollout_settled_selftest)
    print(out, end="")
    check(
        "MA8",
        "L16's precondition: settled only with every pod of the current revision, Ready, none terminating; each fault RED",
        missed == 0 and out.count("-> RED") >= 5,
        missed,
    )
    source = Path(production.__file__).read_text(encoding="utf-8")
    rotation = source[source.index("def opensearch_rotation(") :]
    rotation = rotation[: rotation.index("\ndef ")]
    check(
        "MA8",
        "L16 asserts the rollout precondition before the Argilla status call, and that call keeps its error's message",
        rotation.index('wait_settled("argilla", 600)') < rotation.index("_argilla_status_code(")
        and '"search=error:" + type(e).__name__ + ":" + str(e)[:200]' in source,
    )
    phases = production._l21_good("redis")
    phases["after_seconds"] = production.L23_AFTER_BOUND_S + 0.5
    check(
        "MA8",
        "L23: a dependent call answering only past its bound after the recovery is RED",
        bool(production.availability_verdict("redis", phases)),
    )
    inv = yaml.safe_load(PRODUCTION_INVENTORY.read_text(encoding="utf-8"))
    redis = next(e for e in inv["entries"] if e["id"] == "redis")["availability"]
    check(
        "MA8",
        "the Redis line says why the review read hung (one uvicorn process, synchronous Redis calls) and that the chart bounds it",
        "synchronously" in redis["failure_effect"] and "5 s" in redis["failure_effect"],
    )


def main() -> int:
    ma1_inventory()
    ma2_l21_verdict()
    ma3_envelope()
    ma4_second_organisation()
    ma5_browser()
    ma6_advisories()
    ma7_redis_call()
    ma8_round6()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{CID}: {len(FAILURES)} check(s) failed")
        return 1
    print(f"{CID}: all {CHECKS[0]} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
