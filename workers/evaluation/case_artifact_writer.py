"""FTF-0614-P1 -- write a case's raw model output and tool trace to the object store, encrypted.

Section 6.19 (`raw_output_uri encrypted`, `tool_trace_uri`), 30 (final-test protection), 65.2
(per-tenant prefixes), 77.6. The evaluation job runner (FTF-0614-P2) calls `write_case_artifact`
once per case and kind after the Inspect bridge run and before the run is recorded; the row then
holds only the returned `ArtifactReference` (the `s3://` reference and the plaintext sha256),
never the content (`app.evaluation.evaluation_run_store`, the case-artifact migration).

* Storage is the certified FTF-R017 `S3Client` (SigV4, stdlib only), configured from
  `SOVRA_EVALUATION_S3_ENDPOINT`, `SOVRA_EVALUATION_S3_BUCKET`, `SOVRA_EVALUATION_S3_ACCESS_KEY`,
  `SOVRA_EVALUATION_S3_SECRET_KEY` and `SOVRA_EVALUATION_S3_SSE_C_KEY` (base64 of a 32-byte
  key; `SOVRA_EVALUATION_S3_REGION` optional). Unconfigured -> `None`; partly or wrongly
  configured -> `ValueError`. There is no unencrypted mode: without the SSE-C key nothing is
  written.
* Every object is written with SSE-C (AES256, the encryption semantics FTF-R017 qualified), so
  the stored bytes are unreadable without the key; a read without it is refused by the store.
* The key is built only by the FTF-H003 tenant key policy:
  `organizations/<organization>/evaluation-case-artifacts/<case>/<run key>.<kind>.json`, where
  the run key is the first 32 hex characters of sha256(project id, bridge run id), so two runs
  never share an object and a replay of the same run writes the same key.
* After the write the object is read back with the key and its sha256 compared; a mismatch, an
  S3 error or an oversized document is a `CaseArtifactError` with a stable, content-free code
  (Law 17: a storage failure is never turned into a stored reference).
* A `final` suite never reaches this module: the runner refuses it before a case runs, and the
  store refuses a `final_qualification` run (sealed final results are FTF-H020's).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from packages.storage.tenant_policy import (
    ObjectKeyPolicyError,
    build_tenant_scoped_object_key,
    validate_object_key_belongs_to_tenant,
)

from app.evaluation.evaluation_run_store import (
    ARTIFACT_KINDS,
    ARTIFACT_RESOURCE_TYPE,
    ARTIFACT_URI_PATTERN,
    ArtifactReference,
)
from app.services.storage_semantics_client import S3Client, S3Credentials, S3Endpoint, S3Error

__all__ = [
    "CODE_INVALID_REQUEST",
    "CODE_STORAGE_UNAVAILABLE",
    "CODE_TOO_LARGE",
    "CODE_VERIFY_FAILED",
    "ENV_NAMES",
    "MAX_ARTIFACT_BYTES",
    "CaseArtifactError",
    "CaseArtifactStorage",
    "artifact_run_key",
    "read_case_artifact",
    "write_case_artifact",
]

CODE_INVALID_REQUEST: Final = "case_artifact_invalid_request"
CODE_STORAGE_UNAVAILABLE: Final = "case_artifact_storage_unavailable"
CODE_TOO_LARGE: Final = "case_artifact_too_large"
CODE_VERIFY_FAILED: Final = "case_artifact_verify_failed"

MAX_ARTIFACT_BYTES: Final = 16 * 1024 * 1024
_SSE_C_KEY_BYTES: Final = 32
_BUCKET: Final = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")  # as ARTIFACT_URI_PATTERN
_DEFAULT_PORTS: Final = {"http": 80, "https": 443}
ENV_NAMES: Final = (
    "SOVRA_EVALUATION_S3_ENDPOINT",
    "SOVRA_EVALUATION_S3_BUCKET",
    "SOVRA_EVALUATION_S3_ACCESS_KEY",
    "SOVRA_EVALUATION_S3_SECRET_KEY",
    "SOVRA_EVALUATION_S3_SSE_C_KEY",
)


class CaseArtifactError(Exception):
    """A case artifact could not be written or read. The text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CaseArtifactStorage:
    endpoint: S3Endpoint
    credentials: S3Credentials
    bucket: str
    sse_c_key: bytes

    def __post_init__(self) -> None:
        if type(self.sse_c_key) is not bytes or len(self.sse_c_key) != _SSE_C_KEY_BYTES:
            raise ValueError("the SSE-C key must be exactly 32 bytes")
        if type(self.bucket) is not str or not _BUCKET.fullmatch(self.bucket):
            raise ValueError("the evaluation artifact bucket name is not a valid bucket name")

    def __repr__(self) -> str:  # never print the key or the secret
        return f"CaseArtifactStorage(bucket={self.bucket!r}, endpoint={self.endpoint.base_url!r})"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> CaseArtifactStorage | None:
        source = os.environ if env is None else env
        values = {name: source.get(name, "").strip() for name in ENV_NAMES}
        if not any(values.values()):
            return None
        missing = sorted(name for name, value in values.items() if not value)
        if missing:
            raise ValueError(f"evaluation artifact storage is partly configured; missing {missing}")
        parts = urlsplit(values["SOVRA_EVALUATION_S3_ENDPOINT"])
        default_port = _DEFAULT_PORTS.get(parts.scheme)
        if default_port is None or not parts.hostname:
            raise ValueError("SOVRA_EVALUATION_S3_ENDPOINT must be an http(s) URL with a host")
        try:
            key = base64.b64decode(values["SOVRA_EVALUATION_S3_SSE_C_KEY"], validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("SOVRA_EVALUATION_S3_SSE_C_KEY must be base64") from None
        region = source.get("SOVRA_EVALUATION_S3_REGION", "").strip() or "us-east-1"
        return cls(
            endpoint=S3Endpoint(parts.scheme, parts.hostname, parts.port or default_port, region),
            credentials=S3Credentials(
                values["SOVRA_EVALUATION_S3_ACCESS_KEY"], values["SOVRA_EVALUATION_S3_SECRET_KEY"]
            ),
            bucket=values["SOVRA_EVALUATION_S3_BUCKET"],
            sse_c_key=key,
        )

    def client(self) -> S3Client:
        return S3Client(self.endpoint, self.credentials, timeout_seconds=30.0)

    def sse_c_headers(self) -> dict[str, str]:
        return {
            "x-amz-server-side-encryption-customer-algorithm": "AES256",
            "x-amz-server-side-encryption-customer-key": base64.b64encode(self.sse_c_key).decode(),
            "x-amz-server-side-encryption-customer-key-MD5": base64.b64encode(
                hashlib.md5(self.sse_c_key, usedforsecurity=False).digest()
            ).decode(),
        }


def artifact_run_key(project_id: uuid.UUID, bridge_run_id: str) -> str:
    """The per-run file prefix: stable for one (project, bridge run), different across runs."""
    if type(project_id) is not uuid.UUID or type(bridge_run_id) is not str or not bridge_run_id:
        raise CaseArtifactError(CODE_INVALID_REQUEST)
    return hashlib.sha256(f"{project_id}\0{bridge_run_id}".encode()).hexdigest()[:32]


def _canonical(document: object) -> bytes:
    try:
        text = json.dumps(
            document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError):
        raise CaseArtifactError(CODE_INVALID_REQUEST) from None
    return text.encode("utf-8")


def write_case_artifact(
    storage: CaseArtifactStorage,
    *,
    organization_id: uuid.UUID,
    case_id: uuid.UUID,
    run_key: str,
    kind: str,
    document: Mapping[str, object],
    client: S3Client | None = None,
) -> ArtifactReference:
    """Writes one case artifact (canonical JSON of `document`) encrypted under the organization's
    prefix, reads it back, and returns its reference and plaintext sha256."""
    if type(storage) is not CaseArtifactStorage or kind not in ARTIFACT_KINDS:
        raise CaseArtifactError(CODE_INVALID_REQUEST)
    if not isinstance(document, Mapping):
        raise CaseArtifactError(CODE_INVALID_REQUEST)
    try:
        key = build_tenant_scoped_object_key(
            organization_id, ARTIFACT_RESOURCE_TYPE, case_id, f"{run_key}.{kind}.json"
        )
    except ObjectKeyPolicyError:
        raise CaseArtifactError(CODE_INVALID_REQUEST) from None
    body = _canonical(dict(document))
    if len(body) > MAX_ARTIFACT_BYTES:
        raise CaseArtifactError(CODE_TOO_LARGE)
    digest = hashlib.sha256(body).hexdigest()
    s3 = client if client is not None else storage.client()
    try:
        s3.put_object(storage.bucket, key, body, sse_c_headers=storage.sse_c_headers())
    except (S3Error, OSError):
        raise CaseArtifactError(CODE_STORAGE_UNAVAILABLE) from None
    reference = ArtifactReference(uri=f"s3://{storage.bucket}/{key}", sha256=digest)
    read_case_artifact(storage, reference, organization_id=organization_id, client=s3)
    return reference


def read_case_artifact(
    storage: CaseArtifactStorage,
    reference: ArtifactReference,
    *,
    organization_id: uuid.UUID,
    client: S3Client | None = None,
) -> bytes:
    """The plaintext of one case artifact of `organization_id`, only if it still hashes to the
    reference's sha256. A reference to another tenant, another bucket or a malformed key is
    refused before any storage call."""
    if type(reference) is not ArtifactReference or type(reference.uri) is not str:
        raise CaseArtifactError(CODE_INVALID_REQUEST)
    match = ARTIFACT_URI_PATTERN.fullmatch(reference.uri)
    if (
        match is None
        # the pattern allows no "/" in a bucket, so this prefix is exactly this bucket
        or not reference.uri.startswith(f"s3://{storage.bucket}/")
        or not validate_object_key_belongs_to_tenant(match.group("key"), organization_id)
    ):
        raise CaseArtifactError(CODE_INVALID_REQUEST)
    s3 = client if client is not None else storage.client()
    try:
        body, _headers = s3.get_object(
            storage.bucket, match.group("key"), sse_c_headers=storage.sse_c_headers()
        )
    except (S3Error, OSError):
        raise CaseArtifactError(CODE_STORAGE_UNAVAILABLE) from None
    actual = hashlib.sha256(body).hexdigest()
    if type(reference.sha256) is not str or not hmac.compare_digest(
        actual.encode(), reference.sha256.encode()
    ):
        raise CaseArtifactError(CODE_VERIFY_FAILED)
    return body
