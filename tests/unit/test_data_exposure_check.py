"""scripts/data_exposure_check.py (Law 18 gate): a table is checked whatever way the migration
names it, and a table the gate cannot name is a finding, never a silent pass."""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import data_exposure_check as gate  # noqa: E402

PROTECTED = """
TABLE = "leases"
_TENANT = "NULLIF(current_setting('app.current_organization_id', true), '')::uuid"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), primary_key=True),
    )
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} FOR ALL "
        f"USING (organization_id = {_TENANT}) WITH CHECK (organization_id = {_TENANT})"
    )
"""


def _findings(tmp_path: Path, source: str) -> list[str]:
    versions = tmp_path / "apps" / "api" / "alembic" / "versions"
    versions.mkdir(parents=True)
    (versions / "0001_x.py").write_text(source, encoding="utf-8")
    return gate.check_postgres_rls(tmp_path)


def test_a_table_named_by_a_constant_is_checked_and_passes_when_protected(tmp_path):
    assert _findings(tmp_path, PROTECTED) == []


def test_a_table_named_by_a_constant_without_force_is_a_finding(tmp_path):
    source = PROTECTED.replace(
        '    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")\n', ""
    )
    found = _findings(tmp_path, source)
    assert any("table 'leases' has no FORCE ROW LEVEL SECURITY" in f for f in found), found


def test_a_table_named_by_a_constant_without_any_protection_is_a_finding(tmp_path):
    source = (
        'TABLE = "leases"\n\n\ndef upgrade() -> None:\n'
        "    op.create_table(\n        TABLE,\n    )\n"
    )
    found = _findings(tmp_path, source)
    assert len(found) == 3 and all("'leases'" in f for f in found), found


def test_an_allow_all_policy_on_a_constant_named_table_is_a_finding(tmp_path):
    source = PROTECTED.replace(
        'f"USING (organization_id = {_TENANT}) WITH CHECK (organization_id = {_TENANT})"',
        '"USING (true)"',
    )
    found = _findings(tmp_path, source)
    assert any("allow-all policy" in f and "'leases'" in f for f in found), found


def test_an_underscore_constant_and_an_annotated_constant_resolve(tmp_path):
    for declaration in ('_TABLE = "leases"', 'TABLE: str = "leases"'):
        name = declaration.split("=")[0].split(":")[0].strip()
        source = PROTECTED.replace('TABLE = "leases"', declaration).replace("TABLE,", f"{name},")
        source = source.replace("{TABLE}", "{" + name + "}")
        root = tmp_path / name
        assert _findings(root, source) == [], declaration


def test_a_table_name_the_gate_cannot_resolve_is_a_finding(tmp_path):
    for i, arg in enumerate(("make_name()", 'f"{PREFIX}_leases"', "settings.TABLE", "UNKNOWN")):
        source = PROTECTED.replace("        TABLE,\n", f"        {arg},\n")
        found = _findings(tmp_path / str(i), source)
        assert any("cannot resolve" in f for f in found), (arg, found)


def test_a_literal_name_still_works(tmp_path):
    source = PROTECTED.replace("        TABLE,\n", '        "leases",\n')
    assert _findings(tmp_path, source) == []
    stripped = source.replace(
        '    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")\n', ""
    )
    found = _findings(tmp_path / "b", stripped)
    assert any("no ENABLE ROW LEVEL SECURITY" in f for f in found), found


def test_every_table_in_the_repository_is_named_and_the_gate_is_clean():
    calls = named = 0
    for path in sorted((ROOT / "apps/api/alembic/versions").glob("*.py")):
        raw = path.read_text(encoding="utf-8")
        calls += len(re.findall(r"op\.create_table\(", raw))
        text, unresolved = gate._resolve_name_constants(raw)
        assert unresolved == [], (path.name, unresolved)
        named += len(gate.CREATE_TABLE.findall(text))
    assert calls > 0 and named == calls, (calls, named)
    assert gate.check_postgres_rls(ROOT) == []


# GOV-F13: only what upgrade() runs protects the table it creates.
_ENABLE = '    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")\n'
_FORCE = '    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")\n'
_DOWNGRADE = (
    "\n\ndef downgrade() -> None:\n"
    '    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")\n'
)


def _moved_to_downgrade(statement: str) -> str:
    return PROTECTED.replace(statement, "") + _DOWNGRADE + statement


