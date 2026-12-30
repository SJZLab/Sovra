#!/usr/bin/env python3
# ci-extra: axolotl
# ruff: noqa: E501
# mypy: disable-error-code="misc,arg-type,index,assignment,method-assign,unused-ignore,attr-defined"
"""FTF-R003-P5c: a worker command fetches a base artifact from a private object store only where
the enforced private boundary declares that exact store on the `training` surface.

`workers.training.base_artifact_loading.worker_artifact_policy` is the one function: with no
policy given, `load_base_artifact` (`training-job prepare`) and `verify_base_artifact`
(`preflight-calibration`, `record-auto-inputs`) fetch under it. No fetch is substituted anywhere
in this file: every request is a real HTTP request, made by the worker's own default fetch
(`_fetch_in_boundary`, FTF-H006's guard through the boundary on `training`), to a local object
store stand-in (the FTF-0706 fixture store behind a loopback HTTP server).

  - P (the policy, pure): the default with no boundary, with the store not declared, declared
    only on another surface, or declared with another scheme, host spelling or port, and for a
    declaration that carries no HTTP read; the endpoint's own policy (its scheme, its port, its
    declared network, no redirects) when the exact store is declared on `training`; a boundary
    that does not load leaves the default; a caller's explicit policy is never replaced;
  - C (`training-job prepare` through `workers.training.__main__.main`, the fetch seam left at
    None as in production): declared on `training` -> PREPARED, every request through the
    boundary on `training` only; no boundary, nothing declared, declared on `data` only, another
    port, another scheme (either way), another host spelling -> BLOCKED
    `artifact_location_denied`, no request reached the store, no beat, nothing left; a store
    whose host resolves outside its declared network and a store that answers with a redirect
    to another host are refused (FTF-H006 stays in the path);
  - V (`verify_base_artifact`, the function `preflight-calibration` and `record-auto-inputs`
    call, with no policy): the same routed / refused pair, and both commands pass no policy of
    their own;
  - L (FTF-R003-P5c-F3): a refusal `outside_the_connection_policy` also names the layer that
    refused (`scheme`, `port`, `shape`, `boundary`, `address`) on the error and in the refusal
    log's message, the reason and the printed result unchanged; pinned pure (L1-L9) and live
    (every C refusal, V4).

The real SeaweedFS fetch (seam removed) is tests/integration/test_ftf_r003_p5b_prepare_run.py
`--object-store seaweedfs`, in the CI job `training-prepare-integration`.
Run: uv run --no-sync python3 tests/tasks/test_ftf_r003_p5c.py
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import ipaddress
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import ftf_r003_fixture as fix  # noqa: E402
import ftf_r003_live as live  # noqa: E402
from packages.security import privacy_boundary as pb  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training import auto_input_recording as auto_input_recording  # noqa: E402
from workers.training import base_artifact_loading as bal  # noqa: E402
from workers.training import (  # noqa: E402
    preflight_calibration_recording as preflight_calibration_recording,
)
from workers.training.object_store_probe import ENV_VARS  # noqa: E402

from app.artifacts.private_s3_artifact_resolver import (  # noqa: E402
    PrivateS3ConnectionConfig,
    default_private_s3_resolver_policy,
)
from app.services.storage_semantics_client import S3Credentials, S3Endpoint  # noqa: E402

CID = "FTF-R003-P5c"
FAILURES: list[str] = []


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


# -- a local object store: the FTF-0706 fixture store behind a real loopback HTTP server --------


class ObjectStore:
    """One HTTP server on 127.0.0.1 in front of a fixture store (`serve`); `redirect_to` makes
    every answer a 302 to another origin instead."""

    def __init__(self) -> None:
        self.store: Any = None
        self.requests: list[str] = []
        self.redirect_to: str | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append(self.path)
                if outer.redirect_to is not None:
                    self.send_response(302)
                    self.send_header("Location", outer.redirect_to + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                answer = outer.store.fetch(
                    f"http://127.0.0.1:{outer.port}{self.path}",
                    None,
                    headers=dict(self.headers.items()),
                )
                self.send_response(answer.status)
                for name, value in answer.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(answer.body)))
                self.end_headers()
                self.wfile.write(answer.body)

            def log_message(self, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.handle_error = lambda *_a: None
        self.port: int = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def serve(self, store: Any) -> None:
        self.store, self.redirect_to = store, None
        self.requests.clear()


STORE = ObjectStore()
ELSEWHERE = ObjectStore()  # the origin a redirect points at: it must never be asked
PORT = STORE.port


def endpoint(**change: Any) -> dict[str, Any]:
    declared = {
        "name": "factory-object-store",
        "scheme": "http",
        "host": "127.0.0.1",
        "port": PORT,
        "network": "127.0.0.1/32",
    }
    declared.update(change)
    return declared


def document(**surfaces_in: list[dict[str, Any]]) -> dict[str, Any]:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    return {
        "schema_version": 1,
        "boundary_id": "ftf-r003-p5c",
        "profile": "zero_egress",
        "deployment": {
            "account": "a",
            "cluster": "none",
            "network": "lo",
            "storage": "s",
            "region": "r",
            "operator_identities": ["op"],
        },
        "threat_model_exclusions": [
            "authorized_operator_access",
            "model_memorization",
            "privileged_host_compromise",
            "ciphertext_only_capture",
        ],
        "surfaces": surfaces,
    }


def boundary(**surfaces_in: list[dict[str, Any]]) -> Any:
    return pb.parse_private_boundary(document(**surfaces_in))


class ManifestFile:
    """The process's boundary as a deployment sets it: `SOVRA_PRIVATE_BOUNDARY` names a manifest
    FILE, loaded by the product's own `runtime_private_boundary` at first use."""

    def __init__(self, **surfaces_in: list[dict[str, Any]]) -> None:
        handle, name = tempfile.mkstemp(prefix="ftf-r003-p5c-boundary-", suffix=".json")
        os.close(handle)
        self.path = Path(name)
        self.path.write_text(json.dumps(document(**surfaces_in)), encoding="utf-8")

    def __enter__(self) -> None:
        pb._RUNTIME.clear()
        os.environ[pb.BOUNDARY_ENV_VAR] = str(self.path)

    def __exit__(self, *_a: object) -> None:
        os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
        pb._RUNTIME.clear()
        self.path.unlink(missing_ok=True)


