"""FTF-R006-P3 -- the pure half of the approved immutable export (Section 8-10, 67, 77.5-77.6,
78.4, 80.1-80.4).

No I/O here. `apps/api/app/reviews/review_export_store.py` reads Argilla (through
`review_mapping.ArgillaReviewApi`), the Factory's own rows and the verified source bytes, and
writes the new dataset version through the existing upload store; this module decides, from what
was read, which records are approved, what one exported line is, and the digest of exactly what
the export read.

- **Approval rule** (`is_approved`): a record is exported when at least one ELIGIBLE reviewer
  accepted it and no eligible reviewer rejected it. A response is eligible only if its reviewer
  identity is still active and still an active member of the queue's scope when the export is
  created. A revoked reviewer's accept therefore never counts for an export created after the
  revocation, unless a non-revoked reviewer accepted the same record; an export created before
  the revocation keeps it (that export is immutable).
- **Exported line** (`export_line`): one JSON object per record in the FTF-0506 canonical
  conversation form -- `messages` exactly as the canonical normalizer produced them, the
  canonical `metadata` values flattened to top-level `meta_<name>` keys, the record's group id as
  `group_key` (so a later group-aware split keeps the group together), and a `review` object with
  the record's provenance (Factory record id and hash, and every approving response: identity id,
  Argilla user id, Argilla response id, response sha256). `EXPORT_MAPPING_DOCUMENT` is the
  FTF-0502 JSONL mapping that re-imports these lines; re-importing gives back the same
  normalized sha256 for every record (proved by the task and integration tests). Lines are
  canonical JSON (sorted keys, no whitespace, UTF-8), so equal input gives equal bytes.
- **Read digest** (`read_sha256`): canonical JSON over the queue identity, the queue snapshot,
  every item read (its Factory record id and hash, Argilla record id, item status) and every
  response read from Argilla (id, user, submitted flag, decision, rationale hash), sorted, plus
  the approved set. Two exports that read the same thing have the same digest; any difference in
  what Argilla held gives a different one.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

__all__ = [
    "EXPORT_CONTENT_TYPE",
    "EXPORT_MAPPING_DOCUMENT",
    "EXPORT_PURPOSES",
    "EXPORT_SCHEMA_VERSION",
    "METADATA_NAMES",
    "Approval",
    "ReadItem",
    "ReadResponse",
    "canonical_sha256",
    "export_line",
    "is_approved",
    "read_sha256",
]

EXPORT_SCHEMA_VERSION = "r006.p3.1"
EXPORT_CONTENT_TYPE = "application/jsonl"
# An export creates training-side or development data only; the sealed purposes
# (`held_out_evaluation`, `baseline_only`) are never a target.
EXPORT_PURPOSES: tuple[str, ...] = ("training", "validation", "candidate_development")
# The canonical metadata names FTF-0502's mapping may carry (`import_common._METADATA_KEYS`).
METADATA_NAMES: tuple[str, ...] = (
    "consent",
    "event_timestamp",
    "language",
    "quality_label",
    "source_record_id",
    "task_category",
)
_ROLES = ("system", "user", "assistant", "tool")
EXPORT_MAPPING_DOCUMENT: Mapping[str, object] = {
    "shape": "messages",
    "messages_pointer": "/messages",
    "role_key": "role",
    "content_key": "content",
    "tool_calls_key": "tool_calls",
    "tool_call_id_key": "tool_call_id",
    "name_key": "name",
    "role_map": {role: role for role in _ROLES},
    "on_unmapped_message_keys": "reject",
    "group_key": {"key": "group_key"},
    "metadata": {name: {"key": f"meta_{name}"} for name in METADATA_NAMES},
}


def canonical_sha256(body: object) -> str:
    raw = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Approval:
    """One approving response, as the export records it."""

    identity_id: str
    argilla_user_id: str
    argilla_response_id: str
    response_sha256: str


@dataclass(frozen=True)
class ReadResponse:
    """One response as read from Argilla. `rationale_sha256` keeps free text out of the digest
    body while still binding it."""

    id: str
    user_id: str
    submitted: bool
    decision: str | None
    rationale_sha256: str


@dataclass(frozen=True)
class ReadItem:
    record_id: str
    record_sha256: str
    argilla_record_id: str | None
    status: str
    responses: tuple[ReadResponse, ...]


def is_approved(decisions: Iterable[tuple[str, bool]]) -> bool:
    """`decisions` holds (decision, eligible) for every recorded response of one record. Approved
    iff at least one eligible `accept` and no eligible `reject`; ineligible responses (revoked or
    removed reviewers) count for nothing either way."""
    eligible = [decision for decision, ok in decisions if ok]
    return "accept" in eligible and "reject" not in eligible


def export_line(
    *,
    content: Mapping[str, object],
    group_id: str,
    record_id: str,
    record_sha256: str,
    approvals: Sequence[Approval],
) -> bytes:
    """One canonical JSONL line (with its trailing newline). `content` is the FTF-0506 candidate
    content (`messages`, `metadata`); a metadata name outside `METADATA_NAMES` or a non-text value
    is refused rather than silently dropped."""
    messages = content.get("messages")
    metadata = content.get("metadata", {})
    if not isinstance(messages, list) or not messages or not isinstance(metadata, Mapping):
        raise ValueError("content must carry a non-empty messages list and a metadata object")
    if not approvals:
        raise ValueError("an exported record needs at least one approval")
    document: dict[str, object] = {"messages": messages, "group_key": group_id}
    for name, value in metadata.items():
        if name not in METADATA_NAMES or type(value) is not str:
            raise ValueError("unexpected canonical metadata")
        document[f"meta_{name}"] = value
    document["review"] = {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "record_id": record_id,
        "record_sha256": record_sha256,
        "approvals": [
            {
                "identity_id": a.identity_id,
                "argilla_user_id": a.argilla_user_id,
                "argilla_response_id": a.argilla_response_id,
                "response_sha256": a.response_sha256,
            }
            for a in sorted(approvals, key=lambda a: a.argilla_response_id)
        ],
    }
    raw = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return raw.encode("utf-8") + b"\n"


def read_sha256(
    *,
    queue_id: str,
    queue_snapshot_sha256: str,
    argilla_dataset_id: str,
    items: Iterable[ReadItem],
    approved: Iterable[str],
) -> str:
    """The digest of exactly what one export read (see the module docstring)."""
    body = {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "queue_id": queue_id,
        "queue_snapshot_sha256": queue_snapshot_sha256,
        "argilla_dataset_id": argilla_dataset_id,
        "items": sorted(
            [
                [
                    item.record_id,
                    item.record_sha256,
                    item.argilla_record_id,
                    item.status,
                    sorted(
                        [
                            r.id,
                            r.user_id,
                            r.submitted,
                            r.decision,
                            r.rationale_sha256,
                        ]
                        for r in item.responses
                    ),
                ]
                for item in items
            ]
        ),
        "approved": sorted(approved),
    }
    return canonical_sha256(body)
