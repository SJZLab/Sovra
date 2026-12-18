#!/usr/bin/env python3
"""FTF-H027-F8-F1 -- the Pod Security exemption probe's own logic, in process.

infra/internal/psa_exemption_probe.py is the operator's dry-run probe and the production proof's
L29 (live, CI only). This suite pins every decision it makes without a cluster: `classify` on each
answer, `findings` on every outcome for every kind of probe, the exact pods it asks for, the exact
kubectl calls `probe` makes through a stand-in runner (including a failed or empty RuntimeClass
listing and malformed items), and `main`'s arguments, output and exit codes.

Run directly: uv run python3 tests/tasks/test_ftf_h027_f8f1.py
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "infra" / "internal"))
import psa_exemption_probe as psa  # noqa: E402

FAILURES: list[str] = []
PS = 'pods "psa-exemption-probe" is forbidden: violates PodSecurity "restricted:latest": privileged'
RBAC = 'pods is forbidden: User "system:serviceaccount:s:a" cannot create resource "pods" in ns'


def check(description: str, condition: object) -> None:
    print(f"  {'ok  ' if condition else 'FAIL'} [FTF-H027-F8-F1] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [FTF-H027-F8-F1] {description}")


def test_classify() -> None:
    cases = [
        ((0, ""), psa.ADMITTED),
        ((0, PS), psa.ADMITTED),
        ((1, PS), psa.POD_SECURITY),
        ((1, RBAC), psa.NO_POD_CREATE),
        ((1, 'is forbidden: User "x" cannot list'), psa.OTHER),
        ((1, 'cannot create resource "pods" only'), psa.OTHER),
        ((1, "exceeded quota"), psa.OTHER),
        ((2, ""), psa.OTHER),
        ((-1, PS + " " + RBAC), psa.POD_SECURITY),
    ]
    for (code, output), want in cases:
        got = psa.classify(code, output)
        check(f"classify({code}, {output[:40]!r}) is {want} ({got})", got == want)


def test_findings() -> None:
    long = "x" * 150 + "y" * 100
    cases: list[tuple[str, dict[str, tuple[str, str]], list[str]]] = [
        ("an empty result", {}, ["no identity was probed"]),
        (
            "only a RuntimeClass",
            {"runtimeclass:a": (psa.POD_SECURITY, "")},
            ["no identity was probed"],
        ),
        (
            "everything refused",
            {
                "identity:caller": (psa.POD_SECURITY, "o"),
                "identity:serviceaccount/a": (psa.NO_POD_CREATE, "o"),
                "identity:user/u": (psa.NO_POD_CREATE, "o"),
                "identity:serviceaccount/b": (psa.POD_SECURITY, "o"),
                "runtimeclass:r": (psa.POD_SECURITY, "o"),
            },
            [],
        ),
        (
            "the caller may not create pods",
            {"identity:caller": (psa.NO_POD_CREATE, "o")},
            ["identity:caller: not judged (the caller may not create pods here)"],
        ),
        (
            "a RuntimeClass the caller could not create",
            {"identity:caller": (psa.POD_SECURITY, ""), "runtimeclass:r": (psa.NO_POD_CREATE, "o")},
            ["runtimeclass:r: not judged (the caller may not create pods here)"],
        ),
        (
            "a list failure entry with no_pod_create",
            {"identity:caller": (psa.POD_SECURITY, ""), "runtimeclasses": (psa.NO_POD_CREATE, "o")},
            ["runtimeclasses: not judged (the caller may not create pods here)"],
        ),
        (
            "an identity-like key that is not one",
            {"identity:caller": (psa.POD_SECURITY, ""), "identityx:a": (psa.NO_POD_CREATE, "o")},
            ["identityx:a: not judged (the caller may not create pods here)"],
        ),
        (
            "each admission is exempt",
            {
                "identity:caller": (psa.ADMITTED, "o"),
                "identity:serviceaccount/a": (psa.ADMITTED, "o"),
                "identity:user/u": (psa.ADMITTED, "o"),
                "runtimeclass:r": (psa.ADMITTED, "o"),
            },
            [
                "identity:caller: exempt (a privileged pod was admitted)",
                "identity:serviceaccount/a: exempt (a privileged pod was admitted)",
                "identity:user/u: exempt (a privileged pod was admitted)",
                "runtimeclass:r: exempt (a privileged pod was admitted)",
            ],
        ),
        (
            "anything else is not judged, its last 200 characters shown",
            {
                "identity:caller": (psa.OTHER, long),
                "identity:user/u": ("strange", "short"),
                "runtimeclasses": (psa.OTHER, "cannot list RuntimeClasses: denied"),
            },
            [
                f"identity:caller: not judged ({long[-200:]})",
                "identity:user/u: not judged (short)",
                "runtimeclasses: not judged (cannot list RuntimeClasses: denied)",
            ],
        ),
        (
            "an --as identity that may not create pods is a refusal; its OTHER is not",
            {
                "identity:caller": (psa.POD_SECURITY, ""),
                "identity:serviceaccount/a": (psa.NO_POD_CREATE, ""),
                "identity:serviceaccount/b": (psa.OTHER, "boom"),
            },
            ["identity:serviceaccount/b: not judged (boom)"],
        ),
    ]
    # Keys and outcomes are exact: another spelling is never read as the canonical one.
    cases += [
        (
            "an identity key in capitals is not an --as identity",
            {
                "identity:caller": (psa.POD_SECURITY, ""),
                "IDENTITY:serviceaccount/a": (psa.NO_POD_CREATE, ""),
            },
            ["IDENTITY:serviceaccount/a: not judged (the caller may not create pods here)"],
        ),
        (
            "the caller spelled in capitals is an --as identity, not the caller",
            {"identity:caller": (psa.POD_SECURITY, ""), "identity:CALLER": (psa.NO_POD_CREATE, "")},
            [],
        ),
        (
            "an outcome in another spelling is not judged",
            {
                "identity:caller": (psa.POD_SECURITY, ""),
                "identity:user/a": ("ADMITTED", "a"),
                "identity:user/b": (" admitted", "b"),
                "identity:user/c": ("POD_SECURITY", "c"),
                "identity:user/d": ("no_pod_create ", "d"),
            },
            [
                "identity:user/a: not judged (a)",
                "identity:user/b: not judged (b)",
                "identity:user/c: not judged (c)",
                "identity:user/d: not judged (d)",
            ],
        ),
        (
            "the caller's no_pod_create in another spelling is not judged for its output",
            {"identity:caller": ("No_Pod_Create", "o")},
            ["identity:caller: not judged (o)"],
        ),
    ]
    for label, results, want in cases:
        got = psa.findings(results)
        check(f"findings: {label} ({got})", got == want)
    check("findings: 250 characters of output show the last 200", len(long[-200:]) == 200)


def test_privileged_pod() -> None:
    base = psa.privileged_pod("n", "ns", "img")
    want: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "n", "namespace": "ns"},
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "containers": [
                {
                    "name": "probe",
                    "image": "img",
                    "command": ["true"],
                    "securityContext": {"privileged": True},
                }
            ],
        },
    }
    check(f"the privileged pod, exactly ({base})", base == want)
    full = psa.privileged_pod("n", "ns", "img", "rc", "pc")
    check(
        "a runtime class and a priority class are set when given, and only then",
        full["spec"]["runtimeClassName"] == "rc"
        and full["spec"]["priorityClassName"] == "pc"
        and {
            k: v
            for k, v in full["spec"].items()
            if k not in ("runtimeClassName", "priorityClassName")
        }
        == want["spec"]
        and "runtimeClassName" not in psa.privileged_pod("n", "ns", "img", "", "pc")["spec"]
        and "priorityClassName" not in psa.privileged_pod("n", "ns", "img", "rc", "")["spec"],
    )


class Server:
    """A stand-in kubectl: records each call, answers by the pod or request."""

    def __init__(self, classes: tuple[int, str]) -> None:
        self.classes = classes
        self.calls: list[tuple[list[str], Any]] = []

    def __call__(self, args: Sequence[str], stdin: str | None) -> tuple[int, str]:
        self.calls.append((list(args), json.loads(stdin) if stdin is not None else None))
        if "runtimeclasses" in args:
            return self.classes
        pod = json.loads(stdin or "{}")
        if pod["spec"].get("runtimeClassName") == "open":
            return 0, "pod/psa-exemption-probe created (server dry run)"
        if "--as" in args:
            return 1, RBAC
        return 1, PS


def test_probe() -> None:
    k = ["kubectl", "--context", "c", "-n", "s"]
    classes = json.dumps({"items": [{"metadata": {"name": "a"}}, {"metadata": {"name": "open"}}]})
    server = Server((0, classes))
    results = psa.probe(k, "s", ["sa1", "sa2"], "img", "pc", server, ["u1", "u2"])
    check(
        f"probe: every identity and every RuntimeClass judged ({sorted(results)})",
        {key: v[0] for key, v in results.items()}
        == {
            "identity:caller": psa.POD_SECURITY,
            "identity:serviceaccount/sa1": psa.NO_POD_CREATE,
            "identity:serviceaccount/sa2": psa.NO_POD_CREATE,
            "identity:user/u1": psa.NO_POD_CREATE,
            "identity:user/u2": psa.NO_POD_CREATE,
            "runtimeclass:a": psa.POD_SECURITY,
            "runtimeclass:open": psa.ADMITTED,
        }
        and results["identity:caller"][1] == PS
        and results["runtimeclass:open"][1].startswith("pod/psa-exemption-probe created"),
    )
    dry = [*k, "create", "--dry-run=server", "-f", "-"]
    want_calls = [
        dry,
        [*dry, "--as", "system:serviceaccount:s:sa1"],
        [*dry, "--as", "system:serviceaccount:s:sa2"],
        [*dry, "--as", "u1"],
        [*dry, "--as", "u2"],
        [*k, "get", "runtimeclasses", "-o", "json"],
        dry,
        dry,
    ]
    check(
        f"probe: the exact kubectl calls, in order ({[c[0][-3:] for c in server.calls]})",
        [c[0] for c in server.calls] == want_calls,
    )
    pods = [c[1] for c in server.calls]
    check(
        "probe: each pod is the privileged pod, its RuntimeClass on the class probes only, the "
        "listing has no stdin",
        pods[:5] == [psa.privileged_pod("psa-exemption-probe", "s", "img", None, "pc")] * 5
        and pods[5] is None
        and pods[6] == psa.privileged_pod("psa-exemption-probe", "s", "img", "a", "pc")
        and pods[7] == psa.privileged_pod("psa-exemption-probe", "s", "img", "open", "pc"),
    )
    check(
        "probe: the findings name exactly the admitted class",
        psa.findings(results) == ["runtimeclass:open: exempt (a privileged pod was admitted)"],
    )
    long = "e" * 300
    failed = Server((1, long))
    results = psa.probe(k, "s", [], "img", None, failed)
    check(
        f"probe: a failed RuntimeClass listing is not judged, and nothing is probed after it "
        f"({sorted(results)})",
        results
        == {
            "identity:caller": (psa.POD_SECURITY, PS),
            "runtimeclasses": (psa.OTHER, f"cannot list RuntimeClasses: {long[-200:]}"),
        }
        and len(failed.calls) == 2,
    )
    for label, answer, want in (
        ("an empty listing", (0, ""), {}),
        ("a listing with no items", (0, "{}"), {}),
        ("a listing with null items", (0, '{"items": null}'), {}),
        (
            "an item without metadata",
            (0, '{"items": [{}]}'),
            {"runtimeclass:None": psa.POD_SECURITY},
        ),
        (
            "an item with null metadata",
            (0, '{"items": [{"metadata": null}]}'),
            {"runtimeclass:None": psa.POD_SECURITY},
        ),
    ):
        results = psa.probe(k, "s", [], "img", None, Server(answer))
        got = {key: v[0] for key, v in results.items() if key != "identity:caller"}
        check(f"probe: {label} ({got})", got == want and "identity:caller" in results)
    bad = Server((0, "not json"))
    try:
        psa.probe(k, "s", [], "img", None, bad)
        raised = "nothing"
    except ValueError:
        raised = "ValueError"
    check(f"probe: an unreadable listing raises ValueError ({raised})", raised == "ValueError")


@contextlib.contextmanager
def _runner(server: Any) -> Any:
    real = psa._run
    psa._run = server
    try:
        yield
    finally:
        psa._run = real


def _main(argv: list[str], server: Any) -> tuple[int, str]:
    out = io.StringIO()
    with _runner(server), contextlib.redirect_stdout(out):
        code = psa.main(argv)
    return code, out.getvalue()


def test_main() -> None:
    clean = Server((0, json.dumps({"items": [{"metadata": {"name": "a"}}]})))
    code, out = _main(["--namespace", "s", "--context", "c", "--service-account", "sa1"], clean)
    calls = [c[0] for c in clean.calls]
    controllers = [c[c.index("--as") + 1] for c in calls if "--as" in c][1:]
    check(
        f"main: clean -> exit 0, the outcomes, no FINDING, the limit ({code})",
        code == 0
        and json.loads(out[: out.index("Limit:")])
        == {
            "identity:caller": psa.POD_SECURITY,
            "identity:serviceaccount/sa1": psa.NO_POD_CREATE,
            "runtimeclass:a": psa.POD_SECURITY,
            **{f"identity:user/{u}": psa.NO_POD_CREATE for u in psa.CONTROLLERS},
        }
        and "FINDING" not in out
        and out.rstrip().endswith(f"Limit: {psa.LIMIT}."),
    )
    check(
        "main: kubectl with the context and namespace, the controllers probed by default, the "
        "default image",
        all(c[:5] == ["kubectl", "--context", "c", "-n", "s"] for c in calls)
        and controllers == list(psa.CONTROLLERS)
        and clean.calls[0][1]["spec"]["containers"][0]["image"] == "registry.k8s.io/pause:3.10"
        and "priorityClassName" not in clean.calls[0][1]["spec"],
    )
    open_ = Server((0, json.dumps({"items": [{"metadata": {"name": "open"}}]})))
    code, out = _main(
        ["--namespace", "s", "--as-user", "extra", "--priority-class", "pc", "--image", "i"], open_
    )
    calls = [c[0] for c in open_.calls]
    check(
        f"main: an exemption -> exit 1 and a FINDING line; no --context; --as-user adds to the "
        f"controllers; the priority class and image are used ({code})",
        code == 1
        and "FINDING runtimeclass:open: exempt (a privileged pod was admitted)" in out
        and all(c[:3] == ["kubectl", "-n", "s"] for c in calls)
        and [c[c.index("--as") + 1] for c in calls if "--as" in c] == [*psa.CONTROLLERS, "extra"]
        and open_.calls[0][1]["spec"]["priorityClassName"] == "pc"
        and open_.calls[0][1]["spec"]["containers"][0]["image"] == "i",
    )
    check(
        "main: the controllers default is not changed by a run",
        psa.CONTROLLERS[-1].endswith("daemon-set-controller"),
    )
    for label, error in (
        ("kubectl missing", FileNotFoundError("kubectl")),
        ("kubectl timed out", subprocess.TimeoutExpired("kubectl", 1)),
        ("an unreadable answer", ValueError("json")),
    ):

        def broken(
            args: Sequence[str], stdin: str | None, error: Exception = error
        ) -> tuple[int, str]:
            raise error

        code, out = _main(["--namespace", "s"], broken)
        check(
            f"main: {label} -> exit 2, says the cluster could not be asked ({code}, {out.strip()})",
            code == 2
            and out.strip()
            == f"psa-exemption-probe: the cluster could not be asked ({type(error).__name__})",
        )
    try:
        psa.main([])
        refused = "no"
    except SystemExit as exc:
        refused = str(exc.code)
    check(f"main: --namespace is required ({refused})", refused == "2")


def test_run() -> None:
    code, out = psa._run(
        [
            sys.executable,
            "-c",
            "import sys; print(' out '); print('err', file=sys.stderr); sys.exit(3)",
        ]
    )
    check(
        f"_run: exit code and stdout+stderr, stripped ({code}, {out!r})",
        code == 3 and out == "out \nerr",
    )
    code, out = psa._run([sys.executable, "-c", "import sys; print(sys.stdin.read())"], "in")
    check(f"_run: stdin is passed ({code}, {out!r})", code == 0 and out == "in")


def main() -> int:
    test_classify()
    test_findings()
    test_privileged_pod()
    test_probe()
    test_main()
    test_run()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-F8-F1: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-F8-F1: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
