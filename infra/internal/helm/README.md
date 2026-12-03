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
| `clusterServiceNetwork` | `preview`, `browser` (the API itself) | none |
| `clusterPodNetwork` | none | none; required without the stand-ins, when no provided network (stores, identity provider, gateway) may overlap it or `clusterServiceNetwork` |

`provided.network` must be the network the stores' addresses are actually in: an egress ipBlock
matches the address a pod connects to after any Service translation, so a store fronted by an
in-cluster ClusterIP Service needs its endpoints' network, not the Service network.

The chart refuses to render when a network is missing or `/0`, when `settings.oidc.tokenEndpoint`,
`settings.oidc.jwksUri` or `settings.litellm.gatewayUrl` is not exactly `https://<host>:<port>/...`
of its declared endpoint (port written out, no user info), when the gateway is not https, when
fewer than two API or web replicas are set, when a third-party image is not pinned by digest, or when
`providedStandIn.enabled` is set with `settings.environment: production`.

## Limits

- **Generated private keys are stored by Helm.** With the chart's own CA, every certificate's private key is part of the rendered manifests (the `kubernetes.io/tls` Secrets), so it is also in Helm's release record (a Secret in the release namespace) and in the output of `helm template` or `helm get manifest`. Anyone who can read those can read the keys. To keep private keys out of Helm entirely, issue them with your own PKI and set `tls.existingSecrets`.

- **`lookup` is empty when rendering without a cluster.** `helm template`, `helm install --dry-run` and render-only GitOps tools see no existing Secrets, so they regenerate the whole TLS set on every render. Only a real `helm install` or `helm upgrade` against the cluster keeps an existing set. Use `tls.existingSecrets` with a render-only tool.
- **Kept versus regenerated can only be proven on a real install.** The static proof (`helm template`) covers the regenerate branch. On kind, live check L10 runs `helm upgrade` with every Secret present (every certificate and checksum kept), then deletes one Secret and upgrades again (every Secret regenerated under a new CA, every TLS pod rolled).
- **This chart was not rendered on the producer's machine.** That session's permission guard refused downloading a Helm binary, so `helm template` and the kind install run in the CI job `internal-production-integration`, with Helm pinned by version and checksum. The Control plane has recorded adding a pinned Helm to the environment as an owner action.
- **No replication claim for the stores.** The replicated PostgreSQL and object store are the organisation's: they are provided dependencies (HA owner: organisation). This chart deploys no database or object-store cluster. On kind, single instances labelled `provided-stand-in` prove the per-component role, limit, RLS and bucket-identity contract. Replication and failover evidence is owed on real organisation infrastructure.