class Enforced:
    """The process's enforced boundary for the block (what `SOVRA_PRIVATE_BOUNDARY` loads);
    `None` is a process with no boundary at all."""

    def __init__(self, loaded: Any) -> None:
        self.loaded = loaded

    def __enter__(self) -> None:
        pb._RUNTIME.clear()
        if self.loaded is None:
            os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
        else:
            os.environ[pb.BOUNDARY_ENV_VAR] = "installed-by-test"
            pb._RUNTIME["boundary"] = self.loaded

    def __exit__(self, *_a: object) -> None:
        os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
        pb._RUNTIME.clear()


def connection(scheme: str = "http", host: str = "127.0.0.1", port: int | None = None) -> Any:
    return PrivateS3ConnectionConfig(
        endpoint=S3Endpoint(scheme=scheme, host=host, port=PORT if port is None else port),
        credentials=S3Credentials(access_key="worker", secret_key="worker-secret"),
        expected_bucket=fix.fx.CONNECTION.expected_bucket,
        tenant_key_prefix=fix.fx.CONNECTION.tenant_key_prefix,
    )


# -- P: the policy ------------------------------------------------------------------------------


def policy_suite() -> None:
    default = default_private_s3_resolver_policy()
    with Enforced(None):
        got = bal.worker_artifact_policy(connection())
    check(f"P1 no boundary: the default policy ({got})", got == default)
    check(
        "P2 ...which admits no private address and no plain http",
        default.explicit_private_allowlist == () and "http" not in default.allowed_schemes,
    )
    with Enforced(boundary(training=[endpoint()])):
        got = bal.worker_artifact_policy(connection())
    check(
        f"P3 the exact store declared on training: that endpoint's own policy and nothing wider "
        f"({got})",
        got
        == ConnectionPolicy(
            name="boundary-factory-object-store",
            allowed_schemes=frozenset({"http"}),
            allowed_ports=frozenset({PORT}),
            explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
        )
        and got
        == pb.endpoint_connection_policy(
            pb.classify_destination(
                boundary(training=[endpoint()]), "training", f"http://127.0.0.1:{PORT}/"
            ).endpoint
        )
        and got.allow_redirects is False,
    )
    for label, loaded, asked in (
        ("P4 a boundary that declares nothing", boundary(), connection()),
        ("P5 the store declared only on data", boundary(data=[endpoint()]), connection()),
        ("P6 the store declared only on source", boundary(source=[endpoint()]), connection()),
        (
            "P7 declared on training with another port",
            boundary(training=[endpoint(port=PORT + 1)]),
            connection(),
        ),
        (
            "P8 declared on training over https, asked over http",
            boundary(training=[endpoint(scheme="https")]),
            connection(),
        ),
        (
            "P8b declared on training over http, asked over https (the reverse of P8)",
            boundary(training=[endpoint()]),
            connection(scheme="https"),
        ),
        (
            "P9 declared as `localhost`, asked as 127.0.0.1",
            boundary(training=[endpoint(host="localhost")]),
            connection(),
        ),
        (
            "P10 declared as 127.0.0.1, asked as `localhost`",
            boundary(training=[endpoint()]),
            connection(host="localhost"),
        ),
        (
            "P11 declared as 127.0.0.1, asked as another loopback address",
            boundary(training=[endpoint()]),
            connection(host="127.0.0.2"),
        ),
        (
            "P11b declared as `store.internal`, asked as `STORE.INTERNAL` (no case folding)",
            boundary(training=[endpoint(host="store.internal")]),
            connection(host="STORE.INTERNAL"),
        ),
        (
            "P11c declared as 127.0.0.1, asked as `127.0.0.1.` (no trailing-dot stripping)",
            boundary(training=[endpoint()]),
            connection(host="127.0.0.1."),
        ),
        (
            "P12 a tcp declaration (no HTTP read) for the same host and port",
            boundary(training=[endpoint(scheme="tcp")]),
            connection(scheme="tcp"),
        ),
        (
            "P12b the store's scheme in another spelling (`HTTP`), the same store declared",
            boundary(training=[endpoint()]),
            connection(scheme="HTTP"),
        ),
    ):
        with Enforced(loaded):
            got = bal.worker_artifact_policy(asked)
        check(
            f"{label}: the default policy, no private address admitted ({got.name})", got == default
        )

    def unloadable() -> Any:
        raise pb.InvalidBoundaryManifestError("the manifest does not load")

    real = bal.runtime_private_boundary
    bal.runtime_private_boundary = unloadable
    try:
        got = bal.worker_artifact_policy(connection())
    finally:
        bal.runtime_private_boundary = real
    check("P13 a boundary that is configured but does not load: the default policy", got == default)
    check(
        "P14 the surface is `training`, the boundary read is the process's own",
        bal.BOUNDARY_SURFACE == "training"
        and bal.runtime_private_boundary is pb.runtime_private_boundary,
    )
    # FTF-R003-P5c-F3: the layer that refused, worked out in the fetch's own order.
    https_only = default_private_s3_resolver_policy()
    for label, loaded, asked, policy, layer in (
        ("L1 plain http under the https-only default", None, connection(), https_only, "scheme"),
        (
            "L2 https at a port the default does not admit",
            None,
            connection(scheme="https"),
            https_only,
            "port",
        ),
        (
            "L3 https at 443 on a private address, no boundary",
            None,
            connection(scheme="https", port=443),
            https_only,
            "address",
        ),
        (
            "L4 https at 443, an enforced boundary",
            boundary(),
            connection(scheme="https", port=443),
            https_only,
            "boundary",
        ),
        (
            "L5 the declared endpoint's own policy admits the shape, an enforced boundary",
            boundary(training=[endpoint()]),
            connection(),
            pb.endpoint_connection_policy(
                pb.classify_destination(
                    boundary(training=[endpoint()]), "training", f"http://127.0.0.1:{PORT}/"
                ).endpoint
            ),
            "boundary",
        ),
        (
            "L6 the scheme in another spelling (`HTTPS`) is the same scheme to FTF-H006",
            None,
            connection(scheme="HTTPS", port=443),
            https_only,
            "address",
        ),
        (
            "L6b a padded scheme (` https`) is not an admitted scheme",
            None,
            connection(scheme=" https", port=443),
            https_only,
            "scheme",
        ),
        (
            "L6c userinfo in the host, scheme and port admitted: the rest of the URL's shape",
            None,
            connection(scheme="https", host="u:p@127.0.0.1", port=443),
            https_only,
            "shape",
        ),
    ):
        with Enforced(loaded):
            got = bal.refusal_layer(asked, policy)
        check(f"{label}: layer `{layer}` (got {got})", got == layer)
    bal.runtime_private_boundary = unloadable
    try:
        got = bal.refusal_layer(connection(scheme="https", port=443), https_only)
    finally:
        bal.runtime_private_boundary = real
    check(f"L7 a boundary that does not load: layer `boundary` (got {got})", got == "boundary")
    check(
        "L8 the layers, in the fetch's order",
        bal.REFUSAL_LAYERS == ("scheme", "port", "shape", "boundary", "address"),
    )
    look_alike = bal.BaseArtifactLoadError(
        "artifact_location_denied", "OUTSIDE_THE_CONNECTION_POLICY"
    )
    with Enforced(None):
        bal._with_layer(look_alike, connection(), https_only)
    check(
        "L9 only the exact reason `outside_the_connection_policy` gets a layer",
        look_alike.layer is None,
    )


