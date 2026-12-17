"""FTF-0801-P1 -- the encrypting payload codec (FTF-H027 clause C10; Release 1 "Use payload
encryption").

Every payload a Factory Temporal client or worker sends -- workflow and activity inputs and
results, failure details, memos, heartbeat details -- is first reduced by the content-free
converter (`content_free.py`: a declared schema, or refused) and then encrypted here, so the
history and the visibility store hold ciphertext only:

* AES-256-GCM (the `cryptography` package), a fresh 96-bit random nonce per payload. The whole
  serialized `Payload` (its metadata and data) is the plaintext, so the converter's encoding is
  hidden too. The stored payload is `encoding: binary/sovra-aes256gcm`, `sovra-key-id: <id>`,
  data = nonce || ciphertext+tag. The additional authenticated data binds the format version and
  the key id, so a payload cannot be moved to another key id.
* A keyring: one active key id (used to encrypt) and every key still needed to decrypt (rotation:
  add a key, make it active, keep the old one until no open workflow needs it). Key ids are
  lower-case codes; each key is exactly 32 bytes.
* Every refusal is a `TemporalCodecError` whose message is its stable code only:
  `temporal_codec_key_unknown` (a payload names a key id the keyring lacks),
  `temporal_codec_payload_invalid` (authentication failed: a wrong key or tampered bytes),
  `temporal_codec_payload_plaintext` (a payload that is not this codec's: never passed through
  as plaintext), `temporal_codec_keyring_invalid` (a malformed keyring) and
  `temporal_codec_key_unavailable` (the keyring could not be read). Nothing is ever decoded to
  plaintext without authenticating it.

The keyring is `{"active": "<id>", "keys": {"<id>": "<base64 of 32 bytes>"}}`. In the production
chart it comes from OpenBao (`load_keyring_from_openbao`): a KV secret field read with the
caller's own OpenBao token, once per process (`client.py` caches it); a sealed, unreachable or
denying OpenBao is `temporal_codec_key_unavailable`. In the compact placement no Factory process
reaches OpenBao (FTF-0803 D198), so it is file-held (`load_keyring_from_file`; Control-plane
ruling, option b): generated once by the `temporal-codec-key` one-shot into a volume only the
Temporal callers mount. The key never sits in an environment variable and is never printed.
Rotation: add a key under a new id and make it active; older ids stay in the keyring, decrypt
only, until no open workflow needs them.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from google.protobuf.message import DecodeError
from packages.litellm_client.secret_manager_integration import (
    OpenBaoConfig,
    SecretBackendNotPermittedError,
    SecretManagerError,
    resolve_secret_ref,
)
from temporalio.api.common.v1 import Payload
from temporalio.converter import PayloadCodec

__all__ = [
    "ENCRYPTED_ENCODING",
    "KEY_ID_METADATA",
    "AesGcmPayloadCodec",
    "Keyring",
    "TemporalCodecError",
    "load_keyring_from_file",
    "load_keyring_from_openbao",
    "parse_keyring",
]

ENCRYPTED_ENCODING = b"binary/sovra-aes256gcm"
KEY_ID_METADATA = "sovra-key-id"
_AAD_PREFIX = b"sovra-temporal-codec/v1|"
_NONCE_BYTES = 12
_KEY_BYTES = 32
_KEY_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_MAX_KEYS = 16
_OWN_ENCODINGS = frozenset({ENCRYPTED_ENCODING})


class TemporalCodecError(Exception):
    """A typed codec refusal. The message is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Keyring:
    active: str
    keys: Mapping[str, bytes]

    def __repr__(self) -> str:  # never print key material
        return f"Keyring(active={self.active}, ids={sorted(self.keys)})"


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """A JSON object with a repeated key is refused (never "the last one wins")."""
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key")
    return out


def _json_or_none(text: str) -> object:
    try:
        return json.loads(text, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):  # RecursionError: a pathologically nested document
        return None


