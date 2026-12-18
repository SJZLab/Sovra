"""The restore gate every effect-launching worker entry point calls first (FTF-1603-P1).

A restored system is PAUSED (`restore_effect_holds`, migration 0074). `refuse_if_paused` reads the
organisation's holds and, while one is unreleased, answers the typed BLOCKED result
`effects_paused_after_restore` -- printed as one JSON object on stdout, exit 3 -- so the entry
point returns before it leases a device, starts a trainer, submits a job, starts or registers a
serving deployment, or calls a model. A hold that cannot be read is BLOCKED
`effect_hold_unreadable`: it is never taken as released.

Entry points that call it: `device-lease provision`, `training-job run`, `byoc-kubernetes submit`
(workers/training), `serving start` and `serving register` (workers/deploy) and
`run-development-suite` when it has a model route (workers/evaluation).

`READER` is the one seam: the production reader opens the app-role database named by
`SOVRA_DATABASE_URL` (no database configured: there is no hold to read, see
`app.operations.effect_hold_store`). A proof may replace it to drive an entry point without a
database; it can never replace the call itself.
"""

from __future__ import annotations

import json
import sys
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path

__all__ = ["EXIT_BLOCKED", "READER", "refusal_code", "refuse_if_paused"]

EXIT_BLOCKED = 3
Reader = Callable[[Mapping[str, str], uuid.UUID], None]


def _api_on_path() -> None:
    api = str(Path(__file__).resolve().parents[1] / "apps" / "api")
    if sys.path.count(api) == 0:
        sys.path.insert(0, api)


def _read_environment(environ: Mapping[str, str], organization_id: uuid.UUID) -> None:
    _api_on_path()
    from app.operations.effect_hold_store import assert_effects_released_from_environment

    assert_effects_released_from_environment(environ, organization_id)


READER: Reader = _read_environment


def refusal_code(environ: Mapping[str, str], organization_id: uuid.UUID) -> str | None:
    """None when effects may launch; else the stable refusal code (nothing printed)."""
    _api_on_path()
    from app.operations.effect_hold_store import EffectHoldUnreadable, EffectsPaused

    try:
        READER(environ, organization_id)
    except (EffectsPaused, EffectHoldUnreadable) as exc:
        return str(exc.code)
    return None


def refuse_if_paused(environ: Mapping[str, str], organization_id: uuid.UUID) -> int | None:
    """None when effects may launch; else the printed BLOCKED result's exit code (3)."""
    code = refusal_code(environ, organization_id)
    if code is None:
        return None
    print(json.dumps({"status": "BLOCKED", "code": code}, sort_keys=True))
    return EXIT_BLOCKED
