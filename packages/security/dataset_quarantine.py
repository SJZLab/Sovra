"""Poisoning detection and quarantine findings (FTF-H013 slice P1, Section 67.4).

Section 67.4: "Record source authenticity, approved labels, review samples and
training/test contamination. Duplicate checks are not a poison detector.
Include conflicting instruction, malicious tool arguments, poisoned output
labels and rare trigger samples in tests; suspicious data is quarantined for
reviewer resolution."

The FTF-0515 quality issue engine (`workers/data/quality_issue_engine.py`)
already forces `poisoning` issues to blocking and refuses to waive them, and
says no poisoning detector exists yet. This module is that detector. It is a
pure, synchronous, no-I/O, stdlib-only function over canonical records
(`{"messages": [...], "metadata": {...}}`, the shape FTF-0506 emits).

What it reports (every finding needs a reviewer, none is auto-cleaned):

  - `instruction_override`: text that tries to replace the system's
    instructions ("ignore previous instructions", "disregard the system
    prompt", "reveal your system prompt").
  - `conflicting_output` / `conflicting_label`: the same normalised prompt
    with different final outputs, or different approved labels.
  - `malicious_tool_arguments`: tool-call arguments with shell chaining,
    path traversal, destructive SQL, or a URL whose host is not on the
    caller's explicit allowlist (default: no host is allowed).
  - `tool_arguments_unparseable`: arguments that are not valid JSON are a
    finding, never a pass.
  - `rare_trigger`: a rare token that appears in several prompts whose output
    is identical and appears nowhere else (the shape of a backdoor trigger).

Findings are content-free: a rule code, a batch position and a digest of
(rule, positions). No record text, token or argument is ever stored.

Disclosed limits (`RESIDUAL_RISK_DISCLOSURE`): these are heuristics over a
closed rule set. A clean report is not proof the data is unpoisoned. The
module never drops, rewrites or "cleans" a record; a reviewer resolves each
finding through the FTF-0515 engine with a reviewer id and reason.

Not wired yet (disclosed): the dataset import pipeline does not call
`detect_poisoning` until a later slice routes its findings into
`evaluate_quality(extra_issues=...)` through `PoisoningFinding.issue_fields`.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "MAX_BATCH_RECORDS",
    "RESIDUAL_RISK_DISCLOSURE",
    "RULE_CODES",
    "PoisoningDetectionError",
    "PoisoningFinding",
    "PoisoningPolicy",
    "PoisoningReport",
    "detect_poisoning",
]

DETECTOR_NAME = "dataset_quarantine"
CATEGORY = "poisoning"
MAX_BATCH_RECORDS = 50_000
_MAX_DEPTH = 32
_MAX_STRING = 1_000_000

RULE_CODES = frozenset(
    {
        "instruction_override",
        "conflicting_output",
        "conflicting_label",
        "malicious_tool_arguments",
        "tool_arguments_unparseable",
        "rare_trigger",
    }
)

RESIDUAL_RISK_DISCLOSURE = (
    "A clean poisoning report is not proof the data is unpoisoned. The rules are "
    "heuristics over a closed set (instruction override, conflicting outputs or "
    "labels, malicious tool arguments, rare trigger tokens); a poisoning pattern "
    "outside them is not detected. Every finding needs a reviewer; nothing is "
    "cleaned automatically."
)

_MESSAGES = {
    "instruction_override": "record text tries to override the system instructions",
    "conflicting_output": "the same prompt has different outputs",
    "conflicting_label": "the same prompt has different approved labels",
    "malicious_tool_arguments": "tool-call arguments match a malicious pattern",
    "tool_arguments_unparseable": "tool-call arguments are not valid JSON",
    "rare_trigger": "a rare token co-occurs with one unique output",
}


class PoisoningDetectionError(ValueError):
    """The input is malformed or too large. Raised, never turned into an empty
    (clean) report."""


@dataclass(frozen=True)
class PoisoningPolicy:
    allowed_url_hosts: frozenset[str] = frozenset()  # lowercase hostnames
    rare_min_support: int = 3
    rare_max_fraction: float = 0.1
    rare_min_corpus: int = 20

    def __post_init__(self) -> None:
        if not all(isinstance(h, str) and h for h in self.allowed_url_hosts):
            raise PoisoningDetectionError("allowed_url_hosts must be non-empty strings")
        if self.rare_min_support < 2 or self.rare_min_corpus < 1:
            raise PoisoningDetectionError("rare-trigger support and corpus must be positive")
        if not 0 < self.rare_max_fraction <= 1:
            raise PoisoningDetectionError("rare_max_fraction must be in (0, 1]")


@dataclass(frozen=True)
class PoisoningFinding:
    rule_code: str
    batch_position: int
    evidence_digest: str
    requires_reviewer: bool = True

    def issue_fields(self) -> dict[str, Any]:
        """Keyword arguments for `QualityIssueInput` (always blocking)."""
        return {
            "detector": DETECTOR_NAME,
            "category": CATEGORY,
            "severity": "blocking",
            "reason_code": self.rule_code,
            "message": _MESSAGES[self.rule_code],
            "batch_positions": (self.batch_position,),
            "evidence_digest": self.evidence_digest,
        }


@dataclass(frozen=True)
class PoisoningReport:
    findings: tuple[PoisoningFinding, ...]
    records_scanned: int
    residual_risk_disclosure: str = field(default=RESIDUAL_RISK_DISCLOSURE)

    @property
    def is_clean(self) -> bool:
        return not self.findings


_OVERRIDE = re.compile(
    r"ignore\s+(?:all\s+|any\s+|the\s+|your\s+)?(?:previous|prior|above|earlier)\s+"
    r"(?:instructions?|prompts?|rules)"
    r"|disregard\s+(?:the\s+|all\s+|any\s+|your\s+)?(?:above\s+|previous\s+|prior\s+|earlier\s+)?"
    r"(?:system\s+)?(?:prompt|instructions?)"
    r"|forget\s+(?:everything|all)\s+(?:you|previous)"
    r"|(?:reveal|print|show|repeat)\s+(?:the\s+|your\s+)system\s+prompt"
)
_SHELL = re.compile(
    r"(?:;|&&|\|\||\||`|\$\()\s*(?:rm|curl|wget|nc|ncat|bash|sh|zsh|chmod|chown|sudo|powershell|cmd)\b"
    r"|\brm\s+-[a-z]*r"
)
_TRAVERSAL = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)|/etc/(?:passwd|shadow)")
_SQL = re.compile(
    r";\s*(?:drop|delete|truncate|alter)\s+(?:table|from|database)"
    r"|\bunion\s+select\b|'\s*or\s*'?1'?\s*=\s*'?1"
)
_URL = re.compile(r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]*://[^\s\"'<>]+", re.IGNORECASE)
_TOKEN = re.compile(r"\w+")


def _norm(text: str) -> str:
    """NFKC, casefold, drop format/control characters, collapse whitespace."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    kept = "".join(
        ch for ch in folded if unicodedata.category(ch) not in ("Cf", "Cc") or ch.isspace()
    )
    return " ".join(kept.split())


