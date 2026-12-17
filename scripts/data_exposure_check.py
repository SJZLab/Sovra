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
                   as SQL that `upgrade()` passes to an `.execute(...)` call
                   (_executed_sql): the call's SQL argument, rendered without
                   its SQL comments, in a live statement of `upgrade()` or of
                   a module-level function it calls (never `downgrade()`).
                   Only a table that `downgrade()` alone creates is read from
                   the whole file. A migration whose `upgrade` the gate cannot
                   be sure of (not exactly one plain, undecorated module-level
                   `def upgrade`, a binding of the name it can see, `exec`/
                   `eval`/`compile`, or a file that does not parse) is a
                   finding. (GOV-F13: a migration that dropped FORCE from
                   upgrade() but re-issued it in downgrade() passed.)
                   A `create_table` whose name cannot be resolved is itself a
                   finding: the gate never passes a table it could not name.
  s3_identity   -- SeaweedFS/S3 identity files must not define an `anonymous`
                   identity (unauthenticated access).

What this static read cannot see: a LATER migration that changes a table it already passed
(`DROP POLICY` plus `CREATE POLICY ... USING (true)`, `NO FORCE ROW LEVEL SECURITY`, a table made
by raw SQL in another schema, a role given BYPASSRLS). Those are judged on the migrated database
itself by tests/integration/test_rls_end_state.py (CI job rls-end-state-integration, selected
for every pull request that changes a migration).

Known static limits of the upgrade() read. Each is a way a migration can pass this gate without
the statement running; none of them is reported here. Every one ends as a table without row-level
security enabled or forced, or without a policy, in the migrated catalog, which that same
end-state judge (rls-end-state-integration, merge-blocking for a migration change) reports:

* liveness of what a name or helper yields: every value bound to a local SQL variable counts
  (one in a dead branch, one bound after the use, a rewrite such as `sql = sql.replace(...)`),
  and so does every `return` of a helper the SQL argument calls (one in a dead branch, after an
  earlier `return`, or in a function nested inside it);
* a branch behind a runtime condition (`if`, a conditional expression, a subscript or call that
  may not run its argument), an `except` handler and a loop that may not iterate are read as
  running;
* rebinding `upgrade` in a way the parse does not show as a binding of the name: through
  `upgrade.__code__`, `sys.modules[...]`, a module `__dict__` or another attribute store;
* `.execute` called on an object that is not a database connection, or on a rebound `op`;
* FORCE (or ENABLE, or the policy) undone later in the same upgrade() (`NO FORCE ROW LEVEL
  SECURITY`, `DISABLE ROW LEVEL SECURITY`, `DROP POLICY`).
* a module-level helper that upgrade() reaches, rebound at module level after its def (for
  example `_rls = lambda: None`); only rebinding of `upgrade` itself is checked;
* row-level-security text that sits inside an SQL string literal of an executed statement (for
  example `op.execute("SELECT 'ALTER TABLE x FORCE ROW LEVEL SECURITY'")`);
* code after a branch that always returns, or after a constant test that is not a bare literal
  (`if True: return` followed by FORCE; `if not True:`), is read as running;
* a table upgrade() creates in a form the create-statement regex does not see (two spaces in
  `CREATE  TABLE`, `sa.Table(...).create(...)`) that downgrade() also re-creates: it is then
  treated as restored and judged on the whole file.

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


# SQL comments: a statement inside one is not run.
_SQL_COMMENT = re.compile(r"/\*.*?\*/|--[^\n]*", re.S)
# What an expression the gate does not read renders as: it adds nothing a rule can match.
_OPAQUE = "\x00"
# More renderings than this of one argument (alternatives multiply) and the rest are dropped.
_MAX_RENDERINGS = 64


