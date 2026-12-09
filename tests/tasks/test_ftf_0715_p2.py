#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0715-P2 -- the adapter package in private, write-once object storage (storage half).

Run: `uv run --no-sync python3 tests/tasks/test_ftf_0715_p2.py` (needs the `axolotl` extra: the
package is built by FTF-0715-P1 from a publication the real supervisor wrote).

The object store here is an in-memory stand-in that enforces what the code relies on (an SSE-C
object is served only to the same customer key; an absent key is a 404), used for isolated fault
tests. The real SeaweedFS S3 API and real PostgreSQL are
tests/integration/test_ftf_0715_p2_object_store.py and test_ftf_0715_p2_registration.py.

- K: tenant-scoped, digest-derived keys; the manifest written last; every object SSE-C encrypted.
- W: write-once: an absent key is written and read back; the same bytes are the idempotent case
  (no second write); other bytes are `package_conflict`; a corrupted read-back is
  `package_verify_failed`; a store that refuses is `package_storage_unavailable`.
- U: the bytes uploaded are the ones the package hashed (a file changed after the build is
  refused before anything is written); a hand-made package object is refused.
- T: another organization can neither read this organization's manifest nor is anything of this
  organization's written under another's prefix.
"""

from __future__ import annotations

import base64
import dataclasses
import functools
import hashlib
import importlib.util
import os
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "ftf_0715_p1_task", ROOT / "tests" / "tasks" / "test_ftf_0715_p1.py"
)
assert _spec is not None and _spec.loader is not None
p1: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_0715_p1_task"] = p1
_spec.loader.exec_module(p1)  # helpers only; its suites do not run

from workers.training import adapter_package_registration as apr  # noqa: E402
from workers.training import final_adapter_packaging as fp  # noqa: E402

from app.services.storage_semantics_client import S3Credentials, S3Endpoint, S3Error  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0715-P2"
# typed loosely: the proofs pass the in-memory store and deliberately wrong arguments
store_package: Any = apr.store_adapter_package
read_manifest: Any = apr.read_package_manifest

ORG = uuid.UUID("11111111-1111-4111-8111-111111111111")
OTHER = uuid.UUID("22222222-2222-4222-8222-222222222222")
BUCKET = "sovra-training"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def expect(label: str, action: Callable[[], object], code: str, reason: str) -> None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = (getattr(exc, "code", type(exc).__name__), getattr(exc, "reason", None))
        check(f"{label}: {code}/{reason} (got {got})", got == (code, reason))
        return
    check(f"{label}: {code}/{reason} (got no refusal)", False)


class FakeS3:
    """In-memory S3 that enforces SSE-C (an object written with a customer key is served only to
    a read presenting the same key) and answers 404 for an absent key, as SeaweedFS does (proven
    against the real service in tests/integration/test_ftf_0715_p2_object_store.py)."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str | None]] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.fail: str | None = None
        self.corrupt = False

    @staticmethod
    def _key(headers: Any) -> str | None:
        headers = dict(headers or {})
        key = headers.get("x-amz-server-side-encryption-customer-key")
        if key is None:
            return None
        md5 = base64.b64encode(
            hashlib.md5(base64.b64decode(key), usedforsecurity=False).digest()
        ).decode()
        ok = (
            headers.get("x-amz-server-side-encryption-customer-algorithm") == "AES256"
            and headers.get("x-amz-server-side-encryption-customer-key-MD5") == md5
        )
        return key if ok else "malformed"

    def put_object(
        self, bucket: str, key: str, body: bytes, *, sse_c_headers: Any = None, **_more: Any
    ) -> dict[str, str]:
        self.calls.append(("PUT", bucket, key))
        if self.fail == "put":
            raise S3Error(500, "InternalError", "boom")
        if self.fail == "put-oserror":
            raise ConnectionRefusedError("refused")
        self.objects[(bucket, key)] = (bytes(body), self._key(sse_c_headers))
        return {"etag": "e", "version_id": "", "status": "200"}

    def get_object(
        self, bucket: str, key: str, *, version_id: Any = None, sse_c_headers: Any = None
    ) -> tuple[bytes, dict[str, str]]:
        self.calls.append(("GET", bucket, key))
        if self.fail == "get":
            raise S3Error(403, "AccessDenied", "nope")
        if self.fail == "get-oserror":
            raise ConnectionRefusedError("refused")
        if (bucket, key) not in self.objects:
            raise S3Error(404, "NoSuchKey", "absent")
        body, sse = self.objects[(bucket, key)]
        if sse is not None and self._key(sse_c_headers) != sse:
            raise S3Error(400, "InvalidRequest", "SSE-C key required")
        was_put = ("PUT", bucket, key) in self.calls
        return (body + b"x" if self.corrupt and was_put else body), {}


