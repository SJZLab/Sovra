"""FTF-1003-P4-A8 -- no endpoint key on a command line in the real-GPU proofs.

The BYOC real-GPU proof (tests/integration/test_ftf_1003_p4_real_gpu_byoc.py) used to paste the
endpoint key into the `kubectl exec ... python -c <script>` argv, where it is visible to every
process listing on the operator's host and in the API server's audit log of the exec. It now sends
the address and the key on stdin (`exec -i`), as test_ftf_1004_p3_real_gpu_byoc.py does.

  A1  static: in every tests/integration/*real_gpu*.py, no key-bearing value reaches the argv of a
      subprocess call -- neither directly nor through a parameter of a helper whose parameter ends
      up in an argv (the old `from_client(LOAD.replace(..., key))` shape). Key-bearing means an
      environment lookup or a name that carries a key, token, secret or password.
  A2  the scan itself: each historical leak shape is RED (scan of in-memory sources).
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
PROOFS = sorted((ROOT / "tests" / "integration").glob("*real_gpu*.py"))
BYOC = ROOT / "tests" / "integration" / "test_ftf_1003_p4_real_gpu_byoc.py"
CRITERION = "FTF-1003-P4-A8"
FAILURES: list[str] = []
SPAWNERS = {"run", "Popen", "check_output", "check_call", "call"}
# A string naming a key-bearing setting, or a name that holds one.
KEY_TEXT = re.compile(r"(?i)(api_key|_key$|token|secret|password)")
KEY_NAME = re.compile(r"(?i)(^key$|api_key|_key$|token|secret|password)")


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CRITERION}-{label}]{'' if ok else ' ' + detail}")
    if not ok:
        FAILURES.append(label)


def _spawn_argv(node: ast.Call) -> ast.expr | None:
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    if name not in SPAWNERS:
        return None
    if node.args:
        return node.args[0]
    for kw in node.keywords:
        if kw.arg == "args":
            return kw.value
    return None


def key_bearing(expr: ast.AST) -> bool:
    """True when `expr` reads a key-bearing setting or name anywhere inside it."""
    for sub in ast.walk(expr):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            if KEY_TEXT.search(sub.value) and sub.value.upper() == sub.value:
                return True  # an environment variable name such as SOVRA_..._API_KEY
        elif isinstance(sub, ast.Name) and KEY_NAME.search(sub.id):
            return True
        elif isinstance(sub, ast.Attribute) and KEY_NAME.search(sub.attr):
            return True
    return False


def leaks(source: str, filename: str = "<memory>") -> list[str]:
    """Every place a key-bearing value reaches a subprocess argv in `source`."""
    tree = ast.parse(source, filename)
    found: list[str] = []
    # Helpers whose parameters reach an argv: name -> {positional index}, {keyword name}, and
    # whether a `*args` parameter does (then every positional argument is a carrier).
    carriers: dict[str, set[int]] = {}
    keywords: dict[str, set[str]] = {}
    variadic: set[str] = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue
        positional = [a.arg for a in fn.args.posonlyargs + fn.args.args]
        named = positional + [a.arg for a in fn.args.kwonlyargs]
        star = fn.args.vararg.arg if fn.args.vararg else None
        for call in ast.walk(fn):
            if isinstance(call, ast.Call) and (argv := _spawn_argv(call)) is not None:
                used = {n.id for n in ast.walk(argv) if isinstance(n, ast.Name)}
                hit = {i for i, p in enumerate(positional) if p in used}
                if hit:
                    carriers.setdefault(fn.name, set()).update(hit)
                if names := {p for p in named if p in used}:
                    keywords.setdefault(fn.name, set()).update(names)
                if star is not None and star in used:
                    variadic.add(fn.name)
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        argv = _spawn_argv(call)
        if argv is not None and key_bearing(argv):
            found.append(f"{filename}:{call.lineno} key in a subprocess argv")
        callee = getattr(call.func, "id", None)
        if callee is None:
            continue
        carried = [
            arg
            for index, arg in enumerate(call.args)
            if callee in variadic or index in carriers.get(callee, set())
        ]
        carried += [kw.value for kw in call.keywords if kw.arg in keywords.get(callee, set())]
        if any(key_bearing(arg) for arg in carried):
            found.append(
                f"{filename}:{call.lineno} key passed to {callee}(), which puts it in an argv"
            )
    return found


def check_static() -> None:
    check("A1-proofs-found", len(PROOFS) >= 9 and BYOC in PROOFS, str(len(PROOFS)))
    for proof in PROOFS:
        found = leaks(proof.read_text(encoding="utf-8"), proof.name)
        check("A1-no-key-in-argv", not found, "; ".join(found))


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
    "a local key variable in the argv": """
import subprocess
def main(key):
    subprocess.Popen(["tool", "--api-key", key])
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
    "secret attribute": """
import subprocess
def main(conf):
    subprocess.run(["tool", conf.secret])
""",
}
CLEAN = """
import json, os, subprocess
def from_client(script, payload):
    subprocess.run(["kubectl", "exec", "-i", "pod", "--", "python", "-c", script],
                   input=json.dumps(payload))
def main():
    from_client("print(1)", ["http://x", os.environ["SOVRA_FTF1003_API_KEY"]])
    context = os.environ["SOVRA_SERVING_BYOC_CONTEXT"]
    subprocess.run(["kubectl", "--context", context, "get", "nodes"])
"""


def check_scan() -> None:
    for label, source in SHAPES.items():
        check("A2-shape-red", bool(leaks(source)), label)
    check("A2-stdin-clean", leaks(CLEAN) == [], "; ".join(leaks(CLEAN)))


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
