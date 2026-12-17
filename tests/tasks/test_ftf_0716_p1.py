#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0716-P1 -- the registered adapter package materialised under an approved serving root.

Run: `uv run --no-sync python3 tests/tasks/test_ftf_0716_p1.py` (needs the `axolotl` extra: the
package is FTF-0715-P1's, built from a publication the real supervisor wrote; it is stored with
FTF-0715-P2's writer in the in-memory S3 stand-in that enforces SSE-C). The real SeaweedFS and
PostgreSQL are tests/integration/test_ftf_0716_p1_materialise.py.

- L: `materialised_location` maps exactly the canonical package manifest URI.
- M: `materialise_adapter_package`: the copy resolves to the registered digest; idempotent; never
  overwrites; a stored object or manifest changed after registration is refused (the read-side
  check behind FTF-0715's immutability); nothing half-written; two concurrent materialisations
  leave one verified tree.
- G: the serving gate's local copy (`serving_deployment_store._local_copy`): a factory package
  only with its verified copy under exactly one approved root, digest re-checked at approval.
- C: a copy changed on disk after approval is caught by the serving compiler's own re-verify.
- V/X: `materialise_version` and `training-job materialise` (registry read under the tenant,
  roots, audit events, typed outcomes).
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import importlib.util
import io
import json
import os
import shutil
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "ftf_0715_p2_task", ROOT / "tests" / "tasks" / "test_ftf_0715_p2.py"
)
assert _spec is not None and _spec.loader is not None
p2: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_0715_p2_task"] = p2
_spec.loader.exec_module(p2)  # helpers only; its suites do not run
p1: Any = p2.p1

# Imported by name so the mutation gate runs this file against mutants of the modules it proves.
from workers.deploy.adapters.vllm_adapter import serving_config_compiler as scc  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training import adapter_package_registration as apr  # noqa: E402
from workers.training import artifact_reload_inference as ari  # noqa: E402
from workers.training import final_adapter_packaging as fp  # noqa: E402

import app.serving.serving_deployment_store as sds  # noqa: E402
from app.artifacts import adapter_package_identity as api  # noqa: E402
from app.artifacts.artifact_crud import ActorInfo  # noqa: E402
from app.artifacts.local_artifact_resolver import resolve_local_artifact  # noqa: E402

CID = "FTF-0716-P1"
FAILURES: list[str] = []
ORG = uuid.UUID("aaaaaaaa-1111-4111-8111-111111111111")
OTHER_ORG = uuid.UUID("cccccccc-3333-4333-8333-333333333333")


def check(description: str, condition: object) -> None:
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


@dataclasses.dataclass
class Stored:
    s3: Any
    storage: apr.PackageStorage
    manifest_uri: str
    weights_digest: str
    files: dict[str, bytes]
    package_id: uuid.UUID


def stored_package(org: uuid.UUID = ORG) -> Stored:
    """A real FTF-0715 package stored for `org` in the SSE-C stand-in."""
    _job, package = p2.built_package()
    s3 = p2.FakeS3()
    storage = p2.storage()
    stored = apr.store_adapter_package(storage, package, organization_id=org, client=s3)
    return Stored(
        s3,
        storage,
        stored.manifest_uri,
        package.weights_digest,
        {f.name: Path(f.path).read_bytes() for f in package.files},
        stored.package_id,
    )


def scratch(prefix: str) -> Path:
    return p1.scratch(f"0716-{prefix}")


def materialise(world: Stored, root: Path, **over: Any) -> ari.MaterialisedAdapter:
    kwargs: dict[str, Any] = {
        "organization_id": ORG,
        "manifest_uri": world.manifest_uri,
        "weights_digest": world.weights_digest,
        "approved_root": root,
        "client": world.s3,
    }
    kwargs.update(over)
    return ari.materialise_adapter_package(world.storage, **kwargs)


def tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


# -- L ------------------------------------------------------------------------------------------


def location_suite() -> None:
    pkg = uuid.uuid4()
    uri = f"s3://sovra-training/organizations/{ORG}/adapter-packages/{pkg}/manifest.json"
    check(
        "L1 the canonical manifest URI maps to adapter-packages/<org>/<package>",
        api.materialised_location(uri) == f"adapter-packages/{ORG}/{pkg}",
    )
    for label, value in (
        ("another file than the manifest", uri.replace("manifest.json", "adapter_config.json")),
        ("another resource", uri.replace("adapter-packages", "artifacts")),
        ("no organizations segment", uri.replace("organizations/", "orgs/")),
        ("an organization that is not a uuid", uri.replace(str(ORG), "acme")),
        ("a package id that is not canonical", uri.replace(str(pkg), str(pkg).upper())),
        ("a deeper key", uri.replace("/manifest.json", "/x/manifest.json")),
        ("no scheme", uri.removeprefix("s3://")),
        ("not text", None),
    ):
        check(f"L2 {label}: no location", api.materialised_location(value) is None)


# -- M ------------------------------------------------------------------------------------------


def materialise_suite() -> None:
    world = stored_package()
    root = scratch("root")
    done = materialise(world, root)
    location = f"adapter-packages/{ORG}/{world.package_id}"
    destination = root / location
    check(
        f"M1 the package is copied to its location, written ({done})",
        done.written is True
        and done.location == location
        and done.approved_root == root.resolve()
        and done.weights_digest == world.weights_digest
        and sorted(name for name, _s, _h in done.files) == sorted(fp.PACKAGED_FILES),
    )
    check(
        "M2 the copy holds exactly the stored bytes, mode 0o640, nothing else beside it",
        {p.name: p.read_bytes() for p in destination.iterdir()} == world.files
        and all((p.stat().st_mode & 0o777) == 0o640 for p in destination.iterdir())
        and sorted(p.name for p in destination.parent.iterdir()) == [str(world.package_id)],
    )
    resolved = resolve_local_artifact(root, location)
    check(
        "M3 serving's own resolver gives the registered digest",
        f"sha256:{resolved.manifest_sha256}" == world.weights_digest,
    )
    stamps = {p.name: p.stat().st_mtime_ns for p in destination.iterdir()}
    gets = len(world.s3.calls)
    again = materialise(world, root)
    check(
        "M4 again: the same copy, verified and reused, nothing rewritten, no object read",
        again.written is False
        and {p.name: p.stat().st_mtime_ns for p in destination.iterdir()} == stamps
        and sum(1 for c in world.s3.calls[gets:] if c[2].endswith("manifest.json")) == 1
        and len(world.s3.calls) == gets + 1,
    )
    (destination / "adapter_config.json").write_bytes(b"{}")
    expect(
        "M5 a different copy already at the location is never overwritten",
        functools.partial(materialise, world, root),
        "materialised_copy_differs",
        "destination_is_not_this_package",
    )
    check("M5 ...and stays as it was", (destination / "adapter_config.json").read_bytes() == b"{}")
    _refusals()
    _concurrency()


def _tampered(change: Callable[[Stored], object]) -> tuple[Stored, Path]:
    world = stored_package()
    change(world)
    return world, scratch("t")


def _set_object(world: Stored, name: str, body: bytes) -> None:
    key = world.manifest_uri[len(f"s3://{world.storage.bucket}/") :].replace("manifest.json", name)
    _old, sse = world.s3.objects[(world.storage.bucket, key)]
    world.s3.objects[(world.storage.bucket, key)] = (body, sse)


def _refusals() -> None:
    cases: list[tuple[str, Callable[[Stored], object], dict[str, Any], str, str]] = [
        (
            "a stored adapter file changed after registration",
            lambda w: _set_object(w, "adapter_model.safetensors", b"x" * 64),
            {},
            "package_verify_failed",
            "stored_object_differs_from_manifest",
        ),
        (
            "a stored file of the same size, other bytes",
            lambda w: _set_object(
                w, "chat_template.jinja", bytes(len(w.files["chat_template.jinja"]))
            ),
            {},
            "package_verify_failed",
            "stored_object_differs_from_manifest",
        ),
        (
            "a stored manifest edited",
            lambda w: _set_object(w, "manifest.json", _s3_manifest(w) + b" "),
            {},
            "package_verify_failed",
            "stored_manifest_is_not_this_package",
        ),
        (
            "a manifest that is not JSON",
            lambda w: _set_object(w, "manifest.json", b"{"),
            {},
            "package_verify_failed",
            "stored_manifest_unreadable",
        ),
        (
            "another version's digest",
            lambda w: None,
            {"weights_digest": "sha256:" + "f" * 64},
            "package_verify_failed",
            "package_is_not_the_registered_version",
        ),
        (
            "another organization's package",
            lambda w: None,
            {"organization_id": OTHER_ORG},
            "package_invalid",
            "not_this_organizations_adapter_package",
        ),
        (
            "a URI that is not a package manifest",
            lambda w: None,
            {"manifest_uri": "s3://sovra-training/organizations/x/artifacts/y/manifest.json"},
            "package_invalid",
            "not_this_organizations_adapter_package",
        ),
    ]
    for label, change, over, code, reason in cases:
        world, root = _tampered(change)
        expect(
            f"M6 {label}",
            functools.partial(materialise, world, root, **over),
            code,
            reason,
        )
        check(f"M6 {label}: nothing at all under the root ({tree(root)})", tree(root) in ([],
              ["adapter-packages", f"adapter-packages/{ORG}"]))  # fmt: skip
    world = stored_package()
    world.s3.fail = "get"
    root = scratch("unavail")
    expect(
        "M7 a store that refuses the read",
        functools.partial(materialise, world, root),
        "package_storage_unavailable",
        "object_store_refused_the_read",
    )
    world = stored_package()
    missing = scratch("gone") / "missing"
    expect(
        "M8 a root that does not exist",
        functools.partial(materialise, world, missing),
        "approved_root_unusable",
        "root_is_not_a_plain_directory",
    )
    link = scratch("link") / "root"
    link.symlink_to(scratch("target"), target_is_directory=True)
    expect(
        "M8 a root that is a symbolic link",
        functools.partial(materialise, world, link),
        "approved_root_unusable",
        "root_is_not_a_plain_directory",
    )


def _s3_manifest(world: Stored) -> bytes:
    key = world.manifest_uri[len(f"s3://{world.storage.bucket}/") :]
    return bytes(world.s3.objects[(world.storage.bucket, key)][0])


def _concurrency() -> None:
    """Two materialisations of one version: one rename wins, the other verifies and keeps no
    staging tree; the destination is never partial."""
    world = stored_package()
    root = scratch("race")
    rename = os.rename
    seen: list[str] = []

    def racing(source: Any, target: Any) -> None:
        # the other writer completes first, right before this one renames
        if not seen:
            seen.append("raced")
            ari_any: Any = ari
            ari_any.os.rename = rename
            materialise(world, root)
        rename(source, target)

    ari_any: Any = ari
    ari_any.os.rename = racing
    try:
        loser = materialise(world, root)
    finally:
        ari_any.os.rename = rename
    destination = root / f"adapter-packages/{ORG}/{world.package_id}"
    check(
        f"R1 the writer that lost the rename verifies the winner's copy ({loser.written})",
        loser.written is False
        and ari.verify_materialised_copy(root.resolve(), loser.location, world.weights_digest),
    )
    check(
        f"R2 no staging tree is left ({tree(root)})",
        not any(".staging-" in name for name in tree(root)),
    )
    results: list[object] = []
    world2 = stored_package()
    root2 = scratch("threads")

    def run() -> None:
        try:
            results.append(materialise(world2, root2).written)
        except ari.MaterialiseError as exc:
            results.append(exc.code)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check(
        f"R3 four concurrent materialisations: exactly one wrote, the others verified ({results})",
        sorted(map(str, results)) == ["False", "False", "False", "True"]
        and not any(".staging-" in name for name in tree(root2)),
    )
    del destination
    _escape_and_rename()


def _escape_and_rename() -> None:
    """Review round 1: no write leaves the root through a symlinked level; a rename that fails
    is never reported as materialised; the check after the write removes a copy that does not
    resolve to the digest."""
    world = stored_package()
    for level in ("adapter-packages", f"adapter-packages/{ORG}"):
        root, outside = scratch("escape"), scratch("outside")
        (root / level).parent.mkdir(parents=True, exist_ok=True)
        (root / level).symlink_to(outside, target_is_directory=True)
        expect(
            f"S1 a symlinked level under the root ({level}) is refused before anything is read",
            functools.partial(materialise, world, root),
            "approved_root_unusable",
            "a_level_under_the_root_is_not_a_plain_directory",
        )
        check(f"S1 ...and nothing was written outside the root ({level})", tree(outside) == [])
    root = scratch("file-level")
    (root / "adapter-packages").write_bytes(b"")
    expect(
        "S2 a file where a level should be is refused",
        functools.partial(materialise, world, root),
        "approved_root_unusable",
        "a_level_under_the_root_is_not_a_plain_directory",
    )
    rename = os.rename
    ari_any: Any = ari

    def failing(source: Any, target: Any) -> None:
        raise PermissionError("rename refused")

    root = scratch("rename-fails")
    ari_any.os.rename = failing
    try:
        expect(
            "S3 a rename that fails with no copy at the destination is refused, never materialised",
            functools.partial(materialise, world, root),
            "approved_root_unusable",
            "copy_not_renamed",
        )
    finally:
        ari_any.os.rename = rename
    check(
        f"S3 ...and neither a destination nor a staging tree is left ({tree(root)})",
        tree(root) == ["adapter-packages", f"adapter-packages/{ORG}"],
    )
    root = scratch("rename-other")

    def planted(source: Any, target: Any) -> None:
        Path(target).mkdir()
        (Path(target) / "adapter_config.json").write_bytes(b"{}")
        raise OSError("destination exists")

    ari_any.os.rename = planted
    try:
        expect(
            "S4 a rename lost to a different tree is refused, the loser verifies",
            functools.partial(materialise, world, root),
            "materialised_copy_differs",
            "destination_is_not_this_package",
        )
    finally:
        ari_any.os.rename = rename
    real_mkdir = Path.mkdir

    def refusing(prefix: str) -> Callable[..., None]:
        def mkdir(self: Path, *args: Any, **kwargs: Any) -> None:
            if self.name.startswith(prefix):
                raise PermissionError(13, "Permission denied")
            real_mkdir(self, *args, **kwargs)

        return mkdir

    for label, prefix in (("a level", "adapter-packages"), ("the staging tree", ".staging-")):
        root = scratch("unwritable")
        path_any: Any = Path
        path_any.mkdir = refusing(prefix)
        try:
            expect(
                f"S7 a root where {label} cannot be made is not writable",
                functools.partial(materialise, world, root),
                "approved_root_unusable",
                "root_is_not_writable",
            )
        finally:
            path_any.mkdir = real_mkdir

    class _FilesRefused:
        """The SSE-C stand-in, refusing every read but the manifest's."""

        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def get_object(self, bucket: str, key: str, **kwargs: Any) -> Any:
            if not key.endswith("/manifest.json"):
                raise OSError("connection reset")
            return self.inner.get_object(bucket, key, **kwargs)

    root = scratch("files-refused")
    expect(
        "S9 the store refusing a file read (after the manifest) is package_storage_unavailable",
        functools.partial(materialise, world, root, client=_FilesRefused(world.s3)),
        "package_storage_unavailable",
        "object_store_refused_a_file_read",
    )
    check(
        f"S9 ...and nothing is written ({tree(root)})",
        not (root / f"adapter-packages/{ORG}/{world.package_id}").exists(),
    )
    root = scratch("disk-full")
    write_tree0 = ari._write_tree

    def full(directory: Path, bodies: list[tuple[str, bytes]]) -> None:
        raise OSError(28, "No space left on device")

    ari_any._write_tree = full
    try:
        expect(
            "S6 a write that fails (disk full) is a typed refusal",
            functools.partial(materialise, world, root),
            "approved_root_unusable",
            "copy_not_written",
        )
    finally:
        ari_any._write_tree = write_tree0
    check(
        f"S6 ...and no staging tree is left ({tree(root)})",
        not any(".staging-" in name for name in tree(root)),
    )
    root = scratch("bad-write")
    write_tree = ari._write_tree

    def corrupting(directory: Path, bodies: list[tuple[str, bytes]]) -> None:
        write_tree(
            directory, [(n, b + b" " if n == "adapter_config.json" else b) for n, b in bodies]
        )

    ari_any._write_tree = corrupting
    try:
        expect(
            "S5 a written copy that does not resolve to the digest is refused",
            functools.partial(materialise, world, root),
            "package_verify_failed",
            "copy_does_not_resolve_to_the_digest",
        )
    finally:
        ari_any._write_tree = write_tree
    check(
        f"S5 ...and that copy is removed ({tree(root)})",
        not (root / f"adapter-packages/{ORG}/{world.package_id}").exists(),
    )


# -- G / C --------------------------------------------------------------------------------------


@dataclasses.dataclass
class _Row:
    source_type: str
    source_uri: str
    weights_digest: str | None = None


@dataclasses.dataclass
class _Version:
    origin: str
    weights_digest: str


def gate_suite() -> None:
    world = stored_package()
    root = scratch("gate")
    done = materialise(world, root)
    other = scratch("other")
    artifact: Any = _Row("private_s3", world.manifest_uri, world.weights_digest)
    imported: Any = _Version("imported_weights", world.weights_digest)
    version: Any = _Version("factory_trained", world.weights_digest)
    check(
        "G1 a factory package with its verified copy under one approved root: served from it",
        sds._local_copy(version, artifact, (other, root)) == done.location,
    )
    local: Any = _Row("local_filesystem", "models/imported-adapter")
    check(
        "G2 a local_filesystem adapter is still served from its own source_uri",
        sds._local_copy(version, local, ()) == "models/imported-adapter",
    )
    for label, ver, row, roots in (
        ("no approved root", version, artifact, ()),
        ("its copy under no approved root", version, artifact, (other,)),
        (
            "a copy under two approved roots",
            version,
            artifact,
            (root, _copy_tree(root, done.location)),
        ),
        ("not factory-trained", imported, artifact, (root,)),
        ("another digest", _Version("factory_trained", "sha256:" + "f" * 64), artifact, (root,)),
        ("a private_s3 source that is not a package", version,
         _Row("private_s3", "s3://b/organizations/x/artifacts/y/m.json"), (root,)),
        ("another source type", version, _Row("huggingface", world.manifest_uri), (root,)),
        ("a source type in another case", version,
         _Row("PRIVATE_S3 ", world.manifest_uri, world.weights_digest), (root,)),
        ("an origin in another case", _Version(" Factory_Trained", world.weights_digest),
         artifact, (root,)),
    ):  # fmt: skip
        loose: Any = sds._local_copy
        check(f"G3 {label}: not served", loose(ver, row, roots) is None)
    (root / done.location / "chat_template.jinja").write_bytes(b"changed after materialise")
    check(
        "G4 a copy changed on disk before approval: the digest re-check at approval refuses it",
        sds._local_copy(version, artifact, (root,)) is None,
    )
    world_b = stored_package()
    root_b = scratch("gate-redigest")
    copy_b = materialise(world_b, root_b)
    (root_b / copy_b.location / "adapter_config.json").write_bytes(b'{"r": 64}')
    redigested = f"sha256:{resolve_local_artifact(root_b, copy_b.location).manifest_sha256}"
    row_b: Any = _Row("private_s3", world_b.manifest_uri, redigested)
    version_b: Any = _Version("factory_trained", world_b.weights_digest)
    check(
        "G5 a changed copy whose artifact row was re-digested to match it: refused, the version's "
        "digest (immutable) is the one approval checks, never the artifact row's",
        sds._local_copy(version_b, row_b, (root_b,)) is None,
    )
    world_c = stored_package()
    root_c = scratch("gate-unreadable")
    copy_c = materialise(world_c, root_c)
    moved = scratch("gate-moved") / "chat_template.jinja"
    (root_c / copy_c.location / "chat_template.jinja").rename(moved)
    (root_c / copy_c.location / "chat_template.jinja").symlink_to(moved)
    version_c: Any = _Version("factory_trained", world_c.weights_digest)
    row_c: Any = _Row("private_s3", world_c.manifest_uri, world_c.weights_digest)
    check(
        "G6 a copy the resolver refuses (a file is a symlink, same bytes): not served",
        sds._local_copy(version_c, row_c, (root_c,)) is None,
    )
    deploy_suite()
    compile_suite()


def deploy_suite() -> None:
    """The live `deploy serving start` builds its serving store with the host's approved roots
    (without them every factory package is refused)."""
    import workers.deploy.__main__ as deploy
    from workers.deploy import serving_store_binding as ssb

    roots = (scratch("d-root-a"), scratch("d-root-b"))
    seen: list[Any] = []

    class _Stop(Exception):
        pass

    def recording(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("approved_roots"))
        raise _Stop

    env = {
        "SOVRA_SERVING_PROVIDER": "local_nvidia",
        "SOVRA_SERVING_APPROVED_ROOTS": os.pathsep.join(str(r) for r in roots),
        "SOVRA_SERVING_RUN_DIR": str(scratch("d-run")),
        "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
        "SOVRA_SERVING_PORT": "8000",
        "SOVRA_SERVING_HEALTH_PORT": "8001",
        "SOVRA_SERVING_ENGINE_PORT": "8002",
        "SOVRA_SERVING_API_KEY_REF": "openbao://x",
        "SOVRA_SERVING_MIN_VRAM_GB": "1",
    }
    argv = [
        "serving", "start", "--organization-id", str(ORG), "--project-id", str(uuid.uuid4()),
        "--model-version-id", str(uuid.uuid4()), "--deployment-key", "k", "--config", "{}",
    ]  # fmt: skip
    real = ssb.SqlServingStore.from_environment
    ssb_any: Any = ssb.SqlServingStore
    ssb_any.from_environment = recording
    try:
        deploy.main(argv, env)
    except _Stop:
        pass
    finally:
        ssb_any.from_environment = real
    check(
        f"D1 deploy serving start builds its store with the host's approved roots ({seen})",
        seen == [roots],
    )


def _copy_tree(root: Path, location: str) -> Path:
    twin = scratch("twin")
    shutil.copytree(root / location, twin / location)
    return twin


def compile_suite() -> None:
    world = stored_package()
    root = scratch("compile")
    done = materialise(world, root)
    declaration = scc.ServingDeclaration(
        bind_host="127.0.0.1",
        ports=(8000,),
        api_key_secret_ref="openbao://x",
        approved_roots=(root,),
    )
    ref = scc.ApprovedAdapterRef(
        name="tone",
        organization_id=str(ORG),
        project_id=str(uuid.uuid4()),
        model_version_id=str(uuid.uuid4()),
        approved_root=root,
        source_uri=done.location,
        registry_weights_digest=world.weights_digest,
        base_weights_digest="sha256:" + "a" * 64,
    )
    check(
        "C1 the serving compiler re-resolves the approved copy to the registered digest",
        scc._verified_directory(ref, declaration) == root.resolve() / done.location,
    )
    (root / done.location / "adapter_config.json").write_bytes(b'{"r": 8}')
    expect(
        "C2 a copy whose files changed after approval is refused at compile time",
        functools.partial(scc._verified_directory, ref, declaration),
        "artifact_digest_mismatch",
        "recomputed_digest_differs_from_registry",
    )


# -- V / X: the version entry and the command -----------------------------------------------------


@contextlib.contextmanager
def registry(world_db: Any) -> Iterator[None]:
    """The P2 registry stand-in (SQLite): the tenant session and the two readers stood in with
    lookups that keep the organization and project filter (row-level security itself is the
    PostgreSQL proof's, tests/integration/test_ftf_0716_p1_materialise.py)."""
    from app.artifacts.artifact_crud import ArtifactNotFoundError
    from app.artifacts.artifact_schema import TrainableArtifact
    from app.model_versions.model_version_crud import ModelVersionNotFoundError
    from app.model_versions.model_version_schema import ModelVersion

    def get_version(session: Any, context: Any, project_id: Any, version_id: Any) -> Any:
        row = session.get(ModelVersion, version_id)
        if row is None or (row.organization_id, row.project_id) != (
            context.organization_id,
            project_id,
        ):
            raise ModelVersionNotFoundError(str(version_id))
        return row

    def get_artifact(session: Any, context: Any, artifact_id: Any) -> Any:
        row = session.get(TrainableArtifact, artifact_id)
        if row is None or row.organization_id != context.organization_id:
            raise ArtifactNotFoundError(str(artifact_id))
        return row

    names = ("tenant_scoped_session_for", "get_model_version", "get_artifact")
    saved = tuple(getattr(ari, n) for n in names)
    ari_any: Any = ari
    ari_any.tenant_scoped_session_for = world_db.tenant_session
    ari_any.get_model_version = get_version
    ari_any.get_artifact = get_artifact
    try:
        yield
    finally:
        for name, value in zip(names, saved, strict=True):
            setattr(ari_any, name, value)


def _registered(db: Any) -> tuple[Any, Stored, uuid.UUID, uuid.UUID]:
    """A real package registered in the P2 registry stand-in: (scene, stored, project, version)."""
    where = db.scene()
    compiled, job = p1.published_job()
    refs = p1.base_refs(job, trainable_artifact_id=str(where.base), weights_digest=p2.BASE_DIGEST)
    package = fp.build_adapter_package(
        job, job / "output", refs, training_config_sha256=compiled.training_config_sha256
    )
    s3 = p2.FakeS3()
    storage = p2.storage()
    saved = (apr.tenant_scoped_session_for, apr._next_version_number)
    apr_any: Any = apr
    apr_any.tenant_scoped_session_for = db.tenant_session
    apr_any._next_version_number = db.next_version
    try:
        stored = apr.store_adapter_package(storage, package, organization_id=where.org, client=s3)
        version = apr.register_adapter_version(
            db.factory,
            organization_id=where.org,
            project_id=where.project,
            package=package,
            stored=stored,
            actor=p2.ACTOR,
        )
    finally:
        apr_any.tenant_scoped_session_for, apr_any._next_version_number = saved
    world = Stored(
        s3, storage, stored.manifest_uri, package.weights_digest,
        {f.name: Path(f.path).read_bytes() for f in package.files}, stored.package_id,
    )  # fmt: skip
    return where, world, where.project, version.model_version_id


ACTOR = ActorInfo(actor_type="worker", actor_id="training-worker", request_id="req-0716")


def version_suite() -> None:
    db = p2.World()
    where, world, project, version = _registered(db)
    root, other = scratch("v-root"), scratch("v-other")

    def run(**over: Any) -> ari.MaterialisedAdapter:
        kwargs: dict[str, Any] = {
            "organization_id": where.org,
            "project_id": project,
            "model_version_id": version,
            "approved_root": root,
            "serving_roots": (root, other),
            "actor": ACTOR,
            "client": world.s3,
        }
        kwargs.update(over)
        return ari.materialise_version(db.factory, world.storage, **kwargs)

    with registry(db):
        done = run()
        events = db.audits(where.org, ari.AUDIT_MATERIALISED)
        check(
            f"V1 a registered factory version is materialised and audited by the worker ({done})",
            done.written is True
            and len(events) == 1
            and events[0].actor_id == "training-worker"
            and events[0].details_json.get("location") == done.location
            and events[0].details_json.get("written") is True,
        )
        for label, over, code, reason in (
            ("a root that is not a serving root", {"approved_root": scratch("x")},
             "approved_root_not_a_serving_root", "root_is_not_configured"),
            ("a version that does not exist", {"model_version_id": uuid.uuid4()},
             "not_a_factory_adapter", "no_factory_adapter_package_version"),
            ("another organization's version", {"organization_id": OTHER_ORG},
             "not_a_factory_adapter", "no_factory_adapter_package_version"),
            ("the base version (not an adapter)", {"model_version_id": where.parents[0]},
             "not_a_factory_adapter", "no_factory_adapter_package_version"),
        ):  # fmt: skip
            failed = len(db.audits(where.org, ari.AUDIT_MATERIALISE_FAILED))
            expect(f"V2 {label}", functools.partial(run, **over), code, reason)
            if over.get("organization_id") is None:
                after = db.audits(where.org, ari.AUDIT_MATERIALISE_FAILED)
                check(
                    f"V2 {label}: one materialise_failed audit event with the code",
                    len(after) == failed + 1 and after[-1].details_json.get("failure_code") == code,
                )
        real_audit = ari._audit

        def unwritable(*args: Any, **kwargs: Any) -> None:
            from sqlalchemy.exc import OperationalError

            raise OperationalError("INSERT", {}, Exception("database gone"))

        ari_any: Any = ari
        get_version = ari.get_model_version

        def unreachable(*args: Any, **kwargs: Any) -> Any:
            from sqlalchemy.exc import OperationalError

            raise OperationalError("SELECT", {}, Exception("database gone"))

        ari_any.get_model_version = unreachable
        try:
            expect(
                "V7 the registry unreachable is a typed refusal",
                run,
                "registry_unavailable",
                "registry_read_failed",
            )
        finally:
            ari_any.get_model_version = get_version
        ari_any._audit = unwritable
        try:
            expect(
                "V4 a refusal whose audit the database will not take is still the refusal",
                functools.partial(run, approved_root=scratch("x")),
                "approved_root_not_a_serving_root",
                "root_is_not_configured",
            )
            expect(
                "V5 a success whose audit is not written is not reported done",
                run,
                "registry_unavailable",
                "audit_event_not_written",
            )
        finally:
            ari_any._audit = real_audit
        shutil.copytree(root / done.location, other / done.location)
        expect(
            "V3 a copy under another serving root makes it ambiguous",
            functools.partial(run, approved_root=other, serving_roots=(other, root)),
            "materialised_copy_ambiguous",
            "copy_under_another_root",
        )
    command_suite(db, where, world, project, version)
    redigested_suite()


def redigested_suite() -> None:
    """FTF-0715's certification condition: the digest materialisation binds to is the version's
    (`model_versions`, immutable to the app role), never the artifact row's (sovra_app may UPDATE
    it). A copy changed on disk whose artifact row was re-digested to match it is refused, and
    nothing is read or written."""
    from app.artifacts.artifact_schema import TrainableArtifact
    from app.model_versions.model_version_schema import ModelVersion

    db = p2.World()
    where, world, project, version = _registered(db)
    root = scratch("v6-root")
    with registry(db):
        done = ari.materialise_version(
            db.factory, world.storage, organization_id=where.org, project_id=project,
            model_version_id=version, approved_root=root, serving_roots=(root,), actor=ACTOR,
            client=world.s3,
        )  # fmt: skip
        changed = root / done.location / "adapter_config.json"
        changed.write_bytes(b'{"r": 64}')
        redigested = f"sha256:{resolve_local_artifact(root, done.location).manifest_sha256}"
        with db.factory() as session:
            row = session.get(ModelVersion, version)
            artifact = session.get(TrainableArtifact, row.trainable_artifact_id)
            artifact.weights_digest = redigested
            session.commit()
        before = tree(root)
        expect(
            "V6 a changed copy whose artifact row was re-digested to match it is refused against "
            "the version's digest",
            functools.partial(
                ari.materialise_version,
                db.factory,
                world.storage,
                organization_id=where.org,
                project_id=project,
                model_version_id=version,
                approved_root=root,
                serving_roots=(root,),
                actor=ACTOR,
                client=world.s3,
            ),  # fmt: skip
            "package_verify_failed",
            "artifact_row_differs_from_the_version",
        )
        check(
            "V6 ...and the tree under the root is as it was (nothing written or removed)",
            tree(root) == before and changed.read_bytes() == b'{"r": 64}',
        )


class _ClientStorage(apr.PackageStorage):
    """The package storage the command builds, its client the SSE-C stand-in."""

    def client(self) -> Any:
        return _STANDIN[0]


_STANDIN: list[Any] = []


def command_suite(
    db: Any, where: Any, world: Stored, project: uuid.UUID, version: uuid.UUID
) -> None:
    root = scratch("cmd")
    _STANDIN[:] = [world.s3]
    storage = _ClientStorage(
        endpoint=world.storage.endpoint,
        credentials=world.storage.credentials,
        bucket=world.storage.bucket,
        sse_c_key=world.storage.sse_c_key,
    )

    def command(
        binding: Any, *, approved: Path = root, roots: str | None = None
    ) -> tuple[int, dict[str, Any]]:
        argv = [
            "training-job", "materialise",
            "--organization-id", str(where.org),
            "--project-id", str(project),
            "--model-version-id", str(version),
            "--approved-root", str(approved),
        ]  # fmt: skip
        env = {"SOVRA_SERVING_APPROVED_ROOTS": str(root) if roots is None else roots}
        saved = cli.MATERIALISE_BINDING
        cli.MATERIALISE_BINDING = lambda environ: binding
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = cli.main(argv, env=env)
        finally:
            cli.MATERIALISE_BINDING = saved
        text = out.getvalue().strip()
        return code, (json.loads(text) if text else {})

    with registry(db):
        code, result = command((db.factory, storage))
        check(
            f"X1 `training-job materialise`: MATERIALISED, exit 0 ({code} {result})",
            code == cli.EXIT_SUPPORTED
            and result.get("status") == "MATERIALISED"
            and result.get("weights_digest") == world.weights_digest
            and (root / str(result.get("location"))).is_dir(),
        )
        code, result = command((db.factory, storage))
        check(
            f"X2 again: ALREADY_MATERIALISED ({code} {result})",
            code == cli.EXIT_SUPPORTED and result.get("status") == "ALREADY_MATERIALISED",
        )
        code, result = command("package_key_missing")
        check(
            f"X3 no package storage: BLOCKED adapter_package_storage_unconfigured ({result})",
            code == cli.EXIT_BLOCKED
            and result
            == {
                "status": "BLOCKED",
                "code": "adapter_package_storage_unconfigured",
                "reason": "package_key_missing",
            },
        )
        code, result = command((db.factory, storage), approved=scratch("nope"))
        check(
            f"X4 a root not configured for serving: REFUSED, exit 3 ({result})",
            code == cli.EXIT_BLOCKED
            and (result.get("status"), result.get("code"))
            == ("REFUSED", "approved_root_not_a_serving_root"),
        )
        code, _r = command((db.factory, storage), approved=Path("relative/root"))
        check("X5 a relative root is a usage error", code == cli.EXIT_USAGE)
        binding_real = cli._materialise_binding({})
        check(
            f"X6 the real binding with no database names why ({binding_real!r})",
            binding_real == "database_not_configured",
        )


def _forged(world: Stored, change: Callable[[dict[str, Any]], object]) -> tuple[str, str]:
    """A stored manifest changed by `change`, re-hashed and stored under its OWN package id: a
    self-consistent canonical document (hash, id and key agree) whose content is the change."""
    from workers.training.adapters.axolotl_adapter.checkpoint_manifest import manifest_sha256

    document = json.loads(_s3_manifest(world))
    change(document)
    document["manifest_sha256"] = manifest_sha256(document)
    package_id = str(uuid.UUID(hex=document["manifest_sha256"][:32]))
    key = f"organizations/{ORG}/adapter-packages/{package_id}/manifest.json"
    body = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii")
    world.s3.put_object(
        world.storage.bucket, key, body, sse_c_headers=world.storage.sse_c_headers()
    )
    return f"s3://{world.storage.bucket}/{key}", document["weights_digest"]


def forged_suite() -> None:
    """A forged manifest that is canonical and keeps its own hash and id (rewritten rows): the
    file-list check refuses it by itself."""
    world = stored_package()

    def size_as_text(doc: dict[str, Any]) -> None:
        doc["files"][0][1] = str(doc["files"][0][1])

    def short_row(doc: dict[str, Any]) -> None:
        doc["files"][0] = doc["files"][0][:2]

    def not_a_list(doc: dict[str, Any]) -> None:
        doc["files"] = {row[0]: row for row in doc["files"]}

    def extra_file(doc: dict[str, Any]) -> None:
        doc["files"].append(["extra.bin", 1, "0" * 64])

    for label, change in (
        ("a size written as text", size_as_text),
        ("a row of two fields", short_row),
        ("files that are not a list", not_a_list),
        ("a sixth file", extra_file),
    ):
        uri, digest = _forged(world, change)
        root = scratch("forged")
        expect(
            f"F1 a self-consistent forged manifest with {label} is refused by the file check",
            functools.partial(ari._manifest, world.storage, uri, ORG, digest, world.s3),
            "package_verify_failed",
            "stored_manifest_files_are_not_a_package",
        )
        del root


def _other_schema(doc: dict[str, Any]) -> None:
    doc["schema"] = "ftf.adapter_package.v2"


def forged_schema_suite() -> None:
    world = stored_package()
    uri, digest = _forged(world, _other_schema)
    expect(
        "F2 a self-consistent forged manifest of another schema is refused",
        functools.partial(ari._manifest, world.storage, uri, ORG, digest, world.s3),
        "package_verify_failed",
        "stored_manifest_is_not_this_package",
    )


def registry_rows_suite() -> None:
    """`_registered` on each condition alone (the stand-in session and readers): an adapter,
    factory-trained exactly, adapter-only, a package artifact, the version's digest a string;
    a version with no artifact is refused without reading any artifact."""
    from types import SimpleNamespace

    world = stored_package()
    good = {
        "trainable_artifact_id": uuid.uuid4(),
        "import_kind": "adapter",
        "origin": "factory_trained",
        "adapter_only": True,
        "weights_digest": world.weights_digest,
    }
    art = {"source_type": "private_s3", "source_uri": world.manifest_uri}
    reads: list[Any] = []

    @contextlib.contextmanager
    def session(factory: Any, context: Any) -> Iterator[Any]:
        yield object()

    names = ("tenant_scoped_session_for", "get_model_version", "get_artifact")
    saved = tuple(getattr(ari, n) for n in names)
    ari_any: Any = ari

    def attempt(version: dict[str, Any], artifact: dict[str, Any]) -> object:
        ari_any.get_model_version = lambda *a: SimpleNamespace(**version)

        def get_artifact(*a: Any) -> Any:
            reads.append(a[-1])
            return SimpleNamespace(weights_digest=world.weights_digest, **artifact)

        ari_any.get_artifact = get_artifact
        return ari._registered(None, None, uuid.uuid4(), uuid.uuid4())  # type: ignore[arg-type]

    ari_any.tenant_scoped_session_for = session
    try:
        check(
            "N0 the stand-in accepts a factory adapter package version",
            attempt(good, art) == (world.manifest_uri, world.weights_digest),
        )
        for label, over, art_over in (
            ("an imported adapter", {"origin": "imported_weights"}, {}),
            ("an origin in another case", {"origin": " Factory_Trained"}, {}),
            ("an import kind in another case", {"import_kind": " Adapter"}, {}),
            ("a merged (not adapter) version", {"import_kind": "merged"}, {}),
            ("not adapter-only", {"adapter_only": False}, {}),
            ("a local_filesystem artifact", {}, {"source_type": "local_filesystem"}),
            ("a digest that is not a string", {"weights_digest": None}, {}),
        ):
            expect(
                f"N1 {label} is not a factory adapter package",
                functools.partial(attempt, {**good, **over}, {**art, **art_over}),
                "not_a_factory_adapter",
                "no_factory_adapter_package_version",
            )
        reads.clear()
        expect(
            "N2 a version with no artifact is refused",
            functools.partial(attempt, {**good, "trainable_artifact_id": None}, art),
            "not_a_factory_adapter",
            "no_factory_adapter_package_version",
        )
        check(f"N2 ...without reading any artifact ({reads})", reads == [])
    finally:
        for name, value in zip(names, saved, strict=True):
            setattr(ari_any, name, value)


def binding_suite() -> None:
    """`training-job materialise`'s binding: the database URL as configured (surrounding blanks
    dropped) and the package storage of `training-job run`."""
    import base64
    import secrets as _secrets

    import packages.security.boundary_database as bdb

    import app.auth.tenant_isolation_query_guards as guards

    urls: list[str] = []
    real_engine, real_guard = bdb.create_platform_engine, guards.install_tenant_pool_reset_guard
    bdb_any: Any = bdb
    guards_any: Any = guards

    def engine(url: str) -> object:
        urls.append(url)
        return object()

    bdb_any.create_platform_engine = engine
    guards_any.install_tenant_pool_reset_guard = lambda engine: None
    env = {
        "SOVRA_DATABASE_URL": "  postgresql+psycopg://sovra_app:x@db:5432/sovra \t",
        "SOVRA_STORAGE_S3_SCHEME": "http",
        "SOVRA_STORAGE_S3_HOST": "s3",
        "SOVRA_STORAGE_S3_PORT": "8333",
        "SOVRA_STORAGE_S3_REGION": "us-east-1",
        "SOVRA_STORAGE_S3_ACCESS_KEY": "a",
        "SOVRA_STORAGE_S3_SECRET_KEY": "b",
        "SOVRA_TRAINING_OBJECT_STORE_BUCKET": "sovra-training",
        "SOVRA_ADAPTER_PACKAGE_SSE_C_KEY": base64.b64encode(_secrets.token_bytes(32)).decode(),
    }
    try:
        bound = cli._materialise_binding(env)
        missing = cli._materialise_binding({**env, "SOVRA_DATABASE_URL": " \t "})
    finally:
        bdb_any.create_platform_engine = real_engine
        guards_any.install_tenant_pool_reset_guard = real_guard
    check(
        f"B1 the binding: the URL without surrounding blanks, the package storage ({urls})",
        urls == ["postgresql+psycopg://sovra_app:x@db:5432/sovra"]
        and isinstance(bound, tuple)
        and isinstance(bound[1], apr.PackageStorage)
        and bound[1].bucket == "sovra-training",
    )
    check(
        f"B2 a blank URL is database_not_configured ({missing})",
        missing == "database_not_configured",
    )
    del env["SOVRA_ADAPTER_PACKAGE_SSE_C_KEY"]
    check(
        "B3 no package key: package_key_missing, no engine",
        cli._materialise_binding(env) == "package_key_missing" and len(urls) == 1,
    )


def main() -> None:
    location_suite()
    materialise_suite()
    gate_suite()
    version_suite()
    forged_suite()
    forged_schema_suite()
    registry_rows_suite()
    binding_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
