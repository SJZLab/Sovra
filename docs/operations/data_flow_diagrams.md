# Data-flow diagrams (FTF-1804)

Version 1. Written against `main` at ce241a18 (2026-12-02), which includes FTF-H027-P4c-A and its
`gateway` boundary surface.

This page maps where Factory data goes. It covers seven categories: source, browser, control, data,
history, model and telemetry. It describes what the code does, not what the Release 1
specification asks for.

The map in section 6 is not typed in and trusted. `tests/documentation/test_ftf_1804.py` derives
each list below from the repository and fails when the page differs from the code:

- **Boundary surfaces.** These come from `packages/security/privacy_boundary.py`
  (`BOUNDARY_SURFACES`, the FTF-0901 effect surface of each, and where the boundary refuses a raw
  body).
- **Declared endpoints.** These come from the committed manifest
  `infra/policies/private_data_plane.yaml`, together with its profile and digest.
- **Route groups.** These are the routers `apps/api/app/main.py` mounts. The test also builds the
  real app and checks that every mounted route belongs to a mapped group.
- **Process entry points.** These are every `__main__` module under `apps/api/app` and `workers`,
  with its sub-commands.
- **Outbound call sites.** A call site is every top-level definition that references an outbound
  transport, resolved through its imports. The transports are:
  - the FTF-H006 guard;
  - the private-boundary entry points;
  - the LiteLLM gateway transport;
  - `urllib.request.urlopen` and `build_opener`, `http.client` connections, `socket.create_connection`
    and `sqlalchemy.create_engine`.

  For each call site, the test computes the route it takes and the boundary surface the code names.
  It also computes whether an entry point imports its way to it (`live`) or none does
  (`library-only`).
- **Cluster and Temporal clients.** These are modules that name the `kubectl` binary and modules
  that import `temporalio`.
- **Trust boundaries.** These are the TB table of `docs/operations/security_architecture.md`.

The test also derives two things the page must agree with:

- **The diagrams.** Every flow is drawn exactly once, as a labelled edge in a diagram below, and no
  edge is unlabelled.
- **The strict-privacy statement.** Section 4 states a verdict that the test computes, never one
  the page asserts.

## 1. How to read a flow

Each flow has an id (`F01`...). It names the trust boundary it crosses (TB1–TB10, as defined in the
security architecture), the boundary surface it is policed on (if any), and what crosses that
boundary:

| `crosses` | Meaning |
|---|---|
| `content` | Tenant content can cross: datasets, prompts, model outputs, review records, artifacts. |
| `reference_only` | Only a reference crosses: a repository or model name, a revision or a digest. No tenant dataset or prompt crosses. |
| `identity_only` | Only identity material crosses: OIDC token, refresh and key-set calls. |
| `secret_only` | Only a secret reference is resolved: OpenBao lookups. |
| `health_only` | Only a reachability or health check crosses. |
| `telemetry_only` | Only FTF-0903 content-free events cross. The boundary refuses a raw body on this surface. |

A call site's `route` is computed from the transports it uses:

| `route` | Meaning |
|---|---|
| `boundary` | Always through the private boundary (`*_in_boundary`, `boundary_fetch`, `open_boundary_stream`). |
| `boundary_or_guard` | Through the boundary when `SOVRA_PRIVATE_BOUNDARY` names a manifest. Otherwise through the FTF-H006 guard only (risk R15 in the security architecture). |
| `guard` | Through the FTF-H006 guard only. The boundary never sees it. |
| `profile_checked` | Gated by the project's security-profile check (FTF-H027-P4c-C, `acquisition_fetch`); the effective profile is the stricter of the project's and the boundary's. Under `zero_egress` or `air_gapped` the read is refused before any DNS lookup or socket unless its exact scheme, host and port are declared on `source`, and a declared read goes **through the private boundary** on `source` (FTF-H027-P4c-C-F1): every resolved address must lie in the declared network before a socket opens, a policy the caller passes explicitly can only narrow it, and it follows no redirect. With no profile known, it is refused. Under a `standard` profile it goes through the FTF-H006 guard as before. |
| `refused_when_enforced` | Its only transport is `unless_boundary_enforced` (FTF-H027-P4c-B2): the FTF-H006 guard when no private boundary is configured. Under an enforced boundary, or one that does not load, the call is refused before any transport exists. It is never a path out of a private deployment; such sites are listed in section 4. |
| `raw` | A raw socket or `urlopen` with neither guard nor boundary. |
| `database` | A SQLAlchemy engine to Postgres. The manifest declares Postgres on the `data` surface (FTF-H027-P3a). Through `create_platform_engine` (FTF-H027-P4c-B), with the boundary enforced, the engine is refused before connecting unless its host and port are declared on `data`, and is then pinned to the validated address; a bare `create_engine` is not policed. |
| `transport` | The implementation of a transport itself. It has no flow of its own. |

## 2. Deployed profile

The map is written for the committed manifest: boundary `sovra-local-stack`, profile `zero_egress`.

- **Declared endpoints.** Object
  storage is declared on `data`, `training` and `registry`, Postgres on `data`, and Temporal on
  `history`.
- **Empty surfaces.** `source`, `preview` (FTF-H027-P3c-3b: nothing dials it), `embedding`, `judge`, `telemetry`, `identity` and `gateway` declare
  nothing. Under this profile every call on those surfaces is refused before a socket opens.
- **Browser origins (FTF-H027-P3c-1a).** `browser` lists the origins a browser may call the API from
  (exactly `SOVRA_OIDC_ALLOWED_ORIGIN`); it is ingress, never dialled. This manifest declares none,
  so an API started with it refuses to start until the operator declares its origin
  (`browser_origin_not_permitted_by_private_boundary`). F01 is the browser's request to the API.
- **Scope.** The development Docker stack's `api` service (`infra/docker`) runs the readiness
  bootstrap (`app.config.docker_local_stack`), not the product API. CI runs the routed transports
  with `SOVRA_PRIVATE_BOUNDARY` set to this manifest.
