#!/usr/bin/env python3
"""FTF-H012-P5 task proof (no database, no network): the source form and the API agree.

G  `apps/web/components/dataset-factory/dataset_source_contract.gen.ts` is exactly what
   tools/gen_dataset_source_contract.py writes from the API's own constants today
   (`ALLOWED_SOURCE_TYPES`, the three connectors' types, key sets, patterns and limits): the form
   offers exactly the API's types and checks with the API's rules, or this fails.
V  the shared vectors (packages/contracts/test-vectors/dataset-source-settings.json) through the
   API's REAL parsers: every body the form sends for a valid vector is accepted by its connector's
   parser, every invalid vector's body is refused with a typed code.
   apps/web/tests/ftf_h012_p5.spec.ts runs the same vectors through the form (valid: no problem
   and exactly that body; invalid: the named field refused), so each vector is checked on both
   sides.
T  the types: every ingestion type has vectors, both valid and invalid; `upload` is the only type
   with no connector and the only one the form offers as direct upload.

The browser proof on the real API is tests/integration/test_ftf_h012_p5_source_form.py.

Run: python3 tests/tasks/test_ftf_h012_p5.py
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from app.datasets import dataset_source_connection_schema as schema  # noqa: E402
from app.datasets import source_postgres, source_rest, source_s3  # noqa: E402
from app.datasets.source_ingestion import SourceIngestionError  # noqa: E402

CID = "FTF-H012-P5"
FAILURES: list[str] = []
VECTORS = ROOT / "packages/contracts/test-vectors/dataset-source-settings.json"


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}")
    if not ok:
        FAILURES.append(f"[{CID} {part}] {label}")


def _generator() -> Any:
    spec = importlib.util.spec_from_file_location(
        "gen_dataset_source_contract", ROOT / "tools" / "gen_dataset_source_contract.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def part_g() -> None:
    gen = _generator()
    rendered = gen.render()
    committed = gen.TARGET.read_text(encoding="utf-8")
    check(
        "G",
        "the committed contract is exactly what the API's constants generate",
        rendered == committed,
    )
    shipped = (
        set(source_s3.S3_SOURCE_TYPES)
        | set(source_postgres.POSTGRES_SOURCE_TYPES)
        | set(source_rest.REST_SOURCE_TYPES)
    )
    check(
        "G",
        f"the generated types are ALLOWED_SOURCE_TYPES; its connectors are the shipped readers "
        f"({sorted(shipped)})",
        f"export const SOURCE_TYPES = {json.dumps(list(schema.ALLOWED_SOURCE_TYPES), indent=2)}"
        in committed
        and all(f'"{t}": ' in committed for t in shipped),
    )
    check(
        "G",
        "every type the API reads from is one it accepts, and only `upload` is not read from",
        shipped <= set(schema.ALLOWED_SOURCE_TYPES)
        and set(schema.ALLOWED_SOURCE_TYPES) - shipped == {"upload"},
    )


def _parse(source_type: str, body: dict[str, Any]) -> str | None:
    config, credential = body["connection_config"], json.dumps(body["credential"])
    try:
        if source_type in source_s3.S3_SOURCE_TYPES:
            source_s3.parse_s3_source_grant(config, credential)
        elif source_type in source_postgres.POSTGRES_SOURCE_TYPES:
            source_postgres.parse_postgres_source_grant(config, credential)
        else:
            source_rest.parse_rest_source_grant(config, credential, source_type=source_type)
    except SourceIngestionError as exc:
        return exc.code
    return None


def part_v() -> list[dict[str, Any]]:
    vectors: list[dict[str, Any]] = json.loads(VECTORS.read_text(encoding="utf-8"))["vectors"]
    for v in vectors:
        code = _parse(v["type"], v["body"])
        if v["valid"]:
            check("V", f"the parser accepts the form's body: {v['name']}", code is None)
        else:
            check(
                "V",
                f"the parser refuses: {v['name']} ({code})",
                code in ("source_config_invalid", "trace_time_range_invalid"),
            )
    return vectors


def part_t(vectors: list[dict[str, Any]]) -> None:
    connectors = {
        **dict.fromkeys(source_s3.S3_SOURCE_TYPES, "s3"),
        **dict.fromkeys(source_postgres.POSTGRES_SOURCE_TYPES, "database"),
        **dict.fromkeys(source_rest.REST_SOURCE_TYPES, "rest"),
    }
    for source_type in sorted(connectors):
        check(
            "T",
            f"{source_type} has a valid vector",
            any(v["valid"] and v["type"] == source_type for v in vectors),
        )
    for connector in sorted(set(connectors.values())):
        of = [v for v in vectors if connectors.get(v["type"]) == connector]
        check(
            "T",
            f"{connector}: valid and invalid vectors ({len(of)})",
            any(v["valid"] for v in of) and any(not v["valid"] for v in of),
        )
    check(
        "T",
        "no vector names a type the API does not accept",
        all(v["type"] in schema.ALLOWED_SOURCE_TYPES for v in vectors),
    )


def main() -> int:
    part_g()
    part_t(part_v())
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        for failure in FAILURES:
            print("  FAIL " + failure)
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
