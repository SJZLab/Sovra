# Real-GPU evidence owed before release

Owner instruction, 2026-12-02 (live): mock the GPU until the end, and count the affected tasks now.
The clauses below were certified against a simulated GPU (scripted probe results in the task proofs).
Each one must pass on a real NVIDIA GPU before the L4 ship gate; the gate cannot pass while a row here
is open. Production code is not affected: without a real GPU the live path returns the typed blocked
result named in each row.

| Task | Clause owed on real hardware | Live answer today (no GPU) | Command that proves it on a GPU host | Status | Evidence (output, commit, date) |
|---|---|---|---|---|---|
| FTF-0705 | Real NVIDIA driver, CUDA, container, bf16, memory and storage checks return a supported profile | BLOCKED, `blocked_external` | `uv run python3 tests/integration/test_ftf_0705_real_gpu.py` | open | |
| FTF-0803 | The local provider returns a real inventory and an exclusive lease on an approved host GPU | BLOCKED, `blocked_external` | `uv run python3 tests/integration/test_ftf_0803_real_gpu.py` | open | |
| FTF-0806 | An estimate on the selected real GPU, with memory fit | BLOCKED `nvidia_smi_not_found` | `python -m workers.training compute-estimate` on the GPU host, against the real rate profile | open | |
| FTF-0702 | AUTO resolves from a real SUPPORTED hardware profile recorded by the worker | typed refusal: no hardware profile | `python -m workers.training validate-environment` then the record command on the GPU host, then create an AUTO experiment through the API | open | |
| FTF-0703 | The training estimate on a real recorded device: per-device memory fit, cost and duration range with the worst-case reservation, and an unqualified device refused `device_not_qualified` (slice P1) | BLOCKED with the recorded FTF-0705 code (`nvidia_smi_not_found`), `blocked_external` | `uv run python3 -m workers.training validate-environment --min-gpu-vram-gb 16 --precision bf16 --min-free-storage-gb 1 --work-dir <dir> --record-organization-id <org>` on the GPU host, then `POST /api/v1/organizations/<org>/projects/<project>/training/estimate`; the answer must equal `python -m workers.training compute-estimate` for the same device (steps in PR #1173) | open | |
| FTF-1003 | The pinned vLLM 0.34.0 engine, started by `python -m workers.deploy serving start` on a leased real GPU, serves the approved digest-verified model behind authentication (controller `/health/ready` from the engine's own `/health` plus a bounded uncached completion), and `serving stop` terminates it and releases the lease; P3: under a 12-request load the bounded front serves or answers its typed 503 `front_queue_full` (its in-flight cap equals the engine's `max_num_queued_reqs`), a direct loopback flood shows the pinned engine's own 503 past `--max-num-queued-reqs`, `max_tokens` above the cap is a 400 at the front, and a client disconnect aborts the request inside the engine | BLOCKED (local provider: no NVIDIA device), no process started; on a host that reports a GPU but cannot run CUDA the engine's real exit is recorded `failed` (`engine_exited`) | `uv run --no-sync python3 tests/integration/test_ftf_1003_real_gpu.py` on the GPU host (inputs in its docstring) | open | |

Add a row whenever a task is certified with a real-GPU clause proven on a simulated GPU. Close a row
(Status `closed`) only with the output of its command on real hardware, the commit it ran on and the
date in the Evidence column. `scripts/release_evidence_gate.py` reads this table: an open row blocks the
release gate, and a missing table, an unknown status or a closed row without evidence fails it.
