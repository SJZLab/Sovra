#!/usr/bin/env python3
"""FTF-0706 -- Base artifact loading (no-network task tests).

Builds a small real base artifact in the test -- a real `tokenizers` WordLevel tokenizer
(`tokenizer.json`), a real `config.json` / `tokenizer_config.json` and a real safetensors file
(header + float32 buffer) -- so every digest, the strict parsers and the tokenizer load are real.
The object store here is an in-memory versioned bucket answering the exact signed GET-object and
ListObjectsV2 URLs the worker builds, passed as `fetch` (the `guarded_fetch` signature); the same
loader runs against the live SeaweedFS container in
tests/integration/test_ftf_0706_base_artifact_loading_s3.py.

Acceptance: "Load exact approved base/tokenizer revision inside safe worker and verify all digests."
Negative: "Unknown remote code and inconsistent/missing artifacts rejected before sensitive data
mount." Every negative case asserts the typed code and state, that `mount_datasets` was never called
and that the job directory is gone.

Run directly: uv run python3 tests/tasks/test_ftf_0706.py
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import struct
import sys
import tempfile
import uuid
import xml.sax.saxutils as saxutils
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from packages.security.outbound_guard import GuardedResponse, OutboundGuardError  # noqa: E402
from packages.security.url_policy import OutboundPolicyError  # noqa: E402
from tokenizers import Tokenizer, models, pre_tokenizers  # noqa: E402
from workers.training import base_artifact_loading as bal  # noqa: E402
from workers.training import training_config_schema as tcs  # noqa: E402
from workers.training.chat_template_validation import TrainingConversation  # noqa: E402
from workers.training.training_job_preparation import prepare_training_job  # noqa: E402

from app.artifacts.artifact_schema import TrainableArtifact  # noqa: E402
from app.artifacts.private_s3_artifact_resolver import PrivateS3ConnectionConfig  # noqa: E402
from app.services.storage_semantics_client import S3Credentials, S3Endpoint  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0706"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


# -- a small real base artifact ---------------------------------------------------------------

VOCAB = {"[UNK]": 0, "<s>": 1, "</s>": 2, "hello": 3, "world": 4}


def tokenizer_json(vocab: dict[str, int] | None = None) -> bytes:
    tok = Tokenizer(models.WordLevel(vocab=dict(vocab or VOCAB), unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    # BOS/EOS are control tokens (matched whole), as in a real tokenizer.json: the FTF-0707
    # preflight requires each assistant turn to end with one.
    tok.add_special_tokens([t for t in ("<s>", "</s>") if t in (vocab or VOCAB)])
    return tok.to_str().encode("utf-8")


def config_json(**over: Any) -> bytes:
    doc: dict[str, Any] = {
        "model_type": "llama",
        "architectures": ["LlamaForCausalLM"],
        "hidden_size": 4,
        "num_hidden_layers": 1,
        "vocab_size": 8,
        "torch_dtype": "float32",
    }
    doc.update(over)
    return json.dumps(doc).encode("utf-8")


CHAT_TEMPLATE = (
    "{% for m in messages %}{{ m['role'] }} : {{ m['content'] }}"
    "{% if m['role'] == 'assistant' %}{{ eos_token }}{% endif %}\n{% endfor %}"
    "{% if add_generation_prompt %}assistant : {% endif %}"
)

# One canonical (FTF-0506 form) training conversation the mounted split yields.
TRAINING_CONVERSATION = TrainingConversation(
    messages=(
        {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "world"}]},
    ),
    tool_schemas={},
)


def training_conversations(_mounted: object) -> list[TrainingConversation]:
    return [TRAINING_CONVERSATION]


def tokenizer_config_json(**over: Any) -> bytes:
    doc: dict[str, Any] = {
        "bos_token": "<s>",
        "eos_token": "</s>",
        "unk_token": "[UNK]",
        # Role-marked: FTF-0707's chat-template preflight runs on every prepared job.
        "chat_template": CHAT_TEMPLATE,
    }
    doc.update(over)
    return json.dumps(doc).encode("utf-8")


def safetensors_bytes(tensor: str = "model.embed_tokens.weight", rows: int = 8) -> bytes:
    data = struct.pack(f"<{rows * 4}f", *[i / 10 for i in range(rows * 4)])
    header = {tensor: {"dtype": "F32", "shape": [rows, 4], "data_offsets": [0, len(data)]}}
    raw = json.dumps(header).encode("utf-8")
    raw += b" " * (-len(raw) % 8)
    return struct.pack("<Q", len(raw)) + raw + data


def base_files() -> dict[str, bytes]:
    return {
        "config.json": config_json(),
        "tokenizer.json": tokenizer_json(),
        "tokenizer_config.json": tokenizer_config_json(),
        "model.safetensors": safetensors_bytes(),
    }


# -- in-memory versioned bucket answering the worker's signed URLs -----------------------------

BUCKET = "sovra-models"
TENANT = "org-7"
PREFIX = f"{TENANT}/models/tiny-llama/"
S3_NS = "http://s3.amazonaws.com/doc/2006-03-01/"


@dataclass
class Store:
    objects: dict[str, list[tuple[str, bytes]]] = field(default_factory=dict)
    page_size: int = 2
    requests: list[str] = field(default_factory=list)
    policies: list[Any] = field(default_factory=list)
    markers: set[tuple[str, str]] = field(default_factory=set)
    fail: Callable[[str], GuardedResponse | None] | None = None

    def put(self, key: str, body: bytes) -> str:
        version = f"v{len(self.objects.get(key, [])) + 1}-{uuid.uuid4().hex[:8]}"
        self.objects.setdefault(key, []).append((version, body))
        return version

    def fetch(self, url: str, policy: Any, **kwargs: Any) -> GuardedResponse:
        self.requests.append(url)
        self.policies.append(policy)
        if "authorization" not in {k.lower() for k in kwargs.get("headers", {})}:
            return GuardedResponse(status=403, headers={}, body=b"", final_url=url)
        if self.fail is not None:
            injected = self.fail(url)
            if injected is not None:
                return injected
        parts = urlsplit(url)
        query = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
        bucket, _, key = parts.path.lstrip("/").partition("/")
        if bucket != BUCKET:
            return GuardedResponse(status=404, headers={}, body=b"", final_url=url)
        if not key and "versions" in query:
            return self._list(url, query)
        for version, body in self.objects.get(key, []):
            if version == query.get("versionId"):
                return GuardedResponse(
                    status=200, headers={"ETag": '"x"'}, body=body, final_url=url
                )
        return GuardedResponse(status=404, headers={}, body=b"", final_url=url)

    def _list(self, url: str, query: dict[str, str]) -> GuardedResponse:
        """ListObjectVersions: every version, newest first per key, the last put IsLatest."""
        rows = [
            (k, v, i == len(vs) - 1)
            for k in sorted(self.objects)
            if k.startswith(query.get("prefix", ""))
            for vs in [self.objects[k]]
            for i, (v, _b) in reversed(list(enumerate(vs)))
        ]
        start = int(query.get("key-marker", "0"))
        page = rows[start : start + self.page_size]
        more = start + self.page_size < len(rows)
        body = f'<?xml version="1.0"?><ListVersionsResult xmlns="{S3_NS}">'
        for k, v, latest in page:
            tag = "DeleteMarker" if (k, v) in self.markers else "Version"
            body += (
                f"<{tag}><Key>{saxutils.escape(k)}</Key><VersionId>{v}</VersionId>"
                f"<IsLatest>{'true' if latest else 'false'}</IsLatest></{tag}>"
            )
        body += f"<IsTruncated>{'true' if more else 'false'}</IsTruncated>"
        if more:
            body += f"<NextKeyMarker>{start + self.page_size}</NextKeyMarker>"
            body += "<NextVersionIdMarker>m</NextVersionIdMarker>"
        body += "</ListVersionsResult>"
        return GuardedResponse(status=200, headers={}, body=body.encode(), final_url=url)

    def delete_marker(self, key: str) -> None:
        """A delete marker becomes the latest version: the key is no longer current."""
        version = f"dm-{uuid.uuid4().hex[:6]}"
        self.objects.setdefault(key, []).append((version, b""))
        self.markers.add((key, version))


CONNECTION = PrivateS3ConnectionConfig(
    endpoint=S3Endpoint(scheme="http", host="seaweedfs.internal", port=8333),
    credentials=S3Credentials(access_key="worker", secret_key="worker-secret"),
    expected_bucket=BUCKET,
    tenant_key_prefix=TENANT,
)


def manifest_for(store: Store, files: dict[str, bytes], **entry_over: Any) -> bytes:
    entries = []
    for name, body in sorted(files.items()):
        entry: dict[str, Any] = {
            "path": name,
            "version_id": store.put(PREFIX + name, body),
            "size_bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
        }
        entry.update(entry_over.get(name, {}))
        entries.append(entry)
    return json.dumps({"schema": bal.MANIFEST_SCHEMA, "files": entries}).encode("utf-8")


@dataclass
class Case:
    store: Store
    artifact: TrainableArtifact
    config: tcs.ResolvedTrainingConfig


def make_artifact(manifest_version: str, digest_hex: str | None, **over: Any) -> TrainableArtifact:
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "id": uuid.UUID("a1111111-1111-4111-8111-111111111111"),
        "organization_id": uuid.uuid4(),
        "display_name": "tiny-llama",
        "source_type": "private_s3",
        "source_uri": f"s3://{BUCKET}/{PREFIX}{bal.MANIFEST_NAME}",
        "model_family": "llama",
        "base_model_revision": manifest_version,
        "weights_digest": None if digest_hex is None else f"sha256:{digest_hex}",
        "license_id": "apache-2.0",
        "license_accepted_by": "user-1",
        "license_accepted_at": now,
        "trust_remote_code_allowed": False,
        "required_python_packages_json": [],
        "minimum_gpu_profile_json": {},
        "status": "ready",
    }
    fields.update(over)
    return TrainableArtifact(**fields)


def make_config(artifact_id: str, digest_hex: str, revision: str) -> tcs.ResolvedTrainingConfig:
    man = "b2222222-2222-4222-8222-222222222222"
    body: dict[str, Any] = {
        "schema_version": "training_config.v1",
        "mode": "advanced",
        "auto_rule_version": None,
        "method": "lora",
        "base": {
            "trainable_artifact_id": artifact_id,
            "model_catalog_entry_id": None,
            "catalog_version": None,
        },
        "tokenizer": {"source": "base_artifact", "revision": revision},
        "template": {"source": "base_artifact", "loss_policy": "assistant_only", "packing": False},
        "data": {
            "train": {"split_manifest_id": man, "role": "train"},
            "validation": {"split_manifest_id": man, "role": "validation"},
            "frozen_manifest_sha256": "a" * 64,
        },
        "precision": {"compute_dtype": "bf16", "quantization": "none"},
        "hyperparameters": {
            "learning_rate": "0.0002",
            "epochs": 3,
            "warmup_ratio": "0.03",
            "scheduler": "cosine",
            "optimizer": "adamw_torch",
            "weight_decay": "0.01",
            "max_grad_norm": "1",
            "max_seq_length": 2048,
            "micro_batch_size": 2,
            "gradient_accumulation_steps": 8,
            "gradient_checkpointing": True,
            "checkpoint_interval_steps": 100,
            "max_checkpoints": 3,
        },
        "adapter": {
            "lora_rank": 16,
            "lora_alpha": 32,
            "lora_dropout": "0.05",
            "target_modules": ["q_proj", "v_proj"],
        },
        "budget": {"max_cost": "10.5", "currency": "USD", "max_wall_clock_seconds": 3600},
    }
    facts = tcs.TrainingConfigFacts(
        artifact=tcs.ArtifactFacts(
            artifact_id=artifact_id,
            status="ready",
            capability="trainable_open_weight",
            weights_digest=digest_hex,
            base_revision=revision,
            license_accepted=True,
        ),
        split=tcs.SplitFacts(
            manifest_id=man,
            manifest_version=2,
            status="locked",
            frozen_sha256="a" * 64,
            hash_verified=True,
            quality_report_current=True,
            grants_current=True,
            train_count=100,
            validation_count=10,
            train_role_sha256="b" * 64,
            validation_role_sha256="c" * 64,
        ),
        security_profile="standard",
        catalog=None,
        budget=tcs.BudgetFacts(
            policy_id="44444444-4444-4444-8444-444444444444",
            row_version=3,
            currency="USD",
            scopes=("training",),
            total=Decimal("100"),
            reserved=Decimal("0"),
        ),
    )
    return tcs.resolve_training_config(tcs.parse_training_config_request(body), facts)


def build_case(
    files: dict[str, bytes] | None = None,
    *,
    extra_objects: dict[str, bytes] | None = None,
    entry_over: dict[str, dict[str, Any]] | None = None,
    artifact_over: dict[str, Any] | None = None,
    manifest_bytes: bytes | None = None,
) -> Case:
    store = Store()
    manifest = manifest_for(store, base_files() if files is None else files, **(entry_over or {}))
    if manifest_bytes is not None:
        manifest = manifest_bytes
    version = store.put(PREFIX + bal.MANIFEST_NAME, manifest)
    for key, body in (extra_objects or {}).items():
        store.put(key, body)
    digest = hashlib.sha256(manifest).hexdigest()
    artifact = make_artifact(version, digest, **(artifact_over or {}))
    config = make_config(str(artifact.id), digest, version)
    return Case(store=store, artifact=artifact, config=config)


@dataclass
class Outcome:
    prepared: Any = None
    error: bal.BaseArtifactLoadError | None = None
    mount_calls: list[dict[str, Any]] = field(default_factory=list)
    job_dir_exists_after: bool = False


def run(case: Case, *, root: Path | None = None, config: Any = None) -> Outcome:
    outcome = Outcome()
    workspace = root or Path(tempfile.mkdtemp(prefix="ftf0706-"))
    cfg = case.config if config is None else config

    def mount_datasets(data_dir: Path) -> str:
        base = data_dir.parent / "base"
        outcome.mount_calls.append(
            {
                "base_tokenizer_present": (base / "tokenizer.json").is_file(),
                "base_weights_present": (base / "model.safetensors").is_file(),
            }
        )
        data_dir.mkdir(mode=0o700)
        return "mounted"

    try:
        outcome.prepared = prepare_training_job(
            cfg,
            case.artifact,
            connection=CONNECTION,
            workspace_root=workspace,
            mount_datasets=mount_datasets,
            training_conversations=training_conversations,
            fetch=case.store.fetch,
        )
    except bal.BaseArtifactLoadError as exc:
        outcome.error = exc
    outcome.job_dir_exists_after = (workspace / cfg.config_sha256).exists()
    return outcome


def hex_of(artifact: TrainableArtifact) -> str:
    return str(artifact.weights_digest).removeprefix("sha256:")


def expect_refused(
    label: str, outcome: Outcome, code: str, state: str = "failed", reason: str | None = None
) -> None:
    err = outcome.error
    check(f"{label}: refused with {code}", err is not None and err.code == code)
    if reason is not None:
        check(f"{label}: reason {reason}", err is not None and err.reason == reason)
    check(f"{label}: state {state}", err is not None and err.state == state)
    check(
        f"{label}: code is a declared error code", err is not None and err.code in bal.ERROR_CODES
    )
    check(f"{label}: datasets never mounted", outcome.mount_calls == [])
    check(f"{label}: job directory removed", outcome.job_dir_exists_after is False)
    if err is not None:
        text = str(err)
        check(
            f"{label}: error text carries no bucket, prefix or path",
            BUCKET not in text and TENANT not in text and ".json" not in text,
        )
        check(f"{label}: error has no exception chain", err.__cause__ is None)


# -- suites ------------------------------------------------------------------------------------


def acceptance_suite() -> None:
    case = build_case()
    out = run(case)
    check("acceptance: loads without error", out.error is None and out.prepared is not None)
    if out.prepared is None:
        return
    loaded = out.prepared.base
    check(
        "acceptance: exact approved revision and digest",
        loaded.base_revision == case.artifact.base_model_revision
        and loaded.weights_digest == case.artifact.weights_digest,
    )
    check(
        "acceptance: tokenizer really loaded from the verified tokenizer.json",
        loaded.tokenizer.encode("hello world").ids == [3, 4],
    )
    check(
        "acceptance: every written file equals the approved digest",
        all(
            hashlib.sha256((loaded.directory / f.path).read_bytes()).hexdigest() == f.sha256
            for f in loaded.files
        )
        and sorted(p.name for p in loaded.directory.iterdir()) == sorted(base_files()),
    )
    check(
        "acceptance: base directory is private (0700)",
        (loaded.directory.stat().st_mode & 0o777) == 0o700,
    )
    check(
        "acceptance: safetensors header parsed from the verified bytes",
        [name for name, _ in loaded.weights] == ["model.safetensors"]
        and loaded.weights[0][1].tensors[0][1].shape == (8, 4),
    )
    check(
        "acceptance: model config and tokenizer config parsed",
        loaded.model_config.vocab_size == 8
        and dict(loaded.tokenizer_config.special_tokens)["eos_token"] == "</s>",
    )
    check(
        "order: datasets mounted exactly once, after the verified base files exist",
        out.mount_calls == [{"base_tokenizer_present": True, "base_weights_present": True}]
        and out.prepared.datasets == "mounted",
    )
    manifest_requests = [u for u in case.store.requests if bal.MANIFEST_NAME in u]
    check(
        "acceptance: the manifest was fetched at its exact approved versionId",
        manifest_requests != []
        and all(f"versionId={case.artifact.base_model_revision}" in u for u in manifest_requests),
    )
    # The pinned version is what loads: a newer current version of a file changes nothing.
    newer = build_case()
    newer.store.put(PREFIX + "tokenizer.json", tokenizer_json({"[UNK]": 0, "x": 1}))
    out2 = run(newer)
    check(
        "acceptance: a newer unapproved version of a file is not loaded",
        out2.error is None and out2.prepared.base.tokenizer.encode("hello").ids == [3],
    )
    # Pagination of the listing is followed (page size 2, five objects).
    check(
        "listing: continuation pages were requested",
        any("key-marker" in u for u in case.store.requests),
    )


def record_suite() -> None:
    expect_refused(
        "record not ready",
        run(build_case(artifact_over={"status": "registered"})),
        "artifact_not_approved",
    )
    expect_refused(
        "license not accepted",
        run(build_case(artifact_over={"license_accepted_at": None, "license_accepted_by": None})),
        "license_not_accepted",
    )
    expect_refused(
        "record digest unknown",
        run(build_case(artifact_over={"weights_digest": None})),
        "digest_unknown",
    )
    expect_refused(
        "remote code allowed on the record",
        run(build_case(artifact_over={"trust_remote_code_allowed": True})),
        "remote_code_not_allowed",
    )
    expect_refused(
        "unsupported source type",
        run(
            build_case(
                artifact_over={"source_type": "local_filesystem", "source_uri": "models/tiny"}
            )
        ),
        "unsupported_source_type",
    )
    expect_refused(
        "bucket outside the connection",
        run(
            build_case(
                artifact_over={"source_uri": f"s3://other-bucket/{PREFIX}{bal.MANIFEST_NAME}"}
            )
        ),
        "artifact_location_denied",
    )
    expect_refused(
        "other tenant prefix",
        run(
            build_case(
                artifact_over={"source_uri": f"s3://{BUCKET}/org-8/models/x/{bal.MANIFEST_NAME}"}
            )
        ),
        "artifact_location_denied",
    )
    expect_refused(
        "source_uri is not a manifest",
        run(build_case(artifact_over={"source_uri": f"s3://{BUCKET}/{PREFIX}model.safetensors"})),
        "artifact_location_denied",
    )

    case = build_case()
    other_digest = make_config(str(case.artifact.id), "f" * 64, case.artifact.base_model_revision)
    expect_refused("job digest differs", run(case, config=other_digest), "digest_mismatch")
    other_rev = make_config(str(case.artifact.id), hex_of(case.artifact), "another-revision")
    expect_refused("job revision differs", run(case, config=other_rev), "revision_not_approved")
    other_art = make_config(
        "c3333333-3333-4333-8333-333333333333",
        hex_of(case.artifact),
        case.artifact.base_model_revision,
    )
    expect_refused("job names another artifact", run(case, config=other_art), "artifact_mismatch")
    tampered = tcs.ResolvedTrainingConfig(doc=case.config.doc, config_sha256="0" * 64)
    expect_refused("config hash tampered", run(case, config=tampered), "config_integrity_failed")
    edited_doc = copy.deepcopy(tcs._thaw(case.config.doc))
    edited_doc["server"]["weights_digest"] = "e" * 64
    edited = tcs.ResolvedTrainingConfig(
        doc=tcs._freeze(edited_doc), config_sha256=case.config.config_sha256
    )
    expect_refused("config doc edited", run(case, config=edited), "config_integrity_failed")

    # One field edited and the hash recomputed: each job <-> record comparison stands on its own.
    for label, path, value, code in (
        (
            "doc tokenizer revision only",
            ("tokenizer", "revision"),
            "rev-x",
            "revision_not_approved",
        ),
        (
            "doc server base revision only",
            ("server", "base_revision"),
            "rev-x",
            "revision_not_approved",
        ),
        ("doc server digest only", ("server", "weights_digest"), "e" * 64, "digest_mismatch"),
        (
            "doc artifact id only",
            ("base", "trainable_artifact_id"),
            "c3333333-3333-4333-8333-333333333333",
            "artifact_mismatch",
        ),
    ):
        doc = copy.deepcopy(tcs._thaw(case.config.doc))
        doc[path[0]][path[1]] = value
        frozen = tcs._freeze(doc)
        rehashed = tcs.ResolvedTrainingConfig(
            doc=frozen, config_sha256=tcs.compute_config_sha256(frozen)
        )
        expect_refused(label, run(case, config=rehashed), code)

    # FTF-0306 re-verification: the record's digest no longer matches the pinned manifest.
    drift = build_case()
    drift.artifact.weights_digest = "sha256:" + "d" * 64
    drift_cfg = make_config(str(drift.artifact.id), "d" * 64, drift.artifact.base_model_revision)
    expect_refused(
        "manifest differs from record digest", run(drift, config=drift_cfg), "digest_mismatch"
    )

    expect_refused("manifest version absent", _missing_manifest_version(), "artifact_file_missing")


def _missing_manifest_version() -> Outcome:
    case = build_case()
    case.artifact.base_model_revision = "v9-missing"
    cfg = make_config(str(case.artifact.id), hex_of(case.artifact), "v9-missing")
    return run(case, config=cfg)


def remote_code_suite() -> None:
    files = base_files()
    files["config.json"] = config_json(auto_map={"AutoModel": "modeling_x.XModel"})
    expect_refused("config.json auto_map", run(build_case(files)), "remote_code_not_allowed")
    files = base_files()
    files["config.json"] = config_json(trust_remote_code=True)
    expect_refused(
        "config.json trust_remote_code", run(build_case(files)), "remote_code_not_allowed"
    )
    files = base_files()
    files["tokenizer_config.json"] = tokenizer_config_json(
        auto_map={"AutoTokenizer": ["tok.T", None]}
    )
    expect_refused("tokenizer_config auto_map", run(build_case(files)), "remote_code_not_allowed")
    files = base_files()
    files["modeling_x.py"] = b"import os\nos.system('id')\n"
    expect_refused("custom code file", run(build_case(files)), "artifact_file_unexpected")
    files = base_files()
    files["pytorch_model.bin"] = b"\x80\x04pickle"
    expect_refused("pickle weights", run(build_case(files)), "unsafe_weight_format")
    files = base_files()
    del files["model.safetensors"]
    files["model.pt"] = b"\x80\x04pickle"
    expect_refused("pickle-only weights", run(build_case(files)), "unsafe_weight_format")


def consistency_suite() -> None:
    files = base_files()
    del files["tokenizer.json"]
    files["tokenizer.model"] = b"sentencepiece"
    expect_refused("tokenizer.json absent", run(build_case(files)), "artifact_file_missing")
    files = base_files()
    del files["config.json"]
    expect_refused("config.json absent", run(build_case(files)), "artifact_file_missing")
    files = base_files()
    del files["model.safetensors"]
    expect_refused("no weights", run(build_case(files)), "artifact_file_missing")

    expect_refused(
        "extra object under the artifact prefix",
        run(build_case(extra_objects={PREFIX + "notes.txt": b"x"})),
        "artifact_file_unexpected",
    )
    deleted = build_case(extra_objects={PREFIX + "notes.txt": b"x"})
    deleted.store.delete_marker(PREFIX + "notes.txt")
    check(
        "listing: a key whose latest version is a delete marker is not a current object",
        run(deleted).error is None,
    )
    revived = build_case(extra_objects={PREFIX + "notes.txt": b"x"})
    revived.store.delete_marker(PREFIX + "notes.txt")
    revived.store.put(PREFIX + "notes.txt", b"y")
    expect_refused(
        "listing: a key re-created after a delete marker is current again",
        run(revived),
        "artifact_file_unexpected",
    )
    expect_refused(
        "manifest pins a version that does not exist",
        run(build_case(entry_over={"tokenizer.json": {"version_id": "v9-gone"}})),
        "artifact_file_missing",
    )
    body = base_files()["config.json"]
    altered = body.replace(b'"llama"', b'"LLAMA"')
    expect_refused(
        "file bytes differ from the manifest digest (same size)",
        run(
            build_case(entry_over={"config.json": {"sha256": hashlib.sha256(altered).hexdigest()}})
        ),
        "artifact_file_digest_mismatch",
    )
    expect_refused(
        "file size differs from the manifest",
        run(build_case(entry_over={"model.safetensors": {"size_bytes": 7}})),
        "artifact_file_size_mismatch",
    )

    files = base_files()
    files["tokenizer.json"] = tokenizer_json({**VOCAB, **{f"t{i}": 5 + i for i in range(10)}})
    expect_refused(
        "tokenizer larger than model vocab", run(build_case(files)), "tokenizer_model_inconsistent"
    )
    files = base_files()
    files["tokenizer_config.json"] = tokenizer_config_json(pad_token="<pad>")
    expect_refused(
        "special token missing from vocab", run(build_case(files)), "tokenizer_model_inconsistent"
    )
    files = base_files()
    files["tokenizer.json"] = b'{"not": "a tokenizer"}'
    expect_refused("unloadable tokenizer", run(build_case(files)), "tokenizer_invalid")

    files = base_files()
    files["model.safetensors"] = safetensors_bytes()[:-4]
    expect_refused("truncated safetensors", run(build_case(files)), "weights_header_invalid")
    files = base_files()
    files["config.json"] = config_json(vocab_size=0)
    expect_refused("invalid config.json", run(build_case(files)), "config_invalid")
    files = base_files()
    files["config.json"] = config_json(quantization_config={"load_in_4bit": True})
    expect_refused("unverified quantization", run(build_case(files)), "quantization_unverified")

    shards = {
        "config.json": config_json(),
        "tokenizer.json": tokenizer_json(),
        "tokenizer_config.json": tokenizer_config_json(),
        "model-00001-of-00002.safetensors": safetensors_bytes("a.weight"),
        "model-00002-of-00002.safetensors": safetensors_bytes("b.weight"),
    }
    good_index = {
        "weight_map": {
            "a.weight": "model-00001-of-00002.safetensors",
            "b.weight": "model-00002-of-00002.safetensors",
        }
    }
    files = dict(shards)
    files["model.safetensors.index.json"] = json.dumps(good_index).encode()
    out = run(build_case(files))
    check("sharded artifact with a consistent index loads", out.error is None)
    expect_refused(
        "two weight files without an index",
        run(build_case(dict(shards))),
        "weights_index_inconsistent",
        reason="several_weight_files_without_index",
    )
    files = base_files()
    files["model-00001-of-00001.safetensors"] = safetensors_bytes("x.weight")
    expect_refused(
        "a stray extra weight file next to model.safetensors",
        run(build_case(files)),
        "weights_index_inconsistent",
        reason="several_weight_files_without_index",
    )
    cased = dict(shards)
    cased["model-00002-of-00002.safetensors"] = safetensors_bytes("A.weight")
    cased["model.safetensors.index.json"] = json.dumps(
        {
            "weight_map": {
                "a.weight": "model-00001-of-00002.safetensors",
                "A.weight": "model-00002-of-00002.safetensors",
            }
        }
    ).encode()
    check(
        "tensor names are exact: a.weight and A.weight in two shards load",
        run(build_case(cased)).error is None,
    )
    dup = dict(shards)
    dup["model-00002-of-00002.safetensors"] = safetensors_bytes("a.weight")
    dup["model.safetensors.index.json"] = json.dumps(
        {"weight_map": {"a.weight": "model-00002-of-00002.safetensors"}}
    ).encode()
    expect_refused(
        "one tensor in two shards",
        run(build_case(dup)),
        "weights_index_inconsistent",
        reason="tensor_in_several_shards",
    )
    bad_index = {"weight_map": {"a.weight": "model-00002-of-00002.safetensors"}}
    files = dict(shards)
    files["model.safetensors.index.json"] = json.dumps(bad_index).encode()
    expect_refused(
        "index disagrees with shards", run(build_case(files)), "weights_index_inconsistent"
    )

    for label, manifest in (
        ("manifest not JSON", b"not json"),
        ("manifest duplicate keys", b'{"schema": "x", "schema": "y", "files": []}'),
        ("manifest wrong schema", json.dumps({"schema": "v0", "files": []}).encode()),
        (
            "manifest empty file list",
            json.dumps({"schema": bal.MANIFEST_SCHEMA, "files": []}).encode(),
        ),
        (
            "manifest bad entry",
            json.dumps(
                {"schema": bal.MANIFEST_SCHEMA, "files": [{"path": "config.json"}]}
            ).encode(),
        ),
    ):
        expect_refused(label, run(build_case(manifest_bytes=manifest)), "manifest_invalid")


def fail_closed_suite() -> None:
    def unreachable(url: str) -> GuardedResponse | None:
        raise OutboundGuardError("connection refused")

    case = build_case()
    case.store.fail = unreachable
    expect_refused("object store unreachable", run(case), "object_store_unavailable", "blocked")

    case = build_case()
    case.store.fail = lambda url: GuardedResponse(status=503, headers={}, body=b"", final_url=url)
    expect_refused("object store 503", run(case), "object_store_unavailable", "blocked")

    case = build_case()
    case.store.fail = lambda url: (
        GuardedResponse(status=500, headers={}, body=b"", final_url=url)
        if "versions=" in url
        else None
    )
    expect_refused("listing 500", run(case), "object_store_unavailable", "blocked")

    case = build_case()
    case.store.fail = lambda url: (
        GuardedResponse(status=200, headers={}, body=b"<oops", final_url=url)
        if "versions=" in url
        else None
    )
    expect_refused("listing unreadable", run(case), "object_store_unavailable", "blocked")

    case = build_case()
    case.store.fail = lambda url: (
        GuardedResponse(status=403, headers={}, body=b"", final_url=url)
        if "model.safetensors" in url
        else None
    )
    expect_refused("file fetch refused", run(case), "object_store_unavailable", "blocked")


def workspace_suite() -> None:
    case = build_case()
    root = Path(tempfile.mkdtemp(prefix="ftf0706-"))
    (root / case.config.config_sha256).mkdir()
    out = run(case, root=root)
    check(
        "workspace: an existing job directory is refused, not merged",
        out.error is not None
        and out.error.code == "workspace_unavailable"
        and out.mount_calls == [],
    )

    case = build_case()
    root = Path(tempfile.mkdtemp(prefix="ftf0706-"))

    def failing_mount(data_dir: Path) -> None:
        raise RuntimeError("mount failed")

    raised = False
    try:
        prepare_training_job(
            case.config,
            case.artifact,
            connection=CONNECTION,
            workspace_root=root,
            mount_datasets=failing_mount,
            training_conversations=training_conversations,
            fetch=case.store.fetch,
        )
    except RuntimeError:
        raised = True
    check(
        "workspace: a mount failure propagates and removes the job directory",
        raised and not (root / case.config.config_sha256).exists(),
    )


def rehash(config: tcs.ResolvedTrainingConfig, edit: Callable[[dict[str, Any]], None]) -> Any:
    doc = copy.deepcopy(tcs._thaw(config.doc))
    edit(doc)
    frozen = tcs._freeze(doc)
    return tcs.ResolvedTrainingConfig(doc=frozen, config_sha256=tcs.compute_config_sha256(frozen))


def manifest_case(
    edit: Callable[[list[dict[str, Any]]], Any] = lambda entries: None, *, pad_to: int = 0
) -> Case:
    """A case whose real, uploaded manifest entries are edited by `edit` before publishing."""
    store = Store()
    entries = json.loads(manifest_for(store, base_files()))["files"]
    edit(entries)
    manifest = json.dumps({"schema": bal.MANIFEST_SCHEMA, "files": entries}).encode()
    manifest += b" " * max(0, pad_to - len(manifest))
    version = store.put(PREFIX + bal.MANIFEST_NAME, manifest)
    digest = hashlib.sha256(manifest).hexdigest()
    artifact = make_artifact(version, digest)
    return Case(
        store=store, artifact=artifact, config=make_config(str(artifact.id), digest, version)
    )


def hardening_suite() -> None:
    # Job <-> record comparisons are exact: no case folding or trimming anywhere.
    case = build_case()
    rev = case.artifact.base_model_revision
    upper_id = rehash(
        case.config,
        lambda d: d["base"].__setitem__("trainable_artifact_id", str(case.artifact.id).upper()),
    )
    expect_refused(
        "artifact id differs only in case", run(case, config=upper_id), "artifact_mismatch"
    )
    up_job = rehash(case.config, lambda d: d["server"].__setitem__("base_revision", rev.upper()))
    expect_refused(
        "job revision differs only in case", run(case, config=up_job), "revision_not_approved"
    )
    up_tok = rehash(case.config, lambda d: d["tokenizer"].__setitem__("revision", rev.upper()))
    expect_refused(
        "tokenizer revision differs only in case", run(case, config=up_tok), "revision_not_approved"
    )
    rec_upper = build_case()
    real = rec_upper.artifact.base_model_revision
    rec_upper.artifact.base_model_revision = real.upper()
    tok_matches_record = rehash(
        rec_upper.config, lambda d: d["tokenizer"].__setitem__("revision", real.upper())
    )
    expect_refused(
        "record revision differs only in case",
        run(rec_upper, config=tok_matches_record),
        "revision_not_approved",
    )
    rec_upper2 = build_case()
    real2 = rec_upper2.artifact.base_model_revision
    rec_upper2.artifact.base_model_revision = real2.upper()
    job_matches_record = rehash(
        rec_upper2.config, lambda d: d["server"].__setitem__("base_revision", real2.upper())
    )
    expect_refused(
        "record revision differs only in case from the tokenizer revision",
        run(rec_upper2, config=job_matches_record),
        "revision_not_approved",
    )
    upper_status = build_case()
    upper_status.artifact.status = "READY"
    expect_refused("status READY is not ready", run(upper_status), "artifact_not_approved")
    upper_source = build_case()
    upper_source.artifact.source_type = "PRIVATE_S3"
    expect_refused("source type PRIVATE_S3", run(upper_source), "unsupported_source_type")
    bad_hex = build_case()
    bad_hex.artifact.weights_digest = "sha256:" + "A" * 64
    expect_refused(
        "record digest not lowercase hex",
        run(bad_hex),
        "digest_unknown",
        reason="record_digest_malformed",
    )
    unreadable = rehash(case.config, lambda d: d.pop("server"))
    expect_refused(
        "config doc missing server",
        run(case, config=unreadable),
        "config_integrity_failed",
        reason="config_unreadable",
    )
    upper_name = build_case(
        artifact_over={"source_uri": f"s3://{BUCKET}/{PREFIX}{bal.MANIFEST_NAME.upper()}"}
    )
    expect_refused("manifest name differs in case", run(upper_name), "artifact_location_denied")

    # The job id must be a sha256: never a path that escapes the workspace root.
    root = Path(tempfile.mkdtemp(prefix="ftf0706-"))
    evil = tcs.ResolvedTrainingConfig(doc=case.config.doc, config_sha256="../escape")
    try:
        prepare_training_job(
            evil,
            case.artifact,
            connection=CONNECTION,
            workspace_root=root / "w",
            mount_datasets=lambda d: None,
            training_conversations=training_conversations,
            fetch=case.store.fetch,
        )
        err: Any = None
    except bal.BaseArtifactLoadError as exc:
        err = exc
    check(
        "job id: a non-sha256 config hash is refused before any directory exists",
        err is not None
        and err.reason == "config_sha256_malformed"
        and not (root / "escape").exists(),
    )

    # The default transport policy is the FTF-0303 private S3 policy.
    case = build_case()
    run(case)
    check(
        "policy: default FTF-0303 policy is used when none is given",
        case.store.policies != []
        and all(
            p.name == bal.default_private_s3_resolver_policy().name for p in case.store.policies
        ),
    )
    out = run(build_case())
    check(
        "loaded: artifact id is the record's",
        out.prepared.base.artifact_id == "a1111111-1111-4111-8111-111111111111",
    )

    # Listing failures are blocked; listing limits are enforced with their own reasons.
    def listing(response: Callable[[str], GuardedResponse | None]) -> Case:
        c = build_case()
        c.store.fail = lambda url: response(url) if "versions=" in url else None
        return c

    def unreachable_listing(url: str) -> GuardedResponse | None:
        raise OutboundGuardError("refused")

    expect_refused(
        "listing unreachable",
        run(listing(unreachable_listing)),
        "object_store_unavailable",
        "blocked",
        "listing_unreachable",
    )
    expect_refused(
        "listing 403",
        run(listing(lambda u: GuardedResponse(status=403, headers={}, body=b"", final_url=u))),
        "object_store_unavailable",
        "blocked",
        "listing_refused",
    )
    no_key = (
        f'<ListVersionsResult xmlns="{S3_NS}"><Version></Version>'
        "<IsTruncated>false</IsTruncated></ListVersionsResult>"
    )
    expect_refused(
        "listing entry without a key",
        run(
            listing(
                lambda u: GuardedResponse(status=200, headers={}, body=no_key.encode(), final_url=u)
            )
        ),
        "object_store_unavailable",
        "blocked",
        "listing_unreadable",
    )
    no_ns = "<ListVersionsResult><IsTruncated>false</IsTruncated></ListVersionsResult>"
    expect_refused(
        "listing without the S3 namespace (unknown shape)",
        run(
            listing(
                lambda u: GuardedResponse(status=200, headers={}, body=no_ns.encode(), final_url=u)
            )
        ),
        "object_store_unavailable",
        "blocked",
        "listing_unreadable",
    )
    no_token = (
        f'<ListVersionsResult xmlns="{S3_NS}"><IsTruncated>true</IsTruncated></ListVersionsResult>'
    )
    expect_refused(
        "truncated listing without a continuation token",
        run(
            listing(
                lambda u: GuardedResponse(
                    status=200, headers={}, body=no_token.encode(), final_url=u
                )
            )
        ),
        "object_store_unavailable",
        "blocked",
        "listing_unreadable",
    )
    empty = (
        f'<ListVersionsResult xmlns="{S3_NS}"><IsTruncated>false</IsTruncated></ListVersionsResult>'
    )
    evil_case = build_case(extra_objects={PREFIX + "evil.py": b"import os"})

    def empty_listing(u: str) -> GuardedResponse | None:
        return (
            GuardedResponse(status=200, headers={}, body=empty.encode(), final_url=u)
            if "versions=" in u
            else None
        )

    evil_case.store.fail = empty_listing
    expect_refused(
        "a listing with no entries proves nothing",
        run(evil_case),
        "artifact_file_missing",
        reason="approved_object_not_current_before_fetch",
    )

    def fixed_listing(xml: str) -> Callable[[str], GuardedResponse | None]:
        def respond(u: str) -> GuardedResponse | None:
            return GuardedResponse(status=200, headers={}, body=xml.encode(), final_url=u)

        return respond

    for label, version_xml, truncated in (
        ("entry without IsLatest", "<Version><Key>{k}</Key></Version>", "false"),
        ("IsLatest TRUE", "<Version><Key>{k}</Key><IsLatest>TRUE</IsLatest></Version>", "false"),
        ("IsLatest empty", "<Version><Key>{k}</Key><IsLatest></IsLatest></Version>", "false"),
        ("no IsTruncated", "<Version><Key>{k}</Key><IsLatest>true</IsLatest></Version>", None),
        ("IsTruncated True", "<Version><Key>{k}</Key><IsLatest>true</IsLatest></Version>", "True"),
        ("marker without IsLatest", "<DeleteMarker><Key>{k}</Key></DeleteMarker>", "false"),
        ("marker without Key", "<DeleteMarker><IsLatest>true</IsLatest></DeleteMarker>", "false"),
    ):
        listing_xml = f'<ListVersionsResult xmlns="{S3_NS}">' + version_xml.format(k=PREFIX + "x")
        if truncated is not None:
            listing_xml += f"<IsTruncated>{truncated}</IsTruncated>"
        listing_xml += "</ListVersionsResult>"
        expect_refused(
            f"listing {label}",
            run(listing(fixed_listing(listing_xml))),
            "object_store_unavailable",
            "blocked",
            "listing_unreadable",
        )

    def rewritten_listing(c: Case, edit: Callable[[str], str]) -> Case:
        """The store's real listing for this case, edited (all other requests pass through)."""

        def respond(u: str) -> GuardedResponse | None:
            if "versions=" not in u:
                return None
            parts = urlsplit(u)
            q = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
            real = c.store._list(u, q).body.decode()
            return GuardedResponse(status=200, headers={}, body=edit(real).encode(), final_url=u)

        c.store.fail = respond
        c.store.page_size = 1000
        return c

    expect_refused(
        "a complete listing under the wrong root element",
        run(
            rewritten_listing(
                build_case(), lambda x: x.replace("ListVersionsResult", "ListBucketResult")
            )
        ),
        "object_store_unavailable",
        "blocked",
        "listing_unreadable",
    )
    expect_refused(
        "a complete listing plus one keyless version",
        run(
            rewritten_listing(
                build_case(),
                lambda x: x.replace(
                    "<IsTruncated>", "<Version><IsLatest>true</IsLatest></Version><IsTruncated>", 1
                ),
            )
        ),
        "object_store_unavailable",
        "blocked",
        "listing_unreadable",
    )
    check(
        "an unedited real listing passed through the same hook loads",
        run(rewritten_listing(build_case(), lambda x: x)).error is None,
    )

    for label, key in (
        ("a delete marker on model.safetensors", "model.safetensors"),
        ("a delete marker on the manifest", bal.MANIFEST_NAME),
    ):
        c = build_case()
        c.store.delete_marker(PREFIX + key)
        expect_refused(
            label,
            run(c),
            "artifact_file_missing",
            reason="approved_object_not_current_before_fetch",
        )

    # An object added while the files are being fetched is seen by the second listing.
    racing = build_case()

    def add_during_fetch(u: str) -> GuardedResponse | None:
        if "model.safetensors" in u and PREFIX + "late.py" not in racing.store.objects:
            racing.store.put(PREFIX + "late.py", b"import os")
        return None

    racing.store.fail = add_during_fetch
    expect_refused(
        "an object added between listing and fetch",
        run(racing),
        "artifact_file_unexpected",
        reason="store_holds_unlisted_object_after_fetch",
    )

    # The private write never overwrites an existing file or follows a symlink.
    target_dir = Path(tempfile.mkdtemp(prefix="ftf0706-"))
    (target_dir / "config.json").write_bytes(b"original")
    try:
        bal._write_private(target_dir, {"config.json": b"replaced"})
        overwrote = True
    except OSError:
        overwrote = False
    check(
        "write: an existing file is refused (O_EXCL), its bytes untouched",
        not overwrote and (target_dir / "config.json").read_bytes() == b"original",
    )
    link_dir = Path(tempfile.mkdtemp(prefix="ftf0706-"))
    outside = Path(tempfile.mkdtemp(prefix="ftf0706-")) / "outside.json"
    (link_dir / "config.json").symlink_to(outside)
    try:
        bal._write_private(link_dir, {"config.json": b"through the link"})
        followed = True
    except OSError:
        followed = False
    check(
        "write: a symlink at the target name is never followed (O_NOFOLLOW / O_EXCL)",
        not followed and not outside.exists(),
    )
    with_flags = Path(tempfile.mkdtemp(prefix="ftf0706-"))
    bal._write_private(with_flags, {"config.json": b"x"})
    check(
        "write: new files are created 0600",
        ((with_flags / "config.json").stat().st_mode & 0o777) == 0o600,
    )

    many = build_case(extra_objects={f"{PREFIX}x{i}": b"" for i in range(bal.LIST_MAX_PAGES)})
    many.store.page_size = 1
    expect_refused(
        "listing with more pages than allowed",
        run(many),
        "object_store_unavailable",
        "blocked",
        "listing_unbounded",
    )
    at_cap = build_case(extra_objects={f"{PREFIX}x{i}": b"" for i in range(bal.LIST_MAX_KEYS - 5)})
    at_cap.store.page_size = 1000
    expect_refused(
        "exactly the key cap",
        run(at_cap),
        "artifact_file_unexpected",
        reason="store_holds_unlisted_object_before_fetch",
    )
    over_cap = build_case(
        extra_objects={f"{PREFIX}x{i}": b"" for i in range(bal.LIST_MAX_KEYS - 4)}
    )
    over_cap.store.page_size = 1000
    expect_refused(
        "one key over the cap",
        run(over_cap),
        "artifact_file_unexpected",
        reason="prefix_holds_too_many_objects",
    )

    # Manifest strictness, each with its own reason.
    for label, body, reason in (
        (
            "duplicate keys",
            b'{"schema": "x", "schema": "' + bal.MANIFEST_SCHEMA.encode() + b'", "files": []}',
            "manifest_not_strict_json",
        ),
        (
            "NaN constant",
            b'{"schema": "' + bal.MANIFEST_SCHEMA.encode() + b'", "files": NaN}',
            "manifest_not_strict_json",
        ),
        ("not an object", b"[]", "manifest_keys"),
        (
            "keys differing only in case",
            json.dumps({"schema": bal.MANIFEST_SCHEMA, "SCHEMA": 1, "files": []}).encode(),
            "manifest_keys",
        ),
        (
            "extra key",
            json.dumps({"schema": bal.MANIFEST_SCHEMA, "files": [], "x": 1}).encode(),
            "manifest_keys",
        ),
        ("wrong schema", json.dumps({"schema": "v0", "files": [{}]}).encode(), "manifest_schema"),
        ("too large", b" " * (bal.MANIFEST_MAX_BYTES + 1), "manifest_too_large"),
    ):
        expect_refused(
            f"manifest {label}",
            run(build_case(manifest_bytes=body)),
            "manifest_invalid",
            reason=reason,
        )

    exact = manifest_case(pad_to=bal.MANIFEST_MAX_BYTES)
    check("manifest of exactly the size cap loads", run(exact).error is None)
    for field_name, value in (
        ("path", 7),
        ("version_id", "bad id!"),
        ("version_id", 3),
        ("size_bytes", -1),
        ("size_bytes", True),
        ("sha256", "A" * 64),
        ("sha256", None),
    ):

        def set_first(entries: list[dict[str, Any]], f: str = field_name, v: Any = value) -> None:
            entries[0][f] = v

        expect_refused(
            f"manifest entry {field_name}={value!r}",
            run(manifest_case(set_first)),
            "manifest_invalid",
            reason="manifest_entry_values",
        )

    def huge(entries: list[dict[str, Any]]) -> None:
        for e in entries:
            if e["path"] == "config.json":
                e["size_bytes"] = 1 << 40

    expect_refused(
        "declared size at the cap is checked against the store",
        run(manifest_case(huge)),
        "artifact_file_size_mismatch",
    )

    with_readme = base_files()
    with_readme["README.md"] = b""
    check("an empty (0-byte) allowed file loads", run(build_case(with_readme)).error is None)

    shards = {
        f"model-{i:05d}-of-00252.safetensors": safetensors_bytes(f"t{i}.weight")
        for i in range(1, 253)
    }
    index = {
        "weight_map": {f"t{i}.weight": f"model-{i:05d}-of-00252.safetensors" for i in range(1, 253)}
    }
    full = {**{k: v for k, v in base_files().items() if k != "model.safetensors"}, **shards}
    full["model.safetensors.index.json"] = json.dumps(index).encode()
    cap_case = build_case(full)
    cap_case.store.page_size = 1000
    check(
        "manifest of exactly the file cap loads",
        len(full) == bal.MANIFEST_MAX_FILES and run(cap_case).error is None,
    )
    full["README.md"] = b""
    expect_refused(
        "one file over the cap", run(build_case(full)), "manifest_invalid", reason="manifest_files"
    )

    # Remote-code keys are matched exactly as Hugging Face reads them.
    files = base_files()
    for label, name, body in (
        ("config AUTO_MAP", "config.json", config_json(AUTO_MAP={"x": "y"})),
        ("config Auto_Map", "config.json", config_json(Auto_Map={"x": "y"})),
        ("config TRUST_REMOTE_CODE", "config.json", config_json(TRUST_REMOTE_CODE=True)),
        (
            "config text_config.auto_map",
            "config.json",
            config_json(text_config={"auto_map": {"AutoModel": "m.M"}}),
        ),
        (
            "config auto_map inside a list",
            "config.json",
            config_json(sub_configs=[{"x": 1}, {"auto_map": {}}]),
        ),
        (
            "tokenizer_config nested auto_map",
            "tokenizer_config.json",
            tokenizer_config_json(processor={"auto_map": {"AutoTokenizer": "t.T"}}),
        ),
        (
            "a key equal only under full case folding (long s)",
            "config.json",
            config_json(**{"tru\u017ft_remote_code": True}),
        ),
        (
            "tokenizer_config Trust_Remote_Code",
            "tokenizer_config.json",
            tokenizer_config_json(Trust_Remote_Code=True),
        ),
    ):
        files = base_files()
        files[name] = body
        expect_refused(label, run(build_case(files)), "remote_code_not_allowed")
    files = base_files()
    files["config.json"] = config_json(text_config={"auto_mapping": 1, "remote_code": False})
    check(
        "keys that merely contain the words are not remote code",
        run(build_case(files)).error is None,
    )
    files = base_files()
    files["model.safetensors.index.json"] = b'{"metadata": {}}'
    expect_refused(
        "index without weight_map",
        run(build_case(files)),
        "weights_index_inconsistent",
        reason="weight_map_missing",
    )
    files = base_files()
    files["tokenizer.json"] = tokenizer_json({**VOCAB, "a": 5, "b": 6, "c": 7})
    check("tokenizer exactly the model vocab size loads", run(build_case(files)).error is None)

    # Workspace errors inside the loader keep their own code.
    c = build_case()
    existing = Path(tempfile.mkdtemp(prefix="ftf0706-"))
    try:
        bal.load_base_artifact(
            c.config, c.artifact, connection=CONNECTION, directory=existing, fetch=c.store.fetch
        )
        e1: Any = None
    except bal.BaseArtifactLoadError as exc:
        e1 = exc
    check(
        "loader: an existing base directory is refused",
        e1 is not None and e1.reason == "base_directory_not_creatable",
    )
    original = bal._write_private

    def failing_write(directory: Path, contents: Any) -> None:
        raise OSError("disk full")

    bal._write_private = failing_write
    try:
        target = Path(tempfile.mkdtemp(prefix="ftf0706-")) / "base"
        try:
            bal.load_base_artifact(
                c.config, c.artifact, connection=CONNECTION, directory=target, fetch=c.store.fetch
            )
            e2: Any = None
        except bal.BaseArtifactLoadError as exc:
            e2 = exc
        check(
            "loader: a write failure is workspace_unavailable and leaves nothing",
            e2 is not None and e2.reason == "base_file_not_writable" and not target.exists(),
        )
    finally:
        bal._write_private = original


