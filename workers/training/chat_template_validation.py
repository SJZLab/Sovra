"""Chat template validation (FTF-0707; FINE_TUNING_FACTORY_RELEASE_1.md Sections 13-17, 68, 70, 77,
81 and Section 78.1 item 2).

Refined from the packet path `services/training-worker/trainers/chat_template_validation.py` to
`workers/training/` (Control-plane ruling 1), next to FTF-0706's `base_artifact_loading.py`.

One renderer. `ChatRenderer` is built only from the base artifact FTF-0706 loaded and verified
(`LoadedBaseArtifact`): its real Rust `tokenizers` tokenizer and the `chat_template` string of the
verified `tokenizer_config.json`, re-checked against the `chat_template_sha256` FTF-0706 recorded.
The same three methods serve every consumer, so there is no second template implementation:

  - `build_training_example` -- the trainer input path: canonical conversation (FTF-0506/FTF-0507
    message documents plus the FTF-0506 `tool_schemas` mapping) -> rendered text -> token ids ->
    assistant-only labels built from the real token offsets. Validation is part of building the
    tensors, so the tensors the trainer receives are the ones that passed (Section 78.1 item 2).
  - `inference_prompt_ids` -- the inference/serving-parity path: the same conversion and template
    with `add_generation_prompt=True`.
  - `render` -- the one Jinja2 render both use (sandboxed, like Hugging Face `apply_chat_template`).

Special tokens belong to the template (the Hugging Face / Axolotl / vLLM chat-template convention):
text is tokenized with `add_special_tokens=False`, so the tokenizer's post-processor never adds a
second BOS/EOS on top of the template's own.

Checks (each a typed `ChatTemplateValidationError`, state `failed`, static reason, no content):

  - `chat_template_missing` / `chat_template_digest_mismatch` / `chat_template_invalid`: the base
    artifact has no template, the file on disk differs from the digest FTF-0706 verified, or the
    template does not compile or render.
  - `conversation_invalid`: not the canonical FTF-0506 shape (strict keys, roles, content parts,
    tool calls only on assistant turns, tool results answering an earlier call of a declared tool).
  - `special_token_in_content`: a message carries the text of a special token (it would be parsed
    as a control token).
  - `template_prefix_unstable`: the render of the conversation up to an assistant turn is not a
    prefix of the full render, so turn boundaries cannot be located exactly.
  - `mask_covers_non_assistant`: an assistant span would start inside the preceding user, system or
    tool text.
  - `train_inference_mismatch`: the inference prompt (generation prompt on) is not the exact text,
    or the exact token ids, the trainer sees before that assistant turn.
  - `role_unhandled`: a system, user or assistant message the template does not render (its text is
    absent from its own part of the render).
  - `tool_format_unsupported`: a tool schema, tool call (name, id, arguments) or tool result (id,
    content) the template does not render as data.
  - `special_token_doubled`: the same special token twice in a row, or BOS more than once.
  - `mask_boundary_unaligned`: a token straddles an assistant span boundary.
  - `assistant_mask_empty`: no assistant turn, or an assistant turn with no supervised token.
  - `assistant_turn_truncated`: the sequence is longer than `max_seq_length` and the cut would drop
    a supervised token. A tail with no supervised token is cut explicitly and counted.
  - `no_training_conversations`: the job's training split yields nothing to train on.

`validate_chat_template` is the preflight `prepare_training_job` runs right after the base load
and before any dataset is mounted (golden probe conversation, no tools);
`validate_training_conversations` runs every training conversation of the mounted split through
`build_training_example` before the job is handed to the trainer. Either failure stops the job
(FTF-0706's stage removes the job directory, so nothing stays mounted).

Disclosed: `strftime_now` and other Hugging Face template globals beyond `raise_exception` are not
provided (a template calling them fails `chat_template_invalid`, never renders a guessed value).
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, cast

import jinja2
from jinja2.ext import loopcontrols
from jinja2.sandbox import ImmutableSandboxedEnvironment
from tokenizers import Tokenizer

from workers.training.base_artifact_loading import LoadedBaseArtifact

__all__ = [
    "CHAT_TEMPLATE_ERROR_CODES",
    "IGNORE_INDEX",
    "ChatRenderer",
    "ChatTemplateValidationError",
    "TrainingConversation",
    "TrainingExample",
    "validate_chat_template",
    "validate_training_conversations",
]

IGNORE_INDEX: Final = -100
STATE_FAILED: Final = "failed"

CHAT_TEMPLATE_ERROR_CODES: Final = (
    "assistant_end_not_supervised",
    "assistant_mask_empty",
    "assistant_turn_empty",
    "assistant_turn_truncated",
    "chat_template_digest_mismatch",
    "chat_template_invalid",
    "chat_template_missing",
    "conversation_invalid",
    "generation_prompt_ignored",
    "mask_boundary_unaligned",
    "mask_covers_non_assistant",
    "no_training_conversations",
    "role_unhandled",
    "special_token_doubled",
    "special_token_in_content",
    "template_prefix_unstable",
    "tool_format_unsupported",
    "train_inference_mismatch",
)

_ROLES: Final = frozenset({"system", "user", "assistant", "tool"})
_MESSAGE_KEYS: Final = {
    "system": frozenset({"role", "content", "name"}),
    "user": frozenset({"role", "content", "name"}),
    "assistant": frozenset({"role", "content", "name", "tool_calls"}),
    "tool": frozenset({"role", "content", "name", "tool_call_id"}),
}
_TOOL_CALL_KEYS: Final = frozenset({"id", "name", "arguments"})

# Golden probe for the pre-mount preflight: two plain turns, no system (some real templates refuse
# a system role) and no tools (a template without tool support is refused only by a conversation
# that really uses tools).
_PROBE: Final = (
    {"role": "user", "content": [{"type": "text", "text": "hello"}]},
    {"role": "assistant", "content": [{"type": "text", "text": "world"}]},
    {"role": "user", "content": [{"type": "text", "text": "hello again"}]},
    {"role": "assistant", "content": [{"type": "text", "text": "world again"}]},
)


class ChatTemplateValidationError(Exception):
    """A typed preflight refusal. The message is `<code>: <static reason>` only."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason
        self.state = STATE_FAILED


