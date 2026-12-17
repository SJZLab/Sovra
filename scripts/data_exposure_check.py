#!/usr/bin/env python3
"""data_exposure_check.py -- Law 18 (SECURE BY DEFAULT) merge-blocking gate.

Every persisted datastore/storage surface must have an explicit access-control
policy on record, defaulting to deny. This is a structural backstop. It does not
verify that policy logic is correct; product tests do that. It catches the two
shapes that ship silently: a surface created with no policy at all, and a
policy that evaluates to allow-all.

Backends are those Sovra actually uses (CLAUDE.md DATASTORE_BACKENDS):

  postgres_rls  -- every `op.create_table(<name>, ...)` in an Alembic
                   migration, with the name given as a string literal or as a
                   module-level string constant (resolved here, also inside
                   `{CONSTANT}` placeholders of the SQL), needs, for that same
                   table:
                     ALTER TABLE <name> ENABLE ROW LEVEL SECURITY
                     ALTER TABLE <name> FORCE ROW LEVEL SECURITY
                     CREATE POLICY ... ON <name>
                   and no policy on it may be `USING (true)`.
                   The ENABLE, FORCE and CREATE POLICY statements count only
                   when `upgrade()` executes them: a string passed to an
                   `.execute(...)` call in its live statements, or in those of
                   a module-level function it calls (at any depth, never
                   `downgrade()`), written there or reached from there through
                   a local variable, a module-level constant or a helper's
                   `return`. A docstring, comment, bare string, `assert`, a
                   branch behind a constant test (`if False:`), code after
                   `return`, and a function defined inside never count
                   (_executed_sql). Only a table that `downgrade()` alone
                   creates is read from the whole file. A migration whose
                   `upgrade` the gate cannot be sure of (not exactly one plain,
                   undecorated module-level `def upgrade`, anything else that
                   binds or rebinds the name, `exec`/`eval`, or a file that
                   does not parse) is a finding. (GOV-F13: a migration that
                   dropped FORCE from upgrade() but re-issued it in downgrade()
                   passed.) Known limits: a branch behind a runtime condition,
                   an `except` handler and a loop that never iterates are read
                   as running; a non-literal `for` iterable is not expanded
                   (its statements then fail closed).
                   A `create_table` whose name cannot be resolved is itself a
                   finding: the gate never passes a table it could not name.
  s3_identity   -- SeaweedFS/S3 identity files must not define an `anonymous`
                   identity (unauthenticated access).

What this static read cannot see: a LATER migration that changes a table it already passed
(`DROP POLICY` plus `CREATE POLICY ... USING (true)`, `NO FORCE ROW LEVEL SECURITY`, a table made
by raw SQL in another schema, a role given BYPASSRLS). Those are judged on the migrated database
itself by tests/integration/test_rls_end_state.py (CI job rls-end-state-integration, selected
for every pull request that changes a migration).

Escape hatch: a line containing `DATA-EXPOSURE-REVIEWED: <table or file> --
<reason>` in the same file skips that surface. It is explicit and reviewable,
never silent; the watchdog flags every new one.

Exit 0 = clean, 1 = exposure found (with --fail-on-exposure), 2 = misconfigured.
"""

from __future__ import annotations

import argparse
import ast
import json
import pathlib
import re
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
MIGRATIONS_GLOB = "apps/api/alembic/versions/*.py"
S3_IDENTITY_GLOB = "infra/**/*s3-identity*.json"
ESCAPE = re.compile(r"DATA-EXPOSURE-REVIEWED:\s*([\w.\-/]+)\s*--\s*\S")

CREATE_TABLE = re.compile(r"op\.create_table\(\s*[\"'](\w+)[\"']", re.S)
# The first argument of every create_table call, whatever its form.
CREATE_TABLE_ARG = re.compile(r"op\.create_table\(\s*([^,\s)]+)", re.S)
# A module-level constant holding one identifier-like string, e.g. TABLE = "compute_leases".
NAME_CONSTANT = re.compile(r"^(_?[A-Za-z]\w*)\s*(?::\s*\w+\s*)?=\s*[\"'](\w+)[\"']\s*$", re.M)
SQL_CREATE_TABLE = re.compile(r"CREATE TABLE\s+(?:IF NOT EXISTS\s+)?[\"`]?(?:\w+\.)?(\w+)", re.I)


def _escaped(text: str) -> set[str]:
    return {m.group(1) for m in ESCAPE.finditer(text)}


LOOP = re.compile(r"^([ \t]*)for (\w+) in [\(\[]([^\)\]]*)[\)\]]:\s*$", re.M)


