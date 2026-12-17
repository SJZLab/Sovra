"""FTF-1003-P4-A8 -- no endpoint key on a command line in the real-GPU proofs.

The BYOC real-GPU proof (tests/integration/test_ftf_1003_p4_real_gpu_byoc.py) used to paste the
endpoint key into the `kubectl exec ... python -c <script>` argv, where it is visible to every
process listing on the operator's host and in the API server's audit log of the exec. It now sends
the address and the key on stdin (`exec -i`), as test_ftf_1004_p3_real_gpu_byoc.py does.

  A1  static (FTF-1003-P4-A8-F1, Control-plane ruling 2026-12-17): no secret reaches a spawned
      command line (`subprocess.*`, `os.system`/`popen`/`exec*`/`spawn*`/`posix_spawn*`,
      `asyncio.create_subprocess_*`, by module or by a name imported from it):
      - in EVERY tests/integration proof that spawns a process, by VALUE: a secret is a value from
        outside the test -- an environment lookup of a key-bearing setting (`os.environ[NAME]`,
        `.get`, `.pop`, `os.getenv` of an upper-case *_KEY / *_TOKEN / *_SECRET / *_PASSWORD
        name) or a secret reader's result (`resolve_secret_ref(...)` and the like) -- and every
        name it taints, to a fixed point, per function and at module level (assignments, lists,
        concatenation, f-strings, subscripts, `+=`, `.append`/`.extend`, string-building calls
        and splits (`shlex.split`, `str.split`; FTF-1003-P4-A8-F2);
        never an arbitrary call's result). A throwaway literal the harness makes up itself (an
        OpenBao dev root token, a kind token minted in the test, a key-setting NAME passed with
        `docker -e`) is not a credential: its exposure on an ephemeral CI container's command line
        leaks nothing real, so it is out of scope by design;
      - in the real-GPU proofs, where real external keys are handed in, also by NAME: a name or an
        attribute that carries a key, token, secret or password, used directly in the command line
        or passed to a helper that puts it there.
      Helpers ("carriers": a parameter that reaches a command line, directly or through the
      helper's own names) are matched at their call sites by BARE name only: a method, an
      attribute call or a key passed through two helper levels is not followed.
      Known misses (pre-review probes; no real proof has any of these shapes): a closure over an
      enclosing function's name, `self.x = secret` read in another method, a secret returned by
      a local helper, a lower-case env name, a copy of `os.environ`, an env name held in a
      constant, an `async def` carrier, a secret read from a file, and a value passed through a
      non-string call such as `base64.b64encode`. The scan is flow-insensitive, so a name later
      reassigned to a literal stays tainted (errs on the safe side).
  A2  the scan itself: each leak shape is RED (in-memory sources, and the cmd-variable fault on the
      real BYOC proof); each out-of-scope shape (stdin, a throwaway literal, an env NAME, env=,
      a non-spawner `run`, a call result) is GREEN.
  A3  the exit-2 contract holds: run with no inputs, the BYOC proof exits 2 with BLOCKED_EXTERNAL
      on its first missing input, never 0 or 1; and its client script reads the key from stdin.

Run: python3 tests/tasks/test_ftf_1003_p4_a8.py
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INTEGRATION = ROOT / "tests" / "integration"
BYOC = INTEGRATION / "test_ftf_1003_p4_real_gpu_byoc.py"
CRITERION = "FTF-1003-P4-A8"
FAILURES: list[str] = []
# Spawners, matched by the called name (bare or attribute): FTF-1003-P4-A8-F1 adds os.system /
# os.popen, the os.exec* and os.spawn* families, os.posix_spawn* and asyncio's create_subprocess_*.
ARGV_SPAWNERS = {
    "run",
    "Popen",
    "check_output",
    "check_call",
    "call",
    "getoutput",
    "getstatusoutput",
}
SHELL_SPAWNERS = {"system", "popen", "create_subprocess_shell"}
EXEC_SPAWNERS = {
    *(f"exec{s}" for s in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe")),
    *(f"spawn{s}" for s in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe")),
    "create_subprocess_exec",
}
POSIX_SPAWNERS = {"posix_spawn", "posix_spawnp"}
SPAWNERS = ARGV_SPAWNERS | SHELL_SPAWNERS | EXEC_SPAWNERS | POSIX_SPAWNERS
# A string naming a key-bearing setting, or a name that holds one.
KEY_TEXT = re.compile(r"(?i)(api_key|_key$|token|secret|password)")
KEY_NAME = re.compile(r"(?i)(^key$|api_key|_key$|token|secret|password)")
# A call whose result is a secret read from outside the test (OpenBao, the secret manager).
SECRET_READER = re.compile(r"(?i)(resolve_secret|read_secret|get_secret|secret_value)")


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CRITERION}-{label}]{'' if ok else ' ' + detail}")
    if not ok:
        FAILURES.append(label)


SPAWN_MODULES = ("subprocess", "os", "asyncio")
MODULE_SPAWNERS = {
    "subprocess": ARGV_SPAWNERS,
    "os": {"system", "popen"}
    | {n for n in EXEC_SPAWNERS if n.startswith(("exec", "spawn"))}
    | POSIX_SPAWNERS,
    "asyncio": {"create_subprocess_exec", "create_subprocess_shell"},
}
# Bare spawner names imported from a spawn module in the file being scanned -> the spawner.
_IMPORTED: dict[str, str] = {}


def _called(node: ast.Call) -> str | None:
    """The spawner's name when the call is `subprocess.X` / `os.X` / `asyncio.X` (or `sp.X` for
    `import subprocess as sp`), or a bare name imported from one of those modules; else None."""
    func = node.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        module = _MODULE_ALIASES.get(func.value.id)
        if module is not None and func.attr in MODULE_SPAWNERS[module]:
            return func.attr
        return None
    if isinstance(func, ast.Name) and func.id in _IMPORTED:
        return _IMPORTED[func.id]
    return None


_MODULE_ALIASES: dict[str, str] = {m: m for m in SPAWN_MODULES}


def _bind_imports(tree: ast.AST) -> None:
    _IMPORTED.clear()
    _MODULE_ALIASES.clear()
    _MODULE_ALIASES.update({m: m for m in SPAWN_MODULES})
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in SPAWN_MODULES:
                    _MODULE_ALIASES[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module in SPAWN_MODULES:
            for alias in node.names:
                if alias.name in MODULE_SPAWNERS[node.module]:
                    _IMPORTED[alias.asname or alias.name] = alias.name


def _spawn_argvs(node: ast.Call) -> list[ast.expr]:
    """The expressions that become a spawned process's command line."""
    name = _called(node)
    if name in ARGV_SPAWNERS or name in SHELL_SPAWNERS:
        if node.args:
            return [node.args[0]]
        return [kw.value for kw in node.keywords if kw.arg in ("args", "cmd", "command")]
    if name in EXEC_SPAWNERS:
        args = list(node.args)
        # the `e` variants take the environment last: not a command line
        return args[:-1] if name.endswith("e") and name != "create_subprocess_exec" else args
    if name in POSIX_SPAWNERS:
        return list(node.args[:2])
    return []


