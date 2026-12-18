# Security architecture (FTF-1803)

Status of this document: written against `main` at f897b2e4 (2026-12-01; round 2 of FTF-1803).
It describes what the code on `main` does, not what the Release 1 specification asks for. Every
control below names the file and symbol that implements it and the test that proves it. The test
`tests/documentation/test_ftf_1803.py` parses the control map at the end of this page and fails
when the page drifts from the code: a cited path or symbol that does not exist, a cited test that
does not exist, a control marked certified or provisional whose task is not, a "live" control
whose entry point no longer reaches it, a "library-only" control that an entry point does call,
or a required control area that is not addressed.

## 1. How to read the status of a control

| Status | Meaning |
|---|---|
| `certified` | Every listed task (or child slice) is CERTIFIED (L2) in `docs/spec-matrix.yaml` or in `docs/certifications/ledger.md`. |
| `provisional` | The code is merged and every listed task is at least PROVISIONAL; the independent L2 review has not certified it yet. |
| `merged-unreviewed` | The code is merged on `main`, but the tracker has no state for it yet. Treat it as unproven. |
| `not-built` | No implementation on `main`. The listed task is the one that would build it. |

The wiring of a control is a separate question (CLAUDE.md Law 7, designed is not wired):

| Wiring | Meaning |
|---|---|
| `live` | A running API route or the API app factory reaches the symbol (directly or through one module). |
| `operator-cli` | An operator command (`python -m ...`) reaches the symbol; no HTTP route does. |
| `ci-gate` | The control runs in CI on every pull request; it guards the repository, not the running product. |
| `library-only` | Built and tested, but no route, worker entry point or operator command calls it yet. It protects nothing in a running deployment until a later task wires it. |
| `none` | Nothing is built. |

Where a proof ran only on a CPU-only CI runner, in-process, on loopback sockets, on a local
`kind` cluster or without a real GPU or cloud node, the control says so in its `limits`.

## 2. Trust boundaries

| ID | Boundary | What crosses it | Controls |
|---|---|---|---|
| TB1 | Browser to API (`apps/web` to `apps/api`) | Session cookie, CSRF-relevant mutations, tenant ids in paths | C-AUTH-01, C-AUTH-02, C-AUTH-03, C-CSRF-01 |
| TB2 | API to Postgres | Tenant-scoped queries under the non-superuser app role | C-TEN-01, C-TEN-02, C-AUD-01 |
| TB3 | API and workers to object storage | Tenant object keys, uploads, artifacts | C-TEN-03, C-OUT-01 |
| TB4 | API and workers to the organization's LiteLLM gateway and model routes | Model calls, catalog sync, route identity | C-SEC-01, C-MOD-01, C-MOD-02, C-PROF-01, C-PROF-02, C-PROF-03 |
| TB5 | API and workers to anything outside the deployment (GitHub, Hugging Face, external providers) | Outbound HTTP | C-OUT-01, C-PROF-02, C-PROF-03, C-SRC-01 |
| TB6 | Workers to the GPU node or Kubernetes namespace that runs training | Device leases, job pods, network policy, termination records, job object storage, worker heartbeats, the actual-cost ledger and cost bindings | C-GPU-01, C-GPU-02, C-GPU-03, C-GPU-04, C-RST-01, C-PROV-01, C-STO-01, C-NET-01 |
| TB7 | Workers to Temporal (workflow history) and to logs and telemetry sinks | Workflow payloads, log lines, telemetry events | C-PRIV-01, C-LOG-01, C-TEL-01 |
| TB8 | API to Argilla (human review) | Reviewer identity, review records, responses | C-REV-01, C-REV-02 |
| TB9 | Repository and CI to a release | Source, dependencies, release evidence | C-SCAN-01, C-SCAN-02, C-SCAN-03, C-REL-01 |
| TB10 | The whole deployment to the outside world, for a private (zero-egress) project | Any byte of customer data | C-NET-01, C-EGR-01, C-EGR-02, C-PRIV-01 |

**The gateway to engine hop (part of TB4; FTF-1006-P3a).** When `serving register` adds a served
deployment to the organization's LiteLLM gateway, the gateway then calls that deployment's engine
over plain http at its RECORDED serving address (`http://<endpoint>/v1`); no other address is
ever registered, and an unspecified bind address such as `0.0.0.0` is refused. On that hop the
deployment's engine key and the prompts and answers travel unencrypted. This assumes the gateway
and the serving host share one private network segment and that the operator restricts ingress to
the serving address to the gateway (a network policy or firewall rule); the Factory does not
enforce that rule. What limits the damage when it does not hold: the engine key is minted for
that one deployment, so a key read off the wire opens only that deployment, and it is deleted from
OpenBao when the deployment ends. TLS from the gateway to the engine is not provided.

## 3. Threat model

Each threat names the controls that address it. A threat whose controls are all `library-only`
or `not-built` is open in a running deployment today; section 5 carries it as a residual risk.

| ID | Threat | Boundary | Controls |
|---|---|---|---|
| T01 | A member of organization A reads or writes organization B's rows | TB2 | C-TEN-01, C-TEN-02 |
| T02 | A caller guesses another tenant's resource id (IDOR) | TB1, TB2 | C-TEN-02, C-AUTH-02 |
| T03 | A caller acts with a role they do not hold, or with no session | TB1 | C-AUTH-01, C-AUTH-02, C-AUTH-03 |
| T04 | A third-party site makes the browser send a state-changing request (CSRF) | TB1 | C-CSRF-01 |
| T05 | A secret (API key, token) is stored in plain text, logged or written to audit | TB2, TB7 | C-SEC-01, C-LOG-01, C-AUD-01, C-SCAN-01 |
| T06 | A server-side request reaches cloud metadata, a private address or a rebound DNS name (SSRF) | TB5 | C-OUT-01 |
| T07 | A private project's data or prompts reach a managed or external model or judge | TB4, TB10 | C-PROF-01, C-PROF-02, C-PROF-03, C-EVAL-01 |
| T08 | A training or evaluation pod opens a connection outside the allowed set | TB6, TB10 | C-NET-01, C-PROV-01, C-EVAL-01 |
| T09 | Prompt or record content leaks into telemetry, logs or workflow history | TB7 | C-TEL-01, C-LOG-01, C-PRIV-01 |
| T10 | A zero-egress claim is made without evidence, or from stale or forged evidence | TB10 | C-EGR-01, C-EGR-02 |
| T11 | Two jobs, or two tenants, hold the same GPU at once | TB6 | C-GPU-01 |
| T12 | A job pod runs privileged, with cluster-admin or with a mounted service-account token | TB6 | C-PROV-01 |
| T13 | A revoked or unauthorized model, or a silently substituted route, serves a call | TB4 | C-MOD-01, C-MOD-02 |
| T14 | A revoked reviewer keeps writing reviews, or a review record is changed after the fact | TB8 | C-REV-01, C-REV-02 |
| T15 | An exported review set differs from what reviewers saw | TB8 | C-REV-03 |
| T16 | An analyzed repository runs code or escapes its root during acquisition | TB5 | C-SRC-01 |
| T17 | A vulnerable dependency, a secret in the repo, an unscanned container or an unsigned artifact ships | TB9 | C-SCAN-01, C-SCAN-02, C-SCAN-03, C-REL-01 |
| T18 | Injection (SQL, header, template) through user-controlled input | TB1, TB2 | C-TEN-01, C-INJ-01 |
| T19 | An internal component call (MLflow, Argilla, Temporal, Inspect) is made without the job's identity | TB4, TB8 | C-COMP-01 |
| T20 | A system restored from a backup relaunches paid jobs, leases or deployments from restored history, or reuses a dataset revoked after the backup | TB6, TB7 | C-RST-01 |

## 4. Control mapping (summary)

The authoritative map is the `security-controls` block in section 7; this table is a reading aid.

