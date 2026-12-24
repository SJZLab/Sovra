"""The restore hold gate for worker entry points (FTF-1603-P1).

Every command that launches an effect (a device lease, a training run, a BYOC submit, a serving
start or registration, a development suite with a route) calls `restore_hold_block` first. While
its organisation holds a restore hold (`app.operations.effect_hold_store`) the command prints the
typed BLOCKED result and launches nothing.

- Held -> `effects_paused_after_restore`.
- The database cannot be reached -> `store_unavailable`, the typed refusal every worker command
  already gives; the hold table cannot be read (a missing table, a refused read) ->
  `effect_hold_unreadable`. An unreadable gate is a closed gate, never a pass (Law 17).
- No `SOVRA_DATABASE_URL`: the process has no system of record to be restored into, so there is
  no hold to read; the command's own store checks refuse it as before.

Workers reach it with `apps/api` on `sys.path` (every worker `__main__` adds it before the gate).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from typing import Any, Final

from sqlalchemy.exc import InterfaceError, OperationalError

DATABASE_URL_ENV: Final = "SOVRA_DATABASE_URL"
UNREADABLE_CODE: Final = "effect_hold_unreadable"
STORE_UNAVAILABLE_CODE: Final = "store_unavailable"
_TIMEOUT_SECONDS: Final = 5


def blocked_result(code: str) -> dict[str, Any]:
    return {"status": "BLOCKED", "code": code, "launched": False}


def _read_gate(environ: Mapping[str, str], organization_id: uuid.UUID) -> None:
    from packages.security.boundary_database import create_platform_engine
    from sqlalchemy.orm import sessionmaker

    from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
    from app.db.tenant_context import TenantContext, tenant_scoped_session_for
    from app.operations.effect_hold_store import assert_effects_released

    engine = create_platform_engine(
        environ[DATABASE_URL_ENV],
        connect_args={
            "connect_timeout": _TIMEOUT_SECONDS,
            "options": f"-c statement_timeout={_TIMEOUT_SECONDS * 1000}",
        },
    )
    try:
        install_tenant_pool_reset_guard(engine)
        context = TenantContext(organization_id=organization_id)
        with tenant_scoped_session_for(sessionmaker(bind=engine), context) as session:
            assert_effects_released(session, context)
    finally:
        engine.dispose()


# The reader; the task test swaps it for a double, the live path never does.
GATE_READER: Callable[[Mapping[str, str], uuid.UUID], None] = _read_gate


def restore_hold_block(
    environ: Mapping[str, str], organization_id: uuid.UUID
) -> dict[str, Any] | None:
    """None when effects may launch; otherwise the typed BLOCKED result to print."""
    if not environ.get(DATABASE_URL_ENV):
        return None
    from app.operations.effect_hold_store import EffectsPausedAfterRestore

    try:
        GATE_READER(environ, organization_id)
    except EffectsPausedAfterRestore as paused:
        return blocked_result(paused.code)
    except (OperationalError, InterfaceError):
        # the database cannot be reached: the same typed refusal every worker command gives
        return blocked_result(STORE_UNAVAILABLE_CODE)
    except Exception:
        return blocked_result(UNREADABLE_CODE)
    return None
