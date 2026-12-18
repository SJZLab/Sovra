"""FTF-LOOP2N-1-F1: CI selection of the real argilla-server review suites.

A change to the review routes, or to the Argilla handlers' gate they all run on, must run the
real-server review-queue suite (argilla-review-queue-integration), which was skipped twice for
route-only changes, and the routes suites (argilla-review-export-integration). Against the real
ci.yml and the real test files.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import ci_policy as cp  # noqa: E402

WORKFLOW = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
JOBS = re.findall(r"^  ([a-z0-9-]+-integration):$", WORKFLOW, re.M)
MODULES = (
    "apps/api/app/reviews/review_queue_routes.py",
    "apps/api/app/reviews/review_export_routes.py",
    "apps/api/app/reviews/argilla_threads.py",
)


def _pick(path: str) -> list[str]:
    return cp.select_jobs([path], WORKFLOW, WORKFLOW, "", JOBS, root=ROOT)[0]


def test_review_route_and_gate_changes_run_the_real_review_queue_suite() -> None:
    for path in MODULES:
        assert "argilla-review-queue-integration" in _pick(path), path


def test_review_route_and_gate_changes_run_the_review_routes_suites() -> None:
    for path in MODULES:
        assert "argilla-review-export-integration" in _pick(path), path