| Control | Status | Wiring | Implementation (file :: symbol) |
|---|---|---|---|
| C-TEN-01 Postgres FORCE row-level security and tenant GUC | certified | live | `apps/api/app/auth/tenant_isolation_query_guards.py` :: `execute_tenant_scoped` |
| C-TEN-02 Resource ownership (IDOR) guard | certified | live | `apps/api/app/auth/resource_authorization.py` :: `authorize_resource_ownership` |
| C-TEN-03 Tenant object-key policy | certified | operator-cli | `packages/storage/tenant_policy.py` :: `validate_object_key_belongs_to_tenant` |
| C-AUTH-01 OIDC login and session cookie | certified | live | `apps/api/app/auth/oidc_login.py` :: `build_oidc_login_router` |
| C-AUTH-02 RBAC on every `/api/v1` route | certified | live | `apps/api/app/auth/rbac_middleware.py` :: `require_role` |
| C-AUTH-03 Live session principal and membership | certified | live | `apps/api/app/auth/session_principal.py` :: `SessionPrincipalResolver` |
| C-AUTH-04 Own-role read for rendering (`my-role`) | merged-unreviewed | live | `apps/api/app/auth/my_role_routes.py` :: `build_my_role_router` |
| C-CSRF-01 CSRF origin and token check | certified | library-only | `apps/api/app/auth/csrf_protection.py` :: `require_csrf_protection` |
| C-SEC-01 Connection secret references resolved from OpenBao | certified | live | `packages/litellm_client/secret_manager_integration.py` :: `resolve_secret_ref` |
| C-LOG-01 Log redaction at ingress and sink | certified | live | `packages/security/log_redaction.py` :: `install_redaction` |
| C-AUD-01 Audit events with detail redaction | certified | live | `apps/api/app/auth/audit_event_writer.py` :: `write_audit_event` |
| C-OUT-01 Shared outbound URL and credential guard | certified | live | `packages/security/outbound_guard.py` :: `guarded_fetch` |
| C-PROF-01 Project security profile selection | certified | live | `apps/api/app/services/project_security_profile.py` :: `enforce_security_profile_selection` |
| C-PROF-02 Effect-level profile enforcement | certified | live (storage path, opt-in) | `packages/security/security_profile_enforcement.py` :: `enforce_effect` |
| C-PROF-03 External provider and judge denial | certified | operator-cli | `packages/security/external_provider_denial.py` :: `authorize_external_provider` |
| C-NET-01 Network-policy templates | certified | operator-cli | `packages/security/network_policy_templates.py` :: `render_network_policy_manifest` |
| C-TEL-01 Content-free telemetry | certified | operator-cli | `packages/security/content_free_telemetry.py` :: `emit_event` |
| C-EGR-01 Canary secrets and egress verification | certified | library-only | `packages/security/egress_capture_verification.py` :: `verify_egress` |
| C-EGR-02 Zero-egress qualification report | certified | operator-cli | `packages/security/zero_egress_qualification_report.py` :: `build_qualification_report` |
| C-PRIV-01 Declared private boundary and metadata-only workflow history | certified | live (storage path, opt-in) | `packages/security/privacy_boundary.py` :: `load_private_boundary` |
| C-EVAL-01 Inspect runtime network guard and model-request screen | certified | operator-cli | `workers/evaluation/adapters/inspect_adapter/runtime_bridge.py` :: `run_suite_through_runtime` |
| C-MOD-01 Authorized catalog and revocation | certified | live | `packages/litellm_client/access_guard.py` :: `require_model_access` |
| C-MOD-02 Route identity, fallback and cache provenance | certified | library-only | `packages/litellm_client/route_attestation.py` :: `attest_route` |
| C-GPU-01 Durable exclusive device lease | provisional | operator-cli | `apps/api/app/compute/device_lease_store.py` :: `acquire_device_lease` |
| C-GPU-02 Verified termination with a durable reconciliation record | provisional | operator-cli | `apps/api/app/compute/reconciliation_store.py` :: `update_record` |
| C-GPU-03 Signed worker heartbeat and reaping of stopped leases | provisional | operator-cli | `apps/api/app/compute/lease_heartbeat_store.py` :: `record_heartbeat` |
| C-GPU-04 Orphan-resource sweeper (signed, leased, in-scope cleanup only) | provisional | operator-cli | `workers/training/orphan_resource_sweeper.py` :: `sweep_once` |
| C-GPU-05 A training job runs only under its own lease, on its recorded inputs | merged-unreviewed | operator-cli | `workers/training/training_job.py` :: `run_compiled_job` |
| C-RST-01 A restored system is paused until its hold is released | merged-unreviewed | operator-cli | `workers/effect_gate.py` :: `refusal_code` |
| C-GPU-06 A training job is prepared only on its own approved dataset version, with no held-out data | merged-unreviewed | operator-cli | `workers/training/training_job_prepare.py` :: `prepare_job` |
| C-PROV-01 Provisioning security policies | certified | operator-cli | `workers/training/provisioning_security_policies.py` :: `admit_provisioning` |
| C-STO-01 Job object storage identity and private endpoint | provisional | operator-cli | `workers/training/provisioning_security_policies.py` :: `storage_pod_parts` |
| C-REV-01 Reviewer identity and revocation | certified | live | `apps/api/app/reviews/argilla_identity_store.py` :: `revoke_reviewer_identity` |
| C-REV-02 Review queue and response integrity | certified | live | `apps/api/app/reviews/review_queue_store.py` :: `submit_review_response` |
| C-REV-03 Immutable review export | not-built | none | (FTF-R006-P3, FTF-0520) |
| C-SRC-01 Untrusted source acquisition boundary | certified | library-only | `apps/api/app/target_connectors/source_boundary.py` :: `scan_local_repository_boundary` |
| C-COMP-01 Authenticated internal component bindings | certified | live | `apps/api/app/component_bindings/component_binding_routes.py` :: `build_component_binding_router` |
| C-SCAN-01 Secret scanning | certified | ci-gate | `tests/security/secret_scanning.py` :: `assert_scanned_set_matches_tracked_files` |
| C-SCAN-02 Dependency scanning | certified | ci-gate | `tests/security/dependency_scanning.py` :: `parse_uv_lock` |
| C-SCAN-03 Container scanning, SBOM, supply-chain signing | not-built | none | (FTF-1507, FTF-1508, FTF-1509) |
| C-REL-01 Trusted CI and exact-revision release evidence | certified | ci-gate | `scripts/release_evidence_gate.py` :: `run_release_evidence_gate` |
| C-INJ-01 Dedicated injection suite | not-built | none | (FTF-1502, FTF-R012) |

## 5. Residual risk register

Each risk says whether a test shows the risk is real (`tested`) or whether it follows from a
control being unbuilt or unwired (`by-construction`). Tested risks cite the test that pins the
current behavior.

