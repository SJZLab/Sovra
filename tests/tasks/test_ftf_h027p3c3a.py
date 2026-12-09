#!/usr/bin/env python3
"""FTF-H027-P3c-3a -- DNS forwarding closed for the Factory's own processes (compact placement).

Control-plane ruling (2026-12-09): no new component. Docker's embedded resolver answers the
placement's own service names and forwards every other name to the container's configured DNS
server; every Factory service sets that server to its own loopback (`dns: ["127.0.0.1"]`), where
nothing listens, so a public name gets no answer and no query leaves the container. The live
proof (tests/integration/test_internal_placement.py, PB10, CI job
internal-placement-integration) asks the resolver from inside every Factory service: its own
names resolve, a public name does not, and the same probe without the option is answered.

This proof is static: it reads the compose file, the live test and the runbook. Criterion ids
FTF-H027P3C3A-COMPOSE, -LIVE, -DOCS. Every fault (FAULTS) is applied to a copy of the text in
memory and must be reported; nothing on disk is changed.

Run directly: uv run python3 tests/tasks/test_ftf_h027p3c3a.py
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
COMPOSE = ROOT / "infra" / "internal" / "compose.yaml"
PLACEMENT = ROOT / "tests" / "integration" / "test_internal_placement.py"
RUNBOOK = ROOT / "infra" / "internal" / "README.md"

FACTORY_DOCKERFILES = ("infra/internal/factory/Dockerfile", "infra/internal/web/Dockerfile")
RESOLVER = ["127.0.0.1"]
# Compose keys that would give a container another way to resolve a public name.
RESOLVER_KEYS = ("dns", "dns_search", "dns_opt", "extra_hosts", "network_mode")


def factory_services(services: dict[str, Any]) -> set[str]:
    """Every service built from the Factory's own images (derived, never listed by hand)."""
    return {
        name
        for name, body in services.items()
        if isinstance(body.get("build"), dict)
        and body["build"].get("dockerfile") in FACTORY_DOCKERFILES
    }


def compose_problems(text: str) -> list[str]:
    services = yaml.safe_load(text)["services"]
    networks = yaml.safe_load(text)["networks"]
    factory = factory_services(services)
    found: list[str] = []
    if len(factory) < 7:
        found.append(f"only {sorted(factory)} are recognised as Factory services")
    for name in sorted(factory):
        body = services[name]
        if body.get("dns") != RESOLVER:
            found.append(f"{name}: dns is {body.get('dns')!r}, not {RESOLVER!r}")
        for key in RESOLVER_KEYS[1:]:
            if key in body:
                found.append(f"{name}: sets {key}")
    for name, body in services.items():
        if name in factory:
            continue
        # A reused engine keeps the runtime's resolver only while every network it joins is
        # internal (the engine forwards nothing for a container with no external network).
        # (A one-shot volume job with `network_mode: none` has no network at all.)
        if any(key in body for key in RESOLVER_KEYS[:-1]) or body.get("network_mode", "none") != (
            "none"
        ):
            found.append(f"{name}: sets a resolver option")
        for net in body.get("networks") or []:
            if not (networks.get(net) or {}).get("internal"):
                found.append(f"{name}: joins {net}, which is not internal")
    return found


def _literal(text: str, name: str) -> Any:
    for node in ast.parse(text).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    return None


def live_problems(placement: str, compose_text: str) -> list[str]:
    services = yaml.safe_load(compose_text)["services"]
    factory = factory_services(services)
    own = _literal(placement, "DNS_OWN_NAMES") or {}
    found: list[str] = []
    if set(own) != factory:
        found.append(f"PB10 covers {sorted(own)}, the Factory services are {sorted(factory)}")
    for service, names in own.items():
        if not names:
            found.append(f"{service}: no own name is resolved")
        joined = set(services.get(service, {}).get("networks") or [])
        for name in names:
            if not joined & set(services.get(name, {}).get("networks") or []):
                found.append(f"{service}: {name} is on none of its networks")
    if _literal(placement, "DNS_PUBLIC_NAME") != "example.com":
        found.append("the public name is not the fixed example.com")
    for needle, what in (
        ("    dns_live_checks(env)\n", "the live run calls the DNS checks"),
        (
            'got == {**dict.fromkeys(own, "answered"), DNS_PUBLIC_NAME: "no_answer"}',
            "own names answered and the public name not, exactly",
        ),
        (
            'got == {"postgres": "answered", DNS_PUBLIC_NAME: "answered"}',
            "the fault: answered without the option",
        ),
        (
            '            "--no-deps",\n            "-T",\n            "--entrypoint",\n'
            "            probe[0],\n            service,\n",
            "a container of the service",
        ),
    ):
        if placement.count(needle) != 1:
            found.append(f"missing in the live test: {what}")
    if re.search(r'"create",[^\]]*"--dns"', placement):
        found.append("the fault container is given a resolver option")
    return found


