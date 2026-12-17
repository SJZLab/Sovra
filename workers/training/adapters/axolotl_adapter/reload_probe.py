"""Reload-probe child (FTF-0716-P2; Sections 13-17, 68, 77): the final adapter reloaded for actual
inference on CPU.

Run by `workers/training/adapter_reload_probe.py` as
`python -I reload_probe.py <base_dir> <adapter_dir> <request_file>` in the trainer's controlled
environment (offline, telemetry off, an isolated working directory). It reads both directories
only as local files, with remote code refused: the verified base (its config and weights) and the
materialised adapter package (the LoRA adapter, the tokenizer the package carries and its chat
template). It renders the request's single user message with that chat template, decodes
greedily (no sampling, so temperature 0) after seeding every generator with the request's seed,
first on the base and then on the base with the adapter applied, and prints one JSON object: the
number of adapter tensors loaded, the prompt's token ids, each model's new token ids and text, and
the largest absolute change the adapter makes to any logit of one fixed teacher-forced sequence
(the prompt followed by the base's answer), with whether every logit was finite.

The parent decides what the results mean (an adapter that changes no logit was not applied);
this child judges nothing. Standalone on purpose (`-I` puts only this file's directory
on `sys.path`): it imports nothing from the Factory, only the pinned torch / transformers / peft /
safetensors the trainer used.
"""

from __future__ import annotations

import json
import sys
from typing import Any


def _refuse(reason: str) -> int:
    print(json.dumps({"loaded": False, "reason": reason}))
    return 2


def main(argv: list[str]) -> int:
    base_dir, adapter_dir, request_file = argv
    with open(request_file, encoding="utf-8") as handle:
        request = json.load(handle)
    prompt, seed, limit = request.get("prompt"), request.get("seed"), request.get("max_new_tokens")
    if (
        type(prompt) is not str
        or not prompt
        or type(seed) is not int
        or type(limit) is not int
        or limit < 1
    ):
        return _refuse("request_invalid")
    import torch
    from peft import PeftModel
    from safetensors import safe_open
    from transformers import AutoModelForCausalLM, AutoTokenizer

    with open(f"{adapter_dir}/chat_template.jinja", encoding="utf-8") as handle:
        template = handle.read()
    tokenizer = AutoTokenizer.from_pretrained(
        adapter_dir, local_files_only=True, trust_remote_code=False
    )
    rendered = tokenizer.apply_chat_template(
        [{"role": "user", "content": prompt}],
        chat_template=template,
        add_generation_prompt=True,
        tokenize=False,
    )
    ids = tokenizer(rendered, add_special_tokens=False)["input_ids"]
    if not ids:
        return _refuse("prompt_renders_no_tokens")
    with safe_open(f"{adapter_dir}/adapter_model.safetensors", framework="pt") as weights:
        adapter_tensors = len(list(weights.keys()))
    torch.manual_seed(seed)
    model = AutoModelForCausalLM.from_pretrained(
        base_dir, local_files_only=True, trust_remote_code=False, torch_dtype=torch.float32
    )
    model.eval()
    batch = torch.tensor([ids], dtype=torch.long)
    settings = {
        "do_sample": False,
        "max_new_tokens": limit,
        "pad_token_id": tokenizer.pad_token_id
        if tokenizer.pad_token_id is not None
        else tokenizer.eos_token_id,
    }

    def answer(engine: Any) -> list[int]:
        torch.manual_seed(seed)
        with torch.no_grad():
            output = engine.generate(
                input_ids=batch, attention_mask=torch.ones_like(batch), **settings
            )
        return [int(token) for token in output[0][len(ids) :]]

    base_ids = answer(model)
    adapted = PeftModel.from_pretrained(model, adapter_dir, local_files_only=True)
    adapted.eval()
    adapted_ids = answer(adapted)
    # Teacher-forced on one fixed sequence (the prompt and the base's answer): the change the
    # adapter makes to every logit, whatever either model would have picked greedily.
    sequence = torch.tensor([ids + base_ids], dtype=torch.long)
    with torch.no_grad():
        with adapted.disable_adapter():
            before = adapted(input_ids=sequence).logits
        after = adapted(input_ids=sequence).logits
    finite = bool(torch.isfinite(before).all() and torch.isfinite(after).all())
    print(
        json.dumps(
            {
                "loaded": True,
                "adapter_tensors": adapter_tensors,
                "prompt_ids": [int(token) for token in ids],
                "base_ids": base_ids,
                "base_text": tokenizer.decode(base_ids, skip_special_tokens=False),
                "adapted_ids": adapted_ids,
                "adapted_text": tokenizer.decode(adapted_ids, skip_special_tokens=False),
                "finite": finite,
                "max_logit_delta": float((after - before).abs().max()) if finite else None,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
