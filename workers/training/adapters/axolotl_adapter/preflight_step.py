"""Preflight forward/backward child (FTF-R003-P3; Section 16 step 15, Section 68.2-68.3, Section
78.1 item 2: "The actual tensors supplied to the trainer, not a separate demonstration, must pass
the loss-mask and packing tests").

Run by the supervisor, before the training launch, as
`python -I preflight_step.py <config> <scratch_dir>` in the trainer's controlled environment. It
builds the trainer exactly as `axolotl.cli.train` does -- the installed release's own `load_cfg`,
`load_datasets` and `setup_model_and_trainer` -- with only `output_dir` / `dataset_prepared_path`
pointed at a scratch directory, takes the first batch from the trainer's own train dataloader
(Axolotl's sampler and collator), and runs one forward and backward pass on the model the trainer
holds. It prints one JSON report:

  - `train_rows`: every row of the trainer's train dataset as `[input_ids, labels]` (what the
    trainer will draw batches from), and `batch`: the first batch's `input_ids` / `labels` /
    `attention_mask` as the trainer receives them;
  - `loss`, and for every parameter: whether it requires a gradient and the gradient's norm
    (`null` when no gradient was produced);
  - `quantization` (FTF-0709-P1): for every module the adapter wraps, its base layer's class, the
    4-bit quantization type its weight holds (`null` when it holds none), the dtype the layer
    computed in, and the device the weight is on -- what the trainer really loaded, so a QLoRA run
    that silently fell back to full precision is refused (`supervisor.check_quantization_facts`);
  - `memory` (FTF-0710-P1): the step's peak memory -- `{"device": "cuda", "peak_bytes": [...]}`
    with `torch.cuda.max_memory_allocated` for every visible device (the qualified GPUs, in
    their order), or `{"device": "cpu", "peak_bytes": [<peak resident set>]}` when there is no
    GPU -- measured after the forward and backward pass above, so it holds the model, the batch's
    activations and the gradients. The supervisor refuses a GPU run whose peak does not fit the
    qualified headroom (`supervisor.check_preflight_memory`) before anything is launched.

The supervisor compares those rows with the compiled dataset rows (the FTF-0707 renderer's
tensors) and refuses the run (`preflight_failed`) unless the rows are identical, every row keeps
a supervised token, the batch is made of those rows, the loss is finite, every LoRA parameter
trains with a finite gradient (non-zero for every `lora_B`; `lora_A`'s is exactly zero on the
first step because `lora_B` starts at zero), every module's `lora_A` has its `lora_B`, and no
frozen base parameter trains or has a gradient.

Standalone on purpose (`-I`): it imports only the pinned Axolotl and its libraries.
"""

from __future__ import annotations

import json
import math
import sys


def main(argv: list[str]) -> int:
    config_path, scratch = argv
    from axolotl.cli.config import load_cfg
    from axolotl.common.datasets import load_datasets
    from axolotl.train import setup_model_and_trainer

    cfg = load_cfg(
        config_path,
        output_dir=f"{scratch}/output",
        dataset_prepared_path=f"{scratch}/prepared",
    )
    meta = load_datasets(cfg=cfg)
    trainer, model, _tokenizer, _peft, _processor = setup_model_and_trainer(cfg, meta)
    rows = [[list(r["input_ids"]), list(r["labels"])] for r in meta.train_dataset]
    batch = next(iter(trainer.get_train_dataloader()))
    model.train()
    inputs = {k: batch[k] for k in ("input_ids", "attention_mask", "labels")}
    loss = model(**inputs).loss
    loss.backward()
    parameters = {}
    for name, parameter in model.named_parameters():
        norm = None if parameter.grad is None else float(parameter.grad.norm())
        parameters[name] = {"requires_grad": bool(parameter.requires_grad), "grad_norm": norm}
    value = float(loss.detach())
    memory = _peak_memory()
    # FTF-0709-P1: what every adapted module really adapts -- its base layer's class and, for a
    # bitsandbytes 4-bit layer, the quantization its weight holds and the dtype it computed in
    # during the step above (bitsandbytes switches it to the input's dtype on the forward pass).
    quantization = {}
    for name, module in model.named_modules():
        if not hasattr(module, "lora_A") or not hasattr(module, "get_base_layer"):
            continue
        base = module.get_base_layer()
        weight = getattr(base, "weight", None)
        state = getattr(weight, "quant_state", None)
        compute = getattr(base, "compute_dtype", None)
        quantization[name] = {
            "base_class": f"{type(base).__module__}.{type(base).__qualname__}",
            "quant_type": None if state is None else str(state.quant_type),
            "compute_dtype": None if compute is None else str(compute),
            "weight_device": None if weight is None else weight.device.type,
        }
    print(
        json.dumps(
            {
                "train_rows": rows,
                "batch": {k: batch[k].tolist() for k in ("input_ids", "attention_mask", "labels")},
                "loss": value if math.isfinite(value) else None,
                "parameters": parameters,
                "quantization": quantization,
                "memory": memory,
            }
        )
    )
    return 0


def _peak_memory() -> dict[str, object]:
    """FTF-0710-P1: the peak memory this process reached so far. On CUDA, the allocator's peak for
    every visible device (it counts the model, activations and gradients since the process began;
    nothing is reset). Without a GPU, the process's peak resident set (`ru_maxrss`, KiB on
    Linux)."""
    import resource

    import torch

    if torch.cuda.is_available():
        count = torch.cuda.device_count()
        peaks = [int(torch.cuda.max_memory_allocated(index)) for index in range(count)]
        return {"device": "cuda", "peak_bytes": peaks}
    resident = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    return {"device": "cpu", "peak_bytes": [int(resident)]}


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
