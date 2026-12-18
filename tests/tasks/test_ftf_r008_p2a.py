"""FTF-R008-P2a1 -- the Factory jobs' settings for the production placement are fail closed.

Control-plane condition (2026-12-03): the code changes that let the chart point the Factory's
one-shot jobs at the provided stores keep today's compact values by default and refuse a setting
that is set but empty, never falling back to a default.

C1 infra/internal/factory/buckets.py: unset parts give the compact endpoint
   (http://seaweedfs-factory:8333); the chart's https endpoint is used as given; a part set but
   empty, a scheme other than http/https (in any case) and a non-numeric port are each refused.
C2 infra/internal/factory/migrate.py: SOVRA_DB_HOST / SOVRA_DB_PORT unset keep `postgres` / 5432;
   set, they are used; a host set but empty, or a port set but empty or not a number, stops the
   job before any connection.
C5 apps/web/tests/live_build/styles.livebuild.ts: every browser context comes from its
   newContext helper (the suite also runs against the HTTPS front door).
C6 the HTTPS real-build run cannot silently become HTTP: .github/workflows/ci.yml's
   web-live-build job runs the suite with LIVE_BUILD_SERVER exactly "https" (and once unset), the
   suite refuses any other set value and asserts its base URL is https://.
C7 no Factory code (apps/, packages/, workers/) initialises or unseals OpenBao (sys/init,
   sys/unseal, `operator init|unseal`): only the operator does, from inside its pod.
C4 migrate.main with alembic and the connection faked: both use the configured host and port.
C3 buckets.main with a fake S3 client and clock: only a missing bucket is created (names compared
   exactly); a not-ready store is retried; a final refusal stops at once; the wait is bounded, to
   the second.

The API's TLS refusals (a certificate without its key; an unreadable file) and the rendered
manifests' verify-full / HTTPS-only rule are proven by tests/integration/test_internal_production.py
(L08, R04), where the image and the chart actually run.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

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
    check(
        "C1",
        "a scheme in another case is refused (no normalising)",
        refused(endpoint, {**chart, "SOVRA_STORAGE_S3_SCHEME": "HTTPS"}) != "",
    )


class FakeClock:
    """time.monotonic / time.sleep for buckets.main: sleeping advances the clock; a runaway loop
    is stopped after `limit` sleeps."""

    def __init__(self, limit: int = 50) -> None:
        self.now = 0.0
        self.sleeps = 0
        self.limit = limit

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        if self.sleeps > self.limit:
            raise RuntimeError("buckets.main did not stop")
        self.now += seconds


class FakeS3:
    """The S3 client buckets.main builds: list_buckets answers from `script` (an exception to
    raise, or the bucket names), create_bucket is recorded."""

    def __init__(self, script: list[object]) -> None:
        self.script = script
        self.lists = 0
        self.created: list[str] = []

    def list_buckets(self) -> dict[str, object]:
        step = self.script[min(self.lists, len(self.script) - 1)]
        self.lists += 1
        if isinstance(step, BaseException):
            raise step
        return {"Buckets": [{"Name": n} for n in step]}  # type: ignore[attr-defined]

    def create_bucket(self, Bucket: str) -> None:  # noqa: N803 - boto3's keyword
        self.created.append(Bucket)


def run_main(
    script: list[object], bound: str = "120", buckets_override: tuple[str, ...] | None = None
) -> tuple[int | str, FakeS3, FakeClock]:
    buckets: Any = load("buckets")
    fake = FakeS3(script)
    clock = FakeClock()
    buckets.boto3 = type("B", (), {"client": staticmethod(lambda *a, **k: fake)})
    buckets._secret = lambda name: "not-a-real-key"
    buckets.time = clock
    if buckets_override is not None:
        buckets.BUCKETS = buckets_override
    old = os.environ.get("SOVRA_BUCKET_WAIT_SECONDS")
    os.environ["SOVRA_BUCKET_WAIT_SECONDS"] = bound
    try:
        rc: int | str = buckets.main()
    except Exception as exc:  # noqa: BLE001 - a runaway or crash is a failed check
        rc = type(exc).__name__
    finally:
        if old is None:
            os.environ.pop("SOVRA_BUCKET_WAIT_SECONDS", None)
        else:
            os.environ["SOVRA_BUCKET_WAIT_SECONDS"] = old
    return rc, fake, clock


def c3_buckets_main() -> None:
    from botocore.exceptions import ClientError

    def error(code: str, status: int) -> ClientError:
        return ClientError(
            {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "ListBuckets"
        )

    rc, fake, _ = run_main([["sovra-training"]])
    check(
        "C3",
        "only the missing bucket is created; an existing one is left as it is",
        rc == 0 and fake.created == ["sovra-evaluation"],
        (rc, fake.created),
    )
    rc, fake, _ = run_main([["Sovra-Training"]], buckets_override=("Sovra-Training",))
    check(
        "C3",
        "a bucket name is compared exactly (no normalising)",
        rc == 0 and fake.created == [],
        (rc, fake.created),
    )
    rc, fake, clock = run_main([error("ServiceUnavailable", 503), []])
    check(
        "C3",
        "storage not ready yet: retried, then both buckets created",
        rc == 0 and fake.lists == 2 and clock.sleeps == 1 and len(fake.created) == 2,
        (rc, fake.lists, clock.sleeps, fake.created),
    )
    rc, fake, clock = run_main([error("AccessDenied", 403)])
    check(
        "C3",
        "a final refusal stops at once (one attempt, exit 1)",
        rc == 1 and fake.lists == 1 and clock.sleeps == 0 and fake.created == [],
        (rc, fake.lists, clock.sleeps),
    )
    # Delays 1, 2, 4, 5, 5...: with a 12 s bound the attempt at t=7 (7 + 5 == 12, not past it)
    # still sleeps, and the one at t=12 stops: five attempts, then exit 1.
    rc, fake, clock = run_main([error("ServiceUnavailable", 503)], bound="12")
    check(
        "C3",
        "never usable: bounded, exactly at the deadline (five attempts in 12 s), exit 1",
        rc == 1 and fake.lists == 5 and clock.sleeps == 4 and fake.created == [],
        (rc, fake.lists, clock.sleeps),
    )


def c2_migrate() -> None:
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('m', {str(FACTORY / 'migrate.py')!r})\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        "print('HOST=' + m.HOST + ' PORT=' + m.PORT)\n"
    )
    for label, env, want in (
        ("unset keeps the compact host and port", {}, "HOST=postgres PORT=5432"),
        (
            "set: the provided host",
            {"SOVRA_DB_HOST": "pg.sovra.svc"},
            "HOST=pg.sovra.svc PORT=5432",
        ),
        ("set: the provided port", {"SOVRA_DB_PORT": "6432"}, "HOST=postgres PORT=6432"),
        ("the lowest port", {"SOVRA_DB_PORT": "1"}, "HOST=postgres PORT=1"),
        ("the highest port", {"SOVRA_DB_PORT": "65535"}, "HOST=postgres PORT=65535"),
    ):
        base = {k: v for k, v in os.environ.items() if k not in ("SOVRA_DB_HOST", "SOVRA_DB_PORT")}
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
    for label, port in (
        ("set but empty", ""),
        ("not a number", "64x2"),
        ("zero", "0"),
        ("above 65535", "65536"),
    ):
        out = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "SOVRA_DB_HOST": "pg", "SOVRA_DB_PORT": port},
            capture_output=True,
            text=True,
            check=False,
        )
        check(
            "C2",
            f"a database port {label} stops the job before any connection",
            out.returncode != 0
            and "SOVRA_DB_PORT must be a port number" in out.stderr
            and "HOST=" not in out.stdout,
            (out.returncode, out.stderr[-300:]),
        )


def c4_migrate_main() -> None:
    """migrate.main with alembic and the database faked: both reach the configured host:port."""
    old = {k: os.environ.get(k) for k in ("SOVRA_DB_HOST", "SOVRA_DB_PORT")}
    os.environ.update(SOVRA_DB_HOST="db.sovra.invalid", SOVRA_DB_PORT="6432")
    try:
        migrate: Any = load("migrate")
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    seen: dict[str, Any] = {"statements": 0}

    def fake_run(args: list[str], **kw: Any) -> Any:
        seen["url"] = kw["env"]["SOVRA_DATABASE_URL"]
        return type("Done", (), {"returncode": 0})()

    class Conn:
        def __enter__(self) -> Conn:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def execute(self, statement: object) -> None:
            seen["statements"] += 1

    def fake_connect(**kw: Any) -> Conn:
        seen["connect"] = kw
        return Conn()

    migrate.subprocess = type("S", (), {"run": staticmethod(fake_run)})
    migrate.psycopg = type("P", (), {"connect": staticmethod(fake_connect)})
    migrate._secret = lambda name: "not-a-real-password"
    rc = migrate.main()
    connect = seen.get("connect") or {}
    check(
        "C4",
        "alembic and the role grants both reach the configured host and port",
        rc == 0
        and seen.get("url") == "postgresql+psycopg://factory_migrate@db.sovra.invalid:6432/factory"
        and connect.get("host") == "db.sovra.invalid"
        and connect.get("port") == 6432
        # CONNECT, limit and password for each runtime role (FTF-R008-P3c: the API's, the
        # workers' and the upload sweeper's).
        and seen["statements"] == 9,
        seen,
    )
    seen.clear()
    seen["statements"] = 0
    migrate.subprocess = type(
        "S", (), {"run": staticmethod(lambda args, **kw: type("Done", (), {"returncode": 1})())}
    )
    rc = migrate.main()
    check(
        "C4",
        "a failed alembic upgrade stops the job (exit 1, no role grant)",
        rc == 1 and "connect" not in seen and seen["statements"] == 0,
        (rc, seen),
    )


LIVE_BUILD = ROOT / "apps/web/tests/live_build/styles.livebuild.ts"


def raw_contexts(text: str) -> list[int]:
    """Lines of `text` that open a browser context other than inside `newContext` itself."""
    lines = text.splitlines()
    helper = next((i for i, ln in enumerate(lines) if ln.startswith("function newContext(")), None)
    found = []
    for i, ln in enumerate(lines):
        if "browser.newContext(" in ln or ".newContext(" in ln and "await newContext(" not in ln:
            inside = helper is not None and helper < i <= helper + 2
            if not inside:
                found.append(i + 1)
    return found


def c5_live_build_contexts() -> None:
    """The live-build suite runs over HTTPS too (CI: LIVE_BUILD_SERVER=https). Every browser context
    must come from its newContext helper, which sets ignoreHTTPSErrors for that run's throwaway
    certificate; a test opening its own context fails there with ERR_CERT_AUTHORITY_INVALID."""
    text = LIVE_BUILD.read_text(encoding="utf-8")
    raw = raw_contexts(text)
    check(
        "C5",
        "every browser context in the live-build suite comes from its newContext helper",
        "function newContext(" in text and not raw,
        raw,
    )
    fault = (
        text + "\nconst late = await browser.newContext({ viewport: { width: 1, height: 1 } });\n"
    )
    check(
        "C5",
        "a test opening its own context is caught (fault)",
        bool(raw_contexts(fault)),
    )


CI = ROOT / ".github/workflows/ci.yml"
LIVE_CONFIG = "vitest.live-build.config.ts"


# The suite's own guards, pinned by their exact text (a substring elsewhere in the file is not one).
MODE_GUARD = 'if (SERVER_MODE !== undefined && SERVER_MODE !== "https") {\n' "  throw new Error(\n"
MODE_FLAG = "const SERVER_MODE = process.env.LIVE_BUILD_SERVER;"
HTTPS_FLAG = 'const HTTPS = SERVER_MODE === "https";'
BASE_GUARD = (
    'if (process.env.LIVE_BUILD_SERVER === "https" && !base.startsWith("https://")) {\n'
    '    throw new Error("the HTTPS run is not on https://");\n'
)


def https_step_errors(ci_text: str, suite_text: str) -> list[str]:
    """The HTTPS real-build run cannot silently become HTTP: the CI job runs the live-build
    config with LIVE_BUILD_SERVER exactly "https", and the suite refuses any other set value."""
    import yaml

    errors = []
    job = (yaml.safe_load(ci_text).get("jobs") or {}).get("web-live-build-integration") or {}
    runs = [
        st
        for st in job.get("steps") or []
        if LIVE_CONFIG in str(st.get("run", "")) and "vitest run" in str(st.get("run", ""))
    ]
    if not any((st.get("env") or {}).get("LIVE_BUILD_SERVER") == "https" for st in runs):
        errors.append("no web-live-build step runs the suite with LIVE_BUILD_SERVER=https")
    if not any("LIVE_BUILD_SERVER" not in (st.get("env") or {}) for st in runs):
        errors.append("no web-live-build step runs the suite as the compact placement (unset)")
    for snippet, what in (
        (MODE_GUARD, "the suite does not refuse a LIVE_BUILD_SERVER other than https"),
        (MODE_FLAG, "the suite's HTTPS mode is not read from LIVE_BUILD_SERVER"),
        (HTTPS_FLAG, "the suite's HTTPS switch is not LIVE_BUILD_SERVER == https"),
        (BASE_GUARD, "the suite does not assert, from the environment, that its base is https://"),
    ):
        if snippet not in suite_text:
            errors.append(what)
    return errors


def _without_https_step(ci_text: str) -> str:
    import yaml

    data = yaml.safe_load(ci_text)
    job = data["jobs"]["web-live-build-integration"]
    job["steps"] = [
        st for st in job["steps"] if (st.get("env") or {}).get("LIVE_BUILD_SERVER") != "https"
    ]
    return str(yaml.safe_dump(data))


def c6_https_run_pinned() -> None:
    ci_text = CI.read_text(encoding="utf-8")
    suite = LIVE_BUILD.read_text(encoding="utf-8")
    errors = https_step_errors(ci_text, suite)
    check(
        "C6",
        "the HTTPS real-build run is pinned (CI step and suite mode check)",
        not errors,
        errors,
    )
    for label, ci_f, suite_f in (
        ("the CI step removed", _without_https_step(ci_text), suite),
        (
            "the CI step set to http",
            ci_text.replace("LIVE_BUILD_SERVER: https", "LIVE_BUILD_SERVER: http", 1),
            suite,
        ),
        (
            "the CI step's env dropped",
            ci_text.replace("LIVE_BUILD_SERVER: https", "LIVE_BUILD_SERVER_X: https", 1),
            suite,
        ),
        (
            "the suite's mode refusal removed",
            ci_text,
            suite.replace(
                'SERVER_MODE !== "https") {\n  throw new Error(',
                'SERVER_MODE !== "https") {\n  console.warn(',
                1,
            ),
        ),
        (
            "the suite's https base assertion removed",
            ci_text,
            suite.replace(
                'if (process.env.LIVE_BUILD_SERVER === "https" && !base', "if (HTTPS && !base", 1
            ),
        ),
        (
            "the suite's HTTPS switch forced off",
            ci_text,
            suite.replace(HTTPS_FLAG, "const HTTPS = false;", 1),
        ),
    ):
        check("C6", f"fault: {label} is caught", bool(https_step_errors(ci_f, suite_f)))


INIT_CALL = re.compile(r"sys/init|operator\s+init|sys/unseal|operator\s+unseal")
CODE_ROOTS = ("apps", "packages", "workers")


def init_calls(files: dict[str, str]) -> list[str]:
    """Files of the Factory's own code that would initialise or unseal OpenBao."""
    return sorted(path for path, text in files.items() if INIT_CALL.search(text))


