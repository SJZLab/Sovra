# CI jobs: notes moved out of .github/workflows/ci.yml

GOV-F17: GitHub refuses a workflow file over about 512,000 bytes, so each job's long header
comment lives here, one section per job id, and ci.yml keeps a one-line pointer. A path a
moved note named and nothing else in its job did is kept in ci.yml as the job's `CI_SELECTED_BY` env,
because scripts/ci_policy.py selects a job whose block names a changed file.

## classify

Decides the verification scope from the PR's own change set (scripts/ci_policy.py,
run from the BASE branch copy so the PR cannot rewrite its own scope rule). "tracker"
= only tracker/record files changed (QUEUE.md, PROGRESS.md, docs/certifications/**,
docs/progress/**, spec-matrix/tracker mirrors): the gate job still runs every check;
only the service-backed *-integration jobs are skipped, because no integration test
reads those files. Any other file, any doubt, any error = "full".

## relay-policy

[relay] PRs only: one open PR per item (the oldest open PR owns it), no edits to
Control-plane/governance files, no CERTIFIED flips, no log-only PRs. Base-branch copy.

## ftf0904-fault-matrix

FTF-0904 fault matrix: every fault in tests/tasks/test_ftf_0904.py FAULTS is applied to a
copy of packages/security/log_redaction.py and must turn the behavioural suite RED (each copy
runs fail-fast: it stops at its first failing check). It runs whenever the redactor, the
two package files its test file also imports (content_free_telemetry.py, __init__.py) or
the test file changes, not on any other packages/security module (2026-12-02: every PR
touching that package paid 8 shards for nothing) -- the redactor is stdlib-only, so ci.yml, pyproject.toml
and uv.lock cannot change its result (owner-approved 2026-10-23) -- split into 8 shards that
together run every fault exactly once
(test_fault_shards_partition_the_matrix). Inputs unchanged: each shard exits at once, so the
job is never skipped and ci-verdict needs no exemption for it.

## secret-scanning

FTF-1505 round 2: the live release-blocking scan itself (Section 53 "CI
fails on ... leaked secrets"), kept as its own job rather than folded into
`gate` so the history lane's full-clone requirement is explicit and
isolated. fetch-depth 0 is required: the history lane refuses a shallow
clone outright (NOT_EXERCISED is a release blocker, never silently
narrowed to HEAD -- see secret_scanning.py's own assert_not_shallow).

## mutation-gate

Law 1 made mechanical: every production function a pull request changes
(under scripts/mutation_gate.py MUTATION_ROOTS) is broken one
small way at a time (scripts/mutation_gate.py, operators M1-M10) and the PR's
own tests/tasks tests are re-run, then the unchanged task proofs that reference
the mutated module; any mutant they all leave GREEN fails this job, and so does an
unchanged proof that references a changed module and is red before any mutation
and is listed, so the relay sees every surviving mutant before L2 review
instead of one returned round at a time. Unit tests only for now: no
services, so only tests/tasks/test_*.py (all no-DB by convention) are used.
Reviewed equivalent mutants: docs/certifications/mutation-allowlist.yaml.
Runs on EVERY pull request since 2026-12-09, whatever its title: until then the job was
keyed on the `[relay]` title, so a pull request that changed product code under another
title got no mutation run. The job decides by the diff (the select step): nothing to mutate
is said and passes without installing anything; production Python changed with no task
test to judge it fails, whatever the title. One class is exempt and named in the log: a
`scripts/<name>.py` that has its own `tests/unit/test_<name>.py`, changed under a non-relay
title with no task test (a governance change to a gate script; this gate cannot run
pytest files). That unit test file must already be on the base branch: one added by the
same pull request does not count. The task-id lookup runs first and the exemption applies
only when it finds no task test: a title or branch that names an FTF id selects that id's
task tests, and they then judge every mutant.
A selected test that calls pnpm gets the web toolchain (2026-12-09: without it such a
proof was red on the unmutated tree and the job failed before any mutant ran). No browser
is installed here: a task test that runs the real-Chromium specs is still red at baseline.

## docker-local-stack-integration

FTF-0004: real Postgres/Temporal/SeaweedFS (S3-compatible) integration
+ negative-acceptance (restart/persistence) evidence. Runs on GitHub
Actions' hosted runner because it has real container-registry egress;
this repo's interactive dev sandbox does not (Docker Hub's CDN is
blocked by that session's egress policy — see
docs/certifications/queue.md for FTF-0004's full repro).

## organization-workspace-schema-integration

FTF-0102: real Postgres migration + FORCE ROW LEVEL SECURITY
tenant-isolation evidence for Organization/Workspace (Section
6.1/6.2, 65.1) -- tests/integration/test_organization_workspace_schema.py.
Uses GitHub Actions' own `services: postgres` container (real
registry egress on the hosted runner; this repo's interactive dev
sandbox does not have it -- confirmed again this task with a real
`docker pull postgres:16-alpine`, same reproducible 403 FTF-0004's
own evidence already documents. That evidence was instead produced
locally against a directly-installed PostgreSQL 16 -- see this
task's docs/certifications/queue.md entry).

## rls-end-state-integration

Law 18 on the real end state (Control plane gate, 2026-12-09): `alembic upgrade head` on a
real Postgres, then everything the migrations leave behind is judged from the catalog
(tests/security/rls_end_state.py; its docstring is the rule list). Tables: row-level
security enabled and forced, a policy, the migration role as owner, a row filter in the
application role's own plan. Permissive policies: only the reviewed request-context
settings, a column of the table, and no row admitted when the context is absent or empty.
Roles: the application roles (APP_ROLES: sovra_app, and sovra_worker and
sovra_upload_sweeper when a migration makes them, GOV-F13) are the only login roles a
migration makes, each with no BYPASSRLS, membership, TRUNCATE or CREATE, and each probed on
every table it holds a privilege on, column grants included; no stored setting. No foreign table or server, rewrite
rule, owner-rights view, LEAKPROOF or unreviewed SECURITY DEFINER function. It sees what
the static scripts/data_exposure_check.py cannot: a LATER migration that replaces a policy
with `USING (true)` or lifts FORCE. In every run the proof also opens each surface on the
migrated database in a rolled-back transaction and requires it to be reported.
Selected for every pull request that changes a migration (the proof names apps.api.alembic),
apps/api/alembic.ini, packages/security/boundary_database.py (the connection arguments
env.py uses), tests/security/rls_end_state.py or tests/integration/test_rls_end_state.py
(named here so select_jobs sees them).

## audit-event-writer-integration

FTF-0104: real Postgres append-only/tenant-isolation/transactional-
atomicity evidence for the audit_events table (Section 6.24, 65.1) --
tests/integration/test_audit_event_writer.py. Same real
`services: postgres` container pattern as
organization-workspace-schema-integration (this repo's interactive
dev sandbox has no container-registry egress; that evidence was
instead produced locally against a directly-installed PostgreSQL 16
-- see this task's docs/certifications/queue.md entry).

## auto-config-inputs-integration

FTF-0702-P2: migration 0047 (auto_model_facts, auto_token_statistics, worker_hardware_profiles)
on real Postgres -- RLS forced, SELECT + INSERT only, insert guards and immutability; the
worker records model facts from a verified base artifact, the FTF-0510 token report of a
locked manifest and (the real validate-environment entry) its BLOCKED profile; the live
create_app() route resolves AUTO from the recorded inputs and names each missing one with
its 409; cross-organization isolation and fault-injected provider copies RED --
tests/integration/test_ftf_0702_p2_auto_inputs.py.

## tenant-isolation-query-guards-integration

FTF-0105: real Postgres connection-pool-reuse/raw-SQL/background-job
tenant-isolation evidence for the query-layer guards (Section 65.1) --
tests/integration/test_tenant_isolation_query_guards.py. Same real
`services: postgres` container pattern as
organization-workspace-schema-integration/audit-event-writer-
integration (this repo's interactive dev sandbox has no
container-registry egress; that evidence was instead produced
locally against a directly-installed PostgreSQL 16 -- see this
task's docs/certifications/queue.md entry).

## ftf-h003-cross-layer-isolation-integration

FTF-H003: real Postgres cross-layer tenant isolation evidence -- two
real organizations/workspaces, pooled DB sessions, and a real uvicorn
server proving read/write/download/job/route denial (including
guessed IDs and missing context) across the combined
require_role (FTF-0103) + authorize_resource_ownership (this task)
stack -- tests/integration/test_ftf_h003_cross_layer_isolation.py.
Same real `services: postgres` container pattern as
tenant-isolation-query-guards-integration (this repo's interactive
dev sandbox has no container-registry egress; that evidence was
instead produced locally against a directly-installed PostgreSQL 16
-- see this task's docs/certifications/queue.md entry).

## rbac-idor-security-integration

FTF-0106: real Postgres full six-role, two-tenant RBAC/IDOR security
evidence -- two real organizations, all six Section 6.4 roles, a real
uvicorn server proving read/write/approve denial (including guessed
IDs) for every (organization, role, operation) combination, running
through the restricted sovra_app role, never the migration owner --
tests/integration/test_ftf_0106_rbac_idor_security.py. Same real
`services: postgres` container pattern as
ftf-h003-cross-layer-isolation-integration (this repo's interactive
dev sandbox has no container-registry egress; that evidence was
instead produced locally against a directly-installed PostgreSQL 16
-- see this task's docs/certifications/queue.md entry).

## litellm-connection-crud-integration

FTF-0201: real Postgres LiteLLM connection CRUD evidence -- two real
organizations, a real uvicorn server proving create/get/list/edit/
revoke, rejected-URL/raw-secret rejection at creation and edit, the
foreign-connection-ID IDOR case (denied identically to missing,
never a distinguishable 403), revoke idempotency, refusal to edit a
revoked connection, a session with no tenant context ever bound
refused via TenantContextError, and the restricted sovra_app role's
own grant surface (no DELETE privilege -- revoke is a soft state
transition only), running through the restricted sovra_app role,
never the migration owner --
tests/integration/test_ftf_0201_litellm_connection_crud.py. Same
real `services: postgres` container pattern as
rbac-idor-security-integration (this repo's interactive dev sandbox
has no container-registry egress; that evidence was instead
produced locally against a directly-installed PostgreSQL 16 -- see
this task's docs/certifications/queue.md entry).

## litellm-access-guard-integration

FTF-H004: real Postgres authorized-access-guard evidence --
require_model_access's own real ownership/status half: two real
organizations with real litellm_connections (one owned+active, one
owned+explicitly-revoked, one foreign), composed with FTF-H003's
already-CERTIFIED authorize_resource_ownership and FTF-0208's
already-CERTIFIED LastKnownGoodCatalog -- cross-tenant/missing
connection IDOR denial (identical reason, no existence oracle), an
explicitly-revoked Factory-level connection denying even a catalog
that still reports the model callable, a real catalog-level
revocation denying even an owned/active connection, and a
never-successfully-discovered catalog denying by default --
tests/integration/test_ftf_h004_access_guard.py. Same real
`services: postgres` container pattern as
litellm-connection-crud-integration (this repo's interactive dev
sandbox has no container-registry egress; that evidence was instead
produced locally against a directly-installed PostgreSQL 16 -- see
this task's docs/certifications/queue.md entry).

## model-catalog-integration

FTF-0214: real Postgres + real local HTTPS gateway evidence for the
composed `GET .../catalog` and `POST .../models/{model_id}/probe`
routes -- this repository's first live caller of FTF-0205/0206/
0207/0208/0209/0210/0211/0212/0213/H004 (all CERTIFIED, previously
unwired pure-logic modules) --
tests/integration/test_ftf_0214_model_catalog.py. Same real
`services: postgres` container pattern as
litellm-access-guard-integration.

## trainable-artifact-schema-api-integration

FTF-0301: real Postgres TrainableArtifact schema/API evidence -- two
real organizations, a real uvicorn server proving create/get/list/
edit/accept-license/mark-ready/archive, unsafe-source_uri rejection
at creation, the mark-ready negative_acceptance gate proven in
isolation for each of its three named conditions (unaccepted
license, unresolved digest, mutable revision -- independently, not
only in combination), "immutable identity after resolution" (a
ready artifact refuses further edits), the foreign-artifact-ID IDOR
case (denied identically to missing, never a distinguishable 403),
archive idempotency, a session with no tenant context ever bound
refused via TenantContextError, and the restricted sovra_app role's
own grant surface (no DELETE privilege) -- running through the
restricted sovra_app role, never the migration owner --
tests/integration/test_ftf_0301_trainable_artifact_schema_api.py.
Same real `services: postgres` container pattern as
litellm-connection-crud-integration (this repo's interactive dev
sandbox has no container-registry egress; that evidence was instead
produced locally against a directly-installed PostgreSQL 16 -- see
this task's docs/certifications/queue.md entry).

## project-schema-api-integration

FTF-0401: real Postgres Project schema/API evidence -- two real
organizations (each with a real workspace), a real uvicorn server
proving create/get/list/edit/save-ui-state/archive, the agentic/
generic negative_acceptance gate ("Agentic project without approved
target/runtime remains setup-incomplete; no silent generic
downgrade") proven both at creation (an agentic_product project
always starts setup_incomplete, never active) and against a PATCH
attempting to smuggle project_type (immutable -- no effect), a
workspace_id belonging to a different organization refused (404)
identically to missing, optimistic concurrency (a stale
expected_row_version refused, 409), the foreign-project-ID IDOR case
(denied identically to missing, never a distinguishable 403),
archive idempotency, a session with no tenant context ever bound
refused via TenantContextError, and the restricted sovra_app role's
own grant surface (no DELETE privilege) -- running through the
restricted sovra_app role, never the migration owner --
tests/integration/test_ftf_0401_project_schema_api.py. Same real
`services: postgres` container pattern as
trainable-artifact-schema-api-integration (this repo's interactive
dev sandbox has no container-registry egress; that evidence was
instead produced locally against a directly-installed PostgreSQL 16
-- see this task's docs/certifications/queue.md entry).

## project-security-profile-integration

FTF-0402: real Postgres Project security profile inheritance
evidence -- two real organizations seeded with two different real
`default_security_profile` values ("standard" and "air_gapped"), a
real uvicorn server proving `build_project_router` (FTF-0401)
genuinely refuses to create or edit a project whose security_profile
is less restrictive than its own organization's real inherited
floor -- both when the client omits the field entirely (defaulting
to "standard") and when it explicitly names a laxer profile --
matching exactly and exceeding the floor both succeed, an
unrecognized profile name is refused, and a project MAY choose a
profile stricter than its own organization's floor. Running through
the restricted sovra_app role, never the migration owner --
tests/integration/test_ftf_0402_project_security_profile.py. Same
real `services: postgres` container pattern as
project-schema-api-integration (this repo's interactive dev sandbox
has no container-registry egress; this evidence was instead
produced locally against a directly-installed PostgreSQL 16 -- see
this task's docs/certifications/queue.md entry).

## postgres-backup-integration

FTF-1601: real pg_dump/openssl/pg_restore encrypted-backup-and-
restoration evidence (Section 48/71.2) --
tests/integration/test_postgres_backup.py. Same real
`services: postgres` container pattern as
organization-workspace-schema-integration/audit-event-writer-
integration (this repo's interactive dev sandbox has no
container-registry egress; that evidence was instead produced
locally against a directly-installed PostgreSQL 16 -- see this
task's docs/certifications/queue.md entry). Unlike those two jobs,
this one shells out to the `pg_dump`/`pg_restore`/`psql` client
binaries directly, so the runner (not just the service container)
needs a matching Postgres client installed.

## storage-semantics-integration

FTF-R017: real multipart/checksum/versioning/immutable-publication/
identity/retention-deletion/encryption/backup-restore evidence
against the live SeaweedFS S3-API container. Runs on GitHub Actions'
hosted runner because it has real container-registry egress; this
repo's interactive dev sandbox does not (same reproducible 403
FTF-0004's own evidence already documents).

## s3-minio-versioned-source-integration

FTF-0500B: real versioned-bucket S3/MinIO source validation +
metadata preview evidence against the live SeaweedFS S3-API
container (the 2026-10-04 Control-plane L2 review's own DoD item 4
for this task). Same real container pattern as
storage-semantics-integration (this repo's interactive dev sandbox
has no container-registry egress; see that job's own comment).

## direct-upload-s3-integration

FTF-0501: presigned multipart upload and finalize verification against
the live SeaweedFS S3-API container: a presigned PUT is accepted, every
tampered variant is refused by the real server, and a wrong hash / wrong
type / oversize / extra / partial / wrong-key upload never becomes a
verified object. Same real container pattern as
s3-minio-versioned-source-integration (this repo's interactive dev
sandbox has no container-registry egress; see that job's comment).

## nvidia-environment-object-store-integration

FTF-0705: the NVIDIA environment validator's object-store probe against the live SeaweedFS
S3-API container (right identity round-trips and leaves nothing behind; wrong secret,
unknown key, missing bucket and a closed port each stay BLOCKED with their own code), and
the validator and worker entry on this GPU-less runner are BLOCKED, never SUPPORTED.
Same real container pattern as s3-minio-versioned-source-integration.

## object-storage-backup-integration

FTF-1602: real object-storage backup evidence against the live SeaweedFS
S3-API container (versioned source bucket, object-lock target bucket,
real COMPLIANCE retention, stale/missing-shard/lost-key refusals).
Same real container pattern as s3-minio-versioned-source-integration.

## mlflow-projection-integration

FTF-R005: real MLflow run/model reconciliation, outage-pending restore,
forged-tag/alias refusal and tenant isolation against a live
`mlflow server` (SQLite backend, loopback only). MLflow is installed
only inside this job (the reused component itself, never a runtime
dependency of the Factory); SQLAlchemy is held below 2.1 to match the
placement image's hash-locked set (infra/internal/mlflow). mlflow 3.18.0
is the pin since FTF-R008-P1-F1 (3.1.1 served foreign artifacts).

## mlflow-durable-outbox-integration

FTF-R005 round 2: the MLflow sync outbox is the certified FTF-R002
component_sync_outbox (real Postgres, sovra_app role, tenant RLS), the
buffered result survives a Factory restart, retries are bounded,
run-level drift and Law 17 registry statuses are read from a live
`mlflow server`, and 205 model versions page correctly. MLflow is
installed only inside this job into the uv environment (the reused
component, never a runtime dependency of the Factory); SQLAlchemy is
held below 2.1 to match the placement image's hash-locked set
(infra/internal/mlflow). mlflow 3.18.0 is the pin since FTF-R008-P1-F1
(3.1.1 served foreign artifacts).

## oidc-provider-integration

FTF-0101 acceptance clause 1 ("Real OIDC provider login/refresh/logout
validates issuer+audience+subject and secure session"): real
authorization-code + PKCE flow against a real, owner-approved
`idpyoidc` OpenID Provider (Section 65.3) -- not the stdlib stand-in
tests/tasks/test_ftf_0101.py itself discloses as insufficient for this
specific clause. No external service/container needed -- the real OP
runs in-process as its own real HTTP server.

## license-acceptance-workflow-integration

FTF-0305: real Postgres License acceptance workflow (revoke-license)
evidence -- reuses FTF-0301's own already-CERTIFIED
trainable_artifacts table/migration verbatim (no independent schema
change). Two real organizations, a real uvicorn server proving:
accept -> resolve digest/revision -> mark-ready -> revoke-license
demotes the artifact back to registered and clears attribution ->
mark-ready is refused again (the concrete mechanism by which
"revoked license blocks training/serving" is enforced); the
evaluator role is denied revoke-license (403); the foreign-artifact
IDOR case on the new route (404, identical to missing, and the
artifact confirmed genuinely untouched); revoke idempotency; and
revoking an archived artifact's license refused (409). Same real
`services: postgres` container pattern as
trainable-artifact-schema-api-integration (this repo's interactive
dev sandbox has no container-registry egress; that evidence was
instead produced locally against a directly-installed PostgreSQL 16
-- see this task's docs/certifications/queue.md entry).

## artifact-transition-race-integration

FTF-0305-F1: real Postgres proof that mark_ready/revoke_license (and the other
artifact transitions) serialize on a row lock, the 0029 CHECK refuses ready without a
license, and the migration refuses to run over a violating row.

## tool-schema-crud-integration

FTF-0404: real Postgres Tool schema CRUD evidence. Two real
organizations, three real projects, a real uvicorn server proving:
create (version 1) -> duplicate current name in the same project
rejected by the real partial unique index -> edit (version 2,
previous_version_id threads back to version 1) -> the historical
version 1, fetched by its own ID afterward, is still byte-identical
to its original content (never mutated in place) and marked
superseded -> re-editing version 1 directly is refused (409) ->
listing shows only the current version -> a different project in
the same organization cannot reach the tool via its own path (404)
-> the cross-organization IDOR case (404) -> sovra_app cannot
DELETE a row directly. Same real `services: postgres` container
pattern as license-acceptance-workflow-integration (this repo's
interactive dev sandbox has no container-registry egress; that
evidence was instead produced locally against a directly-installed
PostgreSQL 16 -- see this task's docs/certifications/queue.md entry).

## critical-behavior-requirements-integration

FTF-0407: real Postgres critical-behavior-requirement evidence -- one
real organization/project, a real uvicorn server serving both
build_tool_definition_router (FTF-0404) and this task's own new,
real, read-only build_critical_behavior_requirement_router, proving:
is_critical=True on a real read_only tool refused (400, unmeasurable)
-> is_critical=True on a real reversible_write tool with
requires_confirmation=False refused (400, conflicting) -> a
genuinely enforced critical tool (real side effect + confirmation)
accepted (201) -> no regression to FTF-0404's own plain read_only
default shape or FTF-0406's own high-risk/confirmed/non-critical
shape -> the real /requirements view reports measurable/
runtime_enforced correctly for each -> an unauthenticated
/requirements request denied (401). Same real `services: postgres`
container pattern as tool-schema-crud-integration (this repo's
interactive dev sandbox has no container-registry egress; that
evidence was instead produced locally against a directly-installed
PostgreSQL 16 -- see this task's docs/certifications/queue.md entry).

Wiring gap fixed by FTF-1501's own relay shift: this job and the
FTF-0406/FTF-0407 gate steps above did not exist even though both
tasks were already CERTIFIED and merged -- the exact same class of
gap FTF-0405 previously fixed for FTF-0404 (commit 2bc435b).

## budget-policy-integration

FTF-0403: real Postgres Budget policy evidence. Two real
organizations, four real projects, a real uvicorn server proving:
create (persists decimal total_amount/currency/scopes, wires the
real projects.budget_policy_id FK for real) -> duplicate create on
the same project refused (409, backed by a real UNIQUE(project_id)
constraint) -> cross-project/cross-organization IDOR (404) ->
negative/unknown rate refusal (400) -> reserve within budget ->
unauthorized-scope refusal (400) -> over-headroom refusal (409,
reserved_amount left genuinely unchanged) -> revise refuses
shrinking below reserved and a stale row_version (409), applies a
real change otherwise -> release within/over reserved -> real
approval/allocation history in order -> two real, concurrently
issued HTTP reservations that together exceed the policy's own
total never both succeed (exactly one 200/one 409, against the real
database) -> missing tenant context refused -> sovra_app cannot
DELETE a row directly. Same real `services: postgres` container
pattern as tool-schema-crud-integration (this repo's interactive
dev sandbox has no container-registry egress; that evidence was
instead produced locally against a directly-installed PostgreSQL 16
-- see this task's docs/certifications/queue.md entry).

## byoc-kubernetes-integration

FTF-0804-P1: the BYOC Kubernetes provider proven on a real kind cluster: submit behind
FTF-0805 admission, status, logs and verified cancel for a CPU Job, with tenant scoping.
Same pinned kind/kubectl as provisioning-security-integration.

## byoc-serving-integration

FTF-1003-P4: vLLM serving on a real kind + Calico cluster (BYOC): the serving Job behind
FTF-0805 admission, readiness from the pod's own /health/ready, the ClusterIP Service and the
declared-client policy enforced, the maximum serving duration, the production pod entry's
identity refusal. Same pinned kind/kubectl/OpenBao/Postgres as byoc-kubernetes-integration.

## byoc-lora-serving-integration

FTF-1004-P3: LoRA adapters on the BYOC serving pod, on a real kind + Calico cluster, started
by the real `python -m workers.deploy serving start` on real Postgres (only the pod's command
is the stand-in entry: the test image holds no pinned engine). The real FTF-0805 admission
admits the unchanged pod (the adapters lie on the one declared read-only claim); two adapters
Ready through the adapter probe, each route its own files; an unapproved, cross-tenant or
revoked adapter creates no Job; wrong rank, wrong template and a drifted adapter end with the
pod's typed code. Same pinned kind/kubectl/OpenBao/Postgres as byoc-serving-integration.

## byoc-tool-serving-integration

FTF-1006-P2b: tool-call compatibility validation on the BYOC serving pod, on a real kind +
Calico cluster, started by the real `python -m workers.deploy serving start` on real Postgres
(only the pod's command is the stand-in entry: the test image holds no pinned engine). The
version's recorded parser travels in the Job's plan; the pod confirms it against the template
on the read-only claim, launches the engine with it and is Ready only after the tool-call
round trip; a record the claim's files do not derive ends with the pod's typed code; a
caller-supplied parser or another organization's version creates no Job. Same pinned
kind/kubectl/OpenBao/Postgres as byoc-serving-integration.

## cost-binding-integration

FTF-0807-P2: the actual-cost binding and the compute-cost worker entry on real Postgres 16 as
sovra_app -- the three stores it reads (leases, reconciliation records, cost profiles) have RLS
ENABLED + FORCED, own tenant resolves, another organisation answers exactly like a missing row
(raw SQL under the other organisation and with no tenant context sees none of it), a
RECONCILIATION_REQUIRED record is not a verified termination, the real CLI settles / stays
PENDING / is BLOCKED correctly and writes nothing --
tests/integration/test_ftf_0807_p2_cost_binding.py.

## cost-profile-integration

FTF-1301: real Postgres CostProfile evidence. Two real organizations,
a real uvicorn server proving: role gating (organization_admin-only,
including reads, per Section 45) -> real create (persists decimal
rate_amount/currency/source, unverified by default) -> cross-org IDOR
(404) -> negative rate refused (400) -> search returns every
disqualified rate with an honest reason, never silently filtered ->
verify genuinely advances verified_at -> a verified, unexpired,
non-zero provider rate certifies cheapest for real -> a verified,
unexpired provider rate of exactly zero still never certifies
("token price zero is not local compute free") -> a verified,
unexpired local_hardware zero rate DOES certify (the zero-rate rule
is provider-specific) -> expired takes priority even once verified
-> current_cheapest_certified picks the real minimum among certified
candidates -> missing tenant context refused -> real FORCE ROW LEVEL
SECURITY backstop (a raw SELECT by ID under org1's own tenant context
returns zero rows for org2's own row) -> sovra_app cannot DELETE a
row directly -> the real CHECK(rate_amount >= 0) constraint refuses a
negative rate even at the raw SQL level. Same real
`services: postgres` container pattern as budget-policy-integration
(this repo's interactive dev sandbox has no container-registry
egress; that evidence was instead produced locally against a
directly-installed PostgreSQL 16 -- see this task's
docs/certifications/queue.md entry).

## secret-manager-integration

FTF-0202: real OpenBao KV v2 store/resolve/rotate evidence (Section
2-3/38/65/77/81) -- tests/integration/test_ftf_0202_secret_manager.py.
No prebuilt OpenBao release binary or container image was reachable
from this repo's interactive dev sandbox (the same documented class
of gap FTF-0004/FTF-0102/FTF-R017 already established for
Postgres/Docker/SeaweedFS); this evidence was instead produced
locally against a real OpenBao server built directly from source --
this job does the identical build fresh on the hosted runner's own
real network, then starts that binary as a real local -dev server
the test itself spawns and tears down (no `services:` container
needed -- OpenBao's dev mode is a single self-contained process).

## tenant-isolation-suite-integration

FTF-1501: real Postgres, real two-organization, two-tenant isolation
evidence across every currently live-wired API surface (connections,
artifacts, projects, tools, requirements) -- both at the API layer
(real uvicorn server, real socket, FTF-0106's own reused
TwoTenantRoleMatrixFixture) and the DB layer (a real, restricted
sovra_app-role session, FTF-H003's own authorize_resource_ownership,
never a hand-rolled query). Proves cross-tenant read/write denial,
unauthenticated denial, the cross-layer foreign-project guard, and
that no foreign row is ever leaked into a list response --
tests/security/tenant_isolation_suite.py. Same real
`services: postgres` container pattern as
critical-behavior-requirements-integration (this repo's interactive
dev sandbox has no container-registry egress; that evidence was
instead produced locally against a directly-installed PostgreSQL 16
-- see this task's docs/certifications/queue.md entry).

## model-version-schema-api-integration

FTF-1001: real Postgres ModelVersion schema/API evidence. Two real
organizations, three real TrainableArtifact rows (ready/registered/
cross-tenant-ready), a real uvicorn server proving: a real endpoint
import (version 1, no local weight lineage) -> a full_weight import
referencing a still-mutable (`registered`) artifact is refused (409)
-> a full_weight import referencing a real `ready` artifact
belonging to a DIFFERENT organization is refused (404), identical to
missing -> a full_weight import referencing a genuinely nonexistent
artifact_id is refused (404) -> a full_weight import with no lineage
at all is refused (400) -> a real full_weight import (version 2)
succeeds, with weights_digest/base_model_revision copied server-side
from the real, resolved parent artifact -> listing shows both real
imports in version order -> cross-project scoping (404) -> the
cross-organization IDOR case (404) -> a raw INSERT bypassing the
ORM's own check is refused by the real ck_model_versions_kind_
consistency CHECK constraint -> sovra_app cannot UPDATE a row
directly. Same real `services: postgres` container pattern as
tool-schema-crud-integration (this repo's interactive dev sandbox
has no container-registry egress; that evidence was instead
produced locally against a directly-installed PostgreSQL 16 -- see
this task's docs/certifications/queue.md entry).

## api-load-test-integration

FTF-1401: real Postgres + real uvicorn API load-test evidence. Seeds
3 organizations/9 projects, runs a mixed real read/write request
load (project reads, tool-creation writes) against the live
project/tool routers for a bounded duration, then reports
p50/p95/p99/errors/backpressure and independently re-queries the
database to prove no successfully admitted write was lost. This is a
disclosed partial profile against Section 49's own full-scale
"Control API" target (see tests/performance/api_load_test.py's own
module docstring for exactly what is reduced and why) -- CI runs a
short duration here to keep pipeline time bounded; a longer/larger
run against a production-shaped environment remains a later,
separately owned qualification step, not this task's own scope.
Same real `services: postgres` container pattern as
tool-schema-crud-integration (this repo's interactive dev sandbox
has no container-registry egress; that evidence was instead
produced locally against a directly-installed PostgreSQL 16 -- see
this task's docs/certifications/queue.md entry).

## split-leakage-streaming-performance-integration

FTF-0513-F1: the streaming split leakage scan at full size. Every FTF-0518 test and every
FTF-0519-P1 test with each scan also run in memory (same report and report_sha256), a
20,000-record planted corpus (same report), memory at 10,000 vs 200,000 records (the
scan's traced peak within a declared 8 MiB, each worker's within 8 MiB, verify_manifest
within 2.5x the manifest) and time per record at 10,000 vs 100,000 records with 4 processes
(within 1.2x; wall and CPU ms per record reported: the scan is CPU-bound).
Raw measurements: the uploaded JSON artifact. Selected on a PR that changes what it measures:
  workers/data/streaming_split_leakage.py
  workers/data/split_leakage_detector.py
  workers/data/near_duplicate_detector.py
  workers/data/exact_duplicate_detector.py
  workers/data/normalized_duplicate_detector.py
  apps/api/app/datasets/dataset_split_manifest_store.py
  tests/performance/split_leakage_streaming_test.py

## dataset-million-import-performance-integration

FTF-1402 (Q28, Sections 49-50): exactly 1,000,000 records (~2.4 GB) through the real upload
routes (presigned parts, interrupted and resumed), finalize and the reader's full
parse/schema/hash in a worker subprocess, inside the declared envelope (<= 45 min import,
<= 6 GiB worker RSS, the API's peak bounded and not growing with N), compared with a 100k run
(peaks within 128 MiB, time <= 12x), with the count-only-upload negatives; then part B,
`training-job prepare` over a split manifest of 100k records (the largest N the split
leakage scan allows today, FTF-0513-F1). Raw measurements: the uploaded JSON artifact.
Selected on a PR that changes what it measures:
  apps/api/app/datasets/direct_object_storage_upload.py
  apps/api/app/datasets/direct_object_storage_upload_routes.py
  apps/api/app/datasets/dataset_upload_store.py
  apps/api/app/datasets/dataset_record_reader.py
  apps/api/app/datasets/dataset_object_source.py
  apps/api/app/services/storage_semantics_client.py
  workers/data/import_common.py
  workers/data/jsonl_importer.py
  workers/data/dataset_mapping_review.py
  workers/training/training_data_mount.py
  tests/performance/dataset_million_record_import_test.py

## dataset-source-connection-integration

FTF-0500: real Postgres + real OpenBao DatasetSourceConnection
evidence (Section 6.8F/7A.10/9/45/65-67/77/81) -- two real
organizations (each with a real workspace/project), a real uvicorn
server proving create/get/list/edit/revoke, RBAC role-boundary
denial (ml_engineer only, Section 45), the cross-tenant/cross-
project IDOR guard, a real credential/connection_config value
written to and resolved back from a real live OpenBao server (never
merely asserted), the real database's own unique-display-name and
DELETE-grant-surface constraints, and this task's own
negative_acceptance in full against real live database rows:
"Source allowed only evaluation cannot be trained" and "grant
revocation propagates to future derivative use" --
tests/integration/test_ftf_0500_dataset_source_connection.py. Same
real `services: postgres` container pattern as
tool-schema-crud-integration, plus the same real from-source OpenBao
build as secret-manager-integration (this repo's interactive dev
sandbox has no container-registry egress; that evidence was instead
produced locally against a directly-installed PostgreSQL 16 and a
locally-built OpenBao binary -- see this task's
docs/certifications/queue.md entry).

## dataset-source-ingestion-integration

FTF-H012-P1: S3 source ingestion on real services -- PostgreSQL 16 as the restricted
sovra_app role (migration 0050 upgrade / downgrade to 0049_evaluation_case_artifacts / upgrade, one
head, ENABLE+FORCE RLS, no DELETE, trigger-frozen rows, cross-tenant insert refused), the live
SeaweedFS S3 API as both a versioned customer source bucket and the Factory's dataset storage,
and a real OpenBao dev server holding each connection's endpoint/bucket/prefix and key pair,
behind a real uvicorn server running the FTF-0500 connection routes, the ingestion routes and
the FTF-H011 mapping routes: three JSONL shards ingested in 1-part steps with an independent
byte/sha256 check, drift (a deleted pinned version) refused, a newer version never leaking in,
a real TCP proxy cutting the source mid-body (blocked, then resumed to the exact bytes), every
create refusal storing nothing, a declared private boundary refusing and then admitting the
source, tenant/project/connection isolation, revocation and a content-sniff refusal --
tests/integration/test_ftf_h012_p1_s3_ingestion.py. The test boots the compose `s3` service
itself when nothing answers; OpenBao is the same pinned from-source build as
dataset-source-connection-integration.

## dataset-postgres-ingestion-integration

FTF-H012-P2: PostgreSQL source ingestion on real services -- the suite seeds its own source
database and a column-restricted login role on the same PostgreSQL 16 server (so the
migration owner must be able to CREATE DATABASE / ROLE: the service's POSTGRES_USER is),
the Factory's own tables as the restricted sovra_app role, the live SeaweedFS S3 API as the
Factory's dataset storage, a real OpenBao dev server holding each grant and password, behind
a real uvicorn server running the FTF-0500 connection routes and the ingestion routes:
exact bytes over 1-part steps, drift (update / insert / delete) refused, a real TCP proxy
cutting the database connection (blocked, then resumed exactly), refusals that store nothing
(ungranted column, wrong password, duplicate / null / numeric key, empty filter, wrong-type
filter, raw SQL in the grant, missing table, closed port, a read that would write, non-UTF-8),
text keys in byte order, uuid keys, a declared private-boundary tcp endpoint, isolation and no
leak -- tests/integration/test_ftf_h012_p2_postgres_ingestion.py.

## dataset-rest-ingestion-integration

FTF-H012-P3: REST JSON / agent-trace source ingestion on real services -- a controlled, real
paginated HTTP API started in-process (declared snapshot id, bearer credential, real 429s, a
page dropped mid-body), the Factory's PostgreSQL 16 as sovra_app, SeaweedFS as dataset storage,
a real OpenBao dev server, behind a real uvicorn server running the connection and ingestion
routes: exact approved-field bytes over 1-part steps, a changed snapshot id refused, cut / 429 /
500 blocked then resumed exactly, refusals that store nothing, api and production-conversation
exports, a declared private-boundary endpoint, isolation and no leak --
tests/integration/test_ftf_h012_p3_rest_ingestion.py.

## dataset-source-form-ui-real-api-integration

FTF-H012-P5: the FTF-0500A source form in REAL Chromium on the production build (`next build` +
`next start`), every journey starting at "/", against the real FTF-0500 connection, FTF-H012
ingestion and FTF-H011 mapping routes on a real uvicorn server (PostgreSQL 16 as sovra_app, the
product's signed session cookie and membership table, OpenBao, SeaweedFS): a source of every type
the API reads from created through the form, its settings and credential read back from OpenBao
in exactly the API's shapes; direct upload with none; an unshipped type, a malformed setting per
type (refused by the form; forced past it, refused at the ingestion start), a viewer and another
organization's project refused with nothing stored; and one composed journey: an S3 source from
the form, an ingestion run through the real routes to completed, the dataset version's rows shown
by the mapping page -- tests/integration/test_ftf_h012_p5_source_form.py (spec:
apps/web/tests/real_api/ftf_h012_p5_source_form.realapi.ts).

## dataset-ingestion-panel-ui-real-api-integration

FTF-H012-P6: the ingestion panel on the FTF-0500A source screen in REAL Chromium on the
production build (`next build` + `next start`), every journey starting at "/", against the real
connection, ingestion and mapping routes on a real uvicorn server (PostgreSQL 16 as sovra_app,
the product's signed session cookie and membership table, OpenBao, SeaweedFS, 5 MiB parts one
per step): one composed journey (an S3 source from the form, an import started from the panel
and run by it through the real run route to completed, the dataset version's rows shown by the
mapping page), a three-step import paused and cancelled with the confirm step, a cancel on a
stale view answered with the typed 409 in words, a failed import with its typed reason in
English and Arabic, an ml_engineer's held-out start refused, a viewer and another organization
refused -- tests/integration/test_ftf_h012_p6_ingestion_panel.py (spec:
apps/web/tests/real_api/ftf_h012_p6_ingestion_panel.realapi.ts).

## target-application-connection-integration

FTF-04A01: real Postgres + real OpenBao TargetApplicationConnection
evidence (Section 6.8A/7A.1-7A.3/9/45/65-67/77/81) -- two real
organizations (each with a real workspace/project), a real uvicorn
server proving create/get/list/edit/revoke, RBAC role-boundary
denial (organization_admin only, Section 45), the cross-tenant/
cross-project IDOR guard, a real credential value written to and
resolved back from a real live OpenBao server for connector_type=
github (never merely asserted), the real database's own unique-
display-name constraint, and this task's own negative_acceptance in
full against real live database rows: "Cross-project target IDs,
unsupported connector and excessive permission fail server-side" --
tests/integration/test_ftf_04a01_target_application_connection.py.
Same real `services: postgres` container pattern as
dataset-source-connection-integration, plus the same real
from-source OpenBao build (this repo's interactive dev sandbox has
no container-registry egress; that evidence was instead produced
locally against a directly-installed PostgreSQL 16 and a locally-
built OpenBao binary -- see this task's docs/certifications/queue.md
entry).

## private-github-integration

FTF-04A31-P1: a real private GitHub repository through the Factory's own routes
(tests/integration/test_ftf_04a31_private_github.py): connection with an OpenBao secret
reference (04A01) -> listing reports private (04A03) -> the ref resolves the real commit
(04A04) -> the snapshot records the real commit and tree (04A05) -> nothing selected
automatically (04A18), against https://api.github.com with a read-only GitHub App
installation token minted in the run, live PostgreSQL 16 (sovra_app) and live OpenBao.
It runs only when the owner's GitHub App secrets exist; without them the step does not run
and the job says BLOCKED_EXTERNAL (tests/tasks/test_ftf_04a31.py proves the exit-2 path).

## argilla-identity-scope-integration

FTF-R006-P1b: real Postgres + real OpenBao proof for the Argilla review-scope/
reviewer-identity/workspace-membership store (Section 8-10/65/67/77.3-77.6/78.4/81) --
migration 0034 upgrade/downgrade/upgrade with one head; ENABLE+FORCE row-level security
and a non-allow-all tenant_isolation policy on all three new tables; SELECT/INSERT/UPDATE
only, no DELETE grant; real get_status health/unhealthy (FTF-R006-P1a's own client,
unchanged); real Argilla-role readback ('annotator'); real workspace-membership
convergence proven against the real server's own membership state (an unentitled
identity never added, a narrowed-away membership really removed); a real 8-thread
concurrent-create race on both ensure_review_scope and ensure_reviewer_identity; a
revoked identity refused for every further use; cross-tenant RLS and the
unauthorized-principal write/delete matrix; no real Argilla api_key value ever stored in
the database -- tests/integration/test_argilla_identity_scope.py. The Argilla-facing leg
runs against a real-socket, real-HTTP fake server implementing the exact pinned v2.8.0
surface (tests/tasks/argilla_test_support.py; see that file's own docstring for why --
the actual upstream argilla-server additionally requires a live OpenSearch/Elasticsearch
engine at startup for endpoints this task never calls, confirmed by a real `pip install`
attempt during this task's development). Same real `services: postgres` container
pattern as dataset-source-connection-integration, plus the same real from-source OpenBao
build (this repo's interactive dev sandbox has no container-registry egress; that
evidence was instead produced locally against a directly-installed PostgreSQL 16 and a
locally-built OpenBao binary -- see this task's docs/certifications/queue.md entry).

## argilla-real-server-integration

FTF-R006-P1b round 4 (Control plane's round-3 return, findings 3-4): runs the real
argilla-server on the owner-ruled stack -- OpenSearch 2.19.x (Apache-2.0, owner choice
2026-10-14) and Redis 7.2.x (the only line the licence ruling allows), plus the Argilla
worker, telemetry OFF -- from infra/docker/argilla/docker-compose.yml with CI-generated
bootstrap credentials, next to a real Postgres (Sovra's own, migrated) and a real OpenBao.
Two steps: (1) tests/integration/test_argilla_real_server.py (real server rejects a wrong or
missing key; FTF-R002 compute_health sees it) and (2) tests/integration/test_argilla_real_store.py,
which runs the review-scope / reviewer-identity / workspace-membership store against the real
server: annotator 403/404 across orgs and projects, narrowing, revoke, the revoke-vs-sync races
and a really stopped server (`docker stop`, never a dead port). test_argilla_real_server.py also probes the real
/status on this stack, so the old /version workaround is kept or dropped on evidence.

## argilla-review-export-integration

FTF-R006-P3: the approved immutable export (apps/api/app/reviews/review_export_store.py,
packages/integrations/argilla/export.py, migration 0046) on the REAL argilla-server v2.8.0
stack from infra/docker/argilla/docker-compose.yml, a real Postgres 16 (Sovra's own, migrated,
run as the restricted sovra_app role), the live SeaweedFS S3 API (the compose `s3` service,
booted by the test) and a real OpenBao built from the pinned commit --
tests/integration/test_argilla_review_export.py: approved responses read from the real
server become a new dataset version written only through the existing upload store and
verified in SeaweedFS, canonical (re-imported through the real JSONL importer), with reviewer
provenance on every record; idempotent replay, duplicate refusal and an 8-thread same-key
race; a revoked reviewer kept in the earlier export and excluded from later ones unless
re-approved; target / grant / Law 12 refusals against a real locked FTF-0519 manifest; a
really stopped server (`docker stop`), a record changed between read and write and a deleted
response leave a pending or failed export and no dataset; RLS / trigger / cross-tenant
refusals; and the P2 advisories (identity share-lock vs a concurrent revoke, real
record replacement, foreign record, discarded response, crash adoption).
Its own job (own Postgres service): the migration chain creates the cluster-wide sovra_app role.

## argilla-review-queue-integration

FTF-R006-P2: the review queue and concurrency-controlled responses
(apps/api/app/reviews/review_queue_store.py, packages/integrations/argilla/review_mapping.py,
migrations 0042/0043) on the REAL argilla-server v2.8.0 stack from
infra/docker/argilla/docker-compose.yml (OpenSearch 2.19.x, Redis 7.2.x, worker, telemetry
OFF, CI-generated bootstrap credentials), next to a real Postgres 16 (Sovra's own, migrated,
run as the restricted sovra_app role) and a real OpenBao built from the pinned commit --
tests/integration/test_argilla_review_queue.py: a queue built from a real dataset version;
sealed / split-locked / unclear / revoked-grant refusals writing nothing to PostgreSQL or
Argilla, the sealed canary absent from real records/search for the owner and every annotator;
idempotent replay, crash-resume and an 8-thread create race; responses written with the
reviewer's own OpenBao-resolved key; row_version under real SELECT ... FOR UPDATE (8-thread
race: one winner, one Argilla write); real Argilla-side edits and owner responses marked
drift; a really stopped server (`docker stop`) -> argilla_unavailable with the Factory row
unchanged; RLS / trigger / cross-tenant refusals; no API key in any table or audit row.
Its own job (own Postgres service) because the migration chain creates the cluster-wide
sovra_app role, so it cannot share a cluster with argilla-real-server-integration.

## target-source-snapshot-integration

FTF-04A07: real Postgres TargetSourceSnapshot evidence (Section
6.8B/7A.1-7A.3/9/45/65-67/77/81) -- two real organizations (org1 with
two real TargetApplicationConnection rows, org2 with one), a real
uvicorn server proving create/get/list, the organization_admin-only
RBAC boundary, the cross-tenant IDOR case, and this task's own full
negative_acceptance: a snapshot cannot be reassigned to another
repository (refused identically to missing whether the mismatch is
same-organization-different-connection or cross-tenant), a dirty
snapshot with no archive is refused, the real
ck_target_source_snapshots_dirty_requires_archive CHECK constraint
and the real self-referencing composite foreign key both catch a raw
INSERT that bypasses the ORM entirely, and sovra_app can neither
UPDATE nor DELETE a row directly (immutable by construction, a
stronger grant than FTF-04A01's own SELECT/INSERT/UPDATE). No
OpenBao needed -- this resource carries no credential. Same real
`services: postgres` container pattern as
model-version-schema-api-integration (this repo's interactive dev
sandbox has no container-registry egress; that evidence was instead
produced locally against a directly-installed PostgreSQL 16 -- see
this task's docs/certifications/queue.md entry).

## target-connection-project-scoping-integration

FTF-1504-F1: the 7 snapshot / candidate / selection handlers under
target-connections check that the connection belongs to the project in the path. On real
Postgres 16 with two projects in one organization and a second organization, through a
real uvicorn server as sovra_app: own project -> existing 200/201, another project of the
same organization or a random project id -> 404 not_found with nothing written, another
organization's admin -> 403 -- tests/integration/test_ftf_1504_f1_project_scoping.py.

## cross-project-body-refs-integration

FTF-1504-F2: an id sent in a request BODY that names a row of another project of the same
organization answers exactly like a never-issued id (404 not_found, same bytes, nothing
written) -- agent_manifest_id on POST evaluation-suites, target_source_snapshot_id on POST
manifests -- and a duplicate project name is a typed 409 project_name_conflict on POST and
PATCH, never an IntegrityError 500. Real Postgres 16, two projects in one organization and a
second organization, real uvicorn as sovra_app --
tests/integration/test_ftf_1504_f2_cross_project_refs.py.

## github-repository-listing-integration

FTF-04A03: real Postgres GitHub accessible-repository listing
evidence (Section 6.8A/7A.1-7A.2/9/45/65-67/77/81) -- two real
organizations (each with a real project), a real uvicorn server
proving the organization_admin-only RBAC boundary, the
cross-organization project-ID IDOR case (denied identically to
missing, no audit row for it), a real local HTTPS
`GET /installation/repositories`-shaped GitHub fixture (this repo's
interactive dev sandbox has no route to the public internet -- same
disclosed finding test_ftf_04a02.py/test_ftf_04a03_connector.py
already made), and this task's own real audit evidence: a
successful listing writes a real, queryable audit row whose details
never contain the raw credential, and a denied listing (a real
revoked-credential HTTP 401 from the fixture) writes its own
distinct audit action rather than silently vanishing on rollback (a
real defect this task's own test caught during development -- see
`github_repository_listing_crud.py`'s own module docstring). No
OpenBao needed -- this step never persists a credential. Same real
`services: postgres` container pattern as
target-source-snapshot-integration (this repo's interactive dev
sandbox has no container-registry egress; that evidence was instead
produced locally against a directly-installed PostgreSQL 16 -- see
this task's docs/certifications/queue.md entry).

## github-branch-ref-integration

FTF-04A04: real Postgres GitHub branch listing/ref-resolution
evidence (Section 6.8A/6.8B/7A.1-7A.2/9/45/65-67/77/81) -- two real
organizations (each with a real project), a real uvicorn server
proving the organization_admin-only RBAC boundary, the
cross-organization project-ID IDOR case (denied identically to
missing, no audit row for it), a real local HTTPS
`GET .../branches` / `GET .../commits/{ref}`-shaped GitHub fixture
(this repo's interactive dev sandbox has no route to the public
internet -- same disclosed finding test_ftf_04a03_connector.py/
test_ftf_04a04_connector.py already made), and this task's own real
negative_acceptance: the resolved commit SHA is proven to be the
fixture's real *current* tip, genuinely distinct from the branch
listing's own stale list-time SHA ("branch advancing between
list/read does not mix commits"), and an unknown ref is denied
(404) with its own distinct audit action rather than a fabricated
success. No OpenBao needed -- this step never persists a credential.
Same real `services: postgres` container pattern as
github-repository-listing-integration (this repo's interactive dev
sandbox has no container-registry egress; that evidence was instead
produced locally against a directly-installed PostgreSQL 16 -- see
this task's docs/certifications/queue.md entry).

## github-source-snapshot-integration

FTF-04A05: real Postgres GitHub source snapshot capture evidence
(Section 6.8B/7A.1-7A.2/9/45/65-67/77/81) -- two real organizations
(each with a real project and a real TargetApplicationConnection), a
real uvicorn server proving the organization_admin-only RBAC
boundary, a real local HTTPS `GET .../commits/{ref}` +
`GET .../git/commits/{sha}` + `GET .../git/trees/{tree_sha}?recursive=1`
-shaped GitHub fixture (this repo's interactive dev sandbox has no
route to the public internet -- same disclosed finding
test_ftf_04a04_connector.py/test_ftf_04a04_github_branch_ref.py
already made), this task's own real negative_acceptance (a
nonexistent project ID is denied even with a real, valid connection
ID -- proves the router's own project-authorization guard is
independently load-bearing; a cross-organization connection ID is
denied; a real truncated tree listing is refused, never persisted as
a partial snapshot), and a real, durable `TargetSourceSnapshot` row
read back fresh from Postgres, never merely trusted from the
response body. No OpenBao needed -- this step never persists a
credential. Same real `services: postgres` container pattern as
github-branch-ref-integration.

## component-bindings-integration

FTF-R002: real Postgres ComponentBinding/ComponentSyncOutbox evidence
(Section 39/45/65/70/77.1/77.3/77.5/77.6) -- two real organizations,
the organization_admin-only RBAC boundary, the cross-tenant IDOR
case, optimistic-version-conflict (409), a real health check against
a real local HTTP server (2xx -> healthy, 503 -> unhealthy, a real
closed port -> unhealthy, never a fabricated healthy), an idempotent
sync-outbox admit/replay/resolve/conflict cycle, the component-status
projection reporting an unconfigured component honestly, sovra_app's
own SELECT/INSERT/UPDATE-only grant (never DELETE), and a raw INSERT
bypassing the ORM entirely genuinely rejected by the real
ck_component_bindings_worker_package_no_endpoint CHECK constraint.
No OpenBao needed -- this resource carries no credential. Same real
`services: postgres` container pattern as
target-source-snapshot-integration (this repo's interactive dev
sandbox has no container-registry egress; that evidence was instead
produced locally against a directly-installed PostgreSQL 16 -- see
this task's docs/certifications/queue.md entry).

## connection-validation-integration

FTF-0203: real Postgres + real gateway connection-validation
evidence (Section 2-3/38/65/77/81) -- two real organizations, a
real uvicorn server proving the live `/validate` route end-to-end:
a real reachable+authorized local HTTPS gateway (connected, real
model_count, real management-enrichment available), a real
token-rejecting gateway (invalid_token, a distinct state, never
connected -- this task's own negative_acceptance), the
cross-organization IDOR case denied identically to missing (404),
and a revoked connection refused validation (409) --
tests/integration/test_ftf_0203_connection_validation.py. A real,
ephemeral CA this suite generates and installs into the runner's
own system trust store (removed again in `atexit`) so
`packages/security/outbound_guard.py`'s own unmodified
`ssl.create_default_context()` genuinely validates it -- ubuntu-
latest ships openssl/update-ca-certificates already, no extra
install step needed.

The secret backend here is a real local HTTP server implementing
exactly the OpenBao KV v2 read shape `secret_manager_integration.py`
(FTF-0202, already CERTIFIED, exercised here unmodified) actually
calls -- not the real OpenBao binary `secret-manager-integration`/
`dataset-source-connection-integration` build from source. FTF-0202's
own backend behavior is already independently proven there; this
task's own acceptance clause is about the gateway TLS/auth/
reachability dimension, not re-proving OpenBao, so a lighter, real
(never mocked) HTTP fixture is the right-sized proof here, disclosed
rather than silently reusing a heavier build for no added coverage.

## model-discovery-integration

FTF-0204: real Postgres + real gateway `/v1/models` discovery
evidence (Section 2-3/38/65/77/81) -- two real organizations, a
real uvicorn server proving the live `GET .../models` route
end-to-end: a real reachable+authorized local HTTPS gateway
(discovered, real credential-visible model IDs, real timestamp/
count/hash), a metadata-only name from `/model/info` never leaking
into the returned list (this task's own negative_acceptance), a
real token-rejecting gateway (invalid_token, no retained model
list -- "auth errors fail closed instead of retaining
permission"), the cross-organization IDOR case denied identically
to missing (404), and a revoked connection refused discovery
(409) -- tests/integration/test_ftf_0204_v1_models_discovery.py.
Same real-ephemeral-CA convention `connection-validation-
integration` immediately above already established.

## litellm-registration-capability-integration

FTF-1201: real Postgres + real gateway registration-capability
evidence (Section 3/38/45/66/77/81) -- two real organizations, a
real uvicorn server proving the live `GET .../registration-
capability` route end-to-end: a real gateway genuinely reporting a
`proxy_admin` role (management_capable, real observed_role), a
real gateway genuinely reporting the read-only `proxy_admin_viewer`
role (inference_only, never capable -- this task's own
negative_acceptance), the cross-organization IDOR case denied
identically to missing (404), and a revoked connection refused
capability detection (409) --
tests/integration/test_ftf_1201_registration_capability.py. Same
real-ephemeral-CA convention `connection-validation-integration`
above already established.

## litellm-real-proxy-integration

FTF-1201-F1 (reused by FTF-1006-P3): registration capability detection against a REAL
LiteLLM proxy. The proxy is a TEST SERVICE only: the organization's own gateway is never
deployed or pinned by the Factory (spec/component-maintenance.yaml); this job pins the
published image by digest so the proof is reproducible. The proxy keeps its models in its
own database on the job's Postgres, uses a master key generated for this run, and serves
TLS with a per-run CA the proof trusts through SSL_CERT_FILE
(tests/integration/litellm_proxy_harness.py). Keys of a proxy_admin, an internal_user and a
proxy_admin_viewer user, the master key, a deleted key and a stopped proxy each give their
typed capability state -- tests/integration/test_ftf_1201_f1_real_litellm.py -- and the
certified FTF-1201 route (real uvicorn, real Postgres through the app role) is re-run against
the same proxy: each state, 401 unauthenticated, 404 another organization, 409 revoked.

## dependency-scanning-integration

FTF-1506: real vulnerability-feed integration against OSV.dev's
public API (uv.lock + pnpm-lock.yaml, every real pinned PyPI/npm
dependency). Runs on GitHub Actions' hosted runner because it has
real internet egress; this repo's interactive dev sandbox's own
outbound-HTTPS proxy blocks api.osv.dev directly (confirmed: a
bare `curl` to it fails the CONNECT tunnel with a 403 from the
proxy itself, before ever reaching OSV.dev) -- the same class of
external-network gap already disclosed for FTF-0004's container-
registry pull above. Every no-network part of this task's own
logic (lockfile parsing, CVSS v3.1 scoring, policy-exception
validity) is proven separately, without live network, by the
`gate` job's own FTF-1506 step.

## discovered-agent-candidate-integration

FTF-04A17: real Postgres DiscoveredAgentCandidate evidence (Section
6.8C/7A.4/9/45/65-67/77/81) -- two real organizations (org1 with two
real TargetSourceSnapshot rows, org2 with one), a real uvicorn
server proving create/get/list(paginated), the organization_admin-
only RBAC boundary, the cross-tenant IDOR case, this task's own real
deduplication identity (a second candidate with the same
candidate_key on the SAME snapshot refused 409; the same key on a
genuinely different snapshot is not a duplicate), an out-of-range
confidence_score refused (400), cross-snapshot reassignment refused
identically to missing, the real
uq_discovered_agent_candidates_snapshot_id_candidate_key and
ck_discovered_agent_candidates_confidence_score_range constraints
both catching a raw INSERT that bypasses the ORM entirely, and
sovra_app can neither UPDATE nor DELETE a row directly (immutable by
construction, the same discipline FTF-04A07's own
target_source_snapshots already established). No OpenBao needed --
this resource carries no credential. Same real `services: postgres`
container pattern as target-source-snapshot-integration (this
repo's interactive dev sandbox has no container-registry egress for
a Docker Postgres image; that evidence was instead produced locally
against a directly-installed PostgreSQL 16 -- see this task's
docs/certifications/queue.md entry).

## agent-manifest-integration

FTF-04A19: real Postgres AgentManifest evidence (Section 6.8D/
7A.6-7A.7/9/45/65-67/77/81) -- two real organizations (org1 with two
real projects/connections/snapshots, org2 with one), a real uvicorn
server proving create/get/list/update-content/submit-for-review/
lock, the {workspace_admin, organization_admin}-write/wide-read RBAC
boundary, the cross-tenant IDOR case, a cross-project snapshot
mismatch refused (409), this task's own full negative_acceptance
("Locked manifest mutation or missing critical evidence/model/
runtime tuple blocks activation" -- locking without
agent_entrypoint_json/current_model_binding_json/
runtime_dependencies_json refused 409, editing/re-locking an
already-locked manifest refused 409), the real supersession
mechanic (locking a second manifest for the same project transitions
the first to superseded in the same transaction), the real
ck_agent_manifests_hash_iff_locked CHECK constraint and
ix_agent_manifests_project_id_locked partial unique index both
catching a raw INSERT that bypasses the ORM entirely, and sovra_app
can never DELETE a row directly. No OpenBao needed -- this resource
carries no credential. Same real `services: postgres` container
pattern as discovered-agent-candidate-integration (this repo's
interactive dev sandbox has no container-registry egress for a
Docker Postgres image; that evidence was instead produced locally
against a directly-installed PostgreSQL 16 -- see this task's
docs/certifications/queue.md entry).

## manifest-evidence-integration

FTF-04A20: real Postgres ManifestEvidence evidence (Section 6.8E/
7A.6-7A.7/9/45/65-67/77/81) -- one real organization pair, a real
draft AgentManifest seeded for org1's own project, a real uvicorn
server proving create/get/list, the {workspace_admin,
organization_admin}-write/wide-read RBAC boundary (reused directly
from FTF-04A19), the cross-tenant IDOR case, an unknown field_path
refused (400), a cross-snapshot repository_commit_sha refused (409
-- this task's own negative_acceptance "cross-snapshot evidence ...
rejected"), a real repo_file evidence create anchored to the
manifest's own real snapshot commit, a real user_input evidence
create with no repo provenance at all, a fabricated line ref on a
non-line-anchored type refused (400 -- "Fabricated line refs ...
rejected"), the real ck_manifest_evidence_file_path_iff_repo_cited
CHECK constraint catching a raw INSERT that bypasses the ORM
entirely, and sovra_app can never UPDATE or DELETE a row directly
(immutable once written). No OpenBao needed -- this resource
carries no credential. Same real `services: postgres` container
pattern as agent-manifest-integration (this repo's interactive dev
sandbox has no container-registry egress for a Docker Postgres
image; that evidence was instead produced locally against a
directly-installed PostgreSQL 16 -- see this task's
docs/certifications/queue.md entry).

## axolotl-training-adapter-integration

FTF-R003: the training worker's Axolotl adapter against the INSTALLED pinned release
(axolotl==0.21.1, the optional `axolotl` extra of workers/training; the default
`uv sync --all-packages` every other job runs never installs it or torch). P1: the config
compiler on a real FTF-0706/0707 prepared job -- pre-tokenized rows from the one FTF-0707
renderer, the config validated by Axolotl's own schema, the default-deny guard refusals.
`uv run --no-sync` keeps the extra's resolution fork exactly as installed.

## axolotl-network-denied-training-integration

FTF-R003-P3: the same real supervised Axolotl CPU run with every trainer child inside a
network namespace that has only loopback (`unshare -rn`). Its own job: the AppArmor sysctl
that allows an unprivileged user namespace on ubuntu-24.04 is set here and nowhere else.
`--require-network-denied` makes a host that still refuses the namespace FAIL (exit 1),
never a skip.

## adapter-package-integration

FTF-0715-P2: the final adapter package stored and registered on real services. The package
is built from a publication the real supervisor writes (the `axolotl` extra), stored in the
SeaweedFS S3 API (the compose `s3` service, booted by the test) with SSE-C through the
FTF-R017 S3Client, and registered on real PostgreSQL 16 as the restricted sovra_app role under
row-level security: one trainable_artifacts row and one factory_trained adapter model_versions
row in one transaction, tenant scope, the inherited license rule, idempotence, the audit
record, and nothing approved for serving. No migration.

## vllm-serving-adapter-integration

FTF-1003-P1: the serving configuration compiler against the INSTALLED pinned vLLM release
(vllm==0.34.0 in its own uv project and lock, workers/deploy/vllm_engine; the workspace
environment every other job syncs never installs it or torch). vLLM's own serve parser,
pre-load checks and engine-argument mapping run on every compiled form in the engine
interpreter with the compiled clean environment; the parser step fails closed on real engine
behaviour. Parse-only on a CPU runner: serving on a GPU is owed on real hardware
(docs/certifications/gpu-owed.md).

## lora-serving-integration

FTF-1004-P2: LoRA adapters served by the real serving controller entry, the adapter approval
gate read from real Postgres 16 as `sovra_app` (row-level security on): one answer for a
missing, other-project, other-organization, unassigned, revoked or unvalidated adapter; two
adapters ready through the real adapter probe, each route its own version's files; wrong
rank, wrong base, wrong template, a cross-tenant and a drifted adapter end with no record
and no lease. The compiled --lora-modules arguments go through the pinned release's own
parser (the engine environment is installed); the engine that answers is the stand-in
(it applies no weights): adapters on a GPU are owed on real hardware
(tests/integration/test_ftf_1004_p2_real_gpu.py, docs/certifications/gpu-owed.md).

## base-artifact-loading-integration

FTF-0706: the training worker's base artifact load against the live
SeaweedFS S3-API container -- a real versioned bucket, a small real
artifact (real tokenizer, config files and safetensors), FTF-0306
computing the approved digest from the live manifest, the worker
fetching every pinned version over the network, and the extra-object,
remote-code, pickle, deleted-version, digest-drift, wrong-credential and
unreachable-endpoint refusals before any dataset mount. Same real
container pattern as s3-minio-versioned-source-integration.

## base-model-revision-digest-resolver-integration

FTF-0306: real Postgres Base model revision/digest resolver
evidence -- reuses FTF-0301's own already-CERTIFIED
trainable_artifacts table/migration verbatim (no independent schema
change). This task adds no HTTP route (no live training/resume
caller exists anywhere in this repository yet, the same disclosed
"no live caller yet" precedent already accepted for FTF-0302/0303/
0304 themselves), so this suite drives the real
base_model_revision_digest_resolver.resolve_base_model_digest
composition directly against a real tenant-scoped session (no
uvicorn server) -- two real organizations, a real registered
local_filesystem artifact resolved for real (weights_digest
genuinely committed, visible from a brand-new session), mark-ready
succeeding once resolved, a real "load/resume" re-verification
against the now-ready row (never touching apply_edits again),
negative_acceptance proven with real drifted bytes on disk raising
DigestMismatchError and confirmed never persisted, and the
cross-organization IDOR case. Same real `services: postgres`
container pattern as trainable-artifact-schema-api-integration
(this repo's interactive dev sandbox has no container-registry
egress; that evidence was instead produced locally against a
directly-installed PostgreSQL 16 -- see this task's
docs/certifications/queue.md entry).

## database-api-trace-source-integration

FTF-0500C: real Postgres round-trip evidence for the database source
connector (Section 67.1's own "no user SQL or writes"/"repeatable
snapshot... statement timeout" acceptance, plus this task's own real
"lost watermark" negative_acceptance) --
tests/integration/test_ftf_0500c_database_api_trace_source.py. The
REST/agent-trace connector half and every identifier/config validator
are already proven, no DB required, by the `gate` job's own
"FTF-0500C negative-test proof" step
(tests/tasks/test_ftf_0500c.py) -- this job exists only for the
genuinely Postgres-specific mechanisms that suite cannot reach
without a live server: a real least-privileged SELECT-only role
whose write is denied by the database's own grants, this module's
own READ ONLY transaction mode independently blocking a write from a
role that otherwise has write privilege, and a real concurrent
delete genuinely losing a watermark mid-capture. The official
postgres image's own POSTGRES_USER becomes a real superuser in this
container, so this job's own test can CREATE ROLE/CREATE DATABASE a
real scratch database and two real least-privileged roles at
runtime, then drop them again -- same real `services: postgres`
container pattern as every prior integration job (this repo's
interactive dev sandbox has no container-registry egress for a
Docker Postgres image; that evidence was instead produced locally
against a directly-installed PostgreSQL 16 -- see this task's
docs/certifications/queue.md entry).

## evaluation-case-artifact-integration

FTF-0614-P1: evaluation case artifact references on real services -- the migration on real
Postgres (reversible by revision name, one head, RLS still forced, sovra_app SELECT+INSERT
only), raw output and tool trace written to the SeaweedFS S3 API (the compose `s3` service,
booted by the test) with SSE-C through the FTF-R017 S3Client, references and digests recorded
by the store under the tenant context, the database refusing foreign prefixes and malformed
references, and the engine-evidence view serving them only to permitted roles --
tests/integration/test_ftf_0614_p1_case_artifacts.py.

## evaluation-run-integration

FTF-R004-P5: migration 0041 (evaluation_runs + evaluation_case_results) on real Postgres --
RLS forced, SELECT+INSERT only for sovra_app, a real P3 run recorded through the composer and
the real store, the engine-evidence view on the real create_app() with real sessions,
cross-org / cross-project 404, owner-level tampering refused, final rows redacted --
tests/integration/test_ftf_r004_p5_evaluation_runs.py.

## evaluation-runaway-bounds-integration

FTF-0615 S5: the runaway bounds through the real worker entry into PostgreSQL -- every run
goes through `python -m workers.evaluation run-development-suite` with the real store and
the real artifact writer (PostgreSQL 16 as the app role, the SeaweedFS S3 API booted by the
test; no recording sink, no fake object store), and each case's stored row is read back
through the engine-evidence view: a tool loop and an assistant loop -> loop_detected /
model_fail; reads and polls around writes -> pass; failing retries up to the step limit;
the model-turn bound; a case that overruns its deadline -> timeout; a provider or
object-store failure mid-run -> blocked, nothing recorded --
tests/integration/test_ftf_0615_s5_runaway_bounds.py.

## evaluation-suite-integration

FTF-0601: real Postgres EvaluationSuite evidence (Section 23-30/69/
45/65-67/77/81) -- two real organizations (org1 with two real
projects/connections/snapshots/manifests, org2 for the cross-tenant
IDOR case), a real uvicorn server proving create/get/list/update/
lock, the {evaluator, workspace_admin, organization_admin}-write/
wide-read RBAC boundary, the cross-tenant IDOR case, this task's own
full negative_acceptance ("Wrong project/manifest, unversioned
grading logic and mixed train/final data grants rejected" -- a
'mixed' purpose value refused 400, grading_logic_version=0 refused
400, a manifest belonging to a different project refused 409, a
not-yet-locked manifest refused 409), Section 69.1's own creator/
reviewer independence rule for a final-purpose suite (self-review
refused 409, a distinct reviewer succeeds), a real per-project
incrementing version, editing/re-locking an already-locked suite
refused 409, the real ck_evaluation_suites_purpose and
ck_evaluation_suites_independent_final_reviewer CHECK constraints
both catching a raw INSERT that bypasses the ORM entirely, and
sovra_app can never DELETE a row directly. No OpenBao needed -- this
resource carries no credential. Same real `services: postgres`
container pattern as manifest-evidence-integration (this repo's
interactive dev sandbox has no container-registry egress for a
Docker Postgres image; that evidence was instead produced locally
against a directly-installed PostgreSQL 16 -- see this task's
docs/certifications/queue.md entry).

## organization-gateway-policy-integration

FTF-1206A: real Postgres organization-gateway-policy persistence
evidence (Section 3/6/38/65/66/71/77/81) -- two real organizations
each with a real workspace/project, a real upgrade/downgrade/upgrade
round-trip, the policy upsert-in-place (create then update, exactly
one row, each audited via a real FTF-0104 event), the append-only
route-change history (real, retrievable, ordered, both outcomes
audited), tenant isolation on the policy read (RLS, not an app-layer
filter), the cross-tenant/missing-project identical denial for
record_route_change, the restricted sovra_app GRANT surface (can
never UPDATE/DELETE route-change history, can never DELETE a policy
row), and the real jsonb_typeof(...) = 'array' CHECK rejecting a raw
non-array INSERT. No OpenBao needed -- this resource carries no
credential. Same real `services: postgres` container pattern as
evaluation-suite-integration (this repo's interactive dev sandbox has
no container-registry egress for a Docker Postgres image; that
evidence was instead produced locally against a directly-installed
PostgreSQL 16 -- see this task's docs/certifications/queue.md entry).

## external-provider-denial-integration

FTF-0908 r2: real Postgres proof that an external-provider denial is audited
durably -- under the real tenant_scoped_session the propagated
ExternalProviderDeniedError rolls the transaction back, so the denial audit
row must be committed before the error is raised. Exactly one content-free
`external_provider.denied` row per denial code, no row on allow, a
cross-tenant AuditContext rejected by row-level security, org2 unable to
read org1's rows -- tests/integration/test_ftf_0908_external_provider_denial.py.
Same real `services: postgres` pattern as organization-gateway-policy-integration.

## model-catalog-mapping-integration

FTF-0308-P1: real Postgres evidence for the alias -> trainable-artifact
mapping slice (migration 0022): upgrade/downgrade/upgrade, ENABLE+FORCE
RLS and a non-allow-all tenant policy, the three routes on a real uvicorn
server (first mapping v1 + change row + audit, remap v2, same-artifact
no-op, stale expected version 409, artifact not ready 409, foreign
artifact/connection identical 404, unlisted alias 409, discovery failure
503, the real default discover_models against an unreachable gateway),
require_current_mapping rejecting a superseded version, the restricted
sovra_app role unable to UPDATE/DELETE the append-only change log,
composite foreign keys, CHECKs and RESTRICT --
tests/integration/test_ftf_0308_p1_model_catalog_mapping.py. The
gateway's /v1/models answer comes through the router's discovery seam.

## model-capabilities-integration

FTF-0309-P1: real Postgres evidence for the training-capability read API:
the real mapping router + capability router on a real uvicorn server --
mapped ready artifact -> trainable, unmapped -> unknown, revoked connection
shown revoked and not dialed, foreign project/connection identical 404,
one discovery per GET, 503 on a non-discovered state and on the real
default discover_models, and no row written by a GET --
tests/integration/test_ftf_0309_p1_model_capabilities.py.

## capability-contract-integration

FTF-0310: real artifact, mapping and capability routers on a real uvicorn
server over PostgreSQL 16. Every shipped source type x artifact status x
license state x mapped/unmapped cell (72) has its capability, mapping and
change responses validated against the frozen 03 contract, trainable is
true only for a mapped, ready, license-approved artifact, an upstream-only
model and unresolvable names are never trainable, and a generated negative
table derived from the real responses is rejected --
tests/integration/test_ftf_0310_capability_contract.py.

## evaluation-case-integration

FTF-0602-P1: real Postgres evidence for EvaluationCase persistence
(migration 0023): upgrade/downgrade/upgrade, ENABLE+FORCE RLS and a
non-allow-all tenant policy, SELECT/INSERT/UPDATE and never DELETE for
the app role, the four routes on a real uvicorn server (import with
audit, all-or-nothing batches, duplicate keys, 500/501 rows, the 2 MiB
bound, the critical-oracle rule, final-suite 403s, locked-suite 409,
the suite row lock under a competing transaction, eight concurrent
imports of one key), cross-tenant 404s identical to a random id, raw
cross-tenant INSERT rejected by RLS, and every CHECK / unique key /
composite foreign key refusing a raw write --
tests/integration/test_ftf_0602_p1_evaluation_cases.py.

## evaluation-suite-lock-gate-integration

FTF-0603-F1: real Postgres evidence for the server-side suite lock gate
(migration 0039): single head and downgrade/upgrade round trip, ENABLE+
FORCE RLS and a non-allow-all tenant policy on
evaluation_suite_sample_plans, SELECT/INSERT only for the app role, the
assigned reviewer's direct POST /lock on an all-TBD suite refused for
each clause with the suite left draft, each clause alone refused and
turned into a lock by a fault injected into its guard (restored
byte-identical), a valid lock recording one plan row + hash + audit
event, cross-tenant reads/writes of a plan refused by RLS and grants,
and the CHECK / unique key / composite foreign key refusing raw writes --
tests/integration/test_ftf_0603_f1_suite_lock_gate.py.

## dataset-upload-integration

FTF-0501-P1: real Postgres evidence for dataset version + upload-session
persistence (migration 0024): upgrade/downgrade/upgrade with one head,
ENABLE+FORCE RLS and a non-allow-all tenant policy on both tables, the
app role's grants (no DELETE, no table UPDATE, column-limited session
UPDATE), the store lifecycle with every refusal writing nothing, raw
sovra_app SQL refused by the database (dataset on an open / rejected /
expired session, partial size, oversize, hash or content-type mismatch,
finalized after expiry, immutable declared values, a referenced
verified session frozen, raw cross-tenant INSERT, DELETE), and the two
read routes on a real uvicorn server (held-out hidden from
ml_engineer, 404 bodies identical to a random id, pagination, no
storage field in any response) --
tests/integration/test_ftf_0501_p1_dataset_uploads.py.

## direct-upload-routes-integration

FTF-0501: the real upload routes (build_direct_upload_router, as mounted in
apps/api/app/main.py) on a real uvicorn server, over PostgreSQL 16 as the
restricted sovra_app role, against the live SeaweedFS S3 API: happy path, wrong
hash, partial upload and resume, oversize part, wrong key, expiry, concurrent
finalize, cross-tenant access (HTTP and raw sovra_app SQL), content type from
the bytes (docx / junk declared XLSX), and role gating --
tests/integration/test_ftf_0501_routes_postgres_s3.py. The test boots the
compose `s3` service itself when nothing answers.

## resumable-upload-ui-real-api-integration

FTF-0501-UI round 2 (UI CHECKLIST f): the real resumable-upload component
(apps/web/components/dataset-factory/resumable_dataset_upload_ui.tsx, Vitest +
jsdom) against the real upload router on a real uvicorn server over PostgreSQL 16
as sovra_app and the live SeaweedFS S3 API, part size at S3's 5 MiB minimum:
multi-part upload and finalize, connection drop + reload + resume of ONLY the
missing parts, a foreign organization's path refused -- then an independent check
of the Datasets, sessions and stored objects --
tests/integration/test_ftf_0501_ui_real_api.py (spec:
apps/web/tests/real_api/ftf_0501_ui_real_api.realapi.ts).

## dataset-quality-ui-real-api-integration

FTF-0516 UI round 5 (UI CHECKLIST f): the real issue-resolution component
(apps/web/components/dataset-factory/dataset_issue_resolution_ui.tsx, Vitest + jsdom)
against the real build_dataset_quality_router on a real uvicorn server over PostgreSQL 16
as sovra_app: exclude with server before/after evidence, correct with an uppercase-typed
successor, waive 403 for ml_engineer and recorded for workspace_admin, a stale-view 409,
a lost response + another decision + identical retry (one row), a detector failure with
no control, a foreign dataset 404 -- then an independent check of the stored rows --
tests/integration/test_ftf_0516_ui_real_api.py (spec:
apps/web/tests/real_api/ftf_0516_ui_real_api.realapi.ts).

## dataset-report-ui-real-api-integration

FTF-0520-P1: the real dataset report (apps/web/components/dataset-factory/dataset_report_ui.tsx,
Vitest + jsdom) against the real dataset, upload-session, dataset-source, quality, mapping,
split-manifest, review-queue and review-export routers on a real uvicorn server over
PostgreSQL 16 as sovra_app, with real datasets, quality reports and a split proposal seeded
through the real stores: the database's counts and hashes on screen, a missing report pending
after reload, a revoked source Blocked, blocking issues Blocked with the stored counts,
ml_engineer's held-out 404 and hidden group count, a foreign dataset 404 -- then a check that
the report wrote nothing -- tests/integration/test_ftf_0520_ui_real_api.py
(spec: apps/web/tests/real_api/ftf_0520_ui_real_api.realapi.ts).

## web-live-build-integration

FTF-H029-P0-F1 (LIVE-APP-UNSTYLED): the REAL production build of apps/web -- `next build` +
`next start`, exactly as deployed -- driven in real Chromium, light and dark, on "/",
dataset-report and dataset-review: body font and colours from apps/web/styles/tokens.css
(imported by apps/web/pages/_app.tsx), primary and danger fills from the tokens and distinct
from the secondary, the token focus ring (>= 2 px, >= 3:1), the pre-rendered <html lang>
(apps/web/pages/_document.tsx), and "/" -> report (ar) -> review -> report staying Arabic.
A stub API on 127.0.0.1 serves the FTF-0520 fixtures (no service container needed).
Spec: apps/web/tests/live_build/styles.livebuild.ts (vitest.live-build.config.ts).

## my-role-integration

FTF-0520-P2a: GET .../projects/{project_id}/my-role (apps/api/app/auth/my_role_routes.py) on
the real path -- real uvicorn, the real session principal resolver (signed sovra_session
cookie), the real membership table through build_role_lookup, projects in two organizations,
PostgreSQL 16 as sovra_app with RLS: each of the six roles reads its own role; no membership,
foreign / missing organization, missing / foreign project and an org2 member on org1 are one
byte-identical 404; no cookie and a foreign-key cookie are 401; a revoked membership is the
404; a role change is read at request time; nothing is written --
tests/integration/test_ftf_0520_p2a_my_role.py.

## project-mandate-ui-real-api-integration

FTF-UX04 (UI CHECKLIST f): the real project form (FTF-0401) and requirements panel (FTF-0408)
(apps/web/components/project-mandate/*.tsx, Vitest + jsdom) against the real project, budget-policy
and critical-behavior-requirement routers on a real uvicorn server over PostgreSQL 16 as sovra_app:
create / save / clear-description / stale-409 / draft round trip / read-only role 403 / foreign
organization 404 / profile-relaxation 400 for the form, and the real /requirements view, budget
create + revise with exact amounts, a total below the reserved amount stopped before any request,
a stale revise 409, a read-only role 403 and a foreign project for the panel -- then an
independent check of the stored rows --
tests/integration/test_ftf_ux04_real_api.py (spec:
apps/web/tests/real_api/ftf_ux04_real_api.realapi.ts).

## model-import-ui-real-api-integration

FTF-H010-P5 UI (UI CHECKLIST f): the real import wizard
(apps/web/components/model-import/import_model_wizard_ui.tsx, Vitest + jsdom) against the real
model-import, model-version, artifact, project, LiteLLM connection and catalog routers on a real
uvicorn server over PostgreSQL 16 as sovra_app, with FTF-H010-P2's local TLS gateway and OpenBao
stand-ins and FTF-H010-P3's safetensors fixtures: endpoint success / echo mismatch / gateway
down, weights success / digest mismatch / revoked license / private_s3, adapter on a mismatched
base, role gating, a foreign project, reload mid-queue and a dropped POST response -- then an
independent check of the stored rows -- tests/integration/test_ftf_h010_p5_ui_real_api.py
(spec: apps/web/tests/real_api/ftf_h010_p5_ui_real_api.realapi.ts). The harness's
/__harness/advance stands in for the absent FTF-0801/H016 dispatcher and is labelled as such.

## dataset-mapping-ui-real-api-integration

FTF-H011-P4 UI (UI CHECKLIST f): the real dataset mapping wizard
(apps/web/components/dataset-factory/dataset_mapping_wizard_ui.tsx, Vitest + jsdom) against the
real FTF-0501 upload router and the real FTF-H011-P3 mapping router on a real uvicorn server
over PostgreSQL 16 as sovra_app and the live SeaweedFS S3 API: a windows-1256 ';' CSV with an
Arabic header on row 3 approved, JSONL tool calls with an unknown tool and an orphan id shown
rejected, no assistant in role_map (400), an unmapped raw role (approve 409), an
evaluation-only / narrowed grant (403) and a held-out dataset approved for its own purpose,
masked values for ml_engineer on a confidential source, a foreign dataset (404), storage
stopped (blocked) and a JSON container pointer -- then an independent check of the stored rows
and a canary scan -- tests/integration/test_ftf_h011_ui_real_api.py (spec:
apps/web/tests/real_api/ftf_h011_ui_real_api.realapi.ts). The harness's /__harness/* routes
stand in for an operator stopping the store or narrowing a grant and are labelled as such.

## model-roles-ui-real-api-integration

FTF-H010-P6 UI: the real model version panel
(apps/web/components/model-import/model_version_panel_ui.tsx, Vitest + jsdom) against the real
FTF-1001 model-version item route and the real FTF-H010-P4 roles / revoke / actions routes on a
real uvicorn server over PostgreSQL 16 as sovra_app: an endpoint with a trainable-looking ref and
a teacher role (endpoint_not_trainable), an adapter on its exact base (new run, no exact resume),
a revoked license, two admins racing for current_production (incumbent_exists), self-judging,
an ml_engineer's 403, an unvalidated FTF-1001 row, lost assign / revoke responses retried, and a
foreign version -- then an independent check of the stored rows --
tests/integration/test_ftf_h010_p6_ui_real_api.py
(spec: apps/web/tests/real_api/ftf_h010_p6_ui_real_api.realapi.ts).

## dataset-upload-hardening-integration

FTF-0501-P2: real Postgres evidence for migration 0025: a closed
(rejected / expired / verified) upload session cannot be reopened or
re-closed, a session cannot be inserted already verified / rejected /
expired, a created_at more than 60 seconds from the database clock is
refused in both directions (as sovra_app and as the migration owner),
the store lifecycle still works, and the same attacks succeed at
migration 0024 and under each injected fault --
tests/integration/test_ftf_0501_p2_dataset_upload_hardening.py.

## dataset-quality-issues-integration

FTF-0516-P1: real Postgres evidence for dataset quality report / issue /
resolution persistence (migration 0026): upgrade/downgrade/upgrade with one
head, ENABLE+FORCE RLS and a non-allow-all tenant policy on all three tables,
the app role's grants (no DELETE, no UPDATE on issues or resolutions, a
column-limited UPDATE on reports), the store over the real FTF-0508..0514
detector reports, raw sovra_app SQL refused by the database (wrong evidence
hash or flag, waiver of a blocking issue or by a role that may not waive,
resolution of a detector failure, before-evidence mismatch, successor of
another purpose or not later, unsorted or foreign positions, a second
decision, resolution_version +2, any other report column, raw cross-tenant
INSERT, DELETE), and the five routes on a real uvicorn server (every stable
code, idempotent replay, all-or-nothing, held-out hidden from ml_engineer,
one audit row per resolution, datasets untouched) --
tests/integration/test_ftf_0516_p1_quality_issues.py.

## dataset-split-manifest-integration

FTF-0519-P1: real Postgres evidence for immutable split manifests (migration 0030):
upgrade/downgrade/upgrade with one head, ENABLE+FORCE RLS and a non-allow-all tenant
policy on all four tables, the app role's grants (no DELETE, no UPDATE on a child, a
column-limited UPDATE on manifests), the store over real datasets / quality reports /
FTF-0517 allocation / FTF-0518 leakage reports (golden freeze with independently
recomputed role hashes, version on change, every refusal code writing nothing, approve /
reject, prior campaigns, the legacy three-split path), raw sovra_app SQL refused by the
database (an edited or deleted locked row, a lock without four roles or with a mismatched
count or a crossing group or a blocked report, a child insert after the lock, a held-out
record outside final, a role outside the frozen grant, heldout_test as a role, a version
gap, a legacy strategy without lineage, a cross-tenant INSERT) and training access that
never serves a development or final record and refuses a revoked or narrowed grant, a
changed quality report and any tampered row --
tests/integration/test_ftf_0519_p1_split_manifests.py.

## dataset-split-manifest-routes-integration

FTF-0519-P2: the four split-manifest routes on a real uvicorn server over the restricted
sovra_app role and a real Postgres 16 with the full migration chain (migration 0032
upgrade/downgrade/upgrade with one head; ENABLE+FORCE RLS and a non-allow-all policy on
dataset_split_manifest_requests; SELECT/INSERT only; raw sovra_app SQL refused for an
overwrite, a delete, a cross-tenant row, a malformed digest / action / key and an unknown
manifest): the 401/403/404/409 matrix, paging, the body-validation table, approve / reject
with the authenticated reviewer, the stored Idempotency-Key (replay, idempotency_key_reused,
a refused request leaves its key free, 12 concurrent identical requests, approve-vs-reject),
blocking / blocked / saturated / unreviewed / tampered / empty-role refusals writing nothing,
grant_changed after a revoked connection, held-out sources hidden from ml_engineer, and a
canary scan of every response body --
tests/integration/test_ftf_0519_routes_postgres.py.

## live-auth-path-integration

FTF-0103A: real OIDC login -> real API call. A real idpyoidc OpenID
Provider (FTF-0101's harness), the REAL app.main.create_app() served
by uvicorn and reading the session cookie plus the `memberships`
table through the restricted sovra_app role, and a real Postgres 16
with the full migration chain: 200 for an active member; 401 for no,
tampered, expired or logged-out sessions; 403 for a foreign org, an
insufficient role and a revoked membership; no body/header/query/
workspace-level path widens a role; sovra_app cannot write
memberships; no-context/foreign-context reads return 0 rows; WITH
CHECK is not fail-open -- tests/integration/
test_ftf_0103a_live_auth_path.py. Same real `services: postgres`
container pattern as organization-gateway-policy-integration (this
repo's interactive dev sandbox has no container-registry egress; that
evidence was instead produced locally against a directly-installed
PostgreSQL 16 -- see this task's submission file).

## network-policy-enforcement-integration

FTF-0902: real kind+Calico NetworkPolicy enforcement + negative-
acceptance evidence (Section 11-12/65.4/77.5) --
tests/integration/test_ftf_0902_network_policy_enforcement.py. Runs
on GitHub Actions' hosted runner because it has real container-
registry/package-mirror egress (kind node image, Calico manifest/
images) and a real Docker daemon this repo's interactive dev sandbox
does not have (same disclosed FTF-0004-precedent gap every other
Docker-dependent integration job in this file already carries).

Stands up two real, disposable single-node kind clusters in
sequence -- npt-baseline (node image kindest/node:v1.30.0, whose
bundled kindnet CNI does not enforce NetworkPolicy) and npt-enforcing
(node image kindest/node:v1.31.2, default CNI disabled, Calico
v3.28.2 installed instead) -- applies the identical rendered
packages.security.network_policy_templates manifest to both, and
proves by real TCP probe exit code (never a YAML/string assertion)
that the same policy is a no-op on the nonenforcing cluster (this
task's own negative_acceptance: "NetworkPolicy YAML on a
nonenforcing cluster is not a pass") and genuinely blocks/allows
real traffic on the enforcing one. See that script's own module
docstring for the disclosed, non-fabricated scope narrowing on the
cloud-metadata and IPv6 sub-scenarios, and for the full root-cause
correction history (two earlier misdiagnoses, each tested for real
and falsified, before landing on the actual cause below).

The `kind` *binary* is pinned to v0.23.0, but that pin alone is not
the fix: kind ships its default CNI (kindnet) inside the *node
image*, not the binary. A kindest/node:v1.31.2 image is built by kind
>=0.24, whose bundled kindnet enforces NetworkPolicy by default
regardless of which kind binary created the cluster -- confirmed by
real CI evidence on PR #402 (kind v0.23.0 genuinely installed and
used, baseline cluster still enforced identically). The real fix is
the node-image split: npt-baseline explicitly uses
kindest/node:v1.30.0 (the node image kind v0.23.0 itself defaults to,
the last image line whose kindnet does not enforce NetworkPolicy),
independent of the kind binary version. The test script's own
self-checking methodology (probe `denied` before AND after the
policy is applied on the baseline cluster) proves this directly on
every run rather than trusting the image choice alone -- see
docs/spec-matrix.yaml's FTF-0902 entry and docs/certifications/
queue.md for the full evidence trail.

## provisioning-security-integration

FTF-0805: provisioning security policies proven on real kind clusters built by FTF-0902's
own bootstrap (tests/integration/test_ftf_0902_network_policy_enforcement.py, imported):
the worker's real `provisioning-security admit` command must ADMIT a fully configured
namespace on kind+Calico with every denial probe refused/blocked and both positive controls
passing, and turn RED naming the control when the NetworkPolicy is removed, the namespace is
relabelled to privileged Pod Security, cluster-admin is bound to the job ServiceAccount, the
ResourceQuota is removed, the SA token automounts, the allowed endpoint is dead or the
cluster is unreachable. On kindnet (no NetworkPolicy enforcement) the same healthy namespace
is BLOCKED with exactly egress_probe_escaped. Same pinned kind/kubectl as
network-policy-enforcement-integration.

## candidate-selection-integration

FTF-04A18: real Postgres candidate-selection + persisted-audit
evidence (Section 6.8C/6.24/7A.5/45/65-67/77/81) -- one real
organization with a connection, a real superseded snapshot and its
real replacement (supersedes_snapshot_id genuinely set, FTF-04A07's
own real field), one candidate under each, a second organization
for the cross-tenant IDOR case, a real uvicorn server proving the
organization_admin-only RBAC boundary, the cross-tenant IDOR case, a
real stale-snapshot refusal (409) with zero AuditEvent rows left
behind, a missing-candidate refusal (404), a real successful
selection (201) cross-checked against a fresh Postgres read of the
real AuditEvent row it wrote (never only the response body), and a
real grant-surface proof that sovra_app cannot UPDATE
discovered_agent_candidates.discovery_status directly -- confirming
this task's own "no new mutable column, audit row is the real
persistence" design is a real database guarantee, not merely an
omitted route. No OpenBao needed -- this resource carries no
credential. Same real `services: postgres` container pattern as
discovered-agent-candidate-integration (this repo's interactive dev
sandbox has no container-registry egress for a Docker Postgres
image; that evidence was instead produced locally against a
directly-installed PostgreSQL 16 -- see this task's
docs/certifications/queue.md entry).

## dataset-import-source-integration

FTF-0502-P1: the dataset source reader (apps/api/app/datasets/dataset_object_source.py)
over PostgreSQL 16 as the restricted sovra_app role and the live SeaweedFS S3 API:
datasets made by the real FTF-0501-P1 store functions, streamed bytes hashing to
Dataset.verified_sha256, foreign-org / foreign-project / missing / hidden held-out
datasets all the same DatasetNotFoundError, raw sovra_app SQL under another tenant
seeing and planting nothing, exactly one GET of the session key and no LIST, and a
truncated object or a mid-stream stop of S3 ending in blocked/source_unavailable --
tests/integration/test_ftf_0502_p1_dataset_source_postgres_s3.py. The test boots the
compose `s3` service itself when nothing answers.

## dataset-mapping-p7-integration

FTF-H011-P7: grouped, label-mapped and XLSX dataset mappings stored, previewed and approved
(migration 0045, apps/api/app/datasets/dataset_mapping_store.py) over PostgreSQL 16 as the
restricted sovra_app role: upgrade/downgrade/upgrade with one head; the importer CHECK admits
xlsx; ENABLE+FORCE RLS, the one tenant policy and no DELETE kept; the XLSX worksheet listing,
an XLSX proposal and approval with a reuse only on an unchanged header; a grouped CSV mapping
with a label map proposed, previewed with every source row of each group and approved; a
changed label map's approval under the old digest refused preview_changed; raw sovra_app SQL
refused by the new CHECKs; the other tenant reads and writes none of it; downgrade fails
closed while an XLSX row exists -- tests/integration/test_ftf_h011_p7_postgres.py.

## dataset-mapping-preview-integration

FTF-H011-P1: the dataset mapping probe/preview service
(apps/api/app/datasets/dataset_mapping_service.py) over PostgreSQL 16 as the restricted
sovra_app role and the live SeaweedFS S3 API, through the real FTF-0501 upload routes and
the FTF-0502-P1 dataset source reader: a real JSONL dataset previews with its own real raw
rows (masked / revealed correctly), foreign-org / foreign-project / missing / hidden
held-out datasets all the same DatasetNotFoundError, a revoked connection denies a new
preview before any storage call, a real CSV dataset's headers and rows round-trip through
the probe and the preview alike, and a storage outage ends blocked/source_unavailable,
never a raised exception -- tests/integration/test_ftf_h011_p1_mapping_preview_postgres_s3.py.
The test boots the compose `s3` service itself when nothing answers.

## dataset-mapping-store-integration

FTF-H011-P2: dataset mapping persistence (migration 0035, apps/api/app/datasets/
dataset_mapping_store.py) over PostgreSQL 16 as the restricted sovra_app role:
upgrade/downgrade/upgrade with one head; ENABLE+FORCE RLS and a non-allow-all tenant
policy; no DELETE and a column-limited UPDATE; the store over real datasets and the real
preview service (golden proposal with an independently recomputed mapping digest, version
on change, an unchanged re-proposal writing nothing, every refusal code writing nothing,
approval with the approver from the actor and only the sha256 of the ignored keys, reject,
resolve with a tabular reuse only on an unchanged header and tool set), and raw sovra_app
SQL refused by the database (an edited approved row, an approval outside the dataset's
purpose or the frozen grant, a row inserted as approved, a version gap, a superseded
approval, malformed hashes, content-like counts and a cross-tenant INSERT) --
tests/integration/test_ftf_h011_p2_dataset_mappings.py.

## dataset-mapping-routes-integration

FTF-H011-P3: the dataset mapping routes (apps/api/app/datasets/dataset_mapping_routes.py,
migration 0038 dataset_mapping_requests) on a real uvicorn server over PostgreSQL 16 as the
restricted sovra_app role and the live SeaweedFS S3 API, with datasets uploaded through the
real FTF-0501 routes: upgrade/downgrade/upgrade with one head; ENABLE+FORCE RLS and a
non-allow-all tenant policy; SELECT/INSERT only; raw sovra_app SQL refused; probe, preview,
propose, get, list, approve and reject over real Arabic JSONL / windows-1256 CSV / JSON
container datasets with an independent DB check of the approver, purpose, mapping digest, stored
Idempotency-Key and rationale; unmapped critical roles / tool ids, evaluation-only and narrowed
grants; masking by role and connection classification; foreign and hidden held-out datasets;
12 concurrent identical proposals, 8 identical approvals and approve-vs-reject; a same-size
overwrite (source_changed) and an unreachable store (storage_unavailable); no object key, bucket
or credential in any response -- tests/integration/test_ftf_h011_routes_postgres_s3.py.
The test boots the compose `s3` service itself when nothing answers.

## model-import-integration

FTF-H010-P1: real Postgres evidence for the model import fields +
import-validation jobs slice (migration 0027): upgrade/downgrade/upgrade,
ENABLE+FORCE RLS and a non-allow-all tenant policy on model_import_jobs,
the enqueue/list/get routes on a real uvicorn server (every origin
enqueues queued, external_endpoint+artifact and imported_adapter-with-
no-base refused 400, a foreign/missing parent or artifact 404, viewer
403), cross-tenant/cross-project 404s identical to missing, the
restricted sovra_app role's column-limited UPDATE (state/failure_code/
updated_at only, never requested_origin) and no DELETE, RLS rejecting a
raw cross-tenant INSERT, and the FTF-1001 regression proof: its own
already-certified ModelVersion creation keeps working completely
unchanged, with the new origin/adapter_only/external_provider_model_ref
columns correctly auto-derived, plus the two new structural CHECK
constraints refusing a raw bypass INSERT --
tests/integration/test_ftf_h010_p1_model_import.py.

## training-estimate-integration

FTF-0703-P1: the training estimate on the REAL create_app() over PostgreSQL 16 as sovra_app,
through the live FTF-0103A auth path: no profile and the real BLOCKED profile of this
GPU-less runner (BLOCKED_EXTERNAL with the FTF-0705 code), an AUTO experiment resolved from
the worker-recorded inputs estimated equal to FTF-0806's estimate_compute over the stored
rows, unverified / expired rates, unknown VRAM, a reservation changing the inputs digest,
changed AUTO hardware, roles, identical 404s and cross-organization isolation; nothing
written -- tests/integration/test_ftf_0703_estimate.py.

## training-experiment-store-integration

FTF-0701-P2: real Postgres evidence for the training_experiments persistence slice
(migration 0040): upgrade/downgrade/upgrade, SELECT+INSERT-only grant, ENABLE+FORCE RLS and
the tenant_isolation policy, the held-out consistency CHECK and the BEFORE INSERT guard on raw
INSERTs as sovra_app, and the store (create / replay / versions / reads / integrity) over
fixtures built through the certified FTF-0519/0403/0301/0305/0500 APIs, with code and
database faults that must each turn their scenario RED.

## training-experiment-routes-integration

FTF-0701-P3: the three training/experiments operations on the REAL create_app() over
PostgreSQL 16 as sovra_app, through the live FTF-0103A auth path (signed session cookie,
database membership lookup, require_role): the 6-role truth table, 201/200/409 idempotency,
every request-reachable refusal code with its status, held-out refusal with an independent
count, identical 404s for missing / foreign / sibling-project ids, and schema-valid bodies.

## training-preflight-calibration-integration

FTF-0703-P2: migration 0053 (training_preflight_calibrations) on real Postgres -- upgrade,
downgrade to 0052 by name, upgrade, one head; RLS forced, SELECT + INSERT only, the guard and
immutability; the REAL preflight-calibration entry BLOCKED_EXTERNAL on this GPU-less runner;
the worker flow on a SIMULATED GPU (scripted FTF-0705 profile and preflight report, real
artifact verification and recording); the live estimate route measured / stale; isolation --
tests/integration/test_ftf_0703_p2_calibrations.py.

## training-prepare-integration

FTF-R003-P5b: `training-job prepare` then `training-job run` through the worker's own entry
point on real PostgreSQL 16 as sovra_app, with the dataset bytes read from the live
SeaweedFS S3 API (the compose `s3` service, booted by the proof) and the real pinned
Axolotl on CPU (the `axolotl` extra): the locked manifest's records are what is mounted and
trained on; Law 12 and scope refusals before anything is mounted; a fault after the first
beat leaves nothing -- tests/integration/test_ftf_r003_p5b_prepare_run.py. The fast half
(tests/tasks/test_ftf_r003_p5b.py) runs here too: the compile needs the extra.

## model-import-validation-integration

FTF-H010-P2: real Postgres + a real local TLS gateway for the import-validation activity
(migration 0031): upgrade/downgrade/upgrade over a legacy P1 row, the 5x5 transition matrix,
column grants and RLS, database faults (including a re-claim exactly at lease expiry), the
routes and the claim / fence / validate activity over a real gateway and OpenBao stand-in
(success, outage table, alias exactness, missing header, resolved-model echo missing or
naming another model, a connection revoked while the gateway is called, takeover, no lock
held across a call) and the META-LEAK markers --
tests/integration/test_ftf_h010_p2_import_validation.py.

## model-weights-import-integration

FTF-H010-P3: real Postgres for the full-weight and adapter import validation activities over
a real approved-root directory of tiny safetensors fixtures: the real P1 job CRUD and P2
claim, a weights job and an adapter job on that exact parent (every ModelVersion CHECK as
sovra_app), each failure code, fencing on the real trigger, the terminal artifact re-read,
no transaction or job lock held while files are read, tenant isolation and the META-LEAK
markers -- tests/integration/test_ftf_h010_p3_weights_import.py.

## model-role-assignment-integration

FTF-H010-P4: real Postgres for model role assignments (migration 0036) and the roles and
actions routes as the restricted sovra_app role: the 5 roles x 4 version kinds x 6
organization roles truth table, the strict body table, idempotent replay, concurrent
current_production / same-role / judge-vs-candidate posts, the self-judging trigger in both
orders, revoke and the column-limited UPDATE grant, cross-tenant 404 and RLS, the META-LEAK
markers, the actions decisions over real rows (revoked license, adapter base failures,
endpoint ref variants) and rolled-back database faults --
tests/integration/test_ftf_h010_p4_model_roles.py.

## staging-record-integration

FTF-1008-P1: migration 0073 (deployment_stagings) on real PostgreSQL 16 as the restricted
sovra_app role -- a staging copies its deployment's and binding's identity, moves only along
created -> staging -> qualified | failed | blocked and qualified -> withdrawn, never holds an
approval, canary or production state, one live staging per deployment, identity immutable,
no DELETE, row-level security forced, references inside the organization; each listed fault
turns its probe red -- tests/integration/test_ftf_1008_p1_staging_record.py.

## csv-import-integration

FTF-0504: the CSV importer (workers/data/csv_importer.py) over PostgreSQL 16 as the
restricted sovra_app role and the live SeaweedFS S3 API, through the real FTF-0501 upload
routes and the FTF-0502-P1 dataset source reader: a text/csv dataset streamed from the
bucket imports every record exactly (Arabic, leading zeros, formula text, multiline CRLF),
a non-CSV dataset is refused before one storage call, foreign / missing / hidden held-out
datasets read alike, a truncated object and a mid-stream S3 stop end blocked, and nothing
planted in the content or headers leaks into a report, locator or log record --
tests/integration/test_ftf_0504_csv_import_postgres_s3.py. The test boots the compose
`s3` service itself when nothing answers.

## xlsx-import-integration

FTF-0505: the XLSX importer (workers/data/xlsx_importer.py, workers/data/ooxml_safety.py) over
PostgreSQL 16 as the restricted sovra_app role and the live SeaweedFS S3 API, through the real
FTF-0501 upload routes and the FTF-0502-P1 dataset source reader: a workbook streamed from the
bucket imports every record exactly (Arabic, leading-zero text cells, formula-looking text, CR /
LF inside cells, shared and inline strings) and rejects formula / error rows at their own sheet
rows, a non-XLSX dataset is refused before one storage call, foreign / missing / hidden held-out
datasets read alike, workbooks the upload routes accept but that carry a macro part, an external
link, strict OOXML, an Excel 4 macro sheet, a decompression bomb or an oversize shared-strings
table are refused from the live bytes, a truncated object and a mid-stream S3 stop end blocked,
and nothing planted in the cells, headers, sheet name or part names leaks into a report,
locator or log record -- tests/integration/test_ftf_0505_xlsx_import_postgres_s3.py. The test
boots the compose `s3` service itself when nothing answers.

## jsonl-import-integration

FTF-0502: the JSONL importer (workers/data/jsonl_importer.py) over PostgreSQL 16 as the
restricted sovra_app role and the live SeaweedFS S3 API, through the real FTF-0501 upload
routes and the FTF-0502-P1 dataset source reader: an application/jsonl dataset streamed
from the bucket imports every good line exactly (Arabic, leading zeros, formula text, CRLF,
a leading BOM) and gives every bad line its own code and line locator, a non-JSONL dataset
is refused before one storage call, foreign / missing / hidden held-out datasets read
alike, a truncated object and a mid-stream S3 stop end blocked, damaged storage ends
failed/source_changed, and nothing planted in the content or keys leaks into a report,
locator or log record -- tests/integration/test_ftf_0502_jsonl_import_postgres_s3.py. The
test boots the compose `s3` service itself when nothing answers.

## json-import-integration

FTF-0503: the JSON importer (workers/data/json_importer.py) over PostgreSQL 16 as the
restricted sovra_app role and the live SeaweedFS S3 API, through the real FTF-0501 upload
routes and the FTF-0502-P1 dataset source reader: an application/json dataset streamed
from the bucket imports every record exactly (Arabic, leading zeros, formula text, escaped
CR/LF, brackets and colons inside strings, an ignored top-level value), a non-JSON dataset
is refused before one storage call, foreign / missing / hidden held-out datasets read
alike, damaged storage ends fatal invalid_encoding / json_malformed at a byte offset or
failed/source_changed, a truncated object and a mid-stream S3 stop end blocked (with a
control import that completes), and nothing planted in a record or an ignored value leaks
into a report, locator or log record -- tests/integration/test_ftf_0503_json_import_postgres_s3.py.
The test boots the compose `s3` service itself when nothing answers.

## egress-verification-integration

FTF-0906: the pure egress verifier (packages/security/egress_capture_verification.py)
combined with real loopback sockets, no database -- an allowed plaintext HTTP sink and an
allowed TLS sink (behind a real byte-for-byte recording relay, so its own capture is
genuine ciphertext -- proving a packet capture alone cannot show absence of leakage), a
denied non-allowlisted sink and a denied cloud-metadata address, a real direct-socket
enforcement bypass, and a real FTF-0904-independent canary leak caught in a log.
tests/integration/test_ftf_0906_egress_verification.py generates and installs its own
ephemeral CA (ubuntu-latest ships openssl/update-ca-certificates/sudo already, same
convention as connection-validation-integration/FTF-H005 above).

## private-data-path-integration

FTF-H027-P1: measured process-scope egress evidence for the declared private boundary
(packages/security/privacy_boundary.py) over real sockets -- allowed IPv4/IPv6/DNS-named
internal endpoints and a verified-TLS judge whose decrypted bytes are inspected behind a
ciphertext-recording relay; a TLS name mismatch refused; denied undeclared, external-judge,
IPv4-mapped, rebinding and cloud-metadata destinations that each have a real listener
(metadata addresses are added to lo; 169.254.169.254 itself is never bound, it is the
runner VM's own IMDS); content telemetry refused; log/error-path/artifact stores scanned;
verdicts from FTF-0906 verify_egress. Uses sudo for /etc/hosts, a test CA and two lo
addresses, all restored at exit. A missing prerequisite FAILS the job, never skips it.

## temporal-history-integration

FTF-H027-P2: real Temporal history inspection (Section 12) against the pinned
temporalio/auto-setup image (same digest as infra/docker/docker-compose.yml) on a pinned
Postgres 16. No Temporal SDK (none is in uv.lock): every call goes through the frontend
HTTP API via the FTF-H027-P1 boundary_fetch on the declared history surface. A clean
workflow's real history and visibility listing are audited and canary-scanned; a codec
refusal leaves no workflow; a raw bypass is caught by the scan and the audit. A server that
never becomes ready FAILS the job, never skips it.

## private-boundary-cluster-integration

FTF-H027-P3a: the private boundary enforced by a real CNI (Section 12). One disposable
dual-stack kind cluster with Calico (same pins as network-policy-enforcement-integration,
Calico patched for IPv6). A boundary declaring one in-cluster store is loaded through
load_private_boundary, rendered by render_boundary_policies and applied; every probe runs
before (must be reachable) and after (declared store only; undeclared port, IPv6, other
pods, a non-kube-dns resolver, the API server and metadata denied; no token). A cluster
that never becomes ready FAILS the job, never skips it.

## development-suite-import-integration

FTF-1704: real Postgres evidence that the 300 generated development
cases import through the real evaluation-case routes under the restricted
app role (201), list back with their 21 family group keys, critical flags
and grader types, keep the certified graders' reference-passes /
violation-fails result after the database round trip, refuse a critical
case altered to exact_match (400 critical_oracle_not_independent, nothing
inserted), leave the final-purpose suite empty and return the same 404 to
another tenant as to a random id --
tests/integration/test_ftf_1704_development_suite_import.py.

## device-lease-integration

FTF-0803-P2: migration 0043 (compute_device_leases) on real Postgres -- RLS forced, SELECT +
INSERT and a column-level UPDATE (state, released_at) only for sovra_app, the REAL provider
leasing through the real SqlLeaseStore (replay, holder conflict, cross-organization
exclusivity and isolation, release replay, strictly increasing fencing epochs), real
concurrency (8 holders -> one lease; one holder x 8 -> one lease), tampering refused for
sovra_app and the owner, and the real worker entry as a subprocess --
tests/integration/test_ftf_0803_p2_device_leases.py.

## worker-heartbeat-integration

FTF-0802: the heartbeat migration (compute_lease_heartbeats) on real Postgres -- upgrade,
downgrade to its parent by name, upgrade, one head with its revision on the chain; RLS forced,
SELECT + INSERT and a column-level UPDATE only, no DELETE, the guard trigger; signed beats of
real (simulated-GPU) device leases accepted with the database's expiry; replayed, tampered,
other-key, other-epoch, other-worker and cross-tenant beats refused; raw SQL cannot stretch
an expiry or revive a lease; the real CLI reap-expired through FTF-0808 verified termination;
the replacement lease fenced from the old worker; the beat / reap race at the expiry
boundary -- tests/integration/test_ftf_0802_heartbeat.py.

## zero-egress-judge-integration

FTF-0617: real Postgres proof of the zero-egress judge policy's database half --
the profile in force read through execute_tenant_scoped (org x project x job truth
table, a raw-SQL-weakened project row, foreign project identical to missing), the
tenant's own connection row (revoked / foreign refused), and the real FTF-0103A
lookup_org_role for the approver and reviewer role tables (all six roles, revoked,
foreign-org and workspace-scoped memberships), plus a private-judge plan and a
verdict end to end against the local TLS gateway -- and no row written by the policy --
tests/integration/test_ftf_0617_zero_egress_judge.py.
Same real `services: postgres` pattern as external-provider-denial-integration.

## zero-egress-qualification-integration

FTF-0909: one zero-egress qualification report generated from a real run of the probes
CI can run -- the FTF-0902 kind+Calico NetworkPolicy enforcement script and the FTF-0906
loopback-socket egress verification script (each writes the evidence of what it actually
observed into SOVRA_ZERO_EGRESS_EVIDENCE_DIR, with its raw log), then the real entry point
`python -m app.services.zero_egress_qualification --run-denial-probes` (FTF-0907/0908
decision functions) -- and tests/integration/test_ftf_0909_zero_egress_report.py re-hashes
every evidence reference in the report. Probes CI cannot run (cluster IPv6/DNS, real cloud
metadata, GPU images, the owner's gateway key, workflow history) are reported not_run, so
the verdict is not_qualified by design. Same kind/kubectl pins as
network-policy-enforcement-integration.

## idor-suite-integration

FTF-1504: the live IDOR matrix -- two real organizations with two projects each and one
organization-level member per role, the real create_app() on uvicorn through the
restricted sovra_app role, every registered route-verb driven with own / foreign-org /
foreign-project / never-issued ids for every role its guard admits plus one it refuses,
each cell compared against the missing response AND a before/after digest of every
table and of the object store; the S3 layer against the live SeaweedFS fixture (the
script boots the compose `s3` service itself, as the FTF-0501 jobs do); then five real
protections broken in-process, each required RED -- tests/security/idor_live.py. Same
real `services: postgres` pattern as rbac-idor-security-integration.

## inspect-target-bridge-integration

FTF-R004-P3: the pinned inspect_ai (model-less) runs a locked development suite read
through the tenant-scoped case store as sovra_app on real Postgres, through the native
FTF-04A26 adapter over the real FTF-1702 tool backend: draft/final suites refused before any
case row is read, cross-tenant refusal and side effect observed in the backend, local
private log with matching sha256, 0 outbound attempts --
tests/integration/test_inspect_target_bridge.py.

## internal-placement-integration

FTF-R008-P1a: the INTERNAL_COMPACT placement (infra/internal/compose.yaml) built and booted
for real -- shared Postgres with one database/role/limit per component, SeaweedFS with one
identity per component, OpenBao in server mode (sealed), MLflow with its auth app, Redis with
an ACL user, OpenSearch with its security plugin and TLS, Argilla, Temporal with mutual TLS --
every store refusing no credential and a wrong one, each identity held to its scope, no port
published, and the dependency inventory equal to what compose runs --
tests/integration/test_internal_placement.py. Every secret is generated in the test run.

## internal-production-integration

FTF-R008-P2a: the INTERNAL_PRODUCTION placement (infra/internal/helm/), a Helm chart (Section
71.1 "version-pinned Docker/Helm deployment profiles"). Helm is pinned by version and
checksum; nothing is pulled from a chart repository. `helm template` output is checked
statically (images by digest, >=2 API/web replicas with a PDB, FTF-0803's exact-value pod
rules, TLS-only listeners, no key material outside TLS Secrets, in-cluster SANs only,
default-deny NetworkPolicy, the private boundary), every check shown RED by a fault; then
the chart is installed on a three-node kind cluster with Calico and the provided-store
stand-ins, and plaintext is refused on every link -- tests/integration/test_internal_production.py.

## ci-verdict

THE result to read for "CI is green" (merge-on-green, certification, Control plane).
Fails on any failed or cancelled job, on any skipped job without a documented exemption
(scripts/ci_policy.py skip_exemption: *-integration on a tracker-only change set;
mutation-gate/relay-policy on non-[relay] PRs; since 2026-12-09 the workflow itself never
skips mutation-gate on a pull request, so that exemption is only reached by the nightly
and manual runs, and narrowing it in the script is owed), and on any job missing from `needs`
below (tests/unit/test_ci_policy.py also fails the gate if a job is left out). Writes an
evidence record bound to merge candidate, head, base, workflow hash, change-set hash,
runner image and every job result. Base-branch copy of the policy script.
!cancelled(): runs after failed/skipped/timed-out jobs (a job timeout is judged here as
a non-pass), but not in a run superseded by the concurrency group -- that run has no
verdict at all, so it can never be read as a pass.
