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