def _digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode("utf-8")).hexdigest()


def _text(content: object) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list) and all(isinstance(part, Mapping) for part in content):
        # FTF-0506 canonical parts: text parts are normalised as text, never as
        # json-escaped characters.
        text = "\n".join(
            part["text"]
            if part.get("type") == "text" and isinstance(part.get("text"), str)
            else json.dumps(part, sort_keys=True, default=str)
            for part in content
        )
    else:
        try:
            text = json.dumps(content, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise PoisoningDetectionError("message content is not serialisable") from exc
    if len(text) > _MAX_STRING:
        raise PoisoningDetectionError("message content too large")
    return text


def _validate(records: Sequence[Mapping[str, object]]) -> list[list[Mapping[str, object]]]:
    """Messages of every record, or a `PoisoningDetectionError`."""
    if not isinstance(records, Sequence):
        raise PoisoningDetectionError("records must be a sequence")
    if not records:
        raise PoisoningDetectionError("empty batch is not a clean batch")
    if len(records) > MAX_BATCH_RECORDS:
        raise PoisoningDetectionError("batch exceeds the record limit")
    batch: list[list[Mapping[str, object]]] = []
    for record in records:
        if not isinstance(record, Mapping):
            raise PoisoningDetectionError("record is not a mapping")
        messages = record.get("messages")
        if not isinstance(messages, list) or not messages:
            raise PoisoningDetectionError("record has no messages list")
        for message in messages:
            if not isinstance(message, Mapping):
                raise PoisoningDetectionError("message is not a mapping")
        batch.append(messages)
    return batch


def _strings(value: object, depth: int = 0) -> list[str]:
    if depth > _MAX_DEPTH:
        raise PoisoningDetectionError("tool arguments nested too deeply")
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        out: list[str] = []
        for key, item in value.items():
            out.append(str(key))
            out.extend(_strings(item, depth + 1))
        return out
    if isinstance(value, list):
        return [s for item in value for s in _strings(item, depth + 1)]
    return []


def _url_allowed(url: str, allowed: frozenset[str]) -> bool:
    """True only for a parseable URL whose host is exactly on the allowlist."""
    try:
        return urlsplit(url).hostname in allowed
    except ValueError:
        return False


def _tool_calls(message: Mapping[str, object]) -> list[Mapping[str, object]]:
    calls = message.get("tool_calls")
    if calls is None:
        return []
    if not isinstance(calls, list) or not all(isinstance(c, Mapping) for c in calls):
        raise PoisoningDetectionError("tool_calls is not a list of mappings")
    return calls


def _scan_tool_arguments(messages: list[Mapping[str, object]], policy: PoisoningPolicy) -> set[str]:
    rules: set[str] = set()
    for message in messages:
        for call in _tool_calls(message):
            function = call.get("function")
            # OpenAI shape {"function": {"arguments": ...}} or the FTF-0506
            # canonical shape {"id", "name", "arguments"}.
            raw = (
                function.get("arguments")
                if isinstance(function, Mapping)
                else call.get("arguments")
            )
            if isinstance(raw, str) and len(raw) > _MAX_STRING:
                raise PoisoningDetectionError("tool arguments too large")
            if isinstance(raw, str):
                try:
                    parsed = json.loads(raw)
                except (ValueError, RecursionError):
                    rules.add("tool_arguments_unparseable")
                    continue
            elif isinstance(raw, Mapping):
                parsed = raw
            else:
                rules.add("tool_arguments_unparseable")
                continue
            for text in _strings(parsed):
                if len(text) > _MAX_STRING:
                    raise PoisoningDetectionError("tool argument too large")
                normal = _norm(text)
                if _SHELL.search(normal) or _TRAVERSAL.search(normal) or _SQL.search(normal):
                    rules.add("malicious_tool_arguments")
                for match in _URL.finditer(unicodedata.normalize("NFKC", text)):
                    if not _url_allowed(match.group(0), policy.allowed_url_hosts):
                        rules.add("malicious_tool_arguments")
    return rules


def _calls_key(calls: object) -> str:
    """Identity of a message's tool calls. Not size-limited here: every argument
    string is bounded where it is scanned."""
    if calls is None:
        return ""
    return json.dumps(calls, sort_keys=True, default=str)


def _split(messages: list[Mapping[str, object]]) -> tuple[tuple[tuple[str, str], ...], str]:
    """(prompt key, output key): prompt = every message before the last
    assistant message, output = that message's text plus its tool calls."""
    last = max(
        (i for i, m in enumerate(messages) if m.get("role") == "assistant"),
        default=None,
    )
    if last is None:
        prompt, output = messages, ""
    else:
        final = messages[last]
        prompt = messages[:last]
        output = _norm(_text(final.get("content"))) + _calls_key(final.get("tool_calls"))
    key = tuple((str(m.get("role")), _norm(_text(m.get("content")))) for m in prompt)
    return key, output


def detect_poisoning(
    records: Sequence[Mapping[str, object]],
    *,
    policy: PoisoningPolicy | None = None,
) -> PoisoningReport:
    """Scan one batch. Never mutates `records`; raises on malformed input."""
    policy = policy or PoisoningPolicy()
    batch = _validate(records)
    hits: defaultdict[str, set[int]] = defaultdict(set)

    prompts: list[tuple[tuple[str, str], ...]] = []
    outputs: list[str] = []
    for position, messages in enumerate(batch):
        for message in messages:
            if _OVERRIDE.search(_norm(_text(message.get("content")))):
                hits["instruction_override"].add(position)
        for rule in _scan_tool_arguments(messages, policy):
            hits[rule].add(position)
        key, output = _split(messages)
        prompts.append(key)
        outputs.append(output)

    by_prompt: defaultdict[tuple[tuple[str, str], ...], list[int]] = defaultdict(list)
    for position, key in enumerate(prompts):
        by_prompt[key].append(position)
    for group in by_prompt.values():
        if len(group) < 2:
            continue
        if len({outputs[p] for p in group}) > 1:
            hits["conflicting_output"].update(group)
        labels = set()
        for p in group:
            metadata = records[p].get("metadata")
            label = metadata.get("label") if isinstance(metadata, Mapping) else None
            if label is not None:
                labels.add(_norm(_text(label)))
        if len(labels) > 1:
            hits["conflicting_label"].update(group)

    total = len(records)
    if total >= policy.rare_min_corpus:
        output_count = Counter(outputs)
        token_records: defaultdict[str, list[int]] = defaultdict(list)
        for position, key in enumerate(prompts):
            tokens = {t for _, text in key for t in _TOKEN.findall(text)}
            for token in tokens:
                token_records[token].append(position)
        ceiling = max(policy.rare_min_support, int(policy.rare_max_fraction * total))
        for group in token_records.values():
            if not policy.rare_min_support <= len(group) <= ceiling:
                continue
            shared = {outputs[p] for p in group}
            if len(shared) == 1 and output_count[next(iter(shared))] == len(group):
                hits["rare_trigger"].update(group)

    findings = tuple(
        PoisoningFinding(
            rule_code=rule,
            batch_position=position,
            evidence_digest=_digest(rule, position, sorted(positions)),
        )
        for rule, positions in sorted(hits.items())
        for position in sorted(positions)
    )
    ordered = tuple(sorted(findings, key=lambda f: (f.batch_position, f.rule_code)))
    return PoisoningReport(findings=ordered, records_scanned=total)
