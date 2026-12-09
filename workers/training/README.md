# workers/training — Training worker

Wraps Axolotl (pinned worker package) behind Factory-owned authorization,
config, masking, budget, recovery, and integrity controls. See
`docs/architecture/REFERENCE_REPOSITORIES.md` for the pinned upstream source
and `docs/architecture/ARCHITECTURE.md` section 2 for the reused-vs-owned
responsibility split.

## Training a job on Factory data (FTF-R003)

Two commands, run in this order by whoever holds the job's device lease (the Temporal activity
that will invoke them is FTF-0801):

1. `python -m workers.training training-job prepare --experiment-id ... --device cpu|cuda ...`
   resolves the stored experiment, its base artifact and its approved dataset version (the locked
   split manifest the experiment was created against), mounts the dataset through
   `training_data_mount.TrainingDataMount`, compiles the job and prints `job_directory` and
   `inputs_sha256`. See `training_job_prepare.py`.
2. `python -m workers.training training-job run --job-directory ... --inputs-sha256 ...` trains
   it with the pinned Axolotl under the same lease. See `training_job.py`.

Notes for operators:

- The split manifest decides each record's role, not the dataset's purpose: a dataset whose
  purpose is `validation` may supply `train` rows (and the reverse) when the locked manifest
  assigns them so. Held-out and development datasets are never mounted, whatever a row says.
- `prepare` leaves nothing behind when it is refused or fails. A prepare that is killed leaves
  `<work>/<config_sha256>` and its marker `<work>/<config_sha256>.preparing`; the next prepare
  under the same lease removes them and starts again. Under any other lease the answer is
  `job_directory_exists` and nothing is touched: remove the directory and the marker by hand
  once the lease named in the marker has ended.
- **A base artifact in a private object store.** A worker command (`training-job prepare`,
  `preflight-calibration`, `record-auto-inputs`) takes no connection policy. Its default admits
  no private or loopback address and no plain http, so on its own it cannot reach the Factory's
  internal object store. It reaches a private store only when the process runs inside an
  enforced private boundary (`SOVRA_PRIVATE_BOUNDARY`) whose manifest declares that store's exact
  scheme, host and port on the `training` surface; the request is then pinned into the declared
  network, with no redirect (`base_artifact_loading.worker_artifact_policy`, FTF-R003-P5c).
  With no boundary, or a store that is not declared there, the answer is
  `artifact_location_denied`. Configure the store by the address the manifest declares: a name
  is admitted only when every address it resolves to lies in the declared network.
- The first heartbeat is sent when the mount begins. The base artifact's download happens before
  it and counts against the lease's first-beat window (`SOVRA_HEARTBEAT_EXPIRY_SECONDS`).
