"""Checkpoint content child (FTF-R003-P3; Section 17 "full-state resume", certifier DoD: the files
a resume restores are content-verified, not only present and non-empty).

Run by the supervisor as `python -I checkpoint_check.py <checkpoint-dir>...` in the trainer's
controlled environment. For every checkpoint it loads, with the pinned release's own libraries and
never executing pickled code, each file the trainer restores on resume, and prints ONE JSON line
of facts; the supervisor judges them (`check_checkpoint_facts`):

  - `trainer_state.json`: its `global_step`;
  - `adapter_config.json` / `adapter_model.safetensors`: the PEFT type and rank, and every adapter
    tensor's name, shape and whether all its values are finite;
  - `optimizer.pt` (`torch.load(weights_only=True)`): the parameter ids its groups name, the ids
    it holds state for, the recorded step of every state, and whether every state tensor is
    finite;
  - `scheduler.pt` (`weights_only=True`): its `last_epoch`;
  - `rng_state.pth` (`weights_only=True`, numpy's types allow-listed exactly as the trainer loads
    it): its keys.

A file that cannot be loaded gives `"error"` for that checkpoint (a fixed name, never its text).
"""

from __future__ import annotations

import json
import math
import sys
from typing import Any


def _facts(directory: str) -> dict[str, Any]:
    import torch
    from safetensors.torch import load_file
    from transformers.trainer_pt_utils import safe_globals

    facts: dict[str, Any] = {}
    stage = "trainer_state"
    try:
        with open(f"{directory}/trainer_state.json", encoding="utf-8") as handle:
            facts["trainer_step"] = json.load(handle).get("global_step")
        stage = "adapter"
        with open(f"{directory}/adapter_config.json", encoding="utf-8") as handle:
            config = json.load(handle)
        facts["peft_type"] = config.get("peft_type")
        facts["rank"] = config.get("r")
        tensors = load_file(f"{directory}/adapter_model.safetensors")
        facts["adapter"] = {
            name: {"shape": list(value.shape), "finite": bool(torch.isfinite(value).all())}
            for name, value in sorted(tensors.items())
        }
        stage = "optimizer"
        optimizer = torch.load(f"{directory}/optimizer.pt", weights_only=True, map_location="cpu")
        state = optimizer["state"]
        facts["optimizer"] = {
            "param_ids": sorted(i for group in optimizer["param_groups"] for i in group["params"]),
            "state_ids": sorted(state),
            "steps": sorted({float(entry["step"]) for entry in state.values()}),
            "finite": all(
                bool(torch.isfinite(value).all())
                for entry in state.values()
                for value in entry.values()
                if isinstance(value, torch.Tensor)
            ),
        }
        stage = "scheduler"
        scheduler = torch.load(f"{directory}/scheduler.pt", weights_only=True, map_location="cpu")
        facts["scheduler_last_epoch"] = scheduler["last_epoch"]
        stage = "rng_state"
        with safe_globals():
            rng = torch.load(f"{directory}/rng_state.pth", weights_only=True, map_location="cpu")
        facts["rng_keys"] = sorted(rng)
    except Exception:  # noqa: BLE001  # any unreadable file; never echo its content
        facts["error"] = f"{stage}_unreadable"
    for key, value in facts.items():
        if isinstance(value, float) and not math.isfinite(value):
            facts[key] = None
    return facts


def main(argv: list[str]) -> int:
    print(json.dumps({"checkpoints": {directory: _facts(directory) for directory in argv}}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
