"""Database-free proof of the rules in tests/security/rls_end_state.py (Law 18 end state).

The same rules run against a real Postgres in tests/integration/test_rls_end_state.py."""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "security"))

import rls_end_state as es  # noqa: E402

TENANT = "(organization_id = (NULLIF(current_setting('app.current_org'::text, true), ''))::uuid)"


def _clean() -> dict:
    return {
        "tables": [
            {"name": "alembic_version", "rls": False, "force": False, "owner": "sovra_migrate"},
            {"name": "datasets", "rls": True, "force": True, "owner": "sovra_migrate"},
            {"name": "memberships", "rls": True, "force": True, "owner": "sovra_migrate"},
        ],
        "policies": [
            {
                "table": "datasets",
                "name": "tenant_isolation",
                "command": "*",
                "using": TENANT,
                "with_check": TENANT,
            },
            {
                "table": "memberships",
                "name": "tenant_isolation",
                "command": "*",
                "using": TENANT,
                "with_check": TENANT,
            },
            {
                "table": "memberships",
                "name": "identity_self_lookup",
                "command": "r",
                "using": "((issuer)::text = current_setting('app.current_issuer'::text, true))",
                "with_check": None,
            },
        ],
        "roles": [{"name": "sovra_app", "superuser": False, "bypassrls": False}],
        "views": [],
        "definer_functions": [],
        "exempt_grants": [],
    }


def test_a_clean_end_state_has_no_violation():
    assert es.violations(_clean()) == []


def _policy(state, table, name):
    return next(p for p in state["policies"] if p["table"] == table and p["name"] == name)


def _table(state, name):
    return next(t for t in state["tables"] if t["name"] == name)


CASES = [
    # the two shapes the static gate missed on 2026-12-09
    (lambda s: _policy(s, "datasets", "tenant_isolation").update(using="true"), "bare `true`"),
    (lambda s: _table(s, "datasets").update(force=False), "datasets: row-level security is not f"),
    # and the rest of the end state
    (lambda s: _table(s, "datasets").update(rls=False), "datasets: row-level security is not e"),
    (
        lambda s: _policy(s, "datasets", "tenant_isolation").update(with_check="(true)"),
        "WITH CHECK is a bare `true`",
    ),
    (
        lambda s: _policy(s, "datasets", "tenant_isolation").update(using="( TRUE )"),
        "USING is a bare `true`",
    ),
    (
        lambda s: _policy(s, "datasets", "tenant_isolation").update(using=None),
        "has no USING expression",
    ),
    (
        lambda s: s["policies"].append(
            {"table": "datasets", "name": "ins", "command": "a", "using": None, "with_check": None}
        ),
        "has no WITH CHECK expression",
    ),
    (
        lambda s: s["policies"].append(
            {
                "table": "datasets",
                "name": "extra",
                "command": "r",
                "using": "(deleted_at IS NULL)",
                "with_check": None,
            }
        ),
        "policy extra USING does not depend on the request's context",
    ),
    (
        lambda s: s["policies"].__setitem__(
            slice(None), [p for p in s["policies"] if p["table"] != "datasets"]
        ),
        "datasets: has no policy",
    ),
    (
        lambda s: s["tables"].append(
            {"name": "raw.new_table", "rls": False, "force": False, "owner": "sovra_migrate"}
        ),
        "raw.new_table: row-level security is not enabled",
    ),
    (lambda s: _table(s, "datasets").update(owner="sovra_app"), "owned by the application role"),
    (lambda s: s["roles"][0].update(bypassrls=True), "has BYPASSRLS"),
    (lambda s: s["roles"][0].update(superuser=True), "is a superuser"),
    (lambda s: s["roles"].clear(), "does not exist"),
    (lambda s: s["views"].append("all_datasets"), "all_datasets: a view"),
    (lambda s: s["definer_functions"].append("read_all"), "read_all: SECURITY DEFINER"),
    (
        lambda s: s["exempt_grants"].append(("alembic_version", "UPDATE")),
        "sovra_app holds UPDATE",
    ),
]


@pytest.mark.parametrize("mutate,expected", CASES, ids=[c[1] for c in CASES])
def test_each_opened_surface_is_named(mutate, expected):
    state = copy.deepcopy(_clean())
    mutate(state)
    found = es.violations(state)
    assert any(expected in f for f in found), found
    # one fault, and nothing unrelated is reported with it
    assert all("memberships" not in f for f in found), found


def test_an_exempt_table_is_exempt_only_by_name():
    state = _clean()
    _table(state, "alembic_version").update(name="alembic_version_copy")
    found = es.violations(state)
    assert "alembic_version_copy: row-level security is not enabled" in found
    assert "alembic_version_copy: has no policy" in found


def test_nothing_read_is_a_finding_not_a_pass():
    state = _clean()
    state["tables"] = [t for t in state["tables"] if t["name"] in es.EXEMPT_TABLES]
    assert es.violations(state) == ["no table was read from the catalog: nothing was judged"]


def test_the_lists_that_widen_the_rule_are_as_reviewed():
    # Adding to either is an ask-first change (CLAUDE.md); this pin makes it a visible diff.
    assert es.EXEMPT_TABLES == frozenset({"alembic_version"})
    assert es.REVIEWED_DEFINER_FUNCTIONS == frozenset()
    assert es.APP_ROLE == "sovra_app"