def _expand_table_loops(text: str) -> str:
    """Migrations often apply RLS in `for table in ("a", "b"):` with f-string
    `{table}` placeholders. Append one substituted copy of each loop body per
    name, so the per-table checks see the statements the loop really runs."""
    lines = text.splitlines()
    extra: list[str] = []
    for m in LOOP.finditer(text):
        indent, var, names_src = len(m.group(1)), m.group(2), m.group(3)
        names = re.findall(r"[\"'](\w+)[\"']", names_src)
        start = text[: m.end()].count("\n") + 1
        body: list[str] = []
        for line in lines[start:]:
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                break
            body.append(line)
        block = "\n".join(body)
        for name in names:
            extra.append(block.replace("{" + var + "}", name))
    return text + "\n" + "\n".join(extra)


def _resolve_name_constants(
    text: str, constants: dict[str, str] | None = None
) -> tuple[str, list[str]]:
    """Replace a table-name constant by its value, in `op.create_table(TABLE, ...)` and in
    `{TABLE}` placeholders, so the per-table checks see the real name. Returns the resolved text
    and the first arguments of create_table calls that are neither a literal nor a resolvable
    constant (2026-12-02: four migrations named their table through a constant and the gate never
    looked at them)."""
    if constants is None:
        constants = dict(NAME_CONSTANT.findall(text))
    unresolved: list[str] = []

    def table_arg(m: re.Match[str]) -> str:
        arg = m.group(1)
        if arg[:1] in "\"'":
            if not re.fullmatch(r"[\"']\w+[\"']", arg):
                unresolved.append(arg)
            return m.group(0)
        if arg in constants:
            return m.group(0).replace(arg, f'"{constants[arg]}"')
        unresolved.append(arg)
        return m.group(0)

    text = CREATE_TABLE_ARG.sub(table_arg, text)
    for name, value in constants.items():
        text = text.replace("{" + name + "}", value)
    return text, unresolved


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_NAMESPACE_CALLS = frozenset({"globals", "vars", "locals"})
_NAMESPACE_WRITES = frozenset(
    {"update", "setdefault", "__setitem__", "__delitem__", "pop", "clear"}
)


def _upgrade_binding_problem(tree: ast.Module) -> str | None:
    """Why the `upgrade` alembic runs may not be the one plain module-level `def upgrade()` the
    gate reads, or None. Anything else that could bind or rebind the name is refused: a decorator,
    a second definition, a definition nested in a module-level if/try/with, any assignment, walrus,
    import, `for`/`with`/`except`/`match` target or `global`/`nonlocal` naming it, a write into
    `globals()`/`vars()`/`locals()` that names it or a computed key, `setattr`/`delattr` with that
    or a computed name, and `exec`/`eval`/`compile` anywhere in the file."""
    defs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "upgrade"]
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            if node.name == "upgrade" and not any(node is d for d in defs):
                return "defines `upgrade` other than as one plain module-level function"
        elif isinstance(node, ast.Name) and node.id == "upgrade":
            if not isinstance(node.ctx, ast.Load):
                return "assigns or deletes the name `upgrade`"
        elif isinstance(node, ast.alias) and (node.asname or node.name) == "upgrade":
            return "imports a name as `upgrade`"
        elif isinstance(node, ast.ExceptHandler) and node.name == "upgrade":
            return "binds `upgrade` in an except clause"
        elif isinstance(node, ast.MatchAs | ast.MatchStar) and node.name == "upgrade":
            return "binds `upgrade` in a match pattern"
        elif isinstance(node, ast.MatchMapping) and node.rest == "upgrade":
            return "binds `upgrade` in a match pattern"
        elif isinstance(node, ast.Global | ast.Nonlocal) and "upgrade" in node.names:
            return "declares `upgrade` global or nonlocal"
        elif isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
            namespace = node.value
            if (
                isinstance(namespace, ast.Call)
                and isinstance(namespace.func, ast.Name)
                and namespace.func.id in _NAMESPACE_CALLS
            ):
                key = node.slice
                if not (isinstance(key, ast.Constant) and key.value != "upgrade"):
                    return f"writes `upgrade` (or a computed name) into {namespace.func.id}()"
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in {"exec", "eval", "compile"}:
                return f"calls {func.id}()"
            if isinstance(func, ast.Name) and func.id in {"setattr", "delattr"}:
                name = node.args[1] if len(node.args) > 1 else None
                if not (isinstance(name, ast.Constant) and name.value != "upgrade"):
                    return f"calls {func.id}() with `upgrade` or a computed name"
            if (
                isinstance(func, ast.Attribute)
                and func.attr in _NAMESPACE_WRITES
                and isinstance(func.value, ast.Call)
                and isinstance(func.value.func, ast.Name)
                and func.value.func.id in _NAMESPACE_CALLS
            ):
                return f"changes {func.value.func.id}() with .{func.attr}()"
    if len(defs) != 1:
        return f"defines `upgrade` {len(defs)} times at module level, not once"
    if defs[0].decorator_list:
        return "decorates `upgrade` (a decorator can replace the function alembic runs)"
    return None


