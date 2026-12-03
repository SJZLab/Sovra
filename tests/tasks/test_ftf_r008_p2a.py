"""FTF-R008-P2a1 -- the Factory jobs' settings for the production placement are fail closed.

Control-plane condition (2026-12-03): the code changes that let the chart point the Factory's
one-shot jobs at the provided stores keep today's compact values by default and refuse a setting
that is set but empty, never falling back to a default.

C1 buckets.py: unset parts give the compact endpoint (http://seaweedfs-factory:8333); the chart's
   https endpoint is used as given; a part set but empty, a scheme other than http/https and a
   non-numeric port are each refused.
C2 migrate.py: SOVRA_DB_HOST unset keeps `postgres`; set to a host it is used; set but empty the
   job stops before any connection.

The API's TLS refusals (a certificate without its key; an unreadable file) and the rendered
manifests' verify-full / HTTPS-only rule are proven by tests/integration/test_internal_production.py
(L08, R04), where the image and the chart actually run.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
FACTORY = ROOT / "infra/internal/factory"
FAILURES: list[str] = []
CHECKS = [0]


def check(tag: str, label: str, ok: object, detail: object = "") -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if ok else 'FAIL'}] {tag}: {label}" + ("" if ok else f" -- {detail}"))
    if not ok:
        FAILURES.append(f"{tag}: {label}")


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"p2a_{name}", FACTORY / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def refused(fn: object, *args: object) -> str:
    try:
        fn(*args)  # type: ignore[operator]
    except SystemExit as exc:
        return str(exc)
    return ""


def c1_buckets() -> None:
    buckets = load("buckets")
    endpoint = buckets._endpoint
    check(
        "C1",
        "unset: the compact endpoint",
        endpoint({}) == "http://seaweedfs-factory:8333",
        endpoint({}),
    )
    chart = {
        "SOVRA_STORAGE_S3_SCHEME": "https",
        "SOVRA_STORAGE_S3_HOST": "seaweedfs-factory",
        "SOVRA_STORAGE_S3_PORT": "8333",
    }
    check(
        "C1",
        "the chart's https endpoint is used as given",
        endpoint(chart) == "https://seaweedfs-factory:8333",
    )
    for name in chart:
        got = refused(endpoint, {**chart, name: ""})
        check("C1", f"{name} set but empty is refused", "set but empty" in got and name in got, got)
    check(
        "C1",
        "a scheme other than http/https is refused",
        refused(endpoint, {**chart, "SOVRA_STORAGE_S3_SCHEME": "ftp"}) != "",
    )
    check(
        "C1",
        "a non-numeric port is refused",
        refused(endpoint, {**chart, "SOVRA_STORAGE_S3_PORT": "443x"}) != "",
    )


def c2_migrate() -> None:
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('m', {str(FACTORY / 'migrate.py')!r})\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        "print('HOST=' + m.HOST)\n"
    )
    for label, env, want in (
        ("unset keeps the compact host", {}, "HOST=postgres"),
        ("set: the provided host", {"SOVRA_DB_HOST": "pg.sovra.svc"}, "HOST=pg.sovra.svc"),
    ):
        base = {k: v for k, v in os.environ.items() if k != "SOVRA_DB_HOST"}
        out = subprocess.run(
            [sys.executable, "-c", code],
            env={**base, **env},
            capture_output=True,
            text=True,
            check=False,
        )
        check("C2", label, want in out.stdout, (out.stdout, out.stderr[-300:]))
    out = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "SOVRA_DB_HOST": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        "C2",
        "set but empty stops the job before any connection",
        out.returncode != 0
        and "SOVRA_DB_HOST is set but empty" in out.stderr
        and "HOST=" not in out.stdout,
        (out.returncode, out.stderr[-300:]),
    )


def main() -> int:
    sys.path.insert(0, str(ROOT))
    c1_buckets()
    c2_migrate()
    if FAILURES:
        print(f"\nFTF-R008-P2a jobs: {len(FAILURES)} FAILED")
        return 1
    print(f"\nFTF-R008-P2a jobs: all {CHECKS[0]} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