# Calls whose result carries their input's value (string building), so taint flows through them.
PASS_THROUGH = {
    "str", "repr", "format", "join", "replace", "strip", "lstrip", "rstrip", "encode", "decode",
    "quote", "lower", "upper", "removeprefix", "removesuffix", "get", "getenv", "pop", "list",
    "tuple", "shlex_quote", "dumps",
    # FTF-1003-P4-A8-F2: a split keeps every piece of its input (`shlex.split`, `str.split`)
    "split", "rsplit", "splitlines",
}  # fmt: skip


def _key_setting(node: ast.AST | None) -> bool:
    """A literal naming a key-bearing setting (an upper-case name such as SOVRA_..._API_KEY)."""
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and KEY_TEXT.search(node.value) is not None
        and node.value.upper() == node.value
    )


def _is_environ(node: ast.AST) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
        isinstance(node, ast.Name) and node.id == "environ"
    )


def _env_lookup(expr: ast.AST) -> bool:
    """`os.environ[NAME]`, `os.environ.get(NAME)` / `.pop(NAME)` or `os.getenv(NAME)` of a
    key-bearing setting: a value from outside the test. The bare literal is only a name."""
    if isinstance(expr, ast.Subscript):
        return _is_environ(expr.value) and _key_setting(expr.slice)
    if isinstance(expr, ast.Call) and expr.args:
        func = expr.func
        if isinstance(func, ast.Attribute) and func.attr in ("get", "pop"):
            return _is_environ(func.value) and _key_setting(expr.args[0])
        called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        return called == "getenv" and _key_setting(expr.args[0])
    return False


