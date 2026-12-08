# GPU capacity runbook (FTF-1808)

For the operator who must decide whether a training job can run, on which GPU, at what cost, and
what to do when the answer is no. Release 1 sections 18-20, 51-55, 64, 70.2-70.3 and 77; CAP-15.

This page does not hold capacity, quota or price numbers. Every number you act on is read live,
at the moment you decide, from the command or route named in its step below. The product computes
it from measured inventory, the stored budget policy and the dated cost profile. A number copied
into a ticket or a chat is already stale: read it again.

`tests/documentation/test_ftf_1808.py` keeps this page true to the code on main:
- every command in the `runbook-steps` block below parses with the real `python -m workers.training`
  parser;
- every route is mounted on the real API;
- every field you are told to read exists on the real result;
- every code each branch ends in is in the real closed code set;
- every flag quoted next to a command is a flag of that command on the real parser;
- the sweeper's health words and GPU-check states are the ones the sweeper really produces;
- the branches for "no GPU", "a BYOC cluster without GPU capacity", "over budget" and "stop-lag
  headroom unknown", the exit codes and the sweeper's health are driven against the real code.

Nothing on this page is proven on real NVIDIA hardware or a real cloud yet: what a real GPU must
still show is listed in `docs/certifications/gpu-owed.md`.

## What this runbook never does

- Insufficient GPU is an external blocker (`BLOCKED_EXTERNAL`, or BLOCKED with the provider's
  code). It is never permission to substitute fake training, a simulated GPU, a CPU run or a
  placeholder model artifact (CLAUDE.md Laws 11 and 17).
- It is never an operator alternative to use the simulated-GPU profile kept for pre-release evidence
  (`docs/certifications/gpu-owed.md`). A production deployment refuses it.
- The declared scale of a job is never reduced unnoticed. A smaller workload is a new experiment
  config with a new `config_sha256`, followed by a new estimate and a new paid-start verdict. Never
  edit a job, a lease or a reservation in place to fit what is free.
- An estimate is never a commitment. A paid start is admitted only by the paid-start verdict below.
  Nothing on this page lets an operator override a blocked verdict.

## 1. Measure capacity

**Local NVIDIA host.** Run `python -m workers.training compute-inventory --min-free-storage-gb
<GIB>` on the worker host (FTF-0803).
- When the host qualifies, the answer is AVAILABLE with `devices`. Read each device's
  `memory_total_bytes`, `memory_free_bytes` and `qualified`.
- When it does not qualify, the answer is BLOCKED with the failing probe's `code`. With
  `blocked_external: true` the host has no usable NVIDIA GPU stack: that is the "no GPU" branch.

**Bring-your-own Kubernetes cluster.** Run `byoc-kubernetes validate` for the tenant's context and
namespace (FTF-0804).
- `gpu_pool` lists each GPU node's `allocatable_gpus`, `product`, `memory_mib`, readiness and
  taints, and each NVIDIA device plugin's readiness, as the cluster reports them.
- `byoc-kubernetes estimate` sizes one experiment on that live pool for a declared `--gpu-count`.

**Who holds the GPUs now.** On a local host, `device-lease status` reads one lease's `state`,
`device_uuid` and `fencing_epoch` from the durable lease table (FTF-0803-P2). A device that holds
an active lease is not free, whatever `nvidia-smi` shows.

**Quota.** Sections 59 and 64 name quota as its own alternative, next to capacity and budget.
Release 1 has no separate quota source to read. What exists is this:
- A tenant namespace must carry a Kubernetes ResourceQuota. Admission (`byoc-kubernetes validate`
  and `submit`) blocks a namespace without one with the finding `resource_quota_missing`.
- Sovra does not read the quota's remaining GPU headroom. The cluster enforces the quota, not
  Sovra, and Sovra never raises or bypasses it.
- The money quota is the project's budget policy (section 2): its headroom feeds the paid-start
  verdict.
- No cloud-provider quota exists in Release 1, because no managed-cloud provider is built.

## 2. Size the workload and get the paid-start verdict

