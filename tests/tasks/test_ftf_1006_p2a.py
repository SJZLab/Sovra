"""FTF-1006-P2a -- the engine tool-call parser of a model version is a recorded fact
(FINE_TUNING_FACTORY_RELEASE_1.md Sections 34-36, 68.3; migration 0062).

Proven here on the real code, no database server needed:

  * `infer_tool_call_parser`: one pinned markup -> one pinned parser; no template, no `tools`
    variable, unknown markup or the markup of two parsers -> None;
  * the writer's `_tool_call_parser`: the parser is inferred only from the very template text
    the recorded `chat_template_sha256` is the digest of (the pure validator module is untouched);
  * import weights validation (FTF-H010-P3's real pipeline and terminal transaction, driven
    through that task's own fixture): a full-weight import records the parser on the model version
    it creates, in the same row as `chat_template_sha256`; a tools-rendering template with
    unknown markup records NULL and the import still succeeds; an adapter import records NULL;
  * the ORM CHECK and migration 0062 name exactly the pinned parser names.

The CHECK, row-level security and the downgrade guard on real PostgreSQL are proven by
tests/integration/test_ftf_1006_p2a_tool_call_parser.py.

The table is an inference, never the proof that an engine parses a model's calls (Section 36):
that is the serving readiness probe (FTF-1006-P2b) and, on real hardware, an owed row.
"""

# mypy: disable-error-code="no-untyped-call,no-any-return,attr-defined"
# ruff: noqa: E501
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))


