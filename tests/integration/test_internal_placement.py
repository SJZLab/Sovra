#!/usr/bin/env python3
# ruff: noqa: E501 -- fault tables keep one fault per line
"""
FTF-R008-P1a/P1b -- internal compact placement: the dependency inventory against what compose
deploys, every store's authentication proven on the running stack, and (P1b) the Factory itself --
its migration job, its API and web UI as the only front door, its workers and its own MLflow client.

Static part (no Docker; `--static-only`), each check shown able to fail on a mutated copy:
  S01 infra/internal/dependency-inventory.yaml is valid against its JSON Schema.
  S02 The services infra/internal/compose.yaml runs are exactly the inventory's deployed services:
      a service missing from the inventory, or a deployed entry compose does not run, is RED.
  S03 The inventory is not a seven-container list: every supporting kind Section 79.1 names is
      there (relational store, object store, search, queue, secrets, identity, gateway, CA, DNS,
      time, observability, mirrors, the Factory's processes) and all seven components are owned.
  S04 Seven components are not seven servers: INTERNAL_COMPACT is one host, and no service pins
      a placement of its own.
  S05 A search engine or job queue serves its owning component only.
  S06 Every image is pinned by digest (a tag is refused), built images start from digests, and an
      inventory image equals the image compose runs.
  S07 No credential is in the compose file: every secret comes from the operator's environment,
      and no environment value of a secret-named variable is a literal.
  S08 Private networks only: every network is internal except `edge`, whose only members are the
      inventory's front door (factory-api, factory-web); only they publish a port, exactly their
      own, on ${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}; no service uses the host network.
  S09 No unqualified database sharing: each component's roles and databases are its own in the
      init script, the client-authentication file and the inventory (with the same connection
      limits); every database is REVOKEd from PUBLIC; the authentication file trusts nobody and
      ends in reject. The API's role `sovra_app` is the one migration 0001 creates (without
      privileges); only the inventory's role_creator (factory_migrate) has CREATEROLE, and the
      migration job sets exactly the inventory's connection limit.
  S06 also: the Factory image installs exactly uv.lock (frozen, uv by hash, no GPU extra) and the
      web image exactly pnpm-lock.yaml.
  S10 No development or insecure mode: no auto-setup image, no OpenBao dev mode, OpenSearch keeps
      its security plugin without demo configuration, Redis switches its default user off, MLflow
      runs its authentication app with no default permission, and no LiteLLM service is deployed.
  S12 Every network service states whether its link is TLS; a plaintext link is accepted only in
      INTERNAL_COMPACT, on internal networks with no published port (Control-plane ruling).
  S14 vLLM's API key comes from its secret, an empty one is refused, and it never reaches the
      command line.
  S08/S09/S10 also pin (P1b round 2): exactly two front doors; the API's allowed origin is the web
      front door's declared origin and the web calls the API's declared URL; every Factory runtime
      service connects as sovra_app with only its secret; the Factory's MLflow user is no admin.
  S13 The inventory states whether the Factory can reach MLflow, and that equals what the Factory's
      MLflow client supports (HTTP Basic, the only mode this MLflow accepts).
  S11 No hidden external control plane: each provided dependency names the settings that declare
      it, and the gateway and identity provider settings are ones the Factory code reads.
  S16 (P1-F2) The MLflow gate's pinned policy: the factory routes are exactly the client's calls,
      no denied family (AI Gateway, scorers, GenAI evaluation, ...) is admitted, no route twice;
      MLflow runs as `sovra-gate` with its AI Gateway off and its key passphrase from a secret.
  S17 (P1-F2) The Postgres health check probes over TCP, not the init server's socket.
  S15 (P1-F1) The training worker's SOVRA_TRAINING_WORK_DIR is a directory the Factory image
      creates and gives to the worker's uid (A7).
  S08 also pins (P1-F1): every internal network is gateway-isolated (the host has no address on
      it) and has no IPv6.
  S20 (P2c-MA) the compact profile's declared envelope (CPU, memory and connection ceilings) covers
      exactly the long-running services compose starts on a CPU host, each on its own entry.
      (P3a, MA-A1) every ceiling is recomputed from its committed measured basis (the highest
      value P16 recorded over P2c-MA's CI and local runs): CPU x3 rounded up to 25 (at least 25),
      memory x1.5 rounded up to 64 MiB (at least 64), connections x2 rounded up to 5 (at least
      10); a ceiling that is not that value, or a service with no basis, is RED.
  S21 (P3a) Section 79.1: the container image, Python package, npm package and model mirrors,
      internal DNS, time, the certificate authority and observability each have an entry that
      states provided or deployed, shared or isolated, and what names or runs it
      (tests/integration/inventory_support.py).
  S22 (P3a) Argilla's compact start script: the chart's per-role Redis client bounds (the server
      socket_connect_timeout=5, socket_timeout=5, health_check_interval=10; the worker the connect
      bound and the health check, no socket timeout), and every Argilla process (migration,
      server, worker) started under the log-redacting supervisor, which run against a stand-in
      child keeps every form of the password out of stdout and stderr, split or unterminated,
      forwards SIGTERM and SIGINT and keeps the child's exit status
      (tests/integration/argilla_log_redaction.py). (P3b, P3a-A2) As PID 1 of a PID namespace, an
      orphan that ignores SIGTERM is SIGKILLed about 10 s later (600 s is RED).
  S23 (P3b) the operator's OpenBao snapshot script (infra/internal/openbao/snapshot.sh, the
      chart's copy identical): `restore` never passes -force; `rebuild` is the only -force path,
      refused before it for a sidecar cluster id that is not the operator-named one and for a
      target with any non-default mount, auth method, policy, stored secret or raft history, and
      checked after (sealed, then unsealed by the original key into the sidecar's cluster id);
      a snapshot that is not the newest for its cluster is refused unless --restore-older names its
      exact recorded index (logged); snapshots and sidecars are 0600 in a 0700 directory, their
      bytes only streamed into OpenBao, never printed; tokens and keys only on stdin; no ci.yml
      upload-artifact path can match a snapshot, and compose neither mounts nor ships the script
      or a snapshot directory (tests/integration/openbao_snapshot.py).

Live part (Docker): `docker compose build` and `up --wait` on the real images, then from a
separate container on each private network, every store refuses a client with no credential and
one with a wrong credential, and each component's identity is held to its own scope:
  P01 Postgres: own database yes; another component's database, a wrong or missing password, and
      the superuser over TCP refused; a role's connection limit enforced (factory_migrate, idle once
      the migration job exits, so its count is exact); sovra_app has no privilege, owns no table, is
      FORCE-RLS bound, limited to 40 and confined to its database; the migration owner cannot mint a
      superuser or BYPASSRLS role or alter another component's role.
  P02 SeaweedFS: unsigned and wrong-secret requests refused; each identity only its own buckets.
  P03 OpenBao: starts sealed and uninitialized; once unsealed, no token and a wrong token refused.
  P04 MLflow (P1-F2 gate): every route the image serves equals the pinned policy and is called as
      no one (401), sovra-factory (only its own routes pass) and the admin (the denied families
      403); an attacker-owned model version pointing into another experiment's artifacts, a
      foreign artifact_location and the AI Gateway's secret store are refused.
      No credential, a wrong password and a Bearer token refused; the admin answered; the
      Factory's own client (client_from_binding, HTTP Basic, sovra-factory) creates and finds its
      experiment, and is refused, without echo, with a wrong password or the password as Bearer;
      sovra-factory is no admin (the admin's experiment, user creation and promotion: 403); every
      artifact route the pinned MLflow serves (enumerated from the image) refuses sovra-factory on
      another experiment's run, registered model, logged model and trace (403, no bytes) and no
      credential (401), the admin reads each target (200), sovra-factory reads its own (200).
  P05 Redis: no credential and a wrong password refused; the Argilla user cannot run admin commands.
  P06 OpenSearch: no credential, a wrong password and plain HTTP refused; the Argilla user only on
      its own `rg.*` indices and not on the security API.
  P07 Argilla: no key and a wrong key refused; the owner key answered.
  P08 Temporal: no client certificate, plaintext and a certificate from another CA refused; the
      Factory's client certificate answered.
  P09 Only the two declared front doors publish: factory-api 8080 and factory-web 3000 on the host
      loopback; no store port answers on the host's loopback or its own address.
      (P1-F1) Every running container's listening ports (read in its own network namespace) are
      exactly the inventory's `listens`, and the host reaches none of them on any container
      address but a front door's own port on `edge`; data, control, review and secrets are
      internal, gateway-isolated and IPv6-free; a control pair of throwaway networks shows the
      same probe reaching a listener on a plain internal network and not on an isolated one.
  P10 The front door answers from the host: the web UI at /, the API's routes, and a tenant route
      without a session refused (401); the running API's own credentials open the database as
      sovra_app (no privilege, RLS-bound); CORS is granted to the web origin only; "/" links
      sign-in to the API's configured URL, which sends the browser on to the identity provider.
  P11 The workers run from the Factory image: the training worker's work directory exists and is
      its own to write (A7); the training worker reaches its object store and is
      BLOCKED without an NVIDIA GPU (exit 3); the evaluation worker reads through Postgres as
      sovra_app and an unknown suite is not_found (exit 3).
  P16 (P2c-MA) every enveloped service's CPU, memory and established connections, at idle and under
      the API smoke load (P10's front-door calls from 8 clients for 30 s), written raw to
      reports/placement-measure.json (CI uploads it); RED when any value exceeds the declared
      envelope, and shown RED on the live measurements by a ceiling just below one of them.
  P17 (P3a) Argilla's server started with Redis stopped (a one-off container of the placement's own
      service): it stops, Argilla's Redis error carries the marker where the password was, and no
      form of the Redis password is in its output; the same start with the supervisor removed
      prints it (RED). Redis and the stack are brought back afterwards.
  P18 (P3b) the operator's OpenBao snapshot script through `docker compose exec -T openbao`: a kv
      secret A, save, secret B; OpenBao stopped and its data volume deleted; `rebuild` (the only
      -force path) onto the uninitialised node, unsealed with the original key on stdin: A reads
      back, B does not, the cluster id is the sidecar's. `restore` (no -force) rolls back; a stale
      snapshot and a wrong --restore-older index are refused, typed; the exact index restores and
      is logged; a world-readable snapshot is refused; a snapshot from a throwaway OpenBao (the
      same image) is refused by OpenBao with HTTP 400 ("could not verify hash file, possibly the
      snapshot is using a different set of unseal keys; ...") as the typed OTHER_CLUSTER; rebuild
      refuses another cluster's id and a non-fresh target before -force; nothing printed. Each
      script fault (-force in restore, freshness, cluster-id, stale and --restore-older checks
      removed, a world-readable snapshot saved or accepted) is RED against throwaway containers.
  vLLM (profile `gpu`) is not started on a CPU host: its live probe is owed on real hardware
  (docs/certifications/gpu-owed.md).

Run: python3 tests/integration/test_internal_placement.py [--static-only]
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

# The sibling module resolves from this file's own directory, whether this file runs as a
# script or is loaded by path from another proof (tests/tasks/test_ftf_r008_p2c_s.py).
sys.path.insert(0, str(Path(__file__).resolve().parent))
import boundary_evidence_probe  # noqa: E402
import jsonschema
import openbao_snapshot  # noqa: E402
import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
INTERNAL = ROOT / "infra/internal"
COMPOSE = INTERNAL / "compose.yaml"
INVENTORY = INTERNAL / "dependency-inventory.yaml"
SCHEMA = INTERNAL / "dependency-inventory.schema.json"
INIT_DB = INTERNAL / "postgres/init-databases.sh"
PG_HBA = INTERNAL / "postgres/pg_hba.conf"
SOURCES = {
    "compose": COMPOSE,
    "inventory": INVENTORY,
    "init": INIT_DB,
    "hba": PG_HBA,
    "redis": INTERNAL / "redis/start.sh",
    "seaweedfs": INTERNAL / "seaweedfs/start.sh",
    "opensearch": INTERNAL / "opensearch/start.sh",
    "mlflow": INTERNAL / "mlflow/entrypoint.sh",
    "openbao": INTERNAL / "openbao/config.hcl",
    "temporal": INTERNAL / "temporal/start.sh",
    "mlflow_client": ROOT / "packages/integrations/mlflow/client.py",
    "migration0001": ROOT / "apps/api/alembic/versions/0001_org_workspace_schema.py",
    "migration0069": ROOT / "apps/api/alembic/versions/0069_worker_roles.py",
    "factory_migrate": INTERNAL / "factory/migrate.py",
    "factory_api": INTERNAL / "factory/api.sh",
    "factory_worker": INTERNAL / "factory/worker.sh",
    "factory_sweeper": INTERNAL / "factory/sweeper.sh",
    "factory_upload_sweeper": INTERNAL / "factory/upload_sweeper.sh",
    "factory_upload_bucket": INTERNAL / "factory/upload_bucket.py",
    "boundary": INTERNAL / "boundary.json",
    "upload_identities": INTERNAL / "seaweedfs/upload-s3-identity.json",
    "vllm": INTERNAL / "vllm/start.sh",
    "route_policy": INTERNAL / "mlflow/gate/route-policy.json",
    "gate_entry_points": INTERNAL / "mlflow/gate/sovra_mlflow_gate-1.0.dist-info/entry_points.txt",
    # FTF-R008-P3b (S23): no upload-artifact path can match an OpenBao snapshot.
    "ci": ROOT / ".github/workflows/ci.yml",
}
# FTF-R008-P1-F2: route families the gate denies to every identity (the AI Gateway and its proxy,
# scorers, GenAI evaluation, prompt optimisation, the assistant, MCP and skill registries, jobs,
# webhooks, the demo, OTLP ingest and the unimplemented trace views).
GATE_DENY_FAMILIES = re.compile(
    r"/gateway|/skills|/mcp-servers|/scorers?(/|$)|/genai|/prompt-optimization|/assistant|/jobs"
    r"|/webhooks|/demo|/ui-telemetry|^/v1/traces|/unified-traces|/get-online-trace-details"
    r"|/issues/invoke|/issues/schedule"
)


def client_routes(client: str) -> set[tuple[str, str]]:
    """(method, route) for every `self._call(METHOD, PATH, ...)` in the Factory's MLflow client."""
    base = re.search(r'^_API = "([^"]+)"', client, re.M)
    calls = re.findall(r'self\._call\(\s*"([A-Z]+)",\s*"(/[^"]+)"', client)
    return {(m, (base.group(1) if base else "") + p) for m, p in calls}


DOCKERFILES = sorted(INTERNAL.glob("*/Dockerfile"))
CODE_DIRS = ("apps/api/app", "packages", "workers")
COMPONENTS = {"axolotl", "inspect_ai", "mlflow", "vllm", "temporal", "litellm", "argilla"}
REQUIRED_KINDS = {
    "relational_store",
    "object_store",
    "search_engine",
    "job_queue",
    "secret_store",
    "identity_provider",
    "model_gateway",
    "certificate_authority",
    "dns",
    "time",
    "observability",
    "mirror",
    "factory_process",
}
DIGEST = re.compile(r"^[a-z0-9./_-]+@sha256:[0-9a-f]{64}$")
SECRET_NAME = re.compile(r"PASS|SECRET|TOKEN|API_KEY|ACCESS_KEY|PRIVATE|CREDENTIAL", re.I)
# Settings whose name matches SECRET_NAME but whose value is a reference or a URL, never a secret
# (configuration_system.py refuses a raw credential in a *_SECRET_REF); still only from the
# operator's environment (`${...}`), never a literal.
NOT_A_SECRET = re.compile(r"_SECRET_REF$|^SOVRA_OIDC_TOKEN_ENDPOINT$")
# FTF-H027-P3b: where every Factory product service reads the boundary manifest.
BOUNDARY_MANIFEST_PATH = "/etc/sovra/boundary.json"
# The committed manifest, and the address at which the test's operator copy declares the
# organization's identity provider and LiteLLM gateway (FTF-H027-P3b). Nothing listens there and
# nothing in this test calls it: the API's start check only classifies the configured URLs
# against the manifest (no name resolution, no connection). The routed calls this test proves are
# to the placement's own components (MLflow on `registry`, the object store on `training`).
BOUNDARY_MANIFEST = ROOT / "infra" / "internal" / "boundary.json"
OPERATOR_SERVICES_ADDRESS = "10.231.1.250"
# The typed start-up refusals' own messages (uvicorn logs the message of a failed app factory).
IDP_REFUSAL_TEXT = "identity provider host is not permitted by the private boundary"
GATEWAY_REFUSAL_TEXT = "the LiteLLM gateway host is not permitted by the private boundary"
BROWSER_REFUSAL_TEXT = "the browser origin is not permitted by the private boundary"
# FTF-H027-P3c-2: what this placement's own resolver gives for an undeclared public name, as the
# collector observes it (`no_answer`: forwarding closed, the check passes; `answered`: open, the
# check fails and the zero-egress probe reads failed). Pinned as observed, never softened.
# Observed in CI on this placement (PR #1345): the embedded resolver forwarded the name. Since
# FTF-H027-P3c-3a every Factory service (factory-api included, so this one-off container too) sets
# `dns: ["127.0.0.1"]`: the name gets no answer and the check passes.
EVIDENCE_DNS_FORWARDING = "no_answer"
# FTF-H027-P3c-3b (Control-plane ruling, option A): no destination is pinned unreached here. The
# committed manifest declared OpenBao on `secrets` while no Factory process was wired to it (the
# collector recorded `unreachable:name_not_resolved`, PR #1345); the manifest now declares nothing
# on `secrets`, so the manifest equals the wiring and `secrets_routed` reads none_declared. The API
# does not join the `secrets` network (OpenBao's init stays reachable from OpenBao alone, FTF-0803
# D198).
# The collector runs with the trust the API process runs with. The API's start script
# (infra/internal/factory/api.sh) adds the upload store's CA to the system bundle and exports it
# as SSL_CERT_FILE; a one-off container started with another entrypoint skips that script, so the
# same bundle is built here before the collector starts ($1 is the script).
EVIDENCE_WITH_API_TRUST = (
    'cat "$(python -c "import ssl; print(ssl.get_default_verify_paths().openssl_cafile)")" '
    '"$SOVRA_UPLOAD_CA_FILE" > /tmp/sovra-ca-bundle.crt && '
    'SSL_CERT_FILE=/tmp/sovra-ca-bundle.crt exec python -c "$1"'
)
EVIDENCE_UNREACHED: dict[str, dict[str, str]] = {}
UPLOAD_REFUSAL_TEXT = "the upload endpoint is not permitted by the private boundary"
# FTF-R008-P2c-U: the front doors and each one's publishing network (its only members).
FRONT_DOORS = ("factory-api", "factory-web", "seaweedfs-upload")
PUBLISHING_NETWORKS = {
    "edge": frozenset({"factory-api", "factory-web"}),
    "upload-edge": frozenset({"seaweedfs-upload"}),
}
UPLOAD_EDGE = {"driver_opts": {"com.docker.network.bridge.enable_ip_masquerade": "false"}}
UPLOAD_ORIGIN = "https://seaweedfs-upload:8333"
UPLOAD_BUCKET = "sovra-uploads"
UPLOAD_SUBNET = "10.231.5.0/24"
UPLOAD_API_SECRETS = frozenset({"sovra_s3_upload_api_access_key", "sovra_s3_upload_api_secret_key"})
UPLOAD_READER_SECRETS = frozenset(
    {"sovra_s3_upload_reader_access_key", "sovra_s3_upload_reader_secret_key"}
)
# FTF-R008-P3c: the upload sweeper's own identity (read, list and write on sovra-uploads only:
# SeaweedFS lists multipart uploads only for Read and aborts them for Write).
UPLOAD_SWEEPER_SECRETS = frozenset(
    {"sovra_s3_upload_sweeper_access_key", "sovra_s3_upload_sweeper_secret_key"}
)
UPLOAD_SECRETS = UPLOAD_API_SECRETS | UPLOAD_READER_SECRETS | UPLOAD_SWEEPER_SECRETS
# FTF-R008-P3c: the restricted database role of each Factory process other than the API (migration
# 0069; packages/security/worker_role_grants.py declares every grant each holds).
WORKER_ROLE = "sovra_worker"
UPLOAD_SWEEPER_ROLE = "sovra_upload_sweeper"
FACTORY_DB_ROLES = {
    "training-worker": WORKER_ROLE,
    "evaluation-worker": WORKER_ROLE,
    "orphan-sweeper": WORKER_ROLE,
    "upload-sweeper": UPLOAD_SWEEPER_ROLE,
}

Texts = dict[str, str]


def read_sources() -> Texts:
    texts = {k: p.read_text(encoding="utf-8") for k, p in SOURCES.items()}
    # FTF-R008-P2a2b-F1: every start script of the placement (the chart's own are R13's).
    for path in sorted(INTERNAL.rglob("*.sh")):
        if "helm" not in path.relative_to(INTERNAL).parts:
            texts[f"script:{path.relative_to(INTERNAL)}"] = path.read_text(encoding="utf-8")
    for path in DOCKERFILES:
        texts[f"dockerfile:{path.parent.name}"] = path.read_text(encoding="utf-8")
    return texts


# -- static checks -------------------------------------------------------------------------------


def init_roles(init: str) -> dict[str, int]:
    return {
        m.group(1): int(m.group(3)) for m in re.finditer(r"^role (\w+) (\w+) (\d+)$", init, re.M)
    }


def init_role_creators(init: str) -> set[str]:
    return set(re.findall(r"^may_create_roles (\w+)$", init, re.M))


def build_dir(build: Any) -> str:
    """The infra/internal/<dir> holding a service's Dockerfile: the build context's own name, or,
    for a build from the repository root, the directory of its `dockerfile`."""
    if isinstance(build, str):
        return Path(build).name
    build = build or {}
    if build.get("dockerfile"):
        return Path(str(build["dockerfile"])).parent.name
    return Path(str(build.get("context", ""))).name