`POST /api/v1/organizations/{organization_id}/projects/{project_id}/training/estimate` (FTF-0703;
Section 70.3) estimates one saved experiment from stored inputs only. These are the experiment
config, the recorded hardware profile and token statistics, the project's budget policy and the
named dated cost profile. For each device it returns the `estimate` itself (memory fit, duration,
cost range, and the budget comparison under `budget`) and that device's own `paid_start`.

The admission verdict is the top-level `paid_start`, which the route also writes to the audit log:
- A paid start is admitted only when `paid_start.allowed` is true, and only on a device listed in
  `paid_start.allowed_device_uuids`.
- `paid_start.reasons` lists why the whole estimate is refused: the inputs changed since the
  estimate the caller decided on, or no unexpired hardware profile is recorded
  (`hardware_profile_unavailable`, with the estimate itself BLOCKED).
- Each device's `devices[].paid_start.reasons` lists why that device is refused.
- Send the `inputs_sha256` you decided on back as `expected_inputs_sha256`. If any stored input
  changed since, the verdict is refused with `estimate_inputs_changed`.

`compute-estimate` on the worker host and `byoc-kubernetes estimate` give the same FTF-0806
numbers for a local device or for a cluster pool. They size the job; they are not the verdict.

The project's budget policy is read through
`GET /api/v1/organizations/{organization_id}/projects/{project_id}/budget-policy` (FTF-0403). Its
`total_amount`, `reserved_amount` and `available_amount` are the figures the verdict compared
against.

Today every paid start is blocked with `stop_lag_headroom_unknown`. Section 70.3 reserves the
worst case plus stop-lag headroom, and the control that measures that headroom (FTF-H018) is not
built yet. Treat it as a hard stop, not a warning. No operator action admits a paid start before
FTF-H018 lands.

## 3. Run, settle and clean up

- **Exit codes.** Every command on this page exits `0` when its answer is not a refusal (an
  available inventory, a lease, a PENDING or SETTLED cost, a CLEARED cleanup), `2` on a usage
  error, and `3` when its answer is BLOCKED, REFUSED or RECONCILIATION_REQUIRED.
- **Run.** Submit locally with `device-lease provision` (an exclusive device lease for one holder),
  or on a cluster with `byoc-kubernetes submit`. A submit is admitted only after the namespace
  passes its live security controls.
- **Settle.** `compute-cost` (FTF-0807) reports the actual cost of one lease. It is SETTLED only when
  no pending reason remains: the termination is verified, the lifetime is closed, no charge is open,
  and the invoice is final wherever one is required and not below the accrual. Otherwise it is
  PENDING, listing every
  `pending_reasons` entry. Read `variance_to_estimate` against the estimate above. It is never a
  promise. `unbounded_pending` is true while the amount itself can still grow (lifetime open,
  termination unverified, open pending charge); `outstanding` is then a floor, not what is left to
  pay.
  `compute-cost` calls the provider's `get_cost`; both providers are built with the cost reader on the same `SOVRA_DATABASE_URL` as the lease store (none configured: BLOCKED `cost_store_not_configured`). A BYOC cost also needs `--context` and `--namespace`. A refusal of the store (an unknown lease, a different profile) is BLOCKED with its code. Add `--record` to append the reconciled cost to the actual-cost ledger (FTF-0807-P2). The first
  record binds the lease to the `--cost-profile-id` and `--gpu-count` you name; afterwards both come
  from that binding and naming a different one is refused (`cost_binding_mismatch`). A BLOCKED cost
  (its `code` is printed) writes nothing. Recording the same reconciliation again adds
  nothing, a SETTLED entry is final, and a late or partial bill stays PENDING with its outstanding
  charge. The lease's latest recorded accrual is a floor that no later reconciliation (no facts, a stale
  meter, a final invoice below it) undercuts; a final invoice below it stays PENDING
  (`invoice_below_accrual`). Real provider invoices are BLOCKED_EXTERNAL: pass the meter and invoice you hold in
  `--facts`; none is invented.