def _executed_sql(text: str, tree: ast.Module, upgrade: ast.FunctionDef) -> list[str]:
    """The SQL `upgrade()` passes to `.execute(...)` calls (op.execute, connection.execute,
    bind.execute), with SQL comments (`-- ...`, `/* ... */`) removed.

    Read: the call's SQL argument only, its first positional argument (or `sqltext=`/
    `statement=`); bind parameters and other arguments never count. The argument is rendered
    from a string literal, an f-string, a `+` concatenation, `text(<sql>)`, a name bound to one
    of these (a local of the same function or a module-level constant) or the `return` of a
    module-level function it calls; anything else in it (another call, a string method, a
    conditional expression, a subscript) renders as nothing a rule can match. In an f-string a
    `{name}` field takes a literal string's value, a literal `for` loop's names, the one plain
    `name = "literal"` binding written before it at the top level of the same function, or else,
    when the name is not local to that function, the module constant of that name; any other
    local `{name}` (a parameter, a second binding, one in a branch or after the use) and any
    other field render as nothing.

    Calls read: those in the live statements of `upgrade()` and, at any depth, of each
    module-level function a live statement calls (never `downgrade()`). Not live: a string-only
    statement (a docstring), an `assert`, a branch behind a constant test (`if False:`,
    `while 0:`, `x if False else y`, `False and ...`), a statement after `return`/`raise`/
    `break`/`continue` in its block, and the body of a function, class or lambda defined inside.
    A call inside a literal `for <name> in ("a", "b"):` loop is read once per name. What this
    does not model is listed in the module docstring ("Known static limits")."""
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
    ran: set[str] = set()
    rendering: set[int] = set()

    def scope_nodes(fn: ast.AST) -> list[ast.AST]:
        """The nodes of a function's own scope (not of a function, class or lambda in it)."""
        nodes, pending = [], list(ast.iter_child_nodes(fn))
        while pending:
            node = pending.pop()
            if isinstance(node, _SCOPES):
                continue
            nodes.append(node)
            pending.extend(ast.iter_child_nodes(node))
        return nodes

    def local_values(fn: ast.AST) -> dict[str, list[ast.expr]]:
        values: dict[str, list[ast.expr]] = {}
        for node in scope_nodes(fn):
            if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign) and node.value:
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(target, ast.Name):
                        values.setdefault(target.id, []).append(node.value)
        return values

    def local_literal(fn: ast.AST, name: str, use: ast.AST) -> str | None:
        """A placeholder `{name}` in `fn`: the value of its one plain `name = "literal"` binding,
        a top-level statement of `fn` before the use; `_OPAQUE` when `name` is local to `fn`
        any other way (a parameter, a second binding, a branch, a later one); None when `name`
        is not local to `fn` (it then resolves as a module constant, or stays unresolved)."""
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            return None
        arguments = fn.args
        parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
        parameters += [a for a in (arguments.vararg, arguments.kwarg) if a is not None]
        stores = [
            n
            for n in scope_nodes(fn)
            if isinstance(n, ast.Name) and n.id == name and not isinstance(n.ctx, ast.Load)
        ]
        if not stores and all(a.arg != name for a in parameters):
            return None
        for stmt in fn.body:
            if (
                len(stores) == 1
                and isinstance(stmt, ast.Assign)
                and stmt.targets == [stores[0]]
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
                and stmt.lineno < getattr(use, "lineno", 0)
                and all(a.arg != name for a in parameters)
            ):
                return stmt.value.value
        return _OPAQUE

    def render(expr: ast.AST, fn: ast.AST | None, loops: list[tuple[str, list[str]]]) -> list[str]:
        """The SQL texts an expression in the SQL argument can be: a literal, an f-string, a
        `+` concatenation, `text(<sql>)`, a name bound to one of these, or a module helper's
        `return` of one. Anything else renders as `_OPAQUE` (nothing a rule can match)."""
        if id(expr) in rendering:
            return [_OPAQUE]  # a cycle through names or helpers
        rendering.add(id(expr))
        try:
            return render_inner(expr, fn, loops)[:_MAX_RENDERINGS]
        finally:
            rendering.discard(id(expr))

    def render_inner(
        expr: ast.AST, fn: ast.AST | None, loops: list[tuple[str, list[str]]]
    ) -> list[str]:
        loop_vars = {var for var, _ in loops}
        if isinstance(expr, ast.Constant):
            return [expr.value] if isinstance(expr.value, str) else [_OPAQUE]
        if isinstance(expr, ast.JoinedStr):
            parts = []
            for value in expr.values:
                if isinstance(value, ast.Constant):
                    parts.append(str(value.value))
                elif isinstance(value, ast.FormattedValue):
                    inner = value.value
                    if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                        parts.append(inner.value)
                    elif isinstance(inner, ast.Name) and inner.id in loop_vars:
                        parts.append("{" + inner.id + "}")
                    elif isinstance(inner, ast.Name):
                        local = local_literal(fn, inner.id, expr) if fn else None
                        parts.append("{" + inner.id + "}" if local is None else local)
                    else:
                        parts.append(_OPAQUE)
            return ["".join(parts)]
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            return [
                left + right
                for left in render(expr.left, fn, loops)
                for right in render(expr.right, fn, loops)
            ]
        if isinstance(expr, ast.Name) and isinstance(expr.ctx, ast.Load):
            if expr.id in loop_vars:
                return ["{" + expr.id + "}"]
            assigned = local_values(fn).get(expr.id) if fn else None
            if assigned:
                return [r for value in assigned for r in render(value, fn, loops)]
            module = module_values.get(expr.id)
            if module:
                return [r for value in module for r in render(value, None, [])]
            return [_OPAQUE]
        if isinstance(expr, ast.Call) and expr.args:
            func = expr.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name == "text":
                return render(expr.args[0], fn, loops)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            helper = functions.get(expr.func.id)
            if helper is not None:
                return [
                    r
                    for ret in ast.walk(helper)
                    if isinstance(ret, ast.Return) and ret.value is not None
                    for r in render(ret.value, helper, [])
                ]
        return [_OPAQUE]

    def execute(call: ast.Call, fn: ast.AST, loops: list[tuple[str, list[str]]]) -> None:
        """Count the SQL argument of an `.execute(...)` call: its first positional argument
        (or `sqltext=`/`statement=`); bind parameters and other arguments never count."""
        sql = call.args[0] if call.args else None
        for keyword in call.keywords:
            if sql is None and keyword.arg in {"sqltext", "statement"}:
                sql = keyword.value
        if sql is None:
            return
        for text_ in render(sql, fn, loops):
            texts = [text_]
            for var, names in loops:
                if "{" + var + "}" in "".join(texts):
                    texts = [t.replace("{" + var + "}", n) for t in texts for n in names]
            found.extend(_SQL_COMMENT.sub(" ", t) for t in texts)

    def run(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if fn.name in ran:
            return
        ran.add(fn.name)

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
                    execute(node, fn, loops)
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
    `def downgrade()` and by no create statement the regex sees anywhere else in the file
    (comments and strings included). A table upgrade() creates in a form the regex does not see
    can still land here; that is a stated known static limit (module docstring)."""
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