def _load(name: str, path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


h3 = _load("ftfh010p3_for_1006p2a", "tests/tasks/test_ftf_h010_p3.py")

import collectors_guard  # noqa: E402  (FTF-TESTXMOD-F1)

from app.model_versions import import_artifact_validators as validators  # noqa: E402
from app.model_versions import model_import_weights_validation as weights  # noqa: E402
from app.model_versions import model_version_schema as version_schema  # noqa: E402
from app.model_versions import tool_call_parser as tcp  # noqa: E402

CID = "FTF-1006-P2a"
FAILURES: list[str] = []
MIGRATION = ROOT / "apps/api/alembic/versions/0062_tool_call_parser.py"

HERMES = "{% if tools %}<tools>{{ tools | tojson }}</tools>{% endif %}{{ messages }}<tool_call>"
MISTRAL = "{% if tools %}[AVAILABLE_TOOLS]{{ tools }}{% endif %}{{ messages }}[TOOL_CALLS]"
LLAMA = "{% if tools %}{{ tools }}{% endif %}{{ messages }}<|python_tag|>"
PLAIN = "{{ messages }}"
UNKNOWN = "{% if tools %}{{ tools }}{% endif %}{{ messages }}<call>"
TWO = HERMES + "[TOOL_CALLS]"
# the markup of a parser in a template that never reads `tools`: not tool-capable
MARKUP_ONLY = "{{ messages }}{{ toolset }}<tool_call>"


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        print(f"FAIL [{CID}] {description}", flush=True)


def infer_suite() -> None:
    for label, template, parser in (
        ("hermes markup", HERMES, "hermes"),
        ("mistral markup", MISTRAL, "mistral"),
        ("llama markup", LLAMA, "llama3_json"),
        ("no tools variable", PLAIN, None),
        ("markup without the tools variable", MARKUP_ONLY, None),
        ("tools with unknown markup", UNKNOWN, None),
        ("tools with the markup of two parsers", TWO, None),
        ("an empty template", "", None),
        ("no template", None, None),
    ):
        got = tcp.infer_tool_call_parser(template)
        check(f"infer: {label} -> {parser} (got {got})", got == parser)
    for not_text in (5, ["tools <tool_call>"], {"chat_template": HERMES}, HERMES.encode()):
        got = tcp.infer_tool_call_parser(cast(Any, not_text))
        check(
            f"infer: a template that is not text ({type(not_text).__name__}) -> None", got is None
        )
    check(
        f"infer: the table is three markups, each for its own parser ({tcp.TOOL_CALL_MARKUP})",
        tcp.TOOL_CALL_MARKUP
        == (
            ("<tool_call>", "hermes"),
            ("<|python_tag|>", "llama3_json"),
            ("[TOOL_CALLS]", "mistral"),
        )
        and tcp.TOOL_CALL_PARSERS == ("hermes", "llama3_json", "mistral"),
    )


def writer_helper_suite() -> None:
    """`_tool_call_parser`: only the template the recorded digest is of is read."""

    def parser(document: dict[str, Any], digest: str | None) -> str | None:
        return weights._tool_call_parser(json.dumps(document).encode(), digest)

    sha = hashlib.sha256(HERMES.encode()).hexdigest()
    check(
        "writer: the digest's own template gives its parser",
        parser({"chat_template": HERMES}, sha) == "hermes",
    )
    check(
        "writer: a template that is not the one the digest is of gives nothing",
        parser({"chat_template": MISTRAL}, sha) is None,
    )
    check(
        "writer: no recorded digest gives nothing", parser({"chat_template": HERMES}, None) is None
    )
    check("writer: no template gives nothing", parser({"eos_token": "</s>"}, sha) is None)
    plain_sha = hashlib.sha256(PLAIN.encode()).hexdigest()
    check(
        "writer: tool markup elsewhere in the file is not the template",
        parser({"chat_template": PLAIN, "note": HERMES}, plain_sha) is None,
    )
    check(
        "writer: a template that is not one text gives nothing",
        parser({"chat_template": [{"name": "default", "template": HERMES}]}, sha) is None,
    )
    check(
        "validators stay untouched: the pure validator module knows no parser",
        not hasattr(
            validators.validate_tokenizer_config_json(
                json.dumps({"chat_template": HERMES}).encode()
            ),
            "tool_call_parser",
        ),
    )


def import_suite() -> None:
    m = h3.load_module(h3.MODULE_PATH, "model_import_weights_validation_for_1006p2a")

    def imported(label: str, template: str | None) -> Any:
        tokenizer = {"eos_token": "</s>"} if template is None else {"chat_template": template}
        with h3.Env(m).patched() as env:
            fx = env.weights_job("w", h3.weights_files(tokenizer_config__json=h3.jbytes(tokenizer)))
            outcome = h3.expect_outcome(env, h3.FULL, fx, f"1006 {label}", "succeeded", None)
            versions = env.versions()
            check(
                f"import {label}: succeeded with exactly one version",
                outcome.state == "succeeded" and len(versions) == 1,
            )
            return versions[0] if versions else None

    for label, template, parser in (
        ("hermes", HERMES, "hermes"),
        ("mistral", MISTRAL, "mistral"),
        ("llama", LLAMA, "llama3_json"),
        ("plain", PLAIN, None),
        ("unknown markup", UNKNOWN, None),
        ("two markups", TWO, None),
        ("no template", None, None),
    ):
        version = imported(label, template)
        digest = None if template is None else hashlib.sha256(template.encode()).hexdigest()
        check(
            f"import {label}: the version records parser {parser} beside the template digest ({getattr(version, 'tool_call_parser', '?')})",
            version is not None
            and version.tool_call_parser == parser
            and version.chat_template_sha256 == digest,
        )

    # an adapter version records no parser (its base's template is the one served), even when the
    # base's tokenizer files carry a tool template
    with h3.Env(m).patched() as env:
        tool_base = h3.weights_files(tokenizer_config__json=h3.jbytes({"chat_template": HERMES}))
        fx = env.adapter_job(
            h3.adapter_files(tokenizer_config__json=h3.jbytes({"chat_template": HERMES})),
            base_files=tool_base,
        )
        outcome = h3.expect_outcome(env, h3.ADAPTER, fx, "1006 adapter", "succeeded", None)
        adapter = [v for v in env.versions() if v.id != fx.parent_id]
        check(
            f"import adapter: succeeded; the adapter version records no parser ({[v.tool_call_parser for v in adapter]})",
            outcome.state == "succeeded"
            and len(adapter) == 1
            and adapter[0].adapter_only is True
            and adapter[0].tool_call_parser is None,
        )


def schema_suite() -> None:
    column = version_schema.ModelVersion.__table__.c.tool_call_parser
    check(
        "schema: the column is nullable text with no default",
        column.nullable
        and column.default is None
        and column.server_default is None
        and column.type.length == 32,
    )
    constraint = next(
        (
            c
            for c in version_schema.ModelVersion.__table__.constraints
            if c.name == "ck_model_versions_tool_call_parser"
        ),
        None,
    )
    orm = str(getattr(constraint, "sqltext", ""))
    check(
        f"schema: the ORM CHECK is NULL or one of the pinned parsers ({orm})",
        orm
        == "tool_call_parser IS NULL OR tool_call_parser IN ('hermes', 'llama3_json', 'mistral')",
    )
    source = MIGRATION.read_text()
    names = re.search(r"_PARSERS = \(([^)]*)\)", source)
    frozen = tuple(re.findall(r'"([^"]+)"', names.group(1))) if names else ()
    check(
        f"migration: the frozen parser names are the pinned table's ({frozen})",
        frozen == tcp.TOOL_CALL_PARSERS,
    )
    check(
        "migration: revision 0062 on 0061; one nullable column and one CHECK; row-level security not relaxed in upgrade",
        'revision = "0062_tool_call_parser"' in source
        and 'down_revision = "0061_ingestion_cancel"' in source
        and "op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(32), nullable=True))" in source
        and "op.create_check_constraint(_CHECK, _TABLE" in source
        and "ROW LEVEL SECURITY" not in source.split("def downgrade")[0].split("def upgrade")[1]
        and "POLICY" not in source.replace("`tenant_isolation` policy", ""),
    )
    downgrade = source.split("def downgrade")[1]
    check(
        "migration: downgrade refuses while a parser is recorded and restores FORCE before dropping",
        "model_versions_tool_call_parser_present" in downgrade
        and downgrade.index("NO FORCE ROW LEVEL SECURITY")
        < downgrade.index("RAISE EXCEPTION")
        < downgrade.index("} FORCE ROW LEVEL SECURITY")
        < downgrade.index("op.drop_column"),
    )


class _Op:
    """Records what a migration asks alembic's `op` to do."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def add_column(self, table: str, column: Any) -> None:
        self.calls.append(("add_column", table, column.name, str(column.type), column.nullable))

    def create_check_constraint(self, name: str, table: str, condition: str) -> None:
        self.calls.append(("create_check", name, table, condition))

    def execute(self, statement: str) -> None:
        self.calls.append(("execute", statement))

    def drop_constraint(self, name: str, table: str, type_: str) -> None:
        self.calls.append(("drop_constraint", name, table, type_))

    def drop_column(self, table: str, column: str) -> None:
        self.calls.append(("drop_column", table, column))


def migration_run_suite() -> None:
    """The migration's own functions, run against a recording `op`."""
    module = _load("m0062_for_1006p2a", "apps/api/alembic/versions/0062_tool_call_parser.py")
    module.op = up = _Op()
    module.upgrade()
    check(
        f"migration upgrade: one nullable varchar(32) column, then the CHECK of the pinned names ({up.calls})",
        up.calls
        == [
            ("add_column", "model_versions", "tool_call_parser", "VARCHAR(32)", True),
            (
                "create_check",
                "ck_model_versions_tool_call_parser",
                "model_versions",
                "tool_call_parser IS NULL OR tool_call_parser IN ('hermes', 'llama3_json', 'mistral')",
            ),
        ],
    )
    module.op = down = _Op()
    module.downgrade()
    kinds = [call[0] for call in down.calls]
    statements = [call[1] for call in down.calls if call[0] == "execute"]
    check(
        f"migration downgrade: lift FORCE, refuse on a recorded parser, restore FORCE, then drop the CHECK and the column ({kinds})",
        kinds == ["execute", "execute", "execute", "drop_constraint", "drop_column"]
        and statements[0] == "ALTER TABLE model_versions NO FORCE ROW LEVEL SECURITY"
        and "WHERE tool_call_parser IS NOT NULL" in statements[1]
        and "RAISE EXCEPTION 'model_versions_tool_call_parser_present'" in statements[1]
        and statements[2] == "ALTER TABLE model_versions FORCE ROW LEVEL SECURITY"
        and down.calls[3:]
        == [
            ("drop_constraint", "ck_model_versions_tool_call_parser", "model_versions", "check"),
            ("drop_column", "model_versions", "tool_call_parser"),
        ],
    )


def main() -> None:
    # FTF-TESTXMOD-F1: every failure test_ftf_h010_p3's helpers record during this run counts
    # (it used to keep only the entries whose text happened to contain "1006").
    guard = collectors_guard.start(__file__)
    infer_suite()
    writer_helper_suite()
    import_suite()
    schema_suite()
    migration_run_suite()
    failures = FAILURES + guard.foreign_failures()
    if failures:
        print("\n".join(failures))
        print(f"{len(failures)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
