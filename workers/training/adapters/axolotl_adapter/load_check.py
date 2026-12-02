"""Load-back check child (FTF-R003-P2; Section 16 steps 24-25, Section 68.3).

Run by the supervisor as `python -I load_check.py <base_dir> <adapter_dir> <ids_file>` in the
same controlled environment as the trainer (offline, telemetry off, isolated working directory).
It loads the verified base model and the produced LoRA adapter only from local files, with remote
code refused, runs the same token ids through the base and the adapted model, and prints one JSON
object: the number of adapter tensors loaded, whether every logit is finite, and the largest
absolute logit change. The supervisor publishes no hash unless this child exits 0 and reports a
finite, non-zero change (a produced adapter that loads but changes nothing is not a trained one).

Standalone on purpose (`-I` puts only this file's directory on `sys.path`): it imports nothing
from the Factory, only the pinned torch / transformers / peft / safetensors the trainer used.
"""

from __future__ import annotations

import json
import sys


def main(argv: list[str]) -> int:
    base_dir, adapter_dir, ids_file = argv
    import torch
    from peft import PeftModel
    from safetensors import safe_open
    from transformers import AutoModelForCausalLM

    with open(ids_file, encoding="ascii") as handle:
        ids = json.load(handle)
    if type(ids) is not list or not ids or not all(type(i) is int and i >= 0 for i in ids):
        print(json.dumps({"loaded": False, "reason": "ids_invalid"}))
        return 2
    with safe_open(f"{adapter_dir}/adapter_model.safetensors", framework="pt") as weights:
        adapter_tensors = len(list(weights.keys()))
    torch.manual_seed(0)
    model = AutoModelForCausalLM.from_pretrained(
        base_dir, local_files_only=True, trust_remote_code=False, torch_dtype=torch.float32
    )
    model.eval()
    batch = torch.tensor([ids], dtype=torch.long)
    with torch.no_grad():
        before = model(input_ids=batch).logits
    adapted = PeftModel.from_pretrained(model, adapter_dir, local_files_only=True)
    adapted.eval()
    with torch.no_grad():
        after = adapted(input_ids=batch).logits
    finite = bool(torch.isfinite(before).all() and torch.isfinite(after).all())
    delta = float((after - before).abs().max()) if finite else float("nan")
    print(
        json.dumps(
            {
                "loaded": True,
                "adapter_tensors": adapter_tensors,
                "finite": finite,
                "max_logit_delta": delta if finite else None,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