def docs_problems(runbook: str) -> list[str]:
    flat = " ".join(runbook.split())
    return [
        f"the runbook does not say: {needle}"
        for needle in (
            '`dns: ["127.0.0.1"]`',
            "gets no answer",
            "must resolve without DNS",
        )
        if needle not in flat
    ]


FAILURES: list[str] = []


def check(cid: str, description: str, condition: bool) -> None:
    status = "ok  " if condition else "FAIL"
    print(f"{status} [{cid}] {description}")
    if not condition:
        FAILURES.append(f"[{cid}] {description}")


# (which text, description, pattern, replacement): each must be reported.
FAULTS: list[tuple[str, str, str, str]] = [
    (
        "compose",
        "the API without the resolver option",
        r'(    networks: \[edge, data, control\]\n)    dns: \["127\.0\.0\.1"\]\n',
        r"\1",
    ),
    (
        "compose",
        "a worker pointed at a public resolver",
        r'(  orphan-sweeper:\n(?:.*\n)*?    dns: )\["127\.0\.0\.1"\]',
        r'\1["1.1.1.1"]',
    ),
    (
        "compose",
        "the web UI with a second resolver",
        r'(    networks: \[edge\]\n    dns: )\["127\.0\.0\.1"\]',
        r'\1["127.0.0.1", "10.0.0.2"]',
    ),
    (
        "compose",
        "a Factory service with a hosts entry",
        r"(  factory-migrate:\n)",
        r'\1    extra_hosts: ["example.com:203.0.113.9"]\n',
    ),
    (
        "compose",
        "a reused engine on the external network",
        r"(  mlflow:\n(?:.*\n)*?    networks: \[)data, control\]",
        r"\1data, control, edge]",
    ),
    (
        "compose",
        "a reused engine with its own resolver",
        r"(  redis:\n)",
        r'\1    dns: ["9.9.9.9"]\n',
    ),
    (
        "placement",
        "a Factory service the live proof does not ask",
        r'    "orphan-sweeper": \("postgres",\),\n',
        "",
    ),
    (
        "placement",
        "an own name the service cannot reach anyway",
        r'"factory-web": \("factory-api",\)',
        '"factory-web": ("postgres",)',
    ),
    (
        "placement",
        "the live checks never called",
        r"    dns_live_checks\(env\)\n",
        "",
    ),
    (
        "placement",
        "a public answer tolerated",
        r'DNS_PUBLIC_NAME: "no_answer"\}',
        "DNS_PUBLIC_NAME: got.get(DNS_PUBLIC_NAME)}",
    ),
    (
        "placement",
        "the fault container given the option too",
        r'            "create",\n            "--network",\n',
        '            "create",\n            "--dns",\n            "127.0.0.1",\n'
        '            "--network",\n',
    ),
    ("runbook", "the runbook silent on the resolver option", r'`dns: \["127\.0\.0\.1"\]`', "x"),
]


def problems(texts: dict[str, str]) -> list[str]:
    return [
        *compose_problems(texts["compose"]),
        *live_problems(texts["placement"], texts["compose"]),
        *docs_problems(texts["runbook"]),
    ]


def main() -> int:
    texts = {
        "compose": COMPOSE.read_text(encoding="utf-8"),
        "placement": PLACEMENT.read_text(encoding="utf-8"),
        "runbook": RUNBOOK.read_text(encoding="utf-8"),
    }
    found = compose_problems(texts["compose"])
    check(
        "FTF-H027P3C3A-COMPOSE",
        f"every Factory service forwards no name; no engine has an external network ({found})",
        not found,
    )
    found = live_problems(texts["placement"], texts["compose"])
    check(
        "FTF-H027P3C3A-LIVE",
        f"the live proof asks the resolver inside every Factory service ({found})",
        not found,
    )
    found = docs_problems(texts["runbook"])
    check("FTF-H027P3C3A-DOCS", f"the runbook states the rule ({found})", not found)
    for which, description, pattern, replacement in FAULTS:
        mutated, count = re.subn(pattern, replacement, texts[which])
        reported = problems({**texts, which: mutated}) if count == 1 else []
        check(
            "FTF-H027P3C3A-FAULT",
            f"fault -> RED: {description} ({count} match; {reported[:1]})",
            count == 1 and bool(reported),
        )
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P3c-3a: {len(FAILURES)} failure(s)")
        return 1
    print(f"FTF-H027-P3c-3a: all checks passed ({len(FAULTS)} faults RED)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