def _fail(code: str, reason: str) -> ChatTemplateValidationError:
    return ChatTemplateValidationError(code, reason)


class _TemplateRaised(Exception):
    pass


def _raise_exception(message: object) -> None:
    raise _TemplateRaised(str(message))


def _tojson(
    value: object,
    ensure_ascii: bool = False,
    indent: int | None = None,
    separators: tuple[str, str] | None = None,
    sort_keys: bool = False,
) -> str:
    # transformers' chat-template `tojson` (no HTML escaping, `ensure_ascii=False`).
    return json.dumps(
        value, ensure_ascii=ensure_ascii, indent=indent, separators=separators, sort_keys=sort_keys
    )


def _environment() -> ImmutableSandboxedEnvironment:
    env = ImmutableSandboxedEnvironment(
        trim_blocks=True, lstrip_blocks=True, extensions=[loopcontrols]
    )
    env.filters["tojson"] = _tojson
    env.globals["raise_exception"] = _raise_exception
    return env


@dataclass(frozen=True)
class TrainingConversation:
    """A canonical conversation: FTF-0506 `CanonicalMessage.to_canonical()` documents, and the
    FTF-0506 `tool_schemas` mapping (tool name -> argument JSON schema) its tool calls use."""

    messages: Sequence[Mapping[str, object]]
    tool_schemas: Mapping[str, Mapping[str, object]]


@dataclass(frozen=True)
class TrainingExample:
    """The tensors handed to the trainer: `labels` is `input_ids` with every token outside an
    assistant turn set to `IGNORE_INDEX`."""

    input_ids: tuple[int, ...]
    labels: tuple[int, ...]
    assistant_mask: tuple[int, ...]
    truncated_tokens: int


# -- canonical -> template messages -------------------------------------------------------------


def _text_of(content: object) -> str:
    if type(content) is not list:
        raise _fail("conversation_invalid", "content_not_a_part_list")
    parts: list[str] = []
    for part in content:
        if not isinstance(part, Mapping):
            raise _fail("conversation_invalid", "content_part_not_an_object")
        kind = part.get("type")
        if kind == "text" and set(part) == {"type", "text"} and type(part["text"]) is str:
            parts.append(part["text"])
        elif kind == "json" and set(part) == {"type", "value"}:
            parts.append(json.dumps(part["value"], ensure_ascii=False, sort_keys=True))
        else:
            raise _fail("conversation_invalid", "content_part_unsupported")
    return "".join(parts)