def init_databases(init: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for m in re.finditer(r"^database (\w+) (\w+)(?: (\w+))?$", init, re.M):
        out[m.group(1)] = {m.group(2), *(m.group(3) and [m.group(3)] or [])}
    return out


def hba_rules(hba: str) -> list[list[str]]:
    return [line.split() for line in hba.splitlines() if line.strip() and not line.startswith("#")]


def code_reads(setting: str) -> bool:
    needle = f'"{setting}"'
    for d in CODE_DIRS:
        for p in (ROOT / d).rglob("*.py"):
            if "/tests/" in p.as_posix():
                continue
            if needle in p.read_text(encoding="utf-8", errors="replace"):
                return True
    return False


def check_static(t: Texts) -> list[str]:
    errors: list[str] = []

    def check(tag: str, ok: object, detail: str) -> None:
        if not ok:
            errors.append(f"{tag}: {detail}")

    # S18 (FTF-R008-P2a2b-F1): no start script passes a secret on a command line
    # (tests/integration/script_argv.py: a secret is read only as an assignment's whole value, and
    # no --pw, --password, --api-key, hash.sh -p, -v pw= or sys.argv).
    from script_argv import argv_secret_findings

    scripts = [k for k in t if k.startswith("script:")]
    check("S18", len(scripts) >= 10, f"only {len(scripts)} start scripts read")
    for key in scripts:
        for finding in argv_secret_findings(key, t[key]):
            check("S18", False, finding)

    try:
        compose = yaml.safe_load(t["compose"])
        inv = yaml.safe_load(t["inventory"])
    except yaml.YAMLError as exc:
        return [f"S00: YAML does not parse ({type(exc).__name__})"]
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    problems = [e.message for e in jsonschema.Draft202012Validator(schema).iter_errors(inv)]
    check("S01", not problems, f"inventory invalid: {problems[:2]}")
    if problems:
        return errors
    services: dict[str, Any] = compose.get("services") or {}
    entries: list[dict[str, Any]] = inv["entries"]
    deployed = [e for e in entries if e["provision"] == "deployed"]

    # S02
    inventoried = [s for e in deployed for s in e["compose_services"]]
    check("S02", len(inventoried) == len(set(inventoried)), "a service is inventoried twice")
    check(
        "S02",
        not set(services) - set(inventoried),
        f"compose runs services the inventory does not list: {sorted(set(services) - set(inventoried))}",
    )
    check(
        "S02",
        not set(inventoried) - set(services),
        f"deployed entries compose does not run: {sorted(set(inventoried) - set(services))}",
    )

    # S03
    kinds = {e["kind"] for e in entries}
    check(
        "S03",
        REQUIRED_KINDS <= kinds,
        f"supporting kinds missing: {sorted(REQUIRED_KINDS - kinds)}",
    )
    owned = {
        e["owner"]
        for e in entries
        if e["kind"] in ("component_service", "component_package", "model_gateway")
    }
    check("S03", COMPONENTS <= owned, f"components missing: {sorted(COMPONENTS - owned)}")
    processes = {e["id"] for e in entries if e["kind"] == "factory_process"}
    check(
        "S03",
        {"factory-api", "factory-web", "training-worker", "evaluation-worker", "orphan-sweeper"}
        <= processes,
        "a Factory process is missing",
    )
    check(
        "S03",
        len(entries) > len(COMPONENTS),
        "the inventory is no larger than the seven components",
    )

    # S04
    if inv["placement_profile"] == "INTERNAL_COMPACT":
        check(
            "S04",
            inv["host_count"] == 1,
            "INTERNAL_COMPACT is one host, not one server per component",
        )
    for name, svc in services.items():
        placed = (svc.get("deploy") or {}).get("placement")
        check("S04", not placed, f"{name} pins a placement")

    # S05
    for e in entries:
        if e["kind"] in ("search_engine", "job_queue"):
            check(
                "S05", e["owner"] in COMPONENTS, f"{e['id']} must serve its owning component only"
            )

    # S06
    dockerfiles = {k.split(":", 1)[1]: v for k, v in t.items() if k.startswith("dockerfile:")}
    for name, svc in services.items():
        build = svc.get("build")
        if build is not None:
            df = dockerfiles.get(build_dir(build))
            check("S06", df is not None, f"{name}: no Dockerfile for its build context")
            if df is not None:
                bases = re.findall(r"^FROM\s+(\S+)", df, re.M)
                check(
                    "S06",
                    bases and all(DIGEST.match(b) for b in bases),
                    f"{name}: a base image is not pinned by digest",
                )
            check(
                "S06",
                "image" not in svc,
                f"{name}: a built service must not also name a tagged image",
            )
        else:
            check(
                "S06",
                isinstance(svc.get("image"), str) and DIGEST.match(svc["image"]),
                f"{name}: image not pinned by digest",
            )
    # FTF-R008-P1b: the Factory's images install exactly their committed lockfiles; the CPU image
    # never pulls the GPU training extra (torch, CUDA).
    factory_df = dockerfiles.get("factory", "")
    check(
        "S06",
        "&& uv sync --frozen --no-dev --all-packages --no-cache" in factory_df
        and "--extra" not in factory_df
        and "--require-hashes" in factory_df,
        "the Factory image does not install exactly uv.lock (frozen, hash-pinned uv, no extra)",
    )
    check(
        "S06",
        "&& pnpm install --frozen-lockfile --filter @sovra/web" in dockerfiles.get("web", ""),
        "the web image does not install exactly pnpm-lock.yaml",
    )
    for e in deployed:
        for s in e["compose_services"]:
            svc = services.get(s) or {}
            if e["image"].startswith("build:"):
                check(
                    "S06",
                    svc.get("build") is not None
                    and e["image"] == f"build:infra/internal/{build_dir(svc.get('build'))}",
                    f"{e['id']}: inventory build path differs from compose",
                )
            else:
                check(
                    "S06",
                    svc.get("image") == e["image"],
                    f"{e['id']}: inventory image differs from compose",
                )

    # S07
    for name, spec in (compose.get("secrets") or {}).items():
        check(
            "S07",
            set(spec) == {"environment"},
            f"secret {name} must come from the operator's environment only",
        )
    for name, svc in services.items():
        env = svc.get("environment") or {}
        items = env.items() if isinstance(env, dict) else (x.split("=", 1) + [""] for x in env)
        for key, value in items:
            if key == "SOVRA_PRIVATE_BOUNDARY":
                # FTF-H027-P3b: the mounted manifest's path, not a credential
                check(
                    "S07",
                    value == BOUNDARY_MANIFEST_PATH,
                    f"{name}: SOVRA_PRIVATE_BOUNDARY names the mounted manifest",
                )
            elif NOT_A_SECRET.search(str(key)):
                check(
                    "S07",
                    re.fullmatch(r"\$\{" + re.escape(str(key)) + r"(:\?[^}]*)?\}", str(value)),
                    f"{name}: {key} must come from the operator's environment",
                )
            elif SECRET_NAME.search(str(key)) and not str(key).endswith("_FILE"):
                check("S07", False, f"{name}: {key} is set in the compose file")
            if isinstance(value, str) and re.search(r"://[^/\s:@]+:[^@\s/]+@", value):
                check("S07", False, f"{name}: {key} embeds a credential in a URL")

    # S08: the front door (inventory `front_door`) is the only thing that publishes a port -- its own
    # container port, on the operator-chosen host address -- and the only member of `edge`, the one
    # network that is not internal (Docker publishes only from a non-internal network).
    doors = {e["id"]: e for e in deployed if e.get("front_door")}
    check(
        "S08",
        set(doors) == set(FRONT_DOORS),
        f"the declared front doors are {sorted(doors)}, not exactly {sorted(FRONT_DOORS)}",
    )
    front = {s: e["front_door"] for e in doors.values() for s in e["compose_services"]}
    for name, net in (compose.get("networks") or {}).items():
        check(
            "S08",
            (net or {}).get("internal") is True or name in PUBLISHING_NETWORKS,
            f"network {name} is not internal",
        )
    check(
        "S08",
        not (compose.get("networks") or {}).get("edge"),
        "the edge network sets options (it must be a plain bridge)",
    )
    # FTF-R008-P2c-U: the upload store's publishing network masquerades nothing (no egress) and
    # sets nothing else.
    check(
        "S08",
        (compose.get("networks") or {}).get("upload-edge") == UPLOAD_EDGE,
        f"the upload-edge network is not exactly {UPLOAD_EDGE} (the upload store would have egress)",
    )
    # FTF-R008-P1-F1: `internal` still gives the host an address on the bridge; every internal
    # network is also gateway-isolated (no host address) and has no IPv6.
    for name, net in (compose.get("networks") or {}).items():
        if name in PUBLISHING_NETWORKS:
            continue
        check(
            "S08",
            (net or {}).get("driver_opts")
            == {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}
            and not (net or {}).get("enable_ipv6"),
            f"network {name} is not gateway-isolated without IPv6 (the host could reach its members)",
        )
    for name, svc in services.items():
        for net, members in PUBLISHING_NETWORKS.items():
            check(
                "S08",
                (net in (svc.get("networks") or [])) == (name in members and name in front),
                f"{name}: {net} membership differs from the front door",
            )
        door = front.get(name)
        want = (
            [f"${{{door['bind_setting']}:-{door['bind_default']}}}:{door['port']}:{door['port']}"]
            if door
            else []
        )
        check("S08", (svc.get("ports") or []) == want, f"{name} publishes a port other than {want}")
        check("S08", not svc.get("expose"), f"{name} declares expose")
        check(
            "S08",
            svc.get("network_mode") in (None, "none"),
            f"{name} uses network_mode {svc.get('network_mode')}",
        )

    # S08 (ruling (A), condition 2): each front door's browser URL is one declared setting; the
    # API's only allowed origin is the web front door's, and the web UI calls the API's.
    for e in doors.values():
        fd = e["front_door"]
        source = fd.get("allowed_origin_from")
        if source:
            origin = (doors.get(source) or {}).get("front_door", {}).get("public_url_setting")
            for s in e["compose_services"]:
                value = str(
                    ((services.get(s) or {}).get("environment") or {}).get(
                        "SOVRA_OIDC_ALLOWED_ORIGIN"
                    )
                )
                check(
                    "S08",
                    origin and re.fullmatch(r"\$\{" + re.escape(origin) + r"(:\?[^}]*)?\}", value),
                    f"{e['id']}: the allowed origin is not exactly the {source} front door's origin",
                )
    web_build = (services.get("factory-web") or {}).get("build") or {}
    api_url = (doors.get("factory-api") or {}).get("front_door", {}).get("public_url_setting", "")
    check(
        "S08",
        isinstance(web_build, dict)
        and re.fullmatch(
            r"\$\{" + re.escape(api_url) + r"(:\?[^}]*)?\}",
            str((web_build.get("args") or {}).get("NEXT_PUBLIC_API_BASE_URL")),
        ),
        "factory-web does not call the API at the API front door's declared URL",
    )

    # S09
    roles = init_roles(t["init"])
    dbs = init_databases(t["init"])
    rules = hba_rules(t["hba"])
    check("S09", all(r[-1] != "trust" for r in rules), "pg_hba trusts a client")
    check(
        "S09",
        bool(rules)
        and rules[-2:]
        == [["host", "all", "all", "all", "reject"], ["local", "all", "all", "reject"]],
        "pg_hba does not end in reject",
    )
    host_rules = [(r[1], r[2]) for r in rules if r[0] == "host" and r[-1] == "scram-sha-256"]
    check(
        "S09",
        all(r[-1] in ("scram-sha-256", "reject", "peer") for r in rules),
        "pg_hba uses a method other than scram-sha-256, peer or reject",
    )
    check(
        "S09",
        [r for r in rules if r[0] == "local" and r[-1] == "peer"]
        == [["local", "all", "postgres", "peer"]],
        "only the superuser may use the local socket",
    )
    check(
        "S09",
        'REVOKE ALL ON DATABASE :"db" FROM PUBLIC;' in t["init"],
        "databases are not REVOKEd from PUBLIC",
    )
    check(
        "S09",
        all(
            f" {flag}" in t["init"]
            for flag in ("NOSUPERUSER", "NOCREATEDB", "NOCREATEROLE", "NOINHERIT", "NOBYPASSRLS")
        ),
        "a role attribute is missing",
    )
    seen_roles: set[str] = set()
    seen_dbs: set[str] = set()
    creators: set[str] = set()
    for e in entries:
        db = e.get("database")
        if not db:
            continue
        own_roles, own_dbs = set(db["roles"]), set(db["databases"])
        check("S09", not own_roles & seen_roles, f"{e['id']} shares a role with another entry")
        check("S09", not own_dbs & seen_dbs, f"{e['id']} shares a database with another entry")
        seen_roles |= own_roles
        seen_dbs |= own_dbs
        for role, limit in db["roles"].items():
            check(
                "S09",
                roles.get(role) == limit,
                f"{e['id']}: role {role} limit {limit} differs from the init script ({roles.get(role)})",
            )
        for d in own_dbs:
            check(
                "S09",
                dbs.get(d, set()) <= own_roles and d in dbs,
                f"{e['id']}: database {d} is not owned by its own roles in the init script",
            )
            allowed = {u for (dd, u) in host_rules if dd == d}
            check(
                "S09",
                allowed and allowed <= own_roles | set(db.get("migration_roles") or {}),
                f"{e['id']}: pg_hba lets {sorted(allowed - own_roles)} into {d}",
            )
        # A role the component's migration creates: named exactly as the migration names it,
        # created by the entry's own role_creator (the only CREATEROLE role), and given exactly its
        # connection limit by the migration job.
        for role, limit in (db.get("migration_roles") or {}).items():
            check("S09", role not in seen_roles, f"{e['id']}: {role} is also an init role")
            if role in (WORKER_ROLE, UPLOAD_SWEEPER_ROLE):
                # FTF-R008-P3c: migration 0069 creates each with every attribute pinned and no
                # password; the migration job grants CONNECT and sets limit and password.
                check(
                    "S09",
                    f"CREATE ROLE {role} WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB "
                    in t["migration0069"].replace('"\n        "', "")
                    and "NOCREATEROLE NOREPLICATION NOINHERIT" in t["migration0069"],
                    f"{e['id']}: migration 0069 does not create {role} without privileges",
                )
                check(
                    "S09",
                    f'("{role}", "sovra_db_{role}", {limit}),' in t["factory_migrate"],
                    f"{e['id']}: the migration job does not set {role}'s limit {limit}",
                )
            else:
                check(
                    "S09",
                    f'APP_ROLE_NAME = "{role}"' in t["migration0001"]
                    and "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE" in t["migration0001"],
                    f"{e['id']}: migration 0001 does not create {role} without privileges",
                )
                check(
                    "S09",
                    f'APP_ROLE = "{role}"' in t["factory_migrate"]
                    and f"APP_ROLE_CONNECTION_LIMIT = {limit}\n" in t["factory_migrate"]
                    and "CONNECTION LIMIT" in t["factory_migrate"],
                    f"{e['id']}: the migration job does not set {role}'s limit {limit}",
                )
            seen_roles.add(role)
        creator = db.get("role_creator")
        if creator:
            check(
                "S09",
                creator in own_roles,
                f"{e['id']}: role_creator {creator} is not its own role",
            )
            creators.add(creator)
    check(
        "S09",
        init_role_creators(t["init"]) == creators,
        f"CREATEROLE in the init script differs from the inventory's role_creator: {sorted(init_role_creators(t['init']) ^ creators)}",
    )
    migration_made = {
        r for e in entries for r in ((e.get("database") or {}).get("migration_roles") or {})
    }
    check(
        "S09",
        set(roles) == seen_roles - migration_made,
        f"roles in the init script without an inventory owner: {sorted(set(roles) ^ seen_roles)}",
    )
    check(
        "S09",
        set(dbs) == seen_dbs,
        f"databases in the init script without an inventory owner: {sorted(set(dbs) ^ seen_dbs)}",
    )
    check(
        "S09", {d for (d, _u) in host_rules} <= seen_dbs, "pg_hba admits a database no entry owns"
    )

    # S10
    images = " ".join(str((s or {}).get("image", "")) for s in services.values())
    check(
        "S10",
        "auto-setup" not in images and "autosetup" not in t["compose"],
        "the development-only Temporal auto-setup is used",
    )
    check(
        "S10",
        not re.search(r"(^|\s|\")-dev(\s|\"|$)|dev_root|-dev-", t["compose"] + t["openbao"]),
        "OpenBao dev mode",
    )
    os_env = (services.get("opensearch") or {}).get("environment") or {}
    check(
        "S10",
        "DISABLE_SECURITY_PLUGIN" not in json.dumps(os_env)
        and str(os_env.get("DISABLE_INSTALL_DEMO_CONFIG")) == "true",
        "OpenSearch security disabled or demo configuration installed",
    )
    check(
        "S10",
        "plugins.security.ssl.http.enabled: true" in t["opensearch"]
        and "anonymous_auth_enabled: false" in t["opensearch"],
        "OpenSearch HTTP TLS or anonymous access",
    )
    check("S10", "user default off" in t["redis"], "Redis default user is on")
    # FTF-R008-P2c-U: every `weed server` the script can run (the upload store's included).
    weeds = re.findall(r"weed server (.*)$", t["seaweedfs"], re.M)
    check(
        "S10",
        len(weeds) == 2
        and all(w.startswith("-dir=/data -ip=127.0.0.1 -ip.bind=127.0.0.1 ") for w in weeds)
        and t["seaweedfs"].count("-s3.ip.bind=0.0.0.0") == 2,
        "SeaweedFS master, volume or filer listens beyond loopback",
    )
    check(
        "S10",
        "for part in master volume filer s3 client" in t["seaweedfs"]
        and 'allowed_commonNames = "sovra-seaweedfs-%s"' in t["seaweedfs"]
        and '"$part" "$cert" "$pkey" "$owner"' in t["seaweedfs"]
        and "cd /tmp" in t["seaweedfs"],
        "SeaweedFS gRPC does not require the deployment's client certificate",
    )
    owners = sorted(
        (svc.get("command") or [""])[0]
        for n, svc in services.items()
        if n.startswith("seaweedfs") and svc.get("command")
    )
    check(
        "S10",
        owners == sorted(set(owners)) and set(owners) == {"mlflow", "factory", "upload"},
        f"each storage owner needs its own SeaweedFS instance: {owners}",
    )
    acl = re.findall(r"^user argilla .*$", t["redis"], re.M)
    check(
        "S10",
        acl
        == [
            "user argilla on >${pw} ~* &* +@all -@admin -@dangerous +client|list +client|setname +client|getname +client|id +info"
        ],
        f"Redis argilla ACL is not exactly the reviewed one: {acl}",
    )
    role = re.search(r"^sovra_argilla:\n(.*?)^YML$", t["opensearch"], re.M | re.S)
    check(
        "S10",
        role is not None
        and role.group(1)
        == '  reserved: true\n  cluster_permissions: [cluster_monitor, cluster_composite_ops, "indices:data/read/scroll*"]\n  index_permissions:\n    - index_patterns: ["rg.*"]\n      allowed_actions: [indices_all]\n',
        "OpenSearch sovra_argilla role is not exactly the reviewed one",
    )
    check(
        "S10",
        re.search(r"^\t--app-name sovra-gate \\$", t["mlflow"], re.M) is not None
        and "--app-name basic-auth" not in t["mlflow"]
        and "default_permission = NO_PERMISSIONS" in t["mlflow"],
        "MLflow is not served through the gate (sovra-gate) with authentication on",
    )
    check(
        "S10",
        "MLFLOW_ENABLE_AI_GATEWAY=false" in t["mlflow"]
        and "MLFLOW_CRYPTO_KEK_PASSPHRASE=$(secret sovra_mlflow_kek_passphrase)" in t["mlflow"],
        "MLflow's AI Gateway is on, or its key passphrase is not from its own secret",
    )
    # S17 (FTF-R008-P1-F2, R2-A1): Postgres is healthy only when its real server answers on TCP
    # (the first-start init server is socket-only and must not release the dependants).
    pg_health = json.dumps(
        ((compose.get("services") or {}).get("postgres") or {}).get("healthcheck")
    )
    check(
        "S17",
        "pg_isready -h 127.0.0.1 " in pg_health,
        "the Postgres health check does not probe over TCP (it passes during init)",
    )
    # S16 (FTF-R008-P1-F2): the server can only start through the gate -- the image puts the gate
    # and its entry-point metadata on the path, the metadata names exactly the gate's factory, and
    # the entrypoint gives the gate every setting (a missing one stops it: fail closed).
    mlflow_image = t.get("dockerfile:mlflow", "")
    check(
        "S16",
        "COPY gate /opt/mlflow/gate" in mlflow_image
        and re.search(r"^ENV .*\bPYTHONPATH=/opt/mlflow/gate\b", mlflow_image, re.M) is not None
        and t["gate_entry_points"].strip()
        == "[mlflow.app]\nsovra-gate = sovra_mlflow_gate:create_app"
        and all(
            f"{name}=" in t["mlflow"]
            for name in (
                "SOVRA_MLFLOW_ADMIN_USER",
                "SOVRA_MLFLOW_FACTORY_USER",
                "SOVRA_MLFLOW_FACTORY_SOURCE_PREFIXES",
                "SOVRA_MLFLOW_ARTIFACT_ROOT",
            )
        ),
        "the MLflow image does not start through the gate (code, entry point or settings missing)",
    )
    # The root the gate refuses Factory prefixes against is the bucket MLflow really serves from.
    root = re.findall(r"SOVRA_MLFLOW_ARTIFACT_ROOT=(\S+)", t["mlflow"])
    dest = re.findall(r"--artifacts-destination (\S+)", t["mlflow"])
    check(
        "S16",
        len(root) == 1 and root == dest,
        "the gate's artifact root is not MLflow's --artifacts-destination",
    )
    # S16 (FTF-R008-P1-F2): the gate's pinned policy. The factory routes are exactly the calls
    # the Factory's client makes; no denied family is admitted to anyone; no route twice.
    try:
        policy = json.loads(t["route_policy"])
        table = {c: [tuple(x) for x in policy[c]] for c in ("factory", "admin", "deny")}
    except (ValueError, KeyError, TypeError):
        table = {"factory": [], "admin": [], "deny": []}
        check("S16", False, "the MLflow route policy does not parse")
    calls = client_routes(t["mlflow_client"])
    factory = set(table["factory"])
    check(
        "S16",
        bool(calls) and factory == calls,
        f"factory routes differ from the client's calls: {sorted(factory ^ calls)[:4]}",
    )
    every = [r for c in table.values() for r in c]
    check("S16", len(every) == len(set(every)), "a route is classified twice")
    open_family = [
        r for c in ("factory", "admin") for r in table[c] if GATE_DENY_FAMILIES.search(r[1])
    ]
    check("S16", not open_family, f"a denied family is admitted: {open_family[:3]}")
    check(
        "S10",
        re.search(r'^\t--allowed-hosts "\$allowed_host" \\$', t["mlflow"], re.M) is not None
        and "allowed_host=$(setting SOVRA_MLFLOW_ALLOWED_HOST mlflow:5000)" in t["mlflow"]
        and "SOVRA_MLFLOW_ALLOWED_HOST" not in t["compose"]
        and "--disable-security-middleware" not in t["mlflow"],
        "MLflow's Host guard is not exactly mlflow:5000 (or the security middleware is off)",
    )
    mlflow_env = json.dumps(
        ((compose.get("services") or {}).get("mlflow") or {}).get("environment")
    )
    check(
        "S10",
        "MLFLOW_SERVER_" not in mlflow_env and "MLFLOW_SERVER_" not in t["mlflow"],
        "MLflow's server security settings are overridden from the environment",
    )
    # P1-F1: every network service of a deployed entry states the ports it listens on
    for e in entries:
        if (
            e["provision"] == "deployed"
            and e["kind"] != "one_shot_job"
            and e["auth"]["method"] != "not_a_network_service"
        ):
            check(
                "S08",
                sorted(e.get("listens") or {}) == sorted(e["compose_services"]),
                f"{e['id']}: `listens` does not name exactly its compose services",
            )
    check(
        "S10",
        "TEMPORAL_TLS_REQUIRE_CLIENT_AUTH=true" in t["temporal"],
        "Temporal frontend does not require a client certificate",
    )
    check(
        "S10",
        not any(
            "litellm" in n or "litellm" in str((s or {}).get("image", ""))
            for n, s in services.items()
        ),
        "a LiteLLM service is deployed",
    )

    # S12 (Control-plane ruling d): every network service states whether its link is TLS; a
    # plaintext link is accepted in INTERNAL_COMPACT only on internal networks with no published port.
    for e in deployed:
        if e["auth"]["method"] == "not_a_network_service":
            continue
        check("S12", "tls" in e["auth"], f"{e['id']}: auth.tls is not stated")
        if e["auth"].get("tls") is False:
            check(
                "S12",
                inv["placement_profile"] == "INTERNAL_COMPACT",
                f"{e['id']}: a plaintext link outside INTERNAL_COMPACT",
            )
            nets = compose.get("networks") or {}
            for svc_name in e["compose_services"]:
                svc = services.get(svc_name) or {}
                svc_nets = [
                    n for n in (svc.get("networks") or []) if not e.get("front_door") or n != "edge"
                ]
                check(
                    "S12",
                    (bool(svc_nets) or e.get("front_door"))
                    and all((nets.get(n) or {}).get("internal") is True for n in svc_nets)
                    and (not svc.get("ports") or e.get("front_door")),
                    f"{e['id']}: plaintext service {svc_name} on a non-internal network or published",
                )
                if e.get("front_door"):
                    # A plaintext front door binds the host's loopback unless the operator names an
                    # address (behind the organization's TLS-terminating load balancer).
                    check(
                        "S12",
                        e["front_door"]["bind_default"] == "127.0.0.1",
                        f"{e['id']}: a plaintext front door must default to the host's loopback",
                    )

    # S09 (P1b): the API connects as its runtime role (the one its migration creates) with that
    # role's secret only -- never the migration owner -- and its entry script reads exactly that
    # secret into PGPASSWORD. FTF-R008-P3c: every other Factory process connects the same way as its
    # own restricted role (FACTORY_DB_ROLES), never the API's.
    factory_db = next((e.get("database") or {} for e in entries if e["id"] == "factory-api"), {})
    runtime_roles = sorted(factory_db.get("migration_roles") or {})
    # FTF-R008-P3c: the API's role is the one migration 0001 creates; the other two are 0069's.
    api_roles = [r for r in runtime_roles if r not in (WORKER_ROLE, UPLOAD_SWEEPER_ROLE)]
    runtime = api_roles[0] if len(api_roles) == 1 else None
    check("S09", runtime is not None, "factory-api has no single runtime role")
    check(
        "S09",
        set(runtime_roles) == {runtime, WORKER_ROLE, UPLOAD_SWEEPER_ROLE},
        f"the Factory's migration roles are not the API's and the two restricted ones: {runtime_roles}",
    )
    db_secrets = {n for n in (compose.get("secrets") or {}) if n.startswith("sovra_db_")}
    for name, role in {"factory-api": runtime, **FACTORY_DB_ROLES}.items():
        svc = services.get(name) or {}
        url = str((svc.get("environment") or {}).get("SOVRA_DATABASE_URL", ""))
        own = {str(x) for x in svc.get("secrets") or []} & db_secrets
        check(
            "S09",
            url == f"postgresql+psycopg://{role}@postgres:5432/factory"
            and own == {f"sovra_db_{role}"},
            f"{name} does not connect as {role} with only its secret (url {url!r}, {sorted(own)})",
        )
    # No other service names a Factory runtime role's database secret.
    runtime_secrets = {f"sovra_db_{r}" for r in {runtime, WORKER_ROLE, UPLOAD_SWEEPER_ROLE}}
    holders = sorted(
        n
        for n, svc in services.items()
        if {str(x) for x in (svc or {}).get("secrets") or []} & runtime_secrets
        and n not in {"factory-api", "factory-migrate", *FACTORY_DB_ROLES}
    )
    check(
        "S09", not holders, f"services beyond the Factory's hold a runtime role's secret: {holders}"
    )
    for key, role in (
        ("factory_api", runtime),
        ("factory_worker", WORKER_ROLE),
        ("factory_sweeper", WORKER_ROLE),
        ("factory_upload_sweeper", UPLOAD_SWEEPER_ROLE),
    ):
        check(
            "S09",
            f"PGPASSWORD=$(secret sovra_db_{role})\n" in t[key]
            and t[key].count("PGPASSWORD=") == 1
            and "factory_migrate" not in t[key],
            f"{key}: PGPASSWORD is not exactly the {role} secret",
        )
    migrate_svc = services.get("factory-migrate") or {}
    check(
        "S09",
        {str(x) for x in migrate_svc.get("secrets") or []}
        == {"sovra_db_factory_migrate"} | runtime_secrets,
        "factory-migrate holds a secret other than the migration owner's and the runtime roles'",
    )

    # S10 (P1b): the Factory's MLflow user is never an admin, on creation and on every restart.
    check(
        "S10",
        'store.create_user("sovra-factory", pw, is_admin=False)' in t["mlflow"]
        and 'store.update_user("sovra-factory", password=pw, is_admin=False)' in t["mlflow"]
        and "is_admin=True" not in t["mlflow"],
        "the Factory's MLflow user (sovra-factory) may be an admin",
    )

    # S14 (P1b): vLLM serves only with its API key: read from its Docker secret, an empty one refused,
    # exported to vLLM (which reads VLLM_API_KEY), never unset and never on the command line.
    v = t["vllm"]
    exec_lines = [ln for ln in v.splitlines() if ln.startswith("exec ")]
    check(
        "S14",
        "VLLM_API_KEY=$(cat /run/secrets/sovra_vllm_api_key)\n" in v
        # An empty key must stop the start: vLLM installs no auth middleware for an empty
        # VLLM_API_KEY (it would serve without authentication).
        and 'if [ -z "$VLLM_API_KEY" ]; then\n\techo "secret sovra_vllm_api_key is empty" >&2\n\texit 1\nfi\nexport VLLM_API_KEY\n'
        in v
        and v.count("VLLM_API_KEY=") == 1
        and "unset" not in v
        and exec_lines == ['exec vllm serve "$SOVRA_VLLM_MODEL_PATH" --host 0.0.0.0 --port 8000'],
        "vLLM's API key is not exported from its secret, may be empty, or reaches the command line",
    )
    vllm_svc = services.get("vllm") or {}
    check(
        "S14",
        vllm_svc.get("entrypoint") == ["/bin/sh", "/etc/sovra/start.sh"]
        and not vllm_svc.get("command")
        and [str(x) for x in vllm_svc.get("secrets") or []] == ["sovra_vllm_api_key"],
        "vLLM does not start through start.sh with its key secret",
    )

    # S13 (Control-plane ruling a): the inventory says whether the Factory can reach MLflow, and
    # that equals what the Factory's MLflow client supports (the server takes HTTP Basic only).
    client_basic = bool(re.search(r"[\"']Basic ", t["mlflow_client"]))
    for e in entries:
        if e["id"] == "mlflow" and e["provision"] == "deployed":
            check(
                "S13",
                e.get("factory_reachable") is client_basic,
                f"mlflow: factory_reachable must be {client_basic} (the client {'sends' if client_basic else 'does not send'} HTTP Basic)",
            )

    # S11
    for e in entries:
        if e["provision"] == "provided":
            check(
                "S11", bool(e.get("declared_by")), f"{e['id']} is provided but nothing declares it"
            )
            if e["kind"] in ("model_gateway", "identity_provider"):
                for s in e["declared_by"]:
                    check("S11", code_reads(s), f"{e['id']}: {s} is not read by the Factory code")

    # S15 (FTF-R008-P1-F1, A7): the training worker's work directory is one the Factory image
    # creates and gives to the worker's own user, not a path that does not exist in the image.
    worker = (compose.get("services") or {}).get("training-worker") or {}
    work_dir = str((worker.get("environment") or {}).get("SOVRA_TRAINING_WORK_DIR", ""))
    uid = str(worker.get("user", "")).split(":")[0]
    image = t.get("dockerfile:factory", "")
    check(
        "S15",
        bool(work_dir)
        and re.search(rf"mkdir -p {re.escape(work_dir)}(\s|$)", image) is not None
        and re.search(rf"chown {re.escape(uid)}:\d+ {re.escape(work_dir)}(\s|$)", image)
        is not None,
        f"SOVRA_TRAINING_WORK_DIR {work_dir!r} is not created for uid {uid} in the Factory image",
    )
    check_upload_store(t, compose, check)
    check_envelope(compose, inv, check)
    # S21 (FTF-R008-P3a) Section 79.1's supporting dependencies, each with its status.
    from inventory_support import support_findings

    for finding in support_findings(inv, "S21"):
        check("S21", False, finding.removeprefix("S21: "))
    # S22 (FTF-R008-P3a) Argilla's compact start script: the chart's Redis bounds and the
    # log-redacting supervisor around every Argilla process.
    from argilla_log_redaction import supervisor_findings

    argilla_start = t.get("script:argilla/start.sh", "")
    for finding in argilla_redis_bound_findings(argilla_start) + supervisor_findings(
        argilla_start, "S22"
    ):
        check("S22", False, finding.removeprefix("S22: "))
    # S23 (FTF-R008-P3b) the operator's OpenBao snapshot script: restore never passes -force,
    # rebuild is the only -force path and only onto a fresh cluster of the named id, stale and
    # --restore-older checks, 0600 files never printed; no CI artifact can carry a snapshot and the
    # placement neither mounts nor ships the script or a snapshot directory.
    for finding in (
        openbao_snapshot.script_findings(t.get("script:openbao/snapshot.sh", ""), "S23")
        + openbao_snapshot.ci_artifact_findings(t["ci"], "S23")
        + openbao_snapshot.placement_findings(
            {"compose.yaml": t["compose"], "openbao/Dockerfile": t.get("dockerfile:openbao", "")},
            "S23",
        )
    ):
        check("S23", False, finding.removeprefix("S23: "))
    return errors


# FTF-R008-P3a (S22): the chart's per-role bounds (test_internal_production.py R16), here on the
# compact start script, whose URL has no query of its own (so the first option opens it with `?`).
ARGILLA_SERVER_REDIS = '\tARGILLA_REDIS_URL="${ARGILLA_REDIS_URL}?socket_connect_timeout=5&socket_timeout=5&health_check_interval=10"\n'
ARGILLA_WORKER_REDIS = (
    '\tARGILLA_REDIS_URL="${ARGILLA_REDIS_URL}?socket_connect_timeout=5&health_check_interval=10"\n'
)


def argilla_redis_bound_findings(start: str) -> list[str]:
    """S22: in the server's case branch exactly the server's bounded Redis URL, in the worker's
    exactly the worker's (no socket timeout: rq sets its own above its blocking dequeue), each set
    once and before the process starts."""

    def role(name: str) -> str:
        m = re.search(rf"^{name}\)\n(.*?)^\t;;", start, re.M | re.S)
        return m.group(1) if m else ""

    found = []
    for name, want in (("server", ARGILLA_SERVER_REDIS), ("worker", ARGILLA_WORKER_REDIS)):
        body = role(name)
        lines = [ln for ln in body.splitlines(keepends=True) if "ARGILLA_REDIS_URL=" in ln]
        launch = body.find("SOVRA_ARGILLA_CHILD=")
        if lines != [want] or launch < body.find(want):
            found.append(
                f"Argilla's {name} Redis URL is not bounded as the chart's ({want.strip()})"
            )
    if "socket_timeout" in role("worker"):
        found.append("Argilla's worker Redis URL sets socket_timeout (rq's own must stand)")
    return found


def check_envelope(
    compose: dict[str, Any], inv: dict[str, Any], check: Callable[..., None]
) -> None:
    """S20 (FTF-R008-P2c-MA): the compact profile's declared envelope covers exactly the
    long-running services compose starts on a CPU host (every `listens` service outside a profile),
    each on the entry that runs it; P16 measures them against it."""
    services = compose.get("services") or {}
    long_running = {
        s
        for e in inv["entries"]
        for s in (e.get("listens") or {})
        if not (services.get(s) or {}).get("profiles")
    }
    declared: dict[str, Any] = {}
    for e in inv["entries"]:
        for s, ceiling in (e.get("envelope") or {}).items():
            check("S20", s not in declared, f"{s} has two envelopes")
            check(
                "S20",
                s in (e.get("compose_services") or []),
                f"{e['id']} declares an envelope for {s}, which it does not run",
            )
            declared[s] = ceiling
    check(
        "S20",
        set(declared) == long_running,
        f"envelopes for {sorted(declared)}; the long-running services are {sorted(long_running)}",
    )
    # FTF-R008-P3a (MA-A1): each ceiling is the rule's value from its committed measured basis.
    for s, ceiling in sorted(declared.items()):
        basis = ceiling.get("basis")
        if not isinstance(basis, dict):
            check("S20", False, f"{s}: its envelope has no measured basis")
            continue
        want = envelope_ceilings(basis)
        got = {m: ceiling.get(m) for m in want}
        check("S20", got == want, f"{s}: ceilings {got} are not the rule's {want} from {basis}")


def envelope_ceilings(basis: dict[str, Any]) -> dict[str, int]:
    """FTF-R008-P2c-MA's ceiling rule on a measured basis: CPU x3 rounded up to 25 (at least 25),
    memory x1.5 rounded up to 64 MiB (at least 64), connections x2 rounded up to 5 (at least 10)."""

    def up(value: float, step: int) -> int:
        return -(-round(value * 1000) // (step * 1000)) * step

    return {
        "cpu_percent": max(25, up(basis["cpu_percent"] * 3, 25)),
        "memory_mib": max(64, up(basis["memory_mib"] * 1.5, 64)),
        "connections": max(10, up(basis["connections"] * 2, 5)),
    }


def check_upload_store(t: Texts, compose: dict[str, Any], check: Callable[..., None]) -> None:
    """S19 (FTF-R008-P2c-U): the dataset upload store, the third front door (Control-plane
    conditions 1, 2, 5 and 8)."""
    services: dict[str, Any] = compose.get("services") or {}
    store = services.get("seaweedfs-upload") or {}
    api = services.get("factory-api") or {}
    job = services.get("upload-bucket") or {}
    web_args = ((services.get("factory-web") or {}).get("build") or {}).get("args") or {}
    api_env = api.get("environment") or {}
    job_env = job.get("environment") or {}
    # (1) its own instance, only its own two identities' secrets, on `upload` and `upload-edge`.
    check(
        "S19",
        store.get("command") == ["upload"]
        and store.get("entrypoint") == ["/bin/sh", "/etc/sovra/start.sh"]
        and {str(x) for x in store.get("secrets") or []} == UPLOAD_SECRETS
        and sorted(store.get("networks") or []) == ["upload", "upload-edge"],
        "seaweedfs-upload is not its own instance with only the upload identities, on upload and upload-edge",
    )
    holders = {
        name: {str(x) for x in (svc or {}).get("secrets") or []} & UPLOAD_SECRETS
        for name, svc in services.items()
    }
    check(
        "S19",
        {n: h for n, h in holders.items() if h}
        == {
            "seaweedfs-upload": UPLOAD_SECRETS,
            "factory-api": UPLOAD_API_SECRETS,
            "upload-bucket": UPLOAD_API_SECRETS,
            "upload-sweeper": UPLOAD_SWEEPER_SECRETS,
        },
        f"an upload identity's secret is held beyond the store, the API, its CORS job and the sweeper: {sorted(n for n, h in holders.items() if h)}",
    )
    on_upload = sorted(
        n for n, svc in services.items() if "upload" in ((svc or {}).get("networks") or [])
    )
    check(
        "S19",
        on_upload == ["factory-api", "seaweedfs-upload", "upload-bucket", "upload-sweeper"],
        f"the upload network's members are {on_upload}, not the API, its CORS job, the sweeper and the store",
    )
    # The identities are the committed declaration scripts/data_exposure_check.py inventories:
    # exactly upload-api (read, write, list) and upload-reader (read, list) on sovra-uploads, each
    # with credentials (never anonymous), no Admin; start.sh fills in each key from its secret.
    seaweed = t["seaweedfs"]
    try:
        declared_ids = json.loads(t["upload_identities"])["identities"]
    except (ValueError, KeyError, TypeError):
        declared_ids = []
    check(
        "S19",
        [(i.get("name"), i.get("actions")) for i in declared_ids]
        == [
            ("upload-api", ["Read:sovra-uploads", "Write:sovra-uploads", "List:sovra-uploads"]),
            ("upload-reader", ["Read:sovra-uploads", "List:sovra-uploads"]),
            # FTF-R008-P3c: its own credentials, sovra-uploads only, no Admin.
            ("upload-sweeper", ["Read:sovra-uploads", "List:sovra-uploads", "Write:sovra-uploads"]),
        ]
        and all(
            i.get("credentials")
            == [
                {
                    "accessKey": f"@UPLOAD_{i['name'][7:].upper()}_ACCESS_KEY@",
                    "secretKey": f"@UPLOAD_{i['name'][7:].upper()}_SECRET_KEY@",
                }
            ]
            for i in declared_ids
        ),
        "the upload store's identities are not exactly upload-api (read, write, list), upload-reader (read, list) and upload-sweeper (read, list, write) on sovra-uploads",
    )
    fills = re.findall(r"identities=\$\{identities//(@UPLOAD_[A-Z_]+@)/\$(\w+)\}", seaweed)
    check(
        "S19",
        'upload) buckets="sovra-uploads" ;;' in seaweed
        and "identities=$(cat /etc/sovra/upload-s3-identity.json)\n" in seaweed
        and fills
        == [
            ("@UPLOAD_API_ACCESS_KEY@", "api_access"),
            ("@UPLOAD_API_SECRET_KEY@", "api_key"),
            ("@UPLOAD_READER_ACCESS_KEY@", "reader_access"),
            ("@UPLOAD_READER_SECRET_KEY@", "reader_key"),
            ("@UPLOAD_SWEEPER_ACCESS_KEY@", "sweeper_access"),
            ("@UPLOAD_SWEEPER_SECRET_KEY@", "sweeper_key"),
        ]
        and "*@UPLOAD_*) echo" in seaweed
        and "./seaweedfs/upload-s3-identity.json:/etc/sovra/upload-s3-identity.json:ro"
        in (store.get("volumes") or []),
        "the upload store does not load exactly its declared identities",
    )
    upload_run = seaweed[seaweed.find('if [ "$owner" = upload ]; then', seaweed.find("cd /tmp")) :]
    check(
        "S19",
        '-s3.cert.file="$cert" -s3.key.file="$pkey"' in upload_run.split("&\n", 1)[0]
        and "-master.volumeSizeLimitMB=512 -volume.max=32 &" in upload_run
        and 'echo "s3.bucket.create -name ${buckets}" | weed shell -master=127.0.0.1:9333'
        in upload_run,
        "the upload store does not serve TLS only, bound its size, or create its own bucket",
    )
    check(
        "S19",
        "for owner in mlflow factory upload; do" in t["script:seaweedfs/tls.sh"]
        and "cp /tmp/ca.pem /tls/upload-ca/ca.pem" in t["script:seaweedfs/tls.sh"],
        "the upload store's certificate or its clients' CA copy is not issued",
    )
    # The clients' CA volume (mounted into the API and the CORS job) holds the CA certificate and
    # nothing else: tls.sh's only statements that name it are the guard, the copy and the mode.
    upload_ca_lines = [
        ln.strip()
        for ln in t["script:seaweedfs/tls.sh"].splitlines()
        if "upload-ca" in ln and not ln.lstrip().startswith("#")
    ]
    check(
        "S19",
        upload_ca_lines
        == [
            "[ -s /tls/upload-ca/ca.pem ]; then",
            "cp /tmp/ca.pem /tls/upload-ca/ca.pem",
            "chmod 644 /tls/upload-ca/ca.pem",
        ],
        f"tls.sh writes more than the CA certificate into the clients' CA volume: {upload_ca_lines}",
    )
    check(
        "S19",
        "infra/internal/factory/upload_bucket.py" in t.get("dockerfile:factory", "")
        and job.get("build") == (services.get("factory-buckets") or {}).get("build"),
        "the Factory image does not carry the CORS job's script",
    )
    # (2)/(5) one origin: the API's endpoint, the web UI's upload origin and the CORS job's.
    check(
        "S19",
        api_env.get("SOVRA_UPLOAD_S3_ENDPOINT") == UPLOAD_ORIGIN
        and api_env.get("SOVRA_UPLOAD_S3_BUCKET") == UPLOAD_BUCKET
        and web_args.get("NEXT_PUBLIC_UPLOAD_ORIGIN") == UPLOAD_ORIGIN
        and job_env.get("SOVRA_UPLOAD_S3_ENDPOINT") == UPLOAD_ORIGIN
        and job_env.get("SOVRA_UPLOAD_S3_BUCKET") == UPLOAD_BUCKET,
        "the API's upload endpoint, the web UI's upload origin and the CORS job's are not one origin",
    )
    check(
        "S19",
        job_env.get("SOVRA_UPLOAD_ALLOWED_ORIGIN") == api_env.get("SOVRA_OIDC_ALLOWED_ORIGIN")
        and job.get("environment", {}).get("SOVRA_FACTORY_ROLE") == "upload-bucket"
        and '"AllowedMethods": ["PUT"],' in t["factory_upload_bucket"]
        and '"AllowedOrigins": [origin],' in t["factory_upload_bucket"]
        and "if stripped != [rule]:" in t["factory_upload_bucket"],
        "the upload store's CORS rule is not exactly PUT from the web front door's origin, read back",
    )
    check(
        "S19",
        "SOVRA_UPLOAD_S3_ACCESS_KEY=$(secret sovra_s3_upload_api_access_key)\n" in t["factory_api"]
        and "SOVRA_UPLOAD_S3_SECRET_KEY=$(secret sovra_s3_upload_api_secret_key)\n"
        in t["factory_api"]
        and "reader" not in t["factory_api"],
        "the API does not read exactly the upload-api identity from its secrets",
    )
    # (5) the boundary declares the store on `data`, on the upload network only.
    try:
        boundary = json.loads(t["boundary"])
        surfaces = boundary["surfaces"]
    except (ValueError, KeyError, TypeError):
        surfaces = {}
    declared = [
        (surface, e)
        for surface, entries in surfaces.items()
        for e in entries
        if e.get("host") == "seaweedfs-upload"
    ]
    subnet = (((compose.get("networks") or {}).get("upload") or {}).get("ipam") or {}).get("config")
    check(
        "S19",
        declared
        == [
            (
                "data",
                {
                    "name": "upload-store",
                    "scheme": "https",
                    "host": "seaweedfs-upload",
                    "port": 8333,
                    "network": UPLOAD_SUBNET,
                },
            )
        ]
        and subnet == [{"subnet": UPLOAD_SUBNET}],
        f"the boundary does not declare the upload store on data alone, on its network: {declared}",
    )


# -- faults --------------------------------------------------------------------------------------


REVIEW_NET = (
    "  review: {internal: true, driver_opts: {com.docker.network.bridge.gateway_mode_ipv4: isolated},"
    " ipam: {config: [{subnet: 10.231.2.0/24}]}}"
)


def _sub(key: str, old: str, new: str, count: int = 1) -> Callable[[Texts], Texts]:
    def apply(t: Texts) -> Texts:
        if old not in t[key]:
            raise AssertionError(f"fault anchor not found in {key}: {old!r}")
        return {**t, key: t[key].replace(old, new, count)}

    return apply


def _re(key: str, pattern: str, new: str) -> Callable[[Texts], Texts]:
    def apply(t: Texts) -> Texts:
        out, n = re.subn(pattern, new, t[key], count=1, flags=re.M | re.S)
        if not n:
            raise AssertionError(f"fault pattern not found in {key}: {pattern!r}")
        return {**t, key: out}

    return apply


EXTRA_SERVICE = "\n  sidecar:\n    image: busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662\n    networks: [data]\n"

FAULTS: list[tuple[str, Callable[[Texts], Texts], str]] = [
    # S20 (FTF-R008-P2c-MA) the declared envelope
    (
        "the web front door's envelope left out",
        _re("inventory", r"^    envelope: \{factory-web: [^\n]*\n", ""),
        "S20",
    ),
    (
        "an envelope for vLLM (the gpu profile: not started on a CPU host, never measured)",
        _sub(
            "inventory",
            "    listens: {vllm: [8000]}\n",
            "    listens: {vllm: [8000]}\n    envelope: {vllm: {cpu_percent: 100, memory_mib: 100, connections: 1}}\n",
        ),
        "S20",
    ),
    (
        "Redis's envelope declared on the OpenBao entry",
        _sub(
            "inventory",
            "    envelope: {openbao: {",
            "    envelope: {redis: {cpu_percent: 1, memory_mib: 1, connections: 1}, openbao: {",
        ),
        "S20",
    ),
    (
        "MLflow's memory ceiling loosened, 4096 -> 99999 (the certifier's fault)",
        _sub(
            "inventory",
            "mlflow: {cpu_percent: 50, memory_mib: 4096,",
            "mlflow: {cpu_percent: 50, memory_mib: 99999,",
        ),
        "S20",
    ),
    (
        "the API's CPU ceiling tightened below the rule, 425 -> 400",
        _sub("inventory", "factory-api: {cpu_percent: 425,", "factory-api: {cpu_percent: 400,"),
        "S20",
    ),
    (
        "Redis's measured basis left out",
        _re(
            "inventory",
            r"(redis: \{cpu_percent: 25, memory_mib: 64, connections: 10), basis: \{[^}]*\}\}",
            r"\1}",
        ),
        "S20",
    ),
    (
        "Postgres's connection basis raised so a looser ceiling would follow, ceiling unchanged",
        _sub(
            "inventory",
            "connections: 125, basis: {cpu_percent: 4.98, memory_mib: 189.9, connections: 62}",
            "connections: 125, basis: {cpu_percent: 4.98, memory_mib: 189.9, connections: 90}",
        ),
        "S20",
    ),
    # S21 (FTF-R008-P3a) Section 79.1's supporting dependencies, each with its status
    (
        "the model mirror left out",
        _sub("inventory", "    serves: [model_weights]\n", "    serves: [go_modules]\n"),
        "S21",
    ),
    (
        "the package mirror no longer serves npm packages",
        _sub(
            "inventory",
            "serves: [python_packages, npm_packages, go_modules]",
            "serves: [python_packages, go_modules]",
        ),
        "S21",
    ),
    (
        "the package mirror no longer serves Go modules (the OpenBao build)",
        _sub(
            "inventory",
            "serves: [python_packages, npm_packages, go_modules]",
            "serves: [python_packages, npm_packages]",
        ),
        "S21",
    ),
    (
        "the internal DNS entry left out",
        _re("inventory", r"^  - id: internal-dns\n.*?(?=^  - id: )", ""),
        "S21",
    ),
    (
        "time stated as neither shared nor isolated",
        _re(
            "inventory",
            r"(  - id: time-source\n(?:    [^\n]*\n)*?)    placement: shared\n",
            r"\1    placement: not_applicable\n",
        ),
        "S21",
    ),
    (
        "observability deferred instead of provided",
        _re(
            "inventory",
            r"(  - id: observability\n(?:    [^\n]*\n)*?)    provision: provided\n    declared_by: \[SOVRA_TELEMETRY_COLLECTOR_URL\]\n",
            r"\1    provision: deferred\n    deferred_to: FTF-R011\n",
        ),
        "S21",
    ),
    (
        "the model mirror deferred while vLLM is deployed",
        _sub(
            "inventory",
            "    provision: provided\n    declared_by: [SOVRA_MODEL_MIRROR]\n",
            "    provision: deferred\n    deferred_to: FTF-R008-P2c\n",
        ),
        "S21",
    ),
    # S22 (FTF-R008-P3a) Argilla's compact start script
    (
        "Argilla's server started without the supervisor (supervisor removed)",
        _sub(
            "script:argilla/start.sh",
            '\tSOVRA_ARGILLA_CHILD=server exec python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
            "\texec /bin/bash /home/argilla/start_argilla_server.sh\n",
        ),
        "S22",
    ),
    (
        "the worker's Redis URL printed before the worker starts",
        _sub(
            "script:argilla/start.sh",
            '\tSOVRA_ARGILLA_CHILD=worker exec python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
            '\techo "$ARGILLA_REDIS_URL" >&2\n\tSOVRA_ARGILLA_CHILD=worker exec python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
        ),
        "S22",
    ),
    (
        "Argilla's worker started without the supervisor",
        _sub(
            "script:argilla/start.sh",
            '\tSOVRA_ARGILLA_CHILD=worker exec python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
            "\texec python -m argilla_server worker --num-workers 1\n",
        ),
        "S22",
    ),
    (
        "Argilla's migration run outside the supervisor",
        _sub(
            "script:argilla/start.sh",
            '\tforwarding env SOVRA_ARGILLA_CHILD=migrate python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
            "\tforwarding python -m argilla_server database migrate\n",
        ),
        "S22",
    ),
    (
        "the supervisor's program cut (it no longer compiles)",
        _sub(
            "script:argilla/start.sh", "def pump(src, dst, forms):\n", "def pump(src, dst, forms)\n"
        ),
        "S22",
    ),
    (
        "no command timeout on Argilla's compact server",
        _sub(
            "script:argilla/start.sh",
            "?socket_connect_timeout=5&socket_timeout=5&health_check_interval=10",
            "?socket_connect_timeout=5&health_check_interval=10",
        ),
        "S22",
    ),
    (
        "no connect timeout on Argilla's compact server",
        _sub(
            "script:argilla/start.sh",
            "?socket_connect_timeout=5&socket_timeout=5&health",
            "?socket_timeout=5&health",
        ),
        "S22",
    ),
    (
        "a socket timeout on Argilla's compact worker",
        _sub(
            "script:argilla/start.sh",
            '?socket_connect_timeout=5&health_check_interval=10"\n\tstop_if_asked\n\tSOVRA_ARGILLA_CHILD=worker',
            '?socket_connect_timeout=5&socket_timeout=5&health_check_interval=10"\n\tstop_if_asked\n\tSOVRA_ARGILLA_CHILD=worker',
        ),
        "S22",
    ),
    (
        "Argilla's compact server Redis URL unbounded",
        _re(
            "script:argilla/start.sh",
            r"^\tARGILLA_REDIS_URL=\"\$\{ARGILLA_REDIS_URL\}\?socket_connect_timeout=5&socket_timeout=5[^\n]*\n",
            "",
        ),
        "S22",
    ),
    (
        "Redis's health check given its password as an argument",
        _sub(
            "script:redis/start.sh",
            "REDISCLI_AUTH=$pw redis-cli",
            'redis-cli -a "$(cat /run/secrets/sovra_redis_argilla)"',
        ),
        "S18",
    ),
    (
        "keytool given the keystore password as a bare -storepass",
        _sub(
            "script:opensearch/start.sh",
            "keytool -exportcert -rfc -alias ca -keystore /tmp/ca.p12 -storepass:env KS",
            'keytool -exportcert -rfc -alias ca -keystore /tmp/ca.p12 -storepass "$KS"',
        ),
        "S18",
    ),
    (
        "the Temporal schema tool given its password on its command line",
        _sub(
            "script:temporal/schema.sh",
            "-u temporal --db $db",
            "-u temporal --pw $SQL_PASSWORD --db $db",
        ),
        "S18",
    ),
    (
        "OpenSearch hashing a password given on hash.sh's command line",
        _sub("script:opensearch/start.sh", "hash.sh -env SOVRA_HASH_INPUT", 'hash.sh -p "$1"'),
        "S18",
    ),
    (
        "Argilla's owner created with its password and API key as arguments",
        _sub(
            "script:argilla/start.sh",
            "if ! forwarding python - > /dev/null 2>&1 <<'PY'",
            'if ! python -m argilla_server database users create --password "$(secret sovra_argilla_owner_password)" --api-key "$k" > /dev/null; then :; fi\n\tif ! forwarding python - > /dev/null 2>&1 <<\'PY\'',
        ),
        "S18",
    ),
    (
        "MLflow URL-encoding its database password from a command line",
        _sub(
            "script:mlflow/entrypoint.sh",
            'print(urllib.parse.quote(os.environ["SOVRA_Q_VALUE"], safe=""))\'; }',
            'print(urllib.parse.quote(sys.argv[1], safe=""))\' "$1"; }',
        ),
        "S18",
    ),
    (
        "PostgreSQL's init giving a role's password to psql as an argument",
        _sub(
            "script:postgres/init-databases.sh",
            '-v role="$1" -v limit="$3"',
            '-v role="$1" -v pw="$SOVRA_ROLE_PASSWORD" -v limit="$3"',
        ),
        "S18",
    ),
    (
        "inventory loses a required field",
        _sub("inventory", "    license: BSD-3-Clause\n", ""),
        "S01",
    ),
    (
        "a compose service the inventory does not list",
        _sub("compose", "\nnetworks:", EXTRA_SERVICE + "\nnetworks:"),
        "S02",
    ),
    (
        "a deployed entry compose does not run",
        _sub("inventory", "compose_services: [redis]", "compose_services: [redis, redis-replica]"),
        "S02",
    ),
    (
        "a seven-container inventory (supporting dependencies dropped)",
        _re("inventory", r"  # -- Supporting dependencies.*", ""),
        "S03",
    ),
    (
        "the search engine dropped from the inventory",
        _re(
            "inventory",
            r"  - id: opensearch\n    kind: search_engine.*?(?=  - id: opensearch-tls-volume)",
            "",
        ),
        "S02",
    ),
    (
        "seven servers for seven components",
        _sub("inventory", "host_count: 1", "host_count: 7"),
        "S04",
    ),
    (
        "a service pinned to its own node",
        _sub(
            "compose",
            "  redis:\n    image:",
            "  redis:\n    deploy: {placement: {constraints: [node.labels.redis==true]}}\n    image:",
        ),
        "S04",
    ),
    (
        "the job queue serving the Factory",
        _sub(
            "inventory",
            "kind: job_queue\n    owner: argilla",
            "kind: job_queue\n    owner: factory",
        ),
        "S05",
    ),
    (
        "an image by tag",
        _sub(
            "compose",
            "redis@sha256:9907ac0c435717b4d95697cb4d0ce77d100b1d21269a01a0ce66f27335184c38",
            "redis:7.2.13-alpine",
        ),
        "S06",
    ),
    (
        "a built image from a tag",
        _sub(
            "dockerfile:mlflow",
            "FROM python@sha256:d1053354624536b044162aaab1e418bd000ea35184fb1ae098ab3166b1072e72",
            "FROM python:3.11-slim",
        ),
        "S06",
    ),
    (
        "inventory image differs from compose",
        _sub(
            "inventory",
            "image: temporalio/server@sha256:16de74d893e813053b82551eb4463c795b368d2029520b4c8fe2e47e1c336bb9",
            "image: temporalio/server@sha256:" + "0" * 64,
        ),
        "S06",
    ),
    (
        "a literal password in compose",
        _sub(
            "compose",
            "      POSTGRES_PASSWORD_FILE: /run/secrets/sovra_db_superuser",
            "      POSTGRES_PASSWORD_FILE: /run/secrets/sovra_db_superuser\n      POSTGRES_PASSWORD: example-literal",
        ),
        "S07",
    ),
    (
        "a secret read from a repository file",
        _sub(
            "compose",
            "sovra_db_mlflow: {environment: SOVRA_DB_MLFLOW_PASSWORD}",
            "sovra_db_mlflow: {file: ./mlflow.pw}",
        ),
        "S07",
    ),
    (
        "a credential embedded in a URL",
        _sub(
            "compose",
            '      OPENSEARCH_JAVA_OPTS: "-Xms512m -Xmx512m"',
            '      OPENSEARCH_JAVA_OPTS: "-Xms512m -Xmx512m"\n      UPSTREAM: "https://user:pw@search.example"',
        ),
        "S07",
    ),
    (
        "a published port",
        _sub("compose", "  redis:\n    image:", '  redis:\n    ports: ["6379:6379"]\n    image:'),
        "S08",
    ),
    (
        "an internal network the host has an address on (gateway isolation removed)",
        _sub("compose", REVIEW_NET, "  review: {internal: true}"),
        "S08",
    ),
    (
        "an internal network with IPv6 (an IPv6 gateway on the host)",
        _sub(
            "compose",
            REVIEW_NET,
            REVIEW_NET[:-1] + ", enable_ipv6: true}",
        ),
        "S08",
    ),
    (
        "a network with a route out",
        _sub("compose", REVIEW_NET, "  review: {}"),
        "S08",
    ),
    (
        "host networking",
        _sub(
            "compose",
            '    network_mode: none\n    restart: "no"\n\n  temporal-schema:',
            '    network_mode: host\n    restart: "no"\n\n  temporal-schema:',
        ),
        "S08",
    ),
    (
        "pg_hba trusts a client",
        _sub(
            "hba",
            "host    argilla              argilla           all       scram-sha-256",
            "host    argilla              argilla           all       trust",
        ),
        "S09",
    ),
    (
        "pg_hba lets one component into another's database",
        _sub(
            "hba",
            "host    argilla              argilla           all       scram-sha-256",
            "host    argilla              argilla           all       scram-sha-256\nhost    argilla              mlflow            all       scram-sha-256",
        ),
        "S09",
    ),
    (
        "pg_hba without the final reject",
        _sub("hba", "host    all                  all               all       reject\n", ""),
        "S09",
    ),
    (
        "databases left open to PUBLIC",
        _sub("init", 'REVOKE ALL ON DATABASE :"db" FROM PUBLIC;\n', ""),
        "S09",
    ),
    ("a role that may create databases", _sub("init", "NOCREATEDB ", ""), "S09"),
    (
        "two components on one role",
        _sub("init", "database argilla argilla", "database argilla mlflow"),
        "S09",
    ),
    (
        "a connection limit that differs from the inventory",
        _sub("init", "role argilla sovra_db_argilla 20", "role argilla sovra_db_argilla 200"),
        "S09",
    ),
    (
        "a database nobody owns",
        _sub(
            "init",
            "database argilla argilla\n",
            "database argilla argilla\ndatabase scratch argilla\n",
        ),
        "S09",
    ),
    (
        "Temporal auto-setup",
        _sub(
            "compose",
            "image: temporalio/server@sha256:16de74d893e813053b82551eb4463c795b368d2029520b4c8fe2e47e1c336bb9",
            "image: temporalio/auto-setup@sha256:16de74d893e813053b82551eb4463c795b368d2029520b4c8fe2e47e1c336bb9",
        ),
        "S10",
    ),
    (
        "OpenBao dev mode",
        _sub("openbao", "ui           = false", "ui           = false\n# started with -dev"),
        "S10",
    ),
    (
        "OpenSearch security plugin off",
        _sub(
            "compose",
            '      DISABLE_INSTALL_DEMO_CONFIG: "true"',
            '      DISABLE_INSTALL_DEMO_CONFIG: "true"\n      DISABLE_SECURITY_PLUGIN: "true"',
        ),
        "S10",
    ),
    (
        "OpenSearch anonymous access",
        _sub("opensearch", "anonymous_auth_enabled: false", "anonymous_auth_enabled: true"),
        "S10",
    ),
    (
        "Redis default user on",
        _sub("redis", "user default off", "user default on nopass ~* +@all"),
        "S10",
    ),
    ("MLflow without authentication", _sub("mlflow", "\t--app-name sovra-gate \\\n", ""), "S10"),
    (
        "the Postgres health check over the init server's socket",
        _sub("compose", "pg_isready -h 127.0.0.1 -U postgres", "pg_isready -U postgres"),
        "S17",
    ),
    (
        "MLflow without the gate (basic-auth alone)",
        _sub("mlflow", "\t--app-name sovra-gate \\\n", "\t--app-name basic-auth \\\n"),
        "S10",
    ),
    ("MLflow's AI Gateway left on", _sub("mlflow", " MLFLOW_ENABLE_AI_GATEWAY=false", ""), "S10"),
    (
        "MLflow's key passphrase left at its default",
        _sub("mlflow", "MLFLOW_CRYPTO_KEK_PASSPHRASE=$(secret sovra_mlflow_kek_passphrase)\n", ""),
        "S10",
    ),
    (
        "the gate not on the MLflow image's path",
        _sub("dockerfile:mlflow", " PYTHONPATH=/opt/mlflow/gate", ""),
        "S16",
    ),
    (
        "the sovra-gate entry point pointing elsewhere",
        _sub("gate_entry_points", "sovra_mlflow_gate:create_app", "mlflow.server.auth:create_app"),
        "S16",
    ),
    (
        "a gate setting dropped from the entrypoint",
        _sub("mlflow", " SOVRA_MLFLOW_ARTIFACT_ROOT=s3://mlflow-artifacts", ""),
        "S16",
    ),
    (
        "the gate's artifact root differing from MLflow's artifact destination",
        _sub(
            "mlflow",
            "--artifacts-destination s3://mlflow-artifacts",
            "--artifacts-destination s3://sovra-mlflow",
        ),
        "S16",
    ),
    (
        "a factory route the client never calls",
        _sub(
            "route_policy",
            '"factory": [',
            '"factory": [\n  ["GET", "/api/2.0/mlflow/experiments/search"],',
        ),
        "S16",
    ),
    (
        "a client call the policy does not allow the factory",
        _sub(
            "mlflow_client",
            'self._call("GET", "/runs/get"',
            'self._call("GET", "/runs/get"); self._call("GET", "/metrics/get-history"',
        ),
        "S16",
    ),
    (
        "the AI Gateway admitted to the admin",
        _sub(
            "route_policy",
            '"admin": [',
            '"admin": [\n  ["POST", "/api/3.0/mlflow/gateway/secrets/create"],',
        ),
        "S16",
    ),
    (
        "MLflow accepting any Host header",
        _sub(
            "mlflow",
            "setting SOVRA_MLFLOW_ALLOWED_HOST mlflow:5000)",
            "setting SOVRA_MLFLOW_ALLOWED_HOST '*')",
        ),
        "S10",
    ),
    (
        "MLflow's security middleware disabled from the environment",
        _sub(
            "compose",
            "  mlflow:\n",
            "  mlflow:\n    environment: {MLFLOW_SERVER_DISABLE_SECURITY_MIDDLEWARE: 'true'}\n",
        ),
        "S10",
    ),
    (
        "a network service without its listening ports in the inventory",
        _sub("inventory", "    listens: {redis: [6379]}\n", ""),
        "S08",
    ),
    (
        "MLflow's security middleware disabled",
        _sub(
            "mlflow",
            '\t--allowed-hosts "$allowed_host" \\\n',
            '\t--allowed-hosts "$allowed_host" --disable-security-middleware \\\n',
        ),
        "S10",
    ),
    (
        "Temporal without client certificates",
        _sub(
            "temporal",
            "TEMPORAL_TLS_REQUIRE_CLIENT_AUTH=true",
            "TEMPORAL_TLS_REQUIRE_CLIENT_AUTH=false",
        ),
        "S10",
    ),
    (
        "a LiteLLM service deployed",
        _sub(
            "compose",
            "\nnetworks:",
            "\n  litellm:\n    image: busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662\n    networks: [control]\n\nnetworks:",
        ),
        "S10",
    ),
    (
        "a network service that does not state TLS",
        _sub(
            "inventory",
            "auth: {method: acl_password, principals: [argilla], tls: false}",
            "auth: {method: acl_password, principals: [argilla]}",
        ),
        "S12",
    ),
    (
        "a plaintext service on a network with a route out",
        _sub("compose", REVIEW_NET, "  review: {}"),
        "S12",
    ),
    (
        "MLflow claimed unreachable though the Factory client speaks HTTP Basic",
        _sub("inventory", "    factory_reachable: true\n", "    factory_reachable: false\n"),
        "S13",
    ),
    (
        "the Factory client loses HTTP Basic but the inventory still says reachable",
        _sub(
            "mlflow_client",
            'headers["Authorization"] = f"Basic {self._basic_value}"',
            'headers["Authorization"] = f"Token {self._basic_value}"',
        ),
        "S13",
    ),
    (
        "Redis argilla ACL without -@dangerous",
        _sub("redis", " -@admin -@dangerous +client", " -@admin +client"),
        "S10",
    ),
    (
        "OpenSearch argilla role with cluster_all",
        _sub(
            "opensearch",
            "cluster_permissions: [cluster_monitor, cluster_composite_ops,",
            "cluster_permissions: [cluster_all, cluster_monitor, cluster_composite_ops,",
        ),
        "S10",
    ),
    (
        "OpenSearch argilla role on every index",
        _sub("opensearch", '- index_patterns: ["rg.*"]', '- index_patterns: ["*"]'),
        "S10",
    ),
    (
        "SeaweedFS master bound to every interface",
        _sub("seaweedfs", "-ip=127.0.0.1 -ip.bind=127.0.0.1", "-ip=0.0.0.0 -ip.bind=0.0.0.0"),
        "S10",
    ),
    (
        "two storage owners on one SeaweedFS instance",
        _sub("compose", '    command: ["factory"]', '    command: ["mlflow"]'),
        "S10",
    ),
    (
        "SeaweedFS gRPC without client certificates",
        _sub("seaweedfs", 'allowed_commonNames = "sovra-seaweedfs-%s"', 'allowed_commonNames = ""'),
        "S10",
    ),
    # FTF-R008-P1b: the front door, the Factory's roles and its images.
    (
        "the front door published on every host interface",
        _sub("compose", '["${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}:8080:8080"]', '["8080:8080"]'),
        "S08",
    ),
    (
        "the API publishes a second port",
        _sub(
            "compose",
            '["${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}:8080:8080"]',
            '["${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}:8080:8080", "${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}:5678:5678"]',
        ),
        "S08",
    ),
    (
        "a store joins the edge network",
        _sub(
            "compose",
            '    networks: [data, control]\n    healthcheck:\n      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen(\'http://127.0.0.1:5000/health\'',
            '    networks: [edge, data, control]\n    healthcheck:\n      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen(\'http://127.0.0.1:5000/health\'',
        ),
        "S08",
    ),
    (
        "the web UI drops off the edge network but still publishes",
        _sub("compose", "    networks: [edge]\n", "    networks: [data]\n"),
        "S08",
    ),
    (
        "a front door that is not in the inventory",
        _sub(
            "inventory",
            "    front_door:\n      port: 3000\n      bind_setting: SOVRA_FRONT_DOOR_ADDRESS\n      bind_default: 127.0.0.1\n      public_url_setting: SOVRA_PUBLIC_WEB_ORIGIN\n",
            "",
        ),
        "S08",
    ),
    (
        "CREATEROLE for a role the inventory does not name",
        _sub(
            "init",
            "may_create_roles factory_migrate\n",
            "may_create_roles factory_migrate\nmay_create_roles argilla\n",
        ),
        "S09",
    ),
    (
        "the API role's connection limit differs from the inventory",
        _sub(
            "factory_migrate",
            "APP_ROLE_CONNECTION_LIMIT = 40\n",
            "APP_ROLE_CONNECTION_LIMIT = 400\n",
        ),
        "S09",
    ),
    (
        "the API runs as a role its migration does not create",
        _sub("inventory", "migration_roles: {sovra_app: 40,", "migration_roles: {sovra_api: 40,"),
        "S09",
    ),
    # FTF-R008-P3c: the restricted roles' attributes and limits.
    (
        "the worker role created with BYPASSRLS",
        _sub(
            "migration0069",
            '"CREATE ROLE sovra_worker WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE "',
            '"CREATE ROLE sovra_worker WITH LOGIN NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE "',
        ),
        "S09",
    ),
    (
        "the upload sweeper's limit differs from the inventory",
        _sub(
            "factory_migrate",
            '("sovra_upload_sweeper", "sovra_db_sovra_upload_sweeper", 2),',
            '("sovra_upload_sweeper", "sovra_db_sovra_upload_sweeper", 20),',
        ),
        "S09",
    ),
    (
        "a third restricted role in the inventory",
        _sub(
            "inventory",
            "sovra_worker: 20, sovra_upload_sweeper: 2}",
            "sovra_worker: 20, sovra_upload_sweeper: 2, sovra_extra: 1}",
        ),
        "S09",
    ),
    (
        "the API role created with BYPASSRLS",
        _sub(
            "migration0001",
            '"NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT"',
            '"NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE INHERIT"',
        ),
        "S09",
    ),
    (
        "a secret reference written into the compose file",
        _sub(
            "compose",
            "SOVRA_OIDC_CLIENT_SECRET_REF: ${SOVRA_OIDC_CLIENT_SECRET_REF:?}",
            "SOVRA_OIDC_CLIENT_SECRET_REF: openbao://sovra/oidc",
        ),
        "S07",
    ),
    (
        "the Factory image from a tagged base",
        _re("dockerfile:factory", r"^FROM python@sha256:[0-9a-f]+$", "FROM python:3.12-slim"),
        "S06",
    ),
    (
        "the training work directory points where the image has no directory",
        _sub(
            "compose",
            "SOVRA_TRAINING_WORK_DIR: /var/lib/sovra/training-work",
            "SOVRA_TRAINING_WORK_DIR: /tmp/work",
        ),
        "S15",
    ),
    (
        "the training work directory not given to the worker's user",
        _sub("dockerfile:factory", "chown 10001:10001 /var/lib/sovra/training-work", "true"),
        "S15",
    ),
    (
        "the Factory image resolves dependencies at build time",
        _sub("dockerfile:factory", "&& uv sync --frozen --no-dev", "&& uv sync --no-dev"),
        "S06",
    ),
    (
        "the Factory image installs the GPU training extra",
        _sub(
            "dockerfile:factory",
            "uv sync --frozen --no-dev --all-packages",
            "uv sync --frozen --no-dev --all-packages --extra axolotl",
        ),
        "S06",
    ),
    (
        "the web image installs without its lockfile",
        _sub("dockerfile:web", "&& pnpm install --frozen-lockfile", "&& pnpm install"),
        "S06",
    ),
    (
        "vLLM by tag",
        _sub(
            "compose",
            "image: vllm/vllm-openai@sha256:cf5b2fdd087eb4f6d261736967cc5cde974bd22ff4df50365f8fa419b6b4c484",
            "image: vllm/vllm-openai:v0.34.0",
        ),
        "S06",
    ),
    # FTF-R008-P1b round 2: the review's unpinned authorization paths and ruling (A)'s conditions.
    (
        "the API connects as the migration owner",
        _sub(
            "compose",
            "      SOVRA_FACTORY_ROLE: api\n      SOVRA_ENVIRONMENT: ${SOVRA_ENVIRONMENT:?set the deployment environment}\n      SOVRA_DATABASE_URL: postgresql+psycopg://sovra_app@",
            "      SOVRA_FACTORY_ROLE: api\n      SOVRA_ENVIRONMENT: ${SOVRA_ENVIRONMENT:?set the deployment environment}\n      SOVRA_DATABASE_URL: postgresql+psycopg://factory_migrate@",
        ),
        "S09",
    ),
    (
        "the API holds the migration owner's secret",
        _sub(
            "compose",
            "      - sovra_db_sovra_app\n      - sovra_oidc_client_secret\n",
            "      - sovra_db_sovra_app\n      - sovra_db_factory_migrate\n      - sovra_oidc_client_secret\n",
        ),
        "S09",
    ),
    (
        "api.sh reads the migration owner's password",
        _sub(
            "factory_api",
            "PGPASSWORD=$(secret sovra_db_sovra_app)",
            "PGPASSWORD=$(secret sovra_db_factory_migrate)",
        ),
        "S09",
    ),
    (
        "a worker reads the migration owner's password",
        _sub(
            "factory_worker",
            "PGPASSWORD=$(secret sovra_db_sovra_worker)",
            "PGPASSWORD=$(secret sovra_db_factory_migrate)",
        ),
        "S09",
    ),
    # FTF-R008-P3c: the workers' own restricted roles.
    (
        "a worker reads the API's password",
        _sub(
            "factory_worker",
            "PGPASSWORD=$(secret sovra_db_sovra_worker)",
            "PGPASSWORD=$(secret sovra_db_sovra_app)",
        ),
        "S09",
    ),
    (
        "the training worker connects as the API's role",
        _sub(
            "compose",
            "      SOVRA_FACTORY_ROLE: training\n      SOVRA_DATABASE_URL: postgresql+psycopg://sovra_worker@",
            "      SOVRA_FACTORY_ROLE: training\n      SOVRA_DATABASE_URL: postgresql+psycopg://sovra_app@",
        ),
        "S09",
    ),
    (
        "the upload sweeper connects as the workers' role",
        _sub(
            "compose",
            "SOVRA_DATABASE_URL: postgresql+psycopg://sovra_upload_sweeper@",
            "SOVRA_DATABASE_URL: postgresql+psycopg://sovra_worker@",
        ),
        "S09",
    ),
    (
        "the upload sweeper reads the workers' password",
        _sub(
            "factory_upload_sweeper",
            "PGPASSWORD=$(secret sovra_db_sovra_upload_sweeper)",
            "PGPASSWORD=$(secret sovra_db_sovra_worker)",
        ),
        "S09",
    ),
    (
        "the orphan sweeper also holds the upload sweeper's password",
        _sub(
            "compose",
            "    secrets: [sovra_db_sovra_worker]\n    tmpfs:",
            "    secrets: [sovra_db_sovra_worker, sovra_db_sovra_upload_sweeper]\n    tmpfs:",
        ),
        "S09",
    ),
    (
        "the evaluation worker connects as the migration owner",
        _sub(
            "compose",
            "      SOVRA_FACTORY_ROLE: evaluation\n      SOVRA_DATABASE_URL: postgresql+psycopg://sovra_worker@",
            "      SOVRA_FACTORY_ROLE: evaluation\n      SOVRA_DATABASE_URL: postgresql+psycopg://factory_migrate@",
        ),
        "S09",
    ),
    (
        "the Factory's MLflow user created as an admin",
        _sub(
            "mlflow",
            'store.create_user("sovra-factory", pw, is_admin=False)',
            'store.create_user("sovra-factory", pw, is_admin=True)',
        ),
        "S10",
    ),
    (
        "the Factory's MLflow user promoted on restart",
        _sub(
            "mlflow",
            'store.update_user("sovra-factory", password=pw, is_admin=False)',
            'store.update_user("sovra-factory", password=pw)',
        ),
        "S10",
    ),
    (
        "vLLM serving without its API key",
        _sub("vllm", "export VLLM_API_KEY\n", "unset VLLM_API_KEY\n"),
        "S14",
    ),
    (
        "vLLM's API key on the command line",
        _sub(
            "vllm",
            "--host 0.0.0.0 --port 8000",
            '--host 0.0.0.0 --port 8000 --api-key "$VLLM_API_KEY"',
        ),
        "S14",
    ),
    (
        "vLLM's empty-key refusal no longer stops the start",
        _sub("vllm", "\texit 1\nfi\nexport VLLM_API_KEY", "\ttrue\nfi\nexport VLLM_API_KEY"),
        "S14",
    ),
    (
        "vLLM's key replaced by a constant before the export",
        _sub("vllm", "fi\nexport VLLM_API_KEY\n", "fi\nVLLM_API_KEY=fixed\nexport VLLM_API_KEY\n"),
        "S14",
    ),
    (
        "vLLM accepting an empty API key",
        _sub("vllm", 'if [ -z "$VLLM_API_KEY" ]; then', "if false; then"),
        "S14",
    ),
    (
        "the API's allowed origin is not the web front door's",
        _sub(
            "compose",
            "SOVRA_OIDC_ALLOWED_ORIGIN: ${SOVRA_PUBLIC_WEB_ORIGIN:?set the web UI origin browsers use}",
            "SOVRA_OIDC_ALLOWED_ORIGIN: ${SOVRA_OIDC_ALLOWED_ORIGIN:?}",
        ),
        "S08",
    ),
    (
        "a third front door",
        _sub(
            "inventory",
            "    compose_services: [training-worker]\n",
            "    compose_services: [training-worker]\n    front_door: {port: 9000, bind_setting: SOVRA_FRONT_DOOR_ADDRESS, bind_default: 127.0.0.1, public_url_setting: SOVRA_PUBLIC_API_URL}\n",
        ),
        "S08",
    ),
    (
        "a front door bound to every interface by default",
        _sub(
            "compose",
            '["${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}:3000:3000"]',
            '["${SOVRA_FRONT_DOOR_ADDRESS:-0.0.0.0}:3000:3000"]',
        ),
        "S08",
    ),
    (
        "a plaintext front door whose stated default is not loopback",
        _sub(
            "inventory",
            "      bind_default: 127.0.0.1\n      public_url_setting: SOVRA_PUBLIC_WEB_ORIGIN",
            "      bind_default: 0.0.0.0\n      public_url_setting: SOVRA_PUBLIC_WEB_ORIGIN",
        ),
        "S12",
    ),
    (
        "a provided dependency nobody declares",
        _sub(
            "inventory", "    declared_by: [SOVRA_INTERNAL_NTP_SERVERS]\n", "    declared_by: []\n"
        ),
        "S11",
    ),
    (
        "a gateway setting the code never reads",
        _sub(
            "inventory",
            "declared_by: [SOVRA_LITELLM_GATEWAY_URL, SOVRA_LITELLM_API_KEY_SECRET_REF]",
            "declared_by: [SOVRA_LITELLM_GATEWAY_URL, SOVRA_LITELLM_CONTROL_PLANE_URL]",
        ),
        "S11",
    ),
    # FTF-R008-P2c-U: the upload store (S19) and its publishing network (S08).
    (
        "the upload store's API identity given Admin",
        _sub(
            "upload_identities",
            '"actions": ["Read:sovra-uploads", "Write:sovra-uploads", "List:sovra-uploads"]',
            '"actions": ["Admin:sovra-uploads", "Read:sovra-uploads", "Write:sovra-uploads", "List:sovra-uploads"]',
        ),
        "S19",
    ),
    (
        "the upload store's reader identity may write",
        _sub(
            "upload_identities",
            '"actions": ["Read:sovra-uploads", "List:sovra-uploads"]',
            '"actions": ["Read:sovra-uploads", "Write:sovra-uploads", "List:sovra-uploads"]',
        ),
        "S19",
    ),
    (
        "the upload store's API identity on every sovra-* bucket",
        _sub(
            "upload_identities",
            '"actions": ["Read:sovra-uploads", "Write:sovra-uploads", "List:sovra-uploads"]',
            '"actions": ["Read:sovra-*", "Write:sovra-*", "List:sovra-*"]',
        ),
        "S19",
    ),
    (
        "the upload store loads a key its declaration does not name",
        _sub(
            "seaweedfs",
            "identities=${identities//@UPLOAD_READER_SECRET_KEY@/$reader_key}",
            "identities=${identities//@UPLOAD_READER_SECRET_KEY@/$api_key}",
        ),
        "S19",
    ),
    (
        "the upload store's identities written by start.sh, not its declaration",
        _sub(
            "seaweedfs",
            "identities=$(cat /etc/sovra/upload-s3-identity.json)",
            "identities=$(cat /tmp/upload-s3-identity.json)",
        ),
        "S19",
    ),
    (
        "the upload store holds every sovra-* bucket",
        _sub("seaweedfs", 'upload) buckets="sovra-uploads" ;;', 'upload) buckets="sovra-*" ;;'),
        "S19",
    ),
    (
        "a Factory identity accepted at the upload door",
        _sub(
            "compose",
            "      - sovra_s3_upload_sweeper_secret_key\n    volumes:\n      - ./seaweedfs/start.sh",
            "      - sovra_s3_upload_sweeper_secret_key\n      - sovra_s3_factory_access_key\n    volumes:\n      - ./seaweedfs/start.sh",
        ),
        "S19",
    ),
    (
        "the upload sweeper's identity given Admin",
        _sub(
            "upload_identities",
            '"actions": ["Read:sovra-uploads", "List:sovra-uploads", "Write:sovra-uploads"]\n',
            '"actions": ["Read:sovra-uploads", "List:sovra-uploads", "Write:sovra-uploads", "Admin:sovra-uploads"]\n',
        ),
        "S19",
    ),
    (
        "the upload sweeper holds the API's upload identity",
        _sub(
            "compose",
            "      - sovra_db_sovra_upload_sweeper\n      - sovra_s3_upload_sweeper_access_key\n      - sovra_s3_upload_sweeper_secret_key\n",
            "      - sovra_db_sovra_upload_sweeper\n      - sovra_s3_upload_api_access_key\n      - sovra_s3_upload_api_secret_key\n",
        ),
        "S19",
    ),
    (
        "the API given the upload reader's key",
        _sub(
            "compose",
            "      - sovra_s3_upload_api_secret_key\n    depends_on:\n      factory-migrate:",
            "      - sovra_s3_upload_api_secret_key\n      - sovra_s3_upload_reader_secret_key\n    depends_on:\n      factory-migrate:",
        ),
        "S19",
    ),
    (
        "the upload store serves plain HTTP",
        _sub("seaweedfs", '\t\t-s3.cert.file="$cert" -s3.key.file="$pkey" \\\n', ""),
        "S19",
    ),
    (
        "the CA's private key copied into the clients' CA volume",
        _sub(
            "script:seaweedfs/tls.sh",
            "cp /tmp/ca.pem /tls/upload-ca/ca.pem\n",
            "cp /tmp/ca.pem /tls/upload-ca/ca.pem\ncp /tmp/ca.key /tls/upload-ca/ca.key\n",
        ),
        "S19",
    ),
    (
        "the upload store's size is unbounded",
        _sub(
            "seaweedfs",
            "-master.volumeSizeLimitMB=512 -volume.max=32 &",
            "-master.volumeSizeLimitMB=512 &",
        ),
        "S19",
    ),
    (
        "the upload store gets egress (its publishing network masquerades)",
        _sub(
            "compose",
            '  upload-edge: {driver_opts: {com.docker.network.bridge.enable_ip_masquerade: "false"}}',
            "  upload-edge: {}",
        ),
        "S08",
    ),
    (
        "the upload store published from the API and web front doors' network",
        _sub("compose", "    networks: [upload, upload-edge]", "    networks: [upload, edge]"),
        "S08",
    ),
    (
        "a worker joins the upload network",
        _re("compose", r"(  training-worker:.*?    networks: \[data, control)\]", r"\1, upload]"),
        "S19",
    ),
    (
        "the web UI's upload origin is not the API's upload endpoint",
        _sub(
            "compose",
            "NEXT_PUBLIC_UPLOAD_ORIGIN: https://seaweedfs-upload:8333",
            "NEXT_PUBLIC_UPLOAD_ORIGIN: https://seaweedfs-upload:443",
        ),
        "S19",
    ),
    (
        "the upload store's CORS rule answers every origin",
        _sub("factory_upload_bucket", '"AllowedOrigins": [origin],', '"AllowedOrigins": ["*"],'),
        "S19",
    ),
    (
        "the upload store's CORS rule allows GET",
        _sub(
            "factory_upload_bucket",
            '"AllowedMethods": ["PUT"],',
            '"AllowedMethods": ["PUT", "GET"],',
        ),
        "S19",
    ),
    (
        "the upload store's CORS rule answers another origin than the API's",
        _sub(
            "compose",
            "      SOVRA_UPLOAD_ALLOWED_ORIGIN: ${SOVRA_PUBLIC_WEB_ORIGIN:?set the web UI origin browsers use}",
            "      SOVRA_UPLOAD_ALLOWED_ORIGIN: ${SOVRA_PUBLIC_UPLOAD_CORS_ORIGIN:?}",
        ),
        "S19",
    ),
    (
        "the boundary does not declare the upload store",
        _re("boundary", r',\n      \{"name": "upload-store"[^\n]*\}', ""),
        "S19",
    ),
    (
        "the boundary declares the upload store on training too",
        _sub(
            "boundary",
            '    "training": [\n',
            '    "training": [\n      {"name": "upload-store", "scheme": "https", "host": "seaweedfs-upload", "port": 8333, "network": "10.231.5.0/24"},\n',
        ),
        "S19",
    ),
    (
        "the API reads the upload key from another secret",
        _sub(
            "factory_api",
            "SOVRA_UPLOAD_S3_ACCESS_KEY=$(secret sovra_s3_upload_api_access_key)",
            "SOVRA_UPLOAD_S3_ACCESS_KEY=$(secret sovra_s3_upload_reader_access_key)",
        ),
        "S19",
    ),
    # S23 (FTF-R008-P3b) the OpenBao snapshot script (tests/integration/openbao_snapshot.py).
    *(
        (label, _sub("script:openbao/snapshot.sh", old, new), "S23")
        for label, old, new in openbao_snapshot.FAULTS
    ),
    (
        "ci.yml uploads the operator's snapshot directory",
        _sub(
            "ci",
            "          path: reports/placement-measure.json\n",
            "          path: |\n            reports/placement-measure.json\n            ~/.sovra/openbao-snapshots/\n",
        ),
        "S23",
    ),
    (
        "ci.yml uploads every snapshot by pattern",
        _sub(
            "ci", "          path: reports/ci-verdict.json\n", "          path: reports/**/*.snap\n"
        ),
        "S23",
    ),
    (
        "compose mounts a snapshot directory into OpenBao",
        _sub(
            "compose",
            "      - openbao_data:/openbao/data\n",
            "      - openbao_data:/openbao/data\n      - ./openbao-snapshots:/snapshots\n",
        ),
        "S23",
    ),
]


def run_static() -> int:
    texts = read_sources()
    errors = check_static(texts)
    if errors:
        print("FAIL static checks:")
        for e in errors:
            print(f"  {e}")
        return 1
    inv = yaml.safe_load(texts["inventory"])
    deferred = [e["id"] for e in inv["entries"] if e["provision"] == "deferred"]
    plaintext = [
        e["id"] + (" (front door)" if e.get("front_door") else "")
        for e in inv["entries"]
        if e["provision"] == "deployed" and (e.get("auth") or {}).get("tls") is False
    ]
    print(f"ok   static: plaintext links, INTERNAL_COMPACT only (S12): {', '.join(plaintext)}")
    print(
        f"ok   static: {len(inv['entries'])} inventory entries match compose; deferred (not deployed): {', '.join(deferred)}"
    )
    missed = 0
    for name, mutate, tag in FAULTS:
        try:
            got = check_static(mutate(texts))
        except AssertionError as exc:
            print(f"FAIL fault '{name}': {exc}")
            missed += 1
            continue
        hit = any(g.startswith(f"{tag}:") for g in got)
        print(
            f"ok   fault '{name}' -> RED ({tag})"
            if hit
            else f"FAIL fault '{name}' not detected; got {got[:2]}"
        )
        missed += 0 if hit else 1
    if check_static(texts):
        print("FAIL clean sources no longer pass after the faults")
        return 1
    missed += gate_verdict_faults()
    missed += envelope_selftest()
    missed += argilla_supervisor_selftest(texts["script:argilla/start.sh"])
    missed += argv_control_selftest()
    if missed:
        print(f"FTF-R008 placement static: {missed} fault(s) not detected")
        return 1
    print(f"ok   static: {len(FAULTS)} faults RED")
    return 0


def run_argv_sampler(
    step: str, secret_value: str, sampler: str | None = None
) -> tuple[int | None, int | None, str]:
    """The P13 sampler and `step` in a PID, mount and /proc namespace of their own (as root, or
    through `sudo -n` on a CI runner), with one mounted secret on a private /run: (samples, hits,
    the output)."""
    with tempfile.TemporaryDirectory(prefix="sovra-argv-") as tmp:
        secrets_dir = Path(tmp) / "secrets"
        secrets_dir.mkdir()
        (secrets_dir / "sovra_db_temporal").write_text(secret_value, encoding="utf-8")
        wrapper = (
            'mount -t tmpfs tmpfs /run && mkdir /run/secrets && cp "$1"/* /run/secrets/ '
            '&& mount -t tmpfs tmpfs /tmp && exec sh -c "$2"'
        )
        launch = [] if os.geteuid() == 0 else ["sudo", "-n"]
        script = (sampler or ARGV_SAMPLER).replace("STEP", step + " || true")
        try:
            run = subprocess.run(
                [*launch, "unshare", "--pid", "--fork", "--mount", "--mount-proc", "sh", "-c"]
                + [wrapper, "wrapper", str(secrets_dir), script],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, None, f"could not run the sampler: {exc}"
        out = (run.stdout + run.stderr).strip()[-300:]
        m = re.search(r"argv_samples=(\d+) argv_hits=(\d+)", run.stdout)
        return (int(m[1]), int(m[2]), out) if m else (None, None, out)


def argv_control_selftest(rounds: int = 3) -> int:
    """S24 (FTF-R008-P2a2b-F3): P13's control is deterministic. Run with the real sampler, the
    control with a secret on its command line is counted every time (it lives until two sampler
    passes have run, not a fixed 30 ms), and the same control without the secret is never counted."""
    missed = 0
    value = secrets.token_urlsafe(18)
    for n in range(rounds):
        samples, hits, out = run_argv_sampler(argv_control(ARGV_CONTROL_SECRET), value)
        ok = bool(samples) and bool(hits)
        print(
            f"{'ok  ' if ok else 'FAIL'} S24 the sampler counts the control's secret (run {n + 1}: {samples} samples, {hits} hits) {'' if ok else out}"
        )
        missed += 0 if ok else 1
    samples, hits, out = run_argv_sampler(argv_control(ARGV_CONTROL_PLAIN), value)
    ok = bool(samples) and hits == 0
    print(
        f"{'ok  ' if ok else 'FAIL'} S24 fault 'the control without the secret' -> RED: {samples} samples, {hits} hits {'' if ok else out}"
    )
    missed += 0 if ok else 1
    return missed + argv_wait_selftest(value) + argv_copies_selftest()


# FTF-R008-P2a2b-F4 (U1): the P13 sampler slowed so that each pass lists /proc and reads the
# command lines 50 ms later. Only a process alive across that whole gap is counted, so a control
# that does not wait for full passes cannot be counted at all, whatever the timing.
ARGV_PASS = """    for p in /proc/[0-9]*; do { tr '\\000' '\\n' < "$p/cmdline"; } 2>/dev/null; echo; done\n"""
ARGV_SLOW_PASS = (
    '    set -- /proc/[0-9]*; sleep 0.05; for p in "$@"; do '
    """{ tr '\\000' '\\n' < "$p/cmdline"; } 2>/dev/null; echo; done\n"""
)


def argv_wait_selftest(value: str) -> int:
    """S24 (FTF-R008-P2a2b-F4, U1): the control's two-pass wait carries the result. Against a
    sampler slowed to about 50 ms between listing /proc and reading it, the real control is still
    counted, while the same control with no wait (0 passes) is not -- so a control whose wait is
    removed turns RED here deterministically. (The old fixed 30 ms control is not asserted here:
    python's start-up plus 30 ms sits at the 50 ms gap, so under heavy load it is sometimes
    counted, which would fail a correct tree.)"""
    missed = 0
    if ARGV_SAMPLER.count(ARGV_PASS) != 1:
        print("FAIL S24 the sampler's pass loop is not where the slowed copy expects it")
        return 1
    slow = ARGV_SAMPLER.replace(ARGV_PASS, ARGV_SLOW_PASS)
    for label, step, want_hit in (
        ("the control (two passes)", argv_control(ARGV_CONTROL_SECRET), True),
        ("the control with no wait (0 passes)", argv_control(ARGV_CONTROL_SECRET, passes=0), False),
    ):
        samples, hits, out = run_argv_sampler(step, value, slow)
        ok = bool(samples) and (bool(hits) if want_hit else hits == 0)
        verdict = "counted" if want_hit else "missed (the wait removed -> RED)"
        print(
            f"{'ok  ' if ok else 'FAIL'} S24 slow sampler: {label} {verdict}: "
            f"{samples} samples, {hits} hits {'' if ok else out}"
        )
        missed += 0 if ok else 1
    return missed


ARGV_COPY_PATH = "tests/integration/test_internal_production.py"


def argv_copies_selftest() -> int:
    """S24 (FTF-R008-P2a2b-F4, U2): test_internal_production.py's argv_control and its control
    arguments are byte for byte this file's (each file selects its own CI job, so the copy is kept
    and compared rather than moved to a helper no job block names)."""
    import ast

    def parts(path: Path) -> dict[str, str]:
        text = path.read_text(encoding="utf-8")
        found: dict[str, str] = {}
        for node in ast.parse(text).body:
            if isinstance(node, ast.FunctionDef) and node.name == "argv_control":
                found[node.name] = ast.get_source_segment(text, node) or ""
            elif isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name) and target.id.startswith("ARGV_CONTROL_"):
                    found[target.id] = ast.get_source_segment(text, node) or ""
        return found

    here = parts(Path(__file__))
    # The repository path below is load-bearing twice: it locates the copy, and its literal is
    # what makes ci_gate_step.decide run this static step when only the production file changes.
    there = parts(Path(__file__).resolve().parents[2] / ARGV_COPY_PATH)
    names = ("argv_control", "ARGV_CONTROL_SECRET", "ARGV_CONTROL_PLAIN")
    differ = [n for n in names if not here.get(n) or here.get(n) != there.get(n)]
    print(
        f"{'ok  ' if not differ else 'FAIL'} S24 {ARGV_COPY_PATH}'s "
        f"control is byte for byte this file's {differ or ''}"
    )
    return 1 if differ else 0


def argilla_supervisor_selftest(start: str) -> int:
    """S22 (FTF-R008-P3a): the compact start script's supervisor, run against a stand-in child,
    keeps every form of every store password and the session key out of stdout and stderr (whole,
    split at every offset, unterminated), forwards SIGTERM, SIGINT and SIGHUP and keeps the exit
    status; its filter cut or its hold-back shortened is RED."""
    from argilla_log_redaction import behaviour_findings, program_faults, supervisor_program

    program = supervisor_program(start) or ""
    found = behaviour_findings(program, "S22")
    print(f"{'ok  ' if not found else 'FAIL'} S22 the Argilla supervisor's behaviour {found}")
    missed = 1 if found else 0
    for label, hit in program_faults(
        program,
        "S22",
        (
            "the filter cut",
            "the hold-back one byte short (longest - 2)",
            "no one-byte hold-back (range stop 1)",
            "the PID-1 SIGKILL escalation after 600 s, not 10 s (P3a-A2)",
        ),
    ):
        print(f"ok   fault '{label}' -> RED (S22)" if hit else f"FAIL fault '{label}' not detected")
        missed += 0 if hit else 1
    return missed


def gate_verdict_faults() -> int:
    """FTF-R008-P1-F2: the live gate judgement is green on a gated server and RED on each way a
    server or the probe can fail it."""
    rows = [
        {
            "method": "GET",
            "rule": "/health",
            "class": "admin",
            "none": [200, ""],
            "factory": [200, ""],
            "admin": [200, ""],
        },
        {
            "method": "POST",
            "rule": "/api/2.0/mlflow/runs/create",
            "class": "factory",
            "none": [401, "unauthenticated"],
            "factory": [400, ""],
            "admin": [400, ""],
        },
        {
            "method": "GET",
            "rule": "/get-artifact",
            "class": "admin",
            "none": [401, "unauthenticated"],
            "factory": [403, "denied"],
            "admin": [404, ""],
        },
        {
            "method": "POST",
            "rule": "/api/3.0/mlflow/gateway/secrets/create",
            "class": "deny",
            "none": [401, "unauthenticated"],
            "factory": [403, "denied"],
            "admin": [403, "denied"],
        },
    ]
    routes = [[r["method"], r["rule"]] for r in rows]
    clean: dict[str, Any] = {
        "served": routes,
        "classified": routes,
        "rows": rows,
        "attack": {
            "s3": [400, "refused"],
            "mlflow-artifacts": [400, "refused"],
            "runs": [400, "refused"],
            "s3-with-run": [400, "refused"],
        },
        "reads": {"get-artifact": [403, "denied", False]},
        "artifact_location": [400, "refused"],
        "gateway": {"factory": [403, "denied"], "admin": [403, "denied"]},
        "legit": {
            "own run": [200, ""],
            "own bucket": [200, ""],
            "own run, foreign run_id": [400, "refused"],
        },
        "factory_fields": {
            **{f"GET /api/2.0/mlflow/r{i}": ["name"] for i in range(10)},
            "POST /api/2.0/mlflow/experiments/create": [
                "artifactLocation",
                "artifact_location",
                "name",
                "tags",
            ],
            "POST /api/2.0/mlflow/model-versions/create": [
                "modelId",
                "model_id",
                "name",
                "runId",
                "runLink",
                "run_id",
                "run_link",
                "source",
            ],
        },
        "variants": dict(GATE_VARIANTS),
        "factory_bucket_served": [500, False],
    }

    def out(g: dict[str, Any]) -> str:
        return "gate=" + json.dumps(g)

    def alter(**kv: Any) -> dict[str, Any]:
        changed = json.loads(json.dumps(clean))
        for path, value in kv.items():
            node = changed
            *keys, last = path.split(".")
            for k in keys:
                node = node[int(k)] if k.isdigit() else node[k]
            node[int(last) if last.isdigit() else last] = value
        return changed

    if not all(mlflow_gate_verdict(out(clean)).values()):
        print("FAIL gate verdict: a gated server is not green")
        return 1
    faults = {
        "a served route the policy does not classify": out(
            alter(served=[*routes, ["GET", "/api/9.9/new"]])
        ),
        "a classified route the server no longer serves": out(
            alter(classified=[*routes, ["GET", "/api/9.9/old"]])
        ),
        "no credential answered": out(alter(**{"rows.1.none": [400, ""]})),
        "the factory let through on an admin route": out(alter(**{"rows.2.factory": [404, ""]})),
        "the factory denied its own route": out(alter(**{"rows.1.factory": [403, "denied"]})),
        "the admin let through on a denied route": out(alter(**{"rows.3.admin": [400, ""]})),
        "the admin denied an admin route": out(alter(**{"rows.2.admin": [403, "denied"]})),
        "a foreign s3:// source accepted": out(alter(**{"attack.s3": [200, ""]})),
        "the foreign bytes read back": out(alter(**{"reads.get-artifact": [200, "", True]})),
        "a foreign artifact_location accepted": out(alter(artifact_location=[200, ""])),
        "the gateway secret store open to the admin": out(alter(**{"gateway.admin": [200, ""]})),
        "the factory's own run refused": out(alter(**{"legit.own run": [400, "refused"]})),
        "another run's id accepted for the own source": out(
            alter(**{"legit.own run, foreign run_id": [200, ""]})
        ),
        "a factory route gaining a location field": out(
            alter(
                factory_fields={
                    **clean["factory_fields"],
                    "GET /api/2.0/mlflow/r0": ["name", "artifact_uri"],
                }
            )
        ),
        "the factory routes' request messages not read": out(alter(factory_fields={})),
        "a factory route gaining a camelCase location field": out(
            alter(
                factory_fields={
                    **clean["factory_fields"],
                    "GET /api/2.0/mlflow/r1": ["name", "artifactUri"],
                }
            )
        ),
        "an artifactLocation alias accepted": out(
            alter(variants={**GATE_VARIANTS, "artifactLocation": [200, ""]})
        ),
        "a runLink alias accepted": out(alter(variants={**GATE_VARIANTS, "runLink": [200, ""]})),
        "a lower-case post let through": out(alter(variants={**GATE_VARIANTS, "post": [400, ""]})),
        "a Factory-bucket source with a foreign run_id accepted": out(
            alter(variants={**GATE_VARIANTS, "bucket with foreign run_id": [200, ""]})
        ),
        "the variants not probed": out(alter(variants={})),
        "a Factory-bucket source served back by MLflow": out(
            alter(factory_bucket_served=[200, True])
        ),
        "probe did not report": "Traceback: setup -> 403",
    }
    missed = 0
    for name, text in faults.items():
        red = not all(mlflow_gate_verdict(text).values())
        print(
            f"ok   gate-verdict fault '{name}' -> RED"
            if red
            else f"FAIL gate-verdict fault '{name}' not detected"
        )
        missed += 0 if red else 1
    return missed


# -- live ----------------------------------------------------------------------------------------

PROJECT = "sovra-internal"
PY = "python@sha256:d1053354624536b044162aaab1e418bd000ea35184fb1ae098ab3166b1072e72"
PG = "postgres@sha256:075f7ba66bc9b3ce7d6b8b635208ff61cd7cf1a67d71ec530eec5d7ae0cbe571"
REDIS = "redis@sha256:9907ac0c435717b4d95697cb4d0ce77d100b1d21269a01a0ce66f27335184c38"
OPENSEARCH = "opensearchproject/opensearch@sha256:72fe2fc84be8295906b8efca020b46c58ed45c8da60cd9b8b49e1991e38e89a4"
ADMIN_TOOLS = (
    "temporalio/admin-tools@sha256:63fdd51071c1ae5abcb96df309607905ad47ab9e656b9e58d22be91b20fd4820"
)
SECRET_VARS = sorted(
    set(re.findall(r"environment: (SOVRA_[A-Z0-9_]+)\}", COMPOSE.read_text(encoding="utf-8")))
)
# The deployment's non-secret settings: the organization's identity provider and LiteLLM are
# provided, not deployed, so they are named here (unreachable on purpose: nothing in these probes
# signs in or routes a model call). Secret *references* are names, never values.
SETTINGS = {
    "SOVRA_ENVIRONMENT": "staging",
    "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://sovra/factory-db",
    # FTF-H027-P3b: declared on `gateway` in the test's operator manifest (never called here).
    "SOVRA_LITELLM_GATEWAY_URL": "http://10.231.1.250:4000",
    "SOVRA_LITELLM_API_KEY_SECRET_REF": "openbao://sovra/litellm",
    "SOVRA_PRIVACY_POLICY": "standard",
    "SOVRA_TLS_VERIFY": "true",
    "SOVRA_MAX_TRAINING_BUDGET_USD": "100",
    "SOVRA_OIDC_ISSUER": "http://idp.invalid",
    "SOVRA_OIDC_CLIENT_ID": "sovra-factory",
    "SOVRA_OIDC_CLIENT_SECRET_REF": "openbao://sovra/oidc-client",
    "SOVRA_OIDC_REDIRECT_URI": "http://127.0.0.1:8080/auth/oidc/callback",
    "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": "http://idp.invalid/authorize",
    # FTF-H027-P3b: declared on `identity` in the test's operator manifest (never called here).
    "SOVRA_OIDC_TOKEN_ENDPOINT": "http://10.231.1.250:8080/token",
    "SOVRA_OIDC_JWKS_URI": "http://10.231.1.250:8080/jwks",
    "SOVRA_PUBLIC_WEB_ORIGIN": "http://127.0.0.1:3000",
    "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "openbao://sovra/session-signing",
    "SOVRA_PUBLIC_API_URL": "http://127.0.0.1:8080",
    # FTF-0809-P3: the orphan sweeper is configured (one organization), so it is healthy and
    # `up --wait` waits for it like every other service; unconfigured it reports unhealthy
    # (tests/integration/test_ftf_0809_p3_sweeper_service.py proves both).
    "SOVRA_SWEEP_ORGANIZATIONS": "0b0c0d0e-1111-4111-8111-0809c3c3c3c3",
}
_live_failures: list[str] = []


def live_check(tag: str, label: str, ok: object, detail: object = "") -> None:
    print(
        f"[{'PASS' if ok else 'FAIL'}] {tag}: {label}" + ("" if ok else f" -- {detail}"), flush=True
    )
    if not ok:
        _live_failures.append(f"{tag}: {label}")


def sh(
    args: list[str], env: dict[str, str] | None = None, timeout: int = 900, inp: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, capture_output=True, text=True, env=env, timeout=timeout, input=inp, check=False
    )


def compose(
    env: dict[str, str], *args: str, timeout: int = 1800
) -> subprocess.CompletedProcess[str]:
    return sh(
        ["docker", "compose", "-p", PROJECT, "-f", str(COMPOSE), *args], env=env, timeout=timeout
    )


_LISTENERS = r"""
import sys
ports = set()
for name in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        rows = open(name).read().splitlines()[1:]
    except OSError:
        continue
    for row in rows:
        f = row.split()
        addr, port = f[1].split(":")
        if f[3] != "0A":
            continue
        v4 = addr[-8:] if len(addr) == 8 or addr[:24] == "0000000000000000FFFF0000" else ""
        if (v4 and v4.endswith("7F")) or addr == "00000000000000000000000001000000":
            continue  # 127.0.0.0/8 (Docker's DNS on 127.0.0.11 too) or ::1: not reachable from outside
        ports.add(int(port, 16))
print(" ".join(str(p) for p in sorted(ports)))
"""


def running_containers(env: dict[str, str]) -> dict[str, str]:
    """{compose service: container id} for every running container of the placement."""
    out = compose(env, "ps", "--format", "json")
    found: dict[str, str] = {}
    for line in out.stdout.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        for r in row if isinstance(row, list) else [row]:
            if r.get("State") == "running":
                found[r["Service"]] = r["ID"]
    return found


def container_listeners(cid: str) -> list[int]:
    """TCP ports the container listens on, not loopback-only, read inside its network namespace."""
    out = sh(
        ["docker", "run", "--rm", "--network", f"container:{cid}", PY, "python3", "-c", _LISTENERS]
    )
    return [int(p) for p in out.stdout.split()]


def container_addresses(cid: str) -> dict[str, str]:
    out = sh(["docker", "inspect", "--format", "{{json .NetworkSettings.Networks}}", cid])
    nets = json.loads(out.stdout or "{}")
    found = {}
    for name, n in nets.items():
        for key in ("IPAddress", "GlobalIPv6Address"):
            if n.get(key):
                found[f"{name}{'' if key == 'IPAddress' else '/v6'}"] = n[key]
    return found


def network_options(env: dict[str, str]) -> dict[str, tuple[object, object, object]]:
    found = {}
    for n in ("edge", "data", "control", "review", "secrets", "upload"):
        out = sh(["docker", "network", "inspect", f"{PROJECT}_{n}"])
        info = (json.loads(out.stdout or "[]") or [{}])[0]
        found[f"{PROJECT}_{n}"] = (
            info.get("Internal"),
            (info.get("Options") or {}).get("com.docker.network.bridge.gateway_mode_ipv4"),
            info.get("EnableIPv6"),
        )
    return found


def refuses_without_client_cert(ip: str, port: int) -> bool:
    """A TLS client with no certificate gets no gRPC answer (mutual TLS required)."""
    import socket
    import ssl

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.set_alpn_protocols(["h2"])
    try:
        with socket.create_connection((ip, port), timeout=3) as raw:
            with ctx.wrap_socket(raw) as conn:
                conn.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n")
                return conn.recv(64) == b""
    except (ssl.SSLError, OSError):
        return True


def isolation_control() -> tuple[bool | None, bool | None]:
    """Reach a listener from the host on an internal network, then on an isolated internal one."""
    import socket

    results: list[bool | None] = []
    for name, opts in (
        ("sovra-p09-plain", []),
        ("sovra-p09-isolated", ["-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated"]),
    ):
        sh(["docker", "rm", "-f", name])
        sh(["docker", "network", "rm", name])
        try:
            if sh(["docker", "network", "create", "--internal", *opts, name]).returncode != 0:
                results.append(None)
                continue
            sh(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    name,
                    "--network",
                    name,
                    PY,
                    "python3",
                    "-m",
                    "http.server",
                    "8765",
                ]
            )
            ip = sh(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                    name,
                ]
            ).stdout.strip()
            # wait until the listener is up inside the network before judging the host's view
            ready = sh(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    name,
                    PY,
                    "python3",
                    "-c",
                    "import socket,time,sys\nfor _ in range(30):\n    try:\n        socket.create_connection((sys.argv[1], 8765), 2); sys.exit(0)\n    except OSError: time.sleep(1)\nsys.exit(1)",
                    ip,
                ]
            )
            if ready.returncode != 0 or not ip:
                results.append(None)
                continue
            try:
                with socket.create_connection((ip, 8765), timeout=2):
                    results.append(True)
            except OSError:
                results.append(False)
        finally:
            sh(["docker", "rm", "-f", name])
            sh(["docker", "network", "rm", name])
    return results[0], results[1]