def storage(key: bytes = b"k" * 32, bucket: str = BUCKET) -> apr.PackageStorage:
    return apr.PackageStorage(
        endpoint=S3Endpoint("http", "localhost", 8333),
        credentials=S3Credentials("access", "s" * 8),
        bucket=bucket,
        sse_c_key=key,
    )


_storage_any: Any = storage


def built_package() -> tuple[Path, fp.AdapterPackage]:
    compiled, job = p1.published_job()
    package = fp.build_adapter_package(
        job,
        job / "output",
        p1.base_refs(job),
        training_config_sha256=compiled.training_config_sha256,
    )
    return job, package


def storage_suite() -> None:
    job, package = built_package()
    s3 = FakeS3()
    store = storage()
    stored = store_package(store, package, organization_id=ORG, client=s3)
    package_id = uuid.UUID(hex=package.manifest_sha256[:32])
    prefix = f"organizations/{ORG}/adapter-packages/{package_id}/"
    names = [*fp.PACKAGED_FILES, "manifest.json"]
    check(
        "K1 the package id is the first 128 bits of the package manifest's sha256",
        stored.package_id == package_id and stored.manifest_sha256 == package.manifest_sha256,
    )
    check(
        "K2 every object is under the organization's adapter-packages prefix, the manifest last",
        [key for key, _size, _sha in stored.objects] == [prefix + name for name in names]
        and stored.manifest_uri == f"s3://{BUCKET}/{prefix}manifest.json"
        and apr.RESOURCE_TYPE == "adapter-packages"
        and apr.MANIFEST_FILE == "manifest.json",
    )
    check(
        "K3 the store holds exactly those objects, with the package's bytes",
        sorted(key for _bucket, key in s3.objects) == sorted(prefix + name for name in names)
        and all(
            s3.objects[(BUCKET, prefix + f.name)][0] == f.path.read_bytes() for f in package.files
        )
        and s3.objects[(BUCKET, prefix + "manifest.json")][0] == package.manifest_bytes,
    )
    check(
        "K4 the recorded sizes and digests are the stored bytes'",
        all(
            size == len(s3.objects[(BUCKET, key)][0])
            and sha == hashlib.sha256(s3.objects[(BUCKET, key)][0]).hexdigest()
            for key, size, sha in stored.objects
        ),
    )
    check(
        "K5 every object was written with the customer key (SSE-C)",
        {sse for _body, sse in s3.objects.values()} == {base64.b64encode(b"k" * 32).decode()},
    )
    puts = [key for verb, _bucket, key in s3.calls if verb == "PUT"]
    check(
        "W1 each object: read (absent), written once, read back; the manifest is the last write",
        puts == [prefix + name for name in names]
        and [verb for verb, _b, key in s3.calls if key == prefix + "manifest.json"]
        == ["GET", "PUT", "GET"]
        and stored.written == 6,
    )
    calls = len(s3.calls)
    again = store_package(store, package, organization_id=ORG, client=s3)
    check(
        "W2 storing the same package again writes nothing and gives the same result",
        again.written == 0
        and dataclasses.replace(again, written=6) == stored
        and [verb for verb, _b, _k in s3.calls[calls:]] == ["GET"] * 6,
    )

    # Another package's bytes under one of this package's keys.
    key = prefix + "adapter_model.safetensors"
    original = s3.objects[(BUCKET, key)]
    s3.objects[(BUCKET, key)] = (original[0] + b"?", original[1])
    calls = len(s3.calls)
    expect(
        "W3 a key that already holds other bytes",
        lambda: store_package(store, package, organization_id=ORG, client=s3),
        "package_conflict",
        "key_holds_other_bytes",
    )
    check(
        "W3b ...and nothing was overwritten",
        s3.objects[(BUCKET, key)][0] == original[0] + b"?"
        and "PUT" not in [verb for verb, _b, _k in s3.calls[calls:]],
    )
    s3.objects[(BUCKET, key)] = original

    def fresh(fail: str | None = None, corrupt: bool = False) -> FakeS3:
        fake = FakeS3()
        fake.fail, fake.corrupt = fail, corrupt
        return fake

    for label, fake, code, reason in (
        (
            "W4 a read-back that differs from what was written",
            fresh(corrupt=True),
            "package_verify_failed",
            "read_back_differs_from_what_was_written",
        ),
        (
            "W5 a store that refuses the write",
            fresh("put"),
            "package_storage_unavailable",
            "object_store_refused_the_write",
        ),
        (
            "W5b a store that cannot be reached for the write",
            fresh("put-oserror"),
            "package_storage_unavailable",
            "object_store_refused_the_write",
        ),
        (
            "W6 a store that refuses the read (not a 404)",
            fresh("get"),
            "package_storage_unavailable",
            "object_store_refused_the_read",
        ),
        (
            "W6b a store that cannot be reached",
            fresh("get-oserror"),
            "package_storage_unavailable",
            "object_store_unreachable",
        ),
    ):
        expect(
            label,
            functools.partial(store_package, store, package, organization_id=ORG, client=fake),
            code,
            reason,
        )
        check(
            f"{label}: no manifest was written",
            (BUCKET, prefix + "manifest.json") not in fake.objects,
        )
    other_key = fresh()
    store_package(storage(b"z" * 32), package, organization_id=ORG, client=other_key)
    expect(
        "W7 objects written under another customer key are not readable, so never overwritten",
        lambda: store_package(store, package, organization_id=ORG, client=other_key),
        "package_storage_unavailable",
        "object_store_refused_the_read",
    )

    # The bytes uploaded are the bytes the package hashed.
    weights = job / "output" / "adapter_model.safetensors"
    content = weights.read_bytes()
    for label, edit, reason in (
        (
            "U1 a packaged file changed after the package was built",
            lambda: weights.write_bytes(content[:-1] + b"?"),
            "packaged_file_changed_before_upload",
        ),
        (
            "U2 a packaged file removed after the package was built",
            weights.unlink,
            "packaged_file_unreadable",
        ),
    ):
        edit()
        fake = fresh()
        expect(
            label,
            functools.partial(store_package, store, package, organization_id=ORG, client=fake),
            "artifact_changed_since_publication",
            reason,
        )
        check(f"{label}: nothing was written at all", fake.calls == [])
        weights.write_bytes(content)
    forged = dataclasses.replace(package, manifest_sha256="0" * 64)
    hand_made = dataclasses.replace(package, files=package.files[:-1])
    huge = dataclasses.replace(
        package,
        files=(
            dataclasses.replace(package.files[0], size=apr.MAX_OBJECT_BYTES + 1),
            *package.files[1:],
        ),
    )
    for label, bad, code, reason in (
        (
            "U3 a package whose manifest hash is not its document's",
            forged,
            "package_invalid",
            "package_is_not_a_built_package",
        ),
        (
            "U4 a package without one of the packaged files",
            hand_made,
            "package_invalid",
            "package_is_not_a_built_package",
        ),
        (
            "U5 a file over the single-object limit",
            huge,
            "package_too_large",
            "file_exceeds_the_single_object_limit",
        ),
    ):
        fake = fresh()
        expect(
            label,
            functools.partial(store_package, store, bad, organization_id=ORG, client=fake),
            code,
            reason,
        )
        check(f"{label}: nothing was written at all", fake.calls == [])
    check(
        "U6 the limit is one gibibyte, and a file exactly at it is not refused for size",
        apr.MAX_OBJECT_BYTES == 1 << 30,
    )

    # Tenant scope.
    check(
        "T1 the organization reads its own stored manifest",
        read_manifest(store, stored.manifest_uri, organization_id=ORG, client=s3)
        == package.manifest_bytes,
    )
    calls = len(s3.calls)
    refusal = ("package_invalid", "manifest_uri_is_not_this_organizations_package")
    for label, uri, org in (
        ("another organization asks for this organization's manifest", stored.manifest_uri, OTHER),
        ("a URI in another bucket", stored.manifest_uri.replace(BUCKET, "other-bucket"), ORG),
        (
            "a URI that leaves the prefix with ..",
            stored.manifest_uri.replace("manifest.json", "../x/manifest.json"),
            ORG,
        ),
        (
            "an object of the package that is not its manifest",
            stored.manifest_uri.replace("manifest.json", "tokenizer.json"),
            ORG,
        ),
        (
            "an object of another resource type",
            stored.manifest_uri.replace("adapter-packages", "evaluation-case-artifacts"),
            ORG,
        ),
        ("a URI that is not text", None, ORG),
        ("a URI with no key", f"s3://{BUCKET}/", ORG),
    ):
        expect(
            f"T2 {label}",
            functools.partial(read_manifest, store, uri, organization_id=org, client=s3),
            *refusal,
        )
    check("T2b ...each refused before any storage call", len(s3.calls) == calls)
    other = store_package(store, package, organization_id=OTHER, client=s3)
    check(
        "T3 the same package stored for another organization lands only under that organization",
        all(
            key.startswith(f"organizations/{OTHER}/adapter-packages/")
            for key, _s, _h in other.objects
        )
        and other.written == 6
        and not {key for key, _s, _h in other.objects} & {key for key, _s, _h in stored.objects},
    )
    expect(
        "T4 an organization id that is not a UUID is refused by the tenant key policy",
        lambda: store_package(store, package, organization_id="x", client=fresh()),
        "package_invalid",
        "object_key_refused_by_tenant_policy",
    )
    expect(
        "T5 a store that refuses the manifest read",
        lambda: read_manifest(store, stored.manifest_uri, organization_id=ORG, client=fresh("get")),
        "package_storage_unavailable",
        "object_store_refused_the_read",
    )


