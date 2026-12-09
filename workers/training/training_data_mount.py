"""The training dataset mount (FTF-R003-P5a; FINE_TUNING_FACTORY_RELEASE_1.md Sections 16, 19,
67, 78).

The worker's `mount_datasets` / `splits_of` for `prepare_training_job` (FTF-0706): the canonical
conversations of one locked split manifest's training rows (FTF-0519 `load_training_split`), read
from the stored dataset versions through the shared reader (`read_dataset_records`, the review
queue's own) and written under the job's `data/` directory.

Before any record is read, every source is checked, and each refusal is BLOCKED with a stable code
and nothing written:

  - a row of any role but `train` / `validation` is `heldout_split_refused` (Law 12: held-out data
    is never mounted for training, whatever served it);
  - a source dataset that is not this project's is `dataset_not_found` (row-level security plus
    the project filter); one whose purpose is not `training` / `validation` (a held-out or
    development dataset) is `dataset_purpose_refused`;
  - its approved mapping is resolved for the dataset's own purpose with held-out datasets
    excluded; a mapping approved for another purpose is `mapping_purpose_refused`, and the store's
    own refusals keep their code (`mapping_not_found`, `mapping_reapproval_required`, ...).

Then each source is read in full (the reader verifies its size and sha256 when it is exhausted) and
every row's record is picked by its batch position: a position the version does not hold is
`record_missing`, a record whose FTF-0506 normalized hash is not the row's is
`record_content_changed` (the per-record content binding `training_run.py` disclosed as owed). A
source that cannot be read is `source_unreadable`.

All-or-none: the split files are written to a scratch directory beside `data/` and renamed into
place only when every record was found and bound; on any refusal nothing is left behind, and a
write that fails part-way (a split file, or the rename) is `mount_write_failed`. The files
hold each role's conversations in the manifest's row order, as canonical JSON lines, and
`splits_of` reads them back (it may be called more than once, as FTF-0706 does).

`data/` is never replaced (FTF-R003-P5b): right before the rename the mount creates `data/` itself,
exclusively, so a directory that appeared after the first check (an empty one included, which a
plain rename would silently replace) is `mount_directory_exists` and is left untouched; the rename
then replaces only the mount's own empty directory.

`check_sources` is the same role and source check on its own (no record read, nothing written):
`training-job prepare` (`training_job_prepare.py`) calls it before any work starts, and `mount`
makes the same checks again when it mounts.
"""

from __future__ import annotations

import json
import shutil
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from workers.data.immutable_split_manifest import TRAINING_ROLES, AssignmentRow
from workers.data.import_common import ImportAborted
from workers.training.adapters.axolotl_adapter.config_compiler import DatasetSplit
from workers.training.chat_template_validation import TrainingConversation

__all__ = [
    "MOUNT_ERROR_CODES",
    "TRAINABLE_PURPOSES",
    "MountedSplits",
    "TrainingDataMount",
    "TrainingDataMountError",
]

TRAINABLE_PURPOSES: Final = frozenset({"training", "validation"})
MOUNT_ERROR_CODES: Final = (
    "dataset_not_found",
    "dataset_purpose_refused",
    "heldout_split_refused",
    "mapping_purpose_refused",
    "mount_directory_exists",
    "mount_write_failed",
    "record_content_changed",
    "record_missing",
    "source_unreadable",
)
STATE_BLOCKED: Final = "blocked"