- **Clean up.** `device-lease terminate-verified` or `byoc-kubernetes terminate-verified` stops the
  compute, verifies nothing remains, and keeps a durable record (FTF-0808). A cleanup that cannot be
  verified stays RECONCILIATION_REQUIRED with its pending charge open. Re-drive it with
  `device-lease reconcile` or `byoc-kubernetes reconcile`; never close it by hand. Every cleanup names the lease's fencing epoch
  (`--fencing-epoch`, FTF-0802-F1): a local lease's is the `fencing_epoch` that `device-lease
  status` reads (or that `provision` reported); a BYOC Job's is the `fencing_epoch` its `submit`
  reported. A cleanup at any other epoch, or by another holder, is refused (`stale_epoch`,
  `lease_holder_mismatch`) and stops nothing: a newer lease on that device or Job is never
  touched. A local cleanup also kills and verifies the lease's trainer and needs this host's
  `nvidia-smi` to list the device with no compute process on it; anything it cannot verify stays
  RECONCILIATION_REQUIRED.
- **A lease that never beat.** A local cleanup of a never-beaten lease with no recorded trainer is
  blocked until the lease is past its first-beat window plus one heartbeat interval of grace, on the
  database's clock. The window is the lease's own `first_beat_seconds`,
  fixed when it was acquired from the acquiring worker's `SOVRA_HEARTBEAT_EXPIRY_SECONDS`; the grace
  is the server's `SOVRA_HEARTBEAT_INTERVAL_SECONDS`; both are counted from the `acquired_at` that
  `device-lease status` reads. Until then the cleanup stays RECONCILIATION_REQUIRED with
  `termination_blocked`, which does not say why: wait out the window, then run `device-lease
  reconcile`.
- **Orphan sweeper.** The `orphan-sweeper` service sweeps local leases on a fixed interval. Each
  pass claims never-beaten leases and re-drives the open local records of the organizations it is
  configured with (TERMINATING or RECONCILIATION_REQUIRED, for example left by a pass or a cleanup
  killed before CLEARED) through the same verified path, which releases a lease only once this
  host's `nvidia-smi` shows its device free. In the shipped compact placement the sweeper has no
  `nvidia-smi` and no view of the host's processes, so every local cleanup it starts is blocked
  (`termination_blocked`; the result does not say why): the lease is held, its record stays
  RECONCILIATION_REQUIRED and the service reads `sweeper attention`. That holds until the FTF-R008-P2 worker placement exists.
  The operator's move is on the GPU host: read the lease's `holder_ref` and `fencing_epoch` with
  `device-lease status`, then run `device-lease terminate-verified` or `device-lease reconcile`
  there with `--holder-ref` and `--fencing-epoch`.
- **Sweeper health.** A record the sweeper cannot clear raises a `sweeper_alert`, the pass needs
  attention and the service turns unhealthy: its health check prints `sweeper attention` for
  unresolved work and `sweeper blocked` for a sweeper that cannot work. A compute process on a
  device no swept lease holds is alerted but leaves the service healthy. A last pass older than
  `LIVENESS_STALE_FACTOR` intervals prints `sweeper stale`, and a missing or garbled liveness file
  prints `sweeper unreadable`. Each pass line reports `gpu_processes.check`: `checked`, `BLOCKED_EXTERNAL` (this
  host has no NVIDIA tool, as in the compact placement), `inventory_unreadable` or
  `lease_store_unavailable` (either makes the pass BLOCKED), or `not_run` (nothing to check). A
  pass that runs longer than `PASS_DEADLINE_FACTOR` intervals writes one `pass_overrun` alert to
  stderr and exits, and the restart policy applies. Coverage limits: a host sweeps only the organizations listed in its
  SOVRA_SWEEP_ORGANIZATIONS, so an organization not listed for any host is not swept. The
  deployment must set that list; an empty list is unhealthy by design.

## 4. Decision branches

Each branch ends in a state the product itself returns. The operator's move is in the last
column; none of the moves substitutes fake capacity or lowers the declared scale in place.

| Branch | Read from | Ends in | Operator move |
|---|---|---|---|
| No usable NVIDIA GPU on the host | `compute-inventory` | `BLOCKED_EXTERNAL` (`nvidia_smi_not_found`, `gpu_absent`, `driver_not_loaded`) | Escalate for hardware; pick another qualified host or a validated cluster |
| Every qualified device busy or too small | `device-lease provision` | REFUSED (`no_device_with_capacity`, `device_busy`) | Wait for a verified release, or size a new experiment and re-estimate |
| The namespace has no ResourceQuota | `byoc-kubernetes validate` / `submit` | BLOCKED (`admission_blocked` with the finding `resource_quota_missing`) | The cluster owner adds the quota; Sovra never runs an unquoted namespace |
| The cluster has no GPU capacity for the job | `byoc-kubernetes submit` / `estimate` | `BLOCKED_EXTERNAL` (`gpu_capacity_unavailable`) | Another validated cluster or namespace, or wait; never a CPU fallback |
| The model does not fit the device | estimate route | paid start blocked (`memory_does_not_fit`, `memory_fit_unknown`) | A device that fits, or a new experiment config and a new estimate |
| Over budget | estimate route + budget policy | paid start blocked (`budget_headroom_exceeded`, `job_max_cost_exceeded`, `budget_headroom_unknown`, `job_max_cost_unknown`) | The budget owner changes the policy through its route (audited), or a new experiment and a new estimate |
| Stop-lag headroom unknown | estimate route | paid start blocked (`stop_lag_headroom_unknown`) | None until FTF-H018; no override exists |
| The inputs changed since the estimate | estimate route | paid start blocked (`estimate_inputs_changed`, `config_inputs_changed`) | Re-run the estimate and decide on the new one |
| No hardware profile is recorded | estimate route | BLOCKED (`hardware_profile_unavailable`) | Re-run `compute-inventory` on the worker so a fresh profile is recorded, then re-estimate |
| The cost inputs are not usable | `compute-cost` | BLOCKED (`rate_profile_unavailable`, `rate_profile_expired`, `rate_profile_not_yet_effective`, `currency_mismatch`, `invoice_invalid`) | Fix the cost profile or the invoice record; no amount is reported meanwhile |
| Cost not settled | `compute-cost` | PENDING (`pending_reasons`: `invoice_missing`, `invoice_not_final`, `invoice_below_accrual`, `termination_unverified`, `lifetime_open`, `pending_charges_open`) | Wait for the invoice and the verified termination; the amount stays outstanding |
| Cleanup not verified | `terminate-verified` / `reconcile` | RECONCILIATION_REQUIRED (`attempts_exhausted`, `deadline_exceeded`, `termination_refused`, `termination_blocked`, `reconciliation_record_unwritten`) | `reconcile` until CLEARED; the pending charge stays open meanwhile |
| A local cleanup cannot verify the device free | `device-lease terminate-verified` / `device-lease reconcile` | RECONCILIATION_REQUIRED (`termination_blocked`; the result does not say why) | Check the lease's `acquired_at` with `device-lease status` against its first-beat window, and the host's `nvidia-smi` for the device; wait out the window, or run the cleanup on the GPU host where `nvidia-smi` lists the device; then `device-lease reconcile` |
| The sweeper reads `sweeper attention` | the sweeper's health check and pass line | unhealthy (`health` ATTENTION) | Find the open record in the pass line's `terminations` and reconcile it on the GPU host with `device-lease reconcile` |
| The sweeper reads `sweeper blocked` | the sweeper's health check and its `sweeper_alert` events | unhealthy (`health` BLOCKED) | Fix the configuration, the store or the probe the alert names; the pass stays BLOCKED until then |
| The sweeper reads `sweeper stale` or `sweeper unreadable` | the sweeper's health check | unhealthy | The process is frozen or has written no pass; the restart policy restarts a sweeper that exited, not a frozen one: restart the service |

## 5. Measured alternatives

When a branch blocks, these are the only alternatives. Each is measured again before it is used:
- another qualified device from the same live inventory;
- another host whose `compute-inventory` answers AVAILABLE;
- another tenant cluster or namespace whose `byoc-kubernetes validate` answers AVAILABLE and whose
  `gpu_pool` shows a ready, schedulable node with enough `allocatable_gpus` and a ready device
  plugin (AVAILABLE alone does not mean there is GPU room);
- a budget-policy change made by the budget owner through the budget-policy route;
- a smaller workload declared as a new experiment config, with a new `config_sha256`, a new
  estimate and a new paid-start verdict. The old verdict's inputs no longer match
  (`estimate_inputs_changed`), so it cannot be reused.

It is not an alternative to lower a job's declared GPU count, epochs, sequence length or records in
place, outside a new experiment config and a new estimate.

## Machine-readable steps

The block below is what the proof reads. `argv` follows `python -m workers.training`; a value in
angle brackets stands for the operator's own id or input. `reads` are fields of the
step's real result. A branch's `codes` must belong to its `code_set` in the code.

```runbook-steps
steps:
  - id: local_capacity
    kind: cli
    argv: [compute-inventory, --min-free-storage-gb, "<GIB>"]
    source: workers/training/local_nvidia_provider.py::LocalNvidiaProvider
    results:
      - workers/training/local_nvidia_provider.py::ComputeInventory
      - workers/training/local_nvidia_provider.py::ProviderBlocked
    reads: [status, devices, code, blocked_external]
  - id: byoc_capacity
    kind: cli
    argv: [byoc-kubernetes, validate, --context, "<CONTEXT>", --namespace, "<NAMESPACE>", --organization-id, "<ORG>", --project-id, "<PROJECT>", --service-account, "<SERVICE_ACCOUNT>", --probe-image, "<IMAGE>", --allowed-egress, "<HOST:PORT>", --denied-egress, "<HOST:PORT>", --job-label, "<KEY=VALUE>"]
    source: workers/training/byoc_kubernetes_provider.py::BYOCKubernetesProvider
    results:
      - workers/training/byoc_kubernetes_provider.py::KubernetesClusterValidation
      - workers/training/byoc_kubernetes_provider.py::KubernetesJobBlocked
    reads: [status, gpu_pool, kube_system_uid, code, findings]
  - id: byoc_estimate
    kind: cli
    argv: [byoc-kubernetes, estimate, --context, "<CONTEXT>", --namespace, "<NAMESPACE>", --organization-id, "<ORG>", --project-id, "<PROJECT>", --experiment-id, "<EXPERIMENT>", --cost-profile-id, "<COST_PROFILE>", --gpu-count, "<GPUS>"]
    source: workers/training/compute_estimation.py::estimate_on_device
    results:
      - workers/training/compute_estimation.py::ComputeEstimate
      - workers/training/compute_estimation.py::BlockedEstimate
      - workers/training/byoc_kubernetes_provider.py::KubernetesJobBlocked
    reads: [memory_fit, duration, cost_min, cost_max, budget, code]
  - id: lease_state
    kind: cli
    argv: [device-lease, status, --organization-id, "<ORG>", --lease-id, "<LEASE>"]
    source: workers/training/local_nvidia_provider.py::LocalNvidiaProvider
    results:
      - workers/training/local_nvidia_provider.py::ComputeStatus
      - workers/training/local_nvidia_provider.py::LeaseRefused
    reads: [state, holder_ref, device_uuid, fencing_epoch, code]
  - id: lease_provision
    kind: cli
    argv: [device-lease, provision, --organization-id, "<ORG>", --holder-ref, "<HOLDER>", --min-vram-gb, "<GIB>", --min-free-storage-gb, "<GIB>"]
    source: workers/training/local_nvidia_provider.py::LocalNvidiaProvider
    results:
      - workers/training/local_nvidia_provider.py::ComputeLease
      - workers/training/local_nvidia_provider.py::LeaseRefused
      - workers/training/local_nvidia_provider.py::ProviderBlocked
    reads: [lease_id, device_uuid, fencing_epoch, code]
  - id: paid_start_verdict
    kind: route
    method: POST
    path: /api/v1/organizations/{organization_id}/projects/{project_id}/training/estimate
    source: apps/api/app/training/training_estimate.py::estimate_training
    reads: [paid_start.allowed, paid_start.allowed_device_uuids, paid_start.reasons, devices.paid_start.reasons, devices.estimate.budget, devices.estimate.memory_fit, inputs_sha256, status, blocked]
  - id: budget_policy
    kind: route
    method: GET
    path: /api/v1/organizations/{organization_id}/projects/{project_id}/budget-policy
    source: apps/api/app/budget/budget_policy_routes.py::build_budget_policy_router
    reads: [total_amount, reserved_amount, available_amount, currency]
  - id: local_estimate
    kind: cli
    argv: [compute-estimate, --organization-id, "<ORG>", --project-id, "<PROJECT>", --experiment-id, "<EXPERIMENT>", --cost-profile-id, "<COST_PROFILE>", --device-uuid, "<DEVICE_UUID>", --min-free-storage-gb, "<GIB>"]
    source: workers/training/compute_estimation.py::estimate_on_device
    results:
      - workers/training/compute_estimation.py::ComputeEstimate
      - workers/training/compute_estimation.py::BlockedEstimate
    reads: [memory_fit, duration, cost_min, cost_max, budget, code]
  - id: byoc_submit
    kind: cli
    argv: [byoc-kubernetes, submit, --context, "<CONTEXT>", --namespace, "<NAMESPACE>", --organization-id, "<ORG>", --project-id, "<PROJECT>", --service-account, "<SERVICE_ACCOUNT>", --probe-image, "<IMAGE>", --allowed-egress, "<HOST:PORT>", --denied-egress, "<HOST:PORT>", --job-label, "<KEY=VALUE>", --holder-ref, "<HOLDER>", --image, "<IMAGE>", --command-json, "<JSON_ARRAY>", --cpu-millicores, "<MILLICORES>", --memory-mib, "<MIB>", --ephemeral-storage-mib, "<MIB>", --gpu-count, "<GPUS>", --active-deadline-seconds, "<SECONDS>"]
    source: workers/training/byoc_kubernetes_provider.py::BYOCKubernetesProvider
    results:
      - workers/training/byoc_kubernetes_provider.py::KubernetesJobLease
      - workers/training/byoc_kubernetes_provider.py::KubernetesJobBlocked
      - workers/training/byoc_kubernetes_provider.py::KubernetesJobRefused
    reads: [lease_id, gpu_count, fencing_epoch, code]
  - id: actual_cost
    kind: cli
    argv: [compute-cost, --provider, "<PROVIDER>", --organization-id, "<ORG>", --project-id, "<PROJECT>", --job-id, "<JOB>", --lease-id, "<LEASE>", --cost-profile-id, "<COST_PROFILE>"]
    source: workers/training/actual_compute_cost.py::ActualCost
    results:
      - workers/training/actual_compute_cost.py::ActualCost
      - workers/training/actual_compute_cost.py::BlockedCost
    reads: [status, pending_reasons, settled_cost, outstanding, variance_to_estimate, code]
  - id: actual_cost_record
    kind: cli
    argv: [compute-cost, --provider, "<PROVIDER>", --organization-id, "<ORG>", --project-id, "<PROJECT>", --job-id, "<JOB>", --lease-id, "<LEASE>", --cost-profile-id, "<COST_PROFILE>", --gpu-count, "<GPUS>", --facts, "<FACTS_JSON>", --record]
    source: workers/training/actual_compute_cost.py::ActualCost
    results:
      - workers/training/actual_compute_cost.py::ActualCost
      - workers/training/actual_compute_cost.py::BlockedCost
    reads: [status, pending_reasons, settled_cost, outstanding, code]
  - id: local_cleanup
    kind: cli
    argv: [device-lease, terminate-verified, --organization-id, "<ORG>", --project-id, "<PROJECT>", --job-id, "<JOB>", --lease-id, "<LEASE>", --holder-ref, "<HOLDER>", --fencing-epoch, "<EPOCH>"]
    source: workers/training/verified_termination.py::terminate_and_verify
    results:
      - workers/training/verified_termination.py::TerminationResult
    reads: [status, code, pending_charges_open, record]
  - id: local_reconcile
    kind: cli
    argv: [device-lease, reconcile, --organization-id, "<ORG>", --key, "<RECORD_KEY>", --holder-ref, "<HOLDER>", --fencing-epoch, "<EPOCH>"]
    source: workers/training/verified_termination.py::terminate_and_verify
    results:
      - workers/training/verified_termination.py::TerminationResult
    reads: [status, code, pending_charges_open]
  - id: byoc_cleanup
    kind: cli
    argv: [byoc-kubernetes, terminate-verified, --context, "<CONTEXT>", --namespace, "<NAMESPACE>", --organization-id, "<ORG>", --project-id, "<PROJECT>", --job-id, "<JOB>", --lease-id, "<LEASE>", --fencing-epoch, "<EPOCH>"]
    source: workers/training/verified_termination.py::terminate_and_verify
    results:
      - workers/training/verified_termination.py::TerminationResult
    reads: [status, code, pending_charges_open, record]
  - id: reconcile
    kind: cli
    argv: [byoc-kubernetes, reconcile, --context, "<CONTEXT>", --namespace, "<NAMESPACE>", --organization-id, "<ORG>", --project-id, "<PROJECT>", --key, "<RECORD_KEY>", --fencing-epoch, "<EPOCH>"]
    source: workers/training/verified_termination.py::terminate_and_verify
    results:
      - workers/training/verified_termination.py::TerminationResult
    reads: [status, code, pending_charges_open]