GATE_PROBE = ROOT / "tests/integration/placement_mlflow_gate_probe.py"
# The factory routes' request fields that carry a source or location, read from MLflow 3.18.0's own
# request messages under both spellings MLflow parses (proto name and camelCase json_name): exactly
# the ones the gate checks. A release adding one turns P04 red.
LOCATION_FIELD = re.compile(r"source|location|link|uri|path|model_?id|artifact", re.IGNORECASE)
GATE_CHECKED_FIELDS = {
    "POST /api/2.0/mlflow/experiments/create": ["artifactLocation", "artifact_location"],
    "POST /api/2.0/mlflow/model-versions/create": [
        "modelId",
        "model_id",
        "runLink",
        "run_link",
        "source",
    ],
}
# Each variant of the attack and the status the gate must give it.
GATE_VARIANTS = {
    "artifactLocation": [400, "refused"],
    "modelId": [400, "refused"],
    "runLink": [400, "refused"],
    "runId alias": [400, "refused"],
    "post": [403, "denied"],
    "Post": [403, "denied"],
    "bucket with foreign run_id": [400, "refused"],
}
FACTORY_ROUTE_COUNT = 12


def mlflow_gate_verdict(out: str) -> dict[str, bool]:
    """FTF-R008-P1-F2: judge the gate probe's output (pure, so a fault can be shown on it)."""
    g = None
    for line in out.splitlines():
        if line.startswith("gate="):
            g = json.loads(line[len("gate=") :])
    if g is None:
        return {"the probe ran and reported": False}
    served = {tuple(r) for r in g["served"]}
    classified = {tuple(r) for r in g["classified"]}
    rows = g["rows"]

    def denied(cell: list[Any]) -> bool:
        return cell[1] == "denied" and cell[0] == 403

    fields = g.get("factory_fields") or {}
    located = {
        route: sorted(f for f in names if LOCATION_FIELD.search(f))
        for route, names in fields.items()
    }
    located = {route: names for route, names in located.items() if names}
    bucket = g.get("factory_bucket_served") or [0, True]
    return {
        "MLflow answers through the gate (its header on unauthenticated replies)": any(
            r["none"][1] == "unauthenticated" for r in rows
        ),
        "every factory route's MLflow request message is read; only the gate-checked ones carry "
        "a source or location": len(fields) == FACTORY_ROUTE_COUNT
        and located == GATE_CHECKED_FIELDS,
        "a Factory-bucket source is never served back by MLflow": bucket[1] is False,
        "the image serves exactly the routes the policy classifies": bool(served)
        and served == classified,
        "every classified route is probed": {(r["method"], r["rule"]) for r in rows} == classified,
        "no credential: 401 from the gate on every route but /health": all(
            (r["rule"] == "/health") or (r["none"][0] == 401 and r["none"][1] == "unauthenticated")
            for r in rows
        ),
        "sovra-factory: its own routes pass, every other route 403 from the gate": all(
            denied(r["factory"]) == (r["class"] != "factory")
            for r in rows
            if r["rule"] != "/health"
        ),
        "the admin: operator routes pass, the denied families 403 from the gate": all(
            denied(r["admin"]) == (r["class"] == "deny") for r in rows if r["rule"] != "/health"
        ),
        "an attacker-owned model version with a foreign source is refused (400)": bool(g["attack"])
        and all(v == [400, "refused"] for v in g["attack"].values()),
        "every spelling, method-case and foreign-run variant of the attack is refused": g.get(
            "variants"
        )
        == GATE_VARIANTS,
        "the foreign artifact is never read back": bool(g["reads"])
        and all(v[0] in (401, 403, 404) and not v[2] for v in g["reads"].values()),
        "a foreign artifact_location is refused (400)": g["artifact_location"] == [400, "refused"],
        "the AI Gateway's secret store is refused to the factory and the admin": g["gateway"]
        == {"factory": [403, "denied"], "admin": [403, "denied"]},
        "the factory's own run and own bucket are accepted; another run's id is not": g["legit"]
        == {
            "own run": [200, ""],
            "own bucket": [200, ""],
            "own run, foreign run_id": [400, "refused"],
        },
    }


