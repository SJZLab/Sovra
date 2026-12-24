#!/usr/bin/env python3
"""FTF-0707 -- Chat template validation (no-network task tests).

Everything runs through the real path: a small real base artifact (real `tokenizers` tokenizer with
real added special tokens, real `tokenizer_config.json` carrying the chat template, real
safetensors) is served by FTF-0706's in-memory versioned bucket and loaded by
`prepare_training_job`, which runs the FTF-0707 preflight (`validate_chat_template`) before the
dataset mount and every training conversation (`validate_training_conversations`) after it. The
conversations are real FTF-0506 canonical records built by `normalize_conversation`, with tool
arguments validated by the real FTF-0405 `validate_instance`.

Two template families that differ in special tokens and tool format:
  - CHATML: `<|im_start|>role ... <|im_end|>`, no BOS, tools as JSON lines inside `<tools>`, tool
    calls as `<tool_call>` JSON carrying the id, results as `<tool_response id=...>`;
  - INST: `<s>` BOS from the template (and a tokenizer post-processor that would add a second one),
    `[INST] ... [/INST]`, `</s>` after each answer, `[AVAILABLE_TOOLS]` JSON, `[TOOL_CALLS]` JSON
    list with ids, `[TOOL_RESULTS]` JSON with `call_id`.

Acceptance: "Golden conversation serialization matches actual train/inference template/special
tokens and masks." Negative: "Double special tokens, absent assistant mask and wrong tool chat
format fail preflight."

Run directly: uv run python3 tests/tasks/test_ftf_0707.py
"""

from __future__ import annotations

import importlib.util
import json
import logging
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from tokenizers import Tokenizer, models, pre_tokenizers, processors  # noqa: E402
from workers.data.canonical_conversation_normalizer import normalize_conversation  # noqa: E402
from workers.training import base_artifact_loading as bal  # noqa: E402
from workers.training import chat_template_validation as ctv  # noqa: E402
from workers.training.training_job_preparation import prepare_training_job  # noqa: E402

from app.services.json_schema_tool_validation import validate_instance  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ftf0706_task", ROOT / "tests/tasks/test_ftf_0706.py"
)
assert _spec is not None and _spec.loader is not None
fx: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf0706_task"] = fx
_spec.loader.exec_module(fx)

FAILURES: list[str] = []
CID = "FTF-0707"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


# -- two real template families ----------------------------------------------------------------

CHATML_SPECIALS = [
    "<|im_start|>",
    "<|im_end|>",
    "<tools>",
    "</tools>",
    "<tool_call>",
    "</tool_call>",
    "<tool_response>",
    "</tool_response>",
]

CHATML_TEMPLATE = (
    "{% if tools %}<|im_start|>system\n"
    "{% if messages[0].role == 'system' %}{{ messages[0].content }}\n{% endif %}"
    "<tools>\n{% for t in tools %}{{ t | tojson }}\n{% endfor %}</tools><|im_end|>\n"
    "{% elif messages[0].role == 'system' %}"
    "<|im_start|>system\n{{ messages[0].content }}<|im_end|>\n"
    "{% endif %}"
    "{% for m in messages %}"
    "{% if m.role == 'user' %}<|im_start|>user\n{{ m.content }}<|im_end|>\n"
    "{% elif m.role == 'assistant' %}<|im_start|>assistant\n{{ m.content }}"
    "{% for c in m.tool_calls or [] %}<tool_call>\n"
    '{{ {"id": c.id, "name": c.function.name, "arguments": c.function.arguments} | tojson }}\n'
    "</tool_call>{% endfor %}<|im_end|>\n"
    "{% elif m.role == 'tool' %}<|im_start|>tool\n<tool_response> {{ m.tool_call_id }}\n"
    "{{ m.content }}\n</tool_response><|im_end|>\n"
    "{% endif %}{% endfor %}"
    "{% if add_generation_prompt %}<|im_start|>assistant\n{% endif %}"
)

INST_SPECIALS = [
    "<s>",
    "</s>",
    "[INST]",
    "[/INST]",
    "[SYSTEM_PROMPT]",
    "[/SYSTEM_PROMPT]",
    "[AVAILABLE_TOOLS]",
    "[/AVAILABLE_TOOLS]",
    "[TOOL_CALLS]",
    "[TOOL_RESULTS]",
    "[/TOOL_RESULTS]",
]

INST_TEMPLATE = (
    "{{ bos_token }}"
    "{% if tools %}[AVAILABLE_TOOLS] {{ tools | tojson }}[/AVAILABLE_TOOLS]{% endif %}"
    "{% for m in messages %}"
    "{% if m.role == 'system' %}[SYSTEM_PROMPT] {{ m.content }}[/SYSTEM_PROMPT]"
    "{% elif m.role == 'user' %}[INST] {{ m.content }}[/INST]"
    "{% elif m.role == 'assistant' %}"
    "{% if m.tool_calls %}[TOOL_CALLS] ["
    "{% for c in m.tool_calls %}"
    '{{ {"name": c.function.name, "arguments": c.function.arguments, "id": c.id} | tojson }}'
    "{% if not loop.last %}, {% endif %}{% endfor %}]"
    "{% else %} {{ m.content }}{% endif %}{{ eos_token }}"
    "{% elif m.role == 'tool' %}"
    '[TOOL_RESULTS] {{ {"call_id": m.tool_call_id, "content": m.content} | tojson }}[/TOOL_RESULTS]'
    "{% endif %}{% endfor %}"
)

WEATHER_SCHEMA = {
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
    "additionalProperties": False,
}
TOOL_SCHEMAS = {"get_weather": WEATHER_SCHEMA}