# -- C: `training-job prepare` through the entry point, the fetch seam at None -------------------


def environ(
    scheme: str = "http", host: str = "127.0.0.1", port: int | None = None
) -> dict[str, str]:
    values = {
        "scheme": scheme,
        "host": host,
        "port": str(PORT if port is None else port),
        "region": "us-east-1",
        "access_key": "worker",
        "secret_key": "worker-secret",
    }
    return {ENV_VARS[name]: value for name, value in values.items()}


def prepare(case: fix.Case, store: Any, **env: Any) -> tuple[int, dict[str, Any]]:
    return live.prepare_command(
        case, store=store, fetch=live.PRODUCTION_FETCH, environ=environ(**env)
    )


@contextlib.contextmanager
def refusal_layers() -> Any:
    """(message, `layer` field) of every base-artifact refusal the worker logs inside the block
    (FTF-R003-P5c-F3). The message is what a worker with no formatter prints on stderr; `main`
    disables logging, so this re-enables it here."""
    seen: list[Any] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.getMessage().startswith("base_artifact_"):
                seen.append((record.getMessage(), getattr(record, "layer", "missing")))

    logger = logging.getLogger("sovra.training.base_artifact")
    handler = Capture(level=logging.WARNING)
    previous = logging.root.manager.disable
    logging.disable(logging.NOTSET)
    logger.addHandler(handler)
    try:
        yield seen
    finally:
        logger.removeHandler(handler)
        logging.disable(previous)


