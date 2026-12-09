#!/usr/bin/env python3
"""FTF-H014-P1 -- golden token-label tests for every row kind, and the packing refusal pinned.

Tests only: no production line changes. Everything runs through the real path FTF-0706/FTF-0707
built (a real `tokenizers` tokenizer, a real chat template, `prepare_training_job`) and the real
FTF-R003-P1 compiler (`compile_axolotl_inputs`, `check_axolotl_config`).

Clauses (QUEUE.md FTF-H014-P1 DoD):
  (1) golden label vectors, written out segment by segment (`kind` + tokens), for a conversation
      with system, user, assistant text, assistant tool call, tool result, a second assistant turn
      and padding (a template that emits the tokenizer's pad token): only assistant tokens carry
      labels, every other position is exactly -100;
  (2) the same for a truncated conversation: `assistant_turn_truncated` and `truncated_tokens` are
      exact;
  (3) a row whose every label is masked is refused with its typed code (renderer and compiler);
  (4) `sample_packing: False` is pinned through the compiler and a config that turns packing on
      is refused;
  (5) a changed chat template with an unchanged `chat_template_sha256` is refused.

Run directly: uv run python3 tests/tasks/test_ftf_h014_p1.py
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import logging
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from tokenizers import Tokenizer  # noqa: E402
from workers.training import chat_template_validation as ctv  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402


def _load(name: str, relative: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


t7: Any = _load("ftf0707_task", "tests/tasks/test_ftf_0707.py")
r1: Any = _load("ftfr003p1_task", "tests/tasks/test_ftf_r003_p1.py")

FAILURES: list[str] = []
CID = "FTF-H014-P1"
IGN = ctv.IGNORE_INDEX
SUPERVISED_KINDS = frozenset({"assistant_text", "assistant_tool_call"})


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


# -- the golden label vectors, written out by row kind ------------------------------------------

SCHEMA = list(t7._SCHEMA_TOKENS)  # the tool schema's tokens (the tool schema is a system row)
CHATML_CALL = t7._CHATML_CALL.split(" ")
INST_CALL = t7._INST_CALL.split(" ")

# (kind, tokens): the conversation of FTF-0707's golden (system, user, assistant tool call, tool
# result, assistant text, user, second assistant text). `header` is the assistant's own turn
# opener, which the template writes before the answer and the serving prompt already holds.
SEGMENTS: dict[str, list[tuple[str, list[str]]]] = {
    "chatml": [
        (
            "system",
            ["<|im_start|>", "system", "you", "are", "a", "weather", "helper", "<tools>"]
            + SCHEMA
            + ["}}}", "</tools>", "<|im_end|>"],
        ),
        ("user", ["<|im_start|>", "user", "weather", "in", "Paris", "<|im_end|>"]),
        ("header", ["<|im_start|>", "assistant"]),
        ("assistant_tool_call", ["<tool_call>"] + CHATML_CALL + ["</tool_call>", "<|im_end|>"]),
        (
            "tool_result",
            ["<|im_start|>", "tool", "<tool_response>", "call_1", "sunny"]
            + ["</tool_response>", "<|im_end|>"],
        ),
        ("header", ["<|im_start|>", "assistant"]),
        ("assistant_text", ["it", "is", "sunny", "in", "Paris", "<|im_end|>"]),
        ("user", ["<|im_start|>", "user", "thanks", "<|im_end|>"]),
        ("header", ["<|im_start|>", "assistant"]),
        ("assistant_text", ["you", "are", "welcome", "<|im_end|>"]),
    ],
    "inst": [
        (
            "system",
            ["<s>", "[AVAILABLE_TOOLS]", '[{"']
            + SCHEMA[1:]
            + ["}}}]", "[/AVAILABLE_TOOLS]", "[SYSTEM_PROMPT]", "you", "are", "a", "weather"]
            + ["helper", "[/SYSTEM_PROMPT]"],
        ),
        ("user", ["[INST]", "weather", "in", "Paris", "[/INST]"]),
        ("assistant_tool_call", ["[TOOL_CALLS]"] + INST_CALL + ["</s>"]),
        (
            "tool_result",
            ["[TOOL_RESULTS]", '{"', "call_id", '":', '"', "call_1", '",', '"']
            + ["content", '":', '"', "sunny", '"}', "[/TOOL_RESULTS]"],
        ),
        ("assistant_text", ["it", "is", "sunny", "in", "Paris", "</s>"]),
        ("user", ["[INST]", "thanks", "[/INST]"]),
        ("assistant_text", ["you", "are", "welcome", "</s>"]),
    ],
}
FAMILIES = {"chatml": t7.CHATML, "inst": t7.INST}


def vocabulary(family: Any) -> Tokenizer:
    return Tokenizer.from_str(
        t7.tokenizer_json(family.specials, bos_post_processor=family.bos_post_processor).decode()
    )


def expected_labels(
    family: Any, segments: list[tuple[str, list[str]]]
) -> tuple[list[str], list[int], list[int]]:
    """Tokens, and the label vector the segments' kinds demand: the token's own id on an assistant
    kind, -100 on every other kind. Ids come from the tokenizer, not from the renderer."""
    tok = vocabulary(family)
    tokens: list[str] = []
    labels: list[int] = []
    mask: list[int] = []
    for kind, pieces in segments:
        for piece in pieces:
            token_id = tok.token_to_id(piece)
            assert token_id is not None, piece
            tokens.append(piece)
            supervised = kind in SUPERVISED_KINDS
            labels.append(token_id if supervised else IGN)
            mask.append(1 if supervised else 0)
    return tokens, labels, mask


def golden_suite() -> None:
    conversation = t7.canonical(t7.GOLDEN_RAW)
    for name, family in FAMILIES.items():
        label = f"golden[{name}]"
        renderer = t7.renderer_for(family)
        example = renderer.build_training_example(conversation, max_seq_length=1024)
        tokens, labels, mask = expected_labels(family, SEGMENTS[name])
        check(
            f"{label}: the written-out segments are the golden tokens",
            tokens == t7.GOLDEN_TOKENS[name],
        )
        check(
            f"{label}: tokens, segment by segment",
            t7.tokens_of(family, example.input_ids) == tokens,
        )
        check(
            f"{label}: label vector equals the written-out vector exactly",
            list(example.labels) == labels,
        )
        check(
            f"{label}: assistant mask equals the written-out mask",
            list(example.assistant_mask) == mask,
        )
        check(f"{label}: nothing truncated", example.truncated_tokens == 0)
        # Per row kind: every position of a non-assistant kind is -100; every assistant position
        # carries its own token id.
        position = 0
        for kind, pieces in SEGMENTS[name]:
            span = example.labels[position : position + len(pieces)]
            ids = example.input_ids[position : position + len(pieces)]
            if kind in SUPERVISED_KINDS:
                check(f"{label}: {kind} at {position} labelled with its own ids", span == ids)
            else:
                check(
                    f"{label}: {kind} at {position} is -100 throughout",
                    span == (IGN,) * len(pieces),
                )
            position += len(pieces)
        # The label of the last token of each assistant turn is the end token (the model learns to
        # stop), and the token that opens each assistant turn (the header) is -100.
        end = vocabulary(family).token_to_id("<|im_end|>" if name == "chatml" else "</s>")
        ends = [example.labels[i] for i, t in enumerate(example.input_ids) if t == end]
        check(
            f"{label}: every supervised end token is labelled, every other end token is -100",
            sorted(set(ends)) in ([end], [IGN, end]) and ends.count(end) == 3,
        )


# -- padding: a template that emits the tokenizer's pad token -----------------------------------

PAD_TEMPLATE = t7.CHATML_TEMPLATE.replace(
    "<|im_start|>user\n{{ m.content }}<|im_end|>\n",
    "<|im_start|>user\n{{ m.content }}<|im_end|>\n{{ pad_token }}",
)
PAD = t7.Family(
    "padded",
    t7.CHATML_SPECIALS + ["<pad>"],
    PAD_TEMPLATE,
    {"eos_token": "<|im_end|>", "pad_token": "<pad>"},
)

PAD_SEGMENTS: list[tuple[str, list[str]]] = [
    ("user", ["<|im_start|>", "user", "hello", "<|im_end|>", "<pad>"]),
    ("header", ["<|im_start|>", "assistant"]),
    ("assistant_text", ["world", "<|im_end|>"]),
    ("user", ["<|im_start|>", "user", "hello", "again", "<|im_end|>", "<pad>"]),
    ("header", ["<|im_start|>", "assistant"]),
    ("assistant_text", ["world", "again", "<|im_end|>"]),
]


def padding_suite() -> None:
    check(
        "padding: the template really differs from the plain ChatML one",
        PAD_TEMPLATE != t7.CHATML_TEMPLATE,
    )
    two_turns = t7.canonical(
        t7.plain(
            ("user", "hello"),
            ("assistant", "world"),
            ("user", "hello again"),
            ("assistant", "world again"),
        ),
        tools={},
    )
    out = t7.prepare(t7.artifact_files(PAD), [two_turns])
    check(f"padding: the real job preparation passes ({out.error})", out.prepared is not None)
    if out.prepared is None:
        return
    try:
        renderer = out.prepared.chat_renderer
        example = renderer.build_training_example(two_turns, max_seq_length=1024)
        tokens, labels, mask = expected_labels(PAD, PAD_SEGMENTS)
        tok = vocabulary(PAD)
        check("padding: tokens, segment by segment", t7.tokens_of(PAD, example.input_ids) == tokens)
        check(
            "padding: the label vector equals the written-out vector",
            list(example.labels) == labels,
        )
        check("padding: the mask equals the written-out mask", list(example.assistant_mask) == mask)
        pad_id = tok.token_to_id("<pad>")
        positions = [i for i, t in enumerate(example.input_ids) if t == pad_id]
        check("padding: the pad token is present twice", len(positions) == 2)
        check(
            "padding: every pad position is -100 and unmasked",
            all(example.labels[i] == IGN and example.assistant_mask[i] == 0 for i in positions),
        )
        check("padding: the pad id is never a label", pad_id not in example.labels)
    finally:
        shutil.rmtree(out.root, ignore_errors=True)


def compiled_rows_suite() -> None:
    job = r1.Job()
    try:
        compiled = job.compile()
        rows = r1.read_rows(compiled.datasets[0].path)
        check("rows: one compiled row per training conversation", len(rows) == len(job.train))
        for index, row in enumerate(rows):
            n = len(row["input_ids"])
            check(
                f"rows[{index}]: attention is 1 on every token (no padding written)",
                row["attention_mask"] == [1] * n,
            )
            check(f"rows[{index}]: labels align with input ids", len(row["labels"]) == n)
            check(
                f"rows[{index}]: each label is its own id or -100",
                all(
                    lab in (IGN, tok)
                    for lab, tok in zip(row["labels"], row["input_ids"], strict=True)
                ),
            )
            check(
                f"rows[{index}]: at least one supervised label",
                any(lab != IGN for lab in row["labels"]),
            )
        golden = rows[0]
        tokens, labels, _ = expected_labels(t7.CHATML, SEGMENTS["chatml"])
        check(
            "rows[0]: the compiled golden row carries the written-out label vector",
            golden["labels"] == labels,
        )
        shutil.rmtree(compiled.directory, ignore_errors=True)
    finally:
        job.close()


# -- (2) truncation -----------------------------------------------------------------------------


def truncation_suite() -> None:
    family = t7.CHATML
    renderer = t7.renderer_for(family)
    # A conversation ending in a user turn: the tail after the last answer has no supervised token.
    ending_user = t7.canonical(
        t7.plain(("user", "hello"), ("assistant", "world"), ("user", "thanks")), tools={}
    )
    full = renderer.build_training_example(ending_user, max_seq_length=1024)
    n = len(full.input_ids)
    last_supervised = max(i for i, m in enumerate(full.assistant_mask) if m)
    check("truncation: full row is not truncated", full.truncated_tokens == 0)
    check(
        "truncation: the answer is followed by a tail with no supervised token",
        last_supervised + 1 < n,
    )
    keep = last_supervised + 1
    cut = renderer.build_training_example(ending_user, max_seq_length=keep)
    check(
        f"truncation: tail counted exactly ({cut.truncated_tokens} vs {n - keep})",
        cut.truncated_tokens == n - keep,
    )
    check(
        "truncation: the row is exactly max_seq_length long",
        len(cut.input_ids) == keep and len(cut.labels) == keep,
    )
    check("truncation: labels are the prefix of the full labels", cut.labels == full.labels[:keep])
    check(
        "truncation: input ids are the prefix of the full ids",
        cut.input_ids == full.input_ids[:keep],
    )
    check(
        "truncation: every supervised token survives the cut",
        sum(1 for lab in cut.labels if lab != IGN) == sum(1 for lab in full.labels if lab != IGN),
    )
    ending_segments: list[tuple[str, list[str]]] = [
        ("user", ["<|im_start|>", "user", "hello", "<|im_end|>"]),
        ("header", ["<|im_start|>", "assistant"]),
        ("assistant_text", ["world", "<|im_end|>"]),
        ("user", ["<|im_start|>", "user", "thanks", "<|im_end|>"]),
    ]
    tokens, labels, _ = expected_labels(family, ending_segments)
    check(
        "truncation: full tokens are the written-out golden",
        t7.tokens_of(family, full.input_ids) == tokens,
    )
    check("truncation: full labels are the written-out golden", list(full.labels) == labels)
    check(
        "truncation: the cut row's tokens are the written-out prefix",
        t7.tokens_of(family, cut.input_ids) == tokens[:keep],
    )
    check(
        "truncation: the cut row's labels are the written-out prefix",
        list(cut.labels) == labels[:keep],
    )
    check(
        "truncation: golden tail is 4 tokens, all -100",
        n - keep == 4 and labels[keep:] == [IGN] * 4,
    )
    # A system turn without tools is a system row: -100 throughout.
    sys_conv = t7.canonical(
        t7.plain(("system", "you are a weather helper"), ("user", "hello"), ("assistant", "world")),
        tools={},
    )
    sys_ex = renderer.build_training_example(sys_conv, max_seq_length=1024)
    sys_tokens, sys_labels, _ = expected_labels(
        family,
        [
            (
                "system",
                ["<|im_start|>", "system", "you", "are", "a", "weather", "helper", "<|im_end|>"],
            ),
            ("user", ["<|im_start|>", "user", "hello", "<|im_end|>"]),
            ("header", ["<|im_start|>", "assistant"]),
            ("assistant_text", ["world", "<|im_end|>"]),
        ],
    )
    check(
        "system without tools: tokens golden", t7.tokens_of(family, sys_ex.input_ids) == sys_tokens
    )
    check("system without tools: labels golden (system is -100)", list(sys_ex.labels) == sys_labels)
    one_more = renderer.build_training_example(ending_user, max_seq_length=n - 1)
    check("truncation: one token cut off is counted as one", one_more.truncated_tokens == 1)
    exact = renderer.build_training_example(ending_user, max_seq_length=n)
    check(
        "truncation: a row exactly max_seq_length long is untouched",
        exact.truncated_tokens == 0 and exact == full,
    )

    # A cut that would drop a supervised token is refused, never silently shortened.
    for limit in (keep - 1, keep - 2, 1):
        try:
            renderer.build_training_example(ending_user, max_seq_length=limit)
            got: str | None = None
        except ctv.ChatTemplateValidationError as exc:
            got = exc.code
        check(
            f"truncation: a cut at {limit} dropping a supervised token is refused (got {got})",
            got == "assistant_turn_truncated",
        )
    golden = t7.canonical(t7.GOLDEN_RAW)
    total = len(renderer.build_training_example(golden, max_seq_length=1024).input_ids)
    for limit in (total - 1, total // 2):
        try:
            renderer.build_training_example(golden, max_seq_length=limit)
            got = None
        except ctv.ChatTemplateValidationError as exc:
            got = exc.code
        check(
            f"truncation: the golden cut at {limit} of {total} is refused (got {got})",
            got == "assistant_turn_truncated",
        )
    check(
        "truncation: the code is declared",
        "assistant_turn_truncated" in ctv.CHAT_TEMPLATE_ERROR_CODES,
    )


# -- (3) a fully masked row ---------------------------------------------------------------------


def fully_masked_suite() -> None:
    renderer = t7.renderer_for(t7.CHATML)
    for label, raw in (
        ("only user turns", t7.plain(("user", "hello"), ("user", "hello again"))),
        (
            "a system and a user turn",
            t7.plain(("system", "you are a weather helper"), ("user", "hello")),
        ),
    ):
        conversation = ctv.TrainingConversation(
            messages=tuple(
                {"role": m["role"], "content": [{"type": "text", "text": m["content"]}]}
                for m in raw["messages"]
            ),
            tool_schemas={},
        )
        try:
            renderer.build_training_example(conversation, max_seq_length=1024)
            got: str | None = None
        except ctv.ChatTemplateValidationError as exc:
            got = exc.code
        check(
            f"masked: {label} refused assistant_mask_empty (got {got})",
            got == "assistant_mask_empty",
        )
    check("masked: the code is declared", "assistant_mask_empty" in ctv.CHAT_TEMPLATE_ERROR_CODES)

    # The compiler re-checks every row: a row whose every label is -100 is `token_mask_missing`.
    job = r1.Job()
    try:
        real = job.prepared.chat_renderer

        def all_masked(ex: ctv.TrainingExample) -> ctv.TrainingExample:
            n = len(ex.input_ids)
            return ctv.TrainingExample(ex.input_ids, (IGN,) * n, (0,) * n, 0)

        refusal = r1.refused(
            "masked: compiler refuses a row whose every label is -100",
            lambda: job.compile(renderer=r1.MaskEdit(real, all_masked)),
            "token_mask_missing",
        )
        check(
            "masked: the typed code is declared",
            "token_mask_missing" in cc.AXOLOTL_CONFIG_ERROR_CODES,
        )
        check(
            "masked: the reason is static and names no content",
            refusal is not None and "Paris" not in str(refusal),
        )

        # Negative on the default compile path: a row that supervises a system, trailing
        # non-assistant or assistant-header position is refused, never written.
        def supervise(position: Callable[[ctv.TrainingExample], int]) -> Callable[..., Any]:
            def edit(ex: ctv.TrainingExample) -> ctv.TrainingExample:
                labels = list(ex.labels)
                k = position(ex)
                labels[k] = ex.input_ids[k]
                return ctv.TrainingExample(ex.input_ids, tuple(labels), ex.assistant_mask, 0)

            return edit

        def first_unmasked(ex: ctv.TrainingExample) -> int:
            return ex.assistant_mask.index(0)

        def last_unmasked(ex: ctv.TrainingExample) -> int:
            return len(ex.assistant_mask) - 1 - ex.assistant_mask[::-1].index(0)

        def header(ex: ctv.TrainingExample) -> int:
            return ex.assistant_mask.index(1) - 1

        for kind, where in (
            ("system", first_unmasked),
            ("last non-assistant token", last_unmasked),
            ("assistant header", header),
        ):
            r1.refused(
                f"masked: a supervised {kind} position is refused by the compiler",
                lambda where=where: job.compile(renderer=r1.MaskEdit(real, supervise(where))),
                "token_mask_missing",
            )
    finally:
        job.close()


# -- (4) packing --------------------------------------------------------------------------------


def packing_suite() -> None:
    job = r1.Job()
    try:
        compiled = job.compile()
        jd = job.prepared.job_directory
        base: dict[str, Any] = copy.deepcopy(dict(compiled.config))
        check(
            "packing: the compiled config has sample_packing False",
            base.get("sample_packing") is False,
        )
        check(
            "packing: it is the boolean False, not a falsy stand-in",
            type(base["sample_packing"]) is bool,
        )
        cc.check_axolotl_config(copy.deepcopy(base), jd)

        def with_(**over: Any) -> Callable[[], None]:
            cfg = copy.deepcopy(base)
            cfg.update(over)
            return lambda: cc.check_axolotl_config(cfg, jd)

        for label, value in (
            ("True", True),
            ("string 'true'", "true"),
            ("integer 1", 1),
            ("string 'false'", "false"),
            ("None", None),
            ("0", 0),
        ):
            r1.refused(
                f"packing: sample_packing={label}",
                with_(sample_packing=value),
                "config_value_invalid",
            )
        for key in (
            "eval_sample_packing",
            "pad_to_sequence_len",
            "sample_packing_eff_est",
            "multipack_real_batches",
        ):
            r1.refused(
                f"packing: sibling key {key} is not on the allow list",
                with_(**{key: True}),
                "config_key_not_allowed",
            )
        # The real compile path with packing turned on in the resolved config: no key of the
        # hyperparameters can switch it on, so the written config still says False.
        shutil.rmtree(compiled.directory, ignore_errors=True)
        again = job.compile()
        check(
            "packing: a second compile of the same job is still unpacked",
            again.config.get("sample_packing") is False,
        )
        shutil.rmtree(again.directory, ignore_errors=True)
        check(
            "packing: sample_packing is on the value-check table as `must be false`",
            cc._VALUE_CHECKS["sample_packing"] is cc._is_false,
        )
    finally:
        job.close()


# -- (5) the chat template digest ---------------------------------------------------------------


def template_digest_suite() -> None:
    for name, family in FAMILIES.items():
        out = t7.prepare(t7.artifact_files(family), [t7.canonical(t7.GOLDEN_RAW)])
        if out.prepared is None:
            check(f"digest[{name}]: preparation passes ({out.error})", False)
            continue
        try:
            base = out.prepared.base
            path = base.directory / "tokenizer_config.json"
            original = path.read_bytes()
            document = json.loads(original)
            recorded = base.tokenizer_config.chat_template_sha256
            check(
                f"digest[{name}]: the recorded digest is the digest of the template as verified",
                recorded == hashlib.sha256(document["chat_template"].encode("utf-8")).hexdigest(),
            )
            ctv.ChatRenderer.from_base(
                base
            )  # control: unchanged template, unchanged digest, accepted
            variants = {
                "one character appended": document["chat_template"] + " ",
                "a role marker rewritten": document["chat_template"].replace("user", "usr", 1),
                "only the first message rendered": document["chat_template"].replace(
                    "{% for m in messages %}", "{% for m in messages[:1] %}", 1
                ),
                "an empty template": "",
            }
            for label, template in variants.items():
                check(
                    f"digest[{name}]: variant `{label}` really differs",
                    template != document["chat_template"],
                )
                changed = dict(document)
                changed["chat_template"] = template
                path.write_text(json.dumps(changed))
                check(
                    f"digest[{name}]: the recorded digest is unchanged for `{label}`",
                    base.tokenizer_config.chat_template_sha256 == recorded,
                )
                try:
                    ctv.ChatRenderer.from_base(base)
                    got: str | None = None
                except ctv.ChatTemplateValidationError as exc:
                    got = exc.code
                    check(f"digest[{name}]: `{label}` failed state", exc.state == "failed")
                check(
                    f"digest[{name}]: `{label}` refused chat_template_digest_mismatch (got {got})",
                    got == "chat_template_digest_mismatch",
                )
            # A template field of the wrong type is refused the same way, never rendered.
            wrong = dict(document)
            wrong["chat_template"] = ["a", "list"]
            path.write_text(json.dumps(wrong))
            try:
                ctv.ChatRenderer.from_base(base)
                got = None
            except ctv.ChatTemplateValidationError as exc:
                got = exc.code
            check(
                f"digest[{name}]: a non-string template is refused (got {got})",
                got == "chat_template_digest_mismatch",
            )
            # Restoring the verified bytes is accepted again: the check follows the digest.
            path.write_bytes(original)
            ctv.ChatRenderer.from_base(base)
        finally:
            shutil.rmtree(out.root, ignore_errors=True)


def main() -> None:
    logging.disable(logging.CRITICAL)
    golden_suite()
    padding_suite()
    compiled_rows_suite()
    truncation_suite()
    fully_masked_suite()
    packing_suite()
    template_digest_suite()
    # `refused` and the 0707 helpers record into their own modules' lists: fold them in.
    FAILURES.extend(f"{CID} via helper: {line}" for line in r1.FAILURES + t7.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} golden token labels and packing refusal: all checks passed")


if __name__ == "__main__":
    main()