class TrainingDataMountError(Exception):
    """A typed refusal (BLOCKED: nothing was mounted). `code` is static."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
        self.state = STATE_BLOCKED


@dataclass(frozen=True)
class MountedSplits:
    """Where the split files are: `<data>/<role>.jsonl`, one canonical conversation per line."""

    directory: Path
    roles: tuple[str, ...]


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


class TrainingDataMount:
    """One split's mount, bound to its organization, project, rows and role hashes."""

    def __init__(
        self,
        session_factory: Callable[[], Any],
        *,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        rows: Sequence[AssignmentRow],
        role_sha256: Mapping[str, str],
        storage: Any,
    ) -> None:
        self._factory = session_factory
        self._org = organization_id
        self._project = project_id
        self._rows = tuple(rows)
        # Each role's rows in the manifest's row order (grouped once: no role is compared again).
        self._by_role: dict[str, list[AssignmentRow]] = {}
        for row in self._rows:
            self._by_role.setdefault(row.role, []).append(row)
        self._role_sha256 = dict(role_sha256)
        self._storage = storage

    # -- the mount --------------------------------------------------------------------------

    def mount(self, data_dir: Path) -> MountedSplits:
        """Reads, binds and writes every training row's conversation; see the module docstring."""
        self._check_roles()
        if data_dir.exists() or data_dir.is_symlink():
            raise TrainingDataMountError("mount_directory_exists")
        by_source = self._by_source()
        mappings = {source: self._check_source(source) for source in sorted(by_source)}
        conversations: dict[str, dict[str, Any]] = {}
        for source in sorted(by_source):
            conversations.update(self._read_source(source, mappings[source], by_source[source]))
        roles = tuple(sorted(self._by_role, key=TRAINING_ROLES.index))
        scratch = data_dir.with_name(data_dir.name + ".mounting")
        shutil.rmtree(scratch, ignore_errors=True)
        try:
            scratch.mkdir(mode=0o700)
            for role in roles:
                lines = [
                    _canonical(conversations[row.record_id]) + "\n" for row in self._by_role[role]
                ]
                (scratch / f"{role}.jsonl").write_text("".join(lines), "ascii")
            self._place(scratch, data_dir)
        except OSError:
            # A partial mount (a split file or the final rename failed) is a typed refusal too.
            shutil.rmtree(scratch, ignore_errors=True)
            raise TrainingDataMountError("mount_write_failed") from None
        except BaseException:
            shutil.rmtree(scratch, ignore_errors=True)
            raise
        return MountedSplits(directory=data_dir, roles=roles)

    def check_sources(self) -> dict[str, Any]:
        """Every row's role and every source's dataset and approved mapping, checked with no
        record read and nothing written (Law 12); returns each source's mapping."""
        self._check_roles()
        return {source: self._check_source(source) for source in sorted(self._by_source())}

    def _check_roles(self) -> None:
        if any(role not in TRAINING_ROLES for role in self._by_role):
            raise TrainingDataMountError("heldout_split_refused")

    def _by_source(self) -> dict[str, list[AssignmentRow]]:
        by_source: dict[str, list[AssignmentRow]] = {}
        for row in self._rows:
            by_source.setdefault(row.source_dataset_id, []).append(row)
        return by_source

    @staticmethod
    def _place(scratch: Path, data_dir: Path) -> None:
        """Renames the finished scratch directory onto `data/` without replacing anything: the
        mount first creates `data/` itself (exclusively), so one that appeared since the first
        check is refused and left as it is."""
        try:
            data_dir.mkdir(mode=0o700)
        except FileExistsError:
            shutil.rmtree(scratch, ignore_errors=True)
            raise TrainingDataMountError("mount_directory_exists") from None
        try:
            scratch.rename(data_dir)
        except OSError:
            # Whatever is in `data/` now is not the mount's: only its own empty directory goes.
            try:
                data_dir.rmdir()
            except OSError:
                pass
            raise

    def splits_of(self, mounted: MountedSplits) -> list[DatasetSplit]:
        """The mounted splits, re-read from their files (callable more than once)."""
        splits = []
        for role in mounted.roles:
            path = mounted.directory / f"{role}.jsonl"
            documents = [json.loads(line) for line in path.read_text("ascii").splitlines()]
            splits.append(
                DatasetSplit(
                    role=role,
                    role_sha256=self._role_sha256.get(role, ""),
                    conversations=[
                        TrainingConversation(messages=d["messages"], tool_schemas=d["tool_schemas"])
                        for d in documents
                    ],
                    rows=tuple(self._by_role[role]),
                )
            )
        return splits

    # -- one source -------------------------------------------------------------------------

    def _session(self) -> Any:
        from app.db.tenant_context import TenantContext, tenant_scoped_session_for

        return tenant_scoped_session_for(self._factory, TenantContext(organization_id=self._org))

    def _check_source(self, source: str) -> Any:
        """The source's dataset and approved mapping, checked before anything is read."""
        from app.datasets.dataset_mapping_store import MappingStoreError, resolve_approved_mapping
        from app.datasets.dataset_upload_store import DatasetNotFoundError, get_dataset
        from app.db.tenant_context import TenantContext

        context = TenantContext(organization_id=self._org)
        dataset_id = uuid.UUID(source)  # an AssignmentRow's source id is a canonical UUID
        with self._session() as session:
            try:
                dataset = get_dataset(
                    session,
                    context,
                    project_id=self._project,
                    dataset_id=dataset_id,
                    include_held_out=True,
                )
            except DatasetNotFoundError:
                raise TrainingDataMountError("dataset_not_found") from None
            if dataset.purpose not in TRAINABLE_PURPOSES:
                raise TrainingDataMountError("dataset_purpose_refused")
            try:
                resolved = resolve_approved_mapping(
                    session,
                    context,
                    project_id=self._project,
                    dataset_id=dataset_id,
                    purpose=dataset.purpose,
                    storage=self._storage,
                    include_held_out=False,
                )
            except MappingStoreError as refused:
                raise TrainingDataMountError(refused.code) from None
        if resolved.approved_purpose not in (dataset.purpose,):
            raise TrainingDataMountError("mapping_purpose_refused")
        return resolved.mapping

    def _read_source(
        self, source: str, mapping: Any, rows: Sequence[AssignmentRow]
    ) -> dict[str, dict[str, Any]]:
        from app.datasets.dataset_record_reader import (
            DatasetRecordReadError,
            read_dataset_records,
        )
        from app.db.tenant_context import TenantContext

        wanted = {row.batch_position: row for row in rows}
        found: dict[str, dict[str, Any]] = {}
        with self._session() as session:
            try:
                opened = read_dataset_records(
                    session,
                    TenantContext(organization_id=self._org),
                    project_id=self._project,
                    dataset_id=uuid.UUID(source),
                    mapping=mapping,
                    storage=self._storage,
                )
                schemas = {name: dict(schema) for name, schema in opened.tool_schemas.items()}
                for record in opened.records:
                    row = wanted.get(record.batch_position)
                    if row is None:
                        continue
                    if record.normalized_sha256 != row.normalized_sha256:
                        raise TrainingDataMountError("record_content_changed")
                    found[row.record_id] = {
                        "messages": record.content["messages"],
                        "tool_schemas": schemas,
                    }
            except (DatasetRecordReadError, ImportAborted):
                raise TrainingDataMountError("source_unreadable") from None
        if len(found) != len(wanted):
            raise TrainingDataMountError("record_missing")
        return found
