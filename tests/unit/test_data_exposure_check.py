"""scripts/data_exposure_check.py (Law 18 gate): a table is checked whatever way the migration
names it, and a table the gate cannot name is a finding, never a silent pass."""

import re
import sys
from pathlib import Path

import pytest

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


# GOV-F13 review round: only a statement upgrade() executes counts.
_FORCE_SQL = '"ALTER TABLE leases FORCE ROW LEVEL SECURITY"'
_FORCE_SQ = "'ALTER TABLE leases FORCE ROW LEVEL SECURITY'"  # inside an f-string
_T = 'T = "leases"\n'


def _no_force(found):
    return any("no FORCE ROW LEVEL SECURITY in upgrade()" in f for f in found)


def _without_force(body: str) -> str:
    """PROTECTED with its FORCE statement replaced by `body` (indented into upgrade())."""
    return PROTECTED.replace(_FORCE, body)


NOT_EXECUTED = {
    "FORCE in upgrade()'s docstring": PROTECTED.replace(
        "def upgrade() -> None:\n", f"def upgrade() -> None:\n    {_FORCE_SQL}\n"
    ).replace(_FORCE, ""),
    "FORCE as a bare string statement in upgrade()": _without_force(f"    {_FORCE_SQL}\n"),
    "FORCE in a helper's docstring": _without_force("    _protect()\n")
    + f'\n\ndef _protect() -> None:\n    """{_FORCE_SQL[1:-1]}"""\n',
    "FORCE behind if False": _without_force(f"    if False:\n        op.execute({_FORCE_SQL})\n"),
    "FORCE in the else of if True": _without_force(
        f"    if True:\n        pass\n    else:\n        op.execute({_FORCE_SQL})\n"
    ),
    "FORCE behind while 0": _without_force(f"    while 0:\n        op.execute({_FORCE_SQL})\n"),
    "FORCE behind False and": _without_force(f"    False and op.execute({_FORCE_SQL})\n"),
    "FORCE behind a constant-false conditional": _without_force(
        f"    op.execute({_FORCE_SQL}) if False else None\n"
    ),
    "FORCE in an assert": _without_force(f"    assert op.execute({_FORCE_SQL}) is None\n"),
    "FORCE after return": _without_force("") + f"    return\n    op.execute({_FORCE_SQL})\n",
    "FORCE in an unused local constant": _without_force(f"    _unused = {_FORCE_SQL}\n"),
    "FORCE in an unused module constant": f"_UNUSED = {_FORCE_SQL}\n" + _without_force(""),
    "FORCE in a nested function never called": _without_force(
        f"    def inner():\n        op.execute({_FORCE_SQL})\n"
    ),
    "FORCE in a lambda": _without_force(f"    (lambda: op.execute({_FORCE_SQL}))\n"),
    "FORCE passed to a call that is not execute": _without_force(f"    print({_FORCE_SQL})\n"),
    # round 2: only the SQL argument counts, without its SQL comments
    "FORCE inside a -- SQL comment": _without_force(
        '    op.execute("-- ALTER TABLE leases FORCE ROW LEVEL SECURITY")\n'
    ),
    "FORCE inside a /* */ SQL comment": _without_force(
        '    op.execute("SELECT 1 /* ALTER TABLE leases\\nFORCE ROW LEVEL SECURITY */")\n'
    ),
    "FORCE as a bind parameter": _without_force(
        f'    op.get_bind().execute(sa.text("SELECT :v"), {{"v": {_FORCE_SQL}}})\n'
    ),
    "FORCE as a keyword bind parameter": _without_force(
        f'    op.get_bind().execute(sa.text("SELECT :v"), v={_FORCE_SQL})\n'
    ),
    "FORCE inside another call in the SQL argument": _without_force(
        f"    op.execute(str(len({_FORCE_SQL})))\n"
    ),
    "FORCE inside a call in an f-string field": _without_force(
        f'    op.execute(f"SELECT {{len({_FORCE_SQ})}}")\n'
    ),
    "FORCE through a string method": _without_force(
        f'    op.execute({_FORCE_SQL}.replace("FORCE", "NO FORCE"))\n'
    ),
    # a module `T = "leases"` the f-string would resolve to, were the local `T` not read first
    "a local name shadows the module constant in the f-string": _T
    + _without_force(
        '    T = "other"\n    op.execute(f"ALTER TABLE {T} FORCE ROW LEVEL SECURITY")\n'
    ),
    "a local name bound after the use": _T
    + _without_force(
        '    op.execute(f"ALTER TABLE {T} FORCE ROW LEVEL SECURITY")\n    T = "leases"\n'
    ),
    "a local name bound in a branch": _T
    + _without_force(
        '    if op.get_context():\n        T = "leases"\n'
        '    op.execute(f"ALTER TABLE {T} FORCE ROW LEVEL SECURITY")\n'
    ),
    "a helper parameter in the f-string": _T
    + _without_force('    _force("leases")\n')
    + "\n\ndef _force(T: str) -> None:\n"
    + '    op.execute(f"ALTER TABLE {T} FORCE ROW LEVEL SECURITY")\n',
    "FORCE in a helper upgrade() never calls": _without_force("")
    + f"\n\ndef _protect() -> None:\n    op.execute({_FORCE_SQL})\n",
}
EXECUTED = {
    "a local variable executed": _without_force(f"    sql = {_FORCE_SQL}\n    op.execute(sql)\n"),
    "a helper's return executed": _without_force("    op.execute(_force_sql())\n")
    + f"\n\ndef _force_sql() -> str:\n    return {_FORCE_SQL}\n",
    "sa.text inside execute": _without_force(f"    op.execute(sa.text({_FORCE_SQL}))\n"),
    "connection.execute": _without_force(f"    op.get_bind().execute({_FORCE_SQL})\n"),
    "if True": _without_force(f"    if True:\n        op.execute({_FORCE_SQL})\n"),
    "a literal loop": _without_force(
        '    for table in ("leases", "other"):\n'
        '        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")\n'
    ),
    "a + concatenation": _without_force(
        '    op.execute("ALTER TABLE " + TABLE + " FORCE ROW LEVEL SECURITY")\n'
    ),
    "the sqltext keyword": _without_force(f"    op.execute(sqltext={_FORCE_SQL})\n"),
    "a local literal bound before the use": _without_force(
        '    T = "leases"\n    op.execute(f"ALTER TABLE {T} FORCE ROW LEVEL SECURITY")\n'
    ),
    "a literal string in an f-string field": _without_force(
        f'    op.execute(f"{{{_FORCE_SQ}}}")\n'
    ),
    "a -- comment after the statement": _without_force(
        '    op.execute("ALTER TABLE leases FORCE ROW LEVEL SECURITY -- keep")\n'
    ),
    "a runtime condition (read as running: a known limit)": _without_force(
        f"    if op.get_context():\n        op.execute({_FORCE_SQL})\n"
    ),
}