def command_suite() -> None:
    opened: list[str] = []
    real_open = pb.open_boundary_stream

    def counting(*args: Any, **kwargs: Any) -> Any:
        opened.append(str(args[1]))
        return real_open(*args, **kwargs)

    pb.open_boundary_stream = counting
    try:
        case = fix.build()
        STORE.serve(case.store)
        lease = live.Store()
        with Enforced(boundary(training=[endpoint()])):
            seam = cli.ARTIFACT_FETCH
            code, result = prepare(case, lease)
        check(
            f"C1 the store declared on training: `training-job prepare` with the production fetch "
            f"is PREPARED ({code} {result})",
            code == cli.EXIT_SUPPORTED and result.get("status") == "PREPARED" and seam is None,
        )
        check(
            f"C2 ...the base artifact came over real HTTP from the store ({len(STORE.requests)} "
            f"requests), every one through the boundary on training only ({sorted(set(opened))})",
            len(STORE.requests) >= 3
            and set(opened) == {"training"}
            and len(opened) == len(STORE.requests),
        )
        job = Path(result.get("job_directory", "/nonexistent"))
        check(
            "C3 ...and the verified base is on disk under the job directory",
            (job / "base" / "tokenizer.json").is_file()
            and (job / "axolotl" / "compiled.json").is_file(),
        )

        def refused(
            label: str,
            loaded: Any,
            events: list[tuple[str, str]],
            reason: str,
            layer: str,
            **env: Any,
        ) -> None:
            """Refused with its typed reason and EXACTLY these boundary refusal events. A store
            the default policy already refuses by shape (plain http) never reaches the boundary,
            so it records none: that refusal is the worker's own configuration. Past the shape,
            the boundary refuses and records its event on `training`."""
            case = fix.build()
            STORE.serve(case.store)
            ELSEWHERE.serve(case.store)
            lease = live.Store()
            opened.clear()
            with Enforced(loaded), refusal_layers() as layers:
                before = len(pb.refusal_events())
                code, result = prepare(case, lease, **env)
                seen = [tuple(e) for e in pb.refusal_events()[before:]]
            check(
                f"{label}: the refusal log names the layer `{layer}` (got {layers})",
                layers == [(f"base_artifact_load_refused layer={layer}", layer)],
            )
            check(
                f"{label}: BLOCKED artifact_location_denied / {reason}, exit 3 ({code} {result})",
                code == cli.EXIT_BLOCKED
                and (result.get("status"), result.get("code"), result.get("reason"))
                == ("BLOCKED", "artifact_location_denied", reason),
            )
            check(
                f"{label}: no request reached any store, no beat, nothing left "
                f"({STORE.requests} {ELSEWHERE.requests} {len(lease.beats)})",
                STORE.requests == []
                and ELSEWHERE.requests == []
                and lease.beats == []
                and sorted(p.name for p in case.root.iterdir()) == [],
            )
            check(
                f"{label}: the boundary's refusal events are exactly {events} (got {seen})",
                seen == events,
            )

        shape = "outside_the_connection_policy"
        refused("C4 no boundary at all (the default policy)", None, [], shape, "scheme")
        refused("C5 a boundary that declares nothing", boundary(), [], shape, "scheme")
        refused(
            "C6 the store declared only on data", boundary(data=[endpoint()]), [], shape, "scheme"
        )
        refused(
            "C7 declared on training with another port",
            boundary(training=[endpoint(port=PORT + 1)]),
            [],
            shape,
            "scheme",
        )
        refused(
            "C7b declared on training over https, the worker configured with http",
            boundary(training=[endpoint(scheme="https")]),
            [],
            shape,
            "scheme",
        )
        refused(
            "C7c declared on training over http, the worker configured with https",
            boundary(training=[endpoint()]),
            [],
            shape,
            "port",
            scheme="https",
        )
        refused(
            "C8 declared as `localhost`, the worker configured with 127.0.0.1",
            boundary(training=[endpoint(host="localhost")]),
            [],
            shape,
            "scheme",
        )
        refused(
            "C9 declared on training, but its host resolves outside its declared network",
            boundary(training=[endpoint(host="localhost", network="10.255.255.0/24")]),
            [("training", "resolved_outside_boundary")],
            shape,
            "boundary",
            host="localhost",
        )
        refused(
            "C9d no boundary, an https store at a port the default does not admit",
            None,
            [],
            shape,
            "port",
            scheme="https",
        )
        refused(
            "C9f no boundary, userinfo in the configured host (https, 443)",
            None,
            [],
            shape,
            "shape",
            scheme="https",
            port=443,
            host="u:p@127.0.0.1",
        )
        refused(
            "C9e no boundary, an https store at 443 on a private address",
            None,
            [],
            shape,
            "address",
            scheme="https",
            port=443,
        )
        # A store the default policy admits by shape (https, 443) at a private address: with an
        # enforced boundary that does not declare it, the boundary itself refuses, with its event.
        for label, loaded in (
            ("C9b an https store at a private address, nothing declared", boundary()),
            (
                "C9c an https store at a private address, declared only on data",
                boundary(data=[endpoint(scheme="https", port=443)]),
            ),
        ):
            case = fix.build()
            STORE.serve(case.store)
            lease = live.Store()
            with Enforced(loaded), refusal_layers() as layers:
                before = len(pb.refusal_events())
                code, result = prepare(case, lease, scheme="https", port=443)
                seen = [tuple(e) for e in pb.refusal_events()[before:]]
            check(
                f"{label}: the refusal log names the layer `boundary` ({layers})",
                layers == [("base_artifact_load_refused layer=boundary", "boundary")],
            )
            check(
                f"{label}: BLOCKED artifact_location_denied by the boundary, one refusal event on "
                f"training, no request, no beat ({code} {result} {seen})",
                code == cli.EXIT_BLOCKED
                and (result.get("status"), result.get("code"))
                == ("BLOCKED", "artifact_location_denied")
                and len(seen) == 1
                and seen[0][0] == "training"
                and STORE.requests == []
                and lease.beats == [],
            )

        # FTF-H006 stays in the path: a declared store that answers with a redirect to another
        # origin is not followed.
        case = fix.build()
        STORE.serve(case.store)
        ELSEWHERE.serve(case.store)
        STORE.redirect_to = f"http://127.0.0.1:{ELSEWHERE.port}"
        lease = live.Store()
        with Enforced(boundary(training=[endpoint()])), refusal_layers() as layers:
            code, result = prepare(case, lease)
        check(
            f"C10 ...a refusal that is not a connection-policy refusal logs no layer ({layers})",
            layers == [("base_artifact_load_refused", None)],
        )
        check(
            f"C10 a declared store that redirects to another origin: refused, the other origin "
            f"never asked ({code} {result} {len(ELSEWHERE.requests)})",
            code == cli.EXIT_BLOCKED
            and result.get("status") == "BLOCKED"
            and ELSEWHERE.requests == []
            and len(STORE.requests) >= 1
            and lease.beats == []
            and sorted(p.name for p in case.root.iterdir()) == [],
        )
        STORE.redirect_to = None
    finally:
        pb.open_boundary_stream = real_open


