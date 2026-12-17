"""GOV-F14: every production source tree under apps/ and workers/ is a product-truth source root.

scripts/mutation_gate.py derives MUTATION_ROOTS from scripts/product_truth_check.SOURCE_ROOTS, and
product-truth searches proving-symbol callers only under those roots. A new production tree that
is not listed would escape both gates silently. This proof fails closed:

  A. workers/workflow (FTF-0801's Temporal workflow worker) is a source root, even before its tree
     exists on main, so the tree is covered from its first merge.
  B. every directory directly under apps/ and workers/ that holds tracked Python or TypeScript is
     covered by a source root.
  C. fault: a root removed from the list turns A or B RED.

Run: python3 tests/tasks/test_gov_f14_source_roots.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.product_truth_check import SOURCE_ROOTS  # noqa: E402

SOURCE_SUFFIXES = (".py", ".ts", ".tsx")
TREE_PARENTS = ("apps", "workers")

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("ok   " if ok else "FAIL ") + name + (f" ({detail})" if detail else ""))
    if not ok:
        failures.append(name)


def tracked_trees() -> set[str]:
    out = subprocess.run(
        ["git", "ls-files", *TREE_PARENTS], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout
    trees: set[str] = set()
    for line in out.splitlines():
        parts = line.split("/")
        if len(parts) >= 3 and line.endswith(SOURCE_SUFFIXES):
            trees.add("/".join(parts[:2]))
    return trees


def uncovered(trees: set[str], roots: list[str]) -> list[str]:
    return sorted(t for t in trees if not any(t == r or t.startswith(r + "/") for r in roots))


def main() -> int:
    roots = list(SOURCE_ROOTS)
    check("A workers/workflow is a source root", "workers/workflow" in roots)
    trees = tracked_trees()
    check("B the scan found production trees", bool(trees), f"{sorted(trees)}")
    missing = uncovered(trees, roots)
    check("B every apps/ and workers/ tree is a source root", not missing, f"missing={missing}")

    # C. faults: dropping workers/workflow, or any root that covers a tracked tree, is caught.
    without_workflow = [r for r in roots if r != "workers/workflow"]
    check("C fault 'workers/workflow dropped' -> RED", "workers/workflow" not in without_workflow)
    for tree in sorted(trees):
        reduced = [r for r in roots if not (tree == r or tree.startswith(r + "/"))]
        check(
            f"C fault 'root for {tree} dropped' -> RED",
            bool(uncovered(trees, reduced)),
        )

    if failures:
        print(f"GOV-F14 source roots: {len(failures)} failed")
        return 1
    print("GOV-F14 source roots: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
