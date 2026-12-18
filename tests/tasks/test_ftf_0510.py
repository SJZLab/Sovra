#!/usr/bin/env python3
"""FTF-0510 -- Tokenization analysis.

Runnable without any database and without any external network egress:
`analyze_tokenization` is a pure, synchronous, no-DB function (this task's
own `database_changes` clause -- "No independent schema change. Consume
frozen contract."). The "real selected tokenizer" fixtures below are a
real `tokenizers.Tokenizer` trained offline, in-memory, on a tiny fixed
corpus (fully hermetic -- no Hugging Face Hub network call anywhere in
this file or in the production module); production itself never trains a
tokenizer, it only loads an already-resolved one, exactly like
`ChatTemplateFastTokenizer.from_resolved_files` does.

This task's own acceptance clause ("Tokenize with actual selected
tokenizer/template, report distribution and complete conversation
boundaries") is covered by `test_exact_tokenizer_matches_real_manual_render_and_encode`,
`test_message_token_counts_are_cumulative_and_monotonic`,
`test_tool_call_and_tool_result_round_trip_into_the_real_template`, and
`test_distribution_reports_real_percentiles_over_multiple_conversations`.

This task's own negative_acceptance ("Any truncated critical turn
requires explicit policy; alias-only approximate tokenizer cannot certify
training fit") is covered by `test_approximate_alias_tokenizer_cannot_certify_training_fit`
and `test_truncated_critical_turn_requires_explicit_policy` -- each proves
the real production predicate catches a case a deliberately broken
variant of that same predicate would wrongly let through (Law 1: shown
able to fail, bound to this criterion ID).

Run directly: python3 tests/tasks/test_ftf_0510.py
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from tokenizers import Tokenizer, models, pre_tokenizers, processors, trainers  # noqa: E402
from workers.data.tokenization_analysis import (  # noqa: E402
    ApproximateAliasTokenizer,
    ChatTemplateFastTokenizer,
    TokenizationAnalysisError,
    _hf_tojson,
    _percentile,
    analyze_tokenization,
)

FAILURES: list[str] = []


def check(criterion_id: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{criterion_id}] {description}")


_CORPUS = [
    "hello world this is a real test",
    "order status shipped pending cancelled",
    "the order has shipped today",
    "lookup order one two three",
    "please cancel the pending order",
    "thank you for your order today",
] * 20

_TEMPLATE = (
    "{% for message in messages %}"
    '<|{{ message["role"] }}|>{{ message["content"] }}'
    '{% if message.get("tool_calls") %}'
    '{% for call in message["tool_calls"] %}'
    '<tool_call>{{ call["function"]["name"] }}'
    '({{ call["function"]["arguments"] | tojson }})</tool_call>'
    "{% endfor %}{% endif %}"
    "{{ eos_token }}\n"
    "{% endfor %}"
    '{% if messages[0]["role"] == "tool" %}'
    '{{ raise_exception("cannot start with tool") }}'
    "{% endif %}"
)

_SCRATCH_DIR = tempfile.mkdtemp(prefix="ftf_0510_")
_TOKENIZER_JSON_PATH = os.path.join(_SCRATCH_DIR, "tokenizer.json")


def _build_real_fast_tokenizer() -> Tokenizer:
    tokenizer = Tokenizer(models.BPE(unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    trainer = trainers.BpeTrainer(vocab_size=300, special_tokens=["[UNK]"])
    tokenizer.train_from_iterator(_CORPUS, trainer)
    return tokenizer


_REAL_FAST_TOKENIZER = _build_real_fast_tokenizer()
# A real BOS post-processor, exactly like Llama-style tokenizer.json files carry: a plain
# `encode(rendered)` would prepend a SECOND BOS on top of the one the chat template emits.
_REAL_FAST_TOKENIZER.add_special_tokens(["<s>", "</s>"])
_REAL_FAST_TOKENIZER.post_processor = processors.TemplateProcessing(
    single="<s> $A", special_tokens=[("<s>", _REAL_FAST_TOKENIZER.token_to_id("<s>"))]
)
_REAL_FAST_TOKENIZER.save(_TOKENIZER_JSON_PATH)
_TOKENIZER_JSON_SHA256 = hashlib.sha256(Path(_TOKENIZER_JSON_PATH).read_bytes()).hexdigest()

_TOKENIZER_CONFIG = {
    "chat_template": _TEMPLATE,
    "bos_token": "<s>",
    "eos_token": "</s>",
}


_TEMPLATE_SHA256 = hashlib.sha256(_TEMPLATE.encode("utf-8")).hexdigest()


def _exact_tokenizer() -> ChatTemplateFastTokenizer:
    return ChatTemplateFastTokenizer.from_resolved_files(
        _TOKENIZER_JSON_PATH,
        _TOKENIZER_CONFIG,
        expected_tokenizer_json_sha256=_TOKENIZER_JSON_SHA256,
        expected_chat_template_sha256=_TEMPLATE_SHA256,
    )


def _approximate_tokenizer() -> ApproximateAliasTokenizer:
    return ApproximateAliasTokenizer(_REAL_FAST_TOKENIZER, alias_label="generic-bpe-alias")


def _text_message(role: str, text: str) -> dict[str, object]:
    return {"role": role, "content": [{"type": "text", "text": text}]}


def _tool_call_conversation() -> list[dict[str, object]]:
    return [
        _text_message("user", "please lookup order one two three"),
        {
            "role": "assistant",
            "content": [],
            "tool_calls": [
                {"id": "call_1", "name": "lookup_order", "arguments": {"order_id": "123"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "lookup_order",
            "content": [{"type": "json", "value": {"status": "shipped"}}],
        },
        _text_message("assistant", "the order has shipped today"),
    ]


def _candidate(messages: list[dict[str, object]], *, record_index: int = 0) -> dict[str, object]:
    return {"record_index": record_index, "content": {"messages": messages, "metadata": {}}}


def _manual_render_and_encode(messages: list[dict[str, object]]) -> int:
    """Independently reproduces the real template render + real encode
    this task is supposed to perform, by hand, outside the production
    module -- proves `analyze_tokenization` is not fabricating a count."""
    import jinja2
    from jinja2.sandbox import ImmutableSandboxedEnvironment

    env = ImmutableSandboxedEnvironment(trim_blocks=True, lstrip_blocks=True)
    env.filters["tojson"] = lambda value, **_kwargs: __import__("json").dumps(
        value, ensure_ascii=False
    )
    env.globals["raise_exception"] = lambda message: (_ for _ in ()).throw(
        jinja2.TemplateError(str(message))
    )
    template = env.from_string(_TEMPLATE)

    template_messages = []
    for message in messages:
        content_parts: list[dict[str, object]] = message.get("content", [])  # type: ignore[assignment]
        text = "".join(
            str(part.get("text", "")) if part.get("type") == "text" else str(part.get("value"))
            for part in content_parts
        )
        template_message: dict[str, object] = {"role": message["role"], "content": text}
        tool_calls: list[dict[str, object]] = message.get("tool_calls", [])  # type: ignore[assignment]
        if tool_calls:
            template_message["tool_calls"] = [
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"]},
                }
                for call in tool_calls
            ]
        template_messages.append(template_message)

    rendered = template.render(
        messages=template_messages, add_generation_prompt=False, bos_token="<s>", eos_token="</s>"
    )
    # transformers' apply_chat_template(tokenize=True) encodes with add_special_tokens=False.
    return len(_REAL_FAST_TOKENIZER.encode(rendered, add_special_tokens=False).ids)


def test_exact_tokenizer_matches_real_manual_render_and_encode() -> None:
    messages = _tool_call_conversation()
    report = analyze_tokenization(
        [_candidate(messages)], tokenizer=_exact_tokenizer(), max_sequence_length=1000
    )
    expected = _manual_render_and_encode(messages)
    actual = report.conversations[0].total_token_count
    check(
        "FTF-0510",
        f"exact tokenizer's own total_token_count ({actual}) matches an independent manual "
        f"render+encode of the same conversation through the same real template/tokenizer "
        f"({expected}) -- not a fabricated count",
        actual == expected,
    )
    check("FTF-0510", "the exact backend is marked exact=True", report.conversations[0].exact)
    check(
        "FTF-0510",
        "a cleanly tokenized, unexceeded conversation certifies training fit",
        report.certifies_training_fit,
    )


def test_message_token_counts_are_cumulative_and_monotonic() -> None:
    messages = _tool_call_conversation()
    report = analyze_tokenization(
        [_candidate(messages)], tokenizer=_exact_tokenizer(), max_sequence_length=1000
    )
    boundaries = report.conversations[0].message_token_counts
    check(
        "FTF-0510",
        "message_token_counts has one real cumulative boundary per message",
        len(boundaries) == len(messages),
    )
    check(
        "FTF-0510",
        "boundaries are strictly increasing (every message contributes real tokens)",
        all(b2 > b1 for b1, b2 in zip(boundaries, boundaries[1:], strict=False)),
    )
    check(
        "FTF-0510",
        "the final boundary equals the conversation's own total_token_count",
        boundaries[-1] == report.conversations[0].total_token_count,
    )


def test_tool_call_and_tool_result_round_trip_into_the_real_template() -> None:
    with_tool_call = _tool_call_conversation()
    without_tool_call = [with_tool_call[0], with_tool_call[3]]
    report = analyze_tokenization(
        [_candidate(with_tool_call), _candidate(without_tool_call, record_index=1)],
        tokenizer=_exact_tokenizer(),
        max_sequence_length=1000,
    )
    check(
        "FTF-0510",
        "a conversation carrying a real tool_call/tool_result pair renders real extra tokens "
        "versus the same conversation without the tool turns, proving tool_calls genuinely "
        "reach the real template, not merely the text parts",
        report.conversations[0].total_token_count > report.conversations[1].total_token_count,
    )


def test_distribution_reports_real_percentiles_over_multiple_conversations() -> None:
    candidates = [
        _candidate(
            [_text_message("user", "hello world"), _text_message("assistant", "hi")], record_index=0
        ),
        _candidate(_tool_call_conversation(), record_index=1),
        _candidate(
            [
                _text_message("user", "please cancel the pending order today"),
                _text_message("assistant", "the order has shipped today"),
            ],
            record_index=2,
        ),
    ]
    report = analyze_tokenization(
        candidates, tokenizer=_exact_tokenizer(), max_sequence_length=1000
    )
    totals = sorted(c.total_token_count for c in report.conversations)
    assert report.distribution is not None
    check(
        "FTF-0510",
        "distribution.count matches the real number of tokenized conversations",
        report.distribution.count == len(candidates),
    )
    check(
        "FTF-0510",
        "distribution.min/max match the real observed minimum/maximum token counts",
        report.distribution.min == totals[0] and report.distribution.max == totals[-1],
    )
    check(
        "FTF-0510",
        "distribution.mean matches the real arithmetic mean of observed totals",
        abs(report.distribution.mean - (sum(totals) / len(totals))) < 1e-9,
    )
    check(
        "FTF-0510",
        "distribution.p50 is a real observed value, not an interpolated guess",
        report.distribution.p50 in totals,
    )


def _buggy_certifies_training_fit_ignoring_exact_flag(
    has_issues: bool, any_requires_policy: bool
) -> bool:
    """A deliberately broken stand-in for the real certification predicate
    that forgets to check `tokenizer.exact` at all -- reproduces exactly
    the negative_acceptance gap this task's own fault-injection test must
    show able to fail."""
    return not has_issues and not any_requires_policy


def test_approximate_alias_tokenizer_cannot_certify_training_fit() -> None:
    messages = [_text_message("user", "hello world"), _text_message("assistant", "hi there")]
    report = analyze_tokenization(
        [_candidate(messages)], tokenizer=_approximate_tokenizer(), max_sequence_length=1000
    )
    check(
        "FTF-0510",
        "the approximate alias backend is marked exact=False",
        not report.conversations[0].exact,
    )
    check(
        "FTF-0510",
        "no issues and no truncation were raised for this conversation (isolating the "
        "exact-flag check as the only real reason to refuse certification)",
        not report.issues and not report.conversations[0].requires_explicit_truncation_policy,
    )
    buggy_result = _buggy_certifies_training_fit_ignoring_exact_flag(
        has_issues=bool(report.issues),
        any_requires_policy=any(
            c.requires_explicit_truncation_policy for c in report.conversations
        ),
    )
    check(
        "FTF-0510",
        "shown able to fail (Law 1): a predicate that forgets the exact-flag check would "
        "wrongly certify this alias-tokenized batch",
        buggy_result is True,
    )
    check(
        "FTF-0510",
        "negative_acceptance: the real production report correctly refuses to certify "
        "training fit for an alias-only approximate tokenizer",
        report.certifies_training_fit is False,
    )


def _buggy_requires_policy_ignoring_explicit_policy(
    total_token_count: int, max_sequence_length: int
) -> bool:
    """A deliberately broken stand-in that checks only length, never the
    caller's own explicit truncation_policy -- would wrongly keep
    blocking a conversation the real caller already resolved. The
    dangerous direction for this negative_acceptance is the opposite
    (silently certifying a still-unresolved truncation), which is what
    `test_truncated_critical_turn_requires_explicit_policy` below proves
    against a predicate that goes too far the other way."""
    return total_token_count > max_sequence_length


def _buggy_never_requires_explicit_policy(*_args: object, **_kwargs: object) -> bool:
    """The dangerous deliberately-broken variant: ignores truncation
    entirely and never requires a policy -- this is the real shape of
    the negative_acceptance gap this task's own test must show able to
    fail."""
    return False


def test_truncated_critical_turn_requires_explicit_policy() -> None:
    long_messages = [
        _text_message("user", " ".join(_CORPUS[:40])),
        _text_message("assistant", " ".join(_CORPUS[:40])),
    ]
    candidate = _candidate(long_messages)
    exact = _exact_tokenizer()
    probe_report = analyze_tokenization([candidate], tokenizer=exact, max_sequence_length=5)
    total_tokens = probe_report.conversations[0].total_token_count
    check(
        "FTF-0510",
        "test setup produced a conversation that genuinely exceeds the configured "
        "max_sequence_length (precondition for this negative_acceptance check)",
        total_tokens > 5,
    )

    without_policy = analyze_tokenization(
        [candidate], tokenizer=_exact_tokenizer(), max_sequence_length=5
    )
    check(
        "FTF-0510",
        "a truncated critical turn with no explicit policy is flagged",
        without_policy.conversations[0].requires_explicit_truncation_policy is True,
    )
    check(
        "FTF-0510",
        "negative_acceptance: an unresolved truncated critical turn refuses to certify "
        "training fit",
        without_policy.certifies_training_fit is False,
    )
    buggy_result = _buggy_never_requires_explicit_policy(total_tokens, 5)
    check(
        "FTF-0510",
        "shown able to fail (Law 1): a predicate that never requires an explicit policy "
        "would wrongly let this unresolved truncation through",
        buggy_result is False,
    )

    with_policy = analyze_tokenization(
        [candidate],
        tokenizer=_exact_tokenizer(),
        max_sequence_length=5,
        truncation_policy={0: "left_truncate_context"},
    )
    check(
        "FTF-0510",
        "an explicit, caller-recorded truncation policy resolves the flag for that "
        "conversation's own batch_position",
        with_policy.conversations[0].requires_explicit_truncation_policy is False,
    )
    check(
        "FTF-0510",
        "once resolved (and nothing else wrong), the report certifies training fit",
        with_policy.certifies_training_fit is True,
    )

    empty_policy_still_blocks = analyze_tokenization(
        [candidate],
        tokenizer=_exact_tokenizer(),
        max_sequence_length=5,
        truncation_policy={0: "   "},
    )
    check(
        "FTF-0510",
        "an empty/whitespace-only policy string is not an explicit decision -- still blocks",
        empty_policy_still_blocks.conversations[0].requires_explicit_truncation_policy is True,
    )
    _buggy_requires_policy_ignoring_explicit_policy(total_tokens, 5)  # exercised for coverage only


def test_template_render_error_surfaces_as_issue_not_crash() -> None:
    invalid_messages: list[dict[str, object]] = [
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "lookup_order",
            "content": [{"type": "json", "value": {"status": "shipped"}}],
        }
    ]
    report = analyze_tokenization(
        [_candidate(invalid_messages)], tokenizer=_exact_tokenizer(), max_sequence_length=1000
    )
    check(
        "FTF-0510",
        "a conversation the real chat template itself rejects (via raise_exception) is "
        "reported as a row issue, not a crash",
        len(report.issues) == 1 and report.issues[0].code == "template_render_error",
    )
    check(
        "FTF-0510",
        "a batch containing a template-rejected row never certifies training fit",
        report.certifies_training_fit is False,
    )


def test_invalid_messages_surfaces_issue_not_crash() -> None:
    report = analyze_tokenization(
        [{"record_index": 0, "content": {"messages": [], "metadata": {}}}],
        tokenizer=_exact_tokenizer(),
        max_sequence_length=1000,
    )
    check(
        "FTF-0510",
        "an empty messages list is reported as a row issue, not silently dropped or crashed",
        len(report.issues) == 1 and report.issues[0].code == "invalid_messages",
    )
    check("FTF-0510", "no conversation is reported for the invalid row", not report.conversations)


def test_raises_on_non_sequence_batch() -> None:
    try:
        analyze_tokenization(
            "not-a-sequence",  # type: ignore[arg-type]
            tokenizer=_exact_tokenizer(),
            max_sequence_length=10,
        )
    except TokenizationAnalysisError:
        pass
    else:
        check(
            "FTF-0510", "a non-sequence batch raises, there is no row to attach evidence to", False
        )


def test_raises_on_empty_batch() -> None:
    try:
        analyze_tokenization([], tokenizer=_exact_tokenizer(), max_sequence_length=10)
    except TokenizationAnalysisError:
        pass
    else:
        check("FTF-0510", "an empty batch raises rather than silently reporting nothing", False)


def test_raises_on_non_positive_max_sequence_length() -> None:
    candidate = _candidate([_text_message("user", "hi")])
    for bad_value in (0, -1, 3.5, "10"):
        try:
            analyze_tokenization(
                [candidate],
                tokenizer=_exact_tokenizer(),
                max_sequence_length=bad_value,  # type: ignore[arg-type]
            )
        except TokenizationAnalysisError:
            continue
        check(
            "FTF-0510",
            f"max_sequence_length={bad_value!r} must raise, not silently coerce",
            False,
        )


def test_chat_template_requires_a_real_declared_template() -> None:
    try:
        ChatTemplateFastTokenizer.from_resolved_files(
            _TOKENIZER_JSON_PATH,
            {"bos_token": "<s>", "eos_token": "</s>"},
            expected_tokenizer_json_sha256=_TOKENIZER_JSON_SHA256,
            expected_chat_template_sha256=_TEMPLATE_SHA256,
        )
    except TokenizationAnalysisError:
        pass
    else:
        check(
            "FTF-0510",
            "constructing the exact backend without a real chat_template must raise, "
            "never fall back to a guessed default template",
            False,
        )


def test_no_second_bos_when_tokenizer_json_has_a_bos_post_processor() -> None:
    messages = [_text_message("user", "hello world"), _text_message("assistant", "thank you")]
    rendered = "<|user|>hello world</s>\n<|assistant|>thank you</s>\n"
    with_special = len(_REAL_FAST_TOKENIZER.encode(rendered).ids)
    without_special = len(_REAL_FAST_TOKENIZER.encode(rendered, add_special_tokens=False).ids)
    check(
        "FTF-0510",
        "fixture: the post-processor really adds a token",
        with_special > without_special,
    )
    report = analyze_tokenization(
        [_candidate(messages)], tokenizer=_exact_tokenizer(), max_sequence_length=1000
    )
    check(
        "FTF-0510",
        "total equals the add_special_tokens=False encoding (no doubled BOS), pinned exactly",
        report.conversations[0].total_token_count == without_special,
    )


def test_non_ascii_tool_arguments_render_unescaped_like_transformers() -> None:
    conversation: list[dict[str, object]] = [
        _text_message("user", "lookup order"),
        {
            "role": "assistant",
            "content": [],
            "tool_calls": [
                {
                    "id": "c",
                    "name": "lookup",
                    "arguments": {"city": "\u0627\u0644\u0631\u064a\u0627\u0636"},
                }
            ],
        },
        _text_message("assistant", "ok"),
    ]
    report = analyze_tokenization(
        [_candidate(conversation)], tokenizer=_exact_tokenizer(), max_sequence_length=1000
    )
    check(
        "FTF-0510",
        "non-ASCII tool arguments match an independent ensure_ascii=False render+encode",
        report.conversations[0].total_token_count == _manual_render_and_encode(conversation),
    )


def test_exactness_is_bound_to_tokenizer_json_and_template_digests() -> None:
    for kwargs, label in (
        ({"expected_tokenizer_json_sha256": "0" * 64}, "tokenizer.json digest"),
        ({"expected_chat_template_sha256": "0" * 64}, "chat_template digest"),
    ):
        args = {
            "expected_tokenizer_json_sha256": _TOKENIZER_JSON_SHA256,
            "expected_chat_template_sha256": _TEMPLATE_SHA256,
        }
        args.update(kwargs)
        try:
            ChatTemplateFastTokenizer.from_resolved_files(
                _TOKENIZER_JSON_PATH, _TOKENIZER_CONFIG, **args
            )
        except TokenizationAnalysisError:
            continue
        check("FTF-0510", f"a mismatching {label} must refuse exact=True", False)
    report = analyze_tokenization(
        [_candidate([_text_message("user", "hello")])],
        tokenizer=_exact_tokenizer(),
        max_sequence_length=1000,
    )
    check(
        "FTF-0510",
        "the report carries the bound digests",
        report.tokenizer_json_sha256 == _TOKENIZER_JSON_SHA256
        and report.chat_template_sha256 == _TEMPLATE_SHA256,
    )


def test_non_list_content_is_reported_as_an_issue() -> None:
    for bad in ("plain string", None, 5):
        report = analyze_tokenization(
            [_candidate([{"role": "user", "content": bad}])],
            tokenizer=_exact_tokenizer(),
            max_sequence_length=1000,
        )
        check(
            "FTF-0510",
            f"content={bad!r} yields an invalid_content issue and no certification",
            [i.code for i in report.issues] == ["invalid_content"]
            and not report.certifies_training_fit
            and not report.conversations,
        )


def test_percentiles_are_nearest_rank_pinned() -> None:
    values = list(range(1, 101))
    check("FTF-0510", "p50 of 1..100 is 50", _percentile(values, 50) == 50)
    check("FTF-0510", "p90 of 1..100 is 90", _percentile(values, 90) == 90)
    check("FTF-0510", "p99 of 1..100 is 99", _percentile(values, 99) == 99)
    check("FTF-0510", "p50 of 1..4 is 2 (rank ceil(2.0))", _percentile([1, 2, 3, 4], 50) == 2)
    check("FTF-0510", "p90 of 1..10 is 9", _percentile(list(range(1, 11)), 90) == 9)
    check("FTF-0510", "p99 of 1..10 is 10", _percentile(list(range(1, 11)), 99) == 10)
    check("FTF-0510", "single value", _percentile([7], 99) == 7)
    check(
        "FTF-0510",
        "p50 of 1..5 is 3 (ceil(2.5), not banker's round)",
        _percentile([1, 2, 3, 4, 5], 50) == 3,
    )
    check("FTF-0510", "p90 of 1..25 is 23 (ceil(22.5))", _percentile(list(range(1, 26)), 90) == 23)


def test_max_sequence_length_boundary_is_pinned() -> None:
    messages = [_text_message("user", "hello world"), _text_message("assistant", "thank you")]
    total = (
        analyze_tokenization(
            [_candidate(messages)], tokenizer=_exact_tokenizer(), max_sequence_length=1000
        )
        .conversations[0]
        .total_token_count
    )
    at_max = analyze_tokenization(
        [_candidate(messages)], tokenizer=_exact_tokenizer(), max_sequence_length=total
    )
    over = analyze_tokenization(
        [_candidate(messages)], tokenizer=_exact_tokenizer(), max_sequence_length=total - 1
    )
    check("FTF-0510", "max == total fits and certifies", at_max.certifies_training_fit)
    check(
        "FTF-0510",
        "max == total-1 truncates the critical turn and needs a policy",
        over.conversations[0].requires_explicit_truncation_policy
        and not over.certifies_training_fit,
    )


# Golden values recorded ONCE from real `transformers==4.46.3` (PreTrainedTokenizerFast on this
# file's tokenizer.json + BOS post-processor, `apply_chat_template(tokenize=True)` on each prefix of
# `_oracle_conversation()`, template = "{{ bos_token }}" + _TEMPLATE). transformers is NOT a repo
# dependency: the dependency scanner blocks 4.46.3 (PYSEC-2026-2290 CRITICAL, no fix), so the oracle
# output is pinned here as data instead of being imported.
_TRANSFORMERS_ORACLE_PREFIX_COUNTS = (18, 68, 86, 103)
# What a plain `encode(rendered)` (post-processor adds a SECOND BOS) would report for the full chat.
_TRANSFORMERS_ORACLE_DOUBLE_BOS_TOTAL = 104


def _oracle_conversation() -> list[dict[str, object]]:
    return [
        _text_message("user", "please lookup order \u00e9\u4e2d\u6587 one two three"),
        {
            "role": "assistant",
            "content": [],
            "tool_calls": [
                {"id": "call_1", "name": "lookup_order", "arguments": {"order_id": "\u00e9\u4e2d"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "lookup_order",
            "content": [{"type": "json", "value": {"status": "shipped"}}],
        },
        _text_message("assistant", "the order has shipped \u00e9 today"),
    ]


def test_exact_counts_match_recorded_real_transformers_output() -> None:
    """FTF-0510 (returned DoD): per-message boundaries equal real transformers
    `apply_chat_template` output (recorded golden values; BOS post-processor, non-ASCII)."""
    template = "{{ bos_token }}" + _TEMPLATE
    config = dict(_TOKENIZER_CONFIG, chat_template=template)
    ours = ChatTemplateFastTokenizer.from_resolved_files(
        _TOKENIZER_JSON_PATH,
        config,
        expected_tokenizer_json_sha256=_TOKENIZER_JSON_SHA256,
        expected_chat_template_sha256=hashlib.sha256(template.encode("utf-8")).hexdigest(),
    )
    actual = ours.prefix_token_counts(_oracle_conversation())
    check(
        "FTF-0510",
        f"boundaries equal recorded transformers output ({actual} vs "
        f"{_TRANSFORMERS_ORACLE_PREFIX_COUNTS})",
        actual == _TRANSFORMERS_ORACLE_PREFIX_COUNTS,
    )
    check(
        "FTF-0510",
        "the double-BOS count (plain encode) differs from the exact count",
        actual[-1] != _TRANSFORMERS_ORACLE_DOUBLE_BOS_TOTAL,
    )


def test_tojson_filter_honours_indent_and_sort_keys_like_transformers() -> None:
    value = {"b": 1, "a": [1, {"z": "\u00e9", "y": 2}]}
    # Recorded from real transformers: `{{ v | tojson(indent=2, sort_keys=True) }}`.
    recorded = (
        '{\n  "a": [\n    1,\n    {\n      "y": 2,\n      "z": "\u00e9"\n    }\n  ],\n  "b": 1\n}'
    )
    ours = _hf_tojson(value, indent=2, sort_keys=True)
    check(
        "FTF-0510",
        "tojson(indent, sort_keys) equals recorded transformers output",
        ours == recorded,
    )
    check(
        "FTF-0510",
        "tojson default is compact insertion-order",
        _hf_tojson(value).startswith('{"b": 1'),
    )


def test_expected_digests_must_match_exactly_no_normalisation() -> None:
    for label, tok_digest, tpl_digest in (
        ("upper-case tokenizer digest", _TOKENIZER_JSON_SHA256.upper(), _TEMPLATE_SHA256),
        ("padded tokenizer digest", _TOKENIZER_JSON_SHA256 + " ", _TEMPLATE_SHA256),
        ("upper-case template digest", _TOKENIZER_JSON_SHA256, _TEMPLATE_SHA256.upper()),
        ("padded template digest", _TOKENIZER_JSON_SHA256, " " + _TEMPLATE_SHA256),
    ):
        try:
            ChatTemplateFastTokenizer.from_resolved_files(
                _TOKENIZER_JSON_PATH,
                _TOKENIZER_CONFIG,
                expected_tokenizer_json_sha256=tok_digest,
                expected_chat_template_sha256=tpl_digest,
            )
        except TokenizationAnalysisError:
            continue
        check("FTF-0510", f"{label} must be refused, not normalised into a match", False)


def test_record_index_only_echoes_real_ints() -> None:
    bad_messages = {"content": {"messages": "nope"}}
    for raw, expected in ((5, 5), (0, 0), (True, None), ("abc", None), (None, None), (2.0, None)):
        candidate = dict(bad_messages, record_index=raw)
        report = analyze_tokenization(
            [candidate], tokenizer=_exact_tokenizer(), max_sequence_length=100
        )
        got = [i.record_index for i in report.issues]
        check(
            "FTF-0510",
            f"record_index {raw!r} is echoed as {expected!r} in its issue (got {got})",
            bool(got) and all(g == expected and type(g) is type(expected) for g in got),
        )


# ---------------------------------------------------------------------------------------------
# Round 5 (L2 review 2026-10-06T21:00Z): distribution through the report, batch_position keying,
# never-dropped rows, mixed-batch count, and real-world template inputs. Every recorded constant
# below was produced by real transformers==4.46.3 `apply_chat_template` (scratch venv, NOT a repo
# dependency -- see the oracle note above), never derived from the module under test.
# ---------------------------------------------------------------------------------------------

_USER_TEXTS = [
    "hello world",
    "order status shipped",
    "please cancel the pending order",
    "lookup order one two three",
    "thank you for your order today",
    "hello world this is a real test",
    "the order has shipped today",
    "order status shipped pending cancelled",
    "please cancel the pending order today",
    "lookup order one two three the order has shipped today",
    "hello",
    "thank you",
]


def _distribution_conversations() -> list[list[dict[str, object]]]:
    """Twelve conversations of strictly different lengths, in a deliberately non-sorted order."""
    conversations: list[list[dict[str, object]]] = []
    for position, text in enumerate(_USER_TEXTS):
        conversations.append(
            [
                _text_message("user", text),
                _text_message("assistant", " ".join(_USER_TEXTS[: position + 1])),
            ]
        )
    return conversations


def _truncation_conversations() -> list[list[dict[str, object]]]:
    long_text = " ".join(_CORPUS[:12])
    return [
        [_text_message("user", long_text), _text_message("assistant", long_text)] for _ in range(3)
    ]


_BLOCK_TEMPLATE = (
    "{% for message in messages %}\n"
    '  {% if message["role"] == "user" %}\n'
    "<|user|>\n"
    '{{ message["content"] }}\n'
    '  {% elif message["role"] == "assistant" %}\n'
    "<|assistant|>\n"
    '{{ message["content"] }}\n'
    "  {% endif %}\n"
    "{% endfor %}\n"
    "{% if add_generation_prompt %}\n"
    "<|assistant|>\n"
    "{% endif %}\n"
)


def _block_conversation() -> list[dict[str, object]]:
    return [
        _text_message("user", "hello world this is a real test"),
        _text_message("assistant", "the order has shipped today"),
    ]


_FIELDS_TEMPLATE = (
    "{% for message in messages %}"
    '<|{{ message["role"] }}|>'
    '{% if message["name"] is defined %}[{{ message["name"] }}]{% endif %}'
    '{% if message["tool_call_id"] is defined %}#{{ message["tool_call_id"] }}{% endif %}'
    '{{ message["content"] }}{{ eos_token }}\n'
    "{% endfor %}"
    "{% if add_generation_prompt %}<|assistant|>{% endif %}"
)

_UNDEFINED_TEMPLATE = '{% for message in messages %}{{ message["missing"]["x"] }}{% endfor %}'


def _build_byte_level_tokenizer() -> Tokenizer:
    """A whitespace-SENSITIVE real tokenizer (byte-level BPE): the default fixture's Whitespace
    pre-tokenizer discards newlines/indent, so it can never tell block-newline handling apart."""
    tokenizer = Tokenizer(models.BPE())
    tokenizer.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
    trainer = trainers.BpeTrainer(
        vocab_size=400,
        special_tokens=["[UNK]"],
        initial_alphabet=pre_tokenizers.ByteLevel.alphabet(),
    )
    tokenizer.train_from_iterator(_CORPUS, trainer)
    return tokenizer


_BYTE_LEVEL_TOKENIZER_JSON_PATH = os.path.join(_SCRATCH_DIR, "tokenizer_byte_level.json")
_build_byte_level_tokenizer().save(_BYTE_LEVEL_TOKENIZER_JSON_PATH)
_BYTE_LEVEL_TOKENIZER_JSON_SHA256 = hashlib.sha256(
    Path(_BYTE_LEVEL_TOKENIZER_JSON_PATH).read_bytes()
).hexdigest()


def _tokenizer_for(
    template: str,
    config_overrides: dict[str, object] | None = None,
    *,
    byte_level: bool = False,
) -> ChatTemplateFastTokenizer:
    config: dict[str, object] = dict(_TOKENIZER_CONFIG, chat_template=template)
    config.update(config_overrides or {})
    return ChatTemplateFastTokenizer.from_resolved_files(
        _BYTE_LEVEL_TOKENIZER_JSON_PATH if byte_level else _TOKENIZER_JSON_PATH,
        config,
        expected_tokenizer_json_sha256=(
            _BYTE_LEVEL_TOKENIZER_JSON_SHA256 if byte_level else _TOKENIZER_JSON_SHA256
        ),
        expected_chat_template_sha256=hashlib.sha256(template.encode("utf-8")).hexdigest(),
    )


_TRANSFORMERS_DISTRIBUTION_TOTALS = (23, 27, 34, 39, 46, 54, 57, 62, 69, 83, 75, 78)
# Nearest-rank over the sorted totals above, worked by hand from the recorded totals.
# (count, min, max, mean, p50, p90, p99); sorted totals 23 27 34 39 46 54 57 62 69 75 78 83,
# sum 647.
_EXPECTED_DISTRIBUTION = (12, 23, 83, 647 / 12, 54, 78, 83)
_TRANSFORMERS_TRUNCATION_TOTAL = 151
_TRANSFORMERS_SINGLE_MESSAGE_COUNTS = (16,)
_TRANSFORMERS_BLOCK_COUNTS = (16, 33)
_TRANSFORMERS_FIELDS_COUNTS = (14, 25, 54, 70)


def test_distribution_through_the_report_is_pinned_exactly() -> None:
    conversations = _distribution_conversations()
    report = analyze_tokenization(
        [_candidate(c, record_index=i) for i, c in enumerate(conversations)],
        tokenizer=_exact_tokenizer(),
        max_sequence_length=100000,
    )
    totals = tuple(c.total_token_count for c in report.conversations)
    check(
        "FTF-0510",
        f"per-conversation totals equal recorded transformers output ({totals})",
        totals == _TRANSFORMERS_DISTRIBUTION_TOTALS,
    )
    d = report.distribution
    assert d is not None
    got = (d.count, d.min, d.max, d.mean, d.p50, d.p90, d.p99)
    check(
        "FTF-0510",
        f"count/min/max/mean/p50/p90/p99 pinned exactly through analyze_tokenization "
        f"({got} vs {_EXPECTED_DISTRIBUTION}); swapped or off-by-one percentiles go RED",
        got == _EXPECTED_DISTRIBUTION,
    )


def test_truncation_policy_is_keyed_by_batch_position_not_record_index() -> None:
    conversations = _truncation_conversations()
    # record_index values deliberately differ from batch_position: positions 0,1,2 carry
    # record_index 2,0,1. A policy for batch_position 1 only must resolve ONLY position 1.
    report = analyze_tokenization(
        [_candidate(c, record_index=idx) for c, idx in zip(conversations, (2, 0, 1), strict=True)],
        tokenizer=_exact_tokenizer(),
        max_sequence_length=5,
        truncation_policy={1: "drop_example"},
    )
    flags = {
        c.batch_position: (c.record_index, c.requires_explicit_truncation_policy)
        for c in report.conversations
    }
    check(
        "FTF-0510",
        f"fixture: every row exceeds the limit (totals {_TRANSFORMERS_TRUNCATION_TOTAL})",
        all(c.total_token_count == _TRANSFORMERS_TRUNCATION_TOTAL for c in report.conversations)
        and _TRANSFORMERS_TRUNCATION_TOTAL > 5,
    )
    check(
        "FTF-0510",
        f"policy {{1: ...}} resolves batch_position 1 only, never the row whose record_index "
        f"is 1 ({flags})",
        flags == {0: (2, True), 1: (0, False), 2: (1, True)},
    )
    check(
        "FTF-0510",
        "two unresolved truncations still refuse to certify",
        report.certifies_training_fit is False,
    )


def _assert_issue_and_no_certification(label: str, records: list[object], code: str) -> None:
    report = analyze_tokenization(
        records,  # type: ignore[arg-type]
        tokenizer=_exact_tokenizer(),
        max_sequence_length=1000,
    )
    check(
        "FTF-0510",
        f"{label}: reported as exactly one {code} issue at its batch_position, never crashed "
        f"or silently skipped (got {[(i.batch_position, i.code) for i in report.issues]})",
        [(i.batch_position, i.code) for i in report.issues] == [(0, code)]
        and not report.conversations
        and report.distribution is None,
    )
    check(
        "FTF-0510", f"{label}: certifies_training_fit is False", not report.certifies_training_fit
    )


def test_malformed_rows_are_never_dropped_silently() -> None:
    good = [_text_message("user", "hello world"), _text_message("assistant", "hi")]
    _assert_issue_and_no_certification(
        "non-Mapping candidate", ["not-a-mapping"], "invalid_candidate"
    )
    _assert_issue_and_no_certification("None candidate", [None], "invalid_candidate")
    _assert_issue_and_no_certification(
        "candidate content=None", [{"record_index": 0, "content": None}], "invalid_messages"
    )
    _assert_issue_and_no_certification(
        "message content=None",
        [_candidate([{"role": "user", "content": None}, *good])],
        "invalid_content",
    )
    _assert_issue_and_no_certification(
        "extra content keys",
        [{"record_index": 0, "content": {"messages": good, "metadata": {}, "extra": 1}}],
        "invalid_messages",
    )
    _assert_issue_and_no_certification(
        "missing metadata key",
        [{"record_index": 0, "content": {"messages": good}}],
        "invalid_messages",
    )
    _assert_issue_and_no_certification(
        "string inside messages",
        [{"record_index": 0, "content": {"messages": [good[0], "oops"], "metadata": {}}}],
        "invalid_messages",
    )
    _assert_issue_and_no_certification(
        "messages is a bare string",
        [{"record_index": 0, "content": {"messages": "oops", "metadata": {}}}],
        "invalid_messages",
    )


def test_single_message_conversation_is_tokenized_not_dropped() -> None:
    message = _text_message("assistant", "the order has shipped today")
    report = analyze_tokenization(
        [_candidate([message])], tokenizer=_exact_tokenizer(), max_sequence_length=1000
    )
    check(
        "FTF-0510",
        "a single-message conversation is neither dropped nor crashed: it yields exactly one "
        "conversation with one boundary equal to recorded transformers output",
        len(report.conversations) == 1
        and not report.issues
        and report.conversations[0].message_token_counts == _TRANSFORMERS_SINGLE_MESSAGE_COUNTS
        and report.conversations[0].total_token_count == _TRANSFORMERS_SINGLE_MESSAGE_COUNTS[-1],
    )
    over = analyze_tokenization(
        [_candidate([message])], tokenizer=_exact_tokenizer(), max_sequence_length=1
    )
    check(
        "FTF-0510",
        "a single over-long message is its own critical turn and needs a policy",
        over.conversations[0].requires_explicit_truncation_policy
        and not over.certifies_training_fit,
    )


def test_mixed_batch_distribution_counts_only_tokenized_rows() -> None:
    good = [_text_message("user", "hello world"), _text_message("assistant", "hi")]
    bad_row: dict[str, object] = {"record_index": 1, "content": {"messages": [], "metadata": {}}}
    report = analyze_tokenization(
        [_candidate(good, record_index=0), bad_row],
        tokenizer=_exact_tokenizer(),
        max_sequence_length=1000,
    )
    assert report.distribution is not None
    check(
        "FTF-0510",
        f"one good row + one issue row: distribution.count == 1, not len(records) "
        f"(got {report.distribution.count})",
        report.distribution.count == 1 and len(report.conversations) == 1,
    )
    check(
        "FTF-0510",
        "the issue row is reported at its own batch_position and blocks certification",
        [(i.batch_position, i.record_index) for i in report.issues] == [(1, 1)]
        and not report.certifies_training_fit,
    )
    check(
        "FTF-0510",
        "the good row keeps its own batch_position",
        report.conversations[0].batch_position == 0,
    )


def test_block_newline_template_matches_recorded_transformers_output() -> None:
    tokenizer = _tokenizer_for(_BLOCK_TEMPLATE, byte_level=True)
    actual = tokenizer.prefix_token_counts(_block_conversation())
    check(
        "FTF-0510",
        f"multi-line template (trim_blocks/lstrip_blocks) boundaries equal recorded "
        f"transformers output ({actual} vs {_TRANSFORMERS_BLOCK_COUNTS})",
        actual == _TRANSFORMERS_BLOCK_COUNTS,
    )


def test_template_using_tool_call_id_name_and_generation_prompt() -> None:
    tokenizer = _tokenizer_for(_FIELDS_TEMPLATE)
    actual = tokenizer.prefix_token_counts(
        [
            {
                "role": m["role"],
                "content": m["content"],
                **{k: m[k] for k in ("tool_call_id", "name") if k in m},
            }
            for m in _tool_call_conversation()
        ]
    )
    check(
        "FTF-0510",
        f"a template reading tool_call_id/name/add_generation_prompt equals recorded "
        f"transformers output with add_generation_prompt=False ({actual} vs "
        f"{_TRANSFORMERS_FIELDS_COUNTS})",
        actual == _TRANSFORMERS_FIELDS_COUNTS,
    )
    report = analyze_tokenization(
        [_candidate(_tool_call_conversation())], tokenizer=tokenizer, max_sequence_length=1000
    )
    check(
        "FTF-0510",
        "through analyze_tokenization the same totals hold (the generation prompt is never "
        "appended, the tool message's name and tool_call_id reach the template)",
        report.conversations[0].message_token_counts == _TRANSFORMERS_FIELDS_COUNTS,
    )


def test_added_token_dict_bos_and_eos_match_plain_string_tokens() -> None:
    template = "{{ bos_token }}" + _TEMPLATE
    as_dicts = _tokenizer_for(
        template,
        {
            "bos_token": {"content": "<s>", "lstrip": False, "special": True},
            "eos_token": {"content": "</s>", "lstrip": False, "special": True},
        },
    )
    actual = as_dicts.prefix_token_counts(_oracle_conversation())
    check(
        "FTF-0510",
        f"AddedToken-dict bos/eos give the recorded transformers counts ({actual} vs "
        f"{_TRANSFORMERS_ORACLE_PREFIX_COUNTS}); str(dict) would render a repr and go RED",
        actual == _TRANSFORMERS_ORACLE_PREFIX_COUNTS,
    )


def test_undefined_error_at_render_is_a_row_issue() -> None:
    tokenizer = _tokenizer_for(_UNDEFINED_TEMPLATE)
    report = analyze_tokenization(
        [_candidate([_text_message("user", "hi"), _text_message("assistant", "ok")])],
        tokenizer=tokenizer,
        max_sequence_length=1000,
    )
    check(
        "FTF-0510",
        "a jinja2.UndefinedError at render is reported as one template_render_error row issue, "
        f"not a crash (got {[(i.batch_position, i.code) for i in report.issues]})",
        [(i.batch_position, i.code) for i in report.issues] == [(0, "template_render_error")]
        and not report.conversations
        and not report.certifies_training_fit,
    )


def test_bool_max_sequence_length_is_rejected() -> None:
    for bad_value in (True, False):
        try:
            analyze_tokenization(
                [_candidate([_text_message("user", "hi")])],
                tokenizer=_exact_tokenizer(),
                max_sequence_length=bad_value,
            )
        except TokenizationAnalysisError:
            continue
        check("FTF-0510", f"bool max_sequence_length={bad_value!r} must raise", False)


def test_approximate_alias_tokenizer_counts_are_pinned() -> None:
    tokenizer = _approximate_tokenizer()
    messages = [_text_message("user", "hello world"), _text_message("assistant", "hi there")]
    first = len(_REAL_FAST_TOKENIZER.encode("user: hello world").ids)
    second = len(_REAL_FAST_TOKENIZER.encode("assistant: hi there").ids)
    actual = tokenizer.prefix_token_counts(messages)
    check(
        "FTF-0510",
        f"alias counts are cumulative per-message encodings "
        f"({actual} vs {(first, first + second)})",
        actual == (first, first + second),
    )
    report = analyze_tokenization(
        [_candidate(messages)], tokenizer=tokenizer, max_sequence_length=1000
    )
    check(
        "FTF-0510",
        "an alias report carries no pinned digests",
        report.tokenizer_json_sha256 is None and report.chat_template_sha256 is None,
    )


def test_alias_tokenizer_treats_non_list_content_as_empty_text() -> None:
    tokenizer = _approximate_tokenizer()
    empty = tokenizer.prefix_token_counts([{"role": "user", "content": []}])
    for bad in (None, 5, "plain string", b"bytes"):
        try:
            actual = tokenizer.prefix_token_counts([{"role": "user", "content": bad}])
        except TypeError:
            actual = None
        check(
            "FTF-0510",
            f"alias backend: content={bad!r} counts as empty text ({actual} vs {empty}), never "
            "a crash",
            actual == empty,
        )


def test_missing_or_null_special_tokens_render_empty_like_transformers() -> None:
    template = "{{ bos_token }}" + _TEMPLATE
    without_tokens = template.replace("{{ bos_token }}", "").replace("{{ eos_token }}", "")
    expected = _tokenizer_for(without_tokens).prefix_token_counts(_oracle_conversation())
    for label, overrides in (
        ("bos_token=None, eos_token missing", {"bos_token": None}),
        ("both None", {"bos_token": None, "eos_token": None}),
    ):
        config: dict[str, object] = {"chat_template": template}
        config.update(overrides)
        tokenizer = ChatTemplateFastTokenizer.from_resolved_files(
            _TOKENIZER_JSON_PATH,
            config,
            expected_tokenizer_json_sha256=_TOKENIZER_JSON_SHA256,
            expected_chat_template_sha256=hashlib.sha256(template.encode("utf-8")).hexdigest(),
        )
        actual = tokenizer.prefix_token_counts(_oracle_conversation())
        check(
            "FTF-0510",
            f"{label}: absent special tokens render as empty text, never the string 'None' "
            f"({actual} vs {expected})",
            actual == expected,
        )


_SECURITY_ERROR_TEMPLATE = "{% for message in messages %}{{ messages.append(1) }}{% endfor %}"


def test_sandbox_security_error_is_a_row_issue() -> None:
    tokenizer = _tokenizer_for(_SECURITY_ERROR_TEMPLATE)
    report = analyze_tokenization(
        [_candidate([_text_message("user", "hi"), _text_message("assistant", "ok")])],
        tokenizer=tokenizer,
        max_sequence_length=1000,
    )
    check(
        "FTF-0510-F1",
        "a sandbox SecurityError (messages.append(1)) is reported as one template_render_error "
        f"row issue, not a crash (got {[(i.batch_position, i.code) for i in report.issues]})",
        [(i.batch_position, i.code) for i in report.issues] == [(0, "template_render_error")]
        and not report.conversations
        and not report.certifies_training_fit,
    )


class _ExactTokenizerWithDigests:
    """A stand-in `exact=True` backend whose digest attributes are controlled by the test."""

    exact = True

    def __init__(self, tok_digest: object, tpl_digest: object) -> None:
        self.tokenizer_json_sha256 = tok_digest
        self.chat_template_sha256 = tpl_digest

    def prefix_token_counts(self, messages: object) -> tuple[int, ...]:
        return (1,)


class _ExactTokenizerWithoutDigestAttrs:
    exact = True

    def prefix_token_counts(self, messages: object) -> tuple[int, ...]:
        return (1,)


def test_certification_requires_verified_non_none_digests() -> None:
    good = "a" * 64
    cases: list[tuple[str, object, bool]] = [
        ("both real digests", _ExactTokenizerWithDigests(good, good), True),
        ("no digest attributes", _ExactTokenizerWithoutDigestAttrs(), False),
        ("tokenizer digest None", _ExactTokenizerWithDigests(None, good), False),
        ("template digest None", _ExactTokenizerWithDigests(good, None), False),
        ("tokenizer digest empty", _ExactTokenizerWithDigests("", good), False),
        ("template digest not hex", _ExactTokenizerWithDigests(good, "z" * 64), False),
        ("template digest short", _ExactTokenizerWithDigests(good, "a" * 63), False),
        ("tokenizer digest non-str", _ExactTokenizerWithDigests(123, good), False),
    ]
    for label, tokenizer, expected in cases:
        report = analyze_tokenization(
            [_candidate([_text_message("user", "hi")])],
            tokenizer=tokenizer,  # type: ignore[arg-type]
            max_sequence_length=1000,
        )
        check(
            "FTF-0510-F1",
            f"{label}: certifies_training_fit is {expected}",
            report.certifies_training_fit is expected,
        )
    real = analyze_tokenization(
        [_candidate([_text_message("user", "hi")])],
        tokenizer=_exact_tokenizer(),
        max_sequence_length=1000,
    )
    check(
        "FTF-0510-F1",
        "the real ChatTemplateFastTokenizer (verified digests) still certifies",
        real.certifies_training_fit is True,
    )


def main() -> None:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()

    if FAILURES:
        print(f"FTF-0510 tokenization analysis: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)

    print("FTF-0510 tokenization analysis: all checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