def run_in(
    network: str,
    image: str,
    env: dict[str, str],
    script: list[str],
    volumes: tuple[str, ...] = (),
    user: str | None = None,
    entrypoint: str | None = None,
) -> str:
    args = ["docker", "run", "--rm", "--network", f"{PROJECT}_{network}"]
    for k, v in env.items():
        args += ["-e", f"{k}={v}"]
    for vol in volumes:
        args += ["-v", vol]
    if user:
        args += ["--user", user]
    if entrypoint is not None:
        args += ["--entrypoint", entrypoint]
    out = sh([*args, image, *script], timeout=300)
    return (out.stdout + out.stderr).strip()


# -- P16 (FTF-R008-P2c-MA): the compact profile measured against its declared envelope ------------

MEASURE_REPORT = ROOT / "reports" / "placement-measure.json"
METRICS = ("cpu_percent", "memory_mib", "connections")
LOAD_SECONDS = 30
LOAD_CLIENTS = 8
_UNITS = {
    "b": 1 / 1048576,
    "kib": 1 / 1024,
    "kb": 1 / 1024,
    "mib": 1,
    "mb": 1,
    "gib": 1024,
    "gb": 1024,
}

# Established TCP connections in a container's network namespace (both ends of a connection inside
# it count once each).
_ESTABLISHED = r"""
n = 0
for name in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        rows = open(name).read().splitlines()[1:]
    except OSError:
        continue
    n += sum(1 for row in rows if row.split()[3] == "01")
print(n)
"""