| ID | Risk | Basis | Control | Owner task |
|---|---|---|---|---|
| R01 | CSRF: the CSRF check is built and tested but no `/api/v1` route uses it. The only mitigation in the running app is the `Secure`, `HttpOnly`, `SameSite=Lax` session cookie set by `build_oidc_login_router`, which stops cross-site POST from carrying the cookie on current browsers but is not a token check. | by-construction | C-CSRF-01 | FTF-1503 follow-up wiring |
| R02 | Effect-level profile enforcement is live only on the object-storage path through the private boundary (see R15). External provider and judge denial run only inside the zero-egress qualification command; the Inspect provider screen (reached only through the evaluation worker command, whose suites run model-less, so it screens nothing yet), the zero-egress judge policy and the split-leakage engine call `enforce_effect` but enforce no live effect; content-free telemetry is emitted only by the BYOC Kubernetes operator commands and the model-serving operator commands (FTF-1003-P3, not yet certified; no HTTP route emits through it), and the workflow payload policy has no live caller. A private project's model, judge, source and serving calls are protected today by the project profile selection (C-PROF-01) and the outbound guard (C-OUT-01), not by per-effect checks. | by-construction | C-PROF-02, C-PROF-03, C-TEL-01, C-PRIV-01 | FTF-H027-P4b, FTF-R012 |
| R03 | Network policy is proven on a local `kind` cluster with Calico in CI, not on the production cluster or CNI. A cluster whose CNI does not enforce NetworkPolicy (for example kindnet) is reported BLOCKED by the provisioning probe, not passed. Pinned by `tests/integration/test_ftf_0902_network_policy_enforcement.py` and `tests/integration/test_ftf_0805_provisioning_security.py`. | tested | C-NET-01, C-PROV-01 | FTF-0805, FTF-1812 |
| R04 | The zero-egress qualification report is evidence about the probes that ran, on the boundary, config and image they ran against. It is not a blanket no-leak guarantee: an unprobed path, a new image or a changed policy is not covered. Follow-up FTF-0909-F1 residuals: the evidence digest is a self-digest, so a writer with access to the evidence directory can rewrite evidence and digest together; a `qualified` verdict is unreachable today because five probes are hard-coded as not runnable (cloud node, GPU node, owner gateway key, Temporal history, the FTF-H027-P3 cluster tests). Pinned by `tests/tasks/test_ftf_0909.py`. | tested | C-EGR-01, C-EGR-02 | FTF-0909 |
| R05 | A lease now expires when its worker stops beating (FTF-0802) and is reaped only through FTF-0808 verified termination, but nothing schedules the reaper yet: until FTF-0809's sweep runs it every 60 s, an operator runs `reap-expired`, and a lease that never beat is reported, not reaped. FTF-0802-F1 closed what the L2 certifier recorded: a release is bound to the lease's holder and fencing epoch, the epoch comes only from the sequence (0058), and a local lease is released only after its trainer is killed and verified gone and the device's compute processes are empty on this host. The lease has never run on a real NVIDIA GPU (BLOCKED_EXTERNAL). Pinned by `tests/integration/test_ftf_0803_p2_device_leases.py` and `tests/integration/test_ftf_0802_heartbeat.py`. | tested | C-GPU-01, C-GPU-03 | FTF-0803, FTF-0809 |
| R06 | Provisioning security policies are not certified on main yet (round 2 merged in PR #1156; certification recorded by tracker PR #1160). | by-construction | C-PROV-01 | FTF-0805 |
| R07 | Review identity, queue integrity and the approved export are proven against a real Argilla server in CI and exposed through API routes (FTF-R006-P4 certified, P5a provisional); poison/PII revalidation at export time and the Argilla lifecycle record are still open (FTF-R006-P5b). | by-construction | C-REV-01, C-REV-02, C-REV-03 | FTF-R006-P3, FTF-0520 |
| R08 | No container image scan, SBOM or artifact signing exists, so a vulnerable base image or a swapped artifact is not detected before release. | by-construction | C-SCAN-03 | FTF-1507, FTF-1508, FTF-1509 |
| R09 | Tenant isolation is proven on API and database paths. On the live upload path, object keys are generated by the server and held in RLS-scoped session rows, and the merge-blocking `check_s3_identity` gate checks bucket identity; the read-side key validator runs only in the evaluation worker command (case artifacts, FTF-0614-P2), not on any HTTP read path, and there is no cache to test yet. The model-serving deployment record (FTF-1003-P2, not yet certified) is RLS-scoped and its operator commands refuse another tenant's deployment as missing. Pinned by `tests/security/tenant_isolation_suite.py`. | tested | C-TEN-01, C-TEN-03 | FTF-1501, FTF-H024 |
| R10 | The in-memory session revocation and refresh-token stores are per process; a multi-instance deployment does not share revocations. | by-construction | C-AUTH-01 | FTF-1812 |
| R11 | There is no dedicated injection suite. SQL tenant context uses a parameterized `set_config` call and SQLAlchemy bound parameters, but no test fuzzes routes for injection. | by-construction | C-INJ-01 | FTF-1502, FTF-R012 |
| R12 | Route attestation and catalog revocation are certified, but attestation is not on a live request path; a substituted route is detected only where a caller runs `attest_route`. | by-construction | C-MOD-02 | FTF-H024 |
| R13 | The untrusted-source boundary scan is certified but no route or worker entry point runs it, so a repository acquired today is not scanned by it. | by-construction | C-SRC-01 | FTF-04A08 follow-up wiring |
| R14 | The API's OIDC client secret and session-signing key come from plain environment variables, not from OpenBao (the `*_secret_ref` settings are validated but not resolved), so they sit in the deployment's environment and a process dump or misconfigured env export exposes them. | by-construction | C-SEC-01 | FTF-0202 follow-up wiring |
| R15 | The private boundary is opt-in: with `SOVRA_PRIVATE_BOUNDARY` unset, every routed transport takes its old path with no boundary, and a deployment that forgets the variable runs without it (the API logs "private boundary not enforced" at start and the zero-egress report keeps the `private_boundary_enforced` probe `not_run`). With it set the probe is still `not_run` until the deployment's own evidence is collected in the deployment (`python -m app.services.private_boundary_evidence --out DIR`, FTF-H027-P3c-2): 28 fixed checks bound to the boundary's id and digest, read `failed` when bound to another boundary or when the deployment's resolver answers for an undeclared public name, never `passed` on a gap. Routed when it is set: the platform storage client, the training object-store probe, the private S3 artifact resolver, base artifact loading and job preparation, AUTO-input verification, the OIDC token/refresh/JWKS calls, every LiteLLM gateway call (`gateway`), the LLM judge (`judge`), OpenBao secret reads (`secrets`), Argilla identity and review calls (`review`), the MLflow client (`registry`), the S3/MinIO dataset preview (`preview`), the REST/trace and Postgres dataset sources (`source`) and every platform database engine (`data`, pinned to the declared address). Since then: component-binding health checks (FTF-H027-P4c-B2, one surface per component kind; an unmapped kind is refused under an enforced boundary; plain http only to an endpoint the enforced boundary declares on that kind's surface, checked when the binding is written and again at every probe, FTF-H027-P4c-B3), the acquisition-stage GitHub, Hugging Face and base-model digest resolvers (FTF-H027-P4c-C and -F1: refused under a strict profile unless declared on `source`, and then read through the boundary) and the local-stack readiness and gateway preflight probes (FTF-H027-P3b, `connect_in_boundary` on `data`, `history` or `gateway`); browser-surface ingress (FTF-H027-P3c-1a): `browser` lists the origins a browser may call the API from, exactly `SOVRA_OIDC_ALLOWED_ORIGIN`, and an enforced API refuses to start unless that origin is declared there (the compact manifest declares the compose default origin; the chart and the private data plane only the operator's), and the production web build is scanned for any absolute URL other than its API base. The internal compact placement (infra/internal/compose.yaml) runs with the boundary enforced (FTF-H027-P3b): `factory-api`, `training-worker`, `evaluation-worker` and `orphan-sweeper` read the mounted manifest; a zero-egress deployment needs its identity provider and LiteLLM gateway inside the boundary, declared by the operator (the API refuses to start otherwise; no profile admits a public endpoint). Still not routed: the placement's two one-shot setup jobs (`factory-migrate`, `factory-buckets`, raw psycopg and boto3, covered at the network level only), the reused engines themselves (MLflow, Argilla, Temporal, OpenBao, the stores) and the serving controller's engine probe (FTF-1804-F1). Pinned by `tests/tasks/test_ftf_h027_p4a.py`, `tests/tasks/test_ftf_h027_p4b.py`, `tests/tasks/test_ftf_h027_p4c_gateway.py`, `tests/tasks/test_ftf_h027_p4c_b.py` (whose sweep guard fails on any new unrouted transport) and `tests/tasks/test_ftf_h027_p3b.py` (the placement's manifest and coverage). | tested | C-PRIV-01, C-PROF-02 | FTF-H027-P4c |
| R16 | The Inspect runtime network guard counts connected sockets by walking garbage-collector objects; on Python 3.11 a socket can be missed that way (found 2026-12-01). The fix, scanning OS descriptors, is open in PR #1159 and is not on main. | by-construction | C-EVAL-01 | FTF-R004-P3-F1 |
| R17 | The Inspect runtime guard is in-process (an audit hook and an allowlist): code in the same process can tamper with it, and OS-level network denial is deferred to section 77 / FTF-H020. The three git commands Inspect runs are allowed only with a pinned environment (`GIT_DIR=/dev/null`, no system or global config) after the round-1 GIT-ALLOWLIST-ESCAPE finding; any new allowlisted process needs the same review. Pinned by `tests/tasks/test_ftf_r004_p3.py`. | tested | C-EVAL-01 | FTF-H020 |
| R18 | A zero-egress deployment needs an identity provider inside its boundary. With the private boundary enforced, the API refuses to start (`IdentityProviderNotPermittedError`, "identity provider host is not permitted by the private boundary") unless the OIDC token and JWKS endpoints are declared on the boundary's `identity` surface (the boundary matches scheme, host and port exactly as written, so those URLs spell their port, e.g. `https://idp.example.internal:443/token`); a public provider (Okta, Entra ID) cannot be declared, and there is no bypass switch. Logins that still reach an undeclared provider fail closed with `identity_provider_outside_boundary`. Pinned by `tests/tasks/test_ftf_h027_p4c1.py`. | tested | C-AUTH-01, C-PRIV-01 | FTF-H027-P4c |
| R19 | With the private boundary enforced, the API also refuses to start when the configured secret backend (`SOVRA_OPENBAO_ADDR`) is not a declared `secrets` endpoint (`SecretBackendNotPermittedError`) or the platform database is not a declared `tcp` endpoint on `data` (`PlatformDatabaseNotPermittedError`); the training-worker bindings, the membership admin CLI and the upload sweeper refuse the same database the same way. Both messages name the surface and nothing else. A secret read refused at run time is `SecretBackendRefusedError`, never retried and never answered from an environment value or a cache. Pinned by `tests/tasks/test_ftf_h027_p4c_b.py`. | tested | C-SEC-01, C-PRIV-01 | FTF-H027-P4c |

## 6. What this document does not claim

- A private-cloud label, a `zero_egress` profile, or a passing canary result is not a blanket
  no-leak guarantee. Each covers only the destinations, encodings and paths that were probed.
- Nothing here has been proven on a real GPU or a real cloud node. GPU-dependent controls carry
  BLOCKED_EXTERNAL until the owner-provided GPU run (QUEUE.md "Owner actions — current").
- A `library-only` control protects nothing in a running deployment until a later task wires it.

## 7. Control map (machine-checked)

Field rules (enforced by the test): `implementation` and `tests` are repository paths that exist;
`implementation` entries are `path::symbol` where the symbol is a top-level definition in that
file; for `live` and `operator-cli` controls, each `entry` file uses (not only imports) the first
implementation symbol, or imports its way to a module that uses it; for `library-only` controls,
no API route module, app factory or `__main__` entry point reaches a use of the first
implementation symbol; `ci-gate` controls' tests are run by `.github/workflows/ci.yml`; the
section 4 table agrees with the block. Only the first implementation symbol's wiring is checked.