# -- V: verify_base_artifact (preflight-calibration, record-auto-inputs) ------------------------


def verify_suite() -> None:
    case = fix.build()
    STORE.serve(case.store)

    def verify() -> tuple[str | None, list[str]]:
        target = Path(tempfile.mkdtemp(prefix="ftf-r003-p5c-")) / "base"
        try:
            bal.verify_base_artifact(case.artifact, connection=connection(), directory=target)
        except bal.BaseArtifactLoadError as refused:
            return refused.code, []
        finally:
            files = sorted(p.name for p in target.iterdir()) if target.is_dir() else []
            shutil.rmtree(target.parent, ignore_errors=True)
        return None, files

    with Enforced(boundary(training=[endpoint()])):
        code, files = verify()
    check(
        f"V1 verify_base_artifact with no policy, the store declared on training: verified over "
        f"real HTTP ({code} {files} {len(STORE.requests)} requests)",
        code is None and "tokenizer.json" in files and len(STORE.requests) >= 3,
    )
    for label, loaded in (
        ("V2 no boundary", None),
        ("V3 declared only on data", boundary(data=[endpoint()])),
    ):
        STORE.serve(case.store)
        with Enforced(loaded):
            code, files = verify()
        check(
            f"{label}: artifact_location_denied, no request, nothing written ({code} {STORE.requests})",
            code == "artifact_location_denied" and STORE.requests == [] and files == [],
        )
    # FTF-R003-P5c-F3: the refusal detail carries the layer; a refusal of another kind carries none
    STORE.serve(case.store)
    target = Path(tempfile.mkdtemp(prefix="ftf-r003-p5c-")) / "base"
    detail: Any = None
    with Enforced(None), refusal_layers() as layers:
        try:
            bal.verify_base_artifact(case.artifact, connection=connection(), directory=target)
        except bal.BaseArtifactLoadError as refused:
            detail = (refused.code, refused.reason, refused.layer)
    shutil.rmtree(target.parent, ignore_errors=True)
    check(
        f"V4 the refused error carries the layer beside the unchanged reason ({detail})",
        detail == ("artifact_location_denied", "outside_the_connection_policy", "scheme"),
    )
    check(
        f"V4b ...and the verify refusal log names it ({layers})",
        layers == [("base_artifact_verify_refused layer=scheme", "scheme")],
    )
    check(
        "V5 a refusal that is not a connection-policy refusal names no layer",
        bal.BaseArtifactLoadError("digest_mismatch", "manifest_differs_from_approved_digest").layer
        is None,
    )
    # a caller's explicit policy is never replaced by the derived one: it can only tighten
    STORE.serve(case.store)
    target = Path(tempfile.mkdtemp(prefix="ftf-r003-p5c-")) / "base"
    explicit: str | None = None
    with Enforced(boundary(training=[endpoint()])):
        try:
            bal.verify_base_artifact(
                case.artifact,
                connection=connection(),
                directory=target,
                policy=default_private_s3_resolver_policy(),
            )
        except bal.BaseArtifactLoadError as refused:
            explicit = refused.code
    shutil.rmtree(target.parent, ignore_errors=True)
    check(
        f"V3b an explicit https-only policy with the store declared on training: still refused, "
        f"no request ({explicit} {STORE.requests})",
        explicit == "artifact_location_denied" and STORE.requests == [],
    )