def _value_tainted(expr: ast.AST, names: set[str], name_seeds: bool = False) -> bool:
    """FTF-1003-P4-A8-F1: whether `expr`'s VALUE can hold a key. A key enters as an environment
    lookup of a key-bearing setting (an upper-case name such as SOVRA_..._API_KEY), a name or
    attribute that carries a key, a secret reader's result (`resolve_secret_ref(...)`), or a name
    in `names` (tainted earlier). It flows through containers, concatenation, f-strings,
    subscripts and string-building calls, never through an arbitrary call's result (an engine
    built from a URL with a password is not that password)."""
    if _env_lookup(expr):
        return True
    if isinstance(expr, ast.Constant):
        return False
    if isinstance(expr, ast.Name):
        return expr.id in names or (name_seeds and KEY_NAME.search(expr.id) is not None)
    if isinstance(expr, ast.Attribute):
        if name_seeds and KEY_NAME.search(expr.attr) is not None:
            return True
        return _value_tainted(expr.value, names, name_seeds)
    if isinstance(expr, ast.Call):
        func = expr.func
        called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if SECRET_READER.search(called or ""):
            return True  # a secret reader's result
        if called in PASS_THROUGH:
            parts: list[ast.AST] = [*expr.args, *(kw.value for kw in expr.keywords)]
            if isinstance(func, ast.Attribute):
                parts.append(func.value)
            return any(_value_tainted(part, names, name_seeds) for part in parts)
        return False
    if isinstance(expr, ast.Lambda | ast.FunctionDef | ast.AsyncFunctionDef):
        return False
    return any(_value_tainted(child, names, name_seeds) for child in ast.iter_child_nodes(expr))


def key_bearing(expr: ast.AST, name_seeds: bool = False) -> bool:
    """True when `expr`'s value can hold a key by itself (no earlier assignment considered)."""
    return _value_tainted(expr, set(), name_seeds)


def _tainted(expr: ast.AST, names: set[str]) -> bool:
    """Taint propagation: value seeds only (a name never seeds a flow)."""
    return _value_tainted(expr, names)


def _own_nodes(scope: ast.AST) -> list[ast.AST]:
    """The nodes of a module or function body, not descending into nested functions."""
    found: list[ast.AST] = []
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        found.append(node)
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            stack.extend(ast.iter_child_nodes(node))
    return found


def _targets(target: ast.AST) -> list[str]:
    return [n.id for n in ast.walk(target) if isinstance(n, ast.Name)]


def taint(scope: ast.AST, inherited: set[str]) -> set[str]:
    """FTF-1003-P4-A8-F1: the names of `scope` that can hold a key, to a fixed point: assigned
    from a key-bearing expression or from another tainted name (lists, concatenation, f-strings,
    tuple unpacking, `+=`, a loop over a tainted iterable), or grown by `.append`/`.extend`/
    `.insert`/`.add` with one."""
    names = set(inherited)
    nodes = _own_nodes(scope)
    changed = True
    while changed:
        changed = False
        for node in nodes:
            marks: list[str] = []
            if isinstance(node, ast.Assign) and _tainted(node.value, names):
                marks = [t for target in node.targets for t in _targets(target)]
            elif isinstance(node, ast.AnnAssign | ast.AugAssign) and node.value is not None:
                if _tainted(node.value, names):
                    marks = _targets(node.target)
            elif isinstance(node, ast.NamedExpr) and _tainted(node.value, names):
                marks = _targets(node.target)
            elif isinstance(node, ast.For | ast.comprehension) and _tainted(node.iter, names):
                marks = _targets(node.target)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("append", "extend", "insert", "add")
                and isinstance(node.func.value, ast.Name)
                and any(_tainted(a, names) for a in node.args)
            ):
                marks = [node.func.value.id]
            new = set(marks) - names
            if new:
                names |= new
                changed = True
    return names