```yaml security-controls
controls:
  - id: C-TEN-01
    title: Postgres FORCE row-level security and transaction-local tenant GUC
    areas: [tenant_isolation_rls]
    status: certified
    tasks: [FTF-0102, FTF-0105, FTF-H003, FTF-1501]
    implementation:
      - apps/api/app/auth/tenant_isolation_query_guards.py::execute_tenant_scoped
      - apps/api/app/auth/tenant_isolation_query_guards.py::install_tenant_pool_reset_guard
      - apps/api/app/db/tenant_context.py::tenant_scoped_session_for
      - apps/api/alembic/versions/0001_org_workspace_schema.py::upgrade
      - scripts/data_exposure_check.py::check_postgres_rls
      - scripts/data_exposure_check.py::check_s3_identity
    tests:
      - tests/tasks/test_ftf_0102.py
      - tests/tasks/test_ftf_0105.py
      - tests/security/tenant_isolation_suite.py
      - tests/integration/test_ftf_h003_cross_layer_isolation.py
    wiring: live
    entry: [apps/api/app/projects/project_routes.py]
    proof: Real Postgres in CI under a non-superuser app role (assert_not_superuser_role); cross-tenant reads and writes denied; data_exposure_check is merge-blocking for every Alembic table.
    limits: API and database paths, plus the model-serving deployment record (FTF-1003-P2, not yet certified; RLS-scoped `serving_deployments`, cross-tenant serving commands refused as missing in tests/integration/test_ftf_1003_p2_serving.py); no cache exists to test.
  - id: C-TEN-02
    title: Resource ownership (IDOR) guard
    areas: [idor, tenant_isolation_rls]
    status: certified
    tasks: [FTF-H003, FTF-0106, FTF-1504-F1]
    implementation:
      - apps/api/app/auth/resource_authorization.py::authorize_resource_ownership
    tests:
      - tests/tasks/test_ftf_h003.py
      - tests/tasks/test_ftf_0106.py
      - tests/tasks/test_ftf_1504_f1.py
    wiring: live
    entry: [apps/api/app/projects/project_routes.py]
    proof: Missing and foreign rows are denied identically, so ids cannot be enumerated.
    limits: The full IDOR suite FTF-1504 is not certified; only its F1 slice is.
  - id: C-TEN-03
    title: Tenant-scoped object-storage keys
    areas: [tenant_isolation_rls]
    status: certified
    tasks: [FTF-H003]
    implementation:
      - packages/storage/tenant_policy.py::validate_object_key_belongs_to_tenant
      - packages/storage/tenant_policy.py::build_tenant_scoped_object_key
    tests:
      - tests/tasks/test_ftf_h003.py
    wiring: operator-cli
    entry: [workers/evaluation/__main__.py]
    proof: Unit and fault-injection tests of key construction and validation. The evaluation worker command (FTF-0614-P2) builds every case-artifact key with build_tenant_scoped_object_key and validates the read-back key against the run's organization before any storage call (read_case_artifact).
    limits: Only the evaluation worker command reads an object by a stored key and validates it; no HTTP route does yet.
  - id: C-AUTH-01
    title: OIDC login (PKCE, nonce) and signed session cookie
    areas: [rbac]
    status: certified
    tasks: [FTF-0101]
    implementation:
      - apps/api/app/auth/oidc_login.py::build_oidc_login_router
      - apps/api/app/auth/oidc_login.py::validate_id_token
    tests:
      - tests/tasks/test_ftf_0101.py
    wiring: live
    entry: [apps/api/app/main.py]
    proof: Cookie is Secure, HttpOnly, SameSite=Lax with a short TTL; ID token issuer, audience, nonce and signature are validated.
    limits: Session revocation and refresh-token stores are per process.
  - id: C-AUTH-02
    title: RBAC on every /api/v1 route
    areas: [rbac]
    status: certified
    tasks: [FTF-0103, FTF-0106]
    implementation:
      - apps/api/app/auth/rbac_middleware.py::require_role
    tests:
      - tests/tasks/test_ftf_0103.py
      - tests/tasks/test_ftf_0106.py
    wiring: live
    entry: [apps/api/app/projects/project_routes.py]
    proof: Two-tenant role matrix; organization id in the path must match the principal's membership.
    limits: The full RBAC suite FTF-1502 is not built.
  - id: C-AUTH-03
    title: Live session principal and membership persistence
    areas: [rbac]
    status: certified
    tasks: [FTF-0103A]
    implementation:
      - apps/api/app/auth/session_principal.py::SessionPrincipalResolver
    tests:
      - tests/tasks/test_ftf_0103a.py
      - tests/integration/test_ftf_0103a_live_auth_path.py
    wiring: live
    entry: [apps/api/app/main.py]
    proof: Every /api/v1 route resolves the principal from the real session and membership table; resolver failure denies.
    limits: None beyond C-AUTH-01.
  - id: C-AUTH-04
    title: Own-role read for rendering (my-role)
    areas: [rbac]
    status: merged-unreviewed
    tasks: [FTF-0520]
    implementation:
      - apps/api/app/auth/my_role_routes.py::build_my_role_router
    tests:
      - tests/tasks/test_ftf_0520_p2a.py
      - tests/integration/test_ftf_0520_p2a_my_role.py
    wiring: live
    entry: [apps/api/app/main.py]
    proof: GET .../projects/{project_id}/my-role returns only the session principal's own role from the same membership lookup every role guard uses; no membership, a foreign organization and a missing or foreign project are the same 404.
    limits: It decides what a screen renders and authorizes nothing; every effect route keeps its own require_role check (C-AUTH-02).
  - id: C-CSRF-01
    title: CSRF origin and server-issued token check
    areas: [csrf]
    status: certified
    tasks: [FTF-1503]
    implementation:
      - apps/api/app/auth/csrf_protection.py::require_csrf_protection
    tests:
      - tests/tasks/test_ftf_1503.py
      - tests/security/csrf_suite.py
    wiring: library-only
    proof: The dependency is proven on a demonstration app in tests/security/csrf_suite.py.
    limits: Not attached to any live route; see R01.
  - id: C-SEC-01
    title: Connection secret references resolved from OpenBao at use (LiteLLM, GitHub, S3, judge credentials)
    areas: [secret_handling]
    status: certified
    tasks: [FTF-0202]
    implementation:
      - packages/litellm_client/secret_manager_integration.py::resolve_secret_ref
      - packages/litellm_client/secret_manager_integration.py::parse_secret_ref
    tests:
      - tests/tasks/test_ftf_0202.py
      - tests/integration/test_ftf_0202_secret_manager.py
    wiring: live
    entry: [apps/api/app/litellm/connection_routes.py]
    proof: Store, resolve and rotate against a real OpenBao server built from source in CI; connection validation resolves the ref at call time.
    limits: The API's own bootstrap secrets are NOT resolved through OpenBao - create_app in apps/api/app/main.py reads the OIDC client secret and the session-signing key as plain environment values (SOVRA_OIDC_CLIENT_SECRET_VALUE, SOVRA_SESSION_SIGNING_KEY_VALUE); see R14. Single OpenBao backend; no HSM or cloud KMS path.
  - id: C-LOG-01
    title: Log redaction at ingress and sink
    areas: [secret_handling, secret_leakage]
    status: certified
    tasks: [FTF-0904]
    implementation:
      - packages/security/log_redaction.py::install_redaction
      - packages/security/log_redaction.py::redact_text
    tests:
      - tests/tasks/test_ftf_0904.py
      - tests/tasks/test_ftf_0904_w1.py
    wiring: live
    entry: [apps/api/app/main.py]
    proof: Real uvicorn factory over a socket never prints secret query parameters; redactor failure logs a constant marker.
    limits: Covers the API process only; no worker process installs redaction today.
  - id: C-AUD-01
    title: Audit events with detail redaction
    areas: [secret_handling]
    status: certified
    tasks: [FTF-0104]
    implementation:
      - apps/api/app/auth/audit_event_writer.py::write_audit_event
      - apps/api/app/auth/audit_event_writer.py::redact_details
    tests:
      - tests/tasks/test_ftf_0104.py
      - tests/integration/test_audit_event_writer.py
    wiring: live
    entry: [apps/api/app/projects/project_routes.py]
    proof: Real Postgres audit table; secret-shaped detail keys are redacted before write.
    limits: None recorded.
  - id: C-OUT-01
    title: Shared outbound URL and credential guard (SSRF)
    areas: [network_egress_policy]
    status: certified
    tasks: [FTF-H006]
    implementation:
      - packages/security/outbound_guard.py::guarded_fetch
      - packages/security/url_policy.py::validate_resolved_address
    tests:
      - tests/tasks/test_ftf_h006.py
    wiring: live
    entry: [apps/api/app/target_connectors/github_branch_ref_routes.py]
    proof: Real loopback servers; metadata, private and rebound addresses refused after resolution.
    limits: An application-level guard; it does not stop a process that opens a raw socket (that is C-NET-01's job).
  - id: C-PROF-01
    title: Project security profile selection (no relaxation below the organization floor)
    areas: [private_data_path]
    status: certified
    tasks: [FTF-0402]
    implementation:
      - apps/api/app/services/project_security_profile.py::enforce_security_profile_selection
    tests:
      - tests/tasks/test_ftf_0402.py
    wiring: live
    entry: [apps/api/app/projects/project_routes.py]
    proof: A project cannot select a weaker profile than its organization.
    limits: Selecting a profile does not by itself block an effect; see C-PROF-02.
  - id: C-PROF-02
    title: Effect-level security profile enforcement on eight surfaces
    areas: [private_data_path, network_egress_policy]
    status: certified
    tasks: [FTF-0901]
    implementation:
      - packages/security/security_profile_enforcement.py::enforce_effect
    tests:
      - tests/tasks/test_ftf_0901.py
    wiring: live
    entry: [apps/api/app/datasets/direct_object_storage_upload_routes.py, apps/api/app/datasets/dataset_mapping_routes.py]
    proof: Profile by surface by destination matrix; no private-to-managed switch. Live on the data surface through the private boundary's admission (FTF-H027-P4a, PR #1153) for every request of the platform storage client (S3Client); the S3 source preview and the private S3 artifact resolver use guarded_fetch instead; also run by the zero-egress qualification command's provider-denial probes.
    limits: Live only for object-storage requests, and only when SOVRA_PRIVATE_BOUNDARY is set (unset, the storage client takes the old path with no boundary); the P4a wiring is merged but not yet independently reviewed. Library-level callers with no live entry point - workers/evaluation/adapters/inspect_adapter/provider_boundary.py, workers/evaluation/zero_egress_judge_policy.py and the split-leakage engine inside propose_split_manifest (no caller); see R02 and R15.
  - id: C-PROF-03
    title: External provider and external judge denial
    areas: [private_data_path, zero_egress_qualification]
    status: certified
    tasks: [FTF-0907, FTF-0908, FTF-0617]
    implementation:
      - packages/security/external_provider_denial.py::authorize_external_provider
      - packages/security/external_judge_denial.py::guarded_judge_call
    tests:
      - tests/tasks/test_ftf_0907.py
      - tests/tasks/test_ftf_0908.py
      - tests/tasks/test_ftf_0617.py
    wiring: operator-cli
    entry: [apps/api/app/services/zero_egress_qualification.py]
    proof: A label never approves; forged admissions refused; zero network in tests. The zero-egress qualification command runs them as denial probes.
    limits: Reached only by that qualification command; no product route or worker calls them before a real provider or judge call; see R02.
  - id: C-NET-01
    title: Network-policy templates (default-deny egress, metadata blocked, IPv6 handled)
    areas: [network_egress_policy]
    status: certified
    tasks: [FTF-0902]
    implementation:
      - packages/security/network_policy_templates.py::render_network_policy_manifest
      - packages/security/network_policy_templates.py::validate_network_policy_template
    tests:
      - tests/tasks/test_ftf_0902.py
      - tests/integration/test_ftf_0902_network_policy_enforcement.py
    wiring: operator-cli
    entry: [workers/deploy/__main__.py]
    proof: Rendered policy enforced on a real kind cluster with Calico in CI; denial probes refused.
    limits: Local kind cluster only, no production cluster or cloud CNI; see R03. The BYOC serving controller (FTF-1003-P4, not yet certified) renders its pods' deny-all isolation with this template and adds one declared-client ingress allowance, both re-checked as the API server returns them.
  - id: C-TEL-01
    title: Content-free telemetry
    areas: [prompt_telemetry_leakage]
    status: certified
    tasks: [FTF-0903]
    implementation:
      - packages/security/content_free_telemetry.py::emit_event
    tests:
      - tests/tasks/test_ftf_0903.py
    wiring: operator-cli
    entry: [workers/training/__main__.py]
    proof: Bounded schemas refuse snippets, tracebacks and prompt text.
    limits: Emitted by the private boundary module, by the BYOC Kubernetes provider commands (`python -m workers.training byoc-kubernetes ...`, FTF-0804-P3b) by the verified-termination commands (the closed `reconciliation_alert` kind, FTF-0808-P2) and by the orphan sweeper (the closed `sweeper_alert` kind, FTF-0809) and by the model-serving commands (`python -m workers.deploy serving ...`, one span and one log per operation and lifecycle transition, FTF-1003-P3, not yet certified); no HTTP route emits through it; see R02.
  - id: C-EGR-01
    title: Canary secrets and egress capture verification
    areas: [zero_egress_qualification, zero_egress_canary, secret_leakage]
    status: certified
    tasks: [FTF-0905, FTF-0906]
    implementation:
      - packages/security/canary_secret_generator.py::generate_canary
      - packages/security/egress_capture_verification.py::verify_egress
      - packages/security/egress_capture_verification.py::scan_store_for_canaries
    tests:
      - tests/tasks/test_ftf_0905.py
      - tests/tasks/test_ftf_0906.py
      - tests/integration/test_ftf_0906_egress_verification.py
    wiring: library-only
    proof: Real loopback sockets, TLS relay, denied sinks and a real log leak; an encrypted capture alone is incomplete, never passed.
    limits: Loopback and CI runner only; a canary result covers the encodings and stores scanned, nothing more.
  - id: C-EGR-02
    title: Zero-egress qualification report built only from digested probe evidence
    areas: [zero_egress_qualification]
    status: certified
    tasks: [FTF-0909]
    implementation:
      - packages/security/zero_egress_qualification_report.py::build_qualification_report
      - packages/security/zero_egress_qualification_report.py::validate_report
    tests:
      - tests/tasks/test_ftf_0909.py
      - tests/integration/test_ftf_0909_zero_egress_report.py
    wiring: operator-cli
    entry: [apps/api/app/services/zero_egress_qualification.py]
    proof: Missing, failed, stale, unreadable, duplicate or not-run probes never qualify; round 2 (PR #1148) pins the required checks and raw evidence per probe; wording with absolute claims is refused.
    limits: Probes run on the CI kind cluster, not a production node; the evidence digest is a self-digest; a qualified verdict is unreachable today because five probes are not runnable; see R04.
  - id: C-PRIV-01
    title: Declared private boundary and metadata-only Temporal workflow history
    areas: [private_data_path, prompt_telemetry_leakage]
    status: certified
    tasks: [FTF-H027-P1, FTF-H027-P2]
    implementation:
      - packages/security/privacy_boundary.py::load_private_boundary
      - packages/security/workflow_payload_policy.py::encode_workflow_payload
      - packages/security/temporal_history_policy.py::audit_history
    tests:
      - tests/tasks/test_ftf_h027.py
      - tests/tasks/test_ftf_h027_p2.py
      - tests/integration/test_ftf_h027_private_data_path.py
      - tests/integration/test_ftf_h027_p2_temporal_history.py
      - tests/tasks/test_ftf_h027_p4a.py
      - tests/integration/test_ftf_h027_p4a_storage_boundary.py
    wiring: live
    entry: [apps/api/app/datasets/direct_object_storage_upload_routes.py, apps/api/app/datasets/dataset_mapping_routes.py]
    proof: Closed manifest, destination kind from the boundary never the caller, real loopback sockets including IPv6; no canary in any encoding in a real Temporal 1.24.2 history. Since FTF-H027-P4a (PR #1153) the object-storage client streams every request through open_boundary_stream (real SeaweedFS step tests/integration/test_ftf_h027_p4a_storage_boundary.py).
    limits: The parent FTF-H027 is not certified and the P4a wiring is not yet independently reviewed. Only object storage goes through the boundary, and only when SOVRA_PRIVATE_BOUNDARY is set; LiteLLM, GitHub, Hugging Face and other outbound calls are not routed through it (FTF-H027-P4b). The workflow payload and history policies have no live caller; see R15.
  - id: C-EVAL-01
    title: Inspect runtime network guard and outbound model-request screen
    areas: [network_egress_policy, private_data_path]
    status: certified
    tasks: [FTF-R004-P3]
    implementation:
      - workers/evaluation/adapters/inspect_adapter/runtime_bridge.py::run_suite_through_runtime
      - workers/evaluation/adapters/inspect_adapter/provider_boundary.py::screen_outbound_model_request
    tests:
      - tests/tasks/test_ftf_r004_p3.py
      - tests/integration/test_inspect_target_bridge.py
      - tests/tasks/test_ftf_0614_p3.py
    wiring: operator-cli
    entry: [workers/evaluation/__main__.py]
    proof: An audit hook refuses any connection, send or unallowlisted process during a suite run (outbound_call_blocked, network_attempts counted); all three GIT-ALLOWLIST-ESCAPE routes refused against an outside listener; the provider screen applies FTF-0901 before any model request. The evaluation worker command `python -m workers.evaluation run-development-suite` (FTF-0614-P2) runs every suite through it, with no open database connection (NullPool) and the runtime limits of the job runner. FTF-0614-P3 (PROVISIONAL) adds the model route. With `--model-route` the organization's LiteLLM connection is resolved BEFORE the guard is armed to one host, port and validated address plus its key (no key -> `blocked_external`, exit 3, nothing run); the guard then admits exactly one lookup of that host and one connection to that address and port, only while a hook-screened request (`BridgeHook.model_request`) is in flight, through the runner's transport on the `gateway` boundary surface (#1182 `gateway_fetch`). A second lookup, another name, a lookup or connection with no request in flight, another port, a changed DNS answer, a second connection and a nested request are each refused (loopback stand-in proof in tests/tasks/test_ftf_0614_p3.py).
    limits: Suites run only from the evaluation worker command; the registered reference adapter calls no model, so a run with a route is refused `bridge_hook_unbindable` until a model-driven adapter exists (FTF-1702..1715); the real-gateway proof (tests/integration/test_ftf_0614_p3_gateway.py) is BLOCKED_EXTERNAL without a gateway key and is not a CI step; a gateway whose DNS answer rotates between resolution and the request is refused (fails closed); inside a screened request only a TCP stream socket may be created; code in the same process can still tamper with the hook (its route, transport or in-flight marker) the same way it can with the guard itself; no HTTP route starts a run; in-process guard only (OS-level denial deferred to FTF-H020); see R17.
  - id: C-MOD-01
    title: Authorized LiteLLM catalog and revocation
    areas: [private_data_path]
    status: certified
    tasks: [FTF-H004, FTF-0208]
    implementation:
      - packages/litellm_client/access_guard.py::require_model_access
    tests:
      - tests/tasks/test_ftf_h004.py
      - tests/integration/test_ftf_h004_access_guard.py
    wiring: live
    entry: [apps/api/app/litellm/model_catalog_routes.py]
    proof: Ownership, connection revocation and catalog checks before any model access.
    limits: Catalog sync scheduler has no live caller (see the LiteLLM outage runbook).
  - id: C-MOD-02
    title: Route identity, fallback and cache provenance
    areas: [private_data_path]
    status: certified
    tasks: [FTF-H005]
    implementation:
      - packages/litellm_client/route_attestation.py::attest_route
    tests:
      - tests/tasks/test_ftf_h005_route_attestation.py
      - tests/tasks/test_ftf_h005_route_snapshot.py
    wiring: library-only
    proof: Identity is verified only with a real fingerprint and resolved model; every request bypasses cache.
    limits: Not on a live request path; see R12.
  - id: C-GPU-01
    title: Durable exclusive device lease with fencing epoch
    areas: [device_leases]
    status: provisional
    tasks: [FTF-0803, FTF-0803-P2, FTF-0802]
    implementation:
      - apps/api/app/compute/device_lease_store.py::acquire_device_lease
      - apps/api/app/compute/device_lease_store.py::release_device_lease
      - apps/api/alembic/versions/0044_compute_device_leases.py::upgrade
      - apps/api/alembic/versions/0058_lease_fencing_and_trainers.py::upgrade
    tests:
      - tests/tasks/test_ftf_0803_p2.py
      - tests/integration/test_ftf_0803_p2_device_leases.py
      - tests/integration/test_ftf_0802_f1_real.py
    wiring: operator-cli
    entry: [workers/training/__main__.py]
    proof: Partial unique indexes make one active lease per device and per holder; the fencing epoch comes only from one sequence (0058 a BEFORE INSERT trigger sets it and the application role has no INSERT on the column, proven with raw SQL as that role); a release matches only the lease's own holder and fencing epoch (`lease_holder_mismatch` / `stale_epoch` otherwise, the row unchanged); real Postgres in CI with row-level security.
    limits: No real NVIDIA GPU (BLOCKED_EXTERNAL); expiry and reaping are C-GPU-03, not scheduled yet (FTF-0809); see R05.
  - id: C-GPU-02
    title: Verified termination with a durable reconciliation record
    areas: [tenant_isolation_rls]
    status: provisional
    tasks: [FTF-0808]
    implementation:
      - apps/api/app/compute/reconciliation_store.py::insert_record
      - apps/api/app/compute/reconciliation_store.py::update_record
      - apps/api/alembic/versions/0052_compute_reconciliations.py::upgrade
      - workers/training/reconciliation_binding.py::SqlReconciliationStore
      - workers/training/verified_termination.py::terminate_and_verify
    tests:
      - tests/tasks/test_ftf_0808.py
      - tests/tasks/test_ftf_0808_p2.py
      - tests/integration/test_ftf_0808_p2_reconciliation.py
      - tests/tasks/test_ftf_0808_f2.py
      - tests/integration/test_ftf_0808_f2_records.py
    wiring: operator-cli
    entry: [workers/training/__main__.py]
    proof: A TERMINATING record is written before any provider call; CLEARED needs a verified terminate and an absent read-back; a LOCAL terminate is verified on the host itself (FTF-0802-F1) -- every trainer group recorded for the lease is killed and verified gone by (host, boot, pgid, leader pid + start ticks), a lease with no recorded trainer must be past its expiry plus the grace, this host's nvidia-smi must list the device and show no compute process on it, and only then is the lease released at the request's holder and fencing epoch; anything unverifiable is BLOCKED and stays RECONCILIATION_REQUIRED with the charge open; writes are fenced by generation; row-level security, column grants without DELETE and a trigger that keeps CLEARED final run on real Postgres in CI; a Job a finalizer keeps alive ends RECONCILIATION_REQUIRED with one content-free alert on a real kind cluster; a BYOC provision whose own cleanup of the Job it created cannot be verified (the read-back unreadable, the template drifted, the lease released during the create) leaves the lease's record RECONCILIATION_REQUIRED with the charge open and one alert, through the same store and in the lease's own scope, or says record_unwritten with an alert; a CLEARED record is never rewritten (the trigger refuses it), so that charge goes under one distinct key org/<Job name>/<lease>, reused while open and never followed by a third key, which the sweeper works to CLEARED under its per-attempt authority guard (FTF-0808-F2; real Postgres as sovra_app and a finalizer-held Job on kind in CI).
    limits: The local path ran on a simulated GPU inventory only (owner rule 2026-12-02; real-GPU command in docs/certifications/gpu-owed.md); the Temporal activity registration is FTF-0801; the job lease of a BYOC Job removed outside the provider is released by the scope-checked read-back only when a termination runs for it (C-GPU-03's reap-expired, or terminate-verified) in the lease's own cluster and namespace; see R05.
  - id: C-GPU-03
    title: Signed worker heartbeat and reaping of stopped leases
    areas: [tenant_isolation_rls]
    status: provisional
    tasks: [FTF-0802]
    implementation:
      - apps/api/app/compute/lease_heartbeat_store.py::record_heartbeat
      - apps/api/app/compute/lease_heartbeat_store.py::claim_reap
      - packages/component_contracts/lease_heartbeat.py::verify_heartbeat
      - workers/training/worker_heartbeat.py::reap_expired
      - apps/api/alembic/versions/0056_compute_lease_heartbeats.py::upgrade
      - apps/api/alembic/versions/0058_lease_fencing_and_trainers.py::upgrade
      - apps/api/app/compute/lease_trainer_store.py::record_trainer
      - workers/training/process_identity.py::kill_group_and_verify
      - workers/training/local_nvidia_provider.py::LocalNvidiaProvider
    tests:
      - tests/tasks/test_ftf_0802.py
      - tests/tasks/test_ftf_0802_f1.py
      - tests/integration/test_ftf_0802_heartbeat.py
      - tests/integration/test_ftf_0802_f1_real.py
      - tests/integration/test_ftf_0802_byoc_heartbeat.py
    wiring: operator-cli
    entry: [workers/training/__main__.py]
    proof: A beat is an HMAC-signed message under a per-lease key derived from the job identity key and is accepted only for an active lease of the caller's organization at its stored holder and fencing epoch, from the worker that started beating it, with a higher sequence; the database's guard trigger enforces the same and computes the expiry itself; a beat and a reap claim serialize on one row, and a late beat cannot revive an expired lease; the worker's own deadline is one interval BEFORE the server's expiry and the reaper claims only one interval AFTER it (0058 trigger and store queries); each lease has one first-beat window fixed at acquire (`compute_device_leases.first_beat_seconds`, no UPDATE grant, frozen by the one-way trigger, 1800 for older rows) by which both its first beat and a never-beaten claim are judged, so a sweeper configured shorter cannot claim a starting lease; and the supervisor checks the deadline on its own clock with each beat in a thread joined only up to it (a hung database cannot hold a trainer past it; connect and statement timeouts bound it too); every trainer runs under a parent-death guard and starts only after its group identity is recorded for the lease (`compute_lease_trainers`, insert-only, ENABLE + FORCE row-level security), so it dies with its supervisor and is otherwise found, killed and verified gone by the local termination before the lease is released (by all four callers -- reap-expired, terminate-verified, reconcile and the never-beaten sweep, the last proven with a real trainer process and a stray process holding the device); row-level security, column grants without DELETE and the race run on real Postgres in CI, and the certifier's repro (worker SIGKILLed, trainer orphaned) is pinned end to end; reaping goes only through verified termination, also on a real kind cluster.
    limits: The supervisor's wait loop beats and stops a trainer whose lease is lost, but no dispatcher yet runs a job under a lease (FTF-0801; it must pass the acquire time as `granted_at`); a guard leader SIGKILLed together with its worker leaves the trainer to the reap's kill-and-verify (the recorded identity), not to the parent-death signal; the 60 s sweep and leases that never beat are FTF-0809; the BYOC beat proves the submitting worker is alive and sees its own Job (the pod cannot beat), so a healthy Job whose worker died is reaped by design; local leases on a simulated GPU inventory only (docs/certifications/gpu-owed.md); see R05.
  - id: C-GPU-04
    title: Orphan-resource sweeper (signed, leased, in-scope cleanup only)
    areas: [tenant_isolation_rls]
    status: provisional
    tasks: [FTF-0809]
    implementation:
      - workers/training/orphan_resource_sweeper.py::sweep_once
      - workers/training/orphan_resource_sweeper.py::sweep_clusters
      - workers/training/byoc_kubernetes_provider.py::BYOCKubernetesProvider
      - apps/api/app/compute/device_lease_store.py::list_active_job_leases
      - apps/api/app/compute/reconciliation_store.py::list_open_records
      - apps/api/app/compute/unbeaten_claim_store.py::claim_unbeaten
      - apps/api/alembic/versions/0057_unbeaten_lease_claims.py::upgrade
      - workers/training/orphan_resource_sweeper.py::sweep_local
      - workers/training/orphan_resource_sweeper.py::liveness_healthy
      - apps/api/app/compute/device_lease_store.py::list_active_device_leases
    tests:
      - tests/tasks/test_ftf_0809.py
      - tests/integration/test_ftf_0809_sweeper.py
      - tests/integration/test_ftf_0809_p2_unbeaten.py
      - tests/tasks/test_ftf_0808_f2.py
      - tests/tasks/test_ftf_0809_p3.py
      - tests/integration/test_ftf_0809_p3_sweeper_service.py
    wiring: operator-cli
    entry: [workers/training/__main__.py]
    proof: >-
      A Job is cleaned only when its FTF-0804 signed identity verifies, the lease record it names is the Job's newest lease, that lease's 0054 scope digest equals the live cluster scope and the lease is released; cleanup goes through FTF-0808's verified path; another organization's Job, an unsigned or foreign-key lookalike with the Factory name prefix, another scope's or an unscoped lease are never touched; an active lease with no Job is released only after two consecutive passes and a 10-minute grace; lost credentials (a rejected credential, revoked RBAC, a failed kubeconfig exec plugin or token refresh), an unreadable cluster or store and an oversized inventory are BLOCKED with a closed sweeper_alert event; a cluster's labels and kube-system UID are customer-controlled data, not an authenticator, so a scope is visited only when the deployment bound its organization to that kube context (`--bind` or SOVRA_SWEEP_BINDINGS): an unbound context is BLOCKED (context_not_bound) and a namespace naming an organization not bound to its context is alerted (scope_org_not_bound) and never reaches that organization's stores (P2a, the certifier's hostile-cluster attack, proven RED without the check); an unsigned Job carrying an active lease's label keeps that lease from release and alerts (unsigned_job_claims_lease); a released lease is final for its Job: provision never re-adopts a Job whose newest lease is released (lease_not_active), so a sweep's verified delete cannot race a re-adoption (FTF-0808-F1 certification, ruling (i)), and a Job all of whose leases are released (a re-adoption that lost to a release gives its new lease back) is an orphan for the next pass; the two-pass memory is kept per (organization, scope digest), so another organization's same-digest scope cannot reset it; the lease_scope_unknown scan runs for every organization whose bound contexts were all read, even when another context is blocked or unbound (the pass stays BLOCKED, exit 3, with that context's alert; FTF-0808-F2); a listed orphan whose own record replays CLEARED while provision's distinct-key record of the Job is open is cleared under that key, otherwise it stays cleared_but_present, alerted and never deleted; on a real kind cluster and Postgres in CI. Deployed (FTF-0809-P3): in the internal compact placement the `orphan-sweeper` service runs the local sweep every SOVRA_SWEEP_EVERY_SECONDS (default 60) for SOVRA_SWEEP_ORGANIZATIONS as sovra_app only (one secret, the `data` network, no device, no host namespace, no published port); with nobody invoking a CLI a never-beaten lease is released and its record CLEARED within two intervals (compose proof in CI); each pass writes its time and status to a tmpfs liveness file the healthcheck reads (unhealthy when the last pass is BLOCKED, left an orphan unresolved (ATTENTION, FTF-0809-P3-F1) or is older than three intervals; no organization configured = unhealthy, fail closed; the health check prints one content-free reason, `attention`, `blocked`, `stale` or `unreadable`, so unresolved work is told apart from a sweeper that cannot work, and an `unattributed_gpu_process` alert alone, information about another process, leaves it healthy; each pass line carries `health` and `needs_attention`); a pass that overruns five intervals writes one content-free `pass_overrun` sweeper_alert to stderr and exits 3 (leaving no partial liveness file), so the overrun is visible beyond the health check and the restart policy applies (FTF-0809-P3-F1); every local pass re-drives this organization's open local_nvidia records (TERMINATING, RECONCILIATION_REQUIRED) through terminate_and_verify under the lease's own holder and fencing epoch, so a pass, service or CLI killed after the intent write or after the release, before CLEARED, is cleared by the next pass (`record_cleared`), and a record that cannot be cleared is alerted and the pass needs attention: one with no holder to bind the terminate to (its lease row gone, unreadable, or another organization's, which the tenant-scoped store reports as absent) is never terminated or cleared and is alerted `orphan_termination_refused` every pass, and a re-drive writes only CLEARED, so an attempt that cannot verify leaves the earlier record's request id, code and attempt count as they were; another organization's record is neither seen nor touched (as sovra_app on Postgres, P3-F1); the sweeper's GPU check and FTF-0802-F1's free-device check share one compute-process query (`--query-compute-apps=gpu_uuid,pid`) and one parser that returns device UUIDs only, so no pid reaches an alert, a log line, the liveness file or telemetry; live (P3-F1, the GPU simulated in the test harness only: the shipped service is started with `docker compose run` and a scripted nvidia-smi from tests/ is added by `-v` and `-e` on that command line, no compose file is added, owner rule 2026-12-02): a free device's never-beaten lease is released and CLEARED with nobody invoking a CLI, a busy device's lease is held RECONCILIATION_REQUIRED with an alert, and both kill points are re-driven to CLEARED; each pass compares the host's GPU compute processes (device UUIDs only, never a pid or command line) with the active local leases of the swept organizations and alerts `unattributed_gpu_process` for a device with no lease in the swept organizations, killing nothing.
    limits: >-
      Deployment decision (FTF-0809-P2a certification advisory (2)): a kube context bound to several organizations (a shared cluster) still trusts that cluster's namespace labels and kube-system UID among those organizations, so a tenant able to label namespaces there can make its namespace look like another bound organization's; binding one context to several organizations declares that they share one trust domain on that cluster, and a cluster that is not so trusted is bound to one organization per context. Scopes are the bound namespaces of the configured kube contexts (`--context` or SOVRA_SWEEP_CONTEXTS); a lease whose namespace no longer exists in any configured cluster is only reported and alerted (lease_scope_unknown), never cleared; the two-pass memory lives in one long-lived `sweep --passes N --every S` run, so stale-lease clearing needs one (with `--passes 1` stale leases are report-only and the output says `stale_leases: report_only`); the local sweep (`device-lease sweep`) runs per host and covers only the organizations that host is configured with; a lease of a device on another host is left to that host only once FTF-0802-F1 lands (a local termination is then BLOCKED for a device this host does not list; until then whichever host sweeps an organization claims and releases its never-beaten leases on any host), and its GPU inventory is simulated until the release gate (owner rule 2026-12-02); deployed sweeper (FTF-0809-P3, Control-plane rulings 2026-12-02): only the local lease-store half is deployed, in the compact placement, where it holds no device and sees no trainer process, so its GPU-process check answers BLOCKED_EXTERNAL there (GPU-host co-location beside the trainer, and the BYOC sweep, which needs kubectl, a kubeconfig and the job identity key, are FTF-R008-P2); coverage (FTF-0809-P3-F1 certification): an organization not listed for any host is not swept, and the deployment must set SOVRA_SWEEP_ORGANIZATIONS (an empty list is unhealthy by design); the swept organizations are an operator env list, so a new organization is not swept until that list is edited (sovra_app cannot list organizations under the existing `organizations` policy, which admits only the current tenant), and a GPU process of an organization outside the list is alerted as having no lease in the swept organizations; a frozen process is unhealthy and visible but not restarted (compose restarts only an exited container), while an overrunning pass exits and is restarted; the stop is visible as the container's health plus the stderr sweeper_alert events, with no durable alert row; see R05.
  - id: C-GPU-05
    title: A training job runs only under its own lease, on its recorded inputs
    areas: [tenant_isolation_rls]
    status: merged-unreviewed
    tasks: [FTF-R003-P4]
    implementation:
      - workers/training/training_job.py::run_compiled_job
      - workers/training/adapters/axolotl_adapter/config_compiler.py::load_compiled_inputs
      - workers/training/adapters/axolotl_adapter/supervisor.py::published_state
    tests:
      - tests/tasks/test_ftf_r003_p4.py
      - tests/integration/test_ftf_r003_p4_lease.py
      - tests/integration/test_ftf_r003_p4_real_run.py
    wiring: operator-cli
    entry: [workers/training/__main__.py]
    proof: >-
      The training-job run command refuses, before it reads or beats the lease, compiled inputs whose manifest does not hash to the digest the caller recorded or whose files changed (a manifest rewritten with its files is refused), inputs the compile recorded for another organization or project, and a GPU-compiled job asked to run on CPU; on cuda a 4-bit or bf16 job is judged by FTF-0709's launch gate, on the inputs the compile recorded under the manifest digest, against the stored profile of the leased GPU (capability, memory fit, single device, bf16 proven; no recorded inputs is launch_gate_missing) before any beat or child; the base directory's manifest recorded by the compile (FTF-0708-P1's base_manifest_sha256, under the inputs digest) must equal the one on disk, checked before the first beat and again by the supervisor before any child, fresh or resumed (base_modified; none recorded is base_manifest_missing); it then launches nothing until an ACTIVE local_nvidia lease of the caller's organization, held by the given holder, accepts the run's first real beat binding it to this project, job and worker (C-GPU-03's store and key, resolved by reference); an unknown lease and one of another organization, provider, holder, project, job or worker answer the same lease_not_found, the heartbeat binding being read before the lease's state, the cuda profile or the publication can tell it apart; the trainer and every supervised child beat while they run and a lost lease kills them (lease_lost); after the command returns no further beat is sent, so the lease expires and the existing reap-expired releases it through verified termination, while a lease refused before its first beat stays never-beaten for the orphan sweep; a complete publication is never run again and a resume starts only from an intact published checkpoint; real Postgres as sovra_app and a real Axolotl CPU run in CI.
    limits: >-
      The lease row has no project column (adding one is a migration, FTF-0801): the project binding is the heartbeat row's, made by the first beat, so a lease that never beat is not yet any project's; admission, the activity that invokes the command and the BYOC Job form are FTF-0801 / FTF-0804 (the prepare and compile are C-GPU-06); cuda runs only on a simulated GPU profile here (docs/certifications/gpu-owed.md); see R05.
  - id: C-RST-01
    title: A restored system is paused until its hold is released
    areas: [tenant_isolation_rls]
    status: merged-unreviewed
    tasks: [FTF-1603-P1]
    implementation:
      - workers/effect_gate.py::refusal_code
      - workers/effect_gate.py::refuse_if_paused
      - apps/api/app/operations/effect_hold_store.py::assert_effects_released
      - scripts/restore_automation.py::restore
      - apps/api/alembic/versions/0074_restore_effect_holds.py::upgrade
    tests:
      - tests/tasks/test_ftf_1603_p1.py
      - tests/integration/test_ftf_1603_p1_restore_holds.py
      - tests/integration/test_ftf_1603_p1_restore_automation.py
    wiring: operator-cli
    entry: [workers/training/__main__.py, workers/deploy/__main__.py, workers/evaluation/__main__.py]
    proof: >-
      `scripts/restore_automation.py restore` refuses a non-clean target, a restoring role that row-level security filters and a login that cannot act as the restore operator before it touches the data, restores the database, writes one hold per organization (migration 0074, `sovra_app` SELECT only, no DELETE for anyone, ENABLE + FORCE row-level security) before the object restore, then restores the objects. Every entry point that launches an effect (device-lease provision, training-job run and prepare, byoc-kubernetes submit, serving start and register, run-development-suite with a route) reads the hold first and answers BLOCKED effects_paused_after_restore with nothing launched; an unreadable hold is BLOCKED effect_hold_unreadable, never released. Proven on real PostgreSQL 16 and SeaweedFS, with each listed fault turning its probe red.
    limits: >-
      Releasing a hold and resuming work (lease reconcile, serving close, gateway read-back) is FTF-1603-P2, and enforcing dataset tombstones before release is FTF-1603-P3; until then a hold can be released only by the restore operator role directly. The gate reads the database the worker is configured with: a worker with no SOVRA_DATABASE_URL has no hold to read. Postgres roles are cluster state, not part of the backup (FTF-1601), so the restore operator role must exist on the target cluster before the restore.
  - id: C-GPU-06
    title: A training job is prepared only on its own approved dataset version, with no held-out data
    areas: [tenant_isolation_rls, private_data_path]
    status: merged-unreviewed
    tasks: [FTF-R003-P5a, FTF-R003-P5b, FTF-R003-P5c]
    implementation:
      - workers/training/training_job_prepare.py::prepare_job
      - workers/training/training_job_prepare.py::SqlJobSource
      - workers/training/training_data_mount.py::TrainingDataMount
      - apps/api/app/datasets/dataset_record_reader.py::read_dataset_records
      - workers/training/base_artifact_loading.py::worker_artifact_policy
    tests:
      - tests/tasks/test_ftf_r003_p5b.py
      - tests/tasks/test_ftf_r003_p5c.py
      - tests/integration/test_ftf_r003_p5b_prepare_run.py
      - tests/tasks/test_ftf_r003_p5a.py
      - tests/integration/test_ftf_r003_p5a_mount.py
    wiring: operator-cli
    entry: [workers/training/__main__.py]
    proof: >-
      The training-job prepare command reads the stored experiment, its base artifact and its split manifest as the application role in the organization's tenant-scoped session, under the same lease check training-job run makes; a dataset version of another project or organization is dataset_version_not_found, one that is not locked is dataset_version_not_approved, one whose frozen hash is not the experiment's is dataset_version_changed; every served row's role and every source dataset's purpose, project and approved mapping is checked before any work (a held-out row or source is refused), and again by the mount, which binds each record to the manifest's normalized hash and never replaces an existing data directory; each of these refusals sends no heartbeat and writes nothing; the job directory is prepared under an exclusively created, locked owner marker and a prepare removes only its own lease's unfinished work; the compile records the organization and project that training-job run then requires.
    limits: >-
      A worker command names no connection policy of its own: the base artifact is fetched under the default (no private address, no plain http) unless the enforced private boundary declares the object store's exact scheme, host and port on the training surface, and then under that one endpoint's policy only (FTF-R003-P5c); with no boundary a private object store is not reachable at all; the first heartbeat is sent when the mount begins, so the base artifact's download counts against the lease's first-beat window; a lost lease whose work does not stop within the grace leaves its directory and marker for an operator, as does a prepare killed under a lease that then ends; the signed job-spec receive and the activity that invokes prepare then run are FTF-0801; cuda is proven on a simulated GPU profile only (docs/certifications/gpu-owed.md).
  - id: C-PROV-01
    title: Provisioning security policies for the training namespace
    areas: [provisioning_policies, network_egress_policy]
    status: certified
    tasks: [FTF-0805]
    implementation:
      - workers/training/provisioning_security_policies.py::admit_provisioning
      - workers/training/provisioning_security_policies.py::build_job_pod_manifest
      - workers/training/provisioning_security_policies.py::validate_cluster_controls
    tests:
      - tests/tasks/test_ftf_0805.py
      - tests/integration/test_ftf_0805_provisioning_security.py
    wiring: operator-cli
    entry: [workers/training/__main__.py]
    proof: On kind with Calico, admission turns red naming the control when the NetworkPolicy, Pod Security level, cluster-admin binding, ResourceQuota or token automount is wrong; on kindnet it is BLOCKED.
    limits: Local kind cluster only; see R03 and R06. The BYOC serving Job (FTF-1003-P4, not yet certified) is admitted through the same admission, its pod additionally re-checked for hostNetwork/hostPort, a read-only declared claim and a secretKeyRef key, and its Service is ClusterIP only. For a serving target alone the admission admits exactly two operator-provisioned objects by equality with the operator's declaration (the one claim holding the approved weights, read-only on the volume and on its single mount in the pod's one container, and the endpoint key from the one declared Secret key); every other volume, mount, env source or container stays refused, a pod with no declaration is refused as a training pod is, and the declaration on a training target is the finding `serving_declaration_on_training_target`. The controller creates neither the claim nor the Secret, and weights on the claim that differ from the approved digest are refused before the engine starts. A failed serving pod's typed code is read from its container's termination message (closed set of known codes, bounded read, the lease's own labelled pod, no added RBAC verb or resource); a node that dies before its kubelet records the message leaves the log head, then `engine_exited`; the deployment is FAILED either way, never a success.
  - id: C-STO-01
    title: Job object storage identity and private endpoint
    areas: [private_data_path, secret_handling]
    status: provisional
    tasks: [FTF-0804]
    implementation:
      - workers/training/provisioning_security_policies.py::storage_pod_parts
      - workers/training/provisioning_security_policies.py::ObjectStorage
      - workers/training/provisioning_security_policies.py::admit_provisioning
      - workers/training/byoc_kubernetes_provider.py::storage_location
    tests:
      - tests/tasks/test_ftf_0804_p4.py
      - tests/tasks/test_ftf_0804_f1.py
      - tests/tasks/test_ftf_0805.py
      - tests/integration/test_ftf_0804_byoc_kubernetes.py
    wiring: operator-cli
    entry: [workers/training/__main__.py]
    proof: A job declares workload_identity (the ServiceAccount carries exactly the declared cloud binding; one audience-bound projected token, at most an hour; automount stays off) or secret_reference (credentials only by secretKeyRef); a closed per-cloud table is all a webhook may inject; the endpoint must be the allowed egress and resolve only to private addresses (no loopback, link-local, metadata or mixed answer) in the probe pod; bucket and prefix come from organisation and project. On kind with an in-cluster S3 store, a job reads and writes its own bucket, is denied on another tenant's and another project's, and a public or undeclared endpoint is refused before any Job exists. FTF-0804-F1 (private-only egress and each cloud's identity) -- GKE workload identity may carry exactly the GKE metadata server's egress (one ipBlock 169.254.169.252/32 with exactly TCP 988, and with Dataplane V2 also 169.254.169.254/32 TCP 80 only beside it in the same policy), and only in that mode; every other link-local rule, port, shape or mode stays network_policy_egress_open, and a store endpoint at either metadata address is still refused. AKS workload identity needs a public Microsoft Entra ID token exchange, so it is refused at validate and admission (workload_identity_unavailable_private_egress, naming secret_reference). EKS needs a regional STS VPC interface endpoint with a private address the policy allows; the admission evidence states each cloud's requirement.
    limits: Cloud IAM enforcement (EKS, GKE workload identity) is not proven on kind; the binding, token and policy checks are. The GKE metadata allowance and the EKS STS requirement follow each cloud's documentation and are NOT verified on a real GKE or EKS cluster (owed rows C2 and C1). The GKE allowance follows the declared mode, not a check that the cluster really is GKE; on another cloud a tenant declaring gke with the Dataplane V2 rule would reach that node's own metadata address, so the ServiceAccount binding check is the remaining guard. Local kind cluster only; see R03.
  - id: C-REV-01
    title: Argilla reviewer identity, scope and revocation
    areas: [review_export_integrity]
    status: certified
    tasks: [FTF-R006-P1b]
    implementation:
      - apps/api/app/reviews/argilla_identity_store.py::revoke_reviewer_identity
      - apps/api/app/reviews/argilla_identity_store.py::ensure_reviewer_identity
    tests:
      - tests/tasks/test_ftf_r006_p1b.py
      - tests/integration/test_argilla_identity_scope.py
      - tests/integration/test_argilla_real_server.py
    wiring: live
    entry: [apps/api/app/reviews/review_queue_routes.py]
    proof: Real argilla-server in CI rejects a wrong or missing key; a revoked reviewer cannot write.
    limits: The review routes (FTF-R006-P5a) converge a reviewer before each response and finish pending revocations; they are PROVISIONAL until certified; see R07.
  - id: C-REV-02
    title: Review queue and response integrity (optimistic concurrency, drift reconciliation)
    areas: [review_export_integrity]
    status: certified
    tasks: [FTF-R006-P2]
    implementation:
      - apps/api/app/reviews/review_queue_store.py::submit_review_response
      - apps/api/app/reviews/review_queue_store.py::reconcile_review_queue
      - packages/integrations/argilla/review_mapping.py::response_sha256
    tests:
      - tests/tasks/test_ftf_r006_p2.py
      - tests/integration/test_argilla_review_queue.py
    wiring: live
    entry: [apps/api/app/reviews/review_queue_routes.py]
    proof: Queue built from a real dataset version against a real argilla-server 2.8.0; drift is detected, never silently accepted.
    limits: Served by the FTF-R006-P5a routes and exported by the FTF-R006-P4 routes; P5a is PROVISIONAL until certified; see R07.
  - id: C-REV-03
    title: Immutable review export
    areas: [review_export_integrity]
    status: not-built
    tasks: [FTF-R006, FTF-0520]
    wiring: none
    limits: The review queue blocks export of a drifted queue, but no export is built (FTF-R006-P3).
  - id: C-SRC-01
    title: Untrusted source acquisition boundary
    areas: [injection]
    status: certified
    tasks: [FTF-H007, FTF-04A06]
    implementation:
      - apps/api/app/target_connectors/source_boundary.py::scan_local_repository_boundary
    tests:
      - tests/tasks/test_ftf_h007.py
      - tests/tasks/test_ftf_04a06.py
    wiring: library-only
    proof: Executable hooks, dangerous calls and escaping symlinks are detected; analysis never executes repository code.
    limits: Static detection only; the source-analysis worker that runs it has no entry point yet, so no route reaches it.
  - id: C-COMP-01
    title: Authenticated internal component bindings
    areas: [rbac]
    status: certified
    tasks: [FTF-R002]
    implementation:
      - apps/api/app/component_bindings/component_binding_routes.py::build_component_binding_router
    tests:
      - tests/tasks/test_ftf_r002.py
    wiring: live
    entry: [apps/api/app/main.py]
    proof: Bindings are role-gated and tenant-scoped; health is computed from the real component.
    limits: Cross-component authorization and tampering tests (FTF-R012) are not built.
  - id: C-SCAN-01
    title: Secret scanning of every tracked file
    areas: [secret_leakage]
    status: certified
    tasks: [FTF-1505]
    implementation:
      - tests/security/secret_scanning.py::assert_scanned_set_matches_tracked_files
    tests:
      - tests/tasks/test_ftf_1505.py
    wiring: ci-gate
    proof: Scanned set must equal the tracked file set; baseline must be fresh.
    limits: Guards the repository, not runtime data.
  - id: C-SCAN-02
    title: Dependency scanning of uv and pnpm lockfiles
    areas: [dependency_scan]
    status: certified
    tasks: [FTF-1506]
    implementation:
      - tests/security/dependency_scanning.py::parse_uv_lock
      - tests/security/dependency_scanning.py::parse_pnpm_lock
    tests:
      - tests/tasks/test_ftf_1506.py
    wiring: ci-gate
    proof: Every pinned dependency is checked against advisories with a dated exception policy.
    limits: Lockfiles only; container images are not scanned (C-SCAN-03).
  - id: C-SCAN-03
    title: Container scanning, SBOM and supply-chain signing
    areas: [container_scan, sbom]
    status: not-built
    tasks: [FTF-1507, FTF-1508, FTF-1509]
    wiring: none
    limits: See R08.
  - id: C-REL-01
    title: Trusted CI and exact-revision release evidence gate
    areas: [dependency_scan]
    status: certified
    tasks: [FTF-H028]
    implementation:
      - scripts/release_evidence_gate.py::run_release_evidence_gate
    tests:
      - tests/tasks/test_ftf_h028.py
    wiring: ci-gate
    proof: Refuses untrusted pull_request_target checkouts and forbidden workflow patterns; binds evidence to the exact revision.
    limits: Signed qualification report (FTF-1811) not built.
  - id: C-INJ-01
    title: Dedicated injection and RBAC route suite
    areas: [injection]
    status: not-built
    tasks: [FTF-1502, FTF-R012]
    wiring: none
    limits: See R11.
threats: [T01, T02, T03, T04, T05, T06, T07, T08, T09, T10, T11, T12, T13, T14, T15, T16, T17, T18, T19]
risks: [R01, R02, R03, R04, R05, R06, R07, R08, R09, R10, R11, R12, R13, R14, R15, R16, R17, R18, R19]
```
