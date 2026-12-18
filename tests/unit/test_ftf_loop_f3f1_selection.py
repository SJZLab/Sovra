"""FTF-LOOP-F3-F1: CI selection of the GitHub branch-ref and source-snapshot integration jobs.

FTF-LOOP-F3 changed the GitHub resolvers and CI skipped the branch-ref and source-snapshot
integration jobs, whose suites reach the resolvers only through the routes they import. Each
suite now names what it exercises (`EXERCISES`); against the real ci.yml and the real test
files, a change to any of them selects the job.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import ci_policy as cp  # noqa: E402

JOBS = ["github-branch-ref-integration", "github-source-snapshot-integration"]
BASE = "apps/api/app/target_connectors/"


def _pick(name: str) -> list[str]:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    return cp.select_jobs([BASE + name], workflow, workflow, "", JOBS, root=ROOT)[0]


def test_shared_github_modules_select_both_integration_jobs() -> None:
    for name in (
        "github_branch_ref_resolver.py",
        "github_app_token_read_only_secret_integration.py",
        "github_threads.py",
        "target_application_connection_crud.py",
    ):
        assert _pick(name) == JOBS, name


def test_branch_ref_crud_selects_the_branch_ref_job() -> None:
    assert "github-branch-ref-integration" in _pick("github_branch_ref_crud.py")


def test_snapshot_modules_select_the_source_snapshot_job() -> None:
    for name in (
        "github_source_snapshot_resolver.py",
        "github_source_snapshot_crud.py",
        "target_source_snapshot_crud.py",
    ):
        assert "github-source-snapshot-integration" in _pick(name), name