def leaks(source: str, filename: str = "<memory>", name_seeds: bool = False) -> list[str]:
    """Every place a key-bearing value reaches a spawned command line in `source`.

    Carriers (helpers whose parameter ends up in a command line) are matched at their call sites
    by the helper's BARE name only: a method (`self.run_cli(...)`), an attribute (`mod.cli(...)`)
    or a key passed through two helper levels is not followed (FTF-1003-P4-A8-F1, A2)."""
    tree = ast.parse(source, filename)
    _bind_imports(tree)
    found: list[str] = []
    carriers: dict[str, set[int]] = {}
    keywords: dict[str, set[str]] = {}
    variadic: set[str] = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue
        positional = [a.arg for a in fn.args.posonlyargs + fn.args.args]
        named = positional + [a.arg for a in fn.args.kwonlyargs]
        star = fn.args.vararg.arg if fn.args.vararg else None
        # a parameter reaches the command line directly or through the function's own names
        flows = {p: taint(fn, {p}) for p in named + ([star] if star else [])}
        for call in _own_nodes(fn):
            if not isinstance(call, ast.Call):
                continue
            for argv in _spawn_argvs(call):
                hit = [p for p, held in flows.items() if _tainted(argv, held - (set(flows) - {p}))]
                for p in hit:
                    if p == star:
                        variadic.add(fn.name)
                    if p in positional:
                        carriers.setdefault(fn.name, set()).add(positional.index(p))
                    if p in named:
                        keywords.setdefault(fn.name, set()).add(p)
    module_names = taint(tree, set())
    scopes: list[tuple[ast.AST, set[str]]] = [(tree, module_names)]
    scopes += [
        (fn, taint(fn, module_names))
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    for scope, names in scopes:
        for call in _own_nodes(scope):
            if not isinstance(call, ast.Call):
                continue
            if any(_value_tainted(argv, names, name_seeds) for argv in _spawn_argvs(call)):
                found.append(f"{filename}:{call.lineno} key in a spawned command line")
            callee = getattr(call.func, "id", None)
            if callee is None:
                continue
            carried = [
                arg
                for index, arg in enumerate(call.args)
                if callee in variadic or index in carriers.get(callee, set())
            ]
            carried += [kw.value for kw in call.keywords if kw.arg in keywords.get(callee, set())]
            if any(_value_tainted(arg, names, name_seeds) for arg in carried):
                found.append(
                    f"{filename}:{call.lineno} key passed to {callee}(), "
                    "which puts it in a command line"
                )
    return sorted(set(found))


def spawning_proofs() -> list[Path]:
    """FTF-1003-P4-A8-F1 (A3): every tests/integration proof that spawns a process."""
    found = []
    for path in sorted(INTEGRATION.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        _bind_imports(tree)
        if any(isinstance(n, ast.Call) and _spawn_argvs(n) for n in ast.walk(tree)):
            found.append(path)
    return found


PROOFS = spawning_proofs()


def scan_real_gpu(source: str, filename: str) -> list[str]:
    """A real-GPU proof: value seeds, plus name seeds used directly in a command line."""
    return leaks(source, filename, name_seeds=True)


def check_static() -> None:
    real_gpu = sorted(INTEGRATION.glob("*real_gpu*.py"))
    check(
        "A1-proofs-found",
        len(PROOFS) >= 100 and len(real_gpu) >= 9 and BYOC in PROOFS,
        f"{len(PROOFS)} spawning proofs, {len(real_gpu)} real-GPU proofs",
    )
    # value seeds and their taint: every integration proof that spawns a process
    for proof in PROOFS:
        found = leaks(proof.read_text(encoding="utf-8"), proof.name)
        check("A1-no-secret-value-in-argv", not found, "; ".join(found))
    # plus name seeds, argv-direct, where real external keys live: the real-GPU proofs
    for proof in real_gpu:
        found = scan_real_gpu(proof.read_text(encoding="utf-8"), proof.name)
        check("A1-no-key-name-in-argv", not found, "; ".join(found))


# RED in every integration proof (value seeds and their taint).
SHAPES = {
    "f-string into python -c (the old A8 shape)": """
import os, subprocess
def from_client(script):
    subprocess.run(["kubectl", "exec", "pod", "--", "python", "-c", script])
def main():
    from_client(LOAD.replace("x", f"{os.environ['SOVRA_FTF1003_API_KEY']!r}"))
""",
    "env key directly in the argv": """
import os, subprocess
subprocess.run(["curl", "-H", "Authorization: Bearer " + os.environ["SOVRA_TOKEN"], "u"])
""",
    "args= keyword": """
import os, subprocess
subprocess.check_output(args=["tool", os.environ.get("SOVRA_ENGINE_API_KEY")])
""",
    "a *args carrier (the proofs' cli helper)": """
import os, subprocess
def cli(*args):
    subprocess.run(["python", "-m", "workers.deploy", "serving", *args])
cli("start", "--api-key", os.environ["SOVRA_FTF1003_API_KEY"])
""",
    "a keyword call to the carrier": """
import os, subprocess
def from_client(script):
    subprocess.run(["kubectl", "exec", "pod", "--", "python", "-c", script])
from_client(script="key = " + repr(os.environ["SOVRA_FTF1003_API_KEY"]))
""",
    "a command list held in a variable (F1)": """
import os, subprocess
def main():
    cmd = ["tool", "--api-key", os.environ["SOVRA_FTF1003_API_KEY"]]
    subprocess.run(cmd)
""",
    "an env value in a neutral name (F1)": """
import os, subprocess
k = os.environ["SOVRA_GATEWAY_TOKEN"]
subprocess.run(["tool", k])
""",
    "a secret reader's result in a neutral name (F1)": """
import subprocess
from packages.litellm_client.secret_manager_integration import resolve_secret_ref
def main(ref, config):
    v = resolve_secret_ref(ref, config=config)
    subprocess.Popen(["tool", "--auth", v])
""",
    "a command list grown by append (F1)": """
import os, subprocess
def main():
    cmd = ["tool"]
    value = os.getenv("SOVRA_ADMIN_PASSWORD")
    cmd.append("--password=" + value)
    subprocess.run(cmd, check=True)
""",
    "an env token in an OpenBao-style -dev-root-token-id= argv (F1)": """
import os, subprocess
root = os.environ["SOVRA_OPENBAO_TOKEN"]
subprocess.Popen(["bao", "server", "-dev", f"-dev-root-token-id={root}"])
""",
    "os.system (F1)": """
import os
os.system("curl -H 'Authorization: Bearer " + os.environ["SOVRA_API_KEY"] + "' u")
""",
    "os.execv (F1)": """
import os
os.execv("/usr/bin/tool", ["tool", os.environ["SOVRA_API_KEY"]])
""",
    "os.spawnv (F1)": """
import os
os.spawnv(os.P_WAIT, "/usr/bin/tool", ["tool", os.environ["SOVRA_API_KEY"]])
""",
    "asyncio.create_subprocess_exec (F1)": """
import asyncio, os
async def main():
    await asyncio.create_subprocess_exec("tool", os.environ["SOVRA_API_KEY"])
""",
    "asyncio.create_subprocess_shell (F1)": """
import asyncio, os
async def main():
    await asyncio.create_subprocess_shell("tool " + os.environ["SOVRA_API_KEY"])
""",
    "from subprocess import run (F1)": """
import os
from subprocess import run as go
go(["tool", os.environ["SOVRA_API_KEY"]])
""",
    # one shape per sub-rule (pre-review advisory, Control-plane ruling): each is RED only by the
    # rule it names, so dropping that rule alone reddens the scan
    "os.environ.pop seed alone (F1)": """
import os, subprocess
subprocess.run(["tool", os.environ.pop("SOVRA_API_KEY")])
""",
    "a command list grown by .extend alone (F1)": """
import os, subprocess
def main():
    cmd = ["tool"]
    cmd.extend(["--api-key", os.environ["SOVRA_API_KEY"]])
    subprocess.run(cmd)
""",
    "a command list grown by += alone (F1)": """
import os, subprocess
def main():
    cmd = ["tool"]
    cmd += ["--api-key", os.environ["SOVRA_API_KEY"]]
    subprocess.run(cmd)
""",
    "a loop target over tainted values (F1)": """
import os, subprocess
def main():
    for v in [os.environ["SOVRA_API_KEY"]]:
        subprocess.run(["tool", v])
""",
    "a module-level secret used inside a function (F1)": """
import os, subprocess
KEY_VALUE = os.environ["SOVRA_API_KEY"]
def main():
    subprocess.run(["tool", KEY_VALUE])
""",
    "os.popen (F1)": """
import os
os.popen("tool " + os.environ["SOVRA_API_KEY"])
""",
    "os.posix_spawn (F1)": """
import os
os.posix_spawn("/usr/bin/tool", ["tool", os.environ["SOVRA_API_KEY"]], {})
""",
    "subprocess.check_call (F1)": """
import os, subprocess
subprocess.check_call(["tool", os.environ["SOVRA_API_KEY"]])
""",
    "subprocess.call (F1)": """
import os, subprocess
subprocess.call(["tool", os.environ["SOVRA_API_KEY"]])
""",
    "shlex.split of a string carrying the key (F2)": """
import os, shlex, subprocess
subprocess.run(shlex.split("curl -H " + os.environ["SOVRA_API_KEY"]))
""",
    "shlex.split of an f-string with a tainted name (F2)": """
import os, shlex, subprocess
def main():
    key_value = os.environ["SOVRA_API_KEY"]
    subprocess.run(shlex.split(f"curl -H {key_value} u"))
""",
    "shlex.split of a tainted command variable (F2)": """
import os, shlex, subprocess
def main():
    cmd = "curl -H " + os.environ["SOVRA_API_KEY"]
    subprocess.run(shlex.split(cmd))
""",
    "str.split of a string carrying the key (F2)": """
import os, subprocess
subprocess.run(("curl -H " + os.environ["SOVRA_API_KEY"]).split())
""",
    "str.rsplit of a string carrying the key (F2)": """
import os, subprocess
subprocess.run(("curl -H " + os.environ["SOVRA_API_KEY"]).rsplit(" "))
""",
    "str.splitlines of a string carrying the key (F2)": """
import os, subprocess
subprocess.run(("tool\\n" + os.environ["SOVRA_API_KEY"]).splitlines())
""",
    "subprocess.getoutput (F1)": """
import os, subprocess
subprocess.getoutput("tool " + os.environ["SOVRA_API_KEY"])
""",
}
# RED only with name seeds (argv-direct), as on the real-GPU proofs.
NAME_SHAPES = {
    "a local key variable in the argv": """
import subprocess
def main(key):
    subprocess.Popen(["tool", "--api-key", key])
""",
    "secret attribute": """
import subprocess
def main(conf):
    subprocess.run(["tool", conf.secret])
""",
}
# GREEN everywhere: nothing from outside the test reaches a command line.
CLEAN = {
    "stdin, the A8 shape": """
import json, os, subprocess
def from_client(script, payload):
    subprocess.run(["kubectl", "exec", "-i", "pod", "--", "python", "-c", script],
                   input=json.dumps(payload))
def main():
    from_client("print(1)", ["http://x", os.environ["SOVRA_FTF1003_API_KEY"]])
    context = os.environ["SOVRA_SERVING_BYOC_CONTEXT"]
    subprocess.run(["kubectl", "--context", context, "get", "nodes"])
""",
    "a throwaway literal OpenBao dev root token (made up by the harness)": """
import subprocess
ROOT_TOKEN = "dev-root-" + "test"
subprocess.Popen(["bao", "server", "-dev", f"-dev-root-token-id={ROOT_TOKEN}"])
""",
    "an env var NAME passed with docker -e (the value goes by the environment)": """
import os, subprocess
env = {"LITELLM_MASTER_KEY": "sk-made-up"}
flags = [i for k in env for i in ("-e", k)]
subprocess.run(["docker", "run", *flags, "img"], env={**os.environ, **env})
""",
    "an env key in env= only": """
import os, subprocess
subprocess.run(["tool"], env={"TOKEN": os.environ["SOVRA_API_KEY"]})
""",
    "a .run method of some other object is not a spawner": """
import os
class Pool:
    def run(self, args):
        return args
pool = Pool()
pool.run(["tool", os.environ["SOVRA_API_KEY"]])
""",
    "asyncio.run and a local run() are not spawners": """
import asyncio, os
def run(args):
    return args
run([os.environ["SOVRA_API_KEY"]])
asyncio.run(main(os.environ["SOVRA_API_KEY"]))
""",
    "an engine built from a password URL is not the password": """
import os, subprocess
from sqlalchemy import create_engine
engine = create_engine(os.environ["SOVRA_DATABASE_PASSWORD"])
ids = seed(engine)
subprocess.run(["tool", str(ids["a"])])
""",
}


def check_scan() -> None:
    for label, source in SHAPES.items():
        check("A2-shape-red", bool(leaks(source)), label)
    for label, source in NAME_SHAPES.items():
        check("A2-name-shape-red", bool(leaks(source, name_seeds=True)), label)
        check("A2-name-shape-value-mode-green", leaks(source) == [], label)
    for label, source in CLEAN.items():
        found = leaks(source) + leaks(source, name_seeds=False)
        check("A2-clean-green", found == [], f"{label}: {found}")
    # the cmd-variable fault on the real BYOC proof: the key held in a neutral name and pasted
    # into the client's command, as the pre-A8 proof did through a variable
    real = BYOC.read_text(encoding="utf-8")
    call = (
        "        statuses = json.loads(from_client(LOAD, "
        '[url, os.environ["SOVRA_FTF1003_API_KEY"]]) or "[]")\n'
    )
    faulted = real.replace(
        call,
        '        v = os.environ["SOVRA_FTF1003_API_KEY"]\n'
        '        statuses = json.loads(from_client(LOAD + v, [url, v]) or "[]")\n',
    )
    named = real.replace(
        call,
        call + '        subprocess.run(["kubectl", "annotate", "pod", "x", f"k={engine_key}"])\n',
    )
    check(
        "A2-real-proof-name-seed-fault-red (a key-named value in a real-GPU proof's command line)",
        bool(scan_real_gpu(named, BYOC.name)) and scan_real_gpu(real, BYOC.name) == [],
    )
    # FTF-1003-P4-A8-F2: the key pasted into a shlex.split command line in the real proof
    shlexed = real.replace(
        call,
        call
        + '        subprocess.run(shlex.split("kubectl annotate pod x k=" + '
        + 'os.environ["SOVRA_FTF1003_API_KEY"]))\n',
    )
    check(
        "A2-real-proof-shlex-fault-red",
        shlexed != real and bool(leaks(shlexed, BYOC.name)),
    )
    check(
        "A2-real-proof-cmd-variable-fault-red",
        real.count(call) == 1 and bool(leaks(faulted, BYOC.name)) and leaks(real, BYOC.name) == [],
    )


def check_exit_two() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("SOVRA_")}
    done = subprocess.run(
        [sys.executable, str(BYOC)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120
    )
    check(
        "A3-exit-two",
        done.returncode == 2
        and done.stdout.strip() == "BLOCKED_EXTERNAL: SOVRA_DATABASE_URL is not set",
        f"rc={done.returncode} {done.stdout[-300:]} {done.stderr[-300:]}",
    )
    source = BYOC.read_text(encoding="utf-8")
    check(
        "A3-stdin-script",
        "url, key = json.loads(sys.stdin.readline())" in source
        and "sys.argv" not in source.split('LOAD = """', 1)[1].split('"""', 1)[0],
    )
    check("A3-exec-interactive", '"exec",\n            "-i",' in source)
    check("A3-payload-on-stdin", 'input=json.dumps(payload) + "\\n",' in source)


def main() -> int:
    check_static()
    check_scan()
    check_exit_two()
    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) FAILED: {sorted(set(FAILURES))}")
        return 1
    print(f"\nall {CRITERION} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