# -- M: `preflight-calibration` and `record-auto-inputs` through the entry point -----------------


@contextlib.contextmanager
def stored(module: Any, **doubles: Any) -> Any:
    """Doubles of the DATABASE calls a worker module makes (the stored experiment, the artifact
    row, the recording writes). The boundary, the policy and the fetch are the product's own."""
    saved = {name: getattr(module, name) for name in doubles}
    for name, value in doubles.items():
        setattr(module, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(module, name, value)


@contextlib.contextmanager
def _session(factory: Any, context: Any) -> Any:
    yield SimpleNamespace(expunge=lambda row: None)


def through_main(
    argv: list[str], env: dict[str, str], host: Any = None
) -> tuple[int, dict[str, Any]]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv, env=env, host=host)
    text = out.getvalue().strip()
    return code, (json.loads(text) if text else {"stderr": err.getvalue()[-300:]})


def other_commands_suite() -> None:
    spec = importlib.util.spec_from_file_location(
        "ftf_r003_p2_for_p5c", ROOT / "tests" / "tasks" / "test_ftf_r003_p2.py"
    )
    assert spec is not None and spec.loader is not None
    t2 = importlib.util.module_from_spec(spec)
    sys.modules["ftf_r003_p2_for_p5c"] = t2
    spec.loader.exec_module(t2)  # helpers only: the scripted (SIMULATED) GPU host
    from workers.training.nvidia_environment_validation import validate_nvidia_environment

    case = fix.build(dtype="bf16")
    root = Path(tempfile.mkdtemp(prefix="ftf-r003-p5c-"))
    connection_flags = [
        "--artifact-bucket",
        fix.fx.CONNECTION.expected_bucket,
        "--tenant-key-prefix",
        fix.fx.CONNECTION.tenant_key_prefix,
        "--work-dir",
        str(root),
    ]
    env = {
        **environ(),
        "SOVRA_TRAINING_WORKER_ID": "worker-1",
        "SOVRA_DATABASE_URL": "postgresql+psycopg://nobody@127.0.0.1:1/none",
    }
    declared = {"training": [endpoint()]}
    undeclared = {"data": [endpoint()]}

    # `record-auto-inputs`
    (root / "train.jsonl").write_text("")
    argv = [
        "record-auto-inputs",
        "--organization-id", live.ORG, "--project-id", live.PROJECT,
        "--artifact-id", str(uuid.uuid4()), "--split-manifest-id", str(uuid.uuid4()),
        "--train-records", str(root / "train.jsonl"), *connection_flags,
    ]  # fmt: skip
    recorded: list[str] = []

    def record(kind: str) -> Any:
        def write(*args: Any, **kwargs: Any) -> Any:
            recorded.append(kind)
            return SimpleNamespace(id=uuid.uuid4())

        return write

    doubles = {
        "tenant_scoped_session_for": _session,
        "get_artifact": lambda session, context, artifact_id: case.artifact,
        "record_model_facts": record("model_facts"),
        "record_token_statistics": record("token_statistics"),
        "session_factory_from_environment": lambda environ: object(),
    }
    with stored(auto_input_recording, **doubles):
        STORE.serve(case.store)
        with ManifestFile(**declared):
            code, result = through_main(argv, env)
        check(
            f"M1 `record-auto-inputs` through main, the store declared on training in a manifest "
            f"file: RECORDED after {len(STORE.requests)} real requests ({code} {result.get('status')})",
            code == cli.EXIT_SUPPORTED
            and result.get("status") == "RECORDED"
            and len(STORE.requests) >= 3
            and recorded == ["model_facts", "token_statistics"],
        )
        recorded.clear()
        STORE.serve(case.store)
        with ManifestFile(**undeclared):
            code, result = through_main(argv, env)
        check(
            f"M2 ...not declared on training: REFUSED artifact_location_denied, not one request, "
            f"nothing recorded ({code} {result} {STORE.requests})",
            code == cli.EXIT_BLOCKED
            and result == {"status": "REFUSED", "code": "artifact_location_denied"}
            and STORE.requests == []
            and recorded == [],
        )
        check(
            "M2 ...and no verified file left in the work directory",
            sorted(p.name for p in root.iterdir()) == ["train.jsonl"],
        )

    # `preflight-calibration`, on a SIMULATED GPU (FTF-0705's scripted host facts; CLAUDE.md
    # "GPU evidence until release"): the environment result is the scripted host's, everything
    # from the artifact fetch on is the product's own.
    host = t2.scripted_gpu_host(root)
    profile = validate_nvidia_environment(t2.gpu_requirements(root), host)
    argv = [
        "preflight-calibration",
        "--organization-id", live.ORG, "--project-id", live.PROJECT,
        "--experiment-id", live.EXPERIMENT, "--device-index", "0",
        "--min-gpu-vram-gb", "24", "--min-free-storage-gb", "1", *connection_flags,
    ]  # fmt: skip
    doubles = {
        "tenant_scoped_session_for": _session,
        "get_training_experiment": lambda session,
        context,
        project_id,
        experiment_id: SimpleNamespace(
            config_json=case.config.doc,
            config_sha256=case.config.config_sha256,
            trainable_artifact_id="artifact",
        ),
        "get_artifact": lambda session, context, artifact_id: case.artifact,
        "validate_nvidia_environment": lambda requirements, access: profile,
        "record_preflight_calibration": record("calibration"),
    }
    with (
        stored(preflight_calibration_recording, **doubles),
        stored(auto_input_recording, session_factory_from_environment=lambda environ: object()),
    ):
        recorded.clear()
        STORE.serve(case.store)
        with ManifestFile(**declared):
            code, result = through_main(argv, env, host)
        check(
            f"M3 `preflight-calibration` through main (SIMULATED GPU), the store declared on "
            f"training: the base artifact is verified over {len(STORE.requests)} real requests and "
            f"the command goes on to the probe ({code} {result.get('code')})",
            len(STORE.requests) >= 3
            and type(profile).__name__ == "SupportedNvidiaProfile"
            and result.get("code") != "artifact_location_denied"
            and str(result.get("code", "")).startswith("calibration_"),
        )
        STORE.serve(case.store)
        with ManifestFile(**undeclared):
            code, result = through_main(argv, env, host)
        check(
            f"M4 ...not declared on training: BLOCKED artifact_location_denied, not one request, "
            f"nothing recorded ({code} {result} {STORE.requests})",
            code == cli.EXIT_BLOCKED
            and (result.get("status"), result.get("code"))
            == ("BLOCKED", "artifact_location_denied")
            and STORE.requests == []
            and recorded == [],
        )
    shutil.rmtree(root, ignore_errors=True)

    # `training-job prepare` with the boundary loaded from a manifest file (C1 installs it)
    case = fix.build()
    STORE.serve(case.store)
    with ManifestFile(**declared):
        code, result = prepare(case, live.Store())
    check(
        f"M5 `training-job prepare` with the boundary loaded from a manifest file: PREPARED "
        f"({code} {result.get('status')})",
        code == cli.EXIT_SUPPORTED
        and result.get("status") == "PREPARED"
        and len(STORE.requests) >= 3,
    )
    # a caller's explicit policy is never replaced on the load path either
    case = fix.build()
    STORE.serve(case.store)
    target = Path(tempfile.mkdtemp(prefix="ftf-r003-p5c-")) / "base"
    explicit: str | None = None
    with Enforced(boundary(training=[endpoint()])):
        try:
            bal.load_base_artifact(
                case.config,
                case.artifact,
                connection=connection(),
                directory=target,
                policy=default_private_s3_resolver_policy(),
            )
        except bal.BaseArtifactLoadError as refused:
            explicit = refused.code
    shutil.rmtree(target.parent, ignore_errors=True)
    check(
        f"M6 load_base_artifact with an explicit https-only policy and the store declared on "
        f"training: still refused, no request ({explicit} {STORE.requests})",
        explicit == "artifact_location_denied" and STORE.requests == [],
    )


def main() -> None:
    logging.disable(logging.CRITICAL)
    policy_suite()
    command_suite()
    verify_suite()
    other_commands_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} worker base-artifact policy from the enforced boundary: all checks passed")


if __name__ == "__main__":
    main()
