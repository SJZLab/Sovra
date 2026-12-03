#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0709 owed on real hardware (docs/certifications/gpu-owed.md): a REAL QLoRA run through the
pinned Axolotl on a REAL NVIDIA GPU.

Run on the GPU host (no host double, no stand-in trainer or probe):
  uv sync --all-packages --frozen --extra axolotl
  uv run --no-sync python3 tests/integration/test_ftf_0709_real_gpu.py

What it proves, on the tiny real Llama of the FTF-R003 fixture (one layer, hidden 16):

1. the FTF-0705 validation of THIS host is SUPPORTED and the QLoRA gate accepts the job on the
   qualified GPU (compute capability >= 7.5; bf16 when the profile proved it, else fp16);
2. the supervisor's preflight child -- the pinned Axolotl's own trainer -- reports every adapted
   module over a bitsandbytes NF4 `Linear4bit` on the GPU computing in the configured dtype (the
   run would be `qlora_not_quantized` otherwise), with finite adapter gradients;
3. the trainer completes on cuda, every checkpoint is complete and content-checked, the adapter
   loads back and changes the logits, and the run publishes;
4. the receipt's adapter gradient norms are finite and the gate's facts are the run's.

Exit 0 = proven, 1 = failed, 2 = BLOCKED_EXTERNAL (no SUPPORTED NVIDIA profile); never skipped.
"""

from __future__ import annotations

import importlib.util
import logging
import math
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p2_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p2.py"
)
assert _spec is not None and _spec.loader is not None
t2: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p2_task"] = t2
_spec.loader.exec_module(t2)  # helpers only; its suites do not run

from workers.training.nvidia_environment_validation import (  # noqa: E402
    SupportedNvidiaProfile,
    validate_nvidia_environment,
)
from workers.training.qlora_eligibility import QLORA_MIN_COMPUTE_CAPABILITY  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0709"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def main() -> int:
    logging.disable(logging.CRITICAL)
    probe_case = t2.fix.build()
    probed = validate_nvidia_environment(t2.requirements(probe_case.root))
    if not isinstance(probed, SupportedNvidiaProfile):
        print(
            "BLOCKED_EXTERNAL: a real QLoRA run needs a host with a supported NVIDIA profile "
            f"(FTF-0705 SUPPORTED); this host reports {getattr(probed, 'code', 'blocked')}"
        )
        return 2
    by_index = {gpu.index: gpu for gpu in probed.gpus}
    capability = min(by_index[i].compute_capability for i in probed.qualified_device_indices)
    if tuple(capability) < QLORA_MIN_COMPUTE_CAPABILITY:
        print(
            f"BLOCKED_EXTERNAL: the qualified GPU has compute capability {capability}, below the "
            f"QLoRA floor {QLORA_MIN_COMPUTE_CAPABILITY}; run on a qualifying card"
        )
        return 2
    dtype = "bf16" if probed.bf16_supported else "fp16"
    case = t2.fix.build(method="qlora", dtype=dtype)
    result = t2.run(case, "gpu")
    receipt = result.receipt
    check(
        "a real QLoRA run completed on cuda on the qualified GPUs",
        result.profile == "gpu"
        and receipt.status == "completed"
        and receipt.device == "cuda"
        and receipt.gpu_indices == probed.qualified_device_indices,
    )
    check(
        "the gate's facts are the run's",
        result.qlora is not None
        and result.qlora.quant_type == "nf4"
        and result.qlora.compute_dtype == dtype
        and result.qlora.weights_digest == case.artifact.weights_digest,
    )
    check(
        "the trainer's 4-bit adapters trained with finite gradients",
        bool(receipt.adapter_gradient_norms)
        and all(math.isfinite(v) for v in receipt.adapter_gradient_norms.values())
        and math.isfinite(receipt.final_loss),
    )
    check(
        "checkpoints complete, adapter loads back and changes the logits, run published",
        bool(receipt.checkpoints)
        and receipt.max_logit_delta > 0
        and receipt.publication_path.is_file(),
    )
    if FAILURES:
        print("\n".join(FAILURES))
        return 1
    print(f"{CID} real QLoRA GPU run: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
