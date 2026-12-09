# workers/deploy — Deployment controller

Owns artifact/template/parser identity, tenancy, capacity, and rollout on
top of private vLLM model-serving and the existing LiteLLM gateway's
registration surface. See `docs/architecture/REFERENCE_REPOSITORIES.md` for
pinned upstream sources and `docs/architecture/ARCHITECTURE.md` section 2
for the reused-vs-owned responsibility split. LiteLLM is the organization's
existing gateway and is never replaced automatically.

No implementation yet — this directory is scaffolding from FTF-0001
(Initialize monorepo).

## LoRA adapters on the serving controller (FTF-1004)

`python -m workers.deploy serving start` serves LoRA adapters on top of the approved base when
the serving configuration names them:

```json
{"adapters": ["tone"], "max_lora_rank": 16,
 "adapter_versions": {"tone": "<approved adapter model version id>"}}
```

- Each route name maps to an approved adapter **model version id** of the same organization and
  project. A path or a name alone is never accepted. A missing, unapproved, revoked,
  other-project or other-organization adapter is one answer, `adapter_not_approved`, given before
  anything is leased, recorded or launched.
- The adapter's base is the version it was imported against; its recorded weights digest must
  equal the served base's. Rank, chat template and tokenizer facts are read from the adapter's and
  the base's own files under their recorded digests; the files are re-hashed immediately before
  the engine is launched.
- Readiness needs the engine to list exactly the base and the declared adapters (each a child of
  the base) and each adapter route to answer the fixed probe differently from the base and from
  every other adapter route.

What is **not** proven:

- That a route's output equals an approved reference output. Nothing stores one today; the
  reference belongs with the evaluation run that qualified the adapter (follow-up FTF-1004-F1).
  Readiness shows each route is a distinct adapter of the served base, not which answers it was
  approved for.
- Real adapter weights on a GPU. CI uses a stand-in engine that routes each name to its directory
  and applies no weights. The pinned vLLM loading a base and its adapters on a real NVIDIA GPU is
  owed: `uv run --no-sync python3 tests/integration/test_ftf_1004_p2_real_gpu.py`.
- On the local provider the engine runs as the controller's own OS user, so the adapter
  directory is not read-only to it by the operating system; what is launched is what was hashed
  immediately before.

### On a customer Kubernetes namespace (FTF-1004-P3)

With `SOVRA_SERVING_PROVIDER=byoc_kubernetes` the same configuration serves adapters from the
serving pod. The adapters lie on the one declared weights claim, each at its approved version's
recorded location under the mount, so the pod is the same pod as without adapters: the claim is
mounted read-only (that mount is the control; the pod also re-hashes every adapter immediately
before the engine is launched), and job admission is unchanged. The controller plans the adapters
without reading files; the pod verifies them and refuses to serve when its verified compile is
not the planned one. An adapter that is not approved creates no Job.

Not proven for the pod either: equality with an approved reference output (FTF-1004-F1), and
real adapter weights on a GPU node (owed:
`uv run --no-sync python3 tests/integration/test_ftf_1004_p3_real_gpu_byoc.py`).

