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
FTF-H027P3C3A-COMPOSE, -LIVE, -DOCS, -CHART, -EVIDENCE. Every fault (FAULTS) is applied to a
copy of the text in memory and must be reported; nothing on disk is changed.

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
HELM = ROOT / "infra" / "internal" / "helm"
PRODUCTION = ROOT / "tests" / "integration" / "test_internal_production.py"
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
    if len(factory) < 8:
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
        # internal (the engine forwards nothing for a container with no external network); one
        # that joins a network that is not internal carries the same option as the Factory's.
        # (A one-shot volume job with `network_mode: none` has no network at all.)
        external = [
            net
            for net in body.get("networks") or []
            if not (networks.get(net) or {}).get("internal")
        ]
        if body.get("dns") != (RESOLVER if external else None):
            found.append(f"{name}: dns is {body.get('dns')!r} on networks {body.get('networks')}")
        if any(key in body for key in RESOLVER_KEYS[1:-1]) or body.get("network_mode", "none") != (
            "none"
        ):
            found.append(f"{name}: sets a resolver option")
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


def chart_problems(texts: dict[str, Any]) -> list[str]:
    """The chart half: the resolver is provided and required, and every pod spec uses it."""
    found: list[str] = []
    helper = texts["helpers"]
    for needle, what in (
        ('{{- define "sovra.podDns" -}}', "the helper"),
        ('fail "clusterDns.nameservers is required', "no render without a resolver address"),
        ('fail (printf "clusterDns.nameservers must be IP addresses', "addresses only"),
        ("dnsPolicy: None\ndnsConfig:\n  nameservers: {{ toJson $servers }}\n", "the pod's policy"),
    ):
        if helper.count(needle) != 1:
            found.append(f"chart helper: {what}")
    if "ClusterFirst" in helper or "Default" in helper.split('define "sovra.podDns"')[-1][:900]:
        found.append("chart helper: falls back to a cluster resolver")
    for name, text in texts["templates"].items():
        lines = text.split("\n")
        for index, line in enumerate(lines):
            if "priorityClassName: {{ include" not in line or name == "classes.yaml":
                continue
            indent = len(line) - len(line.lstrip())
            root = "$root" if '"root" $root' in line else "$"
            want = f'{" " * indent}{{{{- include "sovra.podDns" {root} | nindent {indent} }}}}'
            if index + 1 >= len(lines) or lines[index + 1] != want:
                found.append(f"{name}:{index + 1}: the pod spec does not take the resolver")
        if text.count("priorityClassName:") != text.count('include "sovra.podDns"') and (
            name != "classes.yaml"
        ):
            found.append(f"{name}: a pod spec without the resolver")
        for key in ("dnsPolicy", "dnsConfig"):
            if key in text:
                found.append(f"{name}: sets {key} itself")
        # One alias exists: OpenSearch's own name on its own loopback (its certificate's name).
        aliases = re.findall(r"hostAliases:\n\s+- (.*)\n", text)
        if aliases != (
            ["{ip: 127.0.0.1, hostnames: [opensearch]}"] if name == "opensearch.yaml" else []
        ):
            found.append(f"{name}: host aliases {aliases}")
    values = yaml.safe_load(texts["values"])
    if values["clusterDns"].get("nameservers") != []:
        found.append("values: clusterDns.nameservers has a default")
    for name in ("ci_values", "ci_values_provided"):
        dns = yaml.safe_load(texts[name]).get("clusterDns") or {}
        if dns != {
            "namespace": "sovra-dns",
            "nameservers": ["10.96.0.53"],
        }:
            found.append(f"{name}: the CI resolver is {dns}")
    production = texts["production"]
    for needle, what in (
        ("        start_dns_stand_in()\n", "the stand-in is started before the install"),
        ("        dns_live()\n", "the live DNS checks are called"),
        ('"R15",\n            spec.get("dnsPolicy") == "None"', "the static pod rule"),
        ('"clusterDns.nameservers is required",', "the render refusal"),
        ('"clusterDns.nameservers must be IP addresses",', "the address refusal"),
        (
            'got == {**dict.fromkeys(own, "answered"), DNS_PUBLIC_NAME: "no_answer"},',
            "own names answered and the public name not, in the release",
        ),
        ('f"{DNS_PUBLIC_NAME}=answered" in outside,', "the fault outside the release"),
    ):
        if production.count(needle) != 1:
            found.append(f"missing in the chart proof: {what}")
    corefile = _literal(production, "DNS_COREFILE") or ""
    if "forward" in corefile or "kubernetes cluster.local" not in corefile:
        found.append("the CI stand-in resolver forwards, or does not serve the cluster's names")
    flat = " ".join(texts["helm_readme"].split())
    for needle in ("`clusterDns.nameservers`", "forwards no public name", "`dnsPolicy: None`"):
        if needle not in flat:
            found.append(f"the chart README does not say: {needle}")
    return found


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
        r'(    networks: \[edge, data, control, upload\]\n)    dns: \["127\.0\.0\.1"\]\n',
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
        "the upload front door forwarding names",
        r'(    networks: \[upload, upload-edge\]\n)    dns: \["127\.0\.0\.1"\]\n',
        r"\1",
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
    (
        "templates/factory.yaml",
        "the API pod spec without the resolver",
        r"(  name: factory-api\n(?:.*\n)*?      priorityClassName: [^\n]*\n)"
        r'      \{\{- include "sovra\.podDns" \$ \| nindent 6 \}\}\n',
        r"\1",
    ),
    (
        "templates/workers.yaml",
        "a worker template with its own DNS policy",
        r"(    restartPolicy: Never\n)",
        r"\1    dnsPolicy: ClusterFirst\n",
    ),
    (
        "helpers",
        "the chart rendering without a resolver address",
        r'\{\{- if not \$servers \}\}\{\{ fail "clusterDns\.nameservers is required[^\n]*\n',
        "",
    ),
    (
        "helpers",
        "a pod on the cluster's default policy",
        r"dnsPolicy: None\n",
        "dnsPolicy: ClusterFirst\n",
    ),
    (
        "values",
        "a default resolver address",
        r"  nameservers: \[\]\n",
        '  nameservers: ["10.96.0.10"]\n',
    ),
    (
        "ci_values",
        "CI installing against the cluster's forwarding resolver",
        r'nameservers: \["10\.96\.0\.53"\]',
        'nameservers: ["10.96.0.10"]',
    ),
    (
        "production",
        "the CI stand-in forwarding upstream",
        r"    cache 30\n",
        "    forward . /etc/resolv.conf\n    cache 30\n",
    ),
    ("production", "the chart's live DNS checks never called", r"        dns_live\(\)\n", ""),
    (
        "production",
        "a public answer tolerated in the release",
        r'DNS_PUBLIC_NAME: "no_answer"\},\n        out\[-600:\]',
        "DNS_PUBLIC_NAME: got.get(DNS_PUBLIC_NAME)},\n        out[-600:]",
    ),
    ("helm_readme", "the README silent on the requirement", r"forwards no public name", "x"),
    ("runbook", "the runbook silent on the resolver option", r'`dns: \["127\.0\.0\.1"\]`', "x"),
    (
        "placement",
        "the compact evidence pinned as answered again",
        r'(?m)^EVIDENCE_DNS_FORWARDING = "no_answer"$',
        'EVIDENCE_DNS_FORWARDING = "answered"',
    ),
    (
        "production",
        "the chart evidence pinned as answered again",
        r'(?m)^EVIDENCE_DNS_FORWARDING = "no_answer"$',
        'EVIDENCE_DNS_FORWARDING = "answered"',
    ),
]