- **Internal placement (FTF-R008-P1b).** `infra/internal/compose.yaml` runs the product API and the
  web UI as front doors (Control-plane ruling (A)) and, since FTF-R008-P2c-U, the dataset upload
  store `seaweedfs-upload` as the third (the browser PUTs presigned parts to it, F04's store;
  see 3.2), the only three published ports, on the operator's host address (loopback
  by default):
  - the browser loads the UI from `factory-web` (static pages, no data of its own) and calls the
    API directly (F01). The API grants CORS to exactly the web front door's origin
    (`SOVRA_OIDC_ALLOWED_ORIGIN`, set from `SOVRA_PUBLIC_WEB_ORIGIN`) and to no other origin;
  - the API's flows are the ones drawn below;
  - the workers run as command-line jobs (`docker compose run`), with their entry points as listed
    in section 6;
  - one worker entry point runs as a long-lived service: `orphan-sweeper` (FTF-0809-P3) runs
    `workers.training device-lease sweep` every `SOVRA_SWEEP_EVERY_SECONDS` (default 60) for the
    organizations in `SOVRA_SWEEP_ORGANIZATIONS`. Its only flow is F17 to Postgres as `sovra_app`
    (claims, the verified release, the reconciliation record, and the active local leases it
    compares with the host's GPU compute processes). The process list comes from the local
    `nvidia-smi` (device UUIDs only), so it is not a network flow. The service publishes no port
    and joins only the `data` network;
  - the Factory reaches MLflow with HTTP Basic as `sovra-factory` (the same `mlflow` call site,
    which now has a second authentication mode).

  The placement starts with `SOVRA_PRIVATE_BOUNDARY` unset, so the API logs that the boundary is
  not enforced. Its own manifest, network policies and egress limits are FTF-R008-P2 (FTF-0902
  templates). Until then this map's strict-privacy verdict does not describe that placement.
- **Production placement (FTF-R008-P2a).** `infra/internal/helm/` runs the same API and web front
  doors with TLS at the pod (the API on 8443, the web's https server on 3443), two replicas each:
  - the API, the migration and bucket jobs and the training worker reach the provided PostgreSQL
    (verify-full) and object store (HTTPS); the API also reaches the organisation's identity
    provider (F02) and LiteLLM gateway, each on its own declared network and port; a default-deny
    NetworkPolicy admits exactly those links and DNS;
  - the API and the training worker run with `SOVRA_PRIVATE_BOUNDARY` naming the chart's rendered
    manifest, which declares those stores, the identity provider (`identity`), the gateway
    (`gateway`), the in-cluster MLflow (`registry`, behind its default-deny gate) and OpenBao
    (`secrets`, FTF-R008-P2a2a), Argilla (`review`) and Temporal (`history`, mutual TLS under its
    own CA; FTF-R008-P2a2b) and the API itself on their surfaces; Temporal authorizes every call
    with a token signed by OpenBao's identity issuer, and reaches OpenBao (8200) only for that
    issuer's public keys (FTF-R008-P2b); Argilla's Redis and OpenSearch
    serve Argilla only and no Factory process reaches them;
  - `tests/integration/test_internal_production.py` computes this map's strict-privacy verdict
    for that manifest with the same function as this page (`strict_privacy_blockers`). It is
    blocked at least by `map_not_for_this_manifest`, because this map is bound to the committed
    manifest, and by the chart's identity and gateway endpoints this map does not document; no
    strict-privacy claim is made for the chart.
- **Customer deployments.** A customer deployment ships its own manifest. This map is bound to the
  committed manifest's digest, so a different manifest makes the strict-privacy statement blocked
  (`map_not_for_this_manifest`) until the map is rewritten for it.

## 3. Diagrams

Edges are labelled with their flow id. The full record of each flow (surface, trust boundary and
what crosses it) is in section 6.

### 3.1 Browser and control

```mermaid
flowchart LR
  browser[User browser] -->|F01| api[Factory API]
  api -->|F02| idp[Organization identity provider]
  api -->|F03| pg[(Factory Postgres)]
  api -->|F10| openbao[OpenBao secret manager]
  evalw[Evaluation worker] -->|F30| openbao
  api -->|F12| components[Health endpoints of components with no boundary surface]
  ops[Operator commands] -->|F23| pg
  ops -->|F24| stack[Local stack services]
  ops -->|F35| stack
  trainw[Training worker] -->|F17| pg
  deployw[Serving controller] -->|F28| pg
```

### 3.2 Source and data

```mermaid
flowchart LR
  api[Factory API] -->|F04| objstore[(Private object storage)]
  api -->|F05| datasrc[Customer dataset stores]
  api -->|F06| datasrc
  api -->|F07| github[GitHub]
  api -->|F13| argilla[Argilla]
  api -->|F32| argilla
  evalw[Evaluation worker] -->|F19| pg[(Factory Postgres)]
  evalw -->|F20| objstore
  ops[Operator commands] -->|F26| objstore
```

**Uploaded bytes and their readers (FTF-R008-P2c-U).** In both shipped placements "private object
storage" on F04 is the dataset upload store, separate from the Factory's own store: the compact
placement's `seaweedfs-upload` and the chart's `provided.objectStore.upload`, declared on the
boundary's `data` surface. The browser PUTs each part of a presigned URL straight to it (one key,
PUT, one part, at most 300 s; CORS answers the web origin only); the API never proxies object
bytes and refuses to start, or to sign a URL, for an undeclared upload endpoint. Every reader of
uploaded bytes today is the API process with its own identity there (`upload-api`, the single
writer, read/list/write on `sovra-uploads` only), over F04: finalize and its verification,
ingestion, the mapping preview, the review queue and the review export (which also writes its
export objects). The training mount (FTF-R003-P5a) reads dataset versions through the same
reader with the storage it is given; no worker command wires it yet (FTF-R003-P5b/P5c), and the
store declares `upload-reader` (read and list only; a write is refused live) for it. No reader
takes dataset bytes from the Factory's own store (`SOVRA_STORAGE_*`).

### 3.3 Model

```mermaid
flowchart LR
  api[Factory API] -->|F08| gateway[Organization LiteLLM gateway]
  api -->|F33| gateway
  evalw[Evaluation worker] -->|F09| gateway
  evalw -->|F29| gateway
  ops[Operator commands] -->|F36| gateway
  api -->|F11| hf[Hugging Face]
  trainw[Training worker] -->|F14| mlflow[MLflow]
  api -->|F31| mlflow
  api -->|F15| objstore[(Private object storage)]
  trainw -->|F16| objstore
  trainw -->|F18| cluster[GPU node or Kubernetes namespace]
  deployw[Serving controller] -->|F27| vllm[Private vLLM engine]
  deployw -->|F37| vllm
```

### 3.4 History and telemetry

```mermaid
flowchart LR
  api[Factory API] -->|F21| temporal[(Temporal history)]
  api -->|F34| temporal
  api -->|F22| logs[Process logs and telemetry]
  api -->|F38| collector[OTLP trace collector]
```

FTF-0006-F1 changes to this map (old / new / why):

- **F38, new flow.** Old: the API exported no traces. New: when `OTEL_EXPORTER_OTLP_ENDPOINT` is
  set, request spans leave over OTLP/HTTP on the `telemetry` surface. Under an enforced boundary the
  endpoint must be a declared `telemetry` endpoint or the API does not start
  (`telemetry_endpoint_not_permitted_by_private_boundary`), and each export goes through
  `send_boundary_spans`, which writes the body only from spans checked as FTF-0903 `span` events.
  With no boundary it goes through the FTF-H006 guard. Why: the release plan's FTF-0006 Deliver
  list names OpenTelemetry. Both shipped placements leave the endpoint unset (the `telemetry`
  surface stays empty), so F38 is off there.
- **F01, header added.** Old: browser requests to the API carried no trace context. New: each
  carries a fresh W3C `traceparent` (apps/web/lib/trace_context.ts), and requests to any other
  origin carry none. The API uses it only as the parent of its server span. It is never identity,
  never authorization and never a sampling input, and a malformed or oversized value starts a fresh
  trace (never an error). Why: FTF-0006's test, "a request trace crosses the web/API boundary".
- **Prometheus `/metrics`, not a flow.** Old: no metrics endpoint. New: the API serves its registry
  on `SOVRA_METRICS_BIND`, by default `127.0.0.1:9464`. The API refuses any non-loopback address,
  and compose and the chart pin it to loopback (no published port, Service port, NetworkPolicy
  opening or ingress route). The listener is reachable only from inside the API's own container
  or pod, so it crosses no trust boundary and has no flow id. Its labels are closed sets (method,
  route template, status class). Why: the release plan names Prometheus endpoints, and no scraper
  is deployed yet. Exposing the listener needs its own task, with a NetworkPolicy that admits only
  an operator-labelled monitoring namespace.

## 4. Strict privacy statement

Strict privacy claim: **BLOCKED**

The claim is that, under the deployed profile, no tenant content can reach a destination outside
the declared boundary through a documented path. The test computes this statement
(`strict_privacy_blockers`). It holds only when every one of these is true:

- the profile is `zero_egress` or `air_gapped`;
- `SOVRA_PRIVATE_BOUNDARY` names the manifest, so every `boundary_or_guard` call site takes the
  boundary (without it they run on the guard alone);
- the map is written for this exact manifest (digest);
- every declared endpoint is documented, and no undeclared one is;
- every outbound call site in the code is documented;
- no call site takes a `guard` or `raw` route;
- no deployment setting points a gateway, identity provider, object store or database at an
  address its surface does not declare;
- no documented flow carries content out of the deployment (TB5).

An undocumented content path, or an external judge or provider route in the configuration, blocks
the claim. The test shows this both ways:

- On a copy of this configuration where every call site goes through the boundary, the claim holds.
- The claim turns RED if any one of these is added:
  - an external gateway, identity provider or database in the settings;
  - an undeclared or public judge endpoint;
  - a relaxed profile;
  - `SOVRA_PRIVATE_BOUNDARY` not set;
  - a judge call site routed off the boundary;
  - a new unguarded call site;
  - a judge flow documented as leaving the deployment.

Today the claim is **blocked**. The blockers in section 6 (`strict_privacy`, with their `count`)
are the call sites that do not go through the boundary. They fall into two groups:

- **FTF-H012-F1 follow-up.** These are the PostgreSQL source's connections (`psycopg.connect`) in
  `app.datasets.source_postgres`, `app.datasets.dataset_source_ingestion_service` and the
  library-only database source validation. The address each one connects to is checked against
  the boundary (`classify_destination`) or FTF-H006 (`resolve_and_validate`) in another function.
  The test credits only what it sees at the connection, so these stay raw. FTF-H012-F1 puts the
  check and the connection into one guarded helper that the test knows by name, as it knows
  `guarded_fetch`.
- **One local probe, not proven loopback.** A raw call site does not block the claim when the
  test proves, statically, that it is loopback to a process this caller started: every destination
  is a loopback literal constant (never configuration), no proxy is used and no redirect is
  followed (Control-plane ruling, 2026-12-02). Each raw site's `loopback_proof` shows the result.
  The serving controller's engine probe uses no proxy, but follows redirects, and its host is
  `SOVRA_SERVING_BIND_HOST`, so it stays a blocker with follow-up FTF-1804-F1.

**Boundary measurements (FTF-H027-P3c-2).** One command deliberately asks about an outside name:
`python -m app.services.private_boundary_evidence`, run by an operator inside the deployment, never
by the API process. It sends one resolver query for the fixed public name `example.com` (no
content) to learn whether the deployment's resolver forwards queries outside; an answer is recorded
as a failed check, `dns_forwarding_closed`. That query, and only that one (`_lookup` in that
module), is not counted as a strict-privacy blocker; the same call anywhere else is. Its other
sites are listed under `boundary_measurements` in section 6. The evidence rests on two proofs, and
neither alone is the claim: the certified FTF-H027-P4c-B sweep shows that every raw outbound
transport in product code goes through the boundary's functions or is a named exclusion, and the
collector shows that those functions enforce this deployment's manifest.

The local-stack readiness check is no longer a blocker: FTF-H027-P3b connects through the boundary
on the endpoint's surface (`connect_in_boundary`; `data` for Postgres and the object store,
`history` for Temporal, `gateway` for the environment preflight's LiteLLM probe) whenever
`SOVRA_PRIVATE_BOUNDARY` is set, so each of its three connectors is `boundary_or_guard`.

The acquisition-stage reads (GitHub and Hugging Face) are no longer blockers: FTF-H027-P4c-C puts
the project's security-profile check in front of each one (`profile_checked`). They still leave
the deployment under a `standard` profile, so their flows stay TB5, but under the deployed
`zero_egress` profile none of them can reach a host the boundary does not declare.

### Refused under an enforced boundary

These call sites have no boundary surface. Under an enforced private boundary they are refused
before any socket, so they are not paths out of the deployment. They are also not available
there:

- `app.component_bindings.component_binding_crud::_unmapped_health_fetch`: the health check of
  a component binding whose kind has no boundary surface (vLLM today). **Component health for
  unmapped kinds (vLLM) is unavailable in a private deployment.** The validate route answers 403
  `component_not_permitted_by_private_boundary`, and the binding's stored health is unchanged.
  Without a boundary, the FTF-H006 probe runs as before (FTF-R002). Follow-up FTF-H027-F2 is a
  `serving` surface, decided with FTF-1003-P3/P4.

FTF-H027-P4c-B2 routes every other component kind's health check through the boundary on its
kind's surface: MLflow on `registry`, Argilla on `review`, LiteLLM on `gateway` and Temporal on
`history`.

## 5. Limits

These are the limits of this map. They are not claims about the product.

- **Flows.** Each flow is written by hand from the code. The test proves:
  - each one is drawn and has a known boundary;
  - every call site, route group and entry point names an existing flow;
  - a boundary call site's flow is on the surface the code names.

  It does not prove that a route group's `flows` list is complete. The import closure of a group
  over-approximates what it calls, so the list is a reviewed reading, not a derived set.
- **Inventory scope.** The call-site inventory recognises exactly these transports in
  `apps/api/app`, `workers` and `packages`:
  - the FTF-H006 guard;
  - the private-boundary entry points;
  - the LiteLLM gateway transport;
  - `urllib.request.urlopen` and `build_opener`, `http.client` connections, `socket.create_connection`
    and `socket` name resolution (`getaddrinfo` and the other lookups);
  - the SQLAlchemy engine factories and `psycopg`'s `connect`;
  - asyncio's stream connections and servers, and the event loop's `create_*` / `sock_*` methods,
    which are matched by attribute name in any module that imports asyncio.

  It recognises them under any import spelling, including aliased, lazy, dotted and re-exported
  names, and as a reference as well as a call (a default argument such as
  `connect = psycopg.connect` counts).

  The scan fails closed on network-capable libraries (FTF-1804-F2). The test lists them in
  `NETWORK_LIBRARIES`, including the network paths inside otherwise local libraries
  (`torch.hub`, `torch.distributed`, `torch.utils.model_zoo`, `xml.sax`, `xml.dom`, `logging.handlers`,
  `logging.config`), among them `socket`, `ssl`, `http.client`, `http.server`, `urllib.request`,
  `psycopg`, `sqlalchemy`, `asyncio`, httpx, requests, aiohttp, boto3 and grpc. Every name the
  code uses from one of them must be a transport, or be excluded with the reason it opens nothing.
  Exclusions are of two kinds:
  - for asyncio, SQLAlchemy and tokenizers, a closed list of the only names that open a
    connection (tokenizers' is `from_pretrained`, a hub download);
  - for the others, one entry per name, some of them scoped to one module.

  A `from <library> import X` counts as a use of X, so a name imported only to be re-exported
  needs a rule too, and a star import from one of them is RED.

  Every module the scanned code imports, other than the repository's own packages, is classified,
  by its most specific dotted name: a network library above, a local module in `LOCAL_MODULES`
  (the standard library's computation and file modules, YAML, Jinja and the like, each with the
  reason it opens nothing), or a runtime library in `RUNTIME_LIBRARIES` (transformers, peft,
  Axolotl, vLLM, Inspect and uvicorn, each with the control that governs its own calls). A module
  with no class is RED, so a new dependency is a reviewed decision.

  An unknown name, an unclassified module, or an exclusion no use still needs, is RED. So is a
  scanned file that does not parse: the test names its path instead of skipping it. A module
  imported by a literal name (`importlib.import_module("m")` by any import spelling, or
  `__import__("m")`) counts as an import of `m`, and, since its uses cannot be followed, as a use
  of `m` itself. `ctypes` is allowed only in the two importers its scoped entries name, the
  trainer guard (libc `prctl`) and the Inspect runtime bridge (libc `environ`).

  What the scan still cannot see:
  - an import whose module name is computed at run time;
  - code run by `exec` or `eval`, and a module fetched from `sys.modules`;
  - a foreign function call through `ctypes` into libc's socket API (hence its scoping);
  - the sockets of child processes, whether started by `subprocess` or by `os.system`,
    `os.popen`, `os.exec*` or `os.spawn*`.

  The REST JSON and agent-trace source
  (`app.datasets.source_rest`, FTF-H012-P3) adds no call site: every request goes through
  `SourceTransport` (F05).
  Route groups mounted other than by `include_router(build_*_router(...))` in
  `apps/api/app/main.py` are caught by the real-app check, which walks `APIRoute`s. Starlette
  `add_route` and websocket routes are not walked; none exist today.

  The inventory also does not cover these:
  - **Deployment glue outside those directories.** `infra/internal` has its own one-shot jobs: the
    Factory migration job (`factory/migrate.py`, Postgres as the migration owner), the bucket job
    (boto3 to the Factory's own SeaweedFS) and the shell entry points of the API and workers. They
    stay inside the placement's internal `data` network. They are checked by
    `tests/integration/test_internal_placement.py`, not by this map.
  - **Child processes.** Axolotl, the vLLM engine probe and Inspect run locally. The Axolotl
    supervisor's children (device probe, in-trainer preflight, checkpoint content check, trainer,
    load-back) run in an offline environment built from nothing; FTF-R003-P3 also proves the
    whole run inside a network namespace with only loopback. Since FTF-R003-P4 the worker's
    `training-job run` starts that supervisor on a compiled job, after the lease and heartbeat
    checks over F17; it opens no other connection. Since FTF-R003-P5b `training-job prepare`
    produces that compiled job: it reads the experiment, artifact, split manifest and dataset
    rows over F17, the dataset bytes from the upload store's bucket and the base artifact from
    the artifact bucket (the worker's object-store flows), and beats over F17 from the mount on.
    The `kubectl` binary is covered separately, as a cluster client.
  - **Code that is not Python.** `apps/web` reaches the API only through the browser (F01).
  - **Subprocesses that open their own sockets.**
  - **Calls a third-party library makes on its own.** The Inspect runtime guard (C-EVAL-01) and
    network policy (FTF-0902, FTF-H027-P3a) are the controls for those.
- **Temporal.** No production module imports `temporalio` yet. F21 is the declared history path. It
  has no caller in code until the workflow tasks land, and the test fails when one appears without
  a map entry.
- **Deployment settings.** The committed verdict is computed with one setting:
  `SOVRA_PRIVATE_BOUNDARY` names the committed manifest, as the CI jobs set it (FTF-H027-P4
  ruling 4). The repository commits no other setting for the product API. The same function checks
  an operator's settings: the gateway, identity-provider, object-store and database URLs must each
  be an endpoint their surface declares. `SOVRA_STORAGE_S3_HOST`, `SOVRA_OBJECT_STORE_ENDPOINT` and
  the OpenBao address are read by the code but not checked this way. The OpenBao lookup is already a
  blocker.
- **What the gateway does upstream.** An internal LiteLLM gateway that forwards to an external
  provider is invisible to this map: the map sees only the call to the gateway. Route attestation
  (C-MOD-02, still `library-only`) and the FTF-0909 report are the controls for that.
- **Trust boundary of an unbounded flow.** A flow with a surface takes its surface's crossing and
  trust boundary. A flow without a surface is TB5 exactly when one of its call sites, or a module it
  imports, sets a module-level `*DEFAULT*` destination to a public host (GitHub, Hugging Face). Any
  other surface-less flow's trust boundary is a reviewed reading.
- **What is not proven.** "Strict privacy claim" here means only what section 4 computes. It is not
  a measurement of egress, which is the FTF-0909 zero-egress report's job. A blocked claim says no
  more than that the listed paths exist. A claim that holds does not show that no data can ever
  leave: operator access, model memorization and a privileged host compromise stay outside the
  threat model, as the manifest records.

## 6. Data-flow map (machine-checked)

Field rules are enforced by the test, and section 3 must draw every flow below.

- `surfaces` lists every boundary surface in code order. Each has its category and FTF-0901 effect
  surface, the manifest's endpoint names, and `telemetry_only` exactly where the boundary refuses a
  raw body.
- `route_groups` and `entry_points` are exactly the mounted routers and the `__main__` modules. An
  entry point with no flow says why in `local`.
- `call_sites` is exactly the derived inventory, with transports, route, surface and wiring as
  computed.
- A raw call site carries `loopback_proof`, exactly as the test computes it: `proven`, or `not proven:`
  with each missing condition. Only a proven site is left out of the strict-privacy blockers.
- A flow on a surface takes that surface's `crosses` and `trust_boundary`. Only the telemetry
  surface carries `telemetry_only`. A surface-less flow is TB5 exactly when a call site feeding it
  defaults to a public host.
- `strict_privacy` is exactly what the test computes.
- Everything from `route_groups` to `strict_privacy` is the generated block (FTF-1804-F3). Its rows
  are written by `python3 tests/documentation/test_ftf_1804.py --write`, one row per line, sorted.
  Run it again after a change to the code, or to resolve a merge conflict inside the block.
  - Only the hand fields are edited by hand: a group's `category` and `flows`, an entry point's
    `flows` or `local`, a call site's `flow`, `surface` (where the code names none) and `follow_up`,
    and a cluster client's `flow` and `note`.
  - A new row gets `UNSET` in each hand field, and the test stays RED until a person fills it in.

```yaml data-flow-map
version: 1
written_against: ce241a18
profile:
  manifest: infra/policies/private_data_plane.yaml
  boundary_id: sovra-local-stack
  profile: zero_egress
  digest: 925f6dd53c40ed206a3d2e3aedca5dad113ab1364f592a945829793f91799245
surfaces:
  source: {category: source, effect_surface: source, crosses: content, trust_boundary: TB3, endpoints: []}
  preview: {category: data, effect_surface: data, crosses: content, trust_boundary: TB1, endpoints: []}
  data: {category: data, effect_surface: data, crosses: content, trust_boundary: TB3, endpoints: [object-store, postgres]}
  embedding: {category: model, effect_surface: model, crosses: content, trust_boundary: TB4, endpoints: []}
  training: {category: model, effect_surface: model, crosses: content, trust_boundary: TB3, endpoints: [object-store]}
  judge: {category: model, effect_surface: judge, crosses: content, trust_boundary: TB4, endpoints: []}
  registry: {category: model, effect_surface: storage, crosses: content, trust_boundary: TB3, endpoints: [object-store]}
  history: {category: history, effect_surface: history, crosses: content, trust_boundary: TB7, endpoints: [temporal]}
  browser: {category: browser, effect_surface: browser, crosses: content, trust_boundary: TB1, endpoints: []}
  telemetry: {category: telemetry, effect_surface: history, crosses: telemetry_only, trust_boundary: TB7, endpoints: []}
  identity: {category: control, effect_surface: source, crosses: identity_only, trust_boundary: TB5, endpoints: []}
  gateway: {category: model, effect_surface: model, crosses: content, trust_boundary: TB4, endpoints: []}
  secrets: {category: control, effect_surface: storage, crosses: secret_only, trust_boundary: TB4, endpoints: []}
  review: {category: data, effect_surface: data, crosses: content, trust_boundary: TB8, endpoints: []}
flows:
  F01: {category: browser, from: browser, to: api, surface: browser, trust_boundary: TB1, crosses: content, summary: "UI requests and responses under a session cookie; tenant data shown to an authorized member"}
  F02: {category: control, from: api, to: idp, surface: identity, trust_boundary: TB5, crosses: identity_only, summary: "OIDC token, refresh and key-set calls"}
  F03: {category: control, from: api, to: pg, surface: null, trust_boundary: TB2, crosses: content, summary: "Tenant-scoped rows under FORCE row-level security and the non-superuser app role"}
  F04: {category: data, from: api, to: objstore, surface: data, trust_boundary: TB3, crosses: content, summary: "Dataset uploads, reads and review exports through the platform storage client"}
  F05: {category: source, from: api, to: datasrc, surface: source, trust_boundary: TB3, crosses: content, summary: "Reads of a customer dataset source: S3 or MinIO objects, REST JSON and agent-trace pages and PostgreSQL tables during ingestion, and REST trace source validation"}
  F06: {category: source, from: api, to: datasrc, surface: source, trust_boundary: TB3, crosses: content, summary: "S3 or MinIO source metadata preview"}
  F07: {category: source, from: api, to: github, surface: null, trust_boundary: TB5, crosses: reference_only, summary: "GitHub repository listing, branch refs and snapshot trees, read by reference"}
  F08: {category: model, from: api, to: gateway, surface: gateway, trust_boundary: TB4, crosses: content, summary: "Model calls; catalog discovery, connection validation, capability probes and route attestation"}
  F09: {category: model, from: evalw, to: gateway, surface: judge, trust_boundary: TB4, crosses: content, summary: "LLM judge grading of candidate output (library-only today)"}
  F10: {category: control, from: api, to: openbao, surface: secrets, trust_boundary: TB4, crosses: secret_only, summary: "Connection secret references resolved"}
  F11: {category: model, from: api, to: hf, surface: null, trust_boundary: TB5, crosses: reference_only, summary: "Hugging Face revision and file digests, read by reference"}
  F12: {category: control, from: api, to: components, surface: null, trust_boundary: TB4, crosses: health_only, summary: "Health check of a component binding whose kind has no boundary surface (vLLM today); refused while the boundary is enforced"}
  F13: {category: data, from: api, to: argilla, surface: review, trust_boundary: TB8, crosses: content, summary: "Review queues, items, responses and reviewer sync with Argilla; records read for an approved export"}
  F14: {category: model, from: trainw, to: mlflow, surface: registry, trust_boundary: TB3, crosses: content, summary: "MLflow tracking and registry client (library-only today)"}
  F15: {category: model, from: api, to: objstore, surface: registry, trust_boundary: TB3, crosses: content, summary: "Private S3 model artifact resolution and digest verification"}
  F16: {category: model, from: trainw, to: objstore, surface: training, trust_boundary: TB3, crosses: content, summary: "Base artifact loading and the training object-store probe"}
  F17: {category: control, from: trainw, to: pg, surface: null, trust_boundary: TB2, crosses: content, summary: "Device and job leases, lease heartbeats and expiry, the orphan sweep's never-beaten lease claims (device-lease sweep, through SqlHeartbeatStore), reconciliation records (verified termination, and a BYOC provision's own unverified cleanup), the deployed orphan-sweeper service's reads of the active local leases (FTF-0809-P3), estimates and AUTO inputs, and the actual-cost ledger with each lease's cost binding (`compute-cost --record`)"}
  F18: {category: model, from: trainw, to: cluster, surface: null, trust_boundary: TB6, crosses: content, summary: "Kubernetes jobs, network policy and admission through kubectl"}
  F19: {category: data, from: evalw, to: pg, surface: null, trust_boundary: TB2, crosses: content, summary: "Evaluation runs and cases recorded by the evaluation worker"}
  F20: {category: data, from: evalw, to: objstore, surface: data, trust_boundary: TB3, crosses: content, summary: "Encrypted case outputs and step traces"}
  F21: {category: history, from: api, to: temporal, surface: history, trust_boundary: TB7, crosses: content, summary: "Declared workflow history path; no production Temporal client yet"}
  F22: {category: telemetry, from: api, to: logs, surface: telemetry, trust_boundary: TB7, crosses: telemetry_only, summary: "Content-free FTF-0903 events and redacted log lines"}
  F23: {category: control, from: ops, to: pg, surface: null, trust_boundary: TB2, crosses: content, summary: "Membership grant and revoke; upload expiry lookup"}
  F24: {category: control, from: ops, to: stack, surface: data, trust_boundary: TB3, crosses: content, summary: "Local stack TCP readiness checks of Postgres and the object store, through the boundary on data when one is set"}
  F35: {category: control, from: ops, to: stack, surface: history, trust_boundary: TB7, crosses: content, summary: "Local stack TCP readiness check of Temporal, through the boundary on history when one is set"}
  F36: {category: control, from: ops, to: gateway, surface: gateway, trust_boundary: TB4, crosses: content, summary: "Environment preflight TCP reachability of the LiteLLM gateway, through the boundary on gateway when one is set"}
  F27: {category: model, from: deployw, to: vllm, surface: null, trust_boundary: TB4, crosses: health_only, summary: "Readiness and health probes of the vLLM engine the controller supervises"}
  F28: {category: control, from: deployw, to: pg, surface: null, trust_boundary: TB2, crosses: content, summary: "Serving deployment records"}
  F29: {category: model, from: evalw, to: gateway, surface: gateway, trust_boundary: TB4, crosses: content, summary: "Screened model turns of an Inspect run on its admitted model route (FTF-0614-P3)"}
  F30: {category: control, from: evalw, to: openbao, surface: null, trust_boundary: TB4, crosses: secret_only, summary: "The model route connection secret reference resolved before the run"}
  F31: {category: control, from: api, to: mlflow, surface: registry, trust_boundary: TB3, crosses: content, summary: "Health check of an MLflow component binding, through the boundary on registry"}
  F32: {category: control, from: api, to: argilla, surface: review, trust_boundary: TB8, crosses: content, summary: "Health check of an Argilla component binding, through the boundary on review"}
  F33: {category: control, from: api, to: gateway, surface: gateway, trust_boundary: TB4, crosses: content, summary: "Health check of a LiteLLM component binding, through the boundary on gateway"}
  F34: {category: control, from: api, to: temporal, surface: history, trust_boundary: TB7, crosses: content, summary: "Health check of a Temporal component binding over HTTP, through the boundary on history"}
  F37: {category: model, from: deployw, to: vllm, surface: null, trust_boundary: TB4, crosses: content, summary: "Client inference requests the serving controller's bounded front relays to the engine on loopback (FTF-1003-P3)"}
  F38: {category: telemetry, from: api, to: collector, surface: telemetry, trust_boundary: TB7, crosses: telemetry_only, summary: "OTLP/HTTP export of content-free request spans (FTF-0006-F1): ids, a closed name, timestamps, ok or error and an error code; only when OTEL_EXPORTER_OTLP_ENDPOINT names a declared telemetry endpoint, off in both shipped placements"}
  F26: {category: data, from: ops, to: objstore, surface: data, trust_boundary: TB3, crosses: content, summary: "Expired direct uploads removed by the sweeper"}
# FTF-H027-P3c-2: boundary measurements. The evidence collector is an operator-run command, never
# part of the API process. It dials every surface on purpose, so its sites are listed here (what
# each sends, when, by whom) instead of as call_sites rows. Checked against the code exactly (M17).
boundary_measurements:
  module: app.services.private_boundary_evidence
  sites:
    - {symbol: _control, transports: [create_connection], sends: "nothing: one TCP connection to the collector's own loopback listener, closed at once", when: "once after each refused dial, to show the listener was reachable", by: "the operator running the collector command"}
    - {symbol: _dial, transports: [connect_in_boundary], sends: "nothing: a TCP connection to a declared TCP endpoint (or a refused one to the collector's listener), closed at once", when: "once per declared TCP endpoint and once per refused check on history", by: "the operator running the collector command"}
    - {symbol: _entry, transports: [guarded_fetch_in_boundary, guarded_stream_fetch_in_boundary, send_boundary_telemetry, urlopen_in_boundary], sends: "one bodiless GET to `/` of each declared HTTP endpoint, and one content-free `log` event to a declared telemetry collector; a dial to the collector's listener is refused before any socket opens", when: "once per declared HTTP endpoint and once per refused check", by: "the operator running the collector command"}
    - {symbol: _lookup, transports: [getaddrinfo], sends: "one resolver query for the fixed public name example.com (a module constant), with no content", when: "once per run, to see whether the deployment's resolver forwards queries outside", by: "the operator running the collector command"}
# BEGIN GENERATED ftf-1804 -- rows are written by `python3 tests/documentation/test_ftf_1804.py --write` (re-run it to resolve a merge conflict here); edit only the hand fields: category, flows, local, flow, surface, follow_up, note
route_groups:
  - {builder: build_agent_manifest_router, module: app.target_connectors.agent_manifest_routes, category: source, flows: [F01, F03]}
  - {builder: build_budget_policy_router, module: app.budget.budget_policy_routes, category: control, flows: [F01, F03]}
  - {builder: build_component_binding_router, module: app.component_bindings.component_binding_routes, category: control, flows: [F01, F03, F12, F31, F32, F33, F34]}
  - {builder: build_cost_profile_router, module: app.costs.cost_profile_routes, category: control, flows: [F01, F03]}
  - {builder: build_critical_behavior_requirement_router, module: app.tools.critical_behavior_requirement_routes, category: control, flows: [F01, F03]}
  - {builder: build_dataset_mapping_router, module: app.datasets.dataset_mapping_routes, category: data, flows: [F01, F03, F04, F10]}
  - {builder: build_dataset_quality_router, module: app.datasets.dataset_quality_routes, category: data, flows: [F01, F03, F04, F10]}
  - {builder: build_dataset_router, module: app.datasets.dataset_routes, category: data, flows: [F01, F03, F04, F10]}
  - {builder: build_dataset_source_connection_router, module: app.datasets.dataset_source_connection_routes, category: source, flows: [F01, F03, F10]}
  - {builder: build_dataset_source_ingestion_router, module: app.datasets.dataset_source_ingestion_routes, category: source, flows: [F01, F03, F04, F05, F06, F10]}
  - {builder: build_dataset_split_manifest_router, module: app.datasets.dataset_split_manifest_routes, category: data, flows: [F01, F03, F04, F10]}
  - {builder: build_direct_upload_router, module: app.datasets.direct_object_storage_upload_routes, category: data, flows: [F01, F03, F04, F10]}
  - {builder: build_discovered_agent_candidate_router, module: app.target_connectors.discovered_agent_candidate_routes, category: source, flows: [F01, F03, F10]}
  - {builder: build_discovered_agent_candidate_selection_router, module: app.target_connectors.discovered_agent_candidate_selection_routes, category: source, flows: [F01, F03, F10]}
  - {builder: build_evaluation_case_router, module: app.evaluation.evaluation_case_routes, category: model, flows: [F01, F03]}
  - {builder: build_evaluation_run_router, module: app.evaluation.evaluation_run_routes, category: model, flows: [F01, F03]}
  - {builder: build_evaluation_suite_router, module: app.evaluation.evaluation_suite_routes, category: model, flows: [F01, F03]}
  - {builder: build_github_branch_ref_router, module: app.target_connectors.github_branch_ref_routes, category: source, flows: [F01, F03, F07, F10]}
  - {builder: build_github_repository_listing_router, module: app.target_connectors.github_repository_listing_routes, category: source, flows: [F01, F03, F07]}
  - {builder: build_github_source_snapshot_router, module: app.target_connectors.github_source_snapshot_routes, category: source, flows: [F01, F03, F07, F10]}
  - {builder: build_litellm_connection_router, module: app.litellm.connection_routes, category: model, flows: [F01, F03, F08, F10]}
  - {builder: build_manifest_evidence_router, module: app.target_connectors.manifest_evidence_routes, category: source, flows: [F01, F03]}
  - {builder: build_model_capability_router, module: app.litellm.model_capability_routes, category: model, flows: [F01, F03, F08, F10]}
  - {builder: build_model_catalog_mapping_router, module: app.litellm.model_catalog_mapping_routes, category: model, flows: [F01, F03, F08, F10]}
  - {builder: build_model_catalog_router, module: app.litellm.model_catalog_routes, category: model, flows: [F01, F03, F08, F10]}
  - {builder: build_model_import_router, module: app.model_versions.model_import_routes, category: model, flows: [F01, F03]}
  - {builder: build_model_role_router, module: app.model_versions.model_role_routes, category: model, flows: [F01, F03]}
  - {builder: build_model_version_router, module: app.model_versions.model_version_routes, category: model, flows: [F01, F03]}
  - {builder: build_my_role_router, module: app.auth.my_role_routes, category: control, flows: [F01, F03]}
  - {builder: build_oidc_login_router, module: app.auth.oidc_login, category: control, flows: [F01, F02, F03]}
  - {builder: build_project_router, module: app.projects.project_routes, category: control, flows: [F01, F03]}
  - {builder: build_review_export_router, module: app.reviews.review_export_routes, category: data, flows: [F01, F03, F04, F10, F12, F13]}
  - {builder: build_review_queue_router, module: app.reviews.review_queue_routes, category: data, flows: [F01, F03, F10, F12, F13]}
  - {builder: build_run_metrics_router, module: app.training.run_metrics_routes, category: model, flows: [F01, F03]}
  - {builder: build_target_application_connection_router, module: app.target_connectors.target_application_connection_routes, category: source, flows: [F01, F03, F10]}
  - {builder: build_target_source_snapshot_router, module: app.target_connectors.target_source_snapshot_routes, category: source, flows: [F01, F03, F10]}
  - {builder: build_tool_definition_router, module: app.tools.tool_definition_routes, category: control, flows: [F01, F03]}
  - {builder: build_trainable_artifact_router, module: app.artifacts.artifact_routes, category: model, flows: [F01, F03]}
  - {builder: build_training_estimate_router, module: app.training.training_estimate_routes, category: model, flows: [F01, F03, F04, F08, F10, F11, F15]}
  - {builder: build_training_experiment_router, module: app.training.training_experiment_routes, category: model, flows: [F01, F03, F04, F08, F10, F11, F15]}
entry_points:
  - {module: app.auth.membership_admin_cli, commands: [grant, revoke], flows: [F23]}
  - {module: app.config.docker_local_stack, commands: [], flows: [F24, F35]}
  - {module: app.datasets.upload_sweeper, commands: [], flows: [F23, F26]}
  - {module: app.services.environment_preflight, commands: [], flows: [F24, F35, F36]}
  - {module: app.services.private_boundary_evidence, commands: [], local: "a boundary measurement command, not a product flow: its dials are listed under boundary_measurements, with what each sends"}
  - {module: app.services.zero_egress_qualification, commands: [], local: "reads and writes evidence files and calls the denial decisions in process; no network"}
  - {module: workers.deploy.__main__, commands: [pod, reconcile, register, serving, stage, start, unregister, unstage], flows: [F27, F28, F37]}
  - {module: workers.deploy.adapters.vllm_adapter.engine_parser_probe, commands: [], local: "inspects the locally installed vLLM engine; no network"}
  - {module: workers.evaluation.__main__, commands: [run-development-suite], flows: [F19, F20, F29, F30]}
  - {module: workers.training.__main__, commands: [admit, byoc-kubernetes, compute-cost, compute-estimate, compute-inventory, device-lease, estimate, heartbeat, materialise, preflight-calibration, prepare, provision, provisioning-security, reap-expired, reconcile, record-auto-inputs, reload-probe, run, submit, sweep, terminate-verified, training-job, validate, validate-environment], flows: [F15, F16, F17, F18]}
  - {module: workers.training.adapters.axolotl_adapter.checkpoint_check, commands: [], local: "loads a training checkpoint's files locally to check their contents; no network"}
  - {module: workers.training.adapters.axolotl_adapter.device_probe, commands: [], local: "probes the local NVIDIA device; no network"}
  - {module: workers.training.adapters.axolotl_adapter.load_check, commands: [], local: "loads a model locally to check it; no network"}
  - {module: workers.training.adapters.axolotl_adapter.preflight_step, commands: [], local: "builds the trainer from local files and runs one forward and backward pass; no network"}
  - {module: workers.training.adapters.axolotl_adapter.reload_probe, commands: [], local: "reloads a base and adapter locally to answer one probe; no network"}
  - {module: workers.training.adapters.axolotl_adapter.trainer_guard, commands: [], local: "the trainer's parent-death guard leader (FTF-0802-F1); starts the trainer locally only after its identity is recorded; no network"}
call_sites:
  - {module: app.artifacts.hugging_face_artifact_resolver, symbol: resolve_and_verify_huggingface_artifact, transports: [acquisition_fetch, guarded_fetch], route: profile_checked, surface: null, flow: F11, wiring: live}
  - {module: app.artifacts.hugging_face_artifact_resolver, symbol: resolve_huggingface_snapshot, transports: [acquisition_fetch, guarded_fetch], route: profile_checked, surface: null, flow: F11, wiring: live}
  - {module: app.artifacts.private_s3_artifact_resolver, symbol: _fetch_in_boundary, transports: [guarded_fetch_in_boundary], route: boundary, surface: registry, flow: F15, wiring: live}
  - {module: app.auth.membership_admin_cli, symbol: main, transports: [create_platform_engine], route: database, surface: null, flow: F23, wiring: live}
  - {module: app.auth.oidc_login, symbol: identity_provider_opener, transports: [urlopen, urlopen_in_boundary], route: boundary_or_guard, surface: identity, flow: F02, wiring: live}
  - {module: app.component_bindings.component_binding_crud, symbol: _gateway_health_fetch, transports: [guarded_fetch_in_boundary], route: boundary, surface: gateway, flow: F33, wiring: live}
  - {module: app.component_bindings.component_binding_crud, symbol: _history_health_fetch, transports: [guarded_fetch_in_boundary], route: boundary, surface: history, flow: F34, wiring: live}
  - {module: app.component_bindings.component_binding_crud, symbol: _registry_health_fetch, transports: [guarded_fetch_in_boundary], route: boundary, surface: registry, flow: F31, wiring: live}
  - {module: app.component_bindings.component_binding_crud, symbol: _review_health_fetch, transports: [guarded_fetch_in_boundary], route: boundary, surface: review, flow: F32, wiring: live}
  - {module: app.component_bindings.component_binding_crud, symbol: _unmapped_health_fetch, transports: [unless_boundary_enforced], route: refused_when_enforced, surface: null, flow: F12, wiring: live}
  - {module: app.config.docker_local_stack, symbol: _connect_data, transports: [connect_in_boundary, create_connection], route: boundary_or_guard, surface: data, flow: F24, wiring: live}
  - {module: app.config.docker_local_stack, symbol: _connect_gateway, transports: [connect_in_boundary, create_connection], route: boundary_or_guard, surface: gateway, flow: F36, wiring: live}
  - {module: app.config.docker_local_stack, symbol: _connect_history, transports: [connect_in_boundary, create_connection], route: boundary_or_guard, surface: history, flow: F35, wiring: live}
  - {module: app.config.observability_telemetry, symbol: BoundarySpanExporter, transports: [guarded_fetch_in_boundary, send_boundary_spans], route: boundary, surface: telemetry, flow: F38, wiring: live}
  - {module: app.datasets.database_api_trace_source_contract_and_fail_closed_validation, symbol: trace_source_fetch, transports: [guarded_fetch, guarded_fetch_in_boundary], route: boundary_or_guard, surface: source, flow: F05, wiring: library-only}
  - {module: app.datasets.database_api_trace_source_contract_and_fail_closed_validation, symbol: validate_and_preview_postgres_source, transports: [psycopg.connect], route: raw, surface: null, flow: F05, wiring: library-only, loopback_proof: "not proven: the destination is not a loopback literal in this definition (it can be configured)", follow_up: FTF-H012-F1 (one guarded database-connect helper in packages/security for the PostgreSQL source)}
  - {module: app.datasets.dataset_source_ingestion_service, symbol: IngestionRuntime, transports: [psycopg.connect], route: raw, surface: null, flow: F05, wiring: live, loopback_proof: "not proven: the destination is not a loopback literal in this definition (it can be configured)", follow_up: FTF-H012-F1 (one guarded database-connect helper in packages/security for the PostgreSQL source)}
  - {module: app.datasets.s3_minio_source_validation_metadata_preview, symbol: preview_fetch, transports: [guarded_fetch_in_boundary], route: boundary, surface: source, flow: F06, wiring: live}
  - {module: app.datasets.source_postgres, symbol: connect_source, transports: [psycopg.connect], route: raw, surface: null, flow: F05, wiring: live, loopback_proof: "not proven: the destination is not a loopback literal in this definition (it can be configured)", follow_up: FTF-H012-F1 (one guarded database-connect helper in packages/security for the PostgreSQL source)}
  - {module: app.datasets.source_postgres, symbol: postgres_extract_chunks, transports: [psycopg.connect], route: raw, surface: null, flow: F05, wiring: live, loopback_proof: "not proven: the destination is not a loopback literal in this definition (it can be configured)", follow_up: FTF-H012-F1 (one guarded database-connect helper in packages/security for the PostgreSQL source)}
  - {module: app.datasets.source_postgres, symbol: snapshot_postgres_source, transports: [psycopg.connect], route: raw, surface: null, flow: F05, wiring: live, loopback_proof: "not proven: the destination is not a loopback literal in this definition (it can be configured)", follow_up: FTF-H012-F1 (one guarded database-connect helper in packages/security for the PostgreSQL source)}
  - {module: app.datasets.source_s3, symbol: SourceTransport, transports: [boundary_fetch, guarded_fetch, guarded_stream_fetch, open_boundary_stream], route: boundary_or_guard, surface: source, flow: F05, wiring: live}
  - {module: app.datasets.upload_sweeper, symbol: _database_expiry_lookup, transports: [create_platform_engine], route: database, surface: null, flow: F23, wiring: live}
  - {module: app.main, symbol: create_app, transports: [create_platform_engine], route: database, surface: null, flow: F03, wiring: live}
  - {module: app.services.storage_semantics_client, symbol: S3Client, transports: [urlopen_in_boundary], route: boundary, surface: data, flow: [F04, F20, F26], wiring: live}
  - {module: app.target_connectors.github_accessible_repository_listing, symbol: list_accessible_repositories, transports: [acquisition_fetch, guarded_fetch], route: profile_checked, surface: null, flow: F07, wiring: live}
  - {module: app.target_connectors.github_app_token_read_only_secret_integration, symbol: validate_github_repository_access, transports: [acquisition_fetch, guarded_fetch], route: profile_checked, surface: null, flow: F07, wiring: live}
  - {module: app.target_connectors.github_branch_ref_resolver, symbol: list_branches, transports: [acquisition_fetch, guarded_fetch], route: profile_checked, surface: null, flow: F07, wiring: live}
  - {module: app.target_connectors.github_branch_ref_resolver, symbol: resolve_ref_to_commit, transports: [acquisition_fetch, guarded_fetch], route: profile_checked, surface: null, flow: F07, wiring: live}
  - {module: app.target_connectors.github_source_snapshot_resolver, symbol: capture_github_source_snapshot, transports: [acquisition_fetch, guarded_fetch], route: profile_checked, surface: null, flow: F07, wiring: live}
  - {module: app.target_connectors.github_source_snapshot_resolver, symbol: fetch_commit_tree_sha, transports: [acquisition_fetch, guarded_fetch], route: profile_checked, surface: null, flow: F07, wiring: live}
  - {module: app.target_connectors.github_source_snapshot_resolver, symbol: list_tree_recursive, transports: [acquisition_fetch, guarded_fetch], route: profile_checked, surface: null, flow: F07, wiring: live}
  - {module: packages.integrations.argilla.client, symbol: _review_stream_fetch, transports: [guarded_stream_fetch, guarded_stream_fetch_in_boundary], route: boundary_or_guard, surface: review, flow: F13, wiring: live}
  - {module: packages.integrations.mlflow.client, symbol: _registry_fetch, transports: [guarded_fetch, guarded_fetch_in_boundary], route: boundary_or_guard, surface: registry, flow: F14, wiring: library-only}
  - {module: packages.litellm_client.connection_validation, symbol: _check_management, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.connection_validation, symbol: validate_connection, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.gateway_model_registration, symbol: _call, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.gateway_model_registration, symbol: gateway_http, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.gateway_transport, symbol: gateway_fetch, transports: [guarded_fetch, guarded_fetch_in_boundary], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.gateway_transport, symbol: gateway_stream_fetch, transports: [guarded_stream_fetch, guarded_stream_fetch_in_boundary], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.litellm_registration_capability_detection, symbol: _get_json, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.litellm_registration_capability_detection, symbol: detect_registration_capability, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.model_group_info_optional_enrichment, symbol: enrich_visible_model_groups, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.real_chat_probe, symbol: probe_chat, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.real_constrained_decoding_probe, symbol: probe_constrained_choice, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: library-only}
  - {module: packages.litellm_client.real_streaming_probe, symbol: probe_stream_chat, transports: [gateway_stream_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.real_structured_output_probe, symbol: probe_structured_output, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.real_tool_call_probe, symbol: probe_tool_call, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.route_attestation, symbol: attest_route, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: library-only}
  - {module: packages.litellm_client.secret_manager_integration, symbol: _open, transports: [guarded_fetch, urlopen_in_boundary], route: boundary_or_guard, surface: secrets, flow: F10, wiring: live}
  - {module: packages.litellm_client.v1_model_info_enrichment, symbol: enrich_visible_models, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.v1_models_discovery, symbol: _fetch_enrichment_ids, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.litellm_client.v1_models_discovery, symbol: discover_models, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: packages.security.acquisition_egress, symbol: acquisition_fetch, transports: [guarded_fetch_in_boundary], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.boundary_database, symbol: create_platform_engine, transports: [create_engine], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.boundary_refusal, symbol: unless_boundary_enforced, transports: [guarded_fetch], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.outbound_guard, symbol: GuardedStreamResponse, transports: [HTTPConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.outbound_guard, symbol: _DeadlineWatchdog, transports: [HTTPConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.outbound_guard, symbol: _PinnedHTTPConnection, transports: [HTTPConnection, create_connection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.outbound_guard, symbol: _PinnedHTTPSConnection, transports: [HTTPSConnection, create_connection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.outbound_guard, symbol: _abort_connection, transports: [HTTPConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.outbound_guard, symbol: _build_connection, transports: [HTTPConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.outbound_guard, symbol: _keep_socket, transports: [HTTPConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.outbound_guard, symbol: _prepare_pinned_connection, transports: [HTTPConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.outbound_guard, symbol: _refuse_if_deadline_expired, transports: [HTTPConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.outbound_guard, symbol: resolve_and_validate, transports: [getaddrinfo], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.privacy_boundary, symbol: BoundaryStream, transports: [HTTPConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.privacy_boundary, symbol: _KeptHTTPConnection, transports: [HTTPConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.privacy_boundary, symbol: _KeptHTTPSConnection, transports: [HTTPSConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.privacy_boundary, symbol: _Watchdog, transports: [HTTPConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.privacy_boundary, symbol: _open, transports: [HTTPConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.privacy_boundary, symbol: _open_for_caller, transports: [open_boundary_stream], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.privacy_boundary, symbol: _plain_urlopen, transports: [HTTPConnection, build_opener], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.privacy_boundary, symbol: _refuse_if_plain_deadline_fired, transports: [HTTPConnection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.privacy_boundary, symbol: connect_in_boundary, transports: [create_connection], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.privacy_boundary, symbol: guarded_fetch_in_boundary, transports: [guarded_fetch], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.privacy_boundary, symbol: guarded_stream_fetch_in_boundary, transports: [guarded_stream_fetch], route: transport, surface: null, flow: null, wiring: live}
  - {module: packages.security.privacy_boundary, symbol: urlopen_in_boundary, transports: [open_boundary_stream], route: transport, surface: null, flow: null, wiring: live}
  - {module: workers.deploy.adapters.vllm_adapter.serving_front, symbol: ServingFront, transports: [create_connection], route: raw, surface: null, flow: F37, wiring: live, loopback_proof: proven}
  - {module: workers.deploy.adapters.vllm_adapter.vllm_serving_controller, symbol: _no_proxy_opener, transports: [build_opener], route: raw, surface: null, flow: F27, wiring: live, loopback_proof: "not proven: redirects are followed; the destination is not a loopback literal in this definition (it can be configured)", follow_up: FTF-1804-F1 (the probe follows redirects and its host is SOVRA_SERVING_BIND_HOST)}
  - {module: workers.deploy.gateway_registration_binding, symbol: SqlRegistrationStore, transports: [create_platform_engine], route: database, surface: null, flow: F28, wiring: live}
  - {module: workers.deploy.serving_store_binding, symbol: SqlServingStore, transports: [create_platform_engine], route: database, surface: null, flow: F28, wiring: live}
  - {module: workers.deploy.staging_deployment_binding, symbol: SqlStagingStore, transports: [create_platform_engine], route: database, surface: null, flow: F28, wiring: live}
  - {module: workers.deploy.staging_deployment_binding, symbol: gateway_http_with_headers, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F08, wiring: live}
  - {module: workers.evaluation.__main__, symbol: run_development_suite_command, transports: [create_platform_engine], route: database, surface: null, flow: F19, wiring: live}
  - {module: workers.evaluation.gateway_route, symbol: chat_transport, transports: [gateway_fetch], route: boundary_or_guard, surface: gateway, flow: F29, wiring: live}
  - {module: workers.evaluation.llm_judge_grader, symbol: _judge_fetch, transports: [guarded_fetch, guarded_fetch_in_boundary], route: boundary_or_guard, surface: judge, flow: F09, wiring: library-only}
  - {module: workers.training.__main__, symbol: _materialise_binding, transports: [create_platform_engine], route: database, surface: null, flow: F17, wiring: live}
  - {module: workers.training.__main__, symbol: _reload_binding, transports: [create_platform_engine], route: database, surface: null, flow: F17, wiring: live}
  - {module: workers.training.auto_input_recording, symbol: session_factory_from_environment, transports: [create_platform_engine], route: database, surface: null, flow: F17, wiring: live}
  - {module: workers.training.base_artifact_loading, symbol: _fetch_in_boundary, transports: [guarded_fetch_in_boundary], route: boundary, surface: training, flow: F16, wiring: live}
  - {module: workers.training.compute_estimate_binding, symbol: session_factory_from_environment, transports: [create_platform_engine], route: database, surface: null, flow: F17, wiring: live}
  - {module: workers.training.device_lease_binding, symbol: SqlJobLeaseStore, transports: [create_platform_engine], route: database, surface: null, flow: F17, wiring: live}
  - {module: workers.training.device_lease_binding, symbol: SqlLeaseStore, transports: [create_platform_engine], route: database, surface: null, flow: F17, wiring: live}
  - {module: workers.training.heartbeat_binding, symbol: SqlHeartbeatStore, transports: [create_platform_engine], route: database, surface: null, flow: F17, wiring: live}
  - {module: workers.training.heartbeat_binding, symbol: SqlTrainerFacts, transports: [create_platform_engine], route: database, surface: null, flow: F17, wiring: live}
  - {module: workers.training.job_packaging, symbol: packager_from_environment, transports: [create_platform_engine], route: database, surface: null, flow: F17, wiring: live}
  - {module: workers.training.object_store_probe, symbol: _open, transports: [urlopen, urlopen_in_boundary], route: boundary_or_guard, surface: training, flow: F16, wiring: live}
  - {module: workers.training.reconciliation_binding, symbol: SqlReconciliationStore, transports: [create_platform_engine], route: database, surface: null, flow: F17, wiring: live}
cluster_clients:
  - {module: app.services.environment_preflight, flow: null, note: "runs kubectl version --client only; contacts no cluster"}
  - {module: workers.training.provisioning_security_policies, flow: F18}
temporal_clients: []
strict_privacy:
  verdict: blocked
  count: 6
  blockers:
    - outside_boundary:app.datasets.database_api_trace_source_contract_and_fail_closed_validation::validate_and_preview_postgres_source
    - outside_boundary:app.datasets.dataset_source_ingestion_service::IngestionRuntime
    - outside_boundary:app.datasets.source_postgres::connect_source
    - outside_boundary:app.datasets.source_postgres::postgres_extract_chunks
    - outside_boundary:app.datasets.source_postgres::snapshot_postgres_source
    - outside_boundary:workers.deploy.adapters.vllm_adapter.vllm_serving_controller::_no_proxy_opener
# END GENERATED ftf-1804
```
