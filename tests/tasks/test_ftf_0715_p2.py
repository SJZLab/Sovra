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
- D (registration, on SQLite with the tenant session stood in, so the mutation gate can judge
  the module here; row-level security, grants and the serving gates are the real-PostgreSQL
  proof): the artifact row and the version row, the inherited license, the one parent,
  idempotence, the audit events, and every refusal leaving no row.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import functools
import hashlib
import importlib.util
import os
import sys
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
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

from sqlalchemy import (  # noqa: E402
    Column,
    MetaData,
    Table,
    create_engine,
    event,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import adapter_package_registration as apr  # noqa: E402
from workers.training import final_adapter_packaging as fp  # noqa: E402


@compiles(JSONB, "sqlite")
def _jsonb_as_json(element: Any, compiler: Any, **kw: Any) -> str:
    return "JSON"


from app.artifacts.artifact_crud import ActorInfo  # noqa: E402
from app.artifacts.artifact_schema import TrainableArtifact  # noqa: E402
from app.auth.audit_event_writer import AuditEvent  # noqa: E402
from app.model_versions.model_version_schema import ModelVersion  # noqa: E402
from app.services.storage_semantics_client import S3Credentials, S3Endpoint, S3Error  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0715-P2"
# typed loosely: the proofs pass the in-memory store and deliberately wrong arguments
apr_any: Any = apr
store_package: Any = apr.store_adapter_package
register_version: Any = apr.register_adapter_version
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
    ):
        fake = fresh()
        expect(
            label,
            functools.partial(store_package, store, bad, organization_id=ORG, client=fake),
            code,
            reason,
        )
        check(f"{label}: nothing was written at all", fake.calls == [])
    bytes_bad = dataclasses.replace(package, manifest_bytes=package.manifest_bytes + b" ")
    digest_bad = dataclasses.replace(package, weights_digest="sha256:" + "0" * 64)
    resized = dataclasses.replace(
        package, files=(dataclasses.replace(package.files[0], size=1), *package.files[1:])
    )
    for label, bad in (
        ("U5 a package whose manifest bytes are not its document's", bytes_bad),
        ("U5b a package whose weights digest is not its document's", digest_bad),
        ("U5c a package whose file list is not its document's", resized),
    ):
        fake = fresh()
        expect(
            label,
            functools.partial(store_package, store, bad, organization_id=ORG, client=fake),
            "package_invalid",
            "package_is_not_a_built_package",
        )
        check(f"{label}: nothing was written at all", fake.calls == [])
    check("U6 the single-object limit is one gibibyte", apr.MAX_OBJECT_BYTES == 1 << 30)
    largest = max(f.size for f in package.files)
    try:
        apr_any.MAX_OBJECT_BYTES = largest
        at_limit = store_package(store, package, organization_id=ORG, client=fresh())
        apr_any.MAX_OBJECT_BYTES = largest - 1
        fake = fresh()
        expect(
            "U7 a file one byte over the single-object limit",
            functools.partial(store_package, store, package, organization_id=ORG, client=fake),
            "package_too_large",
            "file_exceeds_the_single_object_limit",
        )
    finally:
        apr_any.MAX_OBJECT_BYTES = 1 << 30
    check(
        "U7b ...nothing was written; a file exactly at the limit is stored",
        fake.calls == [] and at_limit.written == 6,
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
        (
            "the organization's id spelled without hyphens",
            stored.manifest_uri.replace(str(ORG), ORG.hex),
            ORG,
        ),
        (
            "the package id spelled in upper case",
            stored.manifest_uri.replace(str(stored.package_id), str(stored.package_id).upper()),
            ORG,
        ),
        (
            "the same key in a bucket whose name only starts the same",
            stored.manifest_uri.replace(BUCKET, BUCKET + "x"),
            ORG,
        ),
        (
            "the same key in another bucket of the same length",
            stored.manifest_uri.replace(BUCKET, "sovra-trainers"),
            ORG,
        ),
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
    client: Any = storage().client()
    check("C4b ...with a 60 second request timeout", client._timeout == 60.0)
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


REVISION = "v1-04ef3da6"
BASE_DIGEST = "sha256:" + "a" * 64
ACTOR = ActorInfo(actor_type="worker", actor_id="training-worker", request_id="req-0715-p2")


class World:
    """SQLite with the four tables the module touches. The tenant session is stood in (SQLite
    has no row-level security: tenant isolation is proven on real PostgreSQL), and records which
    organization each transaction ran under."""

    def __init__(self) -> None:
        self.engine = create_engine("sqlite://")

        @event.listens_for(self.engine, "connect")
        def _functions(connection: Any, _record: Any) -> None:
            connection.create_function("now", 0, lambda: datetime.now(UTC).isoformat(sep=" "))
            connection.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

        # The same columns, types and portable server defaults; constraints, foreign keys and
        # PostgreSQL-only casts are real PostgreSQL's to prove (the integration proof).
        portable = MetaData()
        for model in (TrainableArtifact, ModelVersion, AuditEvent):
            columns: list[Any] = []
            for column in model.__table__.columns:
                default = getattr(column.server_default, "arg", None)
                columns.append(
                    Column(
                        column.name,
                        column.type,
                        primary_key=column.primary_key,
                        nullable=column.nullable,
                        server_default=None if default is None or "::" in str(default) else default,
                    )
                )
            Table(model.__tablename__, portable, *columns)
        portable.create_all(self.engine)
        # `projects` carries PostgreSQL-only defaults; the module reads only its id.
        with self.engine.begin() as connection:
            connection.execute(text("CREATE TABLE projects (id CHAR(32) PRIMARY KEY)"))
        self.factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.tenants: list[uuid.UUID] = []

    @contextlib.contextmanager
    def tenant_session(self, factory: Any, context: Any) -> Iterator[Session]:
        self.tenants.append(context.organization_id)
        session = factory()
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()

    @staticmethod
    def next_version(session: Session, _context: Any, project_id: uuid.UUID) -> int:
        highest = session.execute(
            select(func.coalesce(func.max(ModelVersion.version_number), 0)).where(
                ModelVersion.project_id == project_id
            )
        ).scalar_one()
        return int(highest) + 1

    def scene(
        self,
        *,
        versions: int = 1,
        status: str = "ready",
        accepted: bool = True,
        license_id: str = "apache-2.0",
    ) -> Any:
        now = datetime.now(UTC)
        org, project_id, base_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        parents = [uuid.uuid4() for _ in range(versions)]
        with self.factory() as session:
            session.execute(text("INSERT INTO projects (id) VALUES (:i)"), {"i": project_id.hex})
            session.add(
                TrainableArtifact(
                    id=base_id,
                    organization_id=org,
                    display_name=f"base-{base_id}",
                    source_type="huggingface",
                    source_uri="acme-org/real-base-model",
                    model_family="llama",
                    base_model_revision=REVISION,
                    weights_digest=BASE_DIGEST,
                    license_id=license_id,
                    license_accepted_by="owner@example.test" if accepted else None,
                    license_accepted_at=now if accepted else None,
                    trust_remote_code_allowed=False,
                    required_python_packages_json=[],
                    minimum_gpu_profile_json={},
                    status=status,
                )
            )
            for n, parent in enumerate(parents):
                session.add(
                    ModelVersion(
                        id=parent,
                        organization_id=org,
                        project_id=project_id,
                        version_number=n + 1,
                        import_kind="full_weight",
                        origin="imported_weights",
                        trainable_artifact_id=base_id,
                        weights_digest=BASE_DIGEST,
                        base_model_revision=REVISION,
                        adapter_only=False,
                        lineage_completeness="partial",
                        created_by="seed",
                    )
                )
            session.commit()
        return dataclasses.make_dataclass("Scene", ["org", "project", "base", "parents", "at"])(
            org, project_id, base_id, parents, now
        )

    def count(self, model: Any, org: uuid.UUID) -> int:
        with self.factory() as session:
            return int(
                session.execute(
                    select(func.count()).select_from(model).where(model.organization_id == org)
                ).scalar_one()
            )

    def audits(self, org: uuid.UUID, action: str) -> list[Any]:
        with self.factory() as session:
            return list(
                session.execute(
                    select(AuditEvent).where(
                        AuditEvent.organization_id == org, AuditEvent.action == action
                    )
                ).scalars()
            )


def registration_suite() -> None:
    world = World()
    saved = (apr.tenant_scoped_session_for, apr._next_version_number)
    apr_any.tenant_scoped_session_for = world.tenant_session
    apr_any._next_version_number = world.next_version
    try:
        _registration_cases(world)
    finally:
        apr_any.tenant_scoped_session_for, apr_any._next_version_number = saved


def _registration_cases(world: World) -> None:
    compiled, job = p1.published_job()
    config = compiled.training_config_sha256
    store = storage()

    def refs(where: Any, **over: Any) -> fp.BaseRefs:
        return p1.base_refs(
            job, **{"trainable_artifact_id": str(where.base), "weights_digest": BASE_DIGEST, **over}
        )

    def run(where: Any, s3: Any, **over: Any) -> apr.RegisteredAdapter:
        kwargs: dict[str, Any] = {
            "job_directory": job,
            "base": refs(where),
            "training_config_sha256": config,
            "organization_id": where.org,
            "project_id": where.project,
            "storage": store,
            "session_factory": world.factory,
            "actor": ACTOR,
            "client": s3,
        }
        kwargs.update(over)
        return apr.package_and_register(**kwargs)

    def refused(
        label: str,
        where: Any,
        code: str,
        reason: str,
        *,
        uploads: int = 0,
        s3: Any = None,
        **over: Any,
    ) -> None:
        fake = s3 if s3 is not None else FakeS3()
        before = (world.count(TrainableArtifact, where.org), world.count(ModelVersion, where.org))
        failed = len(world.audits(where.org, "adapter_package.failed"))
        expect(label, functools.partial(run, where, fake, **over), code, reason)
        check(
            f"{label}: no artifact row and no version row",
            (world.count(TrainableArtifact, where.org), world.count(ModelVersion, where.org))
            == before,
        )
        events = world.audits(where.org, "adapter_package.failed")
        check(
            f"{label}: one adapter_package.failed audit event with the code and reason",
            len(events) == failed + 1
            and events[-1].details_json
            == {
                "project_id": str(over.get("project_id", where.project)),
                "failure_code": code,
                "failure_reason": reason,
            }
            and (events[-1].resource_type, events[-1].resource_id) == ("training_config", config)
            and (events[-1].actor_type, events[-1].actor_id, events[-1].request_id)
            == ("worker", "training-worker", "req-0715-p2"),
        )
        check(f"{label}: {uploads} objects in the store", len(fake.objects) == uploads)

    one = world.scene()
    s3 = FakeS3()
    result = run(one, s3)
    package = fp.build_adapter_package(
        job, job / "output", refs(one), training_config_sha256=config
    )
    uri = (
        f"s3://{BUCKET}/organizations/{one.org}/adapter-packages/"
        f"{uuid.UUID(hex=package.manifest_sha256[:32])}/manifest.json"
    )
    with world.factory() as session:
        artifact = session.get(TrainableArtifact, result.trainable_artifact_id)
        version = session.get(ModelVersion, result.model_version_id)
        base = session.get(TrainableArtifact, one.base)
    assert artifact is not None and version is not None and base is not None
    check(
        "D1 registered: one new artifact row and one new version row, reported as created",
        result.created
        and world.count(TrainableArtifact, one.org) == 2
        and world.count(ModelVersion, one.org) == 2,
    )
    check(
        "D2 the artifact row: private_s3, the stored manifest's URI, the package's digest, ready",
        (artifact.source_type, artifact.source_uri, artifact.weights_digest, artifact.status)
        == ("private_s3", uri, package.weights_digest, "ready")
        and (artifact.organization_id, artifact.model_family, artifact.base_model_revision)
        == (one.org, "llama", REVISION)
        and artifact.display_name == f"adapter-{package.manifest_sha256}"
        and artifact.trust_remote_code_allowed is False
        and artifact.required_python_packages_json == []
        and artifact.minimum_gpu_profile_json == {},
    )
    check(
        "D3 the license is the base's and its acceptance is the base's own actor and timestamp",
        (artifact.license_id, artifact.license_accepted_by, artifact.license_accepted_at)
        == ("apache-2.0", "owner@example.test", base.license_accepted_at)
        and artifact.license_accepted_at is not None,
    )
    check(
        "D4 the version row: adapter, factory_trained, adapter-only, the one "
        "parent, lineage complete",
        (version.import_kind, version.origin, version.adapter_only, version.lineage_completeness)
        == ("adapter", "factory_trained", True, "complete")
        and (version.organization_id, version.project_id) == (one.org, one.project)
        and version.parent_model_version_id == one.parents[0]
        and version.trainable_artifact_id == artifact.id,
    )
    check(
        "D5 ...with the package's digest, base revision, tokenizer revision and template digest",
        (version.weights_digest, version.base_model_revision, version.tokenizer_revision)
        == (package.weights_digest, REVISION, REVISION)
        and version.chat_template_sha256 == package.document["chat_template"]["sha256"]
        and version.serving_config_sha256 is None
        and version.endpoint_reference is None
        and (version.created_by, version.version_number) == ("training-worker", 2),
    )
    check(
        "D6 what is returned names those rows",
        result
        == apr.RegisteredAdapter(
            model_version_id=version.id,
            trainable_artifact_id=artifact.id,
            parent_model_version_id=one.parents[0],
            version_number=2,
            weights_digest=package.weights_digest,
            manifest_uri=uri,
            created=True,
        ),
    )
    events = world.audits(one.org, "adapter_package.register")
    check(
        "D7 one adapter_package.register audit event: the version, package, parent, license source",
        len(events) == 1
        and (events[0].resource_type, events[0].resource_id) == ("model_version", str(version.id))
        and (events[0].actor_type, events[0].actor_id, events[0].request_id)
        == ("worker", "training-worker", "req-0715-p2")
        and events[0].details_json
        == {
            "project_id": str(one.project),
            "package_manifest_sha256": package.manifest_sha256,
            "weights_digest": package.weights_digest,
            "manifest_uri": uri,
            "trainable_artifact_id": str(artifact.id),
            "parent_model_version_id": str(one.parents[0]),
            "license_inherited_from_trainable_artifact_id": str(one.base),
            "publication_sha256": package.document["publication"]["sha256"],
            "checkpoint_manifest_sha256": package.document["publication"][
                "checkpoint_manifest_sha256"
            ],
        }
        and world.audits(one.org, "adapter_package.failed") == []
        and (apr.AUDIT_REGISTERED, apr.AUDIT_FAILED)
        == ("adapter_package.register", "adapter_package.failed"),
    )
    check(
        "D8 every transaction ran under the caller's organization, and the store holds the package",
        set(world.tenants) == {one.org} and len(s3.objects) == 6,
    )
    puts = len([c for c in s3.calls if c[0] == "PUT"])
    again = run(one, s3)
    check(
        "D9 the same package again: the same rows, created false, nothing written anywhere",
        again == dataclasses.replace(result, created=False)
        and world.count(TrainableArtifact, one.org) == 2
        and world.count(ModelVersion, one.org) == 2
        and len([c for c in s3.calls if c[0] == "PUT"]) == puts
        and len(world.audits(one.org, "adapter_package.register")) == 1,
    )

    refused(
        "D10 no model version for the base",
        world.scene(versions=0),
        "base_unresolved",
        "no_model_version_for_the_base",
    )
    refused(
        "D11 two model versions for the base",
        world.scene(versions=2),
        "base_ambiguous",
        "more_than_one_model_version_for_the_base",
    )
    refused(
        "D12 a base artifact that is not ready",
        world.scene(status="registered"),
        "base_unresolved",
        "base_artifact_changed_since_training",
    )
    refused(
        "D13 a base license never accepted or revoked",
        world.scene(accepted=False, status="registered"),
        "license_not_accepted",
        "base_license_not_accepted_or_revoked",
    )
    two = world.scene()
    refused(
        "D14 a base whose digest is not the one trained on",
        two,
        "base_unresolved",
        "base_artifact_changed_since_training",
        base=refs(two, weights_digest="sha256:" + "b" * 64),
    )
    refused(
        "D15 a base whose revision is not the one trained on",
        two,
        "base_unresolved",
        "base_artifact_changed_since_training",
        base=refs(two, base_model_revision="v2", tokenizer_revision="v2"),
    )
    refused(
        "D16 a package whose license is not the base artifact's",
        two,
        "license_differs_from_base",
        "package_license_is_not_the_base_artifacts",
        base=refs(two, license_id="mit"),
    )
    for spelling in ("Apache-2.0", " apache-2.0 "):
        refused(
            f"D16b a base artifact whose license id is {spelling!r}, not the package's exact id",
            world.scene(license_id=spelling),
            "license_differs_from_base",
            "package_license_is_not_the_base_artifacts",
        )
    refused(
        "D17 a base artifact that does not exist",
        two,
        "base_unresolved",
        "base_artifact_not_found",
        base=refs(two, trainable_artifact_id=str(uuid.uuid4())),
    )
    refused(
        "D18 a project that does not exist",
        two,
        "project_not_found",
        "project_is_not_this_organizations",
        project_id=uuid.uuid4(),
    )
    refused(
        "D19 an unresolved base revision (the package itself)",
        two,
        "base_unresolved",
        "base_revision_not_pinned",
        base=refs(two, base_model_revision="main", tokenizer_revision="main"),
    )
    failing = FakeS3()
    failing.fail = "put"
    refused(
        "D20 a store that refuses the write",
        two,
        "package_storage_unavailable",
        "object_store_refused_the_write",
        s3=failing,
    )

    # A parent version that is on another artifact, or with another digest or revision, is not it.
    three = world.scene()
    with world.factory() as session:
        for n, (artifact_id, digest, revision, project) in enumerate(
            (
                (uuid.uuid4(), BASE_DIGEST, REVISION, three.project),
                (three.base, "sha256:" + "c" * 64, REVISION, three.project),
                (three.base, BASE_DIGEST, "v0", three.project),
                (three.base, BASE_DIGEST, REVISION, uuid.uuid4()),
            )
        ):
            kind = {
                "import_kind": "full_weight",
                "origin": "imported_weights",
                "adapter_only": False,
            }
            session.add(
                ModelVersion(
                    id=uuid.uuid4(),
                    organization_id=three.org,
                    project_id=project,
                    version_number=10 + n,
                    trainable_artifact_id=artifact_id,
                    weights_digest=digest,
                    base_model_revision=revision,
                    created_by="seed",
                    **kind,
                )
            )
        # an adapter version recorded on the base artifact itself is not a weights version
        session.add(
            ModelVersion(
                id=uuid.uuid4(),
                organization_id=three.org,
                project_id=three.project,
                version_number=20,
                import_kind="adapter",
                origin="imported_adapter",
                adapter_only=True,
                trainable_artifact_id=three.base,
                weights_digest=BASE_DIGEST,
                base_model_revision=REVISION,
                created_by="seed",
            )
        )
        session.commit()
    third = run(three, FakeS3())
    check(
        "D21 versions on another artifact, digest, revision, project or kind are not parents",
        third.created and third.parent_model_version_id == three.parents[0],
    )

    # The license revoked between the upload and the transaction: objects stay, no row.
    four = world.scene()

    class RevokingS3(FakeS3):
        def put_object(self, bucket: str, key: str, body: bytes, **more: Any) -> dict[str, str]:
            if key.endswith("/manifest.json"):
                with world.factory() as session:
                    row = session.get(TrainableArtifact, four.base)
                    assert row is not None
                    row.license_accepted_by, row.license_accepted_at = None, None
                    session.commit()
            return super().put_object(bucket, key, body, **more)

    refused(
        "D22 a base license revoked after the upload, before the transaction",
        four,
        "license_not_accepted",
        "base_license_not_accepted_or_revoked",
        uploads=6,
        s3=RevokingS3(),
    )

    # The same package registered under another project of the organization.
    five = world.scene()
    first = run(five, FakeS3())
    elsewhere = uuid.uuid4()
    with world.factory() as session:
        session.execute(text("INSERT INTO projects (id) VALUES (:i)"), {"i": elsewhere.hex})
        session.add(
            ModelVersion(
                id=uuid.uuid4(),
                organization_id=five.org,
                project_id=elsewhere,
                version_number=1,
                import_kind="full_weight",
                origin="imported_weights",
                trainable_artifact_id=five.base,
                weights_digest=BASE_DIGEST,
                base_model_revision=REVISION,
                adapter_only=False,
                created_by="seed",
            )
        )
        session.commit()
    refused(
        "D23 the same package offered for another project",
        five,
        "package_registered_elsewhere",
        "package_belongs_to_another_project",
        uploads=6,
        project_id=elsewhere,
    )
    check(
        "D23b ...and the first registration is untouched",
        run(five, FakeS3()) == dataclasses.replace(first, created=False),
    )

    # The pieces called directly.
    six = world.scene()
    built = fp.build_adapter_package(job, job / "output", refs(six), training_config_sha256=config)
    stored = store_package(store, built, organization_id=six.org, client=FakeS3())
    expect(
        "D24 a stored package that is not this package",
        lambda: apr.register_adapter_version(
            world.factory,
            organization_id=six.org,
            project_id=six.project,
            package=built,
            stored=dataclasses.replace(stored, manifest_sha256="0" * 64),
            actor=ACTOR,
        ),
        "package_invalid",
        "stored_package_is_not_this_package",
    )
    check("D24b ...registers nothing", world.count(ModelVersion, six.org) == 1)
    apr.check_registrable(
        world.factory, organization_id=six.org, project_id=six.project, package=built
    )
    check(
        "D25 check_registrable accepts what register_adapter_version will, and writes nothing",
        world.count(ModelVersion, six.org) == 1 and world.count(TrainableArtifact, six.org) == 1,
    )
    expect(
        "D26 check_registrable refuses a project that is not the organization's",
        lambda: apr.check_registrable(
            world.factory, organization_id=six.org, project_id=uuid.uuid4(), package=built
        ),
        "project_not_found",
        "project_is_not_this_organizations",
    )
    for label, uri in (
        (
            "under another organization's prefix",
            stored.manifest_uri.replace(str(six.org), str(OTHER)),
        ),
        (
            "of another package",
            stored.manifest_uri.replace(str(stored.package_id), str(uuid.uuid4())),
        ),
        (
            "that is not the manifest",
            stored.manifest_uri.replace("manifest.json", "tokenizer.json"),
        ),
    ):
        expect(
            f"D28 a stored package whose URI is {label}",
            functools.partial(
                apr.register_adapter_version,
                world.factory,
                organization_id=six.org,
                project_id=six.project,
                package=built,
                stored=dataclasses.replace(stored, manifest_uri=uri),
                actor=ACTOR,
            ),
            "package_invalid",
            "stored_package_is_not_this_package",
        )
    for label, kwargs in (
        (
            "an organization id that is not a UUID",
            {"organization_id": str(six.org), "project_id": six.project},
        ),
        (
            "a project id that is not a UUID",
            {"organization_id": six.org, "project_id": str(six.project)},
        ),
    ):
        expect(
            f"D29 {label}",
            functools.partial(
                register_version, world.factory, package=built, stored=stored, actor=ACTOR, **kwargs
            ),
            "package_invalid",
            "organization_or_project_is_not_a_uuid",
        )
    expect(
        "D30 a hand-made package offered for registration",
        functools.partial(
            apr.register_adapter_version,
            world.factory,
            organization_id=six.org,
            project_id=six.project,
            package=dataclasses.replace(built, weights_digest="sha256:" + "0" * 64),
            stored=stored,
            actor=ACTOR,
        ),
        "package_invalid",
        "package_is_not_a_built_package",
    )
    check("D30b none of those registered anything", world.count(ModelVersion, six.org) == 1)

    # Rows already at this package's manifest URI that are not this package's.
    for label, squat in (
        ("an adapter version with another digest", {"weights_digest": "sha256:" + "c" * 64}),
        ("a version that is not factory_trained", {"origin": "imported_adapter"}),
        ("a version on another parent", {"parent_model_version_id": uuid.uuid4()}),
        ("an artifact row that is not private_s3", {"source_type": "huggingface"}),
        ("an artifact row with another digest", {"artifact_digest": "sha256:" + "d" * 64}),
    ):
        seven = world.scene()
        mine = fp.build_adapter_package(
            job, job / "output", refs(seven), training_config_sha256=config
        )
        there = store_package(store, mine, organization_id=seven.org, client=FakeS3())
        squatter = uuid.uuid4()
        with world.factory() as session:
            session.add(
                TrainableArtifact(
                    id=squatter,
                    organization_id=seven.org,
                    display_name="squatter",
                    source_type=squat.get("source_type", "private_s3"),
                    source_uri=there.manifest_uri if "source_type" not in squat else "acme/x",
                    model_family="llama",
                    base_model_revision=REVISION,
                    weights_digest=squat.get("artifact_digest", mine.weights_digest),
                    license_id="apache-2.0",
                    license_accepted_by="x",
                    license_accepted_at=seven.at,
                    trust_remote_code_allowed=False,
                    required_python_packages_json=[],
                    minimum_gpu_profile_json={},
                    status="ready",
                )
            )
            if "source_type" in squat:  # the URI column is validated per source type: set it raw
                session.flush()
                session.execute(
                    text("UPDATE trainable_artifacts SET source_uri = :u WHERE id = :i"),
                    {"u": there.manifest_uri, "i": squatter.hex},
                )
            session.add(
                ModelVersion(
                    id=uuid.uuid4(),
                    organization_id=seven.org,
                    project_id=seven.project,
                    version_number=7,
                    import_kind="adapter",
                    origin=squat.get("origin", "factory_trained"),
                    adapter_only=True,
                    trainable_artifact_id=squatter,
                    weights_digest=squat.get("weights_digest", mine.weights_digest),
                    base_model_revision=REVISION,
                    parent_model_version_id=squat.get("parent_model_version_id", seven.parents[0]),
                    created_by="seed",
                )
            )
            session.commit()
        refused(
            f"D31 rows at the manifest URI that are {label}",
            seven,
            "package_conflict",
            "rows_at_this_manifest_are_not_this_package",
            uploads=6,
        )

    # Rows the database refuses (a concurrent registration) are a typed refusal with its record.
    eight = world.scene()
    saved = apr_any._register

    def refusing(*_args: Any, **_kwargs: Any) -> Any:
        raise IntegrityError("INSERT", {}, Exception("duplicate key"))

    apr_any._register = refusing
    try:
        refused(
            "D32 rows the database refuses",
            eight,
            "package_conflict",
            "database_refused_the_rows",
            uploads=6,
        )
    finally:
        apr_any._register = saved

    check(
        "D27 every declared refusal code is one the module can give",
        set(apr.REGISTRATION_ERROR_CODES)
        == {
            "artifact_changed_since_publication",
            "base_ambiguous",
            "base_unresolved",
            "license_differs_from_base",
            "license_not_accepted",
            "package_conflict",
            "package_invalid",
            "package_registered_elsewhere",
            "package_storage_unavailable",
            "package_too_large",
            "package_verify_failed",
            "project_not_found",
        },
    )


def main() -> None:
    try:
        storage_suite()
        config_suite()
        registration_suite()
    except BaseException:
        print("\n".join(FAILURES))
        raise
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