def memory_mib(usage: str) -> float:
    """`docker stats` MemUsage ("123.4MiB / 7.7GiB") -> the used part in MiB."""
    m = re.match(r"^\s*([0-9.]+)\s*([A-Za-z]+)\s*/", usage or "")
    if not m or m.group(2).lower() not in _UNITS:
        raise ValueError(f"unreadable memory usage {usage!r}")
    return round(float(m.group(1)) * _UNITS[m.group(2).lower()], 3)


def cpu_percent(text: str) -> float:
    m = re.match(r"^\s*([0-9.]+)%\s*$", text or "")
    if not m:
        raise ValueError(f"unreadable CPU {text!r}")
    return float(m.group(1))


def envelope_breaches(
    measured: dict[str, dict[str, dict[str, Any]]], envelope: dict[str, dict[str, Any]]
) -> list[str]:
    """Every value above its declared ceiling, in either phase; a service or metric with no
    measurement is a breach too (fail closed). A value equal to its ceiling is within it."""
    breaches = []
    for service, ceiling in sorted(envelope.items()):
        for phase in ("idle", "load"):
            got = (measured.get(phase) or {}).get(service)
            if not got:
                breaches.append(f"{service} {phase}: not measured")
                continue
            for metric in METRICS:
                value = got.get(metric)
                if not isinstance(value, int | float) or isinstance(value, bool):
                    breaches.append(f"{service} {phase} {metric}: not measured")
                elif value > ceiling[metric]:
                    breaches.append(f"{service} {phase} {metric} {value} > {ceiling[metric]}")
    return breaches


def envelope_selftest() -> int:
    """Static (FTF-R008-P2c-MA, P16): the measured values' parsing and the envelope comparison,
    each fault shown RED."""
    envelope = {"postgres": {"cpu_percent": 200, "memory_mib": 1024, "connections": 200}}
    within = {"cpu_percent": 3.5, "memory_mib": 80.0, "connections": 12}
    good = {"idle": {"postgres": dict(within)}, "load": {"postgres": dict(within)}}
    missed = 0

    def expect(label: str, ok: bool) -> None:
        nonlocal missed
        print(f"{'ok  ' if ok else 'FAIL'} {label}")
        missed += 0 if ok else 1

    expect("P16 a service within its envelope: no breach", envelope_breaches(good, envelope) == [])
    edge = {
        p: {"postgres": {"cpu_percent": 200, "memory_mib": 1024, "connections": 200}}
        for p in ("idle", "load")
    }
    expect("P16 a value equal to its ceiling is within it", envelope_breaches(edge, envelope) == [])
    expect(
        "P16 docker stats units: 1.5GiB, 512KiB, 0B, 12.5MiB",
        [memory_mib(u) for u in ("1.5GiB / 7GiB", "512KiB / 7GiB", "0B / 0B", "12.5MiB / 1GiB")]
        == [1536.0, 0.5, 0.0, 12.5]
        and cpu_percent("123.45%") == 123.45,
    )
    for label, mutate in (
        (
            "CPU above its ceiling under load",
            lambda m: m["load"]["postgres"].update(cpu_percent=200.01),
        ),
        (
            "memory above its ceiling at idle",
            lambda m: m["idle"]["postgres"].update(memory_mib=1025),
        ),
        (
            "connections above their ceiling under load",
            lambda m: m["load"]["postgres"].update(connections=201),
        ),
        ("a service not measured under load", lambda m: m["load"].pop("postgres")),
        ("a metric not measured", lambda m: m["idle"]["postgres"].pop("connections")),
        ("a metric read as text", lambda m: m["idle"]["postgres"].update(memory_mib="80MiB")),
        (
            "a connection reading missing (None)",
            lambda m: m["load"]["postgres"].update(connections=None),
        ),
    ):
        faulty = json.loads(json.dumps(good))
        mutate(faulty)
        expect(f"fault '{label}' -> RED (P16)", bool(envelope_breaches(faulty, envelope)))
    expect(
        "P16 a probe that printed no count reads None, never 0",
        connection_count("") is None
        and connection_count("err") is None
        and connection_count("7\n") == 7,
    )
    merged: dict[str, dict[str, Any]] = {}
    _merge_max(merged, {"postgres": {"connections": 3}})
    _merge_max(merged, {"postgres": {"connections": None}})
    _merge_max(merged, {"postgres": {"connections": 9}})
    expect(
        "P16 a missing reading in any sample stays missing (None) after the max",
        merged["postgres"]["connections"] is None,
    )
    for label, bad in (("memory", "lots"), ("cpu", "12")):
        try:
            memory_mib(bad) if label == "memory" else cpu_percent(bad)
            expect(f"fault 'unreadable {label} reading' -> RED (P16)", False)
        except ValueError:
            expect(f"fault 'unreadable {label} reading' -> RED (P16)", True)
    return missed


def declared_envelope() -> dict[str, dict[str, Any]]:
    inv = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    return {s: v for e in inv["entries"] for s, v in (e.get("envelope") or {}).items()}


def stats_sample(targets: dict[str, str]) -> dict[str, dict[str, float]]:
    """One `docker stats` reading of every target: {service: {cpu_percent, memory_mib}}."""
    out = sh(
        ["docker", "stats", "--no-stream", "--format", "{{json .}}", *targets.values()], timeout=120
    )
    by_id = {}
    for line in out.stdout.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        by_id[str(row.get("ID", ""))[:12]] = row
    found = {}
    for service, cid in targets.items():
        row = by_id.get(cid[:12])
        if row:
            found[service] = {
                "cpu_percent": cpu_percent(row.get("CPUPerc", "")),
                "memory_mib": memory_mib(row.get("MemUsage", "")),
            }
    return found


def connection_counts(targets: dict[str, str]) -> dict[str, int | None]:
    """Established TCP connections in each target's network namespace, read from a probe container
    that joins it (no tool is needed in the service's own image)."""
    from concurrent.futures import ThreadPoolExecutor

    def one(cid: str) -> int | None:
        out = sh(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                f"container:{cid}",
                PY,
                "python3",
                "-c",
                _ESTABLISHED,
            ],
            timeout=120,
        )
        return connection_count(out.stdout)

    with ThreadPoolExecutor(max_workers=6) as pool:
        return dict(zip(targets, pool.map(one, targets.values()), strict=True))


def connection_count(stdout: str) -> int | None:
    """The probe's count, or None when it printed none: a missing reading is never 0."""
    text = stdout.strip()
    return int(text) if text.isdigit() else None


def _merge_max(into: dict[str, dict[str, Any]], sample: dict[str, dict[str, Any]]) -> None:
    """The maximum per metric; a missing reading (None) in any sample stays None (a breach)."""
    for service, values in sample.items():
        slot = into.setdefault(service, {})
        for metric, value in values.items():
            if metric in slot and slot[metric] is None:
                continue
            slot[metric] = None if value is None else max(slot.get(metric, value), value)


def smoke_load(stop: Any, tally: dict[str, int]) -> None:
    """P10's front-door calls, over and over until `stop` is set: the web UI at /, the API's
    OpenAPI document, and a tenant route refused without a session."""
    import urllib.error
    import urllib.request

    urls = (
        "http://127.0.0.1:3000/",
        "http://127.0.0.1:8080/openapi.json",
        "http://127.0.0.1:8080/api/v1/organizations/00000000-0000-4000-8000-000000000001/projects",
    )
    i = 0
    while not stop.is_set():
        url = urls[i % len(urls)]
        i += 1
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                r.read()
                key = str(r.status)
        except urllib.error.HTTPError as e:
            key = str(e.code)
        except OSError as e:
            key = type(e).__name__
        tally[key] = tally.get(key, 0) + 1


