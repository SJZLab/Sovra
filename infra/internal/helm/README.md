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
- one `kubernetes.io/tls` Secret name per service in `tls.existingSecrets.services`.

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
| `clusterServiceNetwork` | `preview`, `browser` (the API itself); `registry` (MLflow, `mlflow:5443`); `secrets` (OpenBao, `openbao:8200`) | the API only, to MLflow and OpenBao by pod label |
| `clusterPodNetwork` | none | none; required without the stand-ins, when no provided network (stores, identity provider, gateway) may overlap it or `clusterServiceNetwork` |

`provided.network` must be the network the stores' addresses are actually in: an egress ipBlock
matches the address a pod connects to after any Service translation, so a store fronted by an
in-cluster ClusterIP Service needs its endpoints' network, not the Service network.

The chart refuses to render when a network is missing or `/0`, when `settings.oidc.tokenEndpoint`,
`settings.oidc.jwksUri` or `settings.litellm.gatewayUrl` is not exactly `https://<host>:<port>/...`
of its declared endpoint (port written out, no user info), when the gateway is not https, when
fewer than two API or web replicas are set, when a third-party image is not pinned by digest, or when
`providedStandIn.enabled` is set with `settings.environment: production`.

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

**First install.**

```sh
kubectl exec -it openbao-0 -- env BAO_ADDR=https://127.0.0.1:8200 \
  BAO_CACERT=/etc/sovra/placement-ca/ca.crt BAO_TLS_SERVER_NAME=openbao sh
bao operator init            # prints the unseal keys and the root token: keep them OUTSIDE the cluster
bao operator unseal          # repeat with the threshold number of keys
```

If `bao operator init` answers "already initialized" on a fresh install, someone else initialised it, and only the API pods can reach port 8200. **Treat that as a compromise: delete the OpenBao PVC and reinstall.**

**The API's token.** Never give the API the root token. Using the root token, the operator:
1. enables the key-value engine;
2. writes a policy that reads only the API's paths;
3. creates a token with that policy and no default policy;
4. stores the token in the Secret `secrets.openbaoApiToken` (key `token`);
5. restarts the API.

```sh
bao secrets enable -path=secret kv-v2
bao policy write sovra-api - <<'HCL'
path "secret/data/sovra/*"     { capabilities = ["read"] }
path "secret/metadata/sovra/*" { capabilities = ["read"] }
HCL
bao token create -policy=sovra-api -no-default-policy
kubectl create secret generic sovra-openbao-api-token --from-literal=token=<the token>
kubectl rollout restart deploy/factory-api
```

Revoke the root token once the setup is done (`bao token revoke <root token>`).

**After a restart.** An OpenBao pod restart (a node drain, an upgrade, a certificate rotation) leaves it sealed. The raft data survives on the PVC. Unseal it again with the threshold number of keys. Until then it is NotReady and secret-needing routes are refused.

**Helm `--wait`.** OpenBao is NotReady until it is unsealed, so `helm install --wait` and `helm upgrade --wait` wait for it until they time out. Install without `--wait` and wait for the other workloads yourself; the placement proof waits for every Deployment, every other StatefulSet and every Job. Or unseal OpenBao while Helm waits.

## Limits

- **Generated private keys are stored by Helm.** With the chart's own CA, every certificate's private key is part of the rendered manifests (the `kubernetes.io/tls` Secrets), so it is also in Helm's release record (a Secret in the release namespace) and in the output of `helm template` or `helm get manifest`. Anyone who can read those can read the keys. To keep private keys out of Helm entirely, issue them with your own PKI and set `tls.existingSecrets`.

- **`lookup` is empty when rendering without a cluster.** `helm template`, `helm install --dry-run` and render-only GitOps tools see no existing Secrets, so they regenerate the whole TLS set on every render. Only a real `helm install` or `helm upgrade` against the cluster keeps an existing set. Use `tls.existingSecrets` with a render-only tool.
- **Kept versus regenerated can only be proven on a real install.** The static proof (`helm template`) covers the regenerate branch. On kind, live check L10 runs `helm upgrade` with every Secret present (every certificate and checksum kept), then deletes one Secret and upgrades again (every Secret regenerated under a new CA, every TLS pod rolled).
- **This chart was not rendered on the producer's machine.** That session's permission guard refused downloading a Helm binary, so `helm template` and the kind install run in the CI job `internal-production-integration`, with Helm pinned by version and checksum. The Control plane has recorded adding a pinned Helm to the environment as an owner action.
- **No replication claim for the stores.** The replicated PostgreSQL and object store are the organisation's: they are provided dependencies (HA owner: organisation). This chart deploys no database or object-store cluster. On kind, single instances labelled `provided-stand-in` prove the per-component role, limit, RLS and bucket-identity contract. Replication and failover evidence is owed on real organisation infrastructure.