def _literal_names(node: ast.expr) -> list[str] | None:
    """The strings of a literal tuple or list of strings, else None."""
    if isinstance(node, ast.Tuple | ast.List) and all(
        isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts
    ):
        return [e.value for e in node.elts if isinstance(e, ast.Constant)]
    return None


def _string_text(node: ast.Constant | ast.JoinedStr, text: str) -> str:
    """The SQL a string node holds: a literal's value; an f-string's literal parts with each
    replacement field kept as `{<its source>}` (so `{TABLE}` resolves like a constant)."""
    if isinstance(node, ast.Constant):
        return str(node.value)
    parts = []
    for value in node.values:
        if isinstance(value, ast.Constant):
            parts.append(str(value.value))
        elif isinstance(value, ast.FormattedValue):
            parts.append("{" + (ast.get_source_segment(text, value.value) or "") + "}")
    return "".join(parts)


def _executed_sql(text: str, tree: ast.Module, upgrade: ast.FunctionDef) -> list[str]:
    """The SQL strings `upgrade()` really passes to an `.execute(...)` call (op.execute,
    connection.execute, bind.execute; a `sa.text(...)` inside one counts through it).

    A string counts when it is part of such a call's argument: written there, or reached from
    there through a local variable of the same function, a module-level constant, or the
    `return` of a module-level function the argument calls. The calls counted are those in the
    live statements of `upgrade()` and, at any depth, of each module-level function a live
    statement calls (never `downgrade()`). Not live: a docstring or any other string-only
    statement (never an argument), an `assert`, a branch behind a constant test (`if False:`,
    `while 0:`, `x if False else y`, `False and ...`), a statement after `return`/`raise`/
    `break`/`continue` in its block, and the body of a function, class or lambda defined inside
    (fail-closed: what only such a body runs does not count). A string inside a literal
    `for <name> in ("a", "b"):` loop is counted once per name, `{<name>}` replaced."""
    functions = {
        n.name: n
        for n in tree.body
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name != "downgrade"
    }
    module_values: dict[str, list[ast.expr]] = {}
    for n in tree.body:
        if isinstance(n, ast.Assign | ast.AnnAssign) and n.value is not None:
            for target in n.targets if isinstance(n, ast.Assign) else [n.target]:
                if isinstance(target, ast.Name):
                    module_values.setdefault(target.id, []).append(n.value)

    found: list[str] = []
    produced: set[int] = set()
    ran: set[str] = set()

    def local_values(fn: ast.AST) -> dict[str, list[ast.expr]]:
        values: dict[str, list[ast.expr]] = {}
        pending = list(ast.iter_child_nodes(fn))
        while pending:
            node = pending.pop()
            if isinstance(node, _SCOPES):
                continue
            if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign) and node.value:
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(target, ast.Name):
                        values.setdefault(target.id, []).append(node.value)
            pending.extend(ast.iter_child_nodes(node))
        return values

    def produce(
        expr: ast.AST, local: dict[str, list[ast.expr]], loops: list[tuple[str, list[str]]]
    ) -> None:
        pending: list[ast.AST] = [expr]
        while pending:
            node = pending.pop()
            if isinstance(node, ast.Lambda) or id(node) in produced:
                continue
            produced.add(id(node))
            if isinstance(node, ast.Constant | ast.JoinedStr) and (
                isinstance(node, ast.JoinedStr) or isinstance(node.value, str)
            ):
                sql = [_string_text(node, text)]
                for var, names in loops:
                    if "{" + var + "}" in "".join(sql):
                        sql = [s.replace("{" + var + "}", n) for s in sql for n in names]
                found.extend(sql)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                for value in local.get(node.id) or module_values.get(node.id, []):
                    produce(value, local if node.id in local else {}, loops)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                helper = functions.get(node.func.id)
                if helper is not None:
                    for ret in ast.walk(helper):
                        if isinstance(ret, ast.Return) and ret.value is not None:
                            produce(ret.value, local_values(helper), [])
            if isinstance(node, ast.JoinedStr):  # its literal parts are in its own text
                pending.extend(v.value for v in node.values if isinstance(v, ast.FormattedValue))
            else:
                pending.extend(ast.iter_child_nodes(node))

    def run(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if fn.name in ran:
            return
        ran.add(fn.name)
        local = local_values(fn)

        def visit_expr(node: ast.AST, loops: list[tuple[str, list[str]]]) -> None:
            if isinstance(node, _SCOPES):
                return
            if isinstance(node, ast.IfExp) and isinstance(node.test, ast.Constant):
                visit_expr(node.body if node.test.value else node.orelse, loops)
                return
            if isinstance(node, ast.BoolOp):
                for value in node.values:
                    visit_expr(value, loops)
                    if isinstance(value, ast.Constant) and (
                        bool(value.value) is isinstance(node.op, ast.Or)
                    ):
                        break  # `False and ...` / `True or ...`: the rest never runs
                return
            if isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else None
                if name == "execute":
                    for argument in [*node.args, *(k.value for k in node.keywords)]:
                        produce(argument, local, loops)
                if isinstance(node.func, ast.Name) and node.func.id in functions:
                    run(functions[node.func.id])
            for child in ast.iter_child_nodes(node):
                visit_expr(child, loops)

        def visit_block(body: list[ast.stmt], loops: list[tuple[str, list[str]]]) -> None:
            for stmt in body:
                if isinstance(stmt, ast.Assert | ast.FunctionDef | ast.AsyncFunctionDef):
                    pass
                elif isinstance(stmt, ast.ClassDef):
                    pass
                elif isinstance(stmt, ast.If | ast.While):
                    if isinstance(stmt.test, ast.Constant):
                        taken = bool(stmt.test.value)
                        visit_block(stmt.body if taken else stmt.orelse, loops)
                        if isinstance(stmt, ast.While) and taken:
                            visit_block(stmt.orelse, loops)
                    else:
                        visit_expr(stmt.test, loops)
                        visit_block(stmt.body, loops)
                        visit_block(stmt.orelse, loops)
                elif isinstance(stmt, ast.For | ast.AsyncFor):
                    visit_expr(stmt.iter, loops)
                    names = _literal_names(stmt.iter)
                    inner = loops
                    if names is not None and isinstance(stmt.target, ast.Name):
                        inner = [*loops, (stmt.target.id, names)]
                    visit_block(stmt.body, inner)
                    visit_block(stmt.orelse, loops)
                elif isinstance(stmt, ast.With | ast.AsyncWith):
                    for item in stmt.items:
                        visit_expr(item.context_expr, loops)
                    visit_block(stmt.body, loops)
                elif isinstance(stmt, ast.Try | ast.TryStar):
                    visit_block(stmt.body, loops)
                    for handler in stmt.handlers:
                        visit_block(handler.body, loops)
                    visit_block(stmt.orelse, loops)
                    visit_block(stmt.finalbody, loops)
                elif isinstance(stmt, ast.Match):
                    visit_expr(stmt.subject, loops)
                    for case in stmt.cases:
                        visit_block(case.body, loops)
                else:
                    for child in ast.iter_child_nodes(stmt):
                        visit_expr(child, loops)
                if isinstance(stmt, ast.Return | ast.Raise | ast.Break | ast.Continue):
                    break  # nothing after it in this block runs

        visit_block(fn.body, [])

    run(upgrade)
    return found


def _upgrade_sql(text: str) -> tuple[str | None, str | None]:
    """The SQL `upgrade()` executes (_executed_sql), joined one statement per line, or
    (None, reason) when the gate cannot be sure which `upgrade` alembic runs."""
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return None, f"does not parse ({exc.msg}, line {exc.lineno})"
    problem = _upgrade_binding_problem(tree)
    if problem:
        return None, problem
    upgrade = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "upgrade")
    return "\n".join(_executed_sql(text, tree, upgrade)), None


