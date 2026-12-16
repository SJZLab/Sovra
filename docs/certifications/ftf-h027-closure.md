# FTF-H027 closure table (slice P3c-3c)

FTF-H027: Full private data path and measured egress evidence (R1 §11-12, 65, 77, 81; scenario Q23).
This table maps every clause of the task packet and of §12 to the slice that proves it, or marks it
OPEN with a proposed follow-up id. It is evidence for the Control plane, not a verdict (Law 4): the
parent is certified only when every OPEN row is tested or excluded by a Control-plane ruling.
Rulings: 2026-12-10 (scope (a): the table names open items; the Control plane rules exclusions).

Ledger lines are `docs/certifications/ledger.md`; "gate" is the `gate` job of `.github/workflows/ci.yml`.

## 1. Slices

| Slice | What it proves | Proof (tests/) | Live CI job | Ledger |
|---|---|---|---|---|
| P1 | process-scope private data path: DNS, TLS identity, IPv6, metadata, canaries, telemetry, external judge refused, qualification fields | tasks/test_ftf_h027.py; integration/test_ftf_h027_private_data_path.py | private-data-path-integration | CERTIFIED L2 2026-12-01 (L12511) |
| P2 | Temporal histories metadata-only; codec refusal and audit | tasks/test_ftf_h027_p2.py; integration/test_ftf_h027_p2_temporal_history.py | temporal-history-integration | CERTIFIED L2 2026-12-01 (L12512) |
| P3a | cluster scope (kind + Calico, dual stack): CNI egress, DNS, node/host, metadata (conditional), RBAC | tasks/test_ftf_h027_p3a.py; integration/test_ftf_h027_p3a_cluster.py | private-boundary-cluster-integration | CERTIFIED L2 r2 2026-12-02 (L12602) |
| P3b | boundary enforced in the compact placement (one committed manifest, operator file) | tasks/test_ftf_h027_p3b.py | gate; internal-placement-integration | CERTIFIED 2026-12-03 (L12823) |
| P3c-1a | `browser` surface: the API starts only with its origin declared | tasks/test_ftf_h027_p3c1a.py | gate; web-live-build-integration (built-app scan) | CERTIFIED L2 2026-12-08 (L12836) |
| P3c-1b | the web app's Content-Security-Policy | tasks/test_ftf_h027_p3c1b.py | gate | CERTIFIED L2 2026-12-08 (L12857) |
| P3c-2 | per-deployment evidence (28 checks), `boundary_manifest_invalid` | tasks/test_ftf_h027_p3c2.py | gate; internal-placement-integration (PB9); internal-production-integration (L05, L12) | CERTIFIED L2 slice (L12966; PR #1345, merge ce683b4c) |
| P3c-3a | DNS forwarding closed in both placements | tasks/test_ftf_h027p3c3a.py | gate; internal-placement-integration (PB10, PB9); internal-production-integration (L21, R12, R15, L05) | certified (Control plane, 2026-12-10), ledger line pending (PR #1360, merge e702fa2e) |
| P3c-3b | wiring agrees with the manifest: preview on `source`, chart `preview` and compact `secrets` empty, TLS stand-ins | tasks/test_ftf_h027p3c3b.py | gate; both placement jobs | PR #1391, open |
| P3c-3c | this table; csp.mjs advisories A1-A3 | tasks/test_ftf_h027p3c3c.py | gate | this PR |
| P4a | storage through the boundary (`data`, `training`) | tasks/test_ftf_h027_p4a.py; integration/test_ftf_h027_p4a_storage_boundary.py | storage-semantics-integration | CERTIFIED L2 2026-12-02 (L12586) |
| P4b | transports through the boundary (incl. `identity`) | tasks/test_ftf_h027_p4b.py; integration/test_ftf_h027_p4b_transport_boundary.py | storage-semantics-integration | CERTIFIED L2 2026-12-02 (L12586) |
| P4c-A (gateway) | `gateway` / `judge` separation | tasks/test_ftf_h027_p4c_gateway.py | gate | CERTIFIED L2 2026-12-02 (L12674) |
| P4c-1 | entry points through the boundary | tasks/test_ftf_h027_p4c1.py; integration/test_ftf_h027_p4c1_entry_points.py | storage-semantics-integration | verdict pending (no verdict found in the ledger or queues) |
| P4c-B | every raw outbound transport routed or a named exclusion (sweep); `registry`, `review`, `secrets`, `preview`/`source` rows | tasks/test_ftf_h027_p4c_b.py; integration/test_ftf_h027_p4c_b_database.py | device-lease-integration | CERTIFIED L2 2026-12-02 (L12715) |
| P4c-B2 | component health checks through the boundary | tasks/test_ftf_h027_p4c_b2.py | gate | CERTIFIED L2 2026-12-03 (L12804) |
| P4c-B3 | declared plain-http components | tasks/test_ftf_h027_p4c_b3.py | gate | CERTIFIED 2026-12-08 (L12823) |
| P4c-C (+F1) | `source` (project profile) | tasks/test_ftf_h027_p4c_c.py; integration/test_ftf_h027_p4c_c_project_profile.py | github-repository-listing-integration | CERTIFIED L2 r2 2026-12-03 (L12772) |

## 2. Clauses

| # | Clause (packet / §12) | Status | Proof |
|---|---|---|---|
| C1 | Permitted/denied DNS paths | PROVEN | P1 flows B, R (rebinding refused); P3a resolver v4/v6 denied, kube-dns allowed; P3c-3a PB10/L21 and the per-deployment `dns_forwarding_closed` (PB9, L05) in both placements |
| C2 | TLS / verified destination identity | PROVEN | P1 ACC1 flow B (decrypted at the destination), TLSX (name mismatch coded) |
| C3 | IPv6 paths | PROVEN | P1 flows V6, MAP; P3a store-v6, other-v6, resolver-v6 denied |
| C4 | Cloud metadata endpoints | PARTIAL, OPEN as F7 | process scope PROVEN (P1 M4/M6; url_policy blocks 169.254.169.254). Cluster: P3a's listener check is conditional (BLOCKED_EXTERNAL when unreachable, no claim; test_ftf_h027_p3a_cluster.py:574-582) and applies `render_boundary_policies`, not the chart |
| C5 | Node / host networking | PROVEN | P3a api-node and kubelet v4/v6 denied; chart pods carry no hostNetwork/PID/IPC (test_internal_production.py FORBIDDEN_POD_KEYS) |
| C6 | Storage endpoints | PROVEN | P3a declared store on its declared port only; P4a |
| C7 | Pod RBAC cannot alter policy | PROVEN | P3a `can-i create networkpolicies / pods / get secrets` = no |
| C8 | Privileged pod creation prevented | PARTIAL, OPEN as F8 | the chart proof's namespace is labelled `restricted` and L18 shows a privileged worker Job refused with "violates PodSecurity" (test_internal_production.py, L18, near line 7041); the chart itself ships no admission policy and only documents the label (helm/README.md:198); P3a has no PSA check |
| C9 | Temporal histories metadata-only | PROVEN | P2 ACC (live history), FAULT |
| C10 | Temporal payload encryption | OPEN as F4 | not tested |
| C11 | Inspect DLQs, backups and UI exports of histories | OPEN as F5 | disclosed untested (test_ftf_h027_p2_temporal_history.py:25-27; L12512 requires test or ruling) |
| C12 | Workflow ids, task queues, search attributes, metric labels content-free | PARTIAL, OPEN as F6 | ids, queues, search attributes: P2 (search attributes are a violation, temporal_history_policy.py:24, 344). Metric labels: not tested |
| C13 | Canaries (literal, encoded, fragmented) in error paths, tool results, artifacts, histories | PROVEN | P1 ACC1 (fragment_canary, any encoding; error path, log, artifact, tool result); P2 (history) |
| C14 | Canaries in metrics, traces, browser reports | OPEN as F9 | not tested |
| C15 | Telemetry schema bounds; a malicious worker cannot send arbitrary payloads to a permitted collector | PROVEN | P1 ACC2; tasks/test_ftf_h027.py FTF-H027-T |
| C16 | External model / judge attempt denied | PROVEN | P1 flow X (`security_profile_route_blocked`); P4c-A |
| C17 | Content telemetry denied | PROVEN | P1 ACC2 |
| C18 | Blocked-egress counters | OPEN as F10 | not tested (see §4) |
| C19 | Qualification evidence: topology, policy digest, enforcement version, attempted routes, blocked/allowed destinations, inspected stores, threat-model exclusions | PROVEN (process + cluster scope) | P1 (SCOPE `partial`, fields recorded); P3a (policy and boundary digests); P3c-2 per deployment (boundary id and digest, commit, image) |
| C20 | Each surface constrained inside the declared boundary (goal) | PROVEN | per surface, §3; per-deployment refused/routed for 13 surfaces (P3c-2) |
| C21 | Bounded tested assurance; operator and model-memorisation risks reported (negative acceptance) | PROVEN | every manifest's `threat_model_exclusions` (authorized_operator_access, model_memorization, privileged_host_compromise, ciphertext_only_capture); P1 SCOPE `partial` |
| C22 | No full release claim until all mapped scenarios and exact-revision evidence pass | OPEN until F4-F11 are tested or excluded | this table |
| C23 | Built web app loads nothing from outside its origin (P3c-1a advisory c) | PARTIAL, OPEN as F11 | the scan (test_ftf_h027_p3c1a.py:463-511) matches literal URLs only; a runtime-built URL is not seen; the CSP (P3c-1b) is the enforcing control |

## 3. Surfaces and per-deployment destinations

The destination lists below describe main after P3c-3b (PR #1391) merges. Until then, main's compact manifest still declares OpenBao on `secrets`, and the chart and local-stack manifests still declare the API's own address on `preview`.

Proof per surface (transport): `source` P4c-C, P4c-B (S3/MinIO preview, P3c-3b); `preview` none (no caller since P3c-3b); `data`, `training` P4a, P4b, P4c-1; `embedding` no product transport exists (test_ftf_h027_p4c_b.py:1222); `judge`, `gateway` P4c-A; `registry`, `review`, `secrets` P4c-B, P4c-B2; `history` P2; `browser` P3c-1a, P3c-1b; `telemetry` P1; `identity` P4b.

Per-deployment evidence (P3c-2's collector, `<surface>_refused` and `<surface>_routed` for 13 surfaces):

| Placement | Manifest | Declared destinations | Pinned unreached |
|---|---|---|---|
| compact | infra/internal/boundary.json | data: postgres, seaweedfs-factory, seaweedfs-upload; training: seaweedfs-factory; registry: mlflow; history: temporal; browser: the web UI origin; review: argilla-server. Empty: source, preview, embedding, judge, telemetry, identity, gateway (operator declares), secrets (P3c-3b ruling A) | none (PB9, test_internal_placement.py) |
| chart | infra/internal/helm/templates/boundary.yaml | data: object store, postgres, upload store; training: object store; registry: object store, mlflow; history: temporal; browser: provided origin; identity: provided IdP; gateway: provided LiteLLM; secrets: openbao; review: argilla. Empty: source, preview (P3c-3b), embedding, judge, telemetry | secrets/openbao at L05 only (`timed_out`: uninitialised and NotReady by design); L12 reaches it after unseal (test_internal_production.py) |
| local stack | infra/policies/private_data_plane.yaml | process boundary of the P4a/P4b/P4c-1 and H012 integrations | no per-deployment evidence run (not a shipped placement) |

The chart's `identity` and `gateway` are reached in CI through TLS stand-ins whose certificate comes from the proof's own CA, the same CA that signs the upload-store stand-in; the API pod trusts it through its upload-CA mount. In a real deployment the provided services are verified against `provided.caSecret` or the system CAs.

## 4. Open items

For each, whether the Release 1 product exercises the surface today (Control plane rules exclusions).

| Id | Open item | Exercised by Release 1 today? |
|---|---|---|
| FTF-H027-F4 | Temporal payload encryption at rest | No Temporal SDK in the product: `temporalio` is not a dependency and nothing imports it; "no Factory workflow or worker runs yet ... Payloads are not encrypted at rest by a payload codec" (packages/security/temporal_history_policy.py:32-39). Temporal is TLS/mTLS in transit only (helm/templates/temporal.yaml:1-15). Plan requires it: §12 (R1 line 1415). |
| FTF-H027-F5 | Inspect DLQs, backups and UI exports of histories | DLQ: none in the product. Temporal UI / archival / history export: not deployed (no temporal-ui in compose or chart). Backups: declared (dependency-inventory.yaml:101, 228 -> scripts/postgres_backup.py, a manual pg_dump CLI) but no scheduled job runs it and it never names the temporal databases. Plan requires inspection (line 1415) and restored backups (§48, line 2662). |
| FTF-H027-F6 | Metric labels content-free | No Prometheus / OpenTelemetry exporter: an in-memory registry only (apps/api/app/config/observability_foundation.py:118-130, "the seam a real exporter attaches to later"); no Temporal metrics configured. Plan requires metrics (§4 line 302; §47). |
| FTF-H027-F7 | Cloud metadata in the cluster, unconditionally, against the chart's own policies | The chart's default-deny (helm/templates/networkpolicies.yaml:36-43) denies 169.254.169.254 unless an ipBlock includes it, but `sovra.network` accepts any IPv4 CIDR /8-/32 (helm/templates/_helpers.tpl:169-177), so `provided.network` may legally be 169.254.0.0/16; IPv6 IMDS not covered. |
| FTF-H027-F8 | Privileged pod creation refused by the shipped chart | Pods set `allowPrivilegeEscalation: false` (helm/templates/_helpers.tpl:60); PSA is documented, not shipped (helm/README.md:198); refusal shown only in the proof's own labelled namespace (L18). |
| FTF-H027-F9 | Canaries in metrics, traces, browser reports | Traces: none emitted; third-party OTLP endpoints are refused (workers/deploy/adapters/vllm_adapter/serving_config_compiler.py:672; workers/training/adapters/axolotl_adapter/config_compiler.py:244-245). Browser reports: none (no report-uri / report-to in apps/web/csp.mjs; NEXT_TELEMETRY_DISABLED=1, infra/internal/web/Dockerfile:7). Metrics: see F6. |
| FTF-H027-F10 | Blocked-egress counters | A bounded in-process log of refusals (`_REFUSALS`, maxlen 1024; packages/security/privacy_boundary.py:346-376) plus a `boundary_refused_<surface>` event and a warning per refusal; no production reader, no exported counter. Plan requires counters (line 1417). |
| FTF-H027-F11 | Built-app scan sees runtime-built URLs | The scan is test code (web-live-build-integration, ci.yml:5223-5230) matching literals; the CSP is the enforcing control in the browser. |

## 5. Folded advisories

- **P3c-1b-A1 to A3** (apps/web/csp.mjs, proven by tests/tasks/test_ftf_h027p3c3c.py):
  - A1: the credentials check is kept and pinned on the API base. The API base is compiled into the client bundle as written and the parsed origin drops credentials, so this is the only check that sees them. On the upload origin, the bare-origin comparison also refuses them, which is why the earlier fault stayed GREEN.
  - A2: a trailing-dot host is refused for both settings, because a browser treats it as a separate origin.
  - A3: with an https API base the upload origin must be https. Both shipped placements serve the app and the upload store over TLS, and compose and the chart name https upload origins, which P3c-1b pins. The build cannot tell which placement it is for, so only an all-plain-http build may name an http upload origin; the live-build proof's http run is pinned as building. An http upload from an https page would be mixed content, which browsers block.
- **P3c-3a advisories** (proven by tests/tasks/test_ftf_h027p3c3c.py, criterion DNSADV):
  - The chart's resolver address check is now one anchored alternation: IPv4 octets 0-255, or IPv6 with two or more colons. Near-miss host names and addresses are refused at render (R12). `::` and `:::` still pass the pattern; Kubernetes rejects them when the pod is applied. IPv4-mapped IPv6 is refused (fails closed; write the plain IPv4).
  - PB10 also asks MLflow, a reused engine on internal networks only with no resolver option.
  - The runbook states the Docker Engine version the loopback resolver relies on.
  - `orphan-sweeper` was already a PB10 row.
- **F1 (upload journey):** the composed upload journey in the placement proofs is a standard-library emulation of the browser's requests, not a real browser. A real-browser upload under the shipped CSP is now L22 of FTF-R008-P2c-MA (PR #1376, merged 2026-12-16; tests/integration/test_internal_production.py with tests/integration/browser_upload.py, job internal-production-integration). Headless Chromium uploads from the deployed web origin to the upload origin with no CSP violation, and a PUT outside connect-src is blocked. That proof runs in the chart placement only; the compact placement's upload journey is still the emulation. The composed upload-to-prepare journey belongs to FTF-0801 (follow-up FTF-0801-R008, ledger L12949).
- **F2 (`data` is a shared surface):** the upload store is declared on `data`, the surface the API's own storage calls use. At application level, any process whose boundary declares it and that dials on `data` could reach the upload store. Only the network level restricts it to the API: in compose, only `factory-api` and the one-shot `upload-bucket` join the `upload` network besides the store itself; in the chart, only `factory-api` and the `upload-bucket` job have an egress NetworkPolicy to the upload store (helm/templates/networkpolicies.yaml:183-200). This is stated, not closed. Closing it at application level needs a surface of its own (follow-up FTF-H027-F12).

## 6. Not in FTF-H027

- `validate_and_preview_postgres_source` dials raw `psycopg.connect` (library-only): FTF-H012-F1.
- Local-stack manifest `preview` (the API at 127.0.0.1:8080, no caller): dropped in P3c-3b.