@pytest.mark.parametrize("source", NOT_EXECUTED.values(), ids=list(NOT_EXECUTED))
def test_a_statement_upgrade_does_not_execute_does_not_count(tmp_path, source):
    found = _findings(tmp_path, source)
    assert _no_force(found), found
    assert all("ENABLE" not in f and "CREATE POLICY" not in f for f in found), found


@pytest.mark.parametrize("source", EXECUTED.values(), ids=list(EXECUTED))
def test_a_statement_upgrade_executes_counts(tmp_path, source):
    assert _findings(tmp_path, source) == []


def test_a_table_upgrade_creates_out_of_sight_is_not_restored_by_downgrade(tmp_path):
    """upgrade() makes the table through `globals()["_mk"]()`; downgrade() re-creates it and is
    the only place FORCE is issued: the table is not one only downgrade() creates."""
    source = (
        'TABLE = "leases"\n\n\ndef _mk() -> None:\n    op.create_table(TABLE)\n\n\n'
        "def upgrade() -> None:\n"
        '    globals()["_mk"]()\n'
        + _ENABLE
        + PROTECTED[PROTECTED.index("    op.execute(\n") :]
        + "\n\ndef downgrade() -> None:\n    op.create_table(TABLE)\n"
        + _FORCE
    )
    found = _findings(tmp_path, source)
    assert _no_force(found), found


UNREADABLE = {
    "a decorator on upgrade": PROTECTED.replace("def upgrade()", "@wrap\ndef upgrade()"),
    "upgrade defined inside a module-level if": PROTECTED.replace(
        "def upgrade() -> None:\n",
        "if True:\n    def upgrade() -> None:\n        pass\n\n\ndef upgrade() -> None:\n",
    ),
    "upgrade rebound in a try": PROTECTED
    + "\ntry:\n    pass\nexcept Exception:\n    upgrade = print\n",
    "upgrade rebound in a with": PROTECTED + "\nwith ctx() as upgrade:\n    pass\n",
    "upgrade in a tuple target": PROTECTED + "\nupgrade, other = print, 1\n",
    "upgrade in a starred target": PROTECTED + "\n*upgrade, = [print]\n",
    "upgrade bound by a walrus": PROTECTED + "\n(upgrade := print)\n",
    "upgrade as a for target": PROTECTED + "\nfor upgrade in [print]:\n    pass\n",
    "upgrade written into globals()": PROTECTED + '\nglobals()["upgrade"] = print\n',
    "a computed key written into globals()": PROTECTED + "\nglobals()[NAME] = print\n",
    "globals().update": PROTECTED + "\nglobals().update(upgrade=print)\n",
    "upgrade set by setattr": PROTECTED + '\nsetattr(sys.modules[__name__], "upgrade", print)\n',
    "upgrade declared global": PROTECTED + "\n\ndef _swap():\n    global upgrade\n",
    "upgrade imported": "from elsewhere import upgrade\n" + PROTECTED,
    "exec in the file": PROTECTED + '\nexec("x = 1")\n',
    "upgrade deleted": PROTECTED + "\ndel upgrade\n",
    "upgrade as an except name": PROTECTED
    + "\ntry:\n    pass\nexcept Exception as upgrade:\n    pass\n",
    "upgrade as a match capture": PROTECTED + "\nmatch print:\n    case upgrade:\n        pass\n",
    "upgrade as a match mapping rest": PROTECTED
    + "\nmatch {}:\n    case {**upgrade}:\n        pass\n",
    "an async upgrade": PROTECTED.replace("def upgrade()", "async def upgrade()"),
    "a class named upgrade": PROTECTED + "\n\nclass upgrade:\n    pass\n",
    "upgrade deleted by delattr": PROTECTED + '\ndelattr(sys.modules[__name__], "upgrade")\n',
}


@pytest.mark.parametrize("source", UNREADABLE.values(), ids=list(UNREADABLE))
def test_an_upgrade_the_gate_cannot_be_sure_of_is_a_finding(tmp_path, source):
    found = _findings(tmp_path, source)
    assert any("upgrade() cannot be read" in f for f in found), found
