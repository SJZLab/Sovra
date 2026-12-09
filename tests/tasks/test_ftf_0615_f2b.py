#!/usr/bin/env python3
# mypy: disable-error-code="assignment,method-assign,index,attr-defined,arg-type,name-defined,misc"
# ruff: noqa: E501
"""FTF-0615 F2-B -- the owed real-gateway run made deterministic, and its docstring true.

* SETTINGS: every request of the real-model loop case (`AsksTheSame`) carries `temperature` 0 and
  a fixed integer `seed`, and both reach the transport unchanged after the screen (they are keys
  the screen admits): nothing is refused, nothing fails, the loop comes at the third identical
  answer. Run through the gateway proof's own `prove()` with a transport that records every body
  it is sent.
* ROW: the gateway proof's docstring says what the owed row FTF-0615 in
  docs/certifications/gpu-owed.md claims: it names this script and its three variables, and it
  keeps apart the script's own BLOCKED_EXTERNAL exit 2 from the row's "BLOCKED, exit 3" (the
  worker with no route) and the PostgreSQL-stored half (the S5/F2 real-store proofs). Where the
  row already names a command, it is exactly this script with exactly these variables.

No database, gateway or object store is needed.

Run: uv run python3 tests/tasks/test_ftf_0615_f2b.py
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.evaluation import gateway_route as gr  # noqa: E402

CID = "FTF-0615-F2-B"
FAILURES: list[str] = []
CHECKS = [0]
SCRIPT = "tests/integration/test_ftf_0615_f2_gateway.py"


def check(area: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID} {area}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


t15 = _load("ftf_0615_task", ROOT / "tests" / "tasks" / "test_ftf_0615.py")
gateway = _load("ftf_0615_f2_gateway", ROOT / SCRIPT)
adapters = _load(
    "sovra_test_support_runaway_adapters", ROOT / "tests" / "support" / "runaway_adapters.py"
)
ROUTE = gr.GatewayRoute(
    alias="eval-route",
    scheme="https",
    host="gateway.example",
    port=443,
    address="203.0.113.7",
    base_path="",
    connection_id=uuid.uuid4(),
    credential="x",
)


def part_settings() -> None:
    bodies: list[dict[str, object]] = []

    def transport(_route: Any, body: dict[str, object]) -> object:
        bodies.append(dict(body))
        return dict(t15._ANSWER, id=f"chatcmpl-{len(bodies)}", created=len(bodies))

    failures, count = gateway.prove(ROUTE, transport)
    question = adapters.AsksTheSame.question
    loop_bodies = [
        b
        for b in bodies
        if any(
            isinstance(m, dict) and m.get("content") == question for m in (b.get("messages") or [])
        )
    ]
    check(
        "SETTINGS",
        f"the gateway proof passes with the settings sent ({count} checks, {failures[:2]})",
        failures == [],
    )
    check(
        "SETTINGS",
        f"the loop case sent its question three times before the loop ({len(loop_bodies)})",
        len(loop_bodies) == 3,
    )
    check(
        "SETTINGS",
        f"every loop request reached the transport with temperature 0 ({[b.get('temperature', 'absent') for b in loop_bodies]})",
        bool(loop_bodies)
        and all(
            type(b.get("temperature")) in (int, float) and b.get("temperature") == 0
            for b in loop_bodies
        ),
    )
    seeds = [b.get("seed", "absent") for b in loop_bodies]
    check(
        "SETTINGS",
        f"... and one fixed integer seed ({seeds})",
        bool(loop_bodies)
        and all(type(s) is int for s in seeds)
        and len(set(seeds)) == 1
        and seeds[0] == adapters.AsksTheSame.settings["seed"],
    )
    check(
        "SETTINGS",
        f"the adapter's settings are exactly temperature 0 and a fixed integer seed ({adapters.AsksTheSame.settings})",
        set(adapters.AsksTheSame.settings) == {"temperature", "seed"}
        and adapters.AsksTheSame.settings["temperature"] == 0
        and type(adapters.AsksTheSame.settings["seed"]) is int,
    )


def part_row() -> None:
    doc = " ".join((gateway.__doc__ or "").split())
    check(
        "ROW",
        "the docstring names the owed row FTF-0615 in docs/certifications/gpu-owed.md",
        "owed row FTF-0615 in docs/certifications/gpu-owed.md" in doc,
    )
    check(
        "ROW",
        "... and each of the three variables the script needs",
        all(name in doc for name in gateway.NEEDS),
    )
    check(
        "ROW",
        "it keeps the script's own BLOCKED_EXTERNAL, exit 2 apart from the row's BLOCKED, exit 3 (the worker with no route)",
        "BLOCKED_EXTERNAL, exit 2" in doc and '"BLOCKED, exit 3, nothing recorded"' in doc,
    )
    check(
        "ROW",
        "it says the PostgreSQL-stored half is the real-store proofs', not this script's",
        "S5 and F2 real-store proofs" in doc and "not this script's" in doc,
    )
    check(
        "ROW",
        "it no longer claims to be, by itself, what the row names without saying what it covers",
        "It is the command the owed row" not in doc,
    )
    row = next(
        (
            line
            for line in (ROOT / "docs" / "certifications" / "gpu-owed.md").read_text().splitlines()
            if line.startswith("| FTF-0615 |")
        ),
        "",
    )
    check("ROW", "docs/certifications/gpu-owed.md has an FTF-0615 row", bool(row))
    commands = re.findall(r"`([^`]*python3 [^`]*)`", row)
    if commands:
        command = commands[0]
        names = set(re.findall(r"\b(SOVRA_[A-Z_]+)=", command))
        check(
            "ROW",
            f"the row's command is this script with exactly its three variables ({command})",
            command.split()[-1] == SCRIPT and names == set(gateway.NEEDS),
        )
    else:
        check(
            "ROW",
            "a row without a command still says none is recorded (record PR #1377 adds it)",
            "No command yet" in row,
        )


def main() -> None:
    part_settings()
    part_row()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} deterministic owed run and its docstring: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