def evidence_problems(texts: dict[str, Any]) -> list[str]:
    """Both placements pin the per-deployment evidence's `dns_forwarding_closed` (FTF-H027-P3c-2)
    as `no_answer`: with this slice the check passes, and an answered name is a failure."""
    return [
        f"{which}: EVIDENCE_DNS_FORWARDING is {_literal(texts[which], 'EVIDENCE_DNS_FORWARDING')!r}"
        for which in ("placement", "production")
        if _literal(texts[which], "EVIDENCE_DNS_FORWARDING") != "no_answer"
    ]


def problems(texts: dict[str, Any]) -> list[str]:
    return [
        *evidence_problems(texts),
        *compose_problems(texts["compose"]),
        *live_problems(texts["placement"], texts["compose"]),
        *docs_problems(texts["runbook"]),
        *chart_problems(texts),
    ]


def main() -> int:
    texts = {
        "compose": COMPOSE.read_text(encoding="utf-8"),
        "placement": PLACEMENT.read_text(encoding="utf-8"),
        "runbook": RUNBOOK.read_text(encoding="utf-8"),
        "helpers": (HELM / "templates" / "_helpers.tpl").read_text(encoding="utf-8"),
        "values": (HELM / "values.yaml").read_text(encoding="utf-8"),
        "helm_readme": (HELM / "README.md").read_text(encoding="utf-8"),
        "production": PRODUCTION.read_text(encoding="utf-8"),
        "ci_values": PRODUCTION.with_name("internal_production_values.yaml").read_text(
            encoding="utf-8"
        ),
        "ci_values_provided": PRODUCTION.with_name(
            "internal_production_values_provided.yaml"
        ).read_text(encoding="utf-8"),
    }
    templates = {
        p.name: p.read_text(encoding="utf-8") for p in sorted((HELM / "templates").glob("*.yaml"))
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
    found = evidence_problems(texts)
    check(
        "FTF-H027P3C3A-EVIDENCE",
        f"both placements pin dns_forwarding_closed as no_answer ({found})",
        not found,
    )
    found = docs_problems(texts["runbook"])
    check("FTF-H027P3C3A-DOCS", f"the runbook states the rule ({found})", not found)
    all_texts: dict[str, Any] = {**texts, "templates": templates}
    found = chart_problems(all_texts)
    check(
        "FTF-H027P3C3A-CHART",
        f"the chart requires the provided resolver and every pod spec uses it ({found})",
        not found and len(templates) >= 12,
    )
    for which, description, pattern, replacement in FAULTS:
        if which.startswith("templates/"):
            name = which.split("/", 1)[1]
            mutated, count = re.subn(pattern, replacement, templates[name])
            changed: dict[str, Any] = {**all_texts, "templates": {**templates, name: mutated}}
        else:
            mutated, count = re.subn(pattern, replacement, texts[which])
            changed = {**all_texts, which: mutated}
        reported = problems(changed) if count == 1 else []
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
