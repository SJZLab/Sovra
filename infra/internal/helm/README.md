# Sovra INTERNAL_PRODUCTION placement (Helm chart)

FTF-R008-P2a. This chart renders the Factory and its in-cluster components for the
`INTERNAL_PRODUCTION` placement profile (FINE_TUNING_FACTORY_RELEASE_1.md Sections 71.1 and 79.2).
It renders only what is in this directory: no sub-chart, no repository dependency and no operator.

## TLS on every link

By default the chart issues the placement's own CA and one certificate per service at render time,
with Helm's `genCA` and `genSignedCert`:
- The CA key exists only while rendering and is never stored.
- Each certificate carries only the service's in-cluster DNS names: `svc`, `svc.ns`, `svc.ns.svc` and `svc.ns.svc.<clusterDomain>`. There is no wildcard and no external name.
- Every listener is TLS-only, and a missing certificate stops the pod. There is no plaintext fallback.

**All-or-nothing.** The CA key is not stored, so a later render cannot sign one more certificate under the old CA. That decides what an install or upgrade does:
- If every expected Secret exists and `tls.rotate` is false, the set is kept whole.
- If any Secret is missing, or `tls.rotate` is true, the whole set is regenerated under a new CA.

Each workload's pod template carries a checksum of its service's material, so a regenerated set rolls every pod.

**Expiry.** A kept set is never renewed: certificates expire after `tls.days` (365 by default) and stay in place until `tls.rotate: true` (or a deleted Secret) regenerates the set. Rotate before expiry.

