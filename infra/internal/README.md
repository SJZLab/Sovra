# Internal compact placement (FTF-R008): operator runbook

`compose.yaml` runs the Factory and its components on one host (`INTERNAL_COMPACT`). What it
deploys, what the organization provides, and what is stated but not yet closed are in
`dependency-inventory.yaml`. `tests/integration/test_internal_placement.py` checks both files
statically and then live.

## Host requirements

- **Docker Engine 28.0 or later.** The `data`, `control`, `review` and `secrets` networks are
  internal *and* gateway-isolated (`com.docker.network.bridge.gateway_mode_ipv4: isolated`), so the
  host has no address on them and cannot reach a store directly. An older engine refuses or
  silently ignores the option (the `isolated` mode shipped in 28.0.0, moby/moby#49262). Check with
  `docker version --format '{{.Server.Version}}'` before the first start; the placement test's P09
  fails if the host can reach any container port.
- **Upgrading a running placement.** Compose refuses to reuse a network whose options changed
  ("network ... has incorrect option"). Run `docker compose -f infra/internal/compose.yaml down`
  (without `-v`, so volumes are kept) before the first `up` with the isolated networks.
- IPv6 is not enabled on any network, so there is no IPv6 gateway to isolate.
- Only the two front doors publish ports: the API on 8080 and the web UI on 3000, both bound to
  `SOVRA_FRONT_DOOR_ADDRESS` (default `127.0.0.1`).

## Building the images

The images install only hash-pinned packages, but a build still downloads them. Behind a proxy that
intercepts TLS, give the build your organization's CA bundle as a build secret; it is never written
into an image:

```sh
export SOVRA_BUILD_CA=/path/to/organization-ca-bundle.crt
docker build --secret id=build_ca,src="$SOVRA_BUILD_CA" -t sovra-internal-mlflow infra/internal/mlflow
```

The placement test reads `SOVRA_BUILD_CA` and passes the same secret to every image it builds.
Without a proxy, leave it unset.

## OpenBao initialisation

OpenBao starts sealed and uninitialised. Before initialisation, `/v1/sys/init` is reachable only from
the `secrets` network, whose one member is OpenBao itself, and the host has no address on that
network. Anyone with access to the host's Docker API can still attach a container to that network,
so Docker API access is the operator boundary here. Initialise it from inside its own container:

```sh
docker compose -f infra/internal/compose.yaml exec -e BAO_ADDR=http://127.0.0.1:8200 openbao bao operator init
```

Keep the unseal keys and the raft snapshots outside the deployment.

Never seal OpenBao on a live placement without first stopping Temporal's clients; within one key refresh (1m) every Temporal call is refused until one refresh after the unseal.

## Temporal clients (FTF-0801-P1)

Temporal requires a client certificate (mutual TLS) on every connection. Plaintext, no certificate,
and a certificate from another CA are all refused. The one-shot `temporal-tls` creates a CA and
issues the server certificate and exactly three client certificates, one per caller. The CA key is
then deleted:

| Volume | Client certificate (CN) | Used by | Owner |
|---|---|---|---|
| `temporal_tls_workflow` | `sovra-workflow` | `workflow-worker` only | uid 10001 |
| `temporal_tls_admin` | `sovra-temporal-admin` | `temporal-namespace` only (creates the `sovra` namespace once) | uid 1000 |
| `temporal_tls_factory` | `sovra-factory` | no service yet (reserved for the API's own client) | uid 10001 |

Each key file is 0600 and owned by its caller's uid. The server certificate (`temporal_tls_server`) also allows client authentication, so it is client material too: only `temporal-tls` and `temporal` mount it. No other service mounts a client certificate
or key (`tests/tasks/test_ftf_0801_p1.py` pins this).

**The compact placement has no per-namespace permission claims.** Temporal's token authorizer
needs OpenBao, which this placement keeps on a network no Factory process joins. So any holder of
a client certificate the compact CA issued is a full client of the cluster: it can call any
Temporal API on any namespace, including namespace and cluster administration. Access is bounded only by who holds a
certificate, which is the pinned set above. The production chart adds a signed `permissions`
token per caller on top of mutual TLS (FTF-R008-P2b).

Check the worker's connection and the namespace:

```sh
docker compose -f infra/internal/compose.yaml --profile jobs run --rm workflow-worker check-temporal
```

It prints `temporal_ok namespace=sovra`, or `temporal_refused code=<code>` and exits 2.

**Payload encryption (FTF-H027 C10).** Every payload a Factory Temporal caller sends (workflow and activity inputs and results, failure details, memos) is first reduced to declared, content-free fields and then encrypted with AES-256-GCM. The history and the visibility store hold ciphertext only; each payload names its key id. In this placement the keyring is **file-held, not in OpenBao**: no Factory process reaches OpenBao here. The one-shot `temporal-codec-key` generates it once, with no network, as `keyring.json` in the `temporal_codec_key` volume, owned by uid 10001 and mode 0600. Only `workflow-worker` mounts it (read-only); Temporal itself never does. The key is never printed. Without the file every Temporal caller refuses with `temporal_codec_key_unavailable`. **Back up the volume with the database**: without the keyring the history cannot be read.

Rotation (no command yet): add a key under a new id to `"keys"` in `keyring.json` (32 random bytes, base64), set `"active"` to it, and restart the callers. Keep the old ids, which then only decrypt, until no open workflow needs them.

**Upgrading a placement created before FTF-0801-P1.** Its `temporal-tls` volumes lack the worker and admin certificates, so the next `up` issues all the material again under a new CA, the server certificate included. Recreate Temporal with it (`docker compose up -d --force-recreate temporal`), so the server and every client share the new CA.

## OpenBao snapshots (FTF-R008-P3b)

`infra/internal/openbao/snapshot.sh` runs on the operator's host and reaches OpenBao through `docker compose exec`. Compose neither mounts nor runs it.

Tokens and keys go on the script's stdin, never on its command line. P18 in `tests/integration/test_internal_placement.py` proves this runbook live.

```sh
export SOVRA_BAO_EXEC="docker compose -p sovra-internal -f infra/internal/compose.yaml exec -T openbao"
export SOVRA_SNAPSHOT_DIR=~/.sovra/openbao-snapshots

# Backup. Stdin line 1 is an operator token. It prints the snapshot's path.
infra/internal/openbao/snapshot.sh save < token-file

# Rollback of the running cluster: the newest snapshot, or an older one by its exact index.
infra/internal/openbao/snapshot.sh restore <snapshot> < token-file
infra/internal/openbao/snapshot.sh restore <older snapshot> --restore-older <its raft_index> < token-file
```

**Lost storage** (the `openbao_data` volume is gone; OpenBao starts uninitialised):

1. Bring OpenBao back up on an empty volume. Do not initialise it.
2. Run:
   ```sh
   infra/internal/openbao/snapshot.sh rebuild <newest snapshot> --cluster-id <cluster_id from its .meta> < original-unseal-key-file
   ```
   Stdin line 1 is the original cluster's unseal key or keys, separated by spaces. Line 2 stays empty.
3. What `rebuild` does:
   - It initialises the empty node with a throwaway key, held only in memory inside the container and never printed or written.
   - It checks that the node is fresh, restores with `-force`, and waits for the node to seal.
   - It unseals the node with your original key, then checks that the cluster id is the sidecar's.
4. The original root and operator tokens work again. Writes made after the snapshot are gone.
5. **If `rebuild` fails after step 3's init**, the node is initialised with a throwaway key that nobody holds; the refusal says so. Stop OpenBao, delete the `openbao_data` volume again, start it, and rerun `rebuild`. A node that was restarted after its init is refused as `NOT_FRESH` for the same reason.

**Which subcommand serves which incident.**

| Incident | Subcommand | What it does |
|---|---|---|
| Routine backup | `save` | Snapshots the running, unsealed cluster. |
| Bad writes or deleted secrets on a running cluster | `restore` | Rolls that same cluster back. It never passes `-force`. |
| Lost storage (OpenBao starts uninitialised) | `rebuild` | Restores onto a fresh, empty cluster. It is the only path that passes `-force`. |

**What the script refuses.** Each refusal prints `snapshot.sh: refused (<KIND>): ...` and exits with that kind's code:

| Code | Kind | Meaning |
|---|---|---|
| 3 | `STALE` | The snapshot is not the newest saved for its cluster (by raft index). To restore an older one on purpose, pass `--restore-older <raft-index>` with that snapshot's exact recorded index. The choice is logged in `operator.log`. |
| 4 | `WRONG_INDEX` | `--restore-older` named another index. |
| 5 | `OTHER_CLUSTER` | OpenBao refused, with HTTP 400, a snapshot sealed with another cluster's unseal keys: "could not verify hash file, possibly the snapshot is using a different set of unseal keys; use the snapshot-force API to bypass this check". Do not force it. |
| 6 | `CLUSTER_MISMATCH` | `rebuild`: the snapshot's sidecar names another cluster than `--cluster-id`. |
| 7 | `NOT_FRESH` | `rebuild`: the target is not fresh. It holds a mount, an auth method, a policy, an entry in the presented token's cubbyhole or in identity, or any token other than the presented one (each token has a cubbyhole only it can list). Or its raft index is above 30: 29 was measured right after init and unseal, and a restart and re-unseal already reaches 33. `rebuild` never overwrites a cluster in use. |
| 8 | `POSTCHECK` | After the restore, the cluster is not the snapshot's: it did not seal, the original key did not unseal it, or the cluster id differs. |
| 9 | `FILE` | The snapshot, its sidecar or the directory is missing, altered or not private. |
| 10 | `BAO` | OpenBao is unreachable or sealed, or failed another way. |

**Files.**

- Snapshots and their sidecars live in `SOVRA_SNAPSHOT_DIR` (default `~/.sovra/openbao-snapshots`). The directory is 0700 and owned by the operator; each file is 0600. The script refuses anything else.
- Keep that directory off any shared or world-readable volume, and never attach it to a CI run or a ticket.
- The script never prints a snapshot's bytes.
- Keep the snapshots with the unseal keys, outside the deployment.

## Private boundary (FTF-H027-P3b)

The placement runs with the private boundary enforced. `boundary.json` is the committed manifest:

- **Profile:** `zero_egress`. The internal networks have no route out, and the manifest says the same thing.
- **What it declares:** each component by its compose DNS name and port, on exactly the networks it is reached on. Each internal network has a fixed subnet in `10.231.0.0/16` for this purpose.

| Surface | Endpoint | Network |
|---|---|---|
| `data` | `postgres:5432` (tcp), `seaweedfs-factory:8333` | `data` (10.231.0.0/24) |
| `data` | `seaweedfs-upload:8333` (https; FTF-R008-P2c-U) | `upload` (10.231.5.0/24) |
| `training` | `seaweedfs-factory:8333` | `data` |
| `registry` | `mlflow:5000` | `data` + `control` (10.231.0.0/23) |
| `history` | `temporal:7233` (tcp) | `data` + `control` |
| `review` | `argilla-server:6900` | `data` + `review` + `control` (10.231.0.0/22) |
| `secrets` | none (FTF-H027-P3c-3b): no Factory process calls OpenBao in this placement, and none joins its network | |

**Which processes enforce it.** These services read the manifest at `/etc/sovra/boundary.json` (`SOVRA_PRIVATE_BOUNDARY`): `factory-api`, `training-worker`, `evaluation-worker`, `orphan-sweeper` and `workflow-worker`. The manifest is mounted read-only from `${SOVRA_BOUNDARY_MANIFEST:-./boundary.json}`.

**Which ones do not.** Some containers are covered at the network level only:
- The one-shot setup jobs: `factory-migrate` (psycopg), `factory-buckets` and `upload-bucket` (boto3). Their clients are not routed.
- The reused engines: MLflow, Argilla, Temporal, OpenBao and the stores. The application boundary does not apply inside them.

### Name resolution (FTF-H027-P3c-3a)

No Factory process resolves a public name. Every service built from the Factory's own images (`factory-api`, `factory-web`, `factory-migrate`, `factory-buckets`, `upload-bucket`, `training-worker`, `evaluation-worker`, `orphan-sweeper`, `workflow-worker`) sets `dns: ["127.0.0.1"]`. Docker's embedded resolver still answers the placement's own service names; every other name is forwarded to the container's own loopback, where nothing listens, so a public name gets no answer and no query leaves the container. No resolver service is added.

- **Provided hosts.** The identity provider and the LiteLLM gateway must resolve without DNS: name them by IP address. A hosts entry (`extra_hosts`) on a Factory service is refused by the static proofs (`tests/tasks/test_ftf_0803.py`, `tests/tasks/test_ftf_h027p3c3a.py`), because it is another way to resolve a name.
- **Do not remove the option from a Factory service.** `factory-api` and `factory-web` join `edge`, the one network that is not internal; without the option the engine forwards their lookups to the host's resolvers.
- **The reused engines** set no resolver option while they join internal networks only. The one exception is `seaweedfs-upload`, the upload store's front door: it joins `upload-edge`, which is not internal, so it carries the same option. Its image has no interpreter to ask the resolver from, so for it the option is pinned by the static proofs only, not by PB10.
- **Engine version.** The loopback resolver relies on Docker Engine 28.0 or later (the host requirement above): a `dns` server the operator sets replaces the host's resolvers, and Docker 28 resolves `127.0.0.1` inside the container's own namespace, where nothing listens. On an internal network the embedded resolver has no route out either; PB10 shows that live for MLflow, a reused engine that sets no option.
- **Proof.** `tests/tasks/test_ftf_h027p3c3a.py` checks the compose file; PB10 in `tests/integration/test_internal_placement.py` asks the resolver from inside each Factory service and inside MLflow.

### The browser origin (`browser`)

The `browser` surface lists the origins a browser may call the API from: exactly what `SOVRA_PUBLIC_WEB_ORIGIN` sets (the API reads it as `SOVRA_OIDC_ALLOWED_ORIGIN`, the one origin it grants CORS to and accepts at login). It is ingress, not a destination: nothing is ever dialled on it. The committed file declares the compose file's own default front door, `http://127.0.0.1:3000` (the web UI's published port on the default `SOVRA_FRONT_DOOR_ADDRESS`), so set `SOVRA_PUBLIC_WEB_ORIGIN=http://127.0.0.1:3000` for the stack as shipped.

**If you change the origin, change `browser` too.** It matches exactly on scheme, host and port, with no wildcard. An origin is written exactly the way a browser sends it: lower-case scheme, a default port left out, any other port in decimal; another spelling (`https://factory.corp.internal:443`, `HTTPS://...`) is refused at start, because the login check compares it with the browser's `Origin` as text (`https://factory.corp.internal` is port 443). An origin that is not declared stops the API at start with `the browser origin is not permitted by the private boundary`. Each entry also names the private network its host resolves in, for example:

```json
"browser": [{"name": "web-ui", "scheme": "https", "host": "factory.corp.internal", "port": 443, "network": "10.20.50.0/24"}]
```

### The web UI's Content-Security-Policy (FTF-H027-P3c-1b)

Every response of the web UI carries a `Content-Security-Policy` header, fixed when its image is built. The browser loads scripts, styles, images and fonts only from the web UI's own origin, and connects only to that origin, to the API origin (`SOVRA_PUBLIC_API_URL`) and, when declared, to one upload origin. Scripts get no `'unsafe-inline'` and no `'unsafe-eval'`. Styles keep `'unsafe-inline'` because the pages carry server-rendered `style` attributes and Next.js's built-in 404 and 500 pages carry an inline `<style>`.

**Dataset upload sends each part straight from the browser to the upload store** (see "The dataset upload store" below), at the endpoint the API signs part URLs for (`SOVRA_UPLOAD_S3_ENDPOINT`, see `docs/operations/direct-upload-storage.md`). That origin is in the policy: compose builds the web image with `NEXT_PUBLIC_UPLOAD_ORIGIN=https://seaweedfs-upload:8333`, the API's own endpoint, as a fixed value (FTF-R008-P2c-U; before it, the default was empty and dataset upload answered 503). No variable can make the two differ: the earlier setting `SOVRA_PUBLIC_UPLOAD_ORIGIN` is no longer read. A web image built without that origin (for example by hand, without the build argument) fails the upload at its first part: the browser refuses the request and reports a violation of `connect-src` in its console. A different value stops the build unless it is one bare origin as a browser writes it (scheme, host and port, lower case, a default port left out, no path, no trailing slash, no wildcard).

### Evidence that the boundary holds in this deployment (FTF-H027-P3c-2)

The zero-egress qualification report (FTF-0909) lists the probe `private_boundary_enforced`. It stays `not_run` until this deployment's own evidence is collected. Collect it inside the deployment, with the API image, its manifest and its resolver:

```sh
docker compose exec -e SSL_CERT_FILE=/tmp/sovra-ca-bundle.crt factory-api python -m app.services.private_boundary_evidence --out /tmp/evidence
```

**Run it with the API's own trust.** The API's start script adds the upload store's CA to the system bundle (`/tmp/sovra-ca-bundle.crt`) and uses it as `SSL_CERT_FILE`. A process started beside it does not inherit that, so the command names the bundle. Without it the collector does not trust the upload store's certificate and records `unreachable:tls_untrusted` for it, which says nothing about the deployment.

**Build the Factory image with its commit.** The image has no git metadata, so it records the commit it was built from, and the evidence is tied to that code version:

```sh
docker compose build --build-arg SOVRA_BUILD_COMMIT="$(git rev-parse HEAD)"
```

The record is exactly 40 lowercase hex characters at `/srv/sovra/BUILD_COMMIT`. Built without the argument, the image holds a placeholder and the collector refuses to write anything (`BuildCommitRecordError`, exit 1). The record is a build-time claim that this repository's CI checks against the checkout; it is not a signature. If you build your own image, you vouch for the value.

It writes `private_boundary_enforced.evidence.json` and its raw files into the directory. Exit 0 means the file was written, whatever it shows; 2 means no boundary is enforced (nothing is written); 1 means the manifest did not load. The file records, for each of the 13 surfaces, one dial to an undeclared address through the product's own entry point (passed only when it was refused and reached nothing) and a dial to every declared destination (all must be reached), and whether the deployment's resolver answers for a public name the manifest does not declare. **An answer fails the check**: a resolver that forwards queries outside is a path the boundary does not govern. The collector never closes it for you.

Build the report in the same image (`python -m app.services.zero_egress_qualification --evidence-dir DIR --out report.json`), where `SOVRA_PRIVATE_BOUNDARY` names the same manifest: evidence bound to another boundary (another id or digest) reads `failed`, a missing check `incomplete`, evidence from another commit or image `stale`. None of those is ever `passed`. The report applies no age limit to any probe's evidence.

A manifest that does not load stops every process that reads it, and each refused operation records one content-free event, `boundary_manifest_invalid` (the code only: no path, no manifest text).

## The dataset upload store (FTF-R008-P2c-U)

Browsers upload dataset parts straight to object storage with presigned URLs; the API never proxies object bytes. Publishing the Factory's own store to browsers is refused (Control-plane ruling, 2026-12-09), so uploads go to their own SeaweedFS instance, `seaweedfs-upload`, the **third front door**:

- **One bucket, two identities, no Factory identity.** It holds only the bucket `sovra-uploads`, which its start script creates through its own loopback master (no identity has Admin). Its identities are declared in `seaweedfs/upload-s3-identity.json` (inventoried by `scripts/data_exposure_check.py`): `upload-api` (the API, the single writer: read, list and write on `sovra-uploads` only) and `upload-reader` (read and list on `sovra-uploads` only, for the training mount). Their keys are the secrets `SOVRA_S3_UPLOAD_API_ACCESS_KEY`, `SOVRA_S3_UPLOAD_API_SECRET_KEY`, `SOVRA_S3_UPLOAD_READER_ACCESS_KEY` and `SOVRA_S3_UPLOAD_READER_SECRET_KEY`. The Factory's own identity is refused at this door.
- **Unsigned requests are refused for every verb.** The only thing a browser can do is PUT the part of a presigned URL: bound to one object key, one method (PUT), one part number and its length, and valid for at most 300 seconds (`PRESIGN_MAX_EXPIRES_SECONDS`), never past the upload session's own expiry.
- **CORS answers the web origin only.** The one-shot `upload-bucket` writes the bucket's CORS rule on every start with the API's identity: `PUT` from exactly `SOVRA_PUBLIC_WEB_ORIGIN`, no wildcard. It reads the rule back and fails, stopping the API's start, if it is anything else.
- **TLS, one name.** The store serves S3 over TLS only, with a certificate from the placement's SeaweedFS CA (`seaweedfs-tls`) naming `seaweedfs-upload`. The browser and the API use that one name, because a presigned URL signs its host. The API reaches it on the internal network `upload`. **The browser's machine must resolve `seaweedfs-upload` to the front door address and trust that CA** (in the volume `seaweedfs_upload_ca`, file `ca.pem`), or use the organization's DNS and PKI.
- **The boundary declares it on `data`.** An upload endpoint the boundary does not declare stops the API at start with `the upload endpoint is not permitted by the private boundary`. The API also refuses to sign a part URL for an undeclared host.
- **No egress.** The store publishes from its own network, `upload-edge`, which masquerades nothing: a packet it sends off the host gets no answer. Its S3 gRPC port (18333) shares the gateway's bind address and requires the deployment's client certificate.

**Stated limits.** SeaweedFS 3.99 lets any identity that may write the bucket replace its CORS rule, so the `upload-api` key could widen it; `upload-bucket` rewrites it and reads it back on every start (P15 widens it live with that key, reruns the job and shows another origin refused again). CORS here is defence in depth, not the access control: the presigned URL is the capability and carries its own authorisation, no browser credential is involved, and an identity that can rewrite the rule can already write objects. Follow-up FTF-R008-P2c-U-F1: give the API a store identity that cannot change bucket configuration once the store offers one. The store's mTLS-only gRPC port (18333) is reachable from the host on `upload-edge` because SeaweedFS binds it with the S3 gateway; the control is that it refuses any client without the deployment's certificate (P09). The chart deploys no upload store, and its only egress to the organisation's store is the S3 port (an ipBlock of `provided.objectStore.upload.network`, that port only). An upload abandoned without finalize keeps its parts until the API aborts it on expiry (when a client calls it again) or an operator runs `docker compose exec seaweedfs-upload sh -c 'echo "s3.clean.uploads -timeAgo=24h" | weed shell'`. The upload sweeper is not deployed yet. The store's capacity bounds what abandoned parts can take: 32 volumes of 512 MiB, **16 GiB** in all, shared with finished uploads. When it is full, part uploads fail and the API answers `storage_unavailable`.

### What the operator adds: the identity provider and the LiteLLM gateway

These are the organization's own services, so the committed file cannot name them. Its `identity` and `gateway` surfaces are empty. **With the committed file unchanged, the API refuses to start** with a typed reason: `identity provider host is not permitted by the private boundary`. If the identity provider is declared but the gateway is not, the reason is `the LiteLLM gateway host is not permitted by the private boundary`. Deny is the default.

1. Copy `boundary.json`.
2. Add the two endpoints. Use the exact scheme, host and port of `SOVRA_OIDC_TOKEN_ENDPOINT` and `SOVRA_OIDC_JWKS_URI` (one endpoint when they share a host and port), and of `SOVRA_LITELLM_GATEWAY_URL`. Each `network` is the private CIDR the name resolves into, and no wider. For example:

   ```json
   "identity": [{"name": "idp", "scheme": "https", "host": "idp.corp.internal", "port": 443, "network": "10.20.30.0/24"}],
   "gateway": [{"name": "litellm", "scheme": "https", "host": "litellm.corp.internal", "port": 443, "network": "10.20.40.0/24"}]
   ```

   **Write every port explicitly in the URLs too.** The boundary matches the URL's own scheme, host and port against the declaration, and a URL without a port does not match even when the default port is declared: `https://litellm.corp.internal` is refused with `:443` declared, `https://litellm.corp.internal:443` is admitted. The same applies to `SOVRA_OIDC_TOKEN_ENDPOINT` and `SOVRA_OIDC_JWKS_URI`. A URL without its port stops the API at start with the same typed reason as an undeclared one (`identity provider host is not permitted by the private boundary`, or `the LiteLLM gateway host is not permitted by the private boundary`).

3. Start with `SOVRA_BOUNDARY_MANIFEST=/path/to/your/boundary.json`.

### Component health checks over plain http

The placement's MLflow and Argilla listen on plain http inside the boundary. A component binding (MLflow, Argilla, LiteLLM or Temporal over HTTP) may use an `http://` endpoint only when the boundary declares that exact scheme, host and port on the component's own surface (`registry`, `review`, `gateway` or `history`). Otherwise the binding is refused when it is saved, with `approved_endpoint_http_not_declared`. With no boundary configured, endpoints stay https-only. A bare `host:port` for Temporal is never probed over HTTP.

When a binding's health is checked, the operator sees one of three outcomes:
- **Dialled.** The endpoint is declared on the component's surface. The check reaches it at the one address the boundary pinned, inside the declared network, and reports `healthy` or `unhealthy` with the HTTP status (`http_200`, `http_302` and so on). A redirect is never followed. A component that is declared but down reports `unhealthy` with `connection_failed`, never a refusal.
- **The boundary's refusal, with its event.** The endpoint is not declared on that surface: it was removed from the manifest, declared on another surface, or declared with another scheme or port. The check answers 403 `component_not_permitted_by_private_boundary`, nothing is dialled, and one refusal event is recorded on the component's surface.
- **`destination_denied`, without an event.** The endpoint's own shape is refused before the boundary is consulted, for example a port the health policy does not allow or userinfo in the URL. This is the binding's configuration, not a boundary refusal, so no refusal event is recorded.

**When this file changes in a release,** for example to add a component, merge the change into your copy. A copy that lacks a newly declared service fails closed: a typed refusal at start, or at the first call to that service. It never fails open.

**An identity provider or gateway at a public address** is refused by this placement. Many hosted ones are public. The manifest schema admits only private networks (10/8, 172.16/12, 192.168/16, loopback and fc00::/7) on every profile, `standard` included. No existing profile lets a public endpoint be declared. An organization in this position needs its identity provider and gateway reachable at a private address, for example through a private endpoint or an internal proxy.

**Upgrading.** The fixed subnets change the internal networks' options. Run `docker compose -f infra/internal/compose.yaml down` (without `-v`) before the first `up` with this version. The subnets must not overlap a network the host already uses.