def test_a_normal_migration_with_a_downgrade_passes(tmp_path):
    assert _findings(tmp_path, PROTECTED + _DOWNGRADE + _FORCE) == []


def test_force_only_in_downgrade_is_a_finding(tmp_path):
    found = _findings(tmp_path, _moved_to_downgrade(_FORCE))
    assert found == [
        "apps/api/alembic/versions/0001_x.py: table 'leases' has no FORCE ROW "
        "LEVEL SECURITY in upgrade()"
    ], found


def test_enable_only_in_downgrade_is_a_finding(tmp_path):
    found = _findings(tmp_path, _moved_to_downgrade(_ENABLE))
    assert found == [
        "apps/api/alembic/versions/0001_x.py: table 'leases' has no ENABLE ROW "
        "LEVEL SECURITY in upgrade()"
    ], found


def test_a_policy_only_in_downgrade_is_a_finding(tmp_path):
    policy = PROTECTED[PROTECTED.index('    op.execute(\n        f"CREATE POLICY') :]
    source = PROTECTED.replace(policy, "") + _DOWNGRADE + policy
    found = _findings(tmp_path, source)
    assert any("has no CREATE POLICY in upgrade()" in f for f in found), found


def test_force_in_a_helper_upgrade_calls_counts_and_one_only_downgrade_calls_does_not(tmp_path):
    helper = "\n\ndef _protect() -> None:\n" + _FORCE
    called = PROTECTED.replace(_FORCE, "    _protect()\n") + helper
    assert _findings(tmp_path / "a", called) == []
    from_downgrade = PROTECTED.replace(_FORCE, "") + helper + _DOWNGRADE + "    _protect()\n"
    found = _findings(tmp_path / "b", from_downgrade)
    assert any("no FORCE ROW LEVEL SECURITY in upgrade()" in f for f in found), found


def test_a_module_constant_upgrade_executes_counts_and_one_downgrade_executes_does_not(tmp_path):
    constant = '_FORCE_SQL = "ALTER TABLE leases FORCE ROW LEVEL SECURITY"\n'
    used = constant + PROTECTED.replace(_FORCE, "    op.execute(_FORCE_SQL)\n")
    assert _findings(tmp_path / "a", used) == []
    unused = constant + PROTECTED.replace(_FORCE, "") + _DOWNGRADE + "    op.execute(_FORCE_SQL)\n"
    found = _findings(tmp_path / "b", unused)
    assert any("no FORCE ROW LEVEL SECURITY in upgrade()" in f for f in found), found


def test_a_commented_out_statement_in_upgrade_does_not_count(tmp_path):
    source = PROTECTED.replace(_FORCE, "    # " + _FORCE.lstrip())
    found = _findings(tmp_path, source)
    assert any("no FORCE ROW LEVEL SECURITY in upgrade()" in f for f in found), found


def test_an_upgrade_the_gate_cannot_read_is_a_finding(tmp_path):
    redefined = PROTECTED + "\n\ndef upgrade() -> None:\n    pass\n"
    found = _findings(tmp_path / "a", redefined)
    assert any("upgrade() cannot be read" in f for f in found), found
    found = _findings(tmp_path / "b", PROTECTED.replace("def upgrade()", "def upgrade_all()"))
    assert any("upgrade() cannot be read" in f for f in found), found
    found = _findings(tmp_path / "c", PROTECTED + "\nupgrade = print\n")
    assert any("upgrade() cannot be read" in f for f in found), found


def test_a_table_only_downgrade_recreates_is_read_from_the_whole_file(tmp_path):
    source = (
        'def upgrade() -> None:\n    op.drop_table("old")\n\n\n'
        'def downgrade() -> None:\n    op.create_table("old")\n'
        '    op.execute("ALTER TABLE old ENABLE ROW LEVEL SECURITY")\n'
        '    op.execute("ALTER TABLE old FORCE ROW LEVEL SECURITY")\n'
        '    op.execute("CREATE POLICY p ON old USING (organization_id = x)")\n'
    )
    assert _findings(tmp_path / "a", source) == []
    found = _findings(tmp_path / "b", source.replace("FORCE ROW", "XFORCE ROW"))
    assert any("table 'old' has no FORCE ROW LEVEL SECURITY" in f for f in found), found
