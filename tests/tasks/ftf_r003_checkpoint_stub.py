"""Stand-in for the FTF-R003-P3 checkpoint content child in the FAST task tests only (Section 75.1
test double): the synthetic checkpoints those tests write hold placeholder bytes, so this reports
the facts a correct trainer's checkpoint gives (`checkpoint_check.py` on a real checkpoint, as the
integration proofs run it): every file loaded, trainer state / optimizer / scheduler at the
checkpoint's step, a rank-4 LoRA on q_proj and v_proj, finite optimizer state for its four tensors.
An optional `--edit <json>` first argument names a file of top-level keys that replace parts of
every checkpoint's facts.

Usage: python ftf_r003_checkpoint_stub.py [--edit <edit.json>] <checkpoint-dir>...
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

LAYER = "base_model.model.model.layers.0.self_attn"


def facts(step: int) -> dict[str, Any]:
    adapter = {}
    for module in ("q_proj", "v_proj"):
        adapter[f"{LAYER}.{module}.lora_A.weight"] = {"shape": [4, 16], "finite": True}
        adapter[f"{LAYER}.{module}.lora_B.weight"] = {"shape": [16, 4], "finite": True}
    return {
        "trainer_step": step,
        "peft_type": "LORA",
        "rank": 4,
        "adapter": adapter,
        "optimizer": {
            "param_ids": [0, 1, 2, 3],
            "state_ids": [0, 1, 2, 3],
            "steps": [float(step)],
            "finite": True,
        },
        "scheduler_last_epoch": step,
        "rng_keys": ["cpu", "numpy", "python"],
    }


def main(argv: list[str]) -> int:
    edit: dict[str, Any] = {}
    if argv[:1] == ["--edit"]:
        edit = json.loads(Path(argv[1]).read_text())
        argv = argv[2:]
    verdicts = {}
    for directory in argv:
        document = facts(int(Path(directory).name.removeprefix("checkpoint-")))
        document.update(edit)
        verdicts[directory] = document
    print(json.dumps({"checkpoints": verdicts}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
