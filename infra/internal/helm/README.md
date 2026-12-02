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

**Your own PKI.** Set `tls.existingSecrets.enabled: true`, together with:
- `tls.existingSecrets.caBundle`, a Secret with key `ca.crt`;
- one `kubernetes.io/tls` Secret name per service in `tls.existingSecrets.services`.

The chart then generates nothing, and the render fails if any name is missing.

## Limits

- **`lookup` is empty when rendering without a cluster.** `helm template`, `helm install --dry-run` and render-only GitOps tools see no existing Secrets, so they regenerate the whole TLS set on every render. Only a real `helm install` or `helm upgrade` against the cluster keeps an existing set. Use `tls.existingSecrets` with a render-only tool.
- **Kept versus regenerated can only be proven on a real install.** The static proof (`helm template`) covers the regenerate branch. Keeping the set across an upgrade, and regenerating it after one Secret is deleted, are proven by the install on kind.
- **This chart was not rendered on the producer's machine.** That session's permission guard refused downloading a Helm binary, so `helm template` and the kind install run in the CI job `internal-helm-integration`, with Helm pinned by version and checksum. The Control plane has recorded adding a pinned Helm to the environment as an owner action.
- **No replication claim for the stores.** The replicated PostgreSQL and object store are the organisation's: they are provided dependencies (HA owner: organisation). This chart deploys no database or object-store cluster. On kind, single instances labelled `provided-stand-in` prove the per-component role, limit, RLS and bucket-identity contract. Replication and failover evidence is owed on real organisation infrastructure.