**Your own PKI.** Set `tls.existingSecrets.enabled: true`, together with:
- `tls.existingSecrets.caBundle`, a Secret with key `ca.crt`;
- one `kubernetes.io/tls` Secret name per service in `tls.existingSecrets.services`;
- `tls.existingSecrets.temporal.server`: Temporal's certificate with `ca.crt` (Temporal's CA) and `client-ca.crt` (the CA of the API's client certificate); `tls.existingSecrets.temporal.client`: the API's client certificate with `ca.crt` (Temporal's CA). Each CA issues nothing else (see "Temporal");
- `tls.existingSecrets.opensearch.node`: OpenSearch's certificate (subject `CN=opensearch`, its own in-cluster names) and `tls.existingSecrets.opensearch.admin`: its admin client certificate (subject `CN=sovra-opensearch-admin`), each a `kubernetes.io/tls` Secret with `ca.crt`, issued by an OpenSearch-only CA that issues nothing else (see "OpenSearch's certificates").

The chart then generates nothing, and the render fails if any name is missing.

## The provided dependencies and the private boundary

The API and the workers run under the declared private boundary (`zero_egress`). Every endpoint
they may reach is declared in values, with its own network (CIDR), and the default-deny
NetworkPolicies allow exactly those links:

| Value | Boundary surface | Egress |
|---|---|---|
| `provided.postgres`, `provided.objectStore.factory`, `provided.network` | `data`, `training`, `registry` | without the stand-ins, an ipBlock of `provided.network` on each store's port |
| `provided.identityProvider` (`host`, `port`, `network`) | `identity` | the API only, an ipBlock of its network on its port |
| `provided.modelGateway` (`host`, `port`, `network`) | `gateway` | the API only, an ipBlock of its network on its port |
| `provided.browserOrigin` (`scheme`, `host`, `port`, `network`) | `browser`: the origin browsers call the API from, exactly `settings.publicWebOrigin` (FTF-H027-P3c-1a); left empty, the API refuses to start | none: an origin, never dialled |
| `clusterServiceNetwork` | `registry` (MLflow, `mlflow:5443`); `secrets` (OpenBao, `openbao:8200`); `review` (Argilla, `argilla:6900`); `history` (Temporal, `temporal:7233`) | the API only, to MLflow, OpenBao, Argilla and Temporal by pod label |
| `clusterPodNetwork` | none | none; required without the stand-ins, when no provided network (stores, identity provider, gateway) may overlap it or `clusterServiceNetwork` |

`provided.network` must be the network the stores' addresses are actually in: an egress ipBlock
matches the address a pod connects to after any Service translation, so a store fronted by an
in-cluster ClusterIP Service needs its endpoints' network, not the Service network.

The chart refuses to render when a network is missing or `/0`, when `settings.oidc.tokenEndpoint`,
`settings.oidc.jwksUri` or `settings.litellm.gatewayUrl` is not exactly `https://<host>:<port>/...`
of its declared endpoint (port written out, no user info), when the gateway is not https, when
fewer than two API or web replicas are set, when a third-party image is not pinned by digest, when
`temporal.numHistoryShards` is not a whole number of at least 1, or when
`providedStandIn.enabled` is set with `settings.environment: production`.

### The resolver the organisation provides (FTF-H027-P3c-3a)

The cluster's resolver belongs to the organisation, so the chart cannot close DNS forwarding by itself. It makes the resolver a provided and required property:

- **`clusterDns.nameservers`** (required, IP addresses): the resolver every pod of the release uses. Each pod gets `dnsPolicy: None` with exactly these servers, the release's own search domains and `ndots:5`. The chart does not render without it and never falls back to the cluster's default resolver.
- **`clusterDns.namespace`, `clusterDns.podLabels`**: the pods of that resolver. The NetworkPolicy allows DNS (port 53) to them only.
- **What the organisation must provide:** a resolver at those addresses that answers the cluster's own names (`<service>.<namespace>.svc.<clusterDomain>`) and forwards no public name. A stock cluster DNS that forwards to an upstream does not meet this. The identity provider and the model gateway must be resolvable by it, or named by address.
- **What the chart cannot check at render time:** that the resolver really forwards nothing. That is measured in the deployment: the per-deployment evidence's `dns_forwarding_closed` check fails when a public name is answered.
- **In CI** the kind cluster's own CoreDNS image runs as a second, non-forwarding instance outside the release (`tests/integration/test_internal_production.py`, L21): a release pod resolves the cluster's names and gets no answer for `example.com`; a pod outside the release, on the cluster's default resolver, is answered.

## MLflow

MLflow (FTF-R008-P2a2a) is the compact placement's image: MLflow 3.18.0 behind the deployment's default-deny gate, with its built-in authentication and the AI Gateway off. Here it serves TLS at the pod on `mlflow:5443`, and only the Factory API may reach it.

It needs:
- its own PostgreSQL role `mlflow`, with the databases `mlflow` and `mlflow_auth`, on the provided PostgreSQL;
- its own identity and bucket (`mlflow-artifacts`) on its own object store (`provided.objectStore.mlflow`). That identity cannot read a Factory bucket.

Its Secrets:
- `secrets.objectStoreMlflow`, with `access_key` and `secret_key`;
- `secrets.mlflow`, with `admin_password`, `factory_password`, `flask_secret_key` and `kek_passphrase`;
- the `mlflow` key of `secrets.database`.

The Factory's MLflow binding uses the endpoint `https://mlflow:5443` with HTTP Basic as `sovra-factory`.

## OpenBao

OpenBao (FTF-R008-P2a2a) runs in server mode only, with raft storage on its own volume and TLS at the pod. **The chart never initialises or unseals it, and stores no unseal key or root token anywhere**: not in a Secret, not in values, not in the release record. Until an operator initialises and unseals it, the OpenBao pod is NotReady, and its readiness probe prints the reason (`openbao_uninitialized`, `openbao_sealed`).

The API stays up throughout. Every route that needs a secret answers its typed refusal and never falls back.

Only the Factory API pods may reach port 8200 (NetworkPolicy). The operator works from inside the OpenBao pod, against its loopback.

**First install, in this order.**

1. Install without `--wait`. OpenBao stays NotReady until step 4, so `--wait` would time out:
   `helm install sovra infra/internal/helm -n <namespace> -f <your values>`
2. Wait for every workload except OpenBao:
   `kubectl wait --for=condition=Available deployment --all`, then each other StatefulSet (`kubectl rollout status statefulset/<name>`), then the Jobs (`kubectl wait --for=condition=complete job/factory-migrate job/factory-buckets job/mlflow-bucket`).
3. Open a shell inside the OpenBao pod, against its own loopback:
   ```sh
   kubectl exec -it openbao-0 -- env BAO_ADDR=https://127.0.0.1:8200 \
     BAO_CACERT=/etc/sovra/placement-ca/ca.crt BAO_TLS_SERVER_NAME=openbao sh
   ```
4. Initialise and unseal it:
   - Run `bao operator init`. It prints the unseal keys and the root token; keep them **outside** the cluster.
   - Run `bao operator unseal` with the threshold number of keys.
   - If `init` answers "already initialized" on a fresh install, someone else initialised it, and only the API pods can reach port 8200. **Treat that as a compromise: delete the OpenBao PVC and reinstall.**
5. Give the API a scoped token. Never give it the root token. Using the root token:
   ```sh
   bao secrets enable -path=secret kv-v2
   bao policy write sovra-api - <<'HCL'
   path "secret/data/sovra/*"     { capabilities = ["read"] }
   path "secret/metadata/sovra/*" { capabilities = ["read"] }
   HCL
   bao token create -policy=sovra-api -no-default-policy
   ```
   Then, outside the pod:
   ```sh
   kubectl create secret generic sovra-openbao-api-token --from-literal=token=<the token>
   kubectl rollout restart deploy/factory-api
   ```
   Revoke the root token once the setup is done (`bao token revoke <root token>`).
6. Verify:
   - `kubectl get pod openbao-0` is Ready.
   - A secret-needing call succeeds for a reference under `secret/sovra/`.
   - `bao token lookup` with the API's token shows only the `sovra-api` policy.

**Upgrade.**

1. `helm upgrade` without `--wait`, then wait for the other workloads as in step 2 above.
2. OpenBao's StatefulSet uses `updateStrategy: OnDelete`, so an upgrade never restarts it, and so never re-seals it. If the upgrade changed its pod spec, the change waits:
   - `kubectl get statefulset openbao -o jsonpath='{.status.updatedReplicas} {.status.currentRevision} {.status.updateRevision}'` shows `0` updated replicas, and the two revisions differ.
   - The pod keeps running, unsealed, on the old spec.
3. Apply a pending change at a time you choose: `kubectl delete pod openbao-0`, wait for it to start, then unseal it again (step 4 above, without `init`).

After a certificate rotation (`tls.rotate`, or a deleted TLS Secret), OpenBao keeps serving its old certificate until that restart. The API trusts only the new CA, so secret-needing calls are refused until then.

**After any other restart** (a node drain, an eviction), OpenBao is sealed again. The raft data survives on the PVC. Unseal it with the threshold number of keys; until then it is NotReady and secret-needing calls are refused.

## OpenBao snapshots (FTF-R008-P3b)

`files/openbao/snapshot.sh` is a byte-for-byte copy of the compact placement's script. It runs on the operator's machine and reaches the pod through `kubectl exec`. The chart neither mounts nor runs it.

Tokens and keys go on the script's stdin, never on its command line. L25 in `tests/integration/test_internal_production.py` proves this runbook live.

```sh
export SOVRA_BAO_EXEC="kubectl -n <namespace> exec -i openbao-0 --"
export SOVRA_BAO_ADDR=https://127.0.0.1:8200
export SOVRA_BAO_CACERT=/etc/sovra/placement-ca/ca.crt
export SOVRA_BAO_TLS_SERVER_NAME=openbao
export SOVRA_SNAPSHOT_DIR=~/.sovra/openbao-snapshots

infra/internal/helm/files/openbao/snapshot.sh save < token-file
infra/internal/helm/files/openbao/snapshot.sh restore <snapshot> < token-file
infra/internal/helm/files/openbao/snapshot.sh restore <older snapshot> --restore-older <its raft_index> < token-file
```

**Lost PVC** (the `data-openbao-0` claim is gone or empty; the pod comes back uninitialised and NotReady):

1. Let the StatefulSet start `openbao-0` on its new, empty claim. Do not initialise it.
2. Run:
   ```sh
   infra/internal/helm/files/openbao/snapshot.sh rebuild <newest snapshot> --cluster-id <cluster_id from its .meta> < original-unseal-key-file
   ```
3. `rebuild` initialises the node with a throwaway key, held in memory inside the pod and never printed or written. It checks that the node is fresh, restores with `-force`, and unseals the node with your original key. It then checks the cluster id.
4. The pod turns Ready. The API's scoped token from step 5 works again if it was created before the snapshot.
5. **If `rebuild` fails after its init**, the node is initialised with a throwaway key that nobody holds; the refusal says so. Delete the PVC and the pod again (scale the StatefulSet to 0, delete `data-openbao-0`, scale back to 1), then rerun `rebuild`.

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

## Argilla, Redis and OpenSearch

Argilla (FTF-R008-P2a2b) is the compact placement's pinned image (v2.8.0): the server and its background worker. The server answers HTTPS only, at the pod, on `argilla:6900`, and only the Factory API may reach it. Every link it has is TLS:
- its own PostgreSQL role `argilla` and database `argilla` on the provided PostgreSQL, verify-full;
- Redis (`redis:6379`), TLS only: the plaintext port is off, the default user is off, and its one user `argilla` has no administrative or dangerous command except the `CLIENT LIST`, `SETNAME`, `GETNAME`, `ID` and `INFO` its job queue needs;
- OpenSearch (`opensearch:9200`), one node with its security plugin on and no demo configuration: TLS on HTTP and transport, basic authentication only, an `admin` user for the operator and an `argilla` user limited to Argilla's own `rg.*` indices.

Redis and OpenSearch serve Argilla only: nothing else may reach them, the API included.

Its Secrets:
- `secrets.argilla`, with `auth_secret_key`, `owner_password` and `owner_api_key` (the owner user is created at start; its key is never written to a log);
- `secrets.redis`, with `argilla_password`;
- `secrets.opensearch`, with `admin_password` and `argilla_password`;
- the `argilla` key of `secrets.database`.

The Factory's Argilla binding uses the endpoint `https://argilla:6900` with the owner API key.

**Passwords.** No start script passes a credential on a command line: each reaches its tool through a file, its environment or stdin (checked on the scripts, R13, and on the running processes, L17). The Redis password is written into Redis's configuration, so use passwords of letters, digits and `-_.~` only: no whitespace, quotes, `/` or other shell or regular-expression characters.

**OpenSearch's users and roles** (FTF-R008-P2b) are applied by the `security-admin` container of the OpenSearch pod every time the pod starts, with the chart's admin certificate (`CN=sovra-opensearch-admin`, the only admin DN, mounted nowhere else). The node never seeds them from files: on a first start it answers 503 to everyone until they are applied. On every start the pod (and so its Service) stays NotReady until the `security-admin` container has applied them in that start, so a restart on an existing index, a rotation or a regenerate is never served with the old configuration. A failed apply (a wrong admin certificate or Secret) stops that container, Kubernetes restarts it, and the pod stays NotReady; its log says why (live check L16). The admin key is PEM (PKCS#1) in its Secret; the container rewraps it to unencrypted PKCS#8 with a few lines of the image's own Python, reading and writing files named in its environment, in a memory-only volume of that container alone, so no password or key ever reaches a command line. The pod does not share its process namespace (`shareProcessNamespace: false`) and the node's container mounts neither the admin Secret nor that volume.

**OpenSearch's certificates** (FTF-R008-P2b). OpenSearch has its own CA, which issued exactly two certificates: the node's (subject `CN=opensearch`, its own in-cluster names; the only node DN) and the admin's (subject `CN=sovra-opensearch-admin`, no name; the only admin DN). The node trusts that CA alone, on HTTP and transport, so no placement certificate (and no other workload's key) is accepted there. Client certificates are optional on HTTP (`clientauth_mode: OPTIONAL`): only the admin DN gains anything from one; Argilla authenticates with its password and verifies the node against OpenSearch's CA (`/etc/sovra/opensearch-ca`). Its Secrets are `<release>-opensearch-tls-node` and `<release>-opensearch-tls-admin` (each `tls.crt`, `tls.key`, `ca.crt`), kept or regenerated with the rest of the TLS set, as one unit: a missing or incomplete OpenSearch Secret regenerates every certificate, and any regenerate issues a new OpenSearch CA, node and admin certificate together. Argilla mounts only that CA's certificate (`ca.crt`), never a key. On a regenerate the operator does nothing: the new certificates change the OpenSearch pod's checksums, so it rolls, the node starts trusting only the new CA, and its `security-admin` container applies the users and roles again with the new admin certificate. The pod is Ready, and so reachable through its Service, only once that container has applied the configuration in this start (its readiness probe checks a marker it clears at start and sets after a successful apply): a node restarted on an old security index is not served before it is re-applied. Argilla rolls onto the new CA. A node can therefore never run under a CA its applied configuration was not applied under (live check L10). The operator sees the OpenSearch and Argilla pods roll; if the pod stays NotReady, the `security-admin` container's log says why. With `tls.existingSecrets.opensearch`, the chart cannot check your certificates: make sure that CA issued nothing else.

**Rotating the OpenSearch passwords.** Change `secrets.opensearch`, then `helm upgrade`. The chart records a digest of that Secret's identity and version (its uid and resourceVersion, never its data, so no hash of a password is on a pod) on the OpenSearch and Argilla pods, so both roll: the security admin applies the new passwords (the old ones are refused from then on) and Argilla starts with its new one. A render-only tool cannot see the Secret, so with one, restart those pods yourself.

**Sizing.** OpenSearch holds the search indices of Argilla's review datasets (records and their vectors) and nothing else. `opensearch.heap` (512m) and `opensearch.storage` (5Gi) are sized for a small deployment: one Argilla server and small review datasets. Raise both for larger datasets; give the pod about twice the heap in memory. The indices can be rebuilt from Argilla's PostgreSQL database, so the volume holds no data that exists nowhere else.

## Temporal

Temporal (FTF-R008-P2a2b) is the compact placement's pinned server image (1.24.2), one server, never the development-only auto-setup image. Before it starts, the `temporal-schema` Job (the pinned admin-tools image) creates or upgrades its two schemas. It uses its own PostgreSQL role `temporal` with the databases `temporal` and `temporal_visibility`, over TLS with the server's certificate and name verified. The server's `schema-wait` init container (the same admin-tools image, the `temporal` role's password in `psql`'s environment) lets the server start only once both databases record the newest schema version that image ships; if that has not happened within `SOVRA_SCHEMA_WAIT_SECONDS` (600 s) it fails, and the pod shows `Init:Error` with the recorded and the needed version in that container's log (look at the `temporal-schema` Job).

Its frontend (`temporal:7233`) requires mutual TLS with a client certificate from **Temporal's client CA**, which issued one certificate: the Factory API's, mounted only in the API pods (`/etc/sovra/temporal-client`). Temporal's own certificate comes from **Temporal's CA**, which issued nothing else; its own services and its system worker reach each other, and its internal frontend, under that CA and never through the authorizer. No other certificate is accepted at the frontend. Only the Factory API may reach it.

**Authorization (FTF-R008-P2b, Control-plane ruling D2(a)).** The frontend authorizes every call with Temporal's built-in authorizer and its default JWT claim mapper. A call must carry `authorization: Bearer <token>`, a JWT signed by OpenBao's identity token issuer (Temporal fetches the keys from `https://openbao:8200/v1/identity/oidc/.well-known/keys`, verified against the placement CA) whose `permissions` claim names the namespace and role, such as `sovra:write`. A call with no token, an expired token, a token for another namespace, or a read token attempting a write is refused. Until the keys are first fetched (OpenBao initialised and unsealed, and the key below created) every call is refused; Temporal then caches them and refreshes them every minute (`TEMPORAL_JWT_KEY_REFRESH=1m`, set by the chart), and a refresh against a sealed OpenBao empties them: within a minute of a seal every call is refused, tokens issued before it included, until a refresh after the unseal (see "Limits"; live check L15 shows both).

What the default claim mapper checks: the signature (a key from OpenBao's issuer), the expiry, and the `permissions` claim (`<namespace>:<role>`). It does **not** check the issuer or the audience: Temporal 1.24.2's configuration template (`/etc/temporal/config/config_template.yaml` in the pinned image) has only `jwtKeyProvider`, `permissionsClaimName`, `authorizer` and `claimMapper` under `authorization`, so neither can be pinned here. So any token OpenBao's issuer signs with a `permissions` claim is honoured, whichever OpenBao role or client it was issued for: give each role a fixed claim and let only the intended identity read it (OpenBao policies on `identity/oidc/token/<role>`).

**Which OpenBao roles can mint a token Temporal accepts:** every OIDC role in OpenBao's namespace whose template emits a `permissions` claim, on any key. Temporal fetches OpenBao's whole key set (`/v1/identity/oidc/.well-known/keys`), which publishes the keys of every key any role uses, not only the `temporal` key; live check L15 shows a role on a second key being accepted. The chart creates no OIDC key or role (checked on the rendered chart, R04). Creating or changing any of them (`identity/oidc/key/*`, `identity/oidc/role/*`, in that namespace) must stay with the operator's OpenBao policy, as must reading the admin role's token. A token signed by a key OpenBao does not publish is refused (L15).

After OpenBao's first install (see "OpenBao"), the operator, with a token that may write `identity/`:

1. `bao write identity/oidc/key/temporal allowed_client_ids='*' rotation_period=24h verification_ttl=24h` (a key used by Temporal's roles only);
2. one role per caller and role on that key, each with a short `ttl` and a fixed claim, for example `bao write identity/oidc/role/temporal-sovra-write key=temporal ttl=10m template='{"permissions": ["sovra:write"]}'`, and an admin role (`["temporal-system:admin"]`) readable only under an operator policy, never by a Factory process; then dedicate the key to exactly those roles: `bao write identity/oidc/key/temporal allowed_client_ids=<their client_id values, comma-separated> rotation_period=24h verification_ttl=24h` (each `bao read -field=client_id identity/oidc/role/<role>`), so another role on that key mints nothing (live check L15)
3. registers the namespace with an admin token: `temporal operator namespace create sovra --grpc-meta "authorization=Bearer <admin token>"` (plus the API's client certificate flags).

A token is read from `identity/oidc/token/<role>` by an OpenBao identity (an entity), never by the root token.

Its Secret: the `temporal` key of `secrets.database`.

Only the frontend (`7233`) is a Service port. The server's other listeners (its internal frontend on 7236, its internal gRPC ports, membership ports 6933–6939 and the frontend's HTTP API on 7243) are on the pod's address too; the default-deny NetworkPolicy admits only the API to 7233, so nothing reaches them from outside the pod.

With `tls.existingSecrets.temporal`, the chart cannot check your certificates: make sure Temporal's CA and its client CA are not the CA that issued the other services' certificates, and that each issued nothing else.

`temporal-schema` is a Job: its pod template cannot change in place, so to upgrade the Temporal image, delete the completed Job before `helm upgrade` (it then runs again and upgrades the schema).

**History shards.** `temporal.numHistoryShards` (512 by default) is fixed when the cluster first starts. It cannot be changed afterwards (see "Limits").

Temporal is deployed and reachable only with the API's client certificate, but no Factory workflow runs on it yet: the Factory has no Temporal client in this release. The in-cluster workflow check is owed by FTF-0801, which adds the Temporal SDK and the first workflow.

## Workload classes, workers and the sweeper

FTF-R008-P2c-QW. Every pod of the release runs in one of four classes, each a PriorityClass (`<release>-serving` > `-control` > `-evaluation` > `-training`; training never preempts anything) with its own ResourceQuota (`classes.quotas`). Two more quotas admit no pod at all: one for a pod with no PriorityClass, one for a pod of any other class, so an unclassed pod is refused in the release namespace. Install the chart into a namespace labelled `pod-security.kubernetes.io/enforce=restricted`: every pod it creates meets the restricted Pod Security Standard. The chart enforces this itself (FTF-H027-F8), so it requires Kubernetes 1.30 or later (`kubeVersion: ">=1.30.0-0"`; the admission policy API is GA from 1.30, and an older cluster is refused at install rather than run without it): its ValidatingAdmissionPolicy `<namespace>-<release>-pod-security` (cluster-scoped, bound to the release namespace by name, Deny, fail closed) admits no pod, ephemeral containers included, unless the namespace enforces `restricted` at the latest version (no `pod-security.kubernetes.io/enforce-version`, or `latest`). Label the namespace before installing (`kubectl label namespace <ns> pod-security.kubernetes.io/enforce=restricted`): without it nothing runs, and removing or lowering the label later stops every new pod. No ServiceAccount of the release may create pods or pod-creating workloads (the chart grants no RBAC; proof L28). While the label is missing, pod updates in the namespace are refused too, so a pod waiting on a finalizer can stay terminating until it is restored. A cluster-level Pod Security exemption (usernames, runtime classes or namespaces in the API server's admission configuration) bypasses Pod Security while this policy still passes: keep the release namespace and its workloads out of any exemption.

**Check for Pod Security exemptions before installing** (FTF-H027-F8-F1). No API lists the exemptions in the API server's admission configuration, so check them by observation, with the dry-run-only probe the production proof itself uses (L29):

```
kubectl create namespace <ns>
kubectl label namespace <ns> pod-security.kubernetes.io/enforce=restricted
python3 infra/internal/psa_exemption_probe.py --namespace <ns> [--context <ctx>] \
  [--service-account <name> ...] [--priority-class <release>-control]
```

Run it as an identity that may create pods in `<ns>` and impersonate both ServiceAccounts and users (the RBAC verb `impersonate` on the resources `serviceaccounts` and `users`; the one that installs the chart; without impersonation the `--as` probes are reported not judged). It asks the API server to create a privileged pod in `<ns>` with a server-side dry run (nothing is stored): as you; as each `--service-account` you name (after an install, every ServiceAccount the release names: `default` and `sovra-worker`); as the controllers that create workload pods (the replicaset, statefulset, job and daemon-set controllers, by default; `--as-user` adds more); and once for every RuntimeClass the cluster has. Give `--priority-class` once the release is installed (its class quotas refuse an unclassed pod). Exit 0: every probe was refused by Pod Security, or an identity named with `--service-account`/`--as-user` may not create pods at all. Exit 1: a `FINDING` line names each identity or RuntimeClass that was admitted (exempt) or could not be judged (including when you may not create pods yourself, or the API server did not answer); remove that exemption, or do not install. Exit 2: kubectl could not be run. Its limit: known identities and present RuntimeClasses are not exempt; this is not proof that no exemption exists. A namespace exemption is caught only because every probe runs in `<ns>`: run it in the namespace you install the release into, never in another one.

**Worker templates (UNWIRED).** The training and evaluation workers are command-line jobs, not daemons, so the chart ships each as a PodTemplate (`training-worker`, `evaluation-worker`): the exact pod a Job of that worker runs, in its class, as the `sovra-worker` ServiceAccount (no token, no RBAC), with the `sovra_app` database role (shared with the API, as in the compact placement; never another component's role or the API's own OIDC and session Secrets), the Factory object-store identity and (evaluation) its SSE-C key, and no other Secret. The training template holds one GPU and runs on `gpuNode.nodeSelector`. Nothing in the product instantiates them yet: FTF-0801 (the Temporal worker and its job supervisor) will. Each template's pod passes FTF-0805's own pod-security check unchanged; FTF-0805's storage-shape check does not apply, because a Factory worker holds a database role and a BYOC job never does. Give `images.factory.digest` (with the tag) so the templates name the image by digest.

**The orphan sweeper** (FTF-0809-P3) runs as the `orphan-sweeper` Deployment on the GPU nodes' selector, as `sovra-worker` with the `sovra_app` database role only. Set `sweeper.organizations` (canonical organization UUIDs, comma-separated); with none, every pass is BLOCKED and the sweeper stays NotReady. A pod has no view of the host's processes (no `hostPID`), so its GPU-process check answers `host_process_view_unavailable` (not "no GPU"); the Kubernetes form of that check is FTF-0809-F2.

**Serving keeps its place (FTF-R008-P2c-S).** The serving class preempts lower classes; training never preempts. A serving pod is put in the serving class by configuration: the BYOC serving controller (`python -m workers.deploy serving start`, FTF-1003) sets the pod's `priorityClassName` from `SOVRA_SERVING_BYOC_PRIORITY_CLASS` (for this chart `<release>-serving`), refuses a `system-` class, and creates nothing when the admitted pod (server dry run) or the created Job carries another class. Unset, the pod names none. The chart itself deploys no serving workload. Live check L20 shows on kind that, with the serving pod on the GPU node, a training pod from the chart's template that takes all the node's free CPU neither evicts nor preempts it, the serving front answers its declared client throughout, and a training pod beyond capacity stays Pending. Started on a node already full of training pods, serving preempts one: that pod carries the cluster's `DisruptionTarget` condition and its Job fails, never succeeds. **L20 runs the real serving front, pod entry and controller with the FTF-1003-P4 proof's TEST-ONLY stand-in engine** (not vLLM), and **its GPU is SIMULATED**: the test patches `nvidia.com/gpu` into the kind GPU node's status and labels the node `sovra.dev/simulated-gpu`. The chart never advertises or simulates a GPU (R14), and no product code fakes one. Contention on a real NVIDIA GPU is owed evidence (docs/certifications/gpu-owed.md).

**A preempted or evicted training run has no typed product outcome yet.** Kubernetes ends its Job as failed, with no retry (backoffLimit 0). The worker templates are UNWIRED, so the typed outcome (failed with code preempted or evicted, never success, never silently retried) is owed by FTF-0801, the slice that instantiates them.

## Limits

- **Temporal and a sealed OpenBao.** If OpenBao is sealed (or its OIDC key not yet created) when Temporal starts, Temporal cannot fetch the issuer's keys and refuses every client call until it can. Temporal refetches the keys every minute, and the pinned release (1.24.2) does not check the answer's HTTP status: a sealed OpenBao's 503 error body reads as an empty key set and replaces the keys it held. So within one minute of a seal Temporal refuses every client call, tokens issued before the seal included, and it accepts them again within one minute of the unseal (proven live, L15). A seal is therefore an outage of every Temporal client call, never a silent acceptance (fail closed); treat sealing OpenBao as stopping Temporal's clients. An unreachable OpenBao is different: the fetch fails with an error and Temporal keeps the keys it holds; and the fetch has no timeout, so a connection that hangs stalls every later refresh until it ends. Keep token lifetimes short.
- **Whoever can read Secrets in the release namespace is OpenSearch admin.** That was already true before FTF-R008-P2b, through the admin password Secret (`secrets.opensearch`) and the node's own key. The chart's OpenSearch admin certificate (`CN=sovra-opensearch-admin`, from OpenSearch's own CA) is one more such key: it is in its own Secret, mounted only in the OpenSearch pod's `security-admin` container, and like every chart-generated key it is also in Helm's release record (see the next point). OpenSearch cannot bind an admin certificate to a source: anyone holding that key who can reach port 9200 is admin. Only the Argilla pods and the OpenSearch pod itself reach 9200 (NetworkPolicy). Issue it from your own PKI (`tls.existingSecrets.opensearch`) to keep it out of Helm.
- **Generated private keys are stored by Helm.** With the chart's own CA, every certificate's private key is part of the rendered manifests (the `kubernetes.io/tls` Secrets), so it is also in Helm's release record (a Secret in the release namespace) and in the output of `helm template` or `helm get manifest`. Anyone who can read those can read the keys. To keep private keys out of Helm entirely, issue them with your own PKI and set `tls.existingSecrets`.

- **`lookup` is empty when rendering without a cluster.** `helm template`, `helm install --dry-run` and render-only GitOps tools see no existing Secrets, so they regenerate the whole TLS set on every render. Only a real `helm install` or `helm upgrade` against the cluster keeps an existing set. Use `tls.existingSecrets` with a render-only tool.
- **Kept versus regenerated can only be proven on a real install.** The static proof (`helm template`) covers the regenerate branch. On kind, live check L10 runs `helm upgrade` with every Secret present (every certificate and checksum kept), then deletes one Secret and upgrades again (every Secret regenerated under a new CA, every TLS pod rolled).
- **This chart was not rendered on the producer's machine.** That session's permission guard refused downloading a Helm binary, so `helm template` and the kind install run in the CI job `internal-production-integration`, with Helm pinned by version and checksum. The Control plane has recorded adding a pinned Helm to the environment as an owner action.
- **Upgrading a release from before FTF-R008-P2a2b, or from P2a2b to P2b, regenerates the TLS set.** Temporal's client CA and OpenSearch's own CA and certificates do not exist yet, so the set is incomplete: the upgrade issues every certificate under new CAs, every TLS workload rolls, and OpenBao's change waits for the operator (see "OpenBao", "Upgrade").
- **Temporal's history shard count is fixed at first install.** `temporal.numHistoryShards` decides how Temporal partitions its history in PostgreSQL. Temporal cannot change it after the cluster's first start, and the chart does not guard an upgrade that changes it. Choose it before the first install (512 by default); changing it later means a new Temporal cluster with new databases.
- **Single replicas, no availability claim, for the in-cluster components.** MLflow, OpenBao, Argilla (server and worker), Redis, OpenSearch and Temporal each run one replica. What their loss stops:
  - MLflow: model registration and tracking.
  - OpenBao: every route that needs a secret (it answers its typed refusal), and again after any restart until the operator unseals it.
  - Argilla, Redis or OpenSearch: the review queue (reviews, annotation, the review export). Redis holds only Argilla's background job queue, with no persistence: a restart loses queued jobs, never review data.
  - Temporal: workflows. No Factory workflow runs on it in this release.
  Each component's line in `dependency-inventory.yaml` (`availability`) states its failure effect, its recovery path and where its data lives. Live check L23 (FTF-R008-P2c-MA) takes each one's pod away in turn: while it is gone the dependent call ends with its typed unavailable result (never success), and after it returns the data written before is still there. OpenBao comes back sealed: the operator's unseal is its recovery path.
- **L12 exercises the product's secret resolution in the API pod, not its HTTP route.** The live check imports the function the LiteLLM connection routes call (`_resolve_inference_key` with `_default_secret_manager_config`) inside an API pod, with that pod's environment, network and boundary. The HTTP route is not called in the cluster because the CI identity provider is a TCP stand-in that cannot issue a login; the route itself is proven by the connection-validation proofs.
- **The API's trust bundle includes the placement CA for every HTTPS call.** The API's single trust bundle is the image's system CAs, the provided stores' CA and the chart's placement CA. So the placement CA is also trusted for the organisation's own endpoints (identity provider, gateway); a certificate it issued for any name would be accepted there. Its key exists only while Helm renders and is never stored (or use `tls.existingSecrets`).
- **No replication claim for the stores.** The replicated PostgreSQL and object store are the organisation's: they are provided dependencies (HA owner: organisation). This chart deploys no database or object-store cluster. On kind, single instances labelled `provided-stand-in` prove the per-component role, limit, RLS and bucket-identity contract. Replication and failover evidence is owed on real organisation infrastructure.

## The web UI's Content-Security-Policy (FTF-H027-P3c-1b)

The web image carries its `Content-Security-Policy` from its build (see `infra/internal/README.md`,
"The web UI's Content-Security-Policy"). Build it with `--build-arg NEXT_PUBLIC_API_BASE_URL=` set to
`settings.publicApiUrl` and `--build-arg NEXT_PUBLIC_UPLOAD_ORIGIN=https://<host>:<port>` with the
`host` and `port` of `provided.objectStore.upload` (the API's `SOVRA_UPLOAD_S3_ENDPOINT`; one bare
origin, a default port left out, no wildcard). The chart cannot set a build argument: without it the
browser refuses a direct upload to the store and reports a `connect-src` violation.

Live check L22 (FTF-R008-P2c-MA) shows it in a real browser: headless Chromium loads the upload page
from the web UI's own origin, so the shipped header applies, uploads a file straight to the upload
store and finalizes it with no CSP violation; a PUT from the same page to an origin outside
`connect-src` is blocked (a `securitypolicyviolation` event and the console's refusal).

## Evidence that the boundary holds in this deployment (FTF-H027-P3c-2)

Build the Factory image with `--build-arg SOVRA_BUILD_COMMIT="$(git rev-parse HEAD)"` (the image
records its commit; a build-time claim, not a signature). Then collect inside the API pod, with the
cluster's own resolver, and build the report in the same pod:

```sh
kubectl exec deploy/factory-api -- python -m app.services.private_boundary_evidence --out /tmp/evidence
```

See `infra/internal/README.md`, "Evidence that the boundary holds in this deployment", for what the
29 checks are and how the report reads them. A resolver that answers for an undeclared public name
fails `dns_forwarding_closed`; the chart does not close it for you.

## The dataset upload store (FTF-R008-P2c-U)

Browsers PUT dataset parts straight to object storage with presigned URLs; the API never proxies
object bytes. The upload store is `provided.objectStore.upload`, the organisation's own S3 service,
declared like the other provided stores and **never deployed by this chart** (and never the
Factory's own store):

- `host` and `port`: the one name browsers and the API both use over HTTPS (a presigned URL signs
  its host). `network`: the CIDR that name resolves in (the boundary's `data` endpoint and the API's
  egress ipBlock; it may not overlap the cluster's networks). `caSecret`: a Secret (key `ca.crt`)
  with the CA that signed its certificate; empty uses `provided.caSecret`.
- The operator creates the bucket `sovra-uploads` and one identity for the API that may read, list
  and write that bucket only (no Admin, no other bucket), and puts its keys in the Secret
  `secrets.objectStoreUpload` (`api_access_key`, `api_secret_key`). Unsigned requests must be
  refused for every verb. A read-only identity on the same bucket is declared for the training
  mount (FTF-R003-P5b) when it is wired.
- The Job `upload-bucket` writes the bucket's CORS rule (PUT from `settings.publicWebOrigin` only,
  no wildcard) with the API's identity on every install and upgrade, and reads it back.
- The API refuses to start with an upload endpoint the boundary does not declare
  (`upload_endpoint_not_permitted_by_private_boundary`) and refuses to sign a part URL for an
  undeclared host. A part URL lives at most 300 seconds and binds one key, PUT and one part.
- The kind proof stands the store in with one SeaweedFS pod outside the release, labelled
  `provided-stand-in` and created by the proof, never by the chart.

**Abandoned uploads.** The upload sweeper is not deployed yet: an upload abandoned without finalize
keeps its parts until the API aborts it on expiry or a lifecycle rule on the organisation's store
does. Its size is bounded only by that store's quota on the bucket; set one.
