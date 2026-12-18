"""FTF-0712-P3 test doubles: `training-job run`'s checkpoint publishing over an in-memory object
store and an in-memory pointer, around the REAL `CheckpointPublisher` (its stability rule, its
FTF-0713 checks through the run's own content check, the v2 manifest and the compare-and-swap).

Used by the proofs of other slices that run `training-job run` without object storage or a
database; FTF-0712-P3's own proofs use the real store and the real pointer."""

from __future__ import annotations

import uuid
from typing import Any

from workers.training.checkpoint_publisher import CheckpointPublisher, PointerRefused

SIGNING_KEY = b"checkpoint-signing-key-for-tests-only"


class MemoryStore:
    """`atomic_checkpoints.ObjectStore` in memory: no overwrite."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(self, key: str, data: bytes) -> None:
        if key in self.objects:
            raise FileExistsError(key)
        self.objects[key] = bytes(data)

    def get(self, key: str) -> bytes | None:
        return self.objects.get(key)

    def head(self, key: str) -> int | None:
        data = self.objects.get(key)
        return None if data is None else len(data)


class MemoryPointer:
    """The pointer in memory: append-only rows with the head's compare-and-swap."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def head_sha256(self) -> str | None:
        return self.rows[-1]["manifest_sha256"] if self.rows else None

    def advance(self, **row: Any) -> None:
        if row["previous_manifest_sha256"] != self.head_sha256():
            raise PointerRefused("previous_mismatch")
        self.rows.append(dict(row))


class RecordingCheckpoints:
    """`checkpoints=` for `run_compiled_job`: the real publisher over the two doubles."""

    def __init__(self) -> None:
        self.store = MemoryStore()
        self.pointer = MemoryPointer()
        self.publishers: list[CheckpointPublisher] = []

    def publisher(self, **kwargs: Any) -> CheckpointPublisher:
        for name in ("project_id", "lease_id", "holder_ref"):
            kwargs.pop(name)
        assert isinstance(kwargs["organization_id"], uuid.UUID)
        publisher = CheckpointPublisher(
            store=self.store, pointer=self.pointer, signing_key=SIGNING_KEY, **kwargs
        )
        self.publishers.append(publisher)
        return publisher
