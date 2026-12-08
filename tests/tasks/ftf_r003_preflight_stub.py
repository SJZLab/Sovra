"""Stand-in for the FTF-R003-P3 preflight child in the FAST task tests only (Section 75.1 test
double): given the compiled config, it reports what a correct trainer would -- the compiled
train rows, a first batch of two of them right-padded, a finite loss and LoRA gradients -- so the
supervisor's handling around the preflight can be exercised without loading a model. The real
preflight child (`preflight_step.py`, the pinned Axolotl's own trainer) is what the integration
proofs run. An optional second argument names a JSON file of top-level keys that replace parts of
the report (the child's environment is built from nothing, so a file, not a variable).

Usage: python ftf_r003_preflight_stub.py <config> [<edit.json>]
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any


def report(config_path: str) -> dict[str, Any]:
    with open(config_path, encoding="ascii") as handle:
        config = json.load(handle)
    with open(config["datasets"][0]["path"], encoding="ascii") as handle:
        rows = [json.loads(line) for line in handle.read().splitlines()]
    first = rows[:2]
    width = max(len(row["input_ids"]) for row in first)
    batch: dict[str, list[list[int]]] = {"input_ids": [], "labels": [], "attention_mask": []}
    for row in first:
        pad = width - len(row["input_ids"])
        batch["input_ids"].append(row["input_ids"] + [0] * pad)
        batch["labels"].append(row["labels"] + [-100] * pad)
        batch["attention_mask"].append([1] * len(row["input_ids"]) + [0] * pad)
    layer = "base_model.model.model.layers.0.self_attn"
    # FTF-0709-P1: the adapted module's base layer as a correct trainer loads it -- a plain Linear
    # for LoRA, and for a 4-bit config the bitsandbytes NF4 layer on the GPU (a SIMULATED GPU: no
    # real device is involved; the real-GPU answer is owed, docs/certifications/gpu-owed.md).
    base: dict[str, Any]
    if config.get("load_in_4bit") is True:
        base = {
            "base_class": "bitsandbytes.nn.modules.Linear4bit",
            "quant_type": "nf4",
            "compute_dtype": "torch.bfloat16" if config.get("bf16") else "torch.float16",
            "weight_device": "cuda",
        }
    else:
        base = {
            "base_class": "torch.nn.modules.linear.Linear",
            "quant_type": None,
            "compute_dtype": None,
            "weight_device": "cpu",
        }
    return {
        "train_rows": [[row["input_ids"], row["labels"]] for row in rows],
        "batch": batch,
        "loss": 4.25,
        "parameters": {
            f"{layer}.q_proj.base_layer.weight": {"requires_grad": False, "grad_norm": None},
            f"{layer}.q_proj.lora_A.default.weight": {"requires_grad": True, "grad_norm": 0.0},
            f"{layer}.q_proj.lora_B.default.weight": {"requires_grad": True, "grad_norm": 0.5},
        },
        "quantization": {f"{layer}.q_proj": base},
        "memory": memory(),
    }


# FTF-0710-P1: what a correct child measures -- one allocator peak per visible device (the
# qualified GPUs the supervisor exposed, a SIMULATED GPU here), or the peak resident set without
# one. 2 GiB fits any qualified card the proofs script.
PEAK_BYTES = 2 * 1024**3


def memory() -> dict[str, Any]:
    visible = [i for i in os.environ.get("CUDA_VISIBLE_DEVICES", "").split(",") if i]
    if visible:
        return {"device": "cuda", "peak_bytes": [PEAK_BYTES] * len(visible)}
    return {"device": "cpu", "peak_bytes": [PEAK_BYTES]}


def main(argv: list[str]) -> int:
    document = report(argv[0])
    if len(argv) > 1:
        with open(argv[1], encoding="utf-8") as handle:
            document.update(json.load(handle))
    print(json.dumps(document))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
