"""Shared FTF-R003 fixture: a tiny REAL causal LM served as an approved base artifact.

The model is a real `transformers` Llama (one layer, hidden size 16: a few thousand parameters)
built and saved with `save_pretrained` (real `config.json`, real safetensors), with the FTF-0707
CHATML tokenizer and chat template, served through FTF-0706's in-memory versioned bucket. The
training config is a real FTF-0701 resolved config whose frozen-manifest counts match the
conversations. Nothing here is a stand-in for Axolotl: tests run the pinned release on it.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.data.immutable_split_manifest import AssignmentRow, role_sha256  # noqa: E402
from workers.training import chat_template_validation as ctv  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ftf0707_task", ROOT / "tests/tasks/test_ftf_0707.py"
)
assert _spec is not None and _spec.loader is not None
t7: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf0707_task"] = t7
_spec.loader.exec_module(t7)
fx = t7.fx

SOURCE_DATASET = "6f1c2a4e-0b7d-4c1e-9a55-3d2f8e7b1c90"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def assignment_rows(role: str, n: int) -> list[AssignmentRow]:
    """A split's served FTF-0519 assignment rows (what `load_training_split` returns): the
    frozen manifest's `*_role_sha256` is `role_sha256` of exactly these."""
    offset = 0 if role == "train" else 1000
    return [
        AssignmentRow(
            record_id=f"{SOURCE_DATASET}:{offset + i}",
            source_dataset_id=SOURCE_DATASET,
            batch_position=offset + i,
            role=role,
            group_id=_digest(f"group:{role}:{i}"),
            record_sha256=_digest(f"record:{role}:{i}"),
            normalized_sha256=_digest(f"normalized:{role}:{i}"),
        )
        for i in range(n)
    ]


def split(role: str, conversations: list[Any], rows: list[AssignmentRow]) -> cc.DatasetSplit:
    """A split declared with the identity of its own rows (the honest caller)."""
    return cc.DatasetSplit(role, role_sha256(rows), conversations, rows)


def model_files(seed: int = 0) -> dict[str, bytes]:
    """The base artifact's files: the CHATML tokenizer/template and a tiny real Llama."""
    import torch
    from transformers import LlamaConfig, LlamaForCausalLM

    files = t7.artifact_files(t7.CHATML)
    tokenizer = json.loads(files["tokenizer.json"])
    vocab = len(tokenizer["model"]["vocab"]) + len(tokenizer["added_tokens"])
    torch.manual_seed(seed)
    config = LlamaConfig(
        vocab_size=vocab,
        hidden_size=16,
        intermediate_size=32,
        num_hidden_layers=1,
        num_attention_heads=2,
        num_key_value_heads=2,
        max_position_embeddings=1024,
        tie_word_embeddings=False,
    )
    model = LlamaForCausalLM(config)
    with tempfile.TemporaryDirectory() as tmp:
        model.save_pretrained(tmp, safe_serialization=True)
        files["config.json"] = (Path(tmp) / "config.json").read_bytes()
        files["model.safetensors"] = (Path(tmp) / "model.safetensors").read_bytes()
    return files


def conversations(n_train: int = 16) -> tuple[list[Any], list[Any]]:
    turns = [
        (("user", "hello"), ("assistant", "world")),
        (("user", "weather in Paris"), ("assistant", "it is sunny")),
        (("user", "thanks"), ("assistant", "you are welcome")),
        (("user", "hello again"), ("assistant", "world again")),
    ]
    train = [t7.canonical(t7.plain(*turns[i % len(turns)])) for i in range(n_train)]
    validation = [t7.canonical(t7.plain(*turns[0])), t7.canonical(t7.plain(*turns[2]))]
    return train, validation


@dataclass
class Case:
    config: Any
    artifact: Any
    store: Any
    train: list[Any]
    validation: list[Any]
    root: Path
    train_rows: list[AssignmentRow]
    validation_rows: list[AssignmentRow]

    def splits(self) -> list[cc.DatasetSplit]:
        return [
            split("train", self.train, self.train_rows),
            split("validation", self.validation, self.validation_rows),
        ]


def build(
    *,
    n_train: int = 16,
    method: str = "lora",
    dtype: str = "fp32",
    save_steps: int = 4,
    epochs: int = 1,
    wall_clock: int = 900,
    edit: Any = None,
    files: dict[str, bytes] | None = None,
) -> Case:
    train, validation = conversations(n_train)
    train_rows = assignment_rows("train", len(train))
    validation_rows = assignment_rows("validation", len(validation))
    case = fx.build_case(model_files() if files is None else files)

    def adjust(doc: dict[str, Any]) -> None:
        hyper = doc["hyperparameters"]
        hyper.update(
            {
                "max_seq_length": 1024,
                "micro_batch_size": 2,
                "gradient_accumulation_steps": 1,
                "epochs": epochs,
                "learning_rate": "0.001",
                "warmup_ratio": "0",
                "weight_decay": "0",
                "gradient_checkpointing": False,
                "checkpoint_interval_steps": save_steps,
                "max_checkpoints": 50,
            }
        )
        doc["adapter"].update({"lora_rank": 4, "lora_alpha": 8, "lora_dropout": "0"})
        doc["precision"]["compute_dtype"] = dtype
        doc["method"] = method
        if method == "qlora":
            doc["precision"]["quantization"] = "nf4"
        doc["budget"]["max_wall_clock_seconds"] = wall_clock
        doc["server"]["train_count"] = len(train)
        doc["server"]["validation_count"] = len(validation)
        doc["server"]["train_role_sha256"] = role_sha256(train_rows)
        doc["server"]["validation_role_sha256"] = role_sha256(validation_rows)
        if edit is not None:
            edit(doc)

    config = fx.rehash(case.config, adjust)
    root = Path(tempfile.mkdtemp(prefix="ftfr003-"))
    return Case(
        config, case.artifact, case.store, train, validation, root, train_rows, validation_rows
    )


def mount(data_dir: Path) -> str:
    data_dir.mkdir(mode=0o700)
    return "mounted"


__all__ = [
    "Case",
    "assignment_rows",
    "build",
    "ctv",
    "fx",
    "model_files",
    "mount",
    "split",
    "t7",
]