def c7_no_init_path() -> None:
    """FTF-R008-P2a2a (Control-plane ruling): only the operator initialises and unseals OpenBao,
    from inside its pod. The Factory's code never calls sys/init or sys/unseal (the API pods are
    the only ones that can reach port 8200)."""
    files = {}
    for root in CODE_ROOTS:
        for path in (ROOT / root).rglob("*"):
            if (
                path.suffix in (".py", ".ts", ".tsx", ".mjs", ".js")
                and "node_modules" not in path.parts
            ):
                files[str(path.relative_to(ROOT))] = path.read_text(
                    encoding="utf-8", errors="replace"
                )
    found = init_calls(files)
    check("C7", "no Factory code initialises or unseals OpenBao", bool(files) and not found, found)
    planted = {**files, "packages/x/planted.py": 'url = base + "/v1/sys/init"'}
    check("C7", "a planted sys/init call is caught (fault)", bool(init_calls(planted)))


def main() -> int:
    sys.path.insert(0, str(ROOT))
    c1_buckets()
    c2_migrate()
    c3_buckets_main()
    c4_migrate_main()
    c5_live_build_contexts()
    c6_https_run_pinned()
    c7_no_init_path()
    if FAILURES:
        print(f"\nFTF-R008-P2a jobs: {len(FAILURES)} FAILED")
        return 1
    print(f"\nFTF-R008-P2a jobs: all {CHECKS[0]} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
