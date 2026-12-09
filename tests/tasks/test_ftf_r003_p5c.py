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
    port, another host spelling -> BLOCKED `artifact_location_denied`, no request reached the
    store, no beat, nothing left; a store whose host resolves outside its declared network and a
    store that answers with a redirect to another host are refused (FTF-H006 stays in the path);
  - V (`verify_base_artifact`, the function `preflight-calibration` and `record-auto-inputs`
    call, with no policy): the same routed / refused pair, and both commands pass no policy of
    their own.

The real SeaweedFS fetch (seam removed) is tests/integration/test_ftf_r003_p5b_prepare_run.py
`--object-store seaweedfs`, in the CI job `training-prepare-integration`.
Run: uv run --no-sync python3 tests/tasks/test_ftf_r003_p5c.py
"""

from __future__ import annotations

import inspect
import ipaddress
import logging
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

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


def boundary(**surfaces_in: list[dict[str, Any]]) -> Any:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    return pb.parse_private_boundary(
        {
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
    )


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
            "P12 a tcp declaration (no HTTP read) for the same host and port",
            boundary(training=[endpoint(scheme="tcp")]),
            connection(scheme="tcp"),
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
    for name in ("load_base_artifact", "verify_base_artifact"):
        source = inspect.getsource(getattr(bal, name))
        check(
            f"P15 {name}: with no policy given it fetches under worker_artifact_policy(connection)",
            "active_policy = policy or worker_artifact_policy(connection)" in source
            and "default_private_s3_resolver_policy" not in source,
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
            label: str, loaded: Any, events: list[tuple[str, str]], reason: str, **env: Any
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
            with Enforced(loaded):
                before = len(pb.refusal_events())
                code, result = prepare(case, lease, **env)
                seen = [tuple(e) for e in pb.refusal_events()[before:]]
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
        refused("C4 no boundary at all (the default policy)", None, [], shape)
        refused("C5 a boundary that declares nothing", boundary(), [], shape)
        refused("C6 the store declared only on data", boundary(data=[endpoint()]), [], shape)
        refused(
            "C7 declared on training with another port",
            boundary(training=[endpoint(port=PORT + 1)]),
            [],
            shape,
        )
        refused(
            "C8 declared as `localhost`, the worker configured with 127.0.0.1",
            boundary(training=[endpoint(host="localhost")]),
            [],
            shape,
        )
        refused(
            "C9 declared on training, but its host resolves outside its declared network",
            boundary(training=[endpoint(host="localhost", network="10.255.255.0/24")]),
            [("training", "resolved_outside_boundary")],
            shape,
            host="localhost",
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
            with Enforced(loaded):
                before = len(pb.refusal_events())
                code, result = prepare(case, lease, scheme="https", port=443)
                seen = [tuple(e) for e in pb.refusal_events()[before:]]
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
        with Enforced(boundary(training=[endpoint()])):
            code, result = prepare(case, lease)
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
    for module, name in (
        (preflight_calibration_recording, "run_preflight_calibration"),
        (auto_input_recording, "record_artifact_inputs"),
    ):
        function = getattr(module, name)
        parameters = inspect.signature(function).parameters
        check(
            f"V4 {name} hands verify_base_artifact the caller's policy, which defaults to none",
            parameters["policy"].default is None and "policy=policy" in inspect.getsource(function),
        )
    handlers = (
        inspect.getsource(cli._preflight_calibration)
        + inspect.getsource(cli._record_auto_inputs)
        + inspect.getsource(cli._training_job_prepare)
    )
    check(
        "V5 no worker command passes a connection policy of its own",
        "policy=" not in handlers and "ConnectionPolicy" not in handlers,
    )


def main() -> None:
    logging.disable(logging.CRITICAL)
    policy_suite()
    command_suite()
    verify_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} worker base-artifact policy from the enforced boundary: all checks passed")


if __name__ == "__main__":
    main()
