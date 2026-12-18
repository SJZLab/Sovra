"""The checkpoint pointer's guard reads the lease FOR SHARE, through a pinned search path
(FTF-0712-P3, the FTF-0712-P2 certification's advisories A1 and A2; Sections 17, 77).

0072's BEFORE INSERT guard read the row's lease without a lock. A lease release (a non-key UPDATE
of `compute_device_leases`) did not wait for an open pointer insert, and an insert running while
a release was uncommitted read the lease as still active: a pointer row could commit after its
lease was released. This revision replaces the guard function only:

1. the lease row is read FOR SHARE (as 0067 reads it for the metrics guard). A release waits for
   an open pointer insert to commit or abort. An insert that meets an uncommitted release waits
   for it, and under READ COMMITTED (the tenant session's default, which FTF-0712-P3's pointer
   session keeps) then reads the released row and is refused
   `checkpoint_pointer_lease_not_active`. A reap claim updates `compute_lease_heartbeats`, not the
   lease row, so it is not serialised by this lock (the same window as 0067's guard); the reap's
   verified-termination release is;
2. every name in the function resolves through `search_path = pg_catalog, public`, never the
   caller's (as 0067 does).

Every other rule of 0072's guard, the table, its CHECKs, row-level security (ENABLE + FORCE, the
`tenant_isolation` policy) and the grants (`sovra_app` SELECT and INSERT without `published_at`)
are unchanged. Downgrade restores 0072's guard function.

Revision ID: 0076_checkpoint_pointer_share
Revises: 0072_checkpoint_publications
Create Date: 2026-12-18
"""

from __future__ import annotations

import importlib.machinery
from pathlib import Path
from types import ModuleType

from alembic import op

revision = "0076_checkpoint_pointer_share"
# The number is the Control plane's (0074 and 0075 are reserved for other items); this chains on
# main's head and is re-pointed to whatever head it merges after.
down_revision = "0072_checkpoint_publications"
branch_labels = None
depends_on = None


def _previous() -> ModuleType:
    path = Path(__file__).with_name("0072_checkpoint_publications.py")
    loader = importlib.machinery.SourceFileLoader("_sovra_0072", str(path))
    module = ModuleType(loader.name)
    module.__file__ = loader.path
    loader.exec_module(module)
    return module


_0072 = _previous()
GUARD: str = _0072.GUARD
LEASES: str = _0072.LEASES
GUARD_0072: str = _0072.GUARD_SQL

_LEASE_READ = f"FROM {LEASES} WHERE id = NEW.lease_id; "
_LEASE_READ_SHARED = f"FROM {LEASES} WHERE id = NEW.lease_id FOR SHARE; "
_LANGUAGE = "$$ LANGUAGE plpgsql"
_PINNED = "$$ LANGUAGE plpgsql SET search_path = pg_catalog, public"
for _part in (_LEASE_READ, _LANGUAGE):
    assert GUARD_0072.count(_part) == 1, _part
assert GUARD_0072.startswith(f"CREATE FUNCTION {GUARD}()")

GUARD_SQL = (
    GUARD_0072.replace(_LEASE_READ, _LEASE_READ_SHARED)
    .replace(_LANGUAGE, _PINNED)
    .replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
)
RESTORE_GUARD_0072 = GUARD_0072.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def upgrade() -> None:
    op.execute(GUARD_SQL)


def downgrade() -> None:
    op.execute(RESTORE_GUARD_0072)