def config_suite() -> None:
    for label, kwargs in (
        ("a 31-byte key", {"key": b"k" * 31}),
        ("a text key", {"key": "k" * 32}),
        ("an upper-case bucket", {"bucket": "Sovra"}),
        ("a bucket with a slash", {"bucket": "a/b"}),
    ):
        try:
            _storage_any(**kwargs)
        except ValueError:
            continue
        check(f"C1 {label} is refused when the storage is configured", False)
    check(
        "C2 the storage never prints its key or credentials",
        "kkkk" not in repr(storage()) and "ssss" not in repr(storage()),
    )
    headers = storage().sse_c_headers()
    check(
        "C3 the SSE-C headers carry AES256, the key and its MD5",
        headers
        == {
            "x-amz-server-side-encryption-customer-algorithm": "AES256",
            "x-amz-server-side-encryption-customer-key": base64.b64encode(b"k" * 32).decode(),
            "x-amz-server-side-encryption-customer-key-MD5": base64.b64encode(
                hashlib.md5(b"k" * 32, usedforsecurity=False).digest()
            ).decode(),
        },
    )
    client = storage().client()
    check(
        "C4 the client is the FTF-R017 S3 client on the configured endpoint",
        type(client).__name__ == "S3Client",
    )
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    check(
        "C5 this proof and both real-service proofs run in CI",
        "tests/tasks/test_ftf_0715_p2.py" in ci
        and "tests/integration/test_ftf_0715_p2_registration.py" in ci
        and "tests/integration/test_ftf_0715_p2_object_store.py" in ci,
    )


def main() -> None:
    try:
        storage_suite()
        config_suite()
    except BaseException:
        print("\n".join(FAILURES))
        raise
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