def _template_messages(
    conversation: TrainingConversation,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Canonical (FTF-0506) -> the message and tool shape real chat templates are written against
    (`content` string, `tool_calls[*].function.{name, arguments}`, OpenAI-style `tools`)."""
    if not isinstance(conversation.tool_schemas, Mapping):
        raise _fail("conversation_invalid", "tool_schemas_not_a_mapping")
    tools: list[dict[str, object]] = []
    for name, schema in conversation.tool_schemas.items():
        if type(name) is not str or not name or not isinstance(schema, Mapping):
            raise _fail("conversation_invalid", "tool_schema_invalid")
        tools.append({"type": "function", "function": {"name": name, "parameters": dict(schema)}})
    messages = conversation.messages
    if isinstance(messages, str | bytes) or not isinstance(messages, Sequence) or not messages:
        raise _fail("conversation_invalid", "messages_not_a_non_empty_list")
    out: list[dict[str, object]] = []
    open_calls: set[str] = set()
    seen_calls: set[str] = set()
    for message in messages:
        if not isinstance(message, Mapping):
            raise _fail("conversation_invalid", "message_not_an_object")
        role = message.get("role")
        if type(role) is not str or role not in _ROLES:
            raise _fail("conversation_invalid", "role_unknown")
        if not set(message) <= _MESSAGE_KEYS[role] or "content" not in message:
            raise _fail("conversation_invalid", "message_fields_unexpected")
        item: dict[str, object] = {"role": role, "content": _text_of(message["content"])}
        if (
            item["role"] == "assistant"
            and "tool_calls" not in message
            and not str(item["content"]).split()
        ):
            # It would train only on the end-of-turn token.
            raise _fail("assistant_turn_empty", "assistant_turn_has_no_content_or_tool_call")
        if "name" in message:
            if type(message["name"]) is not str:
                raise _fail("conversation_invalid", "name_not_a_string")
            item["name"] = message["name"]
        if item["role"] != "tool":
            # Only the turn right before may be answered: any other turn closes open calls.
            open_calls = set()
        if item["role"] == "assistant" and "tool_calls" in message:
            calls = _tool_calls(message["tool_calls"], conversation, seen_calls)
            item["tool_calls"] = calls
            open_calls = {str(call["id"]) for call in calls}
        if item["role"] == "tool":
            call_id = message.get("tool_call_id")
            if type(call_id) is not str or call_id not in open_calls:
                raise _fail("conversation_invalid", "tool_result_without_open_call")
            open_calls.discard(call_id)
            item["tool_call_id"] = call_id
        out.append(item)
    return out, tools


def _tool_calls(
    raw: object, conversation: TrainingConversation, seen: set[str]
) -> list[dict[str, object]]:
    if type(raw) is not list or not raw:
        raise _fail("conversation_invalid", "tool_calls_not_a_non_empty_list")
    calls: list[dict[str, object]] = []
    for call in raw:
        if not isinstance(call, Mapping) or set(call) != _TOOL_CALL_KEYS:
            raise _fail("conversation_invalid", "tool_call_fields_unexpected")
        call_id, name, arguments = call["id"], call["name"], call["arguments"]
        if type(call_id) is not str or not call_id or call_id in seen:
            raise _fail("conversation_invalid", "tool_call_id_invalid")
        if type(name) is not str or name not in conversation.tool_schemas:
            raise _fail("conversation_invalid", "tool_call_names_undeclared_tool")
        if not isinstance(arguments, Mapping):
            raise _fail("conversation_invalid", "tool_call_arguments_not_an_object")
        seen.add(call_id)
        calls.append(
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": dict(arguments)},
            }
        )
    return calls


def _strings(value: object) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _strings(item)


def _json_values(text: str) -> Iterable[object]:
    """Every JSON object that starts at a `{` in `text` (nested ones included)."""
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            yield decoder.raw_decode(text, start)[0]
        except ValueError:
            pass
        start = text.find("{", start + 1)


def _contains_json(text: str, wanted: object) -> bool:
    return any(value == wanted for value in _json_values(text))


_MARKER: Final = "_sovra_probe_7f3a"


def _set(k: int, path: tuple[str | int, ...]) -> Callable[[list[dict[str, object]]], str]:
    """An edit for `ChatRenderer._renders`: appends a marker to the string at messages[k][path]."""

    def edit(messages: list[dict[str, object]]) -> str:
        holder: Any = messages[k]
        for key in path[:-1]:
            holder = holder[key]
        holder[path[-1]] = str(holder[path[-1]]) + _MARKER
        return str(holder[path[-1]])

    return edit


# -- the renderer -------------------------------------------------------------------------------


class ChatRenderer:
    """The one renderer for training tensors and inference prompts of one approved base artifact."""

    def __init__(
        self,
        *,
        tokenizer: Tokenizer,
        template: jinja2.Template,
        special_tokens: Mapping[str, str],
        special_ids: frozenset[int],
        end_ids: frozenset[int],
        injection_texts: frozenset[str],
        bos_id: int | None,
    ) -> None:
        self._tokenizer = tokenizer
        self._template = template
        self._special_tokens = dict(special_tokens)
        self._special_texts = tuple(sorted({t for t in injection_texts if t}))
        self._special_ids = special_ids
        self._end_ids = end_ids
        self._bos_id = bos_id

    @classmethod
    def from_base(cls, base: LoadedBaseArtifact) -> ChatRenderer:
        expected = base.tokenizer_config.chat_template_sha256
        if expected is None:
            raise _fail("chat_template_missing", "base_artifact_has_no_chat_template")
        try:
            document = json.loads((base.directory / "tokenizer_config.json").read_bytes())
        except (OSError, ValueError):
            raise _fail("chat_template_digest_mismatch", "tokenizer_config_unreadable") from None
        chat_template = document.get("chat_template") if isinstance(document, dict) else None
        if type(chat_template) is not str or not hmac.compare_digest(
            hashlib.sha256(chat_template.encode("utf-8")).hexdigest(), expected
        ):
            raise _fail("chat_template_digest_mismatch", "template_differs_from_verified_digest")
        try:
            template = _environment().from_string(chat_template)
        except jinja2.TemplateError:
            raise _fail("chat_template_invalid", "template_does_not_compile") from None
        tokens = dict(base.tokenizer_config.special_tokens)
        texts = set(tokens.values()) | set(base.tokenizer_config.additional_special_tokens)
        special_ids: set[int] = set()
        # Every added token is matched whole before pre-tokenization, so its text in a message
        # would become that control id whatever its `special` flag: all are refused in content.
        injection = set(texts)
        for token_id, added in base.tokenizer.get_added_tokens_decoder().items():
            injection.add(added.content)
            if added.special:
                special_ids.add(token_id)
                texts.add(added.content)
        found = (base.tokenizer.token_to_id(text) for text in texts)
        special_ids |= {token_id for token_id in found if token_id is not None}
        # End-of-turn tokens: every special id, even when the pad token is the EOS token.
        end_ids = frozenset(special_ids)
        # Unknown and padding tokens legitimately repeat; they are not control tokens a template or
        # tokenizer could add twice.
        repeatable = (tokens.get("unk_token"), tokens.get("pad_token"))
        special_ids -= {base.tokenizer.token_to_id(t) for t in repeatable if t} - {None}
        for index, text in enumerate(sorted(texts - set(tokens.values()))):
            tokens[f"additional_{index}"] = text
        bos = tokens.get("bos_token")
        return cls(
            tokenizer=base.tokenizer,
            template=template,
            special_tokens=tokens,
            special_ids=frozenset(special_ids),
            end_ids=end_ids,
            injection_texts=frozenset(injection),
            bos_id=None if bos is None else base.tokenizer.token_to_id(bos),
        )

    def render(
        self,
        messages: Sequence[Mapping[str, object]],
        tools: Sequence[Mapping[str, object]],
        *,
        add_generation_prompt: bool,
    ) -> str:
        try:
            return self._template.render(
                messages=[dict(m) for m in messages],
                tools=list(tools) or None,
                add_generation_prompt=add_generation_prompt,
                bos_token=self._special_tokens.get("bos_token", ""),
                eos_token=self._special_tokens.get("eos_token", ""),
                pad_token=self._special_tokens.get("pad_token", ""),
                unk_token=self._special_tokens.get("unk_token", ""),
            )
        except _TemplateRaised:
            raise _fail("conversation_invalid", "template_rejected_the_conversation") from None
        except Exception:  # noqa: BLE001  # a template can raise anything; never echo it
            raise _fail("chat_template_invalid", "template_does_not_render") from None

    def _ids(self, text: str) -> tuple[list[int], list[tuple[int, int]]]:
        encoding = self._tokenizer.encode(text, add_special_tokens=False)
        return list(encoding.ids), list(encoding.offsets)

    def _prepared(
        self, conversation: TrainingConversation
    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        messages, tools = _template_messages(conversation)
        for text in _strings([messages, tools]):
            if any(special in text for special in self._special_texts):
                raise _fail("special_token_in_content", "message_contains_special_token_text")
        return messages, tools

    def inference_prompt_ids(self, conversation: TrainingConversation) -> tuple[int, ...]:
        """The serving path: the same conversion and template with the generation prompt on."""
        messages, tools = self._prepared(conversation)
        if messages[-1]["role"] == "assistant":
            raise _fail("conversation_invalid", "prompt_ends_with_assistant_turn")
        return tuple(self._ids(self.render(messages, tools, add_generation_prompt=True))[0])

    def build_training_example(
        self, conversation: TrainingConversation, *, max_seq_length: int
    ) -> TrainingExample:
        """The trainer input path: render once, tokenize once, label assistant turns only."""
        messages, tools = self._prepared(conversation)
        full = self.render(messages, tools, add_generation_prompt=False)
        assistant = [k for k, m in enumerate(messages) if m["role"] == "assistant"]
        if not assistant:
            raise _fail("assistant_mask_empty", "conversation_has_no_assistant_turn")

        # Character spans: segment k = [end of render(:k), end of render(:k+1)); assistant span k
        # = [end of render(:k) with the generation prompt, end of render(:k+1)).
        spans: list[tuple[int, int, int]] = []  # (message index, span start, span end)
        prompts: list[str] = []
        previous_end = 0
        for k in assistant:
            before = self.render(messages[:k], tools, add_generation_prompt=False)
            upto = self.render(messages[: k + 1], tools, add_generation_prompt=False)
            prompt = self.render(messages[:k], tools, add_generation_prompt=True)
            if not (full.startswith(upto) and upto.startswith(before)):
                raise _fail("template_prefix_unstable", "turn_render_not_a_prefix_of_full_render")
            if len(prompt) < len(before) or len(before) < previous_end:
                raise _fail("mask_covers_non_assistant", "assistant_span_starts_in_other_turn")
            if not upto.startswith(prompt):
                raise _fail("train_inference_mismatch", "generation_prompt_differs_from_training")
            words = str(messages[k]["content"]).split()
            answer = upto[len(prompt) :]
            header = answer.split(words[0], 1)[0] if words and words[0] in answer else ""
            if prompt == before and header.split():
                # The template ignores `add_generation_prompt`: the serving prompt lacks the
                # assistant header the trainer sees (and supervises) before the answer.
                raise _fail("generation_prompt_ignored", "inference_prompt_lacks_assistant_header")
            spans.append((k, len(prompt), len(upto)))
            prompts.append(prompt)
            previous_end = len(upto)

        ids, offsets = self._ids(full)
        for left, right in zip(ids, ids[1:], strict=False):
            if left == right and right in self._special_ids:
                raise _fail("special_token_doubled", "same_special_token_twice_in_a_row")
        if ids.count(self._bos_id) > 1:  # type: ignore[arg-type]
            raise _fail("special_token_doubled", "bos_token_more_than_once")

        # Train vs inference: the ids the serving path builds for the prompt are exactly the ids the
        # trainer sees before the assistant turn.
        for prompt in prompts:
            prompt_ids, _ = self._ids(prompt)
            if ids[: len(prompt_ids)] != prompt_ids:
                raise _fail("train_inference_mismatch", "prompt_token_ids_differ_from_training")

        mask = [0] * len(ids)
        members: list[list[int]] = []
        for _k, start, end in spans:
            supervised: list[int] = []
            for j, (s, e) in enumerate(offsets):
                if s < start < e or s < end < e:
                    raise _fail("mask_boundary_unaligned", "token_straddles_assistant_boundary")
                if start <= s and e <= end:
                    mask[j] = 1
                    supervised.append(j)
            if not supervised:
                raise _fail("assistant_mask_empty", "assistant_turn_has_no_supervised_token")
            members.append(supervised)

        self._check_rendered(full, messages, tools, spans)

        for supervised in members:
            # The turn must teach the model to stop: its last non-blank supervised token is an
            # end-of-turn control token (EOS, `<|im_end|>`, ...), not plain text.
            last = [ids[j] for j in supervised if full[offsets[j][0] : offsets[j][1]].split()]
            if not last or last[-1] not in self._end_ids:
                raise _fail("assistant_end_not_supervised", "assistant_turn_has_no_end_token")

        if any(mask[max_seq_length:]):
            raise _fail("assistant_turn_truncated", "cut_drops_a_supervised_token")
        truncated = max(0, len(ids) - max_seq_length)
        ids, mask = ids[:max_seq_length], mask[:max_seq_length]
        labels = tuple(t if m else IGNORE_INDEX for t, m in zip(ids, mask, strict=True))
        return TrainingExample(
            input_ids=tuple(ids),
            labels=labels,
            assistant_mask=tuple(mask),
            truncated_tokens=truncated,
        )

    def _renders(
        self,
        full: str,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        edit: Callable[[list[dict[str, object]]], str],
    ) -> bool:
        """True when changing one value (by `edit`, on a deep copy) changes the render and the new
        value appears in it: the template really renders that value, not text that merely
        contains it (an id "1" inside "District 1")."""
        changed = json.loads(json.dumps(messages))
        marker = edit(changed)
        other = self.render(changed, tools, add_generation_prompt=False)
        return other.count(marker) > full.count(marker)

    def _check_rendered(
        self,
        full: str,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        spans: list[tuple[int, int, int]],
    ) -> None:
        """Every message, tool call, tool result and tool schema is present, as data, in its own
        part of the render: assistant turns in their span, the others between assistant spans."""
        for tool in tools:
            function = tool["function"]
            if not (_contains_json(full, tool) or _contains_json(full, function)):
                raise _fail("tool_format_unsupported", "tool_schema_not_rendered")
        bounds = {k: (start, end) for k, start, end in spans}
        region_start = 0
        regions: dict[int, tuple[int, int]] = {}
        pending: list[int] = []
        for k in range(len(messages)):
            if k in bounds:
                for p in pending:
                    regions[p] = (region_start, bounds[k][0])
                pending = []
                regions[k] = bounds[k]
                region_start = bounds[k][1]
            else:
                pending.append(k)
        for p in pending:
            regions[p] = (region_start, len(full))
        for k, message in enumerate(messages):
            start, end = regions[k]
            part = full[start:end]
            text = str(message["content"]).strip()
            if message["role"] == "tool":
                if not (
                    self._renders(full, messages, tools, _set(k, ("tool_call_id",)))
                    and self._renders(full, messages, tools, _set(k, ("content",)))
                ):
                    raise _fail("tool_format_unsupported", "tool_result_not_rendered")
                continue
            if not part.split() or (text and text not in part):
                raise _fail("role_unhandled", "message_not_rendered")
            calls = cast("list[dict[str, object]]", message.get("tool_calls", []))
            for index, call in enumerate(calls):
                function = cast("dict[str, object]", call["function"])
                if not (
                    _contains_json(part, function["arguments"])
                    and self._renders(full, messages, tools, _set(k, ("tool_calls", index, "id")))
                    and self._renders(
                        full, messages, tools, _set(k, ("tool_calls", index, "function", "name"))
                    )
                ):
                    raise _fail("tool_format_unsupported", "tool_call_not_rendered")


# -- the preflight entry points -----------------------------------------------------------------


def validate_chat_template(base: LoadedBaseArtifact, *, max_seq_length: int) -> ChatRenderer:
    """Pre-mount preflight: build the renderer from the verified base artifact and prove it on the
    golden probe (assistant-only mask, special tokens, train/inference parity)."""
    renderer = ChatRenderer.from_base(base)
    probe = TrainingConversation(messages=_PROBE, tool_schemas={})
    renderer.build_training_example(probe, max_seq_length=max_seq_length)
    return renderer


def validate_training_conversations(
    renderer: ChatRenderer,
    conversations: Iterable[TrainingConversation],
    *,
    max_seq_length: int,
    on_example: Callable[[TrainingExample], None] | None = None,
) -> int:
    """Runs every training conversation through the trainer input path; returns how many."""
    count = 0
    for conversation in conversations:
        example = renderer.build_training_example(conversation, max_seq_length=max_seq_length)
        if on_example is not None:
            on_example(example)
        count += 1
    if count == 0:
        raise _fail("no_training_conversations", "training_split_is_empty")
    return count
