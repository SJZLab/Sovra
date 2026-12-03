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
    (`null` when no gradient was produced).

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
    print(
        json.dumps(
            {
                "train_rows": rows,
                "batch": {k: batch[k].tolist() for k in ("input_ids", "attention_mask", "labels")},
                "loss": value if math.isfinite(value) else None,
                "parameters": parameters,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