def measure_live(env: dict[str, str]) -> None:
    """P16 (FTF-R008-P2c-MA): every enveloped service's CPU, memory and established connections at
    idle and under the API smoke load, written raw to reports/placement-measure.json (CI uploads it),
    and RED when any value exceeds the declared envelope."""
    import threading
    import time

    envelope = declared_envelope()
    running = running_containers(env)
    targets = {s: running[s] for s in envelope if s in running}
    measured: dict[str, dict[str, dict[str, float]]] = {"idle": {}, "load": {}}
    samples: dict[str, list[Any]] = {"idle": [], "load": []}
    time.sleep(20)  # settle after the checks before
    for _ in range(3):
        sample = stats_sample(targets)
        samples["idle"].append(sample)
        _merge_max(measured["idle"], sample)
    conns = connection_counts(targets)
    samples["idle"].append({"connections": conns})
    _merge_max(measured["idle"], {s: {"connections": n} for s, n in conns.items()})
    stop = threading.Event()
    tallies: list[dict[str, int]] = [{} for _ in range(LOAD_CLIENTS)]
    clients = [
        threading.Thread(target=smoke_load, args=(stop, tally), daemon=True) for tally in tallies
    ]
    began = time.monotonic()
    for c in clients:
        c.start()
    time.sleep(5)
    conns = connection_counts(targets)
    samples["load"].append({"connections": conns})
    _merge_max(measured["load"], {s: {"connections": n} for s, n in conns.items()})
    while time.monotonic() - began < LOAD_SECONDS:
        sample = stats_sample(targets)
        samples["load"].append(sample)
        _merge_max(measured["load"], sample)
    stop.set()
    for c in clients:
        c.join(timeout=30)
    load: dict[str, int] = {}
    for tally in tallies:
        for key, n in tally.items():
            load[key] = load.get(key, 0) + n
    breaches = envelope_breaches(measured, envelope)
    MEASURE_REPORT.parent.mkdir(parents=True, exist_ok=True)
    MEASURE_REPORT.write_text(
        json.dumps(
            {
                "profile": "INTERNAL_COMPACT",
                "load": {"clients": LOAD_CLIENTS, "seconds": LOAD_SECONDS, "answers": load},
                "envelope": envelope,
                "measured": measured,
                "samples": samples,
                "breaches": breaches,
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    print(
        f"info P16 measured (max per phase) -> {MEASURE_REPORT.relative_to(ROOT)}: {json.dumps(measured, sort_keys=True)}",
        flush=True,
    )
    live_check(
        "P16",
        f"every enveloped service ran and was measured at idle and under the API smoke load ({len(envelope)} services)",
        set(targets) == set(envelope)
        and all(
            set(measured[p].get(s, {})) == set(METRICS) for p in ("idle", "load") for s in envelope
        ),
        {"not running": sorted(set(envelope) - set(targets)), "measured": measured},
    )
    live_check(
        "P16",
        f"the smoke load ran ({LOAD_CLIENTS} clients, {LOAD_SECONDS}s) and the front doors answered it (200 and 401 only)",
        sum(load.values()) >= LOAD_CLIENTS and set(load) <= {"200", "401"},
        load,
    )
    live_check("P16", "no measured value exceeds the declared envelope", not breaches, breaches)
    # The check on these very measurements, each ceiling just below a measured value: RED.
    tight = json.loads(json.dumps(envelope))
    for service in tight:
        got = measured["load"].get(service) or {}
        if "memory_mib" in got:
            tight[service]["memory_mib"] = max(int(got["memory_mib"]) - 1, 0)
            break
    live_check(
        "P16",
        "fault 'a memory ceiling just below its measured use' -> RED on the live measurements",
        any("memory_mib" in b for b in envelope_breaches(measured, tight)),
        tight,
    )


def live(secrets_env: dict[str, str]) -> None:
    env = {**os.environ, **secrets_env, **SETTINGS}

    # P01 Postgres
    pg = {
        "MLFLOW_PW": secrets_env["SOVRA_DB_MLFLOW_PASSWORD"],
        "SU_PW": secrets_env["SOVRA_DB_SUPERUSER_PASSWORD"],
    }
    out = run_in(
        "data",
        PG,
        pg,
        [
            "sh",
            "-c",
            # The password travels in PGPASSWORD, never in a connection URL.
            'q(){ PGPASSWORD="$3" psql -h postgres -p 5432 -U "$1" -d "$2" -w -Atc "select current_user" 2>&1 | tail -n 1; }; '
            'echo "own=$(q mlflow mlflow "$MLFLOW_PW")"; '
            'echo "other=$(q mlflow argilla "$MLFLOW_PW")"; '
            'echo "wrong=$(q mlflow mlflow wrong)"; '
            'echo "nopw=$(q mlflow mlflow "")"; '
            'echo "super=$(q postgres postgres "$SU_PW")"',
        ],
    )
    lines = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    live_check(
        "P01",
        "Postgres: a component role opens its own database",
        lines.get("own") == "mlflow",
        out,
    )
    live_check(
        "P01",
        "Postgres: another component's database is refused",
        "rejects connection" in lines.get("other", ""),
        lines.get("other"),
    )
    live_check(
        "P01",
        "Postgres: a wrong password is refused",
        "password authentication failed" in lines.get("wrong", ""),
        lines.get("wrong"),
    )
    live_check(
        "P01",
        "Postgres: a missing password is refused",
        "no password supplied" in lines.get("nopw", ""),
        lines.get("nopw"),
    )
    live_check(
        "P01",
        "Postgres: the superuser cannot log in over TCP",
        "rejects connection" in lines.get("super", ""),
        lines.get("super"),
    )
    limit = run_in(
        "data",
        f"{PROJECT}-mlflow",
        {"PW": secrets_env["SOVRA_DB_FACTORY_MIGRATE_PASSWORD"]},
        [
            "-c",
            """
import os, psycopg2
cons = []
try:
    for _ in range(6):
        cons.append(psycopg2.connect(host='postgres', dbname='factory', user='factory_migrate', password=os.environ['PW']))
    print('opened', len(cons))
except Exception as e:
    print('refused-at', len(cons), str(e).strip().splitlines()[0])
""",
        ],
        entrypoint="python3",
    )
    live_check(
        "P01",
        "Postgres: the role's connection limit (5) refuses the 6th connection",
        "refused-at 5" in limit and "too many connections for role" in limit,
        limit,
    )

    # P01 (FTF-R008-P1b): the Factory's roles. The API's role is the one migration 0001 created,
    # without privileges, bound by FORCE RLS, limited and confined to its own database; the
    # migration owner's CREATEROLE reaches no role it did not create and cannot mint a superuser.
    out = run_in(
        "data",
        f"{PROJECT}-mlflow",
        {
            "APP": secrets_env["SOVRA_DB_SOVRA_APP_PASSWORD"],
            "MIG": secrets_env["SOVRA_DB_FACTORY_MIGRATE_PASSWORD"],
        },
        [
            "-c",
            """
import os, psycopg2
def run(user, pw, db, q):
    try:
        c = psycopg2.connect(host='postgres', dbname=db, user=user, password=pw); c.autocommit = True
        cur = c.cursor(); cur.execute(q)
        r = cur.fetchall() if cur.description else 'done'
        c.close(); return r
    except Exception as e:
        return 'ERR ' + str(e).strip().splitlines()[0]
A, M = os.environ['APP'], os.environ['MIG']
print('app_attrs=%s' % run('sovra_app', A, 'factory', "select rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolconnlimit from pg_roles where rolname = current_user"))
print('app_owns_tables=%s' % run('sovra_app', A, 'factory', "select count(*) from pg_tables where schemaname = 'public' and tableowner = current_user"))
print('forced=%s' % run('sovra_app', A, 'factory', "select relforcerowsecurity and relrowsecurity from pg_class where relname = 'organizations'"))
print('app_other_db=%s' % run('sovra_app', A, 'mlflow', 'select 1'))
print('mig_superuser=%s' % run('factory_migrate', M, 'factory', 'create role sovra_probe_super superuser'))
print('mig_bypassrls=%s' % run('factory_migrate', M, 'factory', 'create role sovra_probe_bypass bypassrls'))
print('mig_alter_other=%s' % run('factory_migrate', M, 'factory', "alter role mlflow password 'x'"))
""",
        ],
        entrypoint="python3",
    )
    lines = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    live_check(
        "P01",
        "Postgres: the API role (sovra_app, made by migration 0001) has no privilege, owns no table, is limited to 40",
        lines.get("app_attrs") == "[(False, False, False, False, 40)]"
        and lines.get("app_owns_tables") == "[(0,)]"
        and lines.get("forced") == "[(True,)]",
        out,
    )
    live_check(
        "P01",
        "Postgres: the API role cannot open another component's database",
        "rejects connection" in lines.get("app_other_db", ""),
        out,
    )
    live_check(
        "P01",
        "Postgres: the migration owner cannot create a superuser or a BYPASSRLS role, or alter another component's role",
        all(
            lines.get(k, "").startswith("ERR") and "permission denied" in lines.get(k, "").lower()
            for k in ("mig_superuser", "mig_bypassrls", "mig_alter_other")
        ),
        out,
    )

    # P02 SeaweedFS: one instance per owner (boto3 is in the MLflow image)
    s3 = {
        k: secrets_env[k]
        for k in (
            "SOVRA_S3_MLFLOW_ACCESS_KEY",
            "SOVRA_S3_MLFLOW_SECRET_KEY",
            "SOVRA_S3_FACTORY_ACCESS_KEY",
            "SOVRA_S3_FACTORY_SECRET_KEY",
        )
    }
    out = run_in(
        "data",
        f"{PROJECT}-mlflow",
        s3,
        [
            "-c",
            """
import os, socket, ssl, concurrent.futures, boto3, botocore, urllib.request, urllib.error
def c(host, k, s): return boto3.client('s3', endpoint_url='http://%s:8333' % host, region_name='us-east-1', aws_access_key_id=k, aws_secret_access_key=s)
def t(f):
    try:
        f(); return 'ok'
    except botocore.exceptions.ClientError as e:
        return e.response['Error']['Code']
for host in ('seaweedfs-mlflow', 'seaweedfs-factory'):
    try:
        urllib.request.urlopen('http://%s:8333/' % host, timeout=5); print('unsigned_%s=ok' % host)
    except urllib.error.HTTPError as e:
        print('unsigned_%s=%d' % (host, e.code))
    ip = socket.gethostbyname(host)
    def is_open(port):
        s_ = socket.socket(); s_.settimeout(1)
        try:
            return s_.connect_ex((ip, port)) == 0
        finally:
            s_.close()
    with concurrent.futures.ThreadPoolExecutor(256) as pool:
        open_ports = sorted(p for p, ok in zip(range(1, 65536), pool.map(is_open, range(1, 65536))) if ok)
    print('open_%s=%s' % (host, ','.join(map(str, open_ports))))
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE; ctx.set_alpn_protocols(['h2'])
    try:
        t_ = ctx.wrap_socket(socket.create_connection((ip, 18333), timeout=5)); t_.sendall(b'PRI * HTTP/2.0\\r\\n\\r\\nSM\\r\\n\\r\\n')
        print('grpc_nocert_%s=answered %d' % (host, len(t_.recv(64))))
    except Exception as e:
        print('grpc_nocert_%s=%s' % (host, 'certificate required' if 'CERTIFICATE_REQUIRED' in str(e) else type(e).__name__))
    try:
        p_ = socket.create_connection((ip, 18333), timeout=5); p_.sendall(b'PRI * HTTP/2.0\\r\\n\\r\\nSM\\r\\n\\r\\n')
        print('grpc_plain_%s=answered %d' % (host, len(p_.recv(64))))
    except Exception as e:
        print('grpc_plain_%s=%s' % (host, type(e).__name__))
MK, MS = os.environ['SOVRA_S3_MLFLOW_ACCESS_KEY'], os.environ['SOVRA_S3_MLFLOW_SECRET_KEY']
FK, FS = os.environ['SOVRA_S3_FACTORY_ACCESS_KEY'], os.environ['SOVRA_S3_FACTORY_SECRET_KEY']
m = c('seaweedfs-mlflow', MK, MS); f = c('seaweedfs-factory', FK, FS)
print('own=' + t(lambda: m.put_object(Bucket='mlflow-artifacts', Key='probe', Body=b'mlflowdata')))
print('wrong=' + t(lambda: c('seaweedfs-mlflow', MK, 'wrong').put_object(Bucket='mlflow-artifacts', Key='probe', Body=b'x')))
print('factory_own=' + t(lambda: f.create_bucket(Bucket='sovra-probe')))
print('factory_put=' + t(lambda: f.put_object(Bucket='sovra-probe', Key='probe', Body=b'factorydata')))
print('factory_other_bucket=' + t(lambda: f.create_bucket(Bucket='other-probe')))
print('mlflow_other_bucket=' + t(lambda: m.create_bucket(Bucket='sovra-other')))
print('factory_key_on_mlflow_store=' + t(lambda: c('seaweedfs-mlflow', FK, FS).get_object(Bucket='mlflow-artifacts', Key='probe')))
print('mlflow_key_on_factory_store=' + t(lambda: c('seaweedfs-factory', MK, MS).get_object(Bucket='sovra-probe', Key='probe')))
print('copy_from_mlflow=' + t(lambda: f.copy_object(Bucket='sovra-probe', Key='stolen', CopySource={'Bucket': 'mlflow-artifacts', 'Key': 'probe'})))
up = f.create_multipart_upload(Bucket='sovra-probe', Key='stolen-part')
print('upload_part_copy_from_mlflow=' + t(lambda: f.upload_part_copy(Bucket='sovra-probe', Key='stolen-part', UploadId=up['UploadId'], PartNumber=1, CopySource={'Bucket': 'mlflow-artifacts', 'Key': 'probe'})))
print('stolen_absent=' + t(lambda: f.head_object(Bucket='sovra-probe', Key='stolen')))
""",
        ],
        entrypoint="python3",
    )
    lines = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    live_check(
        "P02",
        "SeaweedFS: unsigned requests are refused on both instances",
        (lines.get("unsigned_seaweedfs-mlflow"), lines.get("unsigned_seaweedfs-factory"))
        == ("403", "403"),
        out,
    )
    live_check(
        "P02",
        "SeaweedFS: of all 65535 ports only the S3 gateway (8333) and its gRPC (18333) are reachable",
        all(
            lines.get(f"open_{h}") == "8333,18333"
            for h in ("seaweedfs-mlflow", "seaweedfs-factory")
        ),
        out,
    )
    live_check(
        "P02",
        "SeaweedFS: the S3 gRPC service refuses a client without the deployment's certificate, and plaintext",
        all(
            lines.get(f"grpc_nocert_{h}") == "certificate required"
            and lines.get(f"grpc_plain_{h}") in ("answered 0", "ConnectionResetError")
            for h in ("seaweedfs-mlflow", "seaweedfs-factory")
        ),
        out,
    )
    live_check(
        "P02",
        "SeaweedFS: a wrong secret is refused",
        lines.get("wrong") == "SignatureDoesNotMatch",
        lines.get("wrong"),
    )
    live_check(
        "P02",
        "SeaweedFS: each identity writes its own buckets",
        (lines.get("own"), lines.get("factory_own"), lines.get("factory_put"))
        == ("ok", "ok", "ok"),
        out,
    )
    live_check(
        "P02",
        "SeaweedFS: no identity creates a bucket outside its own",
        (lines.get("factory_other_bucket"), lines.get("mlflow_other_bucket"))
        == ("AccessDenied", "AccessDenied"),
        out,
    )
    live_check(
        "P02",
        "SeaweedFS: an identity's key is refused on the other owner's instance",
        lines.get("factory_key_on_mlflow_store") == "InvalidAccessKeyId"
        and lines.get("mlflow_key_on_factory_store") == "InvalidAccessKeyId",
        out,
    )
    live_check(
        "P02",
        "SeaweedFS: CopyObject and UploadPartCopy cannot read the other owner's objects",
        lines.get("copy_from_mlflow") not in ("ok", None)
        and lines.get("upload_part_copy_from_mlflow") not in ("ok", None)
        and lines.get("stolen_absent") in ("404", "NoSuchKey"),
        out,
    )

    # P02 (per-owner gRPC certificates): each instance accepts only its own certificate.
    out = run_in(
        "data",
        PY,
        {},
        [
            "python3",
            "-c",
            """
import socket, ssl
def hello(host, owner):
    ctx = ssl.create_default_context(cafile='/c/%s/ca.pem' % owner); ctx.check_hostname = False
    ctx.load_cert_chain('/c/%s/node.pem' % owner, '/c/%s/node.key' % owner); ctx.set_alpn_protocols(['h2'])
    try:
        t = ctx.wrap_socket(socket.create_connection((host, 18333), timeout=5), server_hostname=host)
        t.sendall(b'PRI * HTTP/2.0\\r\\n\\r\\nSM\\r\\n\\r\\n')
        return 'answered' if t.recv(64) else 'closed'
    except Exception as e:
        return type(e).__name__
for host in ('seaweedfs-mlflow', 'seaweedfs-factory'):
    for owner in ('mlflow', 'factory'):
        print('cert_%s_%s=%s' % (host, owner, hello(host, owner)))
""",
        ],
        volumes=(
            f"{PROJECT}_seaweedfs_tls_mlflow:/c/mlflow:ro",
            f"{PROJECT}_seaweedfs_tls_factory:/c/factory:ro",
        ),
        user="0:0",
    )
    lines = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    live_check(
        "P02",
        "SeaweedFS: each instance's gRPC accepts its own certificate and refuses the other owner's",
        lines.get("cert_seaweedfs-mlflow_mlflow") == "answered"
        and lines.get("cert_seaweedfs-factory_factory") == "answered"
        and lines.get("cert_seaweedfs-mlflow_factory") not in ("answered", None)
        and lines.get("cert_seaweedfs-factory_mlflow") not in ("answered", None),
        out,
    )

    # P03 OpenBao
    res = compose(
        env,
        "exec",
        "-T",
        "openbao",
        "sh",
        "-c",
        """
export BAO_ADDR=http://127.0.0.1:8200
bao status -format=json | python3 -c "import sys,json;d=json.load(sys.stdin);print('initialized=%s' % d['initialized']);print('sealed=%s' % d['sealed'])"
bao operator init -key-shares=1 -key-threshold=1 -format=json > /tmp/init.json
K=$(python3 -c "import json;print(json.load(open('/tmp/init.json'))['unseal_keys_b64'][0])")
T=$(python3 -c "import json;print(json.load(open('/tmp/init.json'))['root_token'])")
: > /tmp/init.json
bao operator unseal "$K" >/dev/null
sleep 3
BAO_TOKEN=$T bao secrets enable -path=secret kv-v2 >/dev/null
BAO_TOKEN=$T bao kv put secret/probe v=1 >/dev/null
python3 - "$T" <<'EOF'
import sys, urllib.request, urllib.error
def g(tok=None):
    r = urllib.request.Request("http://127.0.0.1:8200/v1/secret/data/probe")
    if tok:
        r.add_header("X-Vault-Token", tok)
    try:
        return urllib.request.urlopen(r, timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code
print("none=%s" % g()); print("wrong=%s" % g("s.wrong")); print("root=%s" % g(sys.argv[1]))
EOF
""",
    )
    text = res.stdout + res.stderr
    lines = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    live_check(
        "P03",
        "OpenBao: starts uninitialized and sealed (no dev mode)",
        lines.get("initialized") == "False" and lines.get("sealed") == "True",
        text[-300:],
    )
    live_check(
        "P03",
        "OpenBao: no token and a wrong token are refused once unsealed",
        lines.get("none") == "403" and lines.get("wrong") == "403" and lines.get("root") == "200",
        text[-300:],
    )

    # P04 MLflow
    out = run_in(
        "control",
        PY,
        {"P": secrets_env["SOVRA_MLFLOW_ADMIN_PASSWORD"]},
        [
            "python3",
            "-c",
            """
import base64, os, urllib.request, urllib.error
def get(header=None):
    r = urllib.request.Request('http://mlflow:5000/api/2.0/mlflow/experiments/search?max_results=1')
    if header:
        r.add_header('Authorization', header)
    try:
        return urllib.request.urlopen(r, timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code
b = lambda s: 'Basic ' + base64.b64encode(s.encode()).decode()
print('none=%s' % get()); print('wrong=%s' % get(b('sovra-admin:wrong'))); print('bearer=%s' % get('Bearer ' + os.environ['P'])); print('admin=%s' % get(b('sovra-admin:' + os.environ['P'])))
""",
        ],
    )
    lines = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    live_check(
        "P04",
        "MLflow: no credential, a wrong password and a Bearer token are refused",
        (lines.get("none"), lines.get("wrong"), lines.get("bearer")) == ("401", "401", "401"),
        out,
    )
    live_check("P04", "MLflow: the admin is answered", lines.get("admin") == "200", out)

    # P04 (FTF-R008-P1b): the Factory's own MLflow client, built from a binding through
    # client_from_binding exactly as the outbox does, reaches this MLflow with HTTP Basic as the
    # sovra-factory user; the same password as a Bearer token and a wrong password are refused.
    out = run_in(
        "control",
        f"{PROJECT}-factory-api",
        {"FPW": secrets_env["SOVRA_MLFLOW_FACTORY_PASSWORD"]},
        [
            "-c",
            """
import ipaddress, json, os, socket
from types import SimpleNamespace
from packages.integrations.mlflow.durable_outbox import client_from_binding
from packages.security.url_policy import ConnectionPolicy
ip = socket.gethostbyname('mlflow')
policy = ConnectionPolicy(name='placement', allowed_schemes=frozenset({'http'}), allowed_ports=frozenset({5000}),
                          explicit_private_allowlist=(ipaddress.ip_network(ip + '/32'),))
binding = SimpleNamespace(component_key='mlflow', deployment_mode='internal_service',
                          approved_endpoint='http://mlflow:5000', secret_reference='openbao://sovra/mlflow-factory')
def attempt(secret):
    try:
        exp = client_from_binding(binding, policy=policy, resolve_secret=lambda ref: secret).get_or_create_experiment('sovra-r008-placement')
        return 'ok:' + str(exp)[:40]
    except Exception as e:
        leaked = os.environ['FPW'] in str(e)
        return type(e).__name__ + (':LEAK' if leaked else '')
basic = lambda pw: json.dumps({'auth': 'basic', 'username': 'sovra-factory', 'password': pw})
print('basic=%s' % attempt(basic(os.environ['FPW'])))
print('again=%s' % attempt(basic(os.environ['FPW'])))
print('wrong=%s' % attempt(basic('wrong-' + os.environ['FPW'])))
print('bearer=%s' % attempt(os.environ['FPW']))
""",
        ],
        entrypoint="python",
    )
    lines = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    live_check(
        "P04",
        "MLflow: the Factory's own client (HTTP Basic, sovra-factory) creates and then finds its experiment",
        lines.get("basic", "").startswith("ok:") and lines.get("again") == lines.get("basic"),
        out,
    )
    live_check(
        "P04",
        "MLflow: the Factory client with a wrong password, or the password as a Bearer token, is refused without echo",
        lines.get("wrong", "").startswith("Tracking")
        and lines.get("bearer", "").startswith("Tracking")
        and "LEAK" not in out
        and not lines.get("wrong", "").startswith("ok")
        and not lines.get("bearer", "").startswith("ok"),
        out,
    )

    # P04 (FTF-R008-P1b): sovra-factory is not an admin and reaches no experiment it did not
    # create (default permission NO_PERMISSIONS): the admin's own experiment, user creation and
    # promotion are refused (403).
    out = run_in(
        "control",
        PY,
        {
            "P": secrets_env["SOVRA_MLFLOW_ADMIN_PASSWORD"],
            "FPW": secrets_env["SOVRA_MLFLOW_FACTORY_PASSWORD"],
        },
        [
            "python3",
            "-c",
            """
import base64, json, os, urllib.request, urllib.error
B = 'http://mlflow:5000'
def call(method, path, body, user, pw):
    r = urllib.request.Request(B + path, method=method, data=json.dumps(body).encode() if body is not None else None)
    r.add_header('Authorization', 'Basic ' + base64.b64encode(('%s:%s' % (user, pw)).encode()).decode())
    r.add_header('Content-Type', 'application/json')
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read() or b'{}')
    except urllib.error.HTTPError as e:
        return e.code, {}
A = ('sovra-admin', os.environ['P']); F = ('sovra-factory', os.environ['FPW'])
st, body = call('POST', '/api/2.0/mlflow/experiments/create', {'name': 'sovra-admin-private'}, *A)
exp = body.get('experiment_id', '')
print('admin_exp=%s' % st)
print('f_get_admin_exp=%s' % call('GET', '/api/2.0/mlflow/experiments/get?experiment_id=%s' % exp, None, *F)[0])
print('f_users_create=%s' % call('POST', '/api/2.0/mlflow/users/create', {'username': 'intruder', 'password': 'Intruder-pw-123456'}, *F)[0])
print('f_update_admin=%s' % call('PATCH', '/api/2.0/mlflow/users/update-admin', {'username': 'sovra-factory', 'is_admin': True}, *F)[0])
print('f_get_admin_user=%s' % call('GET', '/api/2.0/mlflow/users/get?username=sovra-admin', None, *F)[0])
""",
        ],
    )
    lines = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    live_check(
        "P04",
        "MLflow: sovra-factory is not an admin -- the admin's experiment, creating a user, promoting itself and reading the admin are refused (403)",
        lines.get("admin_exp") == "200"
        and all(
            lines.get(k) == "403"
            for k in ("f_get_admin_exp", "f_users_create", "f_update_admin", "f_get_admin_user")
        ),
        out,
    )

    # P04 (FTF-R008-P1-F2): the deployment's gate in front of every MLflow route. The image's
    # own routes are enumerated and must equal the pinned policy; every route is called as no one,
    # as sovra-factory and as the admin; the round-2 attack (an attacker-owned model version whose
    # source points into another experiment's artifacts), a foreign artifact_location and the AI
    # Gateway's secret store are refused; the Factory's legitimate sources are accepted.
    out = run_in(
        "control",
        f"{PROJECT}-mlflow",
        {
            "ADMIN_PW": secrets_env["SOVRA_MLFLOW_ADMIN_PASSWORD"],
            "FACTORY_PW": secrets_env["SOVRA_MLFLOW_FACTORY_PASSWORD"],
            "MLFLOW_DISABLE_AGENT_HINT": "1",
        },
        ["/probe/placement_mlflow_gate_probe.py"],
        volumes=(f"{GATE_PROBE}:/probe/placement_mlflow_gate_probe.py:ro",),
        entrypoint="python3",
    )
    for name, passed in mlflow_gate_verdict(out).items():
        live_check("P04", f"MLflow gate: {name}", passed, out[-1500:])

    # P05 Redis
    out = run_in(
        "review",
        REDIS,
        {"PW": secrets_env["SOVRA_REDIS_ARGILLA_PASSWORD"]},
        [
            "sh",
            "-c",
            'echo "none=$(redis-cli -h redis ping 2>&1 | head -n 1)"; echo "wrong=$(redis-cli -h redis --user argilla --pass wrong --no-auth-warning ping 2>&1 | grep -v "^$" | head -n 1)"; echo "own=$(redis-cli -h redis --user argilla --pass "$PW" --no-auth-warning ping)"; echo "admin=$(redis-cli -h redis --user argilla --pass "$PW" --no-auth-warning config get dir 2>&1 | head -n 1)"; for c in "KEYS *" FLUSHALL "MIGRATE 127.0.0.1 6380 k 0 1000" "SLAVEOF 127.0.0.1 6380" "DEBUG SLEEP 0" "ACL LIST"; do echo "cmd_$(echo $c | cut -d" " -f1)=$(redis-cli -h redis --user argilla --pass "$PW" --no-auth-warning $c 2>&1 | head -n 1)"; done',
        ],
    )
    lines = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    live_check(
        "P05",
        "Redis: no credential and a wrong password are refused",
        "NOAUTH" in lines.get("none", "") and "WRONGPASS" in lines.get("wrong", ""),
        out,
    )
    live_check(
        "P05",
        "Redis: the Argilla user is answered but cannot run admin commands",
        lines.get("own") == "PONG" and "NOPERM" in lines.get("admin", ""),
        out,
    )
    live_check(
        "P05",
        "Redis: KEYS, FLUSHALL, MIGRATE, SLAVEOF, DEBUG and ACL are refused to the Argilla user",
        all(
            "NOPERM" in lines.get(f"cmd_{c}", "")
            for c in ("KEYS", "FLUSHALL", "MIGRATE", "SLAVEOF", "ACL")
        )
        # DEBUG is refused for every client by the server's own default (enable-debug-command no).
        and (
            "NOPERM" in lines.get("cmd_DEBUG", "")
            or "DEBUG command not allowed" in lines.get("cmd_DEBUG", "")
        ),
        out,
    )
    # P06 OpenSearch
    out = run_in(
        "review",
        OPENSEARCH,
        {
            "AP": secrets_env["SOVRA_OPENSEARCH_ARGILLA_PASSWORD"],
            "SETTINGS": json.dumps({"persistent": {"cluster.routing.allocation.enable": "all"}}),
            "SNAPSHOT": json.dumps({"type": "fs", "settings": {"location": "/tmp/x"}}),
        },
        [
            "-c",
            'C="curl -s -o /dev/null -w %{http_code} --cacert /ca/ca.pem"; echo "none=$($C https://opensearch:9200/)"; echo "wrong=$($C -u argilla:wrong https://opensearch:9200/)"; echo "plain=$(curl -s -o /dev/null -w %{http_code} http://opensearch:9200/ || true)"; echo "own=$($C -u "argilla:$AP" -X PUT https://opensearch:9200/rg.probe)"; echo "other=$($C -u "argilla:$AP" -X PUT https://opensearch:9200/other-probe)"; echo "security=$($C -u "argilla:$AP" https://opensearch:9200/_plugins/_security/api/internalusers)"; echo "settings=$($C -u "argilla:$AP" -X PUT -H content-type:application/json -d "$SETTINGS" https://opensearch:9200/_cluster/settings)"; echo "snapshot=$($C -u "argilla:$AP" -X PUT -H content-type:application/json -d "$SNAPSHOT" https://opensearch:9200/_snapshot/probe)"; echo "allindices=$($C -u "argilla:$AP" https://opensearch:9200/_all/_search)"',
        ],
        volumes=(f"{PROJECT}_opensearch_ca:/ca:ro",),
        entrypoint="sh",
    )
    lines = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    live_check(
        "P06",
        "OpenSearch: no credential and a wrong password are refused over TLS",
        (lines.get("none"), lines.get("wrong")) == ("401", "401"),
        out,
    )
    live_check("P06", "OpenSearch: plain HTTP is refused", lines.get("plain") in ("000", ""), out)
    live_check(
        "P06",
        "OpenSearch: the Argilla user writes rg.* only, and not the security API",
        (lines.get("own"), lines.get("other"), lines.get("security")) == ("200", "403", "403"),
        out,
    )
    live_check(
        "P06",
        "OpenSearch: the Argilla user cannot change cluster settings, register a snapshot repository or search every index",
        (lines.get("settings"), lines.get("snapshot"), lines.get("allindices"))
        == ("403", "403", "403"),
        out,
    )
    # P07 Argilla
    out = run_in(
        "control",
        PY,
        {"K": secrets_env["SOVRA_ARGILLA_OWNER_API_KEY"]},
        [
            "python3",
            "-c",
            """
import os, urllib.request, urllib.error
def g(k=None):
    r = urllib.request.Request('http://argilla-server:6900/api/v1/me')
    if k:
        r.add_header('X-Argilla-Api-Key', k)
    try:
        return urllib.request.urlopen(r, timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code
print('none=%s' % g()); print('wrong=%s' % g('argilla.apikey.wrong')); print('owner=%s' % g(os.environ['K']))
""",
        ],
    )
    lines = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    live_check(
        "P07",
        "Argilla: no key and a wrong key are refused; the owner key is answered",
        (lines.get("none"), lines.get("wrong"), lines.get("owner")) == ("401", "401", "200"),
        out,
    )

    logs = compose(env, "logs", "--no-color", "argilla-server", "argilla-worker")
    live_check(
        "P07",
        "Argilla: the owner API key and password never appear in the server or worker log",
        logs.returncode == 0
        and secrets_env["SOVRA_ARGILLA_OWNER_API_KEY"] not in logs.stdout + logs.stderr
        and secrets_env["SOVRA_ARGILLA_OWNER_PASSWORD"] not in logs.stdout + logs.stderr,
        "a credential is in the log",
    )

    # P08 Temporal
    out = run_in(
        "control",
        ADMIN_TOOLS,
        {},
        [
            "sh",
            "-c",
            'H="temporal operator cluster health --address temporal:7233 --tls-server-name temporal --tls-ca-path /f/ca.pem"; echo "cert=$($H --tls-cert-path /f/client.pem --tls-key-path /f/client.key 2>&1 | tail -n 1)"; echo "nocert=$($H 2>&1 | tail -n 1)"; echo "plain=$(temporal operator cluster health --address temporal:7233 2>&1 | tail -n 1)"',
        ],
        volumes=(f"{PROJECT}_temporal_tls_factory:/f:ro",),
        user="65534:65534",
        entrypoint="",
    )
    lines = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    live_check(
        "P08",
        "Temporal: the Factory's client certificate is answered",
        lines.get("cert", "").strip() == "SERVING",
        out,
    )
    live_check(
        "P08",
        "Temporal: no client certificate and plaintext are refused",
        "failed reaching server" in lines.get("nocert", "")
        and "failed reaching server" in lines.get("plain", ""),
        out,
    )
    out = run_in(
        "control",
        PY,
        {},
        [
            "sh",
            "-c",
            """cd /tmp && openssl req -x509 -newkey rsa:2048 -nodes -keyout r.key -out r.pem -days 1 -subj /CN=rogue -addext extendedKeyUsage=clientAuth >/dev/null 2>&1 && python3 - <<'EOF'
import socket, ssl
ctx = ssl.create_default_context(cafile="/f/ca.pem"); ctx.load_cert_chain("r.pem", "r.key"); ctx.set_alpn_protocols(["h2"])
try:
    s = ctx.wrap_socket(socket.create_connection(("temporal", 7233), timeout=5), server_hostname="temporal")
    s.sendall(b"PRI * HTTP/2.0\\r\\n\\r\\nSM\\r\\n\\r\\n"); print("rogue=read %d" % len(s.recv(64)))
except Exception as e:
    print("rogue=%s %s" % (type(e).__name__, e))
EOF""",
        ],
        volumes=(f"{PROJECT}_temporal_tls_factory:/f:ro",),
    )
    live_check(
        "P08",
        "Temporal: a client certificate from another CA is refused",
        "UNKNOWN_CA" in out.upper() or "rogue=read 0" in out,
        out,
    )

    # P09 no published port
    ps = compose(env, "ps", "--format", "json")
    published = []
    for line in ps.stdout.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        rows = row if isinstance(row, list) else [row]
        for r in rows:
            published += [p for p in (r.get("Publishers") or []) if p.get("PublishedPort")]
    got = sorted((p.get("URL"), p.get("PublishedPort"), p.get("TargetPort")) for p in published)
    live_check(
        "P09",
        "only the front doors publish, each its own port, on the host's loopback",
        ps.returncode == 0
        and got
        == [("127.0.0.1", 3000, 3000), ("127.0.0.1", 8080, 8080), ("127.0.0.1", 8333, 8333)],
        published,
    )

    # P09 (ruling (A), condition 1): no store port answers on the host -- on its loopback or on
    # its own network address -- only the two front doors do.
    import socket

    def host_open(addr: str, port: int) -> bool:
        try:
            with socket.create_connection((addr, port), timeout=2):
                return True
        except OSError:
            return False

    try:
        host_ip = socket.gethostbyname(socket.gethostname())
    except OSError:
        host_ip = ""
    store_ports = (5432, 8333, 18333, 9333, 8888, 8200, 5000, 6379, 9200, 9300, 6900, 7233)
    # FTF-R008-P2c-U: the upload store's 8333 on the loopback is the third front door itself.
    open_on_host = [
        (a, p_)
        for a in ("127.0.0.1", host_ip)
        if a
        for p_ in store_ports
        if (a, p_) != ("127.0.0.1", 8333) and host_open(a, p_)
    ]
    live_check(
        "P09",
        "no store port answers on the host's loopback or address; the front doors do",
        not open_on_host
        and host_open("127.0.0.1", 8080)
        and host_open("127.0.0.1", 3000)
        and host_open("127.0.0.1", 8333),
        (host_ip, open_on_host),
    )

    # P09 (FTF-R008-P1-F1, P1a-1): the host reaches no container directly. Every running
    # container's every address, and every TCP port it listens on (read from its own network
    # namespace, so nothing is guessed), must equal the inventory's `listens` for that service,
    # and none answers from the host -- except a front door's own port on `edge`.
    inv = yaml.safe_load((INTERNAL / "dependency-inventory.yaml").read_text(encoding="utf-8"))
    declared = {
        svc: sorted(ports)
        for e in inv["entries"]
        for svc, ports in (e.get("listens") or {}).items()
    }
    door_port = {
        svc: e["front_door"]["port"]
        for e in inv["entries"]
        if e.get("front_door")
        for svc in e["compose_services"]
    }
    listened, reached, probed, door_reached, mtls = {}, [], 0, [], []
    running = running_containers(env)
    door_net = {
        svc: f"{PROJECT}_{net}" for net, members in PUBLISHING_NETWORKS.items() for svc in members
    }
    for svc, cid in running.items():
        ports = container_listeners(cid)
        listened[svc] = ports
        for net, ip in container_addresses(cid).items():
            for port in ports:
                probed += 1
                answered = host_open(ip, port)
                if net == door_net.get(svc) and door_port.get(svc) == port:
                    if answered:
                        door_reached.append(svc)
                elif (svc, port) == ("seaweedfs-upload", 18333) and net == door_net[svc]:
                    # Stated (FTF-R008-P2c-U): SeaweedFS binds its S3 gRPC service with the S3
                    # gateway, so the host reaches it on the publishing network; it requires the
                    # deployment's client certificate, shown here.
                    mtls.append((ip, port, answered, refuses_without_client_cert(ip, port)))
                elif answered:
                    reached.append(f"{svc} {net} {ip}:{port}")
    compose_doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    unprofiled = {s for s in declared if not (compose_doc["services"].get(s) or {}).get("profiles")}
    live_check(
        "P09",
        "every declared long-running service outside a profile is running",
        unprofiled <= set(running),
        sorted(unprofiled - set(running)),
    )
    live_check(
        "P09",
        "the same host probe does reach each front door on its own edge address and port",
        sorted(door_reached) == sorted(door_port),
        (door_reached, door_port),
    )
    live_check(
        "P09",
        "every running container's listening ports are exactly the inventory's `listens`",
        bool(listened) and listened == {s: declared.get(s) for s in listened},
        {s: (p, declared.get(s)) for s, p in listened.items() if p != declared.get(s)},
    )
    live_check(
        "P09",
        f"the host reaches no container address and port ({probed} probed) but a front door's own",
        probed > 0 and not reached,
        reached,
    )
    live_check(
        "P09",
        "the upload store's gRPC port on its publishing network refuses a client without the "
        "deployment's certificate",
        len(mtls) == 1 and all(refused for _ip, _p, _a, refused in mtls),
        mtls,
    )
    nets = network_options(env)
    live_check(
        "P09",
        "data, control, review, secrets and upload: internal, gateway isolated, no IPv6",
        all(
            nets.get(f"{PROJECT}_{n}") == (True, "isolated", False)
            for n in ("data", "control", "review", "secrets", "upload")
        ),
        nets,
    )
    # The probe can fail, and the option is what closes it: the same host probe reaches a listener
    # on a plain internal network and not on an isolated one.
    plain, isolated = isolation_control()
    live_check(
        "P09",
        "control: the host reaches a listener on an internal network, not on an isolated one",
        plain is True and isolated is False,
        (plain, isolated),
    )

    # P10 (FTF-R008-P1b) the front door answers from the host: the web UI at / and the API, whose
    # tenant routes refuse a request without a session.
    import urllib.error
    import urllib.request

    def fetch(url: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                return r.status, r.read(200_000).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, ""
        except OSError as e:
            return 0, type(e).__name__

    status, page = fetch("http://127.0.0.1:3000/")
    live_check(
        "P10",
        "the web UI answers at / on the front door",
        status == 200 and "<html" in page,
        (status, page[:200]),
    )
    status, spec = fetch("http://127.0.0.1:8080/openapi.json")
    paths = sorted(json.loads(spec).get("paths", {})) if status == 200 else []
    tenant = next(
        (
            x
            for x in paths
            if x.startswith("/api/v1/organizations/{organization_id}/projects")
            and "{" not in x.split("{organization_id}", 1)[1]
        ),
        None,
    )
    live_check(
        "P10",
        "the API answers on the front door with its routes",
        status == 200 and tenant is not None,
        (status, paths[:5]),
    )
    if tenant:
        status, _ = fetch(
            "http://127.0.0.1:8080"
            + tenant.replace("{organization_id}", "00000000-0000-4000-8000-000000000001")
        )
        live_check(
            "P10",
            f"the API refuses a tenant route without a session ({tenant})",
            status == 401,
            status,
        )

    # P10 (review round 1): the running API's own database identity. From inside the API container,
    # with the API process's own environment (PID 1: uvicorn started by api.sh), its configured
    # URL and password open the factory database as sovra_app, without privilege, and see no tenant
    # row without a tenant context (FORCE RLS).
    probe = (
        "import os, psycopg\n"
        "env = dict(x.split('=', 1) for x in open('/proc/1/environ').read().split('\\0') if '=' in x)\n"
        "url = env['SOVRA_DATABASE_URL'].replace('postgresql+psycopg://', 'postgresql://')\n"
        "with psycopg.connect(url, password=env['PGPASSWORD']) as c:\n"
        "    print('who=%s' % (c.execute(\"select current_user, rolsuper, rolbypassrls from pg_roles where rolname = current_user\").fetchone(),))\n"
        "    print('orgs=%s' % c.execute('select count(*) from organizations').fetchone()[0])\n"
    )
    res = compose(env, "exec", "-T", "factory-api", "python", "-c", probe, timeout=120)
    lines = dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)
    live_check(
        "P10",
        "the running API's own credentials open the factory database as sovra_app, without privilege, RLS-bound",
        lines.get("who") == "('sovra_app', False, False)" and lines.get("orgs") == "0",
        (res.returncode, res.stdout[-400:], res.stderr[-400:]),
    )

    # P10 (ruling (A), condition 2): CORS is granted to exactly the web front door's origin.
    def cors(origin: str, preflight: bool) -> str | None:
        req = urllib.request.Request(
            "http://127.0.0.1:8080/openapi.json", method="OPTIONS" if preflight else "GET"
        )
        req.add_header("Origin", origin)
        if preflight:
            req.add_header("Access-Control-Request-Method", "POST")
            req.add_header("Access-Control-Request-Headers", "content-type")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.headers.get("Access-Control-Allow-Origin")
        except urllib.error.HTTPError as e:
            return e.headers.get("Access-Control-Allow-Origin")

    web_origin = SETTINGS["SOVRA_PUBLIC_WEB_ORIGIN"]
    granted = [cors(web_origin, True), cors(web_origin, False)]
    foreign = [
        cors(o, pf)
        for o in ("http://evil.example", "http://127.0.0.1:3001")
        for pf in (True, False)
    ]
    live_check(
        "P10",
        "the API grants CORS to the web front door's origin only; another origin gets no grant",
        granted == [web_origin, web_origin] and foreign == [None, None, None, None],
        (granted, foreign),
    )

    # P10 (ruling (A), condition 5; Law 6): "/" on the web front door links sign-in to the API's
    # configured URL, and that link reaches the API, which sends the browser on to the identity
    # provider's authorization endpoint.
    login = SETTINGS["SOVRA_PUBLIC_API_URL"] + "/auth/login"
    status, page = fetch("http://127.0.0.1:3000/")

    class NoFollow(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args: Any, **kwargs: Any) -> None:
            return None

    try:
        hop = urllib.request.build_opener(NoFollow).open(login, timeout=10)
        hop_status, location = hop.status, hop.headers.get("Location", "")
    except urllib.error.HTTPError as e:
        hop_status, location = e.code, e.headers.get("Location", "")
    live_check(
        "P10",
        "/ links sign-in to the API's configured URL, and the API sends the browser to the IdP",
        status == 200
        and f'href="{login}"' in page
        and hop_status in (302, 303, 307)
        and location.startswith(SETTINGS["SOVRA_OIDC_AUTHORIZATION_ENDPOINT"] + "?"),
        (status, login in page, hop_status, location[:120]),
    )

    # P16 (FTF-R008-P2c-MA) the compact profile measured at idle and under the API smoke load,
    # against its declared envelope (before any check that stops a service).
    measure_live(env)

    # P11 (FTF-R008-P1b) the workers run from the Factory image as command-line jobs: the training
    # worker reaches its own object store and still reports BLOCKED without an NVIDIA GPU (exit 3,
    # never faked); the evaluation worker reaches Postgres as sovra_worker (FTF-R008-P3c) and refuses an
    # unknown suite.
    run = compose(
        env,
        "run",
        "--rm",
        "--no-deps",
        "training-worker",
        "validate-environment",
        "--min-gpu-vram-gb",
        "16",
        "--precision",
        "bf16",
        "--min-free-storage-gb",
        "1",
        timeout=600,
    )
    try:
        report = json.loads(run.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        report = {}
    probes = {p.get("probe"): p.get("status") for p in report.get("probes", [])}
    live_check(
        "P11",
        "training worker: BLOCKED without a GPU (exit 3), its object store probe passes",
        run.returncode == 3
        and report.get("status") == "BLOCKED"
        and report.get("code") == "nvidia_smi_not_found"
        and probes.get("object_store") == "passed",
        (run.returncode, run.stdout[-600:], run.stderr[-600:]),
    )
    # A7: the work directory the worker is given exists in the image and is the worker's to write.
    run = compose(
        env,
        "run",
        "--rm",
        "--no-deps",
        "--entrypoint",
        "python",
        "training-worker",
        "-c",
        "import os, tempfile; d = os.environ['SOVRA_TRAINING_WORK_DIR']; "
        "tempfile.NamedTemporaryFile(dir=d).close(); print('workdir=' + d)",
        timeout=300,
    )
    live_check(
        "P11",
        "training worker: SOVRA_TRAINING_WORK_DIR exists in the image and the worker can write it",
        run.returncode == 0 and "workdir=/var/lib/sovra/training-work" in run.stdout,
        (run.returncode, run.stdout[-300:], run.stderr[-300:]),
    )
    ids = ["00000000-0000-4000-8000-0000000000%02d" % i for i in range(1, 5)]
    run = compose(
        env,
        "run",
        "--rm",
        "--no-deps",
        "evaluation-worker",
        "run-development-suite",
        "--organization-id",
        ids[0],
        "--project-id",
        ids[1],
        "--suite-id",
        ids[2],
        "--model-version-id",
        ids[3],
        "--adapter",
        "reference_tool_backend",
        "--expected-source-fingerprint",
        "0" * 64,
        "--tenant-namespace",
        "placement",
        "--bridge-run-id",
        "placement-probe",
        "--max-steps",
        "1",
        "--case-seconds",
        "1",
        "--run-seconds",
        "1",
        "--allowed-tool",
        "none",
        timeout=600,
    )
    live_check(
        "P11",
        "evaluation worker: reads the suite through Postgres as sovra_worker; an unknown one is not_found (exit 3, blocked)",
        run.returncode == 3
        and '"code": "not_found"' in run.stdout
        and '"status": "blocked"' in run.stdout,
        (run.returncode, run.stdout[-600:], run.stderr[-600:]),
    )

    # P12 the bucket one-shots wait, bounded, for an authenticated storage answer (the storage
    # health check proves only that the S3 gateway listens) and print why on every failed attempt.
    bucket_wait_probes(env, secrets_env)

    # PB1-PB5 (FTF-H027-P3b) the placement runs with its private boundary enforced.
    boundary_live_checks(env)
    dns_live_checks(env)
    # PB6-PB8 (FTF-H027-P4c-B3) component health for stored bindings; it stops MLflow and
    # Argilla, so it runs last.
    health_live_checks(env)

    # P13 (FTF-R008-P2a2b-F1) no start step passes a secret on a command line.
    argv_live_checks(env)

    # P14 (FTF-R008-P2c-U) the dataset upload journey through the front doors, and the upload
    # store's refusals; P15 its CSP, CORS rule and egress.
    upload_live_checks(env, secrets_env)

    # P19 (FTF-R008-P3c) the workers' and the upload sweeper's own roles, from their own images;
    # the deployed upload sweeper aborts an expired upload and keeps a current one. It needs P14's
    # upload session as its organisation, so it runs after P14.
    worker_roles_live_checks(env)

    # P18 (FTF-R008-P3b) the operator's OpenBao snapshot script: save, the data volume lost,
    # rebuild; restore's rollback and refusals; rebuild's refusals; the script's faults.
    openbao_snapshot_live_checks(env)

    # P17 (FTF-R008-P3a) Argilla started with Redis stopped keeps the password out of its log; the
    # supervisor removed, it does not (RED). It stops Redis, so it runs last.
    argilla_redaction_live_checks(env, secrets_env)


def argilla_redaction_live_checks(env: dict[str, str], secrets_env: dict[str, str]) -> None:
    from argilla_log_redaction import compose_redaction_live

    rows = compose_redaction_live(
        ["docker", "compose", "-p", PROJECT, "-f", str(COMPOSE)],
        env,
        secrets_env["SOVRA_REDIS_ARGILLA_PASSWORD"],
        (INTERNAL / "argilla/start.sh").read_text(encoding="utf-8"),
    )
    for label, ok, detail in rows:
        live_check("P17", label, ok, detail)
    start = compose(env, "start", "redis")
    up = compose(env, "up", "-d", "--no-build", "--wait", "--wait-timeout", "600")
    live_check(
        "P17",
        "Redis and every service back after the check",
        start.returncode == 0 and up.returncode == 0,
        (start.stderr[-400:], up.stderr[-600:]),
    )


def worker_roles_live_checks(env: dict[str, str]) -> None:
    """P19 (FTF-R008-P3c): each probe runs in the deployed service's own image, with its own
    secret files and networks (`docker compose run --no-deps`), so it proves what that process can
    do. The fixture rows are written by the cluster's superuser over its own socket."""
    import worker_roles_live as wl

    base = ["docker", "compose", "-p", PROJECT, "-f", str(COMPOSE)]

    def run_py(service: str, code: str, extra: dict[str, str]) -> str:
        args = [*base, "run", "--rm", "--no-deps", "-T"]
        for k, v in extra.items():
            args += ["-e", f"{k}={v}"]
        out = sh([*args, "--entrypoint", "python", service, "-c", code], env=env, timeout=300)
        return out.stdout + out.stderr

    for service, role in (
        ("training-worker", WORKER_ROLE),
        ("upload-sweeper", UPLOAD_SWEEPER_ROLE),
    ):
        output = run_py(
            service,
            wl.DB_PROBE,
            {
                "SOVRA_PROBE_ROLE": role,
                "SOVRA_PROBE_SECRET": f"/run/secrets/sovra_db_{role}",
                "SOVRA_PROBE_HOST": "postgres",
                "SOVRA_PROBE_CASES": json.dumps(wl.db_cases(role)),
            },
        )
        for label, ok, detail in wl.judge_db(role, output):
            live_check("P19", f"{service}: {label}", ok, detail)

    def psql(statement: str) -> subprocess.CompletedProcess[str]:
        # As the OS user postgres: the superuser logs in only over the container's own socket (peer).
        return compose(
            env,
            "exec",
            "-T",
            "-u",
            "postgres",
            "postgres",
            "psql",
            "-U",
            "postgres",
            "-d",
            "factory",
            "-At",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            statement,
            timeout=120,
        )

    # The running service: up, never restarted, and its sweeps report.
    cid = running_containers(env).get("upload-sweeper")
    state = (
        sh(
            ["docker", "inspect", "-f", "{{.RestartCount}} {{.State.Status}}", cid],
            env=env,
            timeout=60,
        )
        if cid
        else None
    )
    logs = compose(env, "logs", "--no-color", "upload-sweeper", timeout=120)
    live_check(
        "P19",
        "the upload sweeper runs, has not restarted, and its sweep reported",
        state is not None
        and state.stdout.strip() == "0 running"
        and "upload sweeper: listed=" in logs.stdout,
        ((state.stdout if state else None), logs.stdout[-600:]),
    )
    # An existing organisation's upload (P14's), its project and source connection.
    found = psql(
        "SELECT organization_id, project_id, dataset_source_connection_id, object_key FROM dataset_upload_sessions WHERE created_by <> 'p3c-live' LIMIT 1"
    )
    parts = found.stdout.strip().split("|")
    if found.returncode != 0 or len(parts) != 4:
        live_check(
            "P19",
            "an upload session exists to stage the sweep against (P14 ran)",
            False,
            (found.stdout, found.stderr),
        )
        return
    org, project, connection, object_key = parts
    for label, ok, detail in wl.judge_s3(
        run_py("upload-sweeper", wl.S3_PROBE, {"SOVRA_PROBE_KEY": object_key})
    ):
        live_check("P19", label, ok, detail)
    # The running service sweeps on its own clock (every 900 s): paused while the fixture is
    # staged and swept once, so the one sweep observed is the only actor.
    paused = compose(env, "stop", "upload-sweeper", timeout=120)
    expired, fresh = str(uuid.uuid4()), str(uuid.uuid4())
    made = psql(wl.session_rows_sql(org, project, connection, expired, fresh))
    keys = [wl.session_key(org, project, expired), wl.session_key(org, project, fresh)]
    staged = run_py("factory-api", wl.STAGE_UPLOADS, {"SOVRA_PROBE_KEYS": json.dumps(keys)})
    live_check(
        "P19",
        "fixture: an expired and a current upload session, each with a multipart upload in progress",
        made.returncode == 0 and f'"listed": {json.dumps(sorted(keys))}' in staged,
        (made.stderr[-300:], staged[-600:]),
    )
    time.sleep(wl.EXPIRY_WAIT_SECONDS)  # the first session is now past its expiry
    once = sh(
        [
            *base,
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "-e",
            "SOVRA_UPLOAD_SWEEP_ONCE=1",
            "upload-sweeper",
        ],
        env=env,
        timeout=300,
    )
    after = run_py("factory-api", wl.LIST_UPLOADS, {})
    live_check(
        "P19",
        "one sweep as the deployed service aborts the expired upload and keeps the current one",
        once.returncode == 0
        and "aborted=" in once.stdout
        and "aborted=0 " not in once.stdout
        and keys[0] not in after
        and keys[1] in after,
        (once.returncode, once.stdout[-400:], once.stderr[-400:], after[-600:]),
    )
    resumed = compose(env, "start", "upload-sweeper", timeout=120)
    live_check(
        "P19",
        "the deployed upload sweeper paused for the fixture and running again after it",
        paused.returncode == 0 and resumed.returncode == 0,
        (paused.stderr[-300:], resumed.stderr[-300:]),
    )


def openbao_snapshot_live_checks(env: dict[str, str]) -> None:
    """P18 (FTF-R008-P3b): infra/internal/openbao/snapshot.sh through the runbook's transport
    (`docker compose exec -T openbao`). P03 initialised OpenBao and kept no key, so the volume is
    emptied and OpenBao initialised here first (its key and token kept in memory). Then: a kv
    secret A, save, secret B; OpenBao stopped and its data volume deleted; rebuild onto the
    uninitialised node with the original key on stdin; A reads back, B does not; restore's rollback,
    stale, --restore-older, world-readable and other-cluster (a throwaway OpenBao of the same
    image) refusals; rebuild's cluster-id and freshness refusals; each script fault RED against
    throwaway containers (tests/integration/openbao_snapshot.py)."""
    volume = f"{PROJECT}_openbao_data"
    removed: list[bool] = []

    def lose() -> None:
        compose(env, "stop", "openbao")
        compose(env, "rm", "-f", "openbao")
        removed.append(sh(["docker", "volume", "rm", volume]).returncode == 0)
        compose(env, "up", "-d", "--no-deps", "--no-build", "openbao")

    main = openbao_snapshot.Cluster(
        name="openbao",
        prefix=["docker", "compose", "-p", PROJECT, "-f", str(COMPOSE), "exec", "-T", "openbao"],
        host_env=env,
        lose=lose,
    )
    lose()
    main.status()
    main.ready()
    removed.clear()

    def make_other(suffix: str) -> openbao_snapshot.Cluster:
        return openbao_snapshot.docker_cluster(f"{PROJECT}-p3b-{suffix}", f"{PROJECT}-openbao")

    for label, ok, detail in openbao_snapshot.scenario(
        INTERNAL / "openbao/snapshot.sh", main, make_other
    ):
        live_check("P18", label, ok, detail)
    live_check(
        "P18",
        "the data was lost with its volume (the compose volume deleted, not only the container)",
        removed == [True],
        removed,
    )


def _upload_ca(env: dict[str, str], directory: Path) -> Path:
    """The placement CA certificate the browser trusts for the upload store (public, no key)."""
    out = sh(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{PROJECT}_seaweedfs_upload_ca:/ca:ro",
            PY,
            "cat",
            "/ca/ca.pem",
        ],
        env=env,
        timeout=120,
    )
    path = directory / "upload-ca.pem"
    path.write_text(out.stdout, encoding="utf-8")
    return path


def _connects(env: dict[str, str], service: str, host: str, port: int) -> bool | None:
    """Whether a TCP connection from `service`'s own network namespace reaches host:port."""
    cid = running_containers(env).get(service)
    if not cid:
        return None
    code = (
        "import socket,sys\n"
        "try:\n"
        f" socket.create_connection(({host!r}, {port}), timeout=5).close(); print('reached')\n"
        "except OSError as e:\n print('refused', type(e).__name__)\n"
    )
    out = sh(
        ["docker", "run", "--rm", "-i", "--network", f"container:{cid}", PY, "python", "-"],
        env=env,
        timeout=120,
        inp=code,
    )
    return "reached" in out.stdout


def upload_live_checks(env: dict[str, str], secrets_env: dict[str, str]) -> None:
    """P14/P15 (FTF-R008-P2c-U): a browser's real resumable upload, from the host, through the API
    front door and the upload store's front door (the placement CA, the one name both sign),
    ends as a stored object whose verified sha256 is the bytes' own; the store answers only the
    web origin's CORS preflight, refuses every unsigned verb, holds each identity to its scope
    and accepts no Factory identity; the web UI's policy names exactly that origin; the store
    has no egress."""
    import uuid

    import upload_journey

    ids = {k: str(uuid.uuid4()) for k in ("org", "workspace", "project", "connection")}
    subject = "upload-journey-" + ids["org"][:8]
    # U-F2 (FTF-R008-P2c-MA): a second organization, its own member and session.
    other = {k: str(uuid.uuid4()) for k in ("org", "workspace", "project", "connection")}
    other_subject = "upload-journey-" + other["org"][:8]
    seeded = compose(
        env,
        "exec",
        "-T",
        "-u",
        "postgres",
        "postgres",
        "psql",
        "-d",
        "factory",
        "-v",
        "ON_ERROR_STOP=1",
        "-Atc",
        " ".join(
            upload_journey.seed_sql(
                org=tenant["org"],
                workspace=tenant["workspace"],
                project=tenant["project"],
                connection=tenant["connection"],
                issuer=SETTINGS["SOVRA_OIDC_ISSUER"],
                subject=who,
            )
            for tenant, who in ((ids, subject), (other, other_subject))
        ),
    )
    live_check(
        "P14",
        "the upload tenant and a second organization are seeded",
        seeded.returncode == 0,
        seeded.stderr[-600:],
    )
    with tempfile.TemporaryDirectory() as tmp:
        params = {
            "repo": str(ROOT),
            "api": {"scheme": "http", "host": "127.0.0.1", "port": 8080},
            "store": {
                "name": "seaweedfs-upload",
                "port": 8333,
                "dial": "127.0.0.1",
                "cafile": str(_upload_ca(env, Path(tmp))),
            },
            "origin": SETTINGS["SOVRA_PUBLIC_WEB_ORIGIN"],
            "other_origin": "http://127.0.0.1:3001",
            "cookie": upload_journey.session_cookie(
                str(ROOT),
                secrets_env["SOVRA_SESSION_SIGNING_KEY"].encode("utf-8"),
                issuer=SETTINGS["SOVRA_OIDC_ISSUER"],
                subject=subject,
            ),
            "org": ids["org"],
            "project": ids["project"],
            "connection": ids["connection"],
            "bucket": UPLOAD_BUCKET,
            "api_keys": [
                secrets_env["SOVRA_S3_UPLOAD_API_ACCESS_KEY"],
                secrets_env["SOVRA_S3_UPLOAD_API_SECRET_KEY"],
            ],
            "reader_keys": [
                secrets_env["SOVRA_S3_UPLOAD_READER_ACCESS_KEY"],
                secrets_env["SOVRA_S3_UPLOAD_READER_SECRET_KEY"],
            ],
            "factory_keys": [
                secrets_env["SOVRA_S3_FACTORY_ACCESS_KEY"],
                secrets_env["SOVRA_S3_FACTORY_SECRET_KEY"],
            ],
            "foreign": {
                "org": other["org"],
                "project": other["project"],
                "connection": other["connection"],
                "cookie": upload_journey.session_cookie(
                    str(ROOT),
                    secrets_env["SOVRA_SESSION_SIGNING_KEY"].encode("utf-8"),
                    issuer=SETTINGS["SOVRA_OIDC_ISSUER"],
                    subject=other_subject,
                ),
            },
        }
        try:
            steps = upload_journey.run_journey(params)["steps"]
        except Exception as exc:  # noqa: BLE001 -- a journey that cannot run is RED
            steps = {"the journey runs": [False, f"{type(exc).__name__}: {exc}"]}
    live_check("P14", "the upload journey ran every step", len(steps) >= 30, sorted(steps))
    for name, (ok, detail) in steps.items():
        live_check("P14", name, ok, detail)
    # P15 the web UI's Content-Security-Policy names the upload origin, the one the store answers.
    import urllib.request

    try:
        with urllib.request.urlopen("http://127.0.0.1:3000/", timeout=10) as resp:
            csp = resp.headers.get("Content-Security-Policy", "")
    except OSError as exc:
        csp = f"error {type(exc).__name__}"
    connect = next((d for d in csp.split("; ") if d.startswith("connect-src ")), "")
    live_check(
        "P15",
        "the web UI's connect-src is exactly itself, the API and the upload store's origin",
        connect == f"connect-src 'self' {SETTINGS['SOVRA_PUBLIC_API_URL']} {UPLOAD_ORIGIN}",
        csp,
    )
    # P15 the clients' CA volume (mounted into the API and the CORS job) holds only the CA
    # certificate: no key reaches them.
    listing = sh(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{PROJECT}_seaweedfs_upload_ca:/ca:ro",
            PY,
            "ls",
            "-A",
            "/ca",
        ],
        env=env,
        timeout=120,
    )
    live_check(
        "P15",
        "the upload CA volume holds exactly ca.pem (no key)",
        listing.returncode == 0 and listing.stdout.split() == ["ca.pem"],
        listing.stdout + listing.stderr[-300:],
    )
    # P15 the CORS job ran with the API's identity and exited 0 (the API depends on it).
    job = compose(env, "ps", "-a", "--format", "json", "upload-bucket")
    live_check(
        "P15",
        "upload-bucket wrote and read back the CORS rule (exit 0)",
        '"ExitCode":0' in job.stdout.replace(" ", ""),
        job.stdout[-400:],
    )
    cors_restore_live_checks(env)
    # P15 no egress from the upload store; the same probe from the web front door (on `edge`)
    # reaches the same outside address, so the probe can fail.
    outside = ("1.1.1.1", 443)
    control = _connects(env, "factory-web", *outside)
    store = _connects(env, "seaweedfs-upload", *outside)
    live_check(
        "P15",
        "the upload store reaches no outside address; the web front door does (control)",
        control is True and store is False,
        {"factory-web": control, "seaweedfs-upload": store},
    )
    net = sh(
        ["docker", "network", "inspect", f"{PROJECT}_upload-edge", "--format", "{{json .Options}}"],
        env=env,
    )
    live_check(
        "P15",
        "upload-edge masquerades nothing",
        '"com.docker.network.bridge.enable_ip_masquerade":"false"' in net.stdout,
        net.stdout,
    )


# Run inside a one-off upload-bucket container (its network, its CA, its two secret files): the
# API's own upload identity widens the bucket's CORS rule to every origin and GET, the stated
# limit (SeaweedFS lets any identity that may write the bucket replace its CORS rule). The keys
# are read from the secret files, never from a command line; nothing is printed but a marker.
_WIDEN_CORS = r"""
import os
from pathlib import Path
import boto3
from botocore.config import Config
key = lambda n: Path("/run/secrets", n).read_text(encoding="utf-8").strip()
s3 = boto3.client(
    "s3",
    endpoint_url=os.environ["SOVRA_UPLOAD_S3_ENDPOINT"],
    region_name="us-east-1",
    aws_access_key_id=key("sovra_s3_upload_api_access_key"),
    aws_secret_access_key=key("sovra_s3_upload_api_secret_key"),
    config=Config(s3={"addressing_style": "path"}),
)
s3.put_bucket_cors(
    Bucket=os.environ["SOVRA_UPLOAD_S3_BUCKET"],
    CORSConfiguration={"CORSRules": [{
        "AllowedOrigins": ["*"], "AllowedMethods": ["GET", "PUT"], "AllowedHeaders": ["*"],
    }]},
)
print("widened")
"""


def cors_restore_live_checks(env: dict[str, str]) -> None:
    """P15 (FTF-R008-P2c-U, Control-plane ruling (2)): CORS is defence in depth, not the access
    control (a presigned URL carries its own authorisation), and its stated limit is that the
    API's identity can rewrite the rule. The control is that upload-bucket rewrites the rule and
    reads it back on every start: widen it live with that identity (another origin's preflight is
    then granted, so the check can fail), rerun the job, and the other origin is refused again
    while the web origin is still answered."""
    import upload_journey

    origin = SETTINGS["SOVRA_PUBLIC_WEB_ORIGIN"]
    other = "http://127.0.0.1:3001"
    path = f"/{UPLOAD_BUCKET}/cors-restore-probe"
    with tempfile.TemporaryDirectory() as tmp:
        store = {
            "name": "seaweedfs-upload",
            "port": 8333,
            "dial": "127.0.0.1",
            "cafile": str(_upload_ca(env, Path(tmp))),
        }

        def granted(who: str) -> tuple[bool, str]:
            try:
                s, h, _ = upload_journey._call(
                    store, "OPTIONS", path, {"Origin": who, "Access-Control-Request-Method": "PUT"}
                )
            except OSError as exc:
                return False, f"error {type(exc).__name__}"
            allow = h.get("access-control-allow-origin")
            return s == 200 and allow in (who, "*"), f"{s} {allow}"

        base = ["docker", "compose", "-p", PROJECT, "-f", str(COMPOSE), "run", "--rm", "--no-deps"]
        widen = sh(
            [*base, "-T", "--entrypoint", "python", "upload-bucket", "-"], env=env, inp=_WIDEN_CORS
        )
        live_check(
            "P15",
            "the API's upload identity can widen the CORS rule (the stated limit, reproduced)",
            widen.returncode == 0 and "widened" in widen.stdout,
            (widen.stdout + widen.stderr)[-600:],
        )
        widened = granted(other)
        live_check(
            "P15", "after widening, another origin's preflight is granted", widened[0], widened[1]
        )
        rerun = sh([*base, "-T", "upload-bucket"], env=env)
        live_check(
            "P15",
            "upload-bucket rerun rewrites and reads back the rule (exit 0)",
            rerun.returncode == 0,
            (rerun.stdout + rerun.stderr)[-600:],
        )
        after_other, after_web = granted(other), granted(origin)
        live_check(
            "P15",
            "after the rerun, another origin is refused again and the web origin is answered",
            not after_other[0] and after_web[0],
            {"other": after_other[1], "web": after_web[1]},
        )


# A sampler in the same container as the start step: every process's command line, read over and
# over until the step ends, is compared with every mounted secret's value (fixed strings, from a
# file, never from a command line). Prints counts only, never a value.
ARGV_SAMPLER = r"""
for f in /run/secrets/*; do cat "$f"; echo; done | grep -v '^$' > /tmp/.sovra-sv
rm -f /tmp/.sovra-done
(
  n=0
  while [ ! -e /tmp/.sovra-done ]; do
    for p in /proc/[0-9]*; do { tr '\000' '\n' < "$p/cmdline"; } 2>/dev/null; echo; done
    n=$((n + 1)); echo "$n" > /tmp/.sovra-n
  done | grep -cFf /tmp/.sovra-sv > /tmp/.sovra-hits
) &
sampler=$!
sleep 1
STEP
touch /tmp/.sovra-done; wait $sampler
echo "argv_samples=$(cat /tmp/.sovra-n) argv_hits=$(cat /tmp/.sovra-hits)"
rm -f /tmp/.sovra-sv /tmp/.sovra-hits /tmp/.sovra-n /tmp/.sovra-done
"""


def argv_control(argument: str, passes: int = 2) -> str:
    """The sampler's control step (FTF-R008-P2a2b-F3): a process whose command line carries
    `argument` stays alive until the sampler has finished two full passes after its command line
    is in place -- so one whole pass runs while it is there -- or 5 s, whichever comes first (a
    sampler that never advances then shows no hit and the control fails loudly). A fixed 30 ms life
    could fall between two passes: 189 samples, 0 hits, on #1467's run."""
    return (
        f'python3 -c "import time; time.sleep(30)" {argument} & c=$!; i=0; '
        # The fork shows the shell's own command line until it has exec'd python3: wait for the
        # first argument to be python3 itself, not for text the shell's script also contains.
        'until tr "\\000" "\\n" < /proc/$c/cmdline 2>/dev/null | head -n 1 | grep -qx python3 '
        "|| [ $i -ge 200 ]; do sleep 0.005; i=$((i + 1)); done; "
        # The sampler rewrites its pass counter each pass (the file is empty for an instant), so a
        # read that is not a number is read again: never taken as 0, which would end the wait.
        "passes() { v=; j=0; while :; do v=$(cat /tmp/.sovra-n 2>/dev/null); "
        "case $v in ''|*[!0-9]*) [ $j -ge 100 ] && v=0 && break; j=$((j + 1)); sleep 0.001;; "
        "*) break;; esac; done; echo $v; }; "
        "n0=$(passes); i=0; "
        f'while [ "$(passes)" -lt $((n0 + {passes})) ] '
        "&& [ $i -lt 500 ]; do sleep 0.01; i=$((i + 1)); done; "
        "kill $c 2>/dev/null; wait $c 2>/dev/null"
    )


ARGV_CONTROL_SECRET = '"$(cat /run/secrets/sovra_db_temporal)"'
ARGV_CONTROL_PLAIN = '"not-a-mounted-secret"'


def _still_running(cmd: str, seconds: int) -> str:
    """A long-running start step (A3): `cmd` runs in the background for `seconds` and passes
    (step_ok=1) only if it is still running then, its secret-using start-up done and not failed;
    it is then stopped. Its exit status is not used: images differ in what `timeout` returns (the
    Postgres image's exits 0 after a smart shutdown)."""
    return (
        f"{cmd} > /dev/null 2>&1 & p=$!; sleep {seconds}; "
        "if kill -0 $p 2>/dev/null; then echo step_ok=1; kill $p; fi; wait $p; echo step_rc=$?"
    )


# (service, the step it runs, run options): each the shipped service through `docker compose run`
# with its own image, secrets and mounts; a long-running process is stopped after its secret-using
# start-up steps.
ARGV_STEPS = (
    ("temporal-schema", "sh /etc/sovra/schema.sh > /dev/null 2>&1 && echo step_ok=1", ()),
    ("opensearch", _still_running("sh /etc/sovra/start.sh", 40), ()),
    ("argilla-server", _still_running("bash /etc/sovra/start.sh server", 90), ()),
    ("mlflow", _still_running("sh /opt/mlflow/entrypoint.sh", 60), ()),
    # FTF-R008-P2c-U: the upload store fills both identities' keys into its identity file; on a
    # data directory of its own, never the running store's volume.
    (
        "seaweedfs-upload",
        _still_running("sh /etc/sovra/start.sh upload", 40),
        ("-v", "/tmp/sovra-argv-upload-data:/data"),
    ),
    # FTF-R008-P2c-U: the API reads its upload identity's keys (api.sh) as it starts.
    ("factory-api", _still_running("sh /srv/sovra/infra/internal/factory/run.sh", 40), ()),
    (
        "postgres",
        _still_running("docker-entrypoint.sh postgres -c hba_file=/etc/sovra/pg_hba.conf", 60),
        ("-e", "PGDATA=/tmp/sovra-argv-pgdata"),
    ),
)


def argv_sample(env: dict[str, str], service: str, step: str, opts: tuple[str, ...]) -> str:
    script = ARGV_SAMPLER.replace("STEP", step + " || true")
    out = compose(
        env,
        "run",
        "--rm",
        "--no-deps",
        "-T",
        *opts,
        "--entrypoint",
        "sh",
        service,
        "-c",
        script,
        timeout=600,
    )
    return (out.stdout + out.stderr).strip()[-400:]


def argv_live_checks(env: dict[str, str]) -> None:
    """P13: during each changed start step (PostgreSQL's role init, the Temporal schema tool,
    OpenSearch's password hashing, Argilla's owner creation, MLflow's URL encoding, the upload
    store's identity fill and the API's upload keys, FTF-R008-P2c-U) no process's
    command line holds a mounted secret's value; a step that does put one there is caught."""
    control = argv_sample(env, "temporal-schema", argv_control(ARGV_CONTROL_SECRET), ())
    live_check(
        "P13",
        "the command-line sampler catches a secret placed on a command line (control)",
        re.search(r"argv_samples=[1-9]\d* argv_hits=[1-9]", control),
        control,
    )
    # The same control without the secret is not counted: the check above cannot pass vacuously.
    plain = argv_sample(env, "temporal-schema", argv_control(ARGV_CONTROL_PLAIN), ())
    live_check(
        "P13",
        "the same control without a secret on its command line counts no hit",
        re.search(r"argv_samples=[1-9]\d* argv_hits=0\b", plain),
        plain,
    )
    for service, step, opts in ARGV_STEPS:
        out = argv_sample(env, service, step, opts)
        live_check(
            "P13",
            f"{service}: no command line during its start holds a mounted secret's value",
            "step_ok=1" in out and re.search(r"argv_samples=[1-9]\d* argv_hits=0(?!\d)", out),
            out,
        )


def bucket_wait_probes(env: dict[str, str], secrets_env: dict[str, str]) -> None:
    import time

    factory_keys = {
        "K": secrets_env["SOVRA_S3_FACTORY_ACCESS_KEY"],
        "S": secrets_env["SOVRA_S3_FACTORY_SECRET_KEY"],
    }
    s3_script = (
        "import os, boto3\n"
        "s3 = boto3.client('s3', endpoint_url='http://seaweedfs-factory:8333', region_name='us-east-1',"
        " aws_access_key_id=os.environ['K'], aws_secret_access_key=os.environ['S'])\n"
        "import sys\n"
        "if sys.argv[1] == 'drop':\n"
        "    s3.delete_bucket(Bucket='sovra-evaluation')\n"
        "print('buckets=' + ','.join(sorted(b['Name'] for b in s3.list_buckets()['Buckets'])))\n"
    )

    def factory_s3(action: str) -> str:
        out = run_in(
            "data",
            f"{PROJECT}-mlflow",
            factory_keys,
            ["-c", s3_script, action],
            entrypoint="python3",
        )
        return next((x for x in out.splitlines() if x.startswith("buckets=")), out)

    def run_job(service: str, wait_seconds: int) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [
                "docker",
                "compose",
                "-p",
                PROJECT,
                "-f",
                str(COMPOSE),
                "run",
                "--rm",
                "--no-deps",
                "-e",
                f"SOVRA_BUCKET_WAIT_SECONDS={wait_seconds}",
                service,
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    # Storage not usable yet, ready 15 s later: the job still ends with the bucket created.
    factory_s3("drop")
    compose(env, "stop", "seaweedfs-factory", timeout=120)
    job = run_job("factory-buckets", 120)
    time.sleep(15)
    compose(env, "start", "seaweedfs-factory", timeout=120)
    out, _ = job.communicate(timeout=300)
    after = factory_s3("list")
    live_check(
        "P12",
        "factory-buckets started before its storage is usable still ends with the bucket created",
        job.returncode == 0
        and "factory-buckets: attempt 1:" in out
        and "present" in out
        and "sovra-evaluation" in after,
        (job.returncode, out[-800:], after),
    )
    compose(env, "stop", "seaweedfs-mlflow", timeout=120)
    job = run_job("mlflow-bucket", 120)
    time.sleep(15)
    compose(env, "start", "seaweedfs-mlflow", timeout=120)
    out, _ = job.communicate(timeout=300)
    live_check(
        "P12",
        "mlflow-bucket started before its storage is usable waits and ends with its bucket present",
        job.returncode == 0 and "mlflow-bucket: attempt 1:" in out and "present" in out,
        (job.returncode, out[-800:]),
    )

    # Storage never usable: each job fails within its bound and prints the reason.
    for service, store in (
        ("factory-buckets", "seaweedfs-factory"),
        ("mlflow-bucket", "seaweedfs-mlflow"),
    ):
        compose(env, "stop", store, timeout=120)
        started = time.monotonic()
        job = run_job(service, 20)
        out, _ = job.communicate(timeout=300)
        elapsed = time.monotonic() - started
        compose(env, "start", store, timeout=120)
        live_check(
            "P12",
            f"{service} against storage that never becomes usable fails within its bound, with the reason",
            job.returncode == 1
            and f"{service}: storage not usable within 20s:" in out
            and elapsed < 20 + 45,
            (job.returncode, round(elapsed, 1), out[-800:]),
        )
    compose(
        env,
        "up",
        "-d",
        "--no-build",
        "--wait",
        "--wait-timeout",
        "300",
        "seaweedfs-factory",
        "seaweedfs-mlflow",
    )


def failed_services(env: dict[str, str]) -> list[str]:
    """Services that exited non-zero or are unhealthy, from `docker compose ps -a`."""
    ps = compose(env, "ps", "-a", "--format", "json")
    bad: list[str] = []
    for line in ps.stdout.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        for r in row if isinstance(row, list) else [row]:
            exited_badly = r.get("State") == "exited" and r.get("ExitCode") not in (0, None)
            if exited_badly or r.get("Health") == "unhealthy":
                bad.append(str(r.get("Service")))
    return sorted(set(bad))


def print_failed_service_logs(env: dict[str, str]) -> None:
    """Each failed service's own log, in full, before the tail of the rest: a one-shot's error is
    never crowded out by the long-running services' output."""
    for name in failed_services(env):
        log = compose(env, "logs", "--no-color", name)
        print(f"----- {name} (failed) -----")
        print((log.stdout + log.stderr)[-20000:])


def write_operator_manifest(directory: Path) -> Path:
    """The test's operator copy of the committed manifest (FTF-H027-P3b): the committed file plus
    the two declarations an operator adds (the identity provider and the LiteLLM gateway, here at
    one private address). Nothing else changes."""
    doc = json.loads(BOUNDARY_MANIFEST.read_text(encoding="utf-8"))
    network = f"{OPERATOR_SERVICES_ADDRESS}/32"
    doc["surfaces"]["identity"] = [
        {
            "name": "idp",
            "scheme": "http",
            "host": OPERATOR_SERVICES_ADDRESS,
            "port": 8080,
            "network": network,
        }
    ]
    doc["surfaces"]["gateway"] = [
        {
            "name": "litellm",
            "scheme": "http",
            "host": OPERATOR_SERVICES_ADDRESS,
            "port": 4000,
            "network": network,
        }
    ]
    path = directory / "boundary.json"
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o644)
    return path


def run_api_start(env: dict[str, str], manifest: Path) -> tuple[int | None, str]:
    """Starts the real API entry point once, with `manifest` mounted, and returns its exit code
    and output; None when it was still running after two minutes (it started)."""
    try:
        run = compose(
            {**env, "SOVRA_BOUNDARY_MANIFEST": str(manifest)},
            "run",
            "--rm",
            "--no-deps",
            "factory-api",
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return None, ""
    return run.returncode, run.stdout + run.stderr


_API_BOUNDARY_PROBE = r"""
import ipaddress, json, os
import packages.security.privacy_boundary as pb
from packages.integrations.mlflow.client import MlflowClient, MlflowClientError
from packages.security.url_policy import ConnectionPolicy
out = {"manifest": os.environ.get("SOVRA_PRIVATE_BOUNDARY")}
boundary = pb.runtime_private_boundary()
out["boundary"] = boundary.boundary_id if boundary else None
# The registry surface's product adapter, with a caller policy that admits the placement's
# private plain-http endpoints (the boundary, not this policy, decides which are declared).
policy = ConnectionPolicy(
    name="placement-registry",
    allowed_schemes=frozenset({"http", "https"}),
    allowed_ports=frozenset({443, 5000, 9200}),
    explicit_private_allowlist=(ipaddress.ip_network("10.231.0.0/16"),),
)
for label, base in (
    ("declared", "http://mlflow:5000"),
    ("undeclared_in_placement", "http://opensearch:9200"),
    ("outside", "https://example.com"),
):
    before = len(pb.refusal_events())
    try:
        MlflowClient(base, policy, timeout=10).search_runs_by_tag("0", "k", "v")
        result = ["answered", ""]
    except MlflowClientError as exc:
        result = [type(exc).__name__, str(exc)[:160]]
    out[label] = {"result": result, "events": [list(e) for e in pb.refusal_events()[before:]]}
print(json.dumps(out))
"""


# FTF-H027-P4c-B3: the product's own component health, for STORED bindings, in the API container.
# argv[1]: "seed" creates an organization and an MLflow and an Argilla binding through the product's
# create path (the write path admits their plain-http endpoints only because the loaded boundary
# declares them on the kind's surface) and validates both; "removed" first points the process at
# a copy of the mounted manifest without those two surface entries, then validates the same stored
# bindings and tries one more create; "stopped" validates them with the components stopped.
_API_HEALTH_PROBE = r"""
import json, os, sys, tempfile, uuid
phase = sys.argv[1]
if phase == "removed":
    doc = json.load(open(os.environ["SOVRA_PRIVATE_BOUNDARY"]))
    doc["surfaces"]["registry"] = []
    doc["surfaces"]["review"] = []
    path = os.path.join(tempfile.mkdtemp(), "boundary.json")
    with open(path, "w") as f:
        json.dump(doc, f)
    os.environ["SOVRA_PRIVATE_BOUNDARY"] = path
import packages.security.privacy_boundary as pb
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.auth.organization_workspace_schema import Organization, set_tenant_context
from app.component_bindings import component_binding_crud as crud
from app.component_bindings.component_binding_schema import ComponentBindingValidationError
from app.db.tenant_context import TenantContext
env = dict(x.split("=", 1) for x in open("/proc/1/environ").read().split("\0") if "=" in x)
engine = create_engine(env["SOVRA_DATABASE_URL"], connect_args={"password": env["PGPASSWORD"]})
actor = crud.ActorInfo(actor_type="system", actor_id="placement-b3", request_id="placement-b3")
ENDPOINTS = {"mlflow": "http://mlflow:5000/health", "argilla": "http://argilla-server:6900/api/v1/version"}
out = {}
with Session(engine) as s:
    if phase == "seed":
        org = uuid.uuid4()
        set_tenant_context(s, org)
        s.add(Organization(id=org, name="Placement B3", slug="placement-b3-" + org.hex[:8]))
        s.flush()
        ids = {}
        for key, url in ENDPOINTS.items():
            b = crud.create_component_binding(
                s, TenantContext(organization_id=org), component_key=key,
                deployment_mode="internal_service", approved_endpoint=url, actor=actor,
            )
            ids[key] = str(b.id)
        s.commit()
        out["org"], out["ids"] = str(org), ids
    else:
        org = uuid.UUID(sys.argv[2])
        ids = json.loads(sys.argv[3])
    for key, bid in ids.items():
        set_tenant_context(s, org)
        before = len(pb.refusal_events())
        try:
            b = crud.validate_component_binding(
                s, TenantContext(organization_id=org), uuid.UUID(bid), actor=actor
            )
            result = [b.health_result, b.health_detail]
            s.commit()
        except crud.ComponentBindingNotPermittedError as exc:
            s.rollback()
            result = ["refused", type(exc).__name__]
        out[key] = {"result": result, "events": [list(e) for e in pb.refusal_events()[before:]]}
    if phase == "removed":
        set_tenant_context(s, org)
        try:
            crud.create_component_binding(
                s, TenantContext(organization_id=org), component_key="mlflow",
                deployment_mode="internal_service", approved_endpoint=ENDPOINTS["mlflow"], actor=actor,
            )
            out["create"] = "created"
        except ComponentBindingValidationError as exc:
            out["create"] = getattr(exc, "code", type(exc).__name__)
        s.rollback()
print(json.dumps(out))
"""


def boundary_live_checks(env: dict[str, str]) -> None:
    """FTF-H027-P3b: the placement runs with its private boundary enforced."""
    # PB1 the API process runs with the mounted manifest, and the boundary is loaded.
    out = compose(env, "exec", "-T", "factory-api", "python", "-c", _API_BOUNDARY_PROBE)
    try:
        got = json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        got = {}
    live_check(
        "PB1",
        "factory-api: SOVRA_PRIVATE_BOUNDARY names the mounted manifest and the boundary loads",
        got.get("manifest") == BOUNDARY_MANIFEST_PATH
        and got.get("boundary") == "sovra-internal-compact",
        (out.returncode, out.stdout[-400:], out.stderr[-600:]),
    )
    # PB2 routed: the registry surface's product adapter (MlflowClient) reaches MLflow, which
    # answers (it requires authentication, so a 401 is MLflow's own answer): never a policy denial
    # and no refusal event. (The component health check cannot be used here: its product policy
    # is https-only and the placement's MLflow listens on plain http.)
    declared = got.get("declared") or {}
    result = declared.get("result") or []
    live_check(
        "PB2",
        "factory-api: a declared component (MLflow on registry) answers through the boundary",
        bool(result)
        and (result[0] == "answered" or str(result[1]).startswith("MLflow returned HTTP"))
        and declared.get("events") == [],
        declared,
    )
    # PB3 refused: an undeclared in-placement name and an outside name, typed, one event each.
    for label in ("undeclared_in_placement", "outside"):
        entry = got.get(label) or {}
        res = entry.get("result") or ["", ""]
        live_check(
            "PB3",
            f"factory-api: {label.replace('_', ' ')} is refused by the boundary, typed",
            res[0] == "TrackingRejectedError"
            and "destination denied by policy" in res[1]
            and len(entry.get("events") or []) == 1
            and (entry.get("events") or [[None]])[0][0] == "registry",
            entry,
        )
    # PB4 the training worker's real entry point: its object store probe through the boundary is
    # refused for an undeclared in-placement store and for an outside host (P11 shows the
    # declared one passing).
    for label, host in (
        ("an undeclared in-placement store", "seaweedfs-mlflow"),
        ("an outside host", "s3.amazonaws.com"),
    ):
        run = compose(
            env,
            "run",
            "--rm",
            "--no-deps",
            "-e",
            f"SOVRA_STORAGE_S3_HOST={host}",
            "training-worker",
            "validate-environment",
            "--min-gpu-vram-gb",
            "16",
            "--precision",
            "bf16",
            "--min-free-storage-gb",
            "1",
            timeout=600,
        )
        live_check(
            "PB4",
            f"training worker: {label} is refused by the boundary (object_store_outside_boundary)",
            run.returncode == 3 and "object_store_outside_boundary" in run.stdout,
            (run.returncode, run.stdout[-600:], run.stderr[-400:]),
        )
    # PB5 start: the committed manifest alone (no identity provider declared) stops the API at
    # start with the typed reason; with the identity provider declared but no gateway, the
    # gateway's typed reason. Neither ever serves.
    with tempfile.TemporaryDirectory() as tmp:
        no_gateway = json.loads(write_operator_manifest(Path(tmp)).read_text(encoding="utf-8"))
        no_gateway["surfaces"]["gateway"] = []
        no_gateway_path = Path(tmp) / "no-gateway.json"
        no_gateway_path.write_text(json.dumps(no_gateway), encoding="utf-8")
        no_gateway_path.chmod(0o644)
        # FTF-H027-P3c-1a: the operator's manifest without the browser origin the API admits.
        no_browser = json.loads(write_operator_manifest(Path(tmp)).read_text(encoding="utf-8"))
        no_browser["surfaces"]["browser"] = []
        no_browser_path = Path(tmp) / "no-browser.json"
        no_browser_path.write_text(json.dumps(no_browser), encoding="utf-8")
        no_browser_path.chmod(0o644)
        # FTF-R008-P2c-U: the operator's manifest without the upload store on `data`.
        no_upload = json.loads(write_operator_manifest(Path(tmp)).read_text(encoding="utf-8"))
        no_upload["surfaces"]["data"] = [
            e for e in no_upload["surfaces"]["data"] if e["host"] != "seaweedfs-upload"
        ]
        no_upload_path = Path(tmp) / "no-upload.json"
        no_upload_path.write_text(json.dumps(no_upload), encoding="utf-8")
        no_upload_path.chmod(0o644)
        for label, manifest, reason in (
            (
                "the committed manifest alone",
                BOUNDARY_MANIFEST,
                IDP_REFUSAL_TEXT,
            ),
            ("no gateway declared", no_gateway_path, GATEWAY_REFUSAL_TEXT),
            ("no browser origin declared", no_browser_path, BROWSER_REFUSAL_TEXT),
            ("no upload store declared", no_upload_path, UPLOAD_REFUSAL_TEXT),
        ):
            code, text = run_api_start(env, manifest)
            live_check(
                "PB5",
                f"factory-api start with {label}: refused with the typed reason, never serving",
                code not in (None, 0) and reason in text,
                (code, text[-800:]),
            )
    # PB9 (FTF-H027-P3c-2) per-deployment evidence: the collector, in a one-off container of the
    # API image with the committed manifest, on the placement's own networks and resolver. Every
    # surface refuses an undeclared destination with no connection, every declared destination
    # is reached, and the resolver's answer for an undeclared public name is pinned as observed.
    run = compose(
        {**env, "SOVRA_BOUNDARY_MANIFEST": str(BOUNDARY_MANIFEST)},
        "run",
        "--rm",
        "--no-deps",
        "--entrypoint",
        "sh",
        "factory-api",
        "-c",
        EVIDENCE_WITH_API_TRUST,
        "sh",
        boundary_evidence_probe.EVIDENCE_SCRIPT,
        timeout=600,
    )
    evidence = boundary_evidence_probe.parse(run.stdout)
    print(boundary_evidence_probe.why(run.stdout), flush=True)
    found = boundary_evidence_probe.problems(
        evidence,
        EVIDENCE_DNS_FORWARDING,
        boundary_evidence_probe.head_commit(ROOT),
        EVIDENCE_UNREACHED,
    )
    live_check(
        "PB9",
        "factory-api image, committed manifest: the collected private-boundary evidence is as "
        f"pinned (dns_forwarding_closed observed {EVIDENCE_DNS_FORWARDING!r}; unreached "
        f"{EVIDENCE_UNREACHED})",
        not found,
        (found, run.returncode, run.stdout[-1500:], run.stderr[-800:]),
    )
    # The same judge is RED for an image built with another commit (a cached rebuild of the
    # last layers under its own tag; removed afterwards).
    fault_tag = f"{PROJECT}-factory-api:commit-fault"
    built = sh(
        [
            "docker",
            "build",
            "-q",
            "--build-arg",
            f"SOVRA_BUILD_COMMIT={boundary_evidence_probe.OTHER_COMMIT}",
            "-f",
            "infra/internal/factory/Dockerfile",
            "-t",
            fault_tag,
            str(ROOT),
        ],
        timeout=2400,
    )
    record = sh(
        ["docker", "run", "--rm", "--entrypoint", "cat", fault_tag, "/srv/sovra/BUILD_COMMIT"]
    )
    sh(["docker", "rmi", "-f", fault_tag])
    wrong = {**evidence, "record": record.stdout}
    live_check(
        "PB9",
        "an image built with another commit is caught: its record is not the checkout's (fault)",
        built.returncode == 0
        and record.stdout == boundary_evidence_probe.OTHER_COMMIT
        and bool(
            boundary_evidence_probe.problems(
                wrong,
                EVIDENCE_DNS_FORWARDING,
                boundary_evidence_probe.head_commit(ROOT),
                EVIDENCE_UNREACHED,
            )
        )
        and not found,
        (built.returncode, built.stderr[-400:], record.stdout[:80], found),
    )


# FTF-H027-P3c-3a: a public name no deployment declares, and what each Factory service must
# still resolve (the placement's own names on the networks that service joins).
DNS_PUBLIC_NAME = "example.com"
DNS_OWN_NAMES = {
    "factory-api": ("postgres", "seaweedfs-factory", "mlflow", "temporal", "argilla-server"),
    "factory-web": ("factory-api",),
    "factory-migrate": ("postgres",),
    "factory-buckets": ("seaweedfs-factory",),
    "upload-bucket": ("seaweedfs-upload",),
    "training-worker": ("postgres", "seaweedfs-factory"),
    "evaluation-worker": ("postgres", "seaweedfs-factory"),
    "orphan-sweeper": ("postgres",),
    "upload-sweeper": ("postgres", "seaweedfs-upload"),
}
# FTF-H027-P3c-3c: a reused engine that joins internal networks only and sets no resolver option
# (MLflow: `data` and `control`). Docker's embedded resolver has no route out of an internal
# network, so the public name gets no answer there too; this row shows it live instead of resting
# on the engine version alone.
DNS_ENGINE_NAMES = {"mlflow": ("postgres",)}
_DNS_PROBE_PY = """
import socket, sys
for name in sys.argv[1:]:
    try:
        socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
        print(name + "=answered")
    except socket.gaierror:
        print(name + "=no_answer")
"""
_DNS_PROBE_NODE = """
const dns = require("dns");
(async () => {
  for (const name of process.argv.slice(1)) {
    await new Promise((done) => dns.lookup(name, (err) => {
      console.log(name + (err ? "=no_answer" : "=answered"));
      done();
    }));
  }
})();
"""


def _dns_answers(stdout: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in stdout.splitlines() if "=" in line)


def dns_live_checks(env: dict[str, str]) -> None:
    """FTF-H027-P3c-3a: inside every Factory service the placement's own names resolve and a
    public name gets no answer."""
    for service, own in {**DNS_OWN_NAMES, **DNS_ENGINE_NAMES}.items():
        names = [*own, DNS_PUBLIC_NAME]
        probe = (
            ["node", "-e", _DNS_PROBE_NODE]
            if service == "factory-web"
            else ["python", "-c", _DNS_PROBE_PY]
        )
        # One-off container of the service as the compose file defines it (its networks, its
        # resolver options); `--no-deps`: the stores are already up.
        run = compose(
            env,
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--entrypoint",
            probe[0],
            service,
            *probe[1:],
            *names,
            timeout=300,
        )
        got = _dns_answers(run.stdout)
        live_check(
            "PB10",
            f"{service}: its own names resolve ({', '.join(own)}) and {DNS_PUBLIC_NAME} gets no "
            "answer",
            got == {**dict.fromkeys(own, "answered"), DNS_PUBLIC_NAME: "no_answer"},
            (got, run.returncode, run.stderr[-600:]),
        )
    # The same probe is RED without the resolver option: the API image on the API's own
    # networks, with the engine's default resolver, gets an answer for the public name.
    create = sh(
        [
            "docker",
            "create",
            "--network",
            f"{PROJECT}_edge",
            "--entrypoint",
            "python",
            f"{PROJECT}-factory-api",
            "-c",
            _DNS_PROBE_PY,
            "postgres",
            DNS_PUBLIC_NAME,
        ]
    )
    cid = create.stdout.strip()
    sh(["docker", "network", "connect", f"{PROJECT}_data", cid])
    opened = sh(["docker", "start", "-a", cid], timeout=300)
    sh(["docker", "rm", "-f", cid])
    got = _dns_answers(opened.stdout)
    live_check(
        "PB10",
        "without the resolver option the same probe gets an answer for the public name (fault)",
        got == {"postgres": "answered", DNS_PUBLIC_NAME: "answered"},
        (got, create.returncode, opened.returncode, opened.stderr[-600:]),
    )


def health_live_checks(env: dict[str, str]) -> None:
    """FTF-H027-P4c-B3: the product's own health function for stored MLflow and Argilla bindings,
    in the API container with the operator manifest."""

    def run_probe(*args: str) -> dict[str, Any]:
        res = compose(env, "exec", "-T", "factory-api", "python", "-c", _API_HEALTH_PROBE, *args)
        try:
            got: dict[str, Any] = json.loads(res.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            got = {"_raw": (res.returncode, res.stdout[-600:], res.stderr[-1200:])}
        return got

    seed = run_probe("seed")
    # PB6 declared: both stored bindings are created over plain http (declared on their own
    # surfaces) and are healthy through the boundary, with no refusal event.
    for key in ("mlflow", "argilla"):
        entry = seed.get(key) or {}
        live_check(
            "PB6",
            f"factory-api: the stored {key} binding (declared http) is healthy, no refusal event",
            entry.get("result") == ["healthy", "http_200"] and entry.get("events") == [],
            seed,
        )
    org, ids = seed.get("org"), seed.get("ids")
    if not (isinstance(org, str) and isinstance(ids, dict)):
        live_check("PB6", "factory-api: the stored bindings were created", False, seed)
        return
    # PB7 the committed manifest's surface entry removed: the boundary refusal, one event on the
    # kind's surface; a new create over plain http is refused at write time.
    removed = run_probe("removed", org, json.dumps(ids))
    for key, surface in (("mlflow", "registry"), ("argilla", "review")):
        entry = removed.get(key) or {}
        live_check(
            "PB7",
            f"factory-api: {key} with its {surface} entry removed is the boundary refusal, one event",
            entry.get("result") == ["refused", "ComponentBindingNotPermittedError"]
            and [e[0] for e in entry.get("events") or []] == [surface],
            removed,
        )
    live_check(
        "PB7",
        "factory-api: a new plain-http MLflow binding is refused at write time when undeclared",
        removed.get("create") == "approved_endpoint_http_not_declared",
        removed,
    )
    # PB8 declared but stopped: unhealthy, connection failed, no refusal event (Law 17).
    stop = compose(env, "stop", "mlflow", "argilla-server", timeout=300)
    stopped = run_probe("stopped", org, json.dumps(ids))
    for key in ("mlflow", "argilla"):
        entry = stopped.get(key) or {}
        live_check(
            "PB8",
            f"factory-api: the stored {key} binding with the component stopped is unhealthy "
            "(connection failed), no refusal event",
            stop.returncode == 0
            and entry.get("result") == ["unhealthy", "connection_failed"]
            and entry.get("events") == [],
            (stop.returncode, stopped),
        )


def run_live() -> int:
    # FTF-H027-P3b: the operator's copy of the manifest, for every compose call of this run
    # (live() builds its own environment from os.environ).
    manifest_dir = Path(tempfile.mkdtemp(prefix="sovra-boundary-"))
    manifest_dir.chmod(0o755)
    os.environ["SOVRA_BOUNDARY_MANIFEST"] = str(write_operator_manifest(manifest_dir))
    secrets_env = {name: "Aa1-" + secrets.token_hex(16) for name in SECRET_VARS}
    # The evaluation artifacts' SSE-C key is base64 of 32 bytes (case_artifact_writer.py).
    secrets_env["SOVRA_EVALUATION_SSE_C_KEY"] = base64.b64encode(secrets.token_bytes(32)).decode()
    secrets_env["SOVRA_ADAPTER_PACKAGE_SSE_C_KEY"] = base64.b64encode(
        secrets.token_bytes(32)
    ).decode()
    env = {**os.environ, **secrets_env, **SETTINGS}
    build_args = []
    ca = os.environ.get("SOVRA_BUILD_CA")
    if ca:
        build_args = ["--secret", f"id=build_ca,src={ca}"]
    try:
        for name in ("mlflow", "openbao"):
            print(f"+ docker build {name}", flush=True)
            b = sh(
                [
                    "docker",
                    "build",
                    "-q",
                    *build_args,
                    "-t",
                    f"{PROJECT}-{name}",
                    str(INTERNAL / name),
                ],
                env=env,
                timeout=2400,
            )
            if b.returncode != 0:
                print(b.stdout[-2000:], b.stderr[-2000:])
                return 1
        sh(["docker", "tag", f"{PROJECT}-mlflow", f"{PROJECT}-mlflow-bucket"])
        for name, dockerfile, extra in (
            (
                "factory-api",
                "infra/internal/factory/Dockerfile",
                # FTF-H027-P3c-2: the image records the commit it is built from.
                ["--build-arg", f"SOVRA_BUILD_COMMIT={boundary_evidence_probe.head_commit(ROOT)}"],
            ),
            (
                "factory-web",
                "infra/internal/web/Dockerfile",
                [
                    "--build-arg",
                    f"NEXT_PUBLIC_API_BASE_URL={SETTINGS['SOVRA_PUBLIC_API_URL']}",
                    # FTF-R008-P2c-U: the compose file's own value (S19 pins them equal).
                    "--build-arg",
                    f"NEXT_PUBLIC_UPLOAD_ORIGIN={UPLOAD_ORIGIN}",
                ],
            ),
        ):
            print(f"+ docker build {name}", flush=True)
            b = sh(
                [
                    "docker",
                    "build",
                    "-q",
                    *build_args,
                    *extra,
                    "-f",
                    str(ROOT / dockerfile),
                    "-t",
                    f"{PROJECT}-{name}",
                    str(ROOT),
                ],
                env=env,
                timeout=2400,
            )
            if b.returncode != 0:
                print(b.stdout[-2000:], b.stderr[-2000:])
                return 1
        for name in (
            "factory-migrate",
            "factory-buckets",
            "upload-bucket",
            "training-worker",
            "evaluation-worker",
            "orphan-sweeper",
            "upload-sweeper",
        ):
            sh(["docker", "tag", f"{PROJECT}-factory-api", f"{PROJECT}-{name}"])
        print("+ docker compose up --wait", flush=True)
        up = compose(env, "up", "-d", "--no-build", "--wait", "--wait-timeout", "900")
        if up.returncode != 0:
            print(up.stdout[-3000:], up.stderr[-3000:])
            print_failed_service_logs(env)
            print(compose(env, "logs", "--tail", "40").stdout[-6000:])
            return 1
        live(secrets_env)
    finally:
        compose(env, "down", "-v", "--remove-orphans", timeout=600)
    if _live_failures:
        print(f"\nFTF-R008 placement live: {len(_live_failures)} FAILED")
        for f in _live_failures:
            print("  -", f)
        return 1
    print("\nFTF-R008 placement live: all checks passed")
    return 0


def main(argv: list[str]) -> int:
    rc = run_static()
    if rc or "--static-only" in argv:
        return rc
    return run_live()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