GOLDEN_RAW = {
    "messages": [
        {"role": "system", "content": "you are a weather helper"},
        {"role": "user", "content": "weather in Paris"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_1", "name": "get_weather", "arguments": {"city": "Paris"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "name": "get_weather", "content": "sunny"},
        {"role": "assistant", "content": "it is sunny in Paris"},
        {"role": "user", "content": "thanks"},
        {"role": "assistant", "content": "you are welcome"},
    ],
    "metadata": {},
}


def canonical(
    raw: dict[str, Any], *, tools: dict[str, Any] | None = None
) -> ctv.TrainingConversation:
    """A real FTF-0506 canonical record (tool arguments checked by the real FTF-0405 validator)."""
    schemas = TOOL_SCHEMAS if tools is None else tools
    record = normalize_conversation(
        source_type="jsonl",
        source_record_index=0,
        raw_record=raw,
        tool_schemas=schemas,
        tool_argument_validator=validate_instance,
        record_id="r-1",
    )
    return ctv.TrainingConversation(
        messages=tuple(m.to_canonical() for m in record.messages), tool_schemas=schemas
    )


def plain(*turns: tuple[str, str]) -> dict[str, Any]:
    return {"messages": [{"role": r, "content": c} for r, c in turns], "metadata": {}}


# -- the artifact the worker loads ---------------------------------------------------------------

VOCAB_TEXT = (
    "bot end Sunny 22C "
    "system user assistant tool you are a weather helper in Paris it is sunny thanks welcome "
    "hello world again call_1 get_weather city type object function name parameters properties "
    'string required additionalProperties false id arguments call_id content {" ": ", "}, '
    '": {" "}}, "}}} "}]  "}}, \', \'} } ]  ["  [{" {"} "}} ": ": [" "], false} "}}] }}} }}}] "}'
)


def tokenizer_json(
    specials: list[str], *, bos_post_processor: bool = False, plain_added: tuple[str, ...] = ()
) -> bytes:
    pre = pre_tokenizers.Whitespace()
    words: list[str] = ["[UNK]"]
    for piece, _ in pre.pre_tokenize_str(VOCAB_TEXT + " " + json.dumps([WEATHER_SCHEMA])):
        if piece not in words:
            words.append(piece)
    tok = Tokenizer(models.WordLevel(vocab={w: i for i, w in enumerate(words)}, unk_token="[UNK]"))
    tok.pre_tokenizer = pre
    tok.add_special_tokens(specials)
    tok.add_tokens(list(plain_added))  # added tokens with special=False (still matched whole)
    if bos_post_processor:
        bos = tok.token_to_id("<s>")
        tok.post_processor = processors.TemplateProcessing(
            single="<s> $A", pair="<s> $A $B", special_tokens=[("<s>", bos)]
        )
    return tok.to_str().encode("utf-8")


@dataclass(frozen=True)
class Family:
    name: str
    specials: list[str]
    template: str
    config: dict[str, Any]
    bos_post_processor: bool = False
    plain_added: tuple[str, ...] = ()


CHATML = Family("chatml", CHATML_SPECIALS, CHATML_TEMPLATE, {"eos_token": "<|im_end|>"})
INST = Family(
    "inst",
    INST_SPECIALS,
    INST_TEMPLATE,
    {"bos_token": "<s>", "eos_token": "</s>"},
    bos_post_processor=True,
)


def artifact_files(
    family: Family, template: str | None = None, **config_over: Any
) -> dict[str, bytes]:
    doc: dict[str, Any] = {"unk_token": "[UNK]", **family.config}
    if template is not None or "chat_template" not in config_over:
        doc["chat_template"] = family.template if template is None else template
    doc.update(config_over)
    doc = {k: v for k, v in doc.items() if v is not None}
    return {
        "config.json": fx.config_json(vocab_size=256),
        "tokenizer.json": tokenizer_json(
            family.specials,
            bos_post_processor=family.bos_post_processor,
            plain_added=family.plain_added,
        ),
        "tokenizer_config.json": json.dumps(doc).encode("utf-8"),
        "model.safetensors": fx.safetensors_bytes(rows=256),
    }


@dataclass
class Outcome:
    prepared: Any = None
    error: Exception | None = None
    mounted: int = 0
    job_dir_exists_after: bool = False
    root: Path = field(default_factory=lambda: Path(tempfile.mkdtemp(prefix="ftf0707-")))


def prepare(
    files: dict[str, bytes], conversations: list[ctv.TrainingConversation], *, max_seq: int = 1024
) -> Outcome:
    case = fx.build_case(files)
    config = case.config
    if max_seq != 2048:
        config = fx.rehash(
            config, lambda d: d["hyperparameters"].__setitem__("max_seq_length", max_seq)
        )
    out = Outcome()

    def mount(data_dir: Path) -> str:
        out.mounted += 1
        data_dir.mkdir(mode=0o700)
        (data_dir / "train.jsonl").write_text("rows")
        return "mounted"

    try:
        out.prepared = prepare_training_job(
            config,
            case.artifact,
            connection=fx.CONNECTION,
            workspace_root=out.root,
            mount_datasets=mount,
            training_conversations=lambda _m: conversations,
            fetch=case.store.fetch,
        )
    except (bal.BaseArtifactLoadError, ctv.ChatTemplateValidationError) as exc:
        out.error = exc
    out.job_dir_exists_after = (out.root / config.config_sha256).exists()
    return out


def expect_refused(label: str, out: Outcome, code: str, *, before_mount: bool) -> None:
    err = out.error
    got = getattr(err, "code", None)
    check(
        f"{label}: refused {code} (got {got})",
        isinstance(err, ctv.ChatTemplateValidationError) and got == code,
    )
    check(f"{label}: code is declared", got in ctv.CHAT_TEMPLATE_ERROR_CODES)
    check(f"{label}: state failed", getattr(err, "state", None) == "failed")
    if before_mount:
        check(f"{label}: datasets never mounted", out.mounted == 0)
    check(f"{label}: job directory (data included) removed", out.job_dir_exists_after is False)
    if err is not None:
        text = str(err)
        check(
            f"{label}: error text carries no conversation content",
            all(w not in text for w in ("Paris", "sunny", "hello", "get_weather", "call_1")),
        )
        check(f"{label}: error has no exception chain", err.__cause__ is None)


def renderer_for(family: Family) -> ctv.ChatRenderer:
    out = prepare(artifact_files(family), [canonical(GOLDEN_RAW)])
    assert out.prepared is not None, out.error
    renderer: ctv.ChatRenderer = out.prepared.chat_renderer
    return renderer


def tokens_of(family: Family, ids: tuple[int, ...] | list[int]) -> list[str]:
    tok = Tokenizer.from_str(
        tokenizer_json(family.specials, bos_post_processor=family.bos_post_processor).decode()
    )
    return [str(tok.id_to_token(i)) for i in ids]


# -- goldens -----------------------------------------------------------------------------------

SCHEMA_JSON = (
    '{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object", '
    '"properties": {"city": {"type": "string"}}, "required": ["city"], '
    '"additionalProperties": false}}}'
)
GOLDEN_TEXT = {
    "chatml": (
        "<|im_start|>system\nyou are a weather helper\n<tools>\n" + SCHEMA_JSON + "\n</tools>"
        "<|im_end|>\n<|im_start|>user\nweather in Paris<|im_end|>\n<|im_start|>assistant\n"
        '<tool_call>\n{"id": "call_1", "name": "get_weather", "arguments": {"city": "Paris"}}\n'
        "</tool_call><|im_end|>\n<|im_start|>tool\n<tool_response> call_1\nsunny\n"
        "</tool_response><|im_end|>\n<|im_start|>assistant\nit is sunny in Paris<|im_end|>\n"
        "<|im_start|>user\nthanks<|im_end|>\n<|im_start|>assistant\nyou are welcome<|im_end|>\n"
    ),
    "inst": (
        "<s>[AVAILABLE_TOOLS] [" + SCHEMA_JSON + "][/AVAILABLE_TOOLS]"
        "[SYSTEM_PROMPT] you are a weather helper[/SYSTEM_PROMPT][INST] weather in Paris[/INST]"
        '[TOOL_CALLS] [{"name": "get_weather", "arguments": {"city": "Paris"}, "id": "call_1"}]</s>'
        '[TOOL_RESULTS] {"call_id": "call_1", "content": "sunny"}[/TOOL_RESULTS]'
        " it is sunny in Paris</s>[INST] thanks[/INST] you are welcome</s>"
    ),
}
_SCHEMA_TOKENS = (
    '{" type ": " function ", " function ": {" name ": " get_weather ", " parameters ": {" '
    'type ": " object ", " properties ": {" city ": {" type ": " string "}}, " required ": [" '
    'city "], " additionalProperties ": false'
).split(" ")
_CHATML_CALL = (
    '{" id ": " call_1 ", " name ": " get_weather ", " arguments ": {" city ": " Paris "}}'
)
_INST_CALL = (
    '[{" name ": " get_weather ", " arguments ": {" city ": " Paris "}, " id ": " call_1 "}]'
)
GOLDEN_TOKENS = {
    "chatml": (
        ["<|im_start|>", "system", "you", "are", "a", "weather", "helper", "<tools>"]
        + _SCHEMA_TOKENS
        + ["}}}", "</tools>", "<|im_end|>", "<|im_start|>", "user", "weather", "in", "Paris"]
        + ["<|im_end|>", "<|im_start|>", "assistant", "<tool_call>"]
        + _CHATML_CALL.split(" ")
        + ["</tool_call>", "<|im_end|>", "<|im_start|>", "tool", "<tool_response>", "call_1"]
        + ["sunny", "</tool_response>", "<|im_end|>", "<|im_start|>", "assistant", "it", "is"]
        + ["sunny", "in", "Paris", "<|im_end|>", "<|im_start|>", "user", "thanks", "<|im_end|>"]
        + ["<|im_start|>", "assistant", "you", "are", "welcome", "<|im_end|>"]
    ),
    "inst": (
        ["<s>", "[AVAILABLE_TOOLS]", '[{"']
        + _SCHEMA_TOKENS[1:]
        + ["}}}]", "[/AVAILABLE_TOOLS]", "[SYSTEM_PROMPT]", "you", "are", "a", "weather"]
        + ["helper", "[/SYSTEM_PROMPT]", "[INST]", "weather", "in", "Paris", "[/INST]"]
        + ["[TOOL_CALLS]"]
        + _INST_CALL.split(" ")
        + ["</s>", "[TOOL_RESULTS]", '{"', "call_id", '":', '"', "call_1", '",', '"']
        + ["content", '":', '"', "sunny", '"}', "[/TOOL_RESULTS]", "it", "is", "sunny", "in"]
        + ["Paris", "</s>", "[INST]", "thanks", "[/INST]", "you", "are", "welcome", "</s>"]
    ),
}
GOLDEN_SUPERVISED = {
    "chatml": (
        ["<tool_call>"]
        + _CHATML_CALL.split(" ")
        + ["</tool_call>", "<|im_end|>", "it", "is", "sunny", "in", "Paris", "<|im_end|>"]
        + ["you", "are", "welcome", "<|im_end|>"]
    ),
    "inst": (
        ["[TOOL_CALLS]"]
        + _INST_CALL.split(" ")
        + ["</s>", "it", "is", "sunny", "in", "Paris", "</s>", "you", "are", "welcome", "</s>"]
    ),
}


def golden_suite() -> None:
    conversation = canonical(GOLDEN_RAW)
    for family in (CHATML, INST):
        label = f"golden[{family.name}]"
        out = prepare(artifact_files(family), [conversation])
        check(f"{label}: the real job preparation passes ({out.error})", out.prepared is not None)
        if out.prepared is None:
            continue
        check(
            f"{label}: one training conversation validated",
            out.prepared.training_conversations == 1,
        )
        check(f"{label}: mounted once, after the preflight", out.mounted == 1)
        renderer: ctv.ChatRenderer = out.prepared.chat_renderer
        messages, tools = ctv._template_messages(conversation)
        text = renderer.render(messages, tools, add_generation_prompt=False)
        check(
            f"{label}: rendered text equals the golden serialization",
            text == GOLDEN_TEXT[family.name],
        )
        example = renderer.build_training_example(conversation, max_seq_length=1024)
        tokens = tokens_of(family, example.input_ids)
        check(f"{label}: token-for-token golden ({tokens})", tokens == GOLDEN_TOKENS[family.name])
        check(f"{label}: no unknown token in the golden", "[UNK]" not in tokens)
        supervised = [t for t, m in zip(tokens, example.assistant_mask, strict=True) if m]
        check(
            f"{label}: assistant-only mask, golden ({supervised})",
            supervised == GOLDEN_SUPERVISED[family.name],
        )
        check(
            f"{label}: labels are the ids on assistant tokens and IGNORE_INDEX elsewhere",
            example.labels
            == tuple(
                i if m else ctv.IGNORE_INDEX
                for i, m in zip(example.input_ids, example.assistant_mask, strict=True)
            )
            and len(example.labels) == len(example.input_ids)
            and example.truncated_tokens == 0,
        )
        unsupervised = {t for t, m in zip(tokens, example.assistant_mask, strict=True) if not m}
        check(
            f"{label}: no user/system/tool token supervised",
            {
                "user",
                "system",
                "tool",
                "thanks",
                "helper",
                "[INST]",
                "<tools>",
                "<tool_response>",
                "[TOOL_RESULTS]",
                "[/INST]",
            }
            & set(supervised)
            == set()
            and "thanks" in unsupervised,
        )
        # Train vs inference parity: the ids the trainer sees before each assistant turn equal the
        # ids the inference path builds for that conversation prefix with the generation prompt.
        assistant_at = [k for k, m in enumerate(conversation.messages) if m["role"] == "assistant"]
        for k in assistant_at:
            prompt = ctv.TrainingConversation(
                messages=conversation.messages[:k], tool_schemas=conversation.tool_schemas
            )
            ids = renderer.inference_prompt_ids(prompt)
            n = len(ids)
            if k == assistant_at[0]:
                check(
                    f"{label}: nothing before the first assistant turn is supervised",
                    not any(example.assistant_mask[:n]),
                )
            check(
                f"{label}: training ids continue the inference prompt for turn {k}",
                example.input_ids[:n] == ids and example.assistant_mask[n] == 1,
            )
        # The generation prompt is the template's own: ChatML opens an assistant header, INST none.
        last_prompt = ctv.TrainingConversation(
            messages=conversation.messages[:-1], tool_schemas=conversation.tool_schemas
        )
        prompt_tokens = tokens_of(family, renderer.inference_prompt_ids(last_prompt))
        expected_tail = (
            ["<|im_start|>", "assistant"] if family is CHATML else ["[INST]", "thanks", "[/INST]"]
        )
        check(
            f"{label}: inference prompt ends with the template's generation prompt",
            prompt_tokens[-len(expected_tail) :] == expected_tail,
        )
        shutil.rmtree(out.root, ignore_errors=True)

    # INST: the tokenizer's own post-processor adds `<s>`; the template already emits it. The one
    # path tokenizes with add_special_tokens=False, so the tensors carry exactly one BOS.
    renderer = renderer_for(INST)
    example = renderer.build_training_example(conversation, max_seq_length=1024)
    tok = Tokenizer.from_str(tokenizer_json(INST_SPECIALS, bos_post_processor=True).decode())
    bos = tok.token_to_id("<s>")
    doubled = tok.encode(GOLDEN_TEXT["inst"]).ids
    check("special tokens: the tokenizer's defaults would double BOS", doubled[:2] == [bos, bos])
    check(
        "special tokens: the trainer tensors carry exactly one BOS",
        example.input_ids.count(bos) == 1,
    )

    # Real FTF-0506 records: a plain no-tool conversation passes both families too.
    simple = canonical(plain(("user", "hello"), ("assistant", "world")), tools={})
    for family in (CHATML, INST):
        out = prepare(artifact_files(family), [simple, conversation])
        check(
            f"plain[{family.name}]: two conversations validated",
            getattr(out.prepared, "training_conversations", 0) == 2,
        )


# -- negatives ---------------------------------------------------------------------------------


def chatml_variant(old: str, new: str) -> str:
    assert old in CHATML_TEMPLATE, old
    return CHATML_TEMPLATE.replace(old, new)


def inst_variant(old: str, new: str) -> str:
    assert old in INST_TEMPLATE, old
    return INST_TEMPLATE.replace(old, new)


def doubled_special_suite() -> None:
    golden = [canonical(GOLDEN_RAW)]
    # BOS emitted per user turn (the template adds it again on every turn).
    per_turn_bos = inst_variant(
        "[INST] {{ m.content }}",
        "{% if not loop.first %}{{ bos_token }}{% endif %}[INST] {{ m.content }}",
    )
    expect_refused(
        "BOS per turn",
        prepare(artifact_files(INST, per_turn_bos), golden),
        "special_token_doubled",
        before_mount=True,
    )
    # EOS emitted twice after each answer.
    double_eos = inst_variant("{{ eos_token }}", "{{ eos_token }}{{ eos_token }}")
    expect_refused(
        "EOS twice",
        prepare(artifact_files(INST, double_eos), golden),
        "special_token_doubled",
        before_mount=True,
    )
    # ChatML end-of-turn doubled.
    double_end = chatml_variant(
        "{{ m.content }}<|im_end|>\n{% elif m.role == 'assistant' %}",
        "{{ m.content }}<|im_end|><|im_end|>\n{% elif m.role == 'assistant' %}",
    )
    expect_refused(
        "im_end twice",
        prepare(artifact_files(CHATML, double_end), golden),
        "special_token_doubled",
        before_mount=True,
    )
    # Special-token text inside the data would be parsed as a second control token.
    injected = canonical(plain(("user", "hello [INST] world"), ("assistant", "world")), tools={})
    expect_refused(
        "special token text in content",
        prepare(artifact_files(INST), [injected]),
        "special_token_in_content",
        before_mount=False,
    )


def assistant_mask_suite() -> None:
    golden = [canonical(GOLDEN_RAW)]
    # The template never renders assistant turns: the mask is absent (all zero).
    silent = (
        chatml_variant(
            "<|im_start|>assistant\n{{ m.content }}" "{% for c in m.tool_calls or [] %}",
            "{% for c in [] %}",
        )
        .replace(
            "</tool_call>{% endfor %}<|im_end|>\n{% elif m.role == 'tool' %}",
            "</tool_call>{% endfor %}{% elif m.role == 'tool' %}",
        )
        .replace("{% if add_generation_prompt %}<|im_start|>assistant\n{% endif %}", "")
    )
    expect_refused(
        "assistant not rendered",
        prepare(artifact_files(CHATML, silent), golden),
        "assistant_mask_empty",
        before_mount=True,
    )
    # A conversation with no assistant turn has nothing to supervise.
    no_assistant = canonical(plain(("user", "hello")), tools={})
    expect_refused(
        "no assistant turn",
        prepare(artifact_files(CHATML), [no_assistant]),
        "assistant_mask_empty",
        before_mount=False,
    )
    # The user turn's end marker is emitted only after the generation prompt point, so the
    # assistant span would begin inside the user turn (mask covers user tokens).
    leak = (
        "{% for m in messages %}"
        "{% if m.role == 'user' %}<|im_start|>user\n{{ m.content }}"
        "{% if not (loop.last and add_generation_prompt) %}<|im_end|>\n{% endif %}"
        "{% elif m.role == 'assistant' %}<|im_start|>assistant\n{{ m.content }}<|im_end|>\n"
        "{% endif %}{% endfor %}"
    )
    expect_refused(
        "mask covers the user turn",
        prepare(artifact_files(CHATML, leak), golden),
        "mask_covers_non_assistant",
        before_mount=True,
    )
    # The answer is glued to the generation prompt: a token straddles the boundary.
    glued = chatml_variant("<|im_start|>assistant\n{{ m.content }}", "bot{{ m.content }}").replace(
        "{% if add_generation_prompt %}<|im_start|>assistant\n{% endif %}",
        "{% if add_generation_prompt %}bot{% endif %}",
    )
    expect_refused(
        "answer glued to the generation prompt",
        prepare(artifact_files(CHATML, glued), golden),
        "train_inference_mismatch",
        before_mount=True,
    )
    # The next user turn is glued to the answer: a token straddles the end of the assistant span.
    glued_end = (
        "{% for m in messages %}{% if m.role == 'user' %}{{ m.content }}\n"
        "{% else %}bot : {{ m.content }}{% endif %}{% endfor %}"
        "{% if add_generation_prompt %}bot : {% endif %}"
    )
    expect_refused(
        "token straddles the end of the assistant span",
        prepare(artifact_files(CHATML, glued_end), golden),
        "mask_boundary_unaligned",
        before_mount=True,
    )


def tool_format_suite() -> None:
    golden = [canonical(GOLDEN_RAW)]
    cases = {
        "tool calls not rendered": chatml_variant(
            "{% for c in m.tool_calls or [] %}", "{% for c in [] %}"
        ),
        "tool call id dropped": chatml_variant('{"id": c.id, ', "{"),
        "tool arguments as a Python repr": chatml_variant(
            '"arguments": c.function.arguments} | tojson }}',
            '"arguments": 0} | tojson }} {{ c.function.arguments }}',
        ),
        "tool schema as name only": chatml_variant("{{ t | tojson }}", "{{ t.function.name }}"),
        "tool result id dropped": chatml_variant(
            "<tool_response> {{ m.tool_call_id }}\n", "<tool_response>\n"
        ),
        "tool role not rendered": chatml_variant(
            "{% elif m.role == 'tool' %}<|im_start|>tool", "{% elif false %}<|im_start|>tool"
        ),
    }
    for label, template in cases.items():
        expect_refused(
            label,
            prepare(artifact_files(CHATML, template), golden),
            "tool_format_unsupported",
            before_mount=False,
        )

    # Short ids that also occur inside other text ("1" in "District 1", "0" in "10 degrees") must
    # still be rendered by the template itself, and so must the tool name and the result text.
    def short_ids(call_id: str, city: str, result: str) -> ctv.TrainingConversation:
        return canonical(
            {
                "messages": [
                    {"role": "user", "content": "weather"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {"id": call_id, "name": "get_weather", "arguments": {"city": city}}
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": "get_weather",
                        "content": result,
                    },
                    {"role": "assistant", "content": "done"},
                ],
                "metadata": {},
            }
        )

    numeric = [short_ids("1", "District 1", "1 sunny"), short_ids("0", "Paris", "10 degrees")]
    for label, template in {
        "short call id dropped": chatml_variant('{"id": c.id, ', "{"),
        "short result id dropped": chatml_variant(
            "<tool_response> {{ m.tool_call_id }}\n", "<tool_response>\n"
        ),
        "tool call name dropped": chatml_variant('"name": c.function.name, ', ""),
        "tool result content dropped": chatml_variant(
            "{{ m.content }}\n</tool_response>", "</tool_response>"
        ),
    }.items():
        for index, conversation in enumerate(numeric):
            expect_refused(
                f"{label} (conversation {index})",
                prepare(artifact_files(CHATML, template), [conversation]),
                "tool_format_unsupported",
                before_mount=False,
            )
    inst_no_ids = inst_variant(', "id": c.id}', "}").replace(
        '{"call_id": m.tool_call_id, "content": m.content}', '{"content": m.content}'
    )
    for index, conversation in enumerate(numeric):
        expect_refused(
            f"INST ids dropped (short ids, conversation {index})",
            prepare(artifact_files(INST, inst_no_ids), [conversation]),
            "tool_format_unsupported",
            before_mount=False,
        )
    for family in (CHATML, INST):
        out = prepare(artifact_files(family), numeric)
        check(
            f"short ids rendered by {family.name}: prepared ({out.error})", out.prepared is not None
        )
    inst_schema = inst_variant("{{ tools | tojson }}", "{{ tools | length }}")
    expect_refused(
        "INST tool schema not rendered",
        prepare(artifact_files(INST, inst_schema), golden),
        "tool_format_unsupported",
        before_mount=False,
    )
    # A tool-less template still serves a tool-less job: tool format is judged on real tool data.
    no_tools = chatml_variant("{% for c in m.tool_calls or [] %}", "{% for c in [] %}")
    simple = canonical(plain(("user", "hello"), ("assistant", "world")), tools={})
    out = prepare(artifact_files(CHATML, no_tools), [simple])
    check("tool-less template, tool-less data: prepared", out.prepared is not None)
    # A template that renders only the function object of each tool still preserves the schema.
    function_only = chatml_variant("{{ t | tojson }}", "{{ t.function | tojson }}")
    out = prepare(artifact_files(CHATML, function_only), golden)
    check(f"tool schema as the function object: prepared ({out.error})", out.prepared is not None)
    check(
        "tojson keeps non-ASCII text as is (transformers filter)",
        ctv._tojson({"city": "Zürich"}) == '{"city": "Zürich"}'
        and ctv._tojson([1], indent=2) == "[\n  1\n]",
    )


def role_suite() -> None:
    golden = [canonical(GOLDEN_RAW)]
    no_system = (
        "{% for m in messages %}"
        "{% if m.role == 'user' %}<|im_start|>user\n{{ m.content }}<|im_end|>\n"
        "{% elif m.role == 'assistant' %}<|im_start|>assistant\n{{ m.content }}<|im_end|>\n"
        "{% endif %}{% endfor %}"
        "{% if add_generation_prompt %}<|im_start|>assistant\n{% endif %}"
    )
    with_system = canonical(
        plain(("system", "you are a weather helper"), ("user", "hello"), ("assistant", "world")),
        tools={},
    )
    expect_refused(
        "system role not handled",
        prepare(artifact_files(CHATML, no_system), [with_system]),
        "role_unhandled",
        before_mount=False,
    )
    # Assistant header rendered but its text dropped.
    no_text = chatml_variant("<|im_start|>assistant\n{{ m.content }}", "<|im_start|>assistant\n")
    expect_refused(
        "assistant text not rendered",
        prepare(artifact_files(CHATML, no_text), golden),
        "role_unhandled",
        before_mount=True,
    )
    raising = (
        "{% for m in messages %}{% if m.role == 'system' %}"
        "{{ raise_exception('System role not supported') }}{% endif %}"
        "{{ m.role }} : {{ m.content }}"
        "{% if m.role == 'assistant' %}{{ eos_token }}{% endif %}\n{% endfor %}"
        "{% if add_generation_prompt %}assistant : {% endif %}"
    )
    expect_refused(
        "template rejects a role",
        prepare(artifact_files(CHATML, raising), [with_system]),
        "conversation_invalid",
        before_mount=False,
    )


def truncation_suite() -> None:
    long_answer = " ".join(["world"] * 1100)
    long = canonical(plain(("user", "hello"), ("assistant", long_answer)), tools={})
    expect_refused(
        "assistant turn cut by max_seq_length",
        prepare(artifact_files(CHATML), [long]),
        "assistant_turn_truncated",
        before_mount=False,
    )
    # A long unsupervised tail is cut explicitly and counted, never silently.
    tail = canonical(
        plain(("user", "hello"), ("assistant", "world"), ("user", " ".join(["hello"] * 1100))),
        tools={},
    )
    renderer = renderer_for(CHATML)
    example = renderer.build_training_example(tail, max_seq_length=1024)
    check(
        "unsupervised tail: cut explicitly with the count recorded",
        len(example.input_ids) == 1024
        and example.truncated_tokens > 0
        and any(example.assistant_mask),
    )
    # Exact boundary: the last supervised token at index L-1 fits L, and L-1 cuts it.
    short = canonical(plain(("user", "hello"), ("assistant", "world")), tools={})
    whole = renderer.build_training_example(short, max_seq_length=1024)
    n = len(whole.input_ids)
    check("boundary: the last token is supervised", whole.assistant_mask[-1] == 1)
    fits = renderer.build_training_example(short, max_seq_length=n)
    check("boundary: a sequence of exactly L tokens fits L", fits == whole)
    try:
        renderer.build_training_example(short, max_seq_length=n - 1)
        got: Any = None
    except ctv.ChatTemplateValidationError as exc:
        got = exc.code
    check(
        f"boundary: L-1 cuts the last supervised token (got {got})",
        got == "assistant_turn_truncated",
    )
    out = prepare(artifact_files(CHATML), [long], max_seq=2048)
    check("the job's own max_seq_length is used (2048 fits)", out.prepared is not None)


def template_suite() -> None:
    golden = [canonical(GOLDEN_RAW)]
    expect_refused(
        "no chat template",
        prepare(artifact_files(CHATML, chat_template=None), golden),
        "chat_template_missing",
        before_mount=True,
    )
    expect_refused(
        "template does not compile",
        prepare(artifact_files(CHATML, "{% for m in messages %}"), golden),
        "chat_template_invalid",
        before_mount=True,
    )
    expect_refused(
        "template calls an undefined global",
        prepare(artifact_files(CHATML, "{{ strftime_now('%Y') }}" + CHATML_TEMPLATE), golden),
        "chat_template_invalid",
        before_mount=True,
    )
    # The render up to a user turn is not a prefix of the render that adds the answer.
    trailing = CHATML_TEMPLATE + "{% if messages[-1].role == 'user' %}end\n{% endif %}"
    expect_refused(
        "a trailing marker only after user turns",
        prepare(artifact_files(CHATML, trailing), golden),
        "template_prefix_unstable",
        before_mount=True,
    )
    unstable = "{{ messages | length }}\n" + CHATML_TEMPLATE
    expect_refused(
        "render depends on the conversation length",
        prepare(artifact_files(CHATML, unstable), golden),
        "template_prefix_unstable",
        before_mount=True,
    )
    other_prompt = chatml_variant(
        "{% if add_generation_prompt %}<|im_start|>assistant\n{% endif %}",
        "{% if add_generation_prompt %}<|im_start|>user\n{% endif %}",
    )
    expect_refused(
        "inference prompt differs from training",
        prepare(artifact_files(CHATML, other_prompt), golden),
        "train_inference_mismatch",
        before_mount=True,
    )
    # Only whitespace differs: the same WordLevel ids, but not the same text the trainer sees (a
    # byte-level tokenizer would differ), so text-level parity refuses it as well.
    spaced_prompt = chatml_variant(
        "{% if add_generation_prompt %}<|im_start|>assistant\n{% endif %}",
        "{% if add_generation_prompt %}<|im_start|>assistant \n{% endif %}",
    )
    expect_refused(
        "generation prompt differs only in whitespace",
        prepare(artifact_files(CHATML, spaced_prompt), golden),
        "train_inference_mismatch",
        before_mount=True,
    )
    expect_refused(
        "empty training split",
        prepare(artifact_files(CHATML), []),
        "no_training_conversations",
        before_mount=False,
    )
    bad_shape = ctv.TrainingConversation(
        messages=({"role": "human", "content": [{"type": "text", "text": "hello"}]},),
        tool_schemas={},
    )
    expect_refused(
        "non-canonical role",
        prepare(artifact_files(CHATML), [bad_shape]),
        "conversation_invalid",
        before_mount=False,
    )
    extra = ctv.TrainingConversation(
        messages=(
            {"role": "user", "content": [{"type": "text", "text": "hello"}], "tool_call_id": "x"},
            {"role": "assistant", "content": [{"type": "text", "text": "world"}]},
        ),
        tool_schemas={},
    )
    expect_refused(
        "unexpected field",
        prepare(artifact_files(CHATML), [extra]),
        "conversation_invalid",
        before_mount=False,
    )
    # The template on disk must be the one FTF-0706 verified.
    out = prepare(artifact_files(CHATML), golden)
    if out.prepared is not None:
        base = out.prepared.base
        path = base.directory / "tokenizer_config.json"
        doc = json.loads(path.read_bytes())
        doc["chat_template"] = doc["chat_template"] + " "
        path.write_text(json.dumps(doc))
        try:
            ctv.ChatRenderer.from_base(base)
            err: Any = None
        except ctv.ChatTemplateValidationError as exc:
            err = exc
        check(
            "template changed after the verified load is refused",
            err is not None and err.code == "chat_template_digest_mismatch",
        )


def _msg(role: str, text: str = "hello", **extra: Any) -> dict[str, Any]:
    return {"role": role, "content": [{"type": "text", "text": text}], **extra}


def _call(call_id: Any = "c1", name: Any = "get_weather", arguments: Any = None) -> dict[str, Any]:
    return {
        "id": call_id,
        "name": name,
        "arguments": {"city": "Paris"} if arguments is None else arguments,
    }


def shape_suite() -> None:
    """Strict FTF-0506 canonical shape: anything else is `conversation_invalid`, never guessed."""
    renderer = renderer_for(CHATML)
    user, answer = _msg("user"), _msg("assistant", "world")
    with_call = _msg("assistant", "", tool_calls=[_call()])
    result = _msg("tool", "sunny", tool_call_id="c1")
    cases: dict[str, tuple[Any, Any]] = {
        "messages a string": ("abc", TOOL_SCHEMAS),
        "messages empty": ((), TOOL_SCHEMAS),
        "message not an object": (("x", answer), TOOL_SCHEMAS),
        "role missing": (({"content": []}, answer), TOOL_SCHEMAS),
        "role unknown": ((_msg("human"), answer), TOOL_SCHEMAS),
        "content missing": (({"role": "user"}, answer), TOOL_SCHEMAS),
        "unexpected key": ((_msg("user", extra=1), answer), TOOL_SCHEMAS),
        "content a bare string": (({"role": "user", "content": "hello"}, answer), TOOL_SCHEMAS),
        "content part a bare string": (
            ({"role": "user", "content": ["hello"]}, answer),
            TOOL_SCHEMAS,
        ),
        "text part not a string": (
            ({"role": "user", "content": [{"type": "text", "text": 1}]}, answer),
            TOOL_SCHEMAS,
        ),
        "text part extra key": (
            ({"role": "user", "content": [{"type": "text", "text": "a", "x": 1}]}, answer),
            TOOL_SCHEMAS,
        ),
        "json part extra key": (
            ({"role": "user", "content": [{"type": "json", "value": 1, "x": 1}]}, answer),
            TOOL_SCHEMAS,
        ),
        "image part": (
            ({"role": "user", "content": [{"type": "image", "url": "x"}]}, answer),
            TOOL_SCHEMAS,
        ),
        "name not a string": ((_msg("user", name=1), answer), TOOL_SCHEMAS),
        "tool_calls on a user turn": ((_msg("user", tool_calls=[_call()]), answer), TOOL_SCHEMAS),
        "tool_calls not a list": ((user, _msg("assistant", tool_calls="x")), TOOL_SCHEMAS),
        "tool_calls empty": ((user, _msg("assistant", tool_calls=[])), TOOL_SCHEMAS),
        "tool call not an object": ((user, _msg("assistant", tool_calls=["x"])), TOOL_SCHEMAS),
        "tool call missing a key": (
            (user, _msg("assistant", tool_calls=[{"id": "c1", "name": "get_weather"}])),
            TOOL_SCHEMAS,
        ),
        "tool call id not a string": (
            (user, _msg("assistant", tool_calls=[_call(1)])),
            TOOL_SCHEMAS,
        ),
        "tool call id empty": ((user, _msg("assistant", tool_calls=[_call("")])), TOOL_SCHEMAS),
        "tool call id repeated": (
            (user, _msg("assistant", tool_calls=[_call(), _call()])),
            TOOL_SCHEMAS,
        ),
        "tool call id reused later": (
            (user, with_call, result, _msg("assistant", tool_calls=[_call()])),
            TOOL_SCHEMAS,
        ),
        "role in another case": ((_msg("User"), answer), TOOL_SCHEMAS),
        "role with whitespace": ((_msg(" user"), answer), TOOL_SCHEMAS),
        "content a tuple": (
            ({"role": "user", "content": ({"type": "text", "text": "hello"},)}, answer),
            TOOL_SCHEMAS,
        ),
        "part type in another case": (
            ({"role": "user", "content": [{"type": "Text", "text": "hello"}]}, answer),
            TOOL_SCHEMAS,
        ),
        "json part type with whitespace": (
            ({"role": "user", "content": [{"type": " json", "value": 1}]}, answer),
            TOOL_SCHEMAS,
        ),
        "tool result id in another case": (
            (user, with_call, _msg("tool", tool_call_id="C1")),
            TOOL_SCHEMAS,
        ),
        "tool name in another case": (
            (user, _msg("assistant", tool_calls=[_call(name="Get_weather")])),
            TOOL_SCHEMAS,
        ),
        "tool undeclared": ((user, _msg("assistant", tool_calls=[_call(name="x")])), TOOL_SCHEMAS),
        "tool name not a string": (
            (user, _msg("assistant", tool_calls=[_call(name=1)])),
            TOOL_SCHEMAS,
        ),
        "arguments not an object": (
            (user, _msg("assistant", tool_calls=[_call(arguments=[1])])),
            TOOL_SCHEMAS,
        ),
        "tool result without a call": ((user, answer, result), TOOL_SCHEMAS),
        "tool result id not a string": (
            (user, with_call, _msg("tool", tool_call_id=1)),
            TOOL_SCHEMAS,
        ),
        "tool result answered twice": ((user, with_call, result, result), TOOL_SCHEMAS),
        "tool result after a plain answer": (
            (
                user,
                _msg("assistant", "", tool_calls=[_call("a"), _call("b")]),
                _msg("tool", tool_call_id="a"),
                answer,
                _msg("tool", tool_call_id="b"),
            ),
            TOOL_SCHEMAS,
        ),
        "tool result after a later turn": (
            (
                user,
                with_call,
                result,
                _msg("assistant", "x"),
                user,
                _msg("tool", tool_call_id="c1"),
            ),
            TOOL_SCHEMAS,
        ),
        "tool_schemas not a mapping": ((user, answer), [("get_weather", WEATHER_SCHEMA)]),
        "tool schema name empty": ((user, answer), {"": WEATHER_SCHEMA}),
        "tool schema name not a string": ((user, answer), {1: WEATHER_SCHEMA}),
        "tool schema not an object": ((user, answer), {"get_weather": "x"}),
    }
    for label, (messages, schemas) in cases.items():
        try:
            renderer.build_training_example(
                ctv.TrainingConversation(messages=messages, tool_schemas=schemas),
                max_seq_length=1024,
            )
            got: Any = None
        except ctv.ChatTemplateValidationError as exc:
            got = exc.code
        except Exception as exc:  # noqa: BLE001
            got = type(exc).__name__
        check(f"shape: {label} -> conversation_invalid (got {got})", got == "conversation_invalid")
    # Lossless content: a JSON part renders as sorted compact-free JSON text, a name is kept.
    json_part = ctv.TrainingConversation(
        messages=(
            {
                "role": "user",
                "content": [{"type": "json", "value": {"b": 1, "a": "x"}}],
                "name": "u",
            },
            answer,
        ),
        tool_schemas={},
    )
    messages, _tools = ctv._template_messages(json_part)
    check(
        "shape: json part rendered losslessly and name kept",
        messages[0] == {"role": "user", "content": '{"a": "x", "b": 1}', "name": "u"},
    )
    multi = ctv._template_messages(
        ctv.TrainingConversation(
            messages=(
                user,
                _msg("assistant", "", tool_calls=[_call("a"), _call("b")]),
                _msg("tool", "1", tool_call_id="b"),
                _msg("tool", "2", tool_call_id="a"),
                answer,
            ),
            tool_schemas=TOOL_SCHEMAS,
        )
    )[0]
    check(
        "shape: parallel calls answered in any order keep their ids",
        [m.get("tool_call_id") for m in multi] == [None, None, "b", "a", None]
        and [c["id"] for c in cast("list[dict[str, Any]]", multi[1]["tool_calls"])] == ["a", "b"],
    )
    # Ids that differ only in case are distinct calls, each answered by its own result.
    cased = ctv.TrainingConversation(
        messages=(
            user,
            _msg("assistant", "", tool_calls=[_call("a"), _call("A")]),
            _msg("tool", "Sunny 22C", tool_call_id="A"),
            _msg("tool", "Sunny", tool_call_id="a"),
            answer,
        ),
        tool_schemas=TOOL_SCHEMAS,
    )
    try:
        renderer.build_training_example(cased, max_seq_length=1024)
        got = None
    except ctv.ChatTemplateValidationError as exc:
        got = exc.code
    check(
        f"shape: case-distinct call ids and capitalised results accepted (got {got})", got is None
    )
    # A template that trims message text (as Llama 3's does) still renders it.
    trim = (
        "{% for m in messages %}{{ m.role }} : {{ m.content | trim }}"
        "{% if m.role == 'assistant' %}{{ eos_token }}{% endif %}\n{% endfor %}"
        "{% if add_generation_prompt %}assistant : {% endif %}"
    )
    padded = ctv.TrainingConversation(
        messages=(_msg("user", "  hello  "), _msg("assistant", "  world  ")), tool_schemas={}
    )
    out = prepare(artifact_files(CHATML, trim), [padded])
    check(
        f"shape: padded text under a trimming template accepted ({out.error})",
        out.prepared is not None,
    )
    # The verified tokenizer_config.json must still be readable at render-build time.
    out = prepare(artifact_files(CHATML), [canonical(GOLDEN_RAW)])
    if out.prepared is not None:
        (out.prepared.base.directory / "tokenizer_config.json").unlink()
        try:
            ctv.ChatRenderer.from_base(out.prepared.base)
            got = None
        except ctv.ChatTemplateValidationError as exc:
            got = exc.code
        check("verified template file removed: refused", got == "chat_template_digest_mismatch")
    try:
        renderer.inference_prompt_ids(
            ctv.TrainingConversation(messages=(user, answer), tool_schemas={})
        )
        got = None
    except ctv.ChatTemplateValidationError as exc:
        got = exc.code
    check(
        "inference: a prompt ending in an assistant turn is refused", got == "conversation_invalid"
    )


def special_text_lookup_suite() -> None:
    """A special-token text the tokenizer knows only as a plain vocabulary entry (not an added
    special token) is still a special id (FTF-0706 already refuses a listed text missing from the
    vocabulary, so `token_to_id` never yields None on this path). Pins `ChatRenderer.from_base`
    against the tokenizers 0.23 `Optional[int]` lookup (FTF-R003-P1 moved tokenizers 0.20 to
    0.23)."""
    files = artifact_files(CHATML, additional_special_tokens=["Sunny"])
    out = prepare(files, [canonical(plain(("user", "hello"), ("assistant", "world")))])
    check(f"special lookup: prepared (got {out.error!r})", out.error is None)
    if out.prepared is None:
        return
    renderer = out.prepared.chat_renderer
    vocab_id = out.prepared.base.tokenizer.token_to_id("Sunny")
    check(
        "special lookup: plain-vocabulary special text is a special id",
        vocab_id is not None and vocab_id in renderer._special_ids,
    )
    shutil.rmtree(out.root, ignore_errors=True)


def round2_suite() -> None:
    """Control-plane RETURN of #1134: the end of turn is supervised, added tokens cannot be
    injected, the generation prompt is honoured, and an empty answer is refused."""
    golden = [canonical(GOLDEN_RAW)]
    # (1) No end-of-turn token after the answer: the model would never learn to stop.
    no_im_end = chatml_variant(
        "</tool_call>{% endfor %}<|im_end|>\n{% elif m.role == 'tool' %}",
        "</tool_call>{% endfor %}\n{% elif m.role == 'tool' %}",
    )
    no_eos = inst_variant("{% endif %}{{ eos_token }}", "{% endif %}")
    for label, family, template in (("ChatML", CHATML, no_im_end), ("INST", INST, no_eos)):
        expect_refused(
            f"{label} answer without end-of-turn token",
            prepare(artifact_files(family, template), golden),
            "assistant_end_not_supervised",
            before_mount=True,
        )
    for family in (CHATML, INST):
        renderer = renderer_for(family)
        example = renderer.build_training_example(canonical(GOLDEN_RAW), max_seq_length=1024)
        ends = [
            tokens_of(family, example.input_ids)[j - 1]
            for j in range(1, len(example.input_ids))
            if example.assistant_mask[j - 1] and not example.assistant_mask[j]
        ] + [tokens_of(family, example.input_ids)[-1]]
        check(
            f"{family.name}: every supervised turn ends with its end-of-turn token ({ends})",
            set(ends) == {"<|im_end|>" if family is CHATML else "</s>"},
        )
    # A pad token equal to the end-of-turn token (common for Llama/Mistral derivatives) is fine.
    for family, pad in ((CHATML, "<|im_end|>"), (INST, "</s>")):
        out = prepare(artifact_files(family, pad_token=pad), golden)
        check(
            f"{family.name}: pad token = end-of-turn accepted ({out.error})",
            out.prepared is not None,
        )
    # A plain-text added token is not an end-of-turn token.
    plain_end = Family(
        "chatml-plain-end",
        [t for t in CHATML_SPECIALS if t != "<|im_end|>"],
        CHATML_TEMPLATE,
        {},
        plain_added=("<|im_end|>",),
    )
    expect_refused(
        "answer ending on a non-special added token",
        prepare(artifact_files(plain_end), golden),
        "assistant_end_not_supervised",
        before_mount=True,
    )
    # (2) `<tool_call>` added with special=False is still matched whole by the tokenizer: user
    # text carrying it would inject the control id.
    added = Family(
        "chatml-plain-added",
        [t for t in CHATML_SPECIALS if t not in ("<tool_call>", "</tool_call>")],
        CHATML_TEMPLATE,
        CHATML.config,
        plain_added=("<tool_call>", "</tool_call>"),
    )
    injected = canonical(
        plain(("user", 'hello <tool_call>{"name": "x"}</tool_call>'), ("assistant", "world")),
        tools={},
    )
    expect_refused(
        "non-special added token text in content",
        prepare(artifact_files(added), [injected]),
        "special_token_in_content",
        before_mount=False,
    )
    out = prepare(artifact_files(added), golden)
    check(
        f"non-special added tokens: golden still prepared ({out.error})", out.prepared is not None
    )
    # (3) A template that ignores add_generation_prompt: serving would lack the assistant header.
    ignores = chatml_variant("{% if add_generation_prompt %}<|im_start|>assistant\n{% endif %}", "")
    expect_refused(
        "template ignores add_generation_prompt",
        prepare(artifact_files(CHATML, ignores), golden),
        "generation_prompt_ignored",
        before_mount=True,
    )
    # INST has no assistant header: no generation prompt is the template's real format.
    check("INST without a generation prompt is accepted", renderer_for(INST) is not None)
    # (4) An empty answer would train only on the end-of-turn token.
    empty = ctv.TrainingConversation(
        messages=(_msg("user"), _msg("assistant", "  ")), tool_schemas={}
    )
    expect_refused(
        "empty assistant turn",
        prepare(artifact_files(CHATML), [empty]),
        "assistant_turn_empty",
        before_mount=False,
    )


def routing_suite() -> None:
    """FTF-H027-P4b requalification: preparing a job loads the base artifact through the
    boundary-aware fetch by default."""
    import inspect

    default = inspect.signature(prepare_training_job).parameters["fetch"].default
    check(
        "routing: prepare_training_job defaults to the boundary-aware fetch",
        default is bal._fetch_in_boundary,
    )


def main() -> None:
    logging.disable(logging.CRITICAL)
    golden_suite()
    doubled_special_suite()
    assistant_mask_suite()
    tool_format_suite()
    role_suite()
    truncation_suite()
    template_suite()
    shape_suite()
    special_text_lookup_suite()

    round2_suite()
    routing_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} FTF-0707 check(s) failed")
        sys.exit(1)
    print("FTF-0707 chat template validation: all checks passed")


if __name__ == "__main__":
    main()