def parse_keyring(document: object) -> Keyring:
    """`{"active": id, "keys": {id: base64(32 bytes)}}` (a JSON string or its parsed object),
    exactly; anything else is `temporal_codec_keyring_invalid`."""
    if isinstance(document, str):
        document = _json_or_none(document)
    if not isinstance(document, dict) or set(document) != {"active", "keys"}:
        raise TemporalCodecError("temporal_codec_keyring_invalid")
    active, raw = document["active"], document["keys"]
    # an empty "keys" is refused below: the active id cannot be in it
    if not isinstance(raw, dict) or len(raw) > _MAX_KEYS:
        raise TemporalCodecError("temporal_codec_keyring_invalid")
    keys: dict[str, bytes] = {}
    for key_id, encoded in raw.items():
        if type(key_id) is not str or _KEY_ID.fullmatch(key_id) is None:
            raise TemporalCodecError("temporal_codec_keyring_invalid")
        if type(encoded) is not str:
            raise TemporalCodecError("temporal_codec_keyring_invalid")
        try:
            key = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise TemporalCodecError("temporal_codec_keyring_invalid") from None
        # canonical only: the one encoding of these 32 bytes (no stray padding bits)
        if len(key) != _KEY_BYTES or base64.b64encode(key).decode("ascii") != encoded:
            raise TemporalCodecError("temporal_codec_keyring_invalid")
        keys[key_id] = key
    if type(active) is not str or active not in keys:
        raise TemporalCodecError("temporal_codec_keyring_invalid")
    return Keyring(active, keys)


def load_keyring_from_openbao(ref: str, config: OpenBaoConfig) -> Keyring:
    """The keyring at an `openbao://<mount>/<path>/<field>` reference, read with `config`'s
    token. Any secret-manager failure (sealed, unreachable, denied, missing) is
    `temporal_codec_key_unavailable`; a malformed value is `temporal_codec_keyring_invalid`."""
    try:
        value = resolve_secret_ref(ref, config=config)
    except (SecretManagerError, SecretBackendNotPermittedError):
        # SecretBackendNotPermittedError: the backend is not declared on the private boundary.
        raise TemporalCodecError("temporal_codec_key_unavailable") from None
    return parse_keyring(value)


def load_keyring_from_file(path: str) -> Keyring:
    """The compact placement's keyring (Control-plane ruling, option b): the same JSON, in a file
    only the Temporal callers mount (0600, their uid). Absent, unreadable or empty is
    `temporal_codec_key_unavailable`; malformed is `temporal_codec_keyring_invalid`."""
    try:
        with open(path, encoding="utf-8") as handle:
            value = handle.read(65536)
    except (OSError, UnicodeDecodeError):
        raise TemporalCodecError("temporal_codec_key_unavailable") from None
    if not value or value.isspace():
        raise TemporalCodecError("temporal_codec_key_unavailable")
    return parse_keyring(value)


def _aad(key_id: str) -> bytes:
    return _AAD_PREFIX + key_id.encode("ascii")


class AesGcmPayloadCodec(PayloadCodec):
    """Encrypts every payload with the keyring's active key; decrypts only this codec's payloads,
    with the key the payload names, after authenticating them."""

    def __init__(self, keyring: Keyring) -> None:
        if type(keyring) is not Keyring:
            raise TemporalCodecError("temporal_codec_keyring_invalid")
        self._keyring = keyring
        self._ciphers = {key_id: AESGCM(key) for key_id, key in keyring.keys.items()}

    def __repr__(self) -> str:
        return f"AesGcmPayloadCodec({self._keyring!r})"

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        key_id = self._keyring.active
        cipher = self._ciphers[key_id]
        out = []
        for payload in payloads:
            nonce = os.urandom(_NONCE_BYTES)
            sealed = cipher.encrypt(nonce, payload.SerializeToString(), _aad(key_id))
            out.append(
                Payload(
                    metadata={
                        "encoding": ENCRYPTED_ENCODING,
                        KEY_ID_METADATA: key_id.encode("ascii"),
                    },
                    data=nonce + sealed,
                )
            )
        return out

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        out = []
        for payload in payloads:
            if payload.metadata.get("encoding") not in _OWN_ENCODINGS:
                raise TemporalCodecError("temporal_codec_payload_plaintext")
            try:
                key_id = payload.metadata.get(KEY_ID_METADATA, b"").decode("ascii")
            except UnicodeDecodeError:
                raise TemporalCodecError("temporal_codec_key_unknown") from None
            cipher = self._ciphers.get(key_id)
            if cipher is None:
                raise TemporalCodecError("temporal_codec_key_unknown")
            data = payload.data
            try:
                # a payload shorter than a nonce and its tag fails here too (InvalidTag, or
                # ValueError for a nonce of the wrong length)
                plain = cipher.decrypt(data[:_NONCE_BYTES], data[_NONCE_BYTES:], _aad(key_id))
                out.append(Payload.FromString(plain))
            except (InvalidTag, DecodeError, ValueError):
                raise TemporalCodecError("temporal_codec_payload_invalid") from None
        return out