branches:
  - id: no_gpu
    step: local_capacity
    terminal: BLOCKED_EXTERNAL
    code_set: workers/training/nvidia_environment_validation.py::_NO_GPU_CODES
    codes: [nvidia_smi_not_found, gpu_absent, driver_not_loaded]
  - id: device_busy_or_small
    step: lease_provision
    terminal: REFUSED
    code_set: workers/training/local_nvidia_provider.py::LEASE_REFUSAL_CODES
    codes: [no_device_with_capacity, device_busy]
  - id: byoc_no_capacity
    step: byoc_submit
    terminal: BLOCKED_EXTERNAL
    code_set: workers/training/byoc_kubernetes_provider.py::BLOCKED_CODES
    codes: [gpu_capacity_unavailable]
  - id: quota_missing
    step: byoc_capacity
    terminal: BLOCKED
    code_set: workers/training/provisioning_security_policies.py::FINDING_CODES
    codes: [resource_quota_missing]
  - id: memory_does_not_fit
    step: paid_start_verdict
    terminal: PAID_START_BLOCKED
    code_set: apps/api/app/training/training_estimate.py::PAID_START_REASONS
    codes: [memory_does_not_fit, memory_fit_unknown]
  - id: over_budget
    step: paid_start_verdict
    terminal: PAID_START_BLOCKED
    code_set: apps/api/app/training/training_estimate.py::PAID_START_REASONS
    codes: [budget_headroom_exceeded, job_max_cost_exceeded, budget_headroom_unknown, job_max_cost_unknown]
  - id: stop_lag_unknown
    step: paid_start_verdict
    terminal: PAID_START_BLOCKED
    code_set: apps/api/app/training/training_estimate.py::PAID_START_REASONS
    codes: [stop_lag_headroom_unknown]
  - id: inputs_changed
    step: paid_start_verdict
    terminal: PAID_START_BLOCKED
    code_set: apps/api/app/training/training_estimate.py::PAID_START_REASONS
    codes: [estimate_inputs_changed, config_inputs_changed]
  - id: hardware_unavailable
    step: paid_start_verdict
    terminal: BLOCKED
    code_set: apps/api/app/training/training_estimate.py::HARDWARE_PROFILE_UNAVAILABLE
    codes: [hardware_profile_unavailable]
  - id: cost_blocked
    step: actual_cost
    terminal: BLOCKED
    code_set: workers/training/actual_compute_cost.py::BLOCKED_CODES
    codes: [rate_profile_unavailable, rate_profile_expired, rate_profile_not_yet_effective, currency_mismatch, invoice_invalid]
  - id: cost_pending
    step: actual_cost
    terminal: PENDING
    code_set: workers/training/actual_compute_cost.py::PENDING_REASONS
    codes: [invoice_missing, invoice_not_final, invoice_below_accrual, termination_unverified, lifetime_open, pending_charges_open]
  - id: cleanup_unverified
    step: byoc_cleanup
    terminal: RECONCILIATION_REQUIRED
    code_set: workers/training/verified_termination.py::RECONCILIATION_CODES
    codes: [attempts_exhausted, deadline_exceeded, termination_refused, termination_blocked, reconciliation_record_unwritten]
  - id: local_cleanup_blocked
    step: local_cleanup
    terminal: RECONCILIATION_REQUIRED
    code_set: workers/training/verified_termination.py::RECONCILIATION_CODES
    codes: [termination_blocked]
```