def routing_suite() -> None:
    """FTF-H027-P4b requalification: the loader's default transport is the
    boundary-aware fetch on the `training` surface, never a bare `guarded_fetch`."""
    import inspect

    default = inspect.signature(bal.load_base_artifact).parameters["fetch"].default
    check("routing: the default fetch is the boundary-aware one", default is bal._fetch_in_boundary)
    default = inspect.signature(prepare_training_job).parameters["fetch"].default
    check("routing: job preparation keeps that default", default is bal._fetch_in_boundary)
    default = inspect.signature(bal.verify_base_artifact).parameters["fetch"].default
    check("routing: job-free verification uses the same default", default is bal._fetch_in_boundary)

    # FTF-H027-P4c: a destination the policy or the boundary refuses is a coded failure,
    # `artifact_location_denied`, never an unreachable store and never a partial job.
    case = build_case()

    def refusing(url: str, policy: Any, **kwargs: Any) -> GuardedResponse:
        raise OutboundPolicyError("destination refused")

    case.store.fetch = refusing  # type: ignore[method-assign]
    outcome = run(case)
    check(
        "routing: a refused destination fails as artifact_location_denied, leaving no job",
        outcome.error is not None
        and outcome.error.code == "artifact_location_denied"
        and not outcome.job_dir_exists_after,
    )


def main() -> None:
    logging.disable(logging.CRITICAL)
    acceptance_suite()
    hardening_suite()
    record_suite()
    remote_code_suite()
    consistency_suite()
    fail_closed_suite()
    workspace_suite()
    routing_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} FTF-0706 check(s) failed")
        sys.exit(1)
    print("FTF-0706 base artifact loading: all checks passed")


if __name__ == "__main__":
    main()