def _restored_tables(text: str, constants: dict[str, str]) -> set[str]:
    """The tables only `downgrade()` creates: named by a create statement inside a module-level
    `def downgrade()` and by none anywhere else in the file (comments and strings included, so
    a table upgrade() makes out of the gate's sight is never one of them)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()

    def tables(source: str) -> set[str]:
        source = _expand_table_loops(_resolve_name_constants(source, constants)[0])
        return set(CREATE_TABLE.findall(source)) | set(SQL_CREATE_TABLE.findall(source))

    inside: set[str] = set()
    outside = text
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "downgrade":
            segment = ast.get_source_segment(text, node) or ""
            inside |= tables(segment)
            outside = outside.replace(segment, "")
    return inside - tables(outside)


def check_postgres_rls(root: pathlib.Path) -> list[str]:
    findings: list[str] = []
    files = sorted(root.glob(MIGRATIONS_GLOB))
    if not files:
        return [f"postgres_rls: no migrations matched {MIGRATIONS_GLOB} -- nothing to check"]
    for f in files:
        raw = f.read_text(errors="ignore")
        text, unresolved = _resolve_name_constants(raw)
        text = _expand_table_loops(text)
        escaped = _escaped(text)
        rel = f.relative_to(root)
        for arg in unresolved:
            findings.append(
                f"{rel}: op.create_table({arg[:40]}...) names its table in a way this gate "
                "cannot resolve; use a string literal or a module-level string constant"
            )
        tables = set(CREATE_TABLE.findall(text)) | set(SQL_CREATE_TABLE.findall(text))
        upgrade, unreadable = _upgrade_sql(raw)
        if unreadable and tables - escaped:
            findings.append(f"{rel}: upgrade() cannot be read: {unreadable}")
        # The SQL upgrade() executes, with the same name resolution.
        constants = dict(NAME_CONSTANT.findall(raw))
        executed = _resolve_name_constants(upgrade or "", constants)[0]
        restored = _restored_tables(raw, constants)
        policy_re = r"CREATE POLICY\s+\w+\s+ON\s+{t}\b(.*?)[\"']\s*\)"
        for t in sorted(tables):
            if t in escaped:
                continue
            # A table is protected only by what upgrade() executes, unless only downgrade()
            # (re)creates it: it then does not exist after the upgrade and is read as before.
            scope, where = (text, "") if t in restored else (executed, " in upgrade()")
            if not re.search(rf"ALTER TABLE\s+{t}\s+ENABLE ROW LEVEL SECURITY", scope, re.I):
                findings.append(f"{rel}: table '{t}' has no ENABLE ROW LEVEL SECURITY{where}")
            if not re.search(rf"ALTER TABLE\s+{t}\s+FORCE ROW LEVEL SECURITY", scope, re.I):
                findings.append(f"{rel}: table '{t}' has no FORCE ROW LEVEL SECURITY{where}")
            if not re.search(rf"CREATE POLICY\s+\w+\s+ON\s+{t}\b", scope, re.I):
                findings.append(f"{rel}: table '{t}' has no CREATE POLICY{where}")
            policies = re.findall(policy_re.format(t=t), text, re.I | re.S)
            for body in policies:
                if re.search(r"USING\s*\(\s*true\s*\)", body, re.I):
                    findings.append(f"{rel}: table '{t}' has an allow-all policy USING (true)")
    return findings


def check_s3_identity(root: pathlib.Path) -> list[str]:
    findings: list[str] = []
    for f in sorted(root.glob(S3_IDENTITY_GLOB)):
        text = f.read_text(errors="ignore")
        rel = f.relative_to(root)
        if str(rel) in _escaped(text):
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            findings.append(f"{rel}: unparseable identity file ({exc})")
            continue
        for ident in data.get("identities", []):
            if str(ident.get("name", "")).lower() == "anonymous" or not ident.get("credentials"):
                name = ident.get("name")
                findings.append(f"{rel}: identity '{name}' allows unauthenticated access")
    return findings


FINDERS = {"postgres_rls": check_postgres_rls, "s3_identity": check_s3_identity}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--backends", default="", help="comma-separated DATASTORE_BACKENDS")
    p.add_argument("--root", default=str(REPO))
    p.add_argument("--fail-on-exposure", action="store_true")
    args = p.parse_args(argv)

    backends = [b.strip() for b in args.backends.split(",") if b.strip()]
    if not backends:
        print("N/A -- no datastore backends declared")
        return 0
    unknown = [b for b in backends if b not in FINDERS]
    if unknown:
        print(f"MISCONFIGURED: no finder for backend(s) {unknown}")
        return 2

    root = pathlib.Path(args.root)
    findings = [f for b in backends for f in FINDERS[b](root)]
    if findings:
        print("DATASTORE EXPOSURE RISK:")
        for f in findings:
            print(f"  {f}")
        return 1 if args.fail_on_exposure else 0
    print(f"data_exposure_check OK -- {len(backends)} backend(s) checked: {', '.join(backends)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
