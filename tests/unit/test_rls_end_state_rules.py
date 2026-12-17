"""Database-free proof of the rules in tests/security/rls_end_state.py (Law 18 end state).

The same rules run against a real Postgres in tests/integration/test_rls_end_state.py."""

from __future__ import annotations

import copy
import inspect
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "security"))
sys.path.insert(0, str(ROOT / "scripts"))

import ci_policy as cp  # noqa: E402
import rls_end_state as es  # noqa: E402

# The probe table's real name is random per run; the plans below are written with this one.
PROBE = "end_state_probe"


@pytest.fixture(autouse=True)
def _probe_named_as_in_these_plans(monkeypatch):
    monkeypatch.setattr(es, "_PROBE_TABLE", PROBE)


TENANT = (
    "(organization_id = (NULLIF(current_setting('app.current_organization_id'::text, true), "
    "''::text))::uuid)"
)
SELF = "((subject)::text = NULLIF(current_setting('app.current_subject'::text, true), ''::text))"
PLAN = f"Seq Scan on x\n  Filter: {TENANT}"
NO_ROWS = "Result\n  One-Time Filter: false"


def _probes(using, with_check, plan=NO_ROWS):
    return [
        {"expression": label, "context": context, "plan": plan}
        for label, expression in (("USING", using), ("WITH CHECK", with_check))
        if expression is not None
        for context, _ in es.ABSENT_CONTEXT
    ]


def _table(name, **over):
    row = {
        "name": name,
        "kind": "r",
        "rls": True,
        "force": True,
        "owner": "sovra_migrate",
    }
    return {**row, **over}


def _policy(table, name="tenant_isolation", **over):
    row = {
        "table": table,
        "name": name,
        "command": "*",
        "permissive": True,
        "using": TENANT,
        "with_check": TENANT,
        "references_column": True,
        "depends_on": [],
        "alias": table,
    }
    row = {**row, **over}
    row.setdefault("absent_context", _probes(row["using"], row["with_check"]))
    row.setdefault("partial_context", _partial(row["using"], row["with_check"]))
    return row


def _partial(using, with_check, plan=NO_ROWS):
    return [
        {"expression": label, "context": context, "plan": plan}
        for label, expression in (("USING", using), ("WITH CHECK", with_check))
        if expression is not None
        for context, _ in es.partial_contexts()
    ]


def _role(name, **over):
    row = {
        "name": name,
        "superuser": False,
        "bypassrls": False,
        "replication": False,
        "createrole": False,
        "createdb": False,
        "login": False,
    }
    return {**row, **over}


def _rights(plans=None, **over):
    """What one application role holds (es._collect_rights): nothing outright, and the plan of
    each table it may read."""
    plans = {"datasets": PLAN, "memberships": PLAN} if plans is None else plans
    row = {
        "privileges": {"alembic_version": [], "datasets": [], "memberships": []},
        "plans": plans,
        "probes": {name: "read" for name in plans},
        "skipped": {},
        "system_grants": [],
        "owned": [],
        "create_grants": [],
        "exempt_grants": [],
    }
    return {**row, **over}


def _app(state, role="sovra_app"):
    return state["rights"][role]


def _clean() -> dict:
    return {
        "migration_role": "sovra_migrate",
        "tables": [
            _table("alembic_version", rls=False, force=False),
            _table("datasets"),
            _table("memberships"),
        ],
        "policies": [
            _policy("datasets"),
            _policy("memberships"),
            _policy(
                "memberships", "identity_self_lookup", command="r", using=SELF, with_check=None
            ),
        ],
        "roles": [_role("sovra_app", login=True)],
        "memberships": [],
        "settings": [],
        "rights": {"sovra_app": _rights()},
        "default_privileges": [],
        "views": [],
        "definer_functions": [],
        "altered_builtins": [],
        "rules": [],
        "foreign_servers": [],
        "leakproof_functions": [],
    }


def test_a_clean_end_state_has_no_violation():
    assert es.violations(_clean()) == []


def _p(state, table="datasets", name="tenant_isolation"):
    return next(p for p in state["policies"] if p["table"] == table and p["name"] == name)


def _t(state, name="datasets"):
    return next(t for t in state["tables"] if t["name"] == name)


def _login(state, role, plans=None, **over):
    """An application role besides sovra_app that exists, logs in, and holds what `over` says."""
    state["roles"].append(_role(role, login=True))
    state["rights"][role] = _rights({} if plans is None else plans, **over)
    return state["roles"][-1]


def _extra(state, **over):
    state["policies"].append(_policy("datasets", "extra", **over))


_V_ORG = es.PRESENT_VALUES["app.current_organization_id"]
_V_SUB = es.PRESENT_VALUES["app.current_subject"]
_MEMBER = f"Index Only Scan using ix on memberships m\n          Index Cond: (subject = {_V_SUB})"
# EXISTS (SELECT 1 FROM memberships m WHERE datasets.c = datasets.c AND m.subject = ...)
_UNTIED_SEMI_JOIN = (
    "Nested Loop Semi Join\n  ->  Seq Scan on end_state_probe datasets\n"
    "        Filter: (organization_id IS NOT NULL)\n  ->  Materialize\n"
    f"        ->  Index Only Scan using ix on memberships m\n"
    f"              Index Cond: (subject = {_V_SUB})"
)
_TIED_HASH_JOIN = (
    "Hash Semi Join\n  Hash Cond: (datasets.organization_id = m.organization_id)\n"
    "  ->  Seq Scan on end_state_probe datasets\n  ->  Hash\n"
    f"        ->  {_MEMBER}"
)
_JOINED = (
    "Nested Loop Semi Join\n  {cond}\n  ->  Seq Scan on end_state_probe datasets\n"
    f"  ->  Materialize\n        ->  {_MEMBER}"
)
_HASHED = (
    "Seq Scan on end_state_probe datasets\n  Filter: {test}\n  SubPlan 2\n" f"    ->  {_MEMBER}"
)
# A value named on a relation tied to the probed rows: the rows depend on what was set.
TIED = {
    "a join condition names the table": _TIED_HASH_JOIN,
    "a hashed SubPlan tested on the table's rows": (_HASHED.format(test="(hashed SubPlan 2)"), {2}),
    "a hashed SubPlan as an arm of an OR": (
        _HASHED.format(test=f"((organization_id = {_V_ORG}) OR (hashed SubPlan 2))"),
        {2},
    ),
    # GOV-F2: every OR branch restricts
    "a column equal to the value, the literal cast and parenthesised": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((subject)::text = ({_V_SUB})::text)"
    ),
    "the value on the left of the equality": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ({_V_SUB} IS NOT DISTINCT FROM subject)"
    ),
    "a tied join after an unrelated anti join": (
        "Nested Loop\n  ->  Nested Loop Anti Join\n        ->  Seq Scan on x x\n"
        "        ->  Seq Scan on y y\n  ->  Hash Join\n"
        "        Hash Cond: (datasets.organization_id = m.organization_id)\n"
        "        ->  Seq Scan on end_state_probe datasets\n        ->  Hash\n"
        f"              ->  {_MEMBER}"
    ),
    "IS NOT DISTINCT FROM as PostgreSQL 16 prints it": (
        "Seq Scan on end_state_probe datasets\n"
        f"  Filter: (NOT (organization_id IS DISTINCT FROM ({_V_ORG})::uuid))"
    ),
    "IS NOT DISTINCT FROM with the value on the left": (
        "Seq Scan on end_state_probe datasets\n"
        f"  Filter: (NOT (({_V_ORG})::uuid IS DISTINCT FROM organization_id))"
    ),
    "the table's own filter under an anti join": (
        "Hash Anti Join\n  Hash Cond: (datasets.organization_id = m.organization_id)\n"
        "  ->  Seq Scan on end_state_probe datasets\n"
        f"        Filter: (organization_id = {_V_ORG})\n"
        f"  ->  Hash\n        ->  {_MEMBER}"
    ),
    "the second values restrict as the first do": (
        "Seq Scan on end_state_probe datasets\n  Filter: ((subject)::text = "
        f"{es.SECOND_VALUES['app.current_subject']})"
    ),
    "every branch of an OR names a value": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR "
        f"((id)::text = {_V_SUB}))"
    ),
    "a correlated SubPlan tied by an equality with the table": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR "
        "(SubPlan 1))\n  SubPlan 1\n    ->  Index Scan using ix on memberships m\n"
        "          Index Cond: ((organization_id = datasets.organization_id) AND "
        f"(subject = {_V_SUB}))",
        set(),
        "datasets",
        {1},
    ),
    "an AND that holds an OR whose branches all restrict": (
        "Seq Scan on end_state_probe datasets\n  Filter: ((id IS NOT NULL) AND "
        f"((organization_id = {_V_ORG}) OR ((id)::text = {_V_SUB})))"
    ),
    "a hashed SubPlan as a term of an AND": (
        _HASHED.format(test="((id IS NOT NULL) AND (hashed SubPlan 2))"),
        {2},
    ),
    "a hashed SubPlan in extra parentheses": (_HASHED.format(test="(((hashed SubPlan 2)))"), {2}),
    "a correlation alias with a digit": (
        _TIED_HASH_JOIN.replace("m.organization_id", "m2.organization_id").replace(
            "memberships m\n", "memberships m2\n"
        ),
    ),
    "an equality term cast on both sides among other terms": _JOINED.format(
        cond="Join Filter: (((datasets.organization_id)::text = (m.organization_id)::text) AND "
        f"((m.subject)::text = {_V_SUB}))"
    ).replace(f"        ->  {_MEMBER}", "        ->  Seq Scan on memberships m"),
    "a string literal in a tied join condition names nothing": _JOINED.format(
        cond="Join Filter: ((m.organization_id = datasets.organization_id) AND "
        f"((m.role)::text <> 'q.r'::text) AND ((m.subject)::text = {_V_SUB}))"
    ).replace(f"        ->  {_MEMBER}", "        ->  Seq Scan on memberships m"),
    "a parameterised inner scan names the table": (
        "Nested Loop Semi Join\n  ->  Seq Scan on end_state_probe datasets\n"
        "  ->  Index Scan using ix on memberships m\n"
        "        Index Cond: ((organization_id = datasets.organization_id) AND "
        f"(subject = {_V_SUB}))"
    ),
    "the value is on the table's own rows, whatever is joined": (
        "Nested Loop Semi Join\n  ->  Seq Scan on end_state_probe datasets\n"
        f"        Filter: (organization_id = ({_V_ORG})::uuid)\n"
        "  ->  Index Scan using ix on memberships m\n"
        f"        Filter: (organization_id = ({_V_ORG})::uuid)"
    ),
    "the value is on a bitmap heap scan of the joined relation": (
        "Hash Semi Join\n  Hash Cond: (datasets.organization_id = m.organization_id)\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Hash\n"
        "        ->  Bitmap Heap Scan on memberships m\n"
        f"              Recheck Cond: (subject = {_V_SUB})\n"
        "              ->  Bitmap Index Scan on ix_memberships_subject\n"
        f"                    Index Cond: (subject = {_V_SUB})"
    ),
    "the value and the table on one condition of a join": (
        "Nested Loop Semi Join\n"
        "  Join Filter: ((m.organization_id = datasets.organization_id) AND "
        f"(m.subject = {_V_SUB}))\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Seq Scan on memberships m"
    ),
    "the joined relation is printed without an alias": (
        "Hash Semi Join\n  Hash Cond: (datasets.organization_id = memberships.organization_id)\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Hash\n"
        "        ->  Index Scan using ix on memberships\n"
        f"              Index Cond: (subject = {_V_SUB})"
    ),
    "one condition of a scan names the table, another the value": (
        "Nested Loop Semi Join\n  ->  Seq Scan on end_state_probe datasets\n"
        "  ->  Index Scan using ix on memberships m\n"
        "        Index Cond: (organization_id = datasets.organization_id)\n"
        f"        Filter: (subject = {_V_SUB})"
    ),
    "a backward index scan of the joined relation": (
        "Hash Semi Join\n  Hash Cond: (datasets.organization_id = m.organization_id)\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Hash\n"
        "        ->  Index Scan Backward using ix on memberships m\n"
        f"              Index Cond: (subject = {_V_SUB})"
    ),
    "a hashed SubPlan numbered past nine": (
        "Seq Scan on end_state_probe datasets\n  Filter: (hashed SubPlan 12)\n  SubPlan 12\n"
        f"    ->  {_MEMBER}",
        {12},
    ),
    "a quoted name compared with a quoted alias": (
        _TIED_HASH_JOIN.replace("(datasets.", '("Data Sets".')
        .replace("m.organization_id", '"M x".organization_id')
        .replace("memberships m\n", 'memberships "M x"\n'),
        set(),
        '"Data Sets"',
    ),
    "an equality cast to character varying and to uuid": (
        _TIED_HASH_JOIN.replace(
            "(datasets.organization_id = m.organization_id)",
            "((datasets.organization_id)::character varying = (m.organization_id)::uuid)",
        ),
    ),
    "an equality written IS NOT DISTINCT FROM, cast on both sides": (
        _TIED_HASH_JOIN.replace(
            "(datasets.organization_id = m.organization_id)",
            "((datasets.organization_id)::text IS NOT DISTINCT FROM (m.organization_id)::text)",
        ),
    ),
}
# A value named only where nothing ties it to the probed rows: it gates nothing per row.
UNTIED = {
    # GOV-F9: rows under an anti join are the ones that do NOT match
    "an anti join on the membership": (
        "Hash Anti Join\n  Hash Cond: (datasets.organization_id = m.organization_id)\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Hash\n"
        f"        ->  {_MEMBER}"
    ),
    "a semi join nested under an anti join": (
        "Nested Loop Anti Join\n  ->  Seq Scan on end_state_probe datasets\n"
        "  ->  Hash Semi Join\n        Hash Cond: (datasets.organization_id = m.organization_id)\n"
        "        ->  Seq Scan on x y\n        ->  Hash\n"
        f"              ->  {_MEMBER}"
    ),
    # nothing under an anti join restricts or ties, on either side or in its own condition
    # (a member-and-not-banned policy is written as a separate RESTRICTIVE policy instead)
    "a tied membership on the outer side of an anti join": (
        "Nested Loop Anti Join\n  ->  Hash Semi Join\n"
        "        Hash Cond: (datasets.organization_id = m.organization_id)\n"
        "        ->  Seq Scan on end_state_probe datasets\n        ->  Hash\n"
        f"              ->  {_MEMBER}\n"
        "  ->  Index Scan using ix on memberships b\n"
        "        Index Cond: (workspace_id = datasets.id)"
    ),
    "a relation outside an anti join tied only by the anti join's condition": (
        "Nested Loop\n  Join Filter: (SubPlan 1)\n  ->  Seq Scan on end_state_probe datasets\n"
        f"  ->  Index Scan using ix on memberships x\n        Index Cond: (subject = {_V_SUB})\n"
        "  SubPlan 1\n    ->  Nested Loop Anti Join\n"
        "          Join Filter: (x.organization_id = datasets.organization_id)\n"
        "          ->  Seq Scan on y y\n          ->  Seq Scan on z z"
    ),
    "a kept-side relation tied only by the anti join's own condition": (
        "Seq Scan on end_state_probe datasets\n  Filter: (SubPlan 1)\n  SubPlan 1\n"
        "    ->  Nested Loop Anti Join\n"
        "          Join Filter: ((m.organization_id)::text = (datasets.organization_id)::text)\n"
        "          ->  Index Scan using ix on memberships m\n"
        f"                Index Cond: (subject = {_V_SUB})\n"
        "          ->  Index Only Scan using memberships_pkey on memberships b\n"
        "                Index Cond: (id = m.id)",
        set(),
        "datasets",
        {1},
    ),
    "a kept-side relation tied only by the excluded table's own condition": (
        "Nested Loop Anti Join\n"
        "  ->  Index Scan using ix on memberships m\n"
        f"        Index Cond: (subject = {_V_SUB})\n"
        "  ->  Seq Scan on end_state_probe datasets\n"
        "        Filter: (datasets.organization_id = m.organization_id)"
    ),
    "a relation outside an anti join tied only by the probed table's condition under it": (
        "Nested Loop\n  ->  Nested Loop Anti Join\n"
        "        ->  Seq Scan on end_state_probe datasets\n"
        "              Filter: (datasets.organization_id = m.organization_id)\n"
        "        ->  Seq Scan on y y\n"
        f"  ->  Index Scan using ix on memberships m\n        Index Cond: (subject = {_V_SUB})"
    ),
    "a CTE block printed under a Right Anti Join": (
        "Seq Scan on end_state_probe datasets\n  Filter: (SubPlan 2)\n  SubPlan 2\n"
        "    ->  Hash Right Anti Join\n          Hash Cond: ((b.status)::text = c.s)\n"
        "          CTE c\n            ->  Function Scan on generate_series g\n"
        "          ->  Nested Loop\n"
        "                ->  Index Scan using ix on memberships b\n"
        f"                      Index Cond: (subject = {_V_SUB})\n"
        "                      Filter: (organization_id = datasets.organization_id)\n"
        "                ->  Function Scan on generate_series h\n"
        "          ->  Hash\n                ->  CTE Scan on c",
        set(),
        "datasets",
        {2},
    ),
    "a correlated SubPlan inside an anti join": (
        "Seq Scan on end_state_probe datasets\n  Filter: (SubPlan 1)\n  SubPlan 1\n"
        "    ->  Merge Anti Join\n          ->  Index Scan using ix on memberships m\n"
        "                Index Cond: ((organization_id = datasets.organization_id) AND "
        f"(subject = {_V_SUB}))",
        set(),
        "datasets",
        {1},
    ),
    # GOV-F10: a bare SubPlan the planner's tree does not show as an EXISTS (a scalar one)
    "a correlated scalar SubPlan": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR "
        "(SubPlan 1))\n  SubPlan 1\n    ->  Index Scan using ix on memberships m\n"
        "          Index Cond: ((organization_id = datasets.organization_id) AND "
        f"(subject = {_V_SUB}))"
    ),
    # GOV-F11: a branch that names the value without comparing a column with it
    "a value concatenated, not compared": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR "
        f"((name || {_V_ORG}) <> ''::text))"
    ),
    "a column not equal to the value": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id)::text <> {_V_ORG})"
    ),
    "a whole OR wrapped in IS TRUE": (
        f"Seq Scan on end_state_probe datasets\n  Filter: (((organization_id = {_V_ORG}) OR "
        "(id IS NOT NULL)) IS TRUE)"
    ),
    "an anti join's own condition naming the value": (
        f"Nested Loop Anti Join\n  Join Filter: (datasets.organization_id = {_V_ORG})\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Seq Scan on memberships m"
    ),
    "an anti join inside a hashed SubPlan": (
        "Seq Scan on end_state_probe datasets\n  Filter: (hashed SubPlan 2)\n  SubPlan 2\n"
        "    ->  Hash Anti Join\n          ->  Seq Scan on x y\n          ->  Hash\n"
        "                ->  Index Scan using ix on memberships m\n"
        f"                      Index Cond: (subject = {_V_SUB})",
        {2},
    ),
    # `= ANY (...)` is reported whatever the array: `string_to_array(<ctx>, ',')` folds alike
    "the value as the only element of an array": (
        "Seq Scan on end_state_probe datasets\n  Filter: (organization_id = ANY ('{"
        + _V_ORG.split("'")[1]
        + "}'::uuid[]))"
    ),
    "the value among other elements of an array": (
        "Seq Scan on end_state_probe datasets\n  Filter: (organization_id = ANY ('{"
        + _V_ORG.split("'")[1]
        + ",00000000-0000-0000-0000-000000000000}'::uuid[]))"
    ),
    "a value under NOT (... IS DISTINCT FROM ...) inverted": (
        "Seq Scan on end_state_probe datasets\n"
        f"  Filter: (organization_id IS DISTINCT FROM ({_V_ORG})::uuid)"
    ),
    "a restricting condition only on the excluded side of an anti join": (
        "Hash Anti Join\n  Hash Cond: (datasets.organization_id = m.organization_id)\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Hash\n"
        "        ->  Hash Semi Join\n              Hash Cond: (m.id = m2.id)\n"
        "              ->  Seq Scan on memberships m\n              ->  Hash\n"
        f"                    ->  Index Scan using ix on memberships m2\n"
        f"                          Index Cond: (subject = {_V_SUB})"
    ),
    "a value compared with two literals in one term": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id)::text = "
        f"COALESCE({_V_ORG}, 'x'::text))"
    ),
    # an InitPlan, even one that is "no rows", gates the scan once: never a row filter
    "an OR branch that is an InitPlan false whatever the row": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR $0)\n"
        "  InitPlan 1 (returns $0)\n    ->  Result\n          One-Time Filter: false"
    ),
    "a false InitPlan numbered past nine": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR $12)\n"
        "  InitPlan 13 (returns $12)\n    ->  Result\n          One-Time Filter: false\n"
        "          ->  Seq Scan on memberships m3"
    ),
    # GOV-F2: an OR branch that only checks that a setting is present, or that the row exists
    "an OR branch that does not restrict the row": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR "
        "(id IS NOT NULL))"
    ),
    "a tied hashed SubPlan OR a branch that does not restrict": (
        _HASHED.format(test="((hashed SubPlan 2) OR (id IS NOT NULL))"),
        {2},
    ),
    "an AND whose only restricting term is an OR with an open branch": (
        "Seq Scan on end_state_probe datasets\n  Filter: ((id IS NOT NULL) AND "
        f"((organization_id = {_V_ORG}) OR (status IS NOT NULL)))"
    ),
    "a hashed SubPlan whose rows name no value": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR "
        "(hashed SubPlan 2))\n  SubPlan 2\n    ->  Seq Scan on memberships m\n"
        "          Filter: (role IS NOT NULL)",
        {2},
    ),
    "a correlated SubPlan not tied to the table": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR "
        "(SubPlan 1))\n  SubPlan 1\n    ->  Result\n          One-Time Filter: "
        "(datasets.id IS NOT NULL)\n          ->  Index Scan using ix on memberships m\n"
        f"                Index Cond: (subject = {_V_SUB})"
    ),
    "a tied relation whose condition has an open OR branch": _TIED_HASH_JOIN.replace(
        f"Index Cond: (subject = {_V_SUB})", f"Filter: ((subject = {_V_SUB}) OR (role IS NOT NULL))"
    ),
    "OR binds looser than AND": (
        f"Seq Scan on end_state_probe datasets\n  Filter: (organization_id = {_V_ORG}) AND "
        "id IS NOT NULL OR status IS NOT NULL"
    ),
    "a tied correlated SubPlan OR a branch that does not restrict": (
        "Seq Scan on end_state_probe datasets\n  Filter: ((SubPlan 1) OR (id IS NOT NULL))\n"
        "  SubPlan 1\n    ->  Index Scan using ix on memberships m\n"
        "          Index Cond: ((organization_id = datasets.organization_id) AND "
        f"(subject = {_V_SUB}))"
    ),
    "an InitPlan that reads a relation under a false gate": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR $0)\n"
        "  InitPlan 1 (returns $0)\n    ->  Seq Scan on memberships m2\n"
        "          Filter: (SubPlan 2)\n          SubPlan 2\n            ->  Result\n"
        "                  One-Time Filter: false"
    ),
    "an InitPlan label with no node of its own under it": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR $0)\n"
        "  InitPlan 1 (returns $0)\n  ->  Result\n        One-Time Filter: false"
    ),
    "a false InitPlan under NOT": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR "
        "(NOT $0))\n  InitPlan 1 (returns $0)\n    ->  Result\n          One-Time Filter: false"
    ),
    "an InitPlan that is not false whatever the row": (
        f"Seq Scan on end_state_probe datasets\n  Filter: ((organization_id = {_V_ORG}) OR $0)\n"
        "  InitPlan 1 (returns $0)\n    ->  Seq Scan on memberships m2"
    ),
    "the table is named only inside a string literal": (
        "Nested Loop Semi Join\n  ->  Seq Scan on end_state_probe datasets\n"
        "        Filter: (id IS NOT NULL)\n  ->  Materialize\n"
        "        ->  Index Scan using ix on memberships m\n"
        f"              Index Cond: (subject = {_V_SUB})\n"
        "              Filter: ((role)::text <> "
        "'x AND datasets.organization_id = m.organization_id AND y'::text)"
    ),
    "the table is compared with an inequality": _JOINED.format(
        cond="Join Filter: (m.created_at > (datasets.created_at - '1000 years'::interval))"
    ),
    "the table is named inside a COALESCE": _JOINED.format(
        cond="Join Filter: (COALESCE(datasets.organization_id, m.organization_id) IS NOT NULL)"
    ),
    "the equality is one arm of an OR": _JOINED.format(
        cond="Join Filter: ((m.organization_id = datasets.organization_id) OR "
        "((m.role)::text = 'organization_admin'::text))"
    ),
    "the equality compares an expression of the row, not a column": (
        "Hash Semi Join\n  Hash Cond: (('organization_admin'::text || "
        '"left"((datasets.id)::text, 0)) = (m.role)::text)\n'
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Hash\n"
        f"        ->  {_MEMBER}"
    ),
    "the hashed SubPlan's test does not compare a column of the row": (
        _HASHED.format(test="(hashed SubPlan 2)"),
        set(),
    ),
    "an inequality between two columns": (
        _TIED_HASH_JOIN.replace(
            "Hash Semi Join\n  Hash Cond: (datasets.organization_id = ",
            "Nested Loop Semi Join\n  Join Filter: (datasets.organization_id > ",
        )
    ),
    "an equality inside an AND inside an OR arm": _JOINED.format(
        cond="Join Filter: ((m.organization_id = datasets.organization_id AND m.b = 2) OR "
        "(m.a = 1))"
    ),
    "the table named in another relation's own filter": (
        "Nested Loop Semi Join\n  ->  Seq Scan on end_state_probe datasets\n"
        "  ->  Index Scan using ix on memberships m\n"
        f"        Filter: ((datasets.id IS NOT NULL) AND (subject = {_V_SUB}))"
    ),
    "a join condition naming only values": _JOINED.format(
        cond=f"Join Filter: ({_V_SUB} = {_V_SUB})"
    ).replace(f"        ->  {_MEMBER}", "        ->  Seq Scan on memberships m"),
    # round 2: a quoted alias is a name like any other, and a join's own condition must tie
    # every relation it names
    "a join condition with an untied quoted alias": (
        "Nested Loop Semi Join\n"
        '  Join Filter: ((("M2".subject)::text || (datasets.id)::text) = '
        f"({_V_SUB} || (datasets.id)::text))\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Materialize\n"
        '        ->  Seq Scan on memberships "M2"'
    ),
    "an OR with an untied quoted alias": (
        "Nested Loop Semi Join\n"
        f'  Join Filter: ((("M2".subject)::text = {_V_SUB}) OR (datasets.id IS NULL))\n'
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Materialize\n"
        '        ->  Seq Scan on memberships "M2"'
    ),
    "one tied relation, the value on an untied quoted one": (
        "Hash Semi Join\n  Hash Cond: (datasets.organization_id = m1.organization_id)\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Hash\n        ->  Nested Loop\n"
        '              Join Filter: (((m1.subject)::text || ("M2".subject)::text) = '
        f"((m1.subject)::text || {_V_SUB}))\n"
        "              ->  Seq Scan on memberships m1\n              ->  Materialize\n"
        '                    ->  Seq Scan on memberships "M2"'
    ),
    "a quote inside a quoted identifier does not open a literal": (
        "Nested Loop Semi Join\n"
        """  Join Filter: ((m."o'" = datasets.organization_id) OR v."')")\n"""
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Materialize\n        ->  Nested Loop\n"
        "              ->  Index Scan using ix on memberships m\n"
        f"                    Index Cond: ((subject)::text = {_V_SUB})\n"
        "              ->  Function Scan on unnest v"
    ),
    "an equality through a cast that can map many values to one": (
        "Hash Semi Join\n  Hash Cond: ((((datasets.organization_id)::text)::character "
        "varying(1))::text = (((m.organization_id)::text)::character varying(1))::text)\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Hash\n"
        f"        ->  {_MEMBER}"
    ),
    "an equality through a cast to boolean": _TIED_HASH_JOIN.replace(
        "(datasets.organization_id = m.organization_id)",
        "((datasets.organization_id)::boolean = (m.organization_id)::boolean)",
    ),
    "a value only inside a quoted identifier": _TIED_HASH_JOIN.replace(
        f"Index Cond: (subject = {_V_SUB})",
        'Index Cond: (subject = m."' + _V_SUB.strip("'").split("'")[0] + '")',
    ),
    "the hashed SubPlan is under NOT": (_HASHED.format(test="(NOT (hashed SubPlan 2))"), {2}),
    "the hashed SubPlan is under IS NOT NULL": (
        _HASHED.format(test="((hashed SubPlan 2) IS NOT NULL)"),
        {2},
    ),
    "the correlation compares the table's column with itself": _UNTIED_SEMI_JOIN,
    "the correlation is a one-time filter inside the subquery": (
        "Seq Scan on end_state_probe datasets\n  Filter: (SubPlan 1)\n  SubPlan 1\n"
        "    ->  Result\n          One-Time Filter: (datasets.id = datasets.id)\n"
        f"          ->  {_MEMBER}"
    ),
    "the tied relation carries no value, the one with the value is not tied": (
        "Nested Loop Semi Join\n  ->  Hash Semi Join\n"
        "        Hash Cond: (datasets.organization_id = m.organization_id)\n"
        "        ->  Seq Scan on end_state_probe datasets\n        ->  Hash\n"
        "              ->  Seq Scan on memberships m\n"
        "  ->  Index Only Scan using ix on memberships m2\n"
        f"        Index Cond: (subject = {_V_SUB})"
    ),
    "the hashed SubPlan is tested on another relation's rows": (
        "Nested Loop Semi Join\n  ->  Seq Scan on end_state_probe datasets\n"
        "  ->  Seq Scan on organizations o\n        Filter: (hashed SubPlan 1)\n"
        "        SubPlan 1\n"
        f"          ->  {_MEMBER}",
        {1},
    ),
    "the value sits in a SubPlan that is not the hashed one": (
        "Seq Scan on end_state_probe datasets\n"
        "  Filter: ((hashed SubPlan 1) OR (SubPlan 2))\n  SubPlan 1\n"
        "    ->  Seq Scan on memberships m1\n  SubPlan 2\n"
        f"    ->  Index Only Scan using ix on memberships m2\n"
        f"          Index Cond: (subject = {_V_SUB})"
    ),
    "a longer name that ends in the table's name is not the table": (
        "Hash Semi Join\n  Hash Cond: (old_datasets.organization_id = m.organization_id)\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Hash\n"
        f"        ->  {_MEMBER}"
    ),
    "an InitPlan gates the whole scan even beside a tied join": (
        "Result\n  One-Time Filter: $0\n  InitPlan 1 (returns $0)\n"
        f"    ->  {_MEMBER}\n"
        "  ->  Hash Semi Join\n        Hash Cond: (datasets.organization_id = m.organization_id)\n"
        "        ->  Seq Scan on end_state_probe datasets"
    ),
    "a one-time filter naming the table and the value is not a per-row condition": (
        "Seq Scan on end_state_probe datasets\n  Filter: (SubPlan 1)\n  SubPlan 1\n"
        f"    ->  Result\n          One-Time Filter: ((datasets.id)::text <> {_V_SUB})\n"
        "          ->  Seq Scan on memberships m"
    ),
    "a longer name that starts with the table's name is not the table": (
        "Hash Semi Join\n  Hash Cond: (datasets_v.organization_id = m.organization_id)\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Hash\n"
        f"        ->  {_MEMBER}"
    ),
    "a join's own condition is not tied by another join naming the table": (
        f"Nested Loop Semi Join\n  Join Filter: (m2.subject = {_V_SUB})\n"
        "  ->  Hash Semi Join\n        Hash Cond: (datasets.organization_id = m.organization_id)\n"
        "        ->  Seq Scan on end_state_probe datasets\n        ->  Hash\n"
        "              ->  Seq Scan on memberships m\n  ->  Seq Scan on memberships m2"
    ),
    "a SubPlan numbered past nine is not the hashed SubPlan 1": (
        "Seq Scan on end_state_probe datasets\n"
        "  Filter: ((hashed SubPlan 1) OR (SubPlan 12))\n  SubPlan 1\n"
        "    ->  Seq Scan on memberships m1\n  SubPlan 12\n"
        f"    ->  {_MEMBER}"
    ),
    "a name that ends in the table's name after a $ is not the table": (
        "Hash Semi Join\n  Hash Cond: (x$datasets.organization_id = m.organization_id)\n"
        "  ->  Seq Scan on end_state_probe datasets\n  ->  Hash\n"
        f"        ->  {_MEMBER}"
    ),
}


def _judge(case):
    case = case if isinstance(case, tuple) else (case,)
    plan, ties, alias, exists = case + (set(), "datasets", set())[len(case) - 1 :]
    return es._context_filters_rows(
        plan,
        alias,
        frozenset(f"SubPlan {n}" for n in ties),
        frozenset(f"SubPlan {n}" for n in exists),
    )


@pytest.mark.parametrize("case", TIED.values(), ids=list(TIED))
def test_a_value_on_a_relation_tied_to_the_rows_filters_them(case):
    assert _judge(case) is True


@pytest.mark.parametrize("case", UNTIED.values(), ids=list(UNTIED))
def test_a_value_nothing_ties_to_the_rows_filters_nothing(case):
    assert _judge(case) is False


def _subplan(test, hashed="true", number=2):
    return (
        f"{{SUBPLAN :subLinkType 2 :testexpr {test} :paramIds (i 1) :plan_id {number} "
        f":plan_name SubPlan\\ {number} :firstColType 25 :useHashTable {hashed} "
        ":unknownEqFalse true :setParam <> :parParam <> :args <>}"
    )


_VAR = "{VAR :varno 1 :varattno 2 :vartype 2950 :varnullingrels (b) :varlevelsup 0 :location 9}"
_PARAM = "{PARAM :paramkind 1 :paramid 1 :paramtype 25 :location -1}"


def _test(left, right=_PARAM):
    return f"{{OPEXPR :opno 98 :opfuncid 67 :args ({left} {right}) :location -1}}"


def _relabel(node):
    return f"{{RELABELTYPE :arg {node} :resulttype 25 :resulttypmod -1 :resultcollid 100}}"


def _io(node):
    return f"{{COERCEVIAIO :arg {node} :resulttype 25 :coerceformat 1 :location 5}}"


@pytest.mark.parametrize(
    "tree,tied",
    [
        (_subplan(_test(_VAR)), ["SubPlan 2"]),
        (_subplan(_test(_io(_VAR)), number=12), ["SubPlan 12"]),
        (_subplan(_test(_relabel(_VAR))), ["SubPlan 2"]),
        (_subplan(_test(_relabel(_io(_VAR)))), ["SubPlan 2"]),
        (_subplan(_test(_VAR, _relabel(_PARAM))), ["SubPlan 2"]),
        (_subplan(_test(_io(_VAR).replace(":resulttype 25 ", ":resulttype 1043 "))), ["SubPlan 2"]),
        # a cast that can map many values to one does not tie: `::"char"`, `::varchar(1)`,
        # an I/O coercion to another type, a relabel that sets a length
        (
            _subplan(
                _test(f"{{FUNCEXPR :funcid 1 :funcformat 1 :args ({_io(_VAR)}) :location 3}}")
            ),
            [],
        ),
        (_subplan(_test(_io(_VAR).replace(":resulttype 25 ", ":resulttype 18 "))), []),
        (_subplan(_test(_relabel(_VAR).replace(":resulttypmod -1 ", ":resulttypmod 5 "))), []),
        (
            _subplan(
                _test(
                    _io(_relabel(_VAR)).replace(
                        " :resulttype 25 :coerceformat", " :resulttype 18 :coerceformat"
                    )
                )
            ),
            [],
        ),
        (_subplan(_test(f"{{COERCETODOMAIN :arg {_VAR} :resulttype 9 :resulttypmod -1 }}")), []),
        # a function of the column, a constant, or another level's column ties nothing
        (
            _subplan(
                _test(f"{{FUNCEXPR :funcid 3060 :funcformat 0 :args ({_io(_VAR)}) :location 3}}")
            ),
            [],
        ),
        (_subplan(_test("{CONST :consttype 25 :constisnull false :location 1}")), []),
        (_subplan(_test(_VAR.replace(":varno 1 ", ":varno 2 "))), []),
        (_subplan(_test(_VAR.replace(":varattno 2 ", ":varattno 0 "))), []),
        (_subplan(_test(_VAR.replace(":varlevelsup 0 ", ":varlevelsup 1 "))), []),
        (_subplan(_test(_VAR, _VAR)), []),
        (_subplan(_test(_VAR), hashed="false"), []),
        (
            _subplan(_test(f"{{FUNCEXPR :funcid 1 :funcformat 2 :args ({_VAR}) :location 3}}")),
            [],
        ),
        (_subplan(_test(_VAR)).replace(" ", "\n  "), ["SubPlan 2"]),
        (_subplan(_test(_VAR).replace("{OPEXPR ", "{SCALARARRAYOPEXPR ")), []),
        (_subplan(f"{{BOOLEXPR :boolop and :args ({_test(_VAR)}) :location 1}}"), []),
        ("{SEQSCAN :plan_node_id 0}", []),
    ],
)
def test_the_planner_tree_shows_which_hashed_subplans_test_a_column_of_the_row(tree, tied):
    assert es.hashed_ties("{PLANNEDSTMT :subplans (" + tree + ")}") == tied


@pytest.mark.parametrize(
    "tree,found",
    [
        (_subplan(_test(_VAR)).replace(":subLinkType 2 ", ":subLinkType 0 "), ["SubPlan 2"]),
        (
            _subplan(_test(_VAR), number=12).replace(":subLinkType 2 ", ":subLinkType 0 "),
            ["SubPlan 12"],
        ),
        (
            _subplan(_test(_VAR)).replace(":subLinkType 2 ", ":subLinkType 0 ").replace(" ", "\n "),
            ["SubPlan 2"],
        ),
        (_subplan(_test(_VAR)), []),  # ANY: the hashed path judges it
        (  # one scalar SubPlan, one EXISTS: only the EXISTS
            _subplan(_test(_VAR), number=1).replace(":subLinkType 2 ", ":subLinkType 4 ")
            + " "
            + _subplan(_test(_VAR)).replace(":subLinkType 2 ", ":subLinkType 0 "),
            ["SubPlan 2"],
        ),
        (_subplan(_test(_VAR)).replace(":subLinkType 2 ", ":subLinkType 4 "), []),  # scalar
        (_subplan(_test(_VAR)).replace(":subLinkType 2 ", ":subLinkType 1 "), []),  # ALL
        ("{SEQSCAN :plan_node_id 0}", []),
    ],
)
def test_the_planner_tree_shows_which_subplans_are_exists_tests(tree, found):
    assert es.exists_subplans("{PLANNEDSTMT :subplans (" + tree + ")}") == found


def test_the_nodes_under_an_anti_join_are_marked():
    plan = (
        "Hash Join\n  ->  Hash Anti Join\n        ->  Seq Scan on end_state_probe datasets\n"
        "        ->  Hash\n              ->  Seq Scan on memberships m\n"
        "  ->  Seq Scan on organizations o"
    )
    assert [(n["alias"], n["anti"]) for n in es._plan_nodes(plan)] == [
        (None, False),
        (None, True),
        ("datasets", True),
        (None, True),
        ("m", True),
        ("o", False),
    ]


def test_the_policy_s_own_alias_names_the_table_in_its_plan():
    plan = _TIED_HASH_JOIN.replace("(datasets.", '("Data Sets".')
    state = copy.deepcopy(_clean())
    _p(state)["partial_context"][4].update(plan=plan)
    assert any(
        "admits every row with only issuer and subject set" in f for f in es.violations(state)
    )
    _p(state)["alias"] = '"Data Sets"'
    assert es.violations(state) == []


def test_the_plan_is_read_node_by_node():
    plan = (
        "Hash Semi Join\n  Hash Cond: (datasets.organization_id = m2.organization_id)\n"
        "  ->  Seq Scan on end_state_probe datasets\n        Filter: (SubPlan 12)\n"
        "        SubPlan 12\n          ->  Seq Scan on memberships _m\n"
        "                Filter: ((_m.subject)::text = (m2.subject)::text)\n"
        "        SubPlan 3 (not a block)\n          ->  Seq Scan on memberships m3\n"
        "  ->  Index Scan Backward using ix on memberships m2"
    )
    assert [(n["relation"], n["alias"], n["blocks"]) for n in es._plan_nodes(plan)] == [
        (None, None, set()),
        ("end_state_probe", "datasets", set()),
        ("memberships", "_m", {"SubPlan 12"}),
        ("memberships", "m3", set()),
        ("memberships", "m2", set()),
    ]
    assert es._QUALIFIER.findall(
        "((datasets.organization_id)::text = (m2.organization_id)::text)"
    ) == [
        "datasets",
        "m2",
    ]
    assert es._QUALIFIER.findall("(_m.subject = 'v'::text)") == ["_m"]
    assert es._QUALIFIER.findall("(datasets.id = memberships_1.organization_id)") == [
        "datasets",
        "memberships_1",
    ]


@pytest.mark.parametrize(
    "text,masked,literals",
    [
        ("(a = 'x') OR b", "(a = '') OR b", [["x"]]),
        ("a <> 'it''s (x'", "a <> ''", [["it's (x"]]),
        ('m."o\'" = d.id OR v."\')"', 'm."o\x03" = d.id OR v."\x03\x02"', [[]]),
        ('"a""b c".x', '"a""b\x04c".x', [[]]),
        ('"a.b,c:d(e"', '"a\x05b\x06c\x07d\x01e"', [[]]),
        # a line break inside a literal or an identifier is never a new line
        ("'x\ny' z\nw 'v'", "''\x08 z\nw ''", [["x\ny"], ["v"]]),
        ('"x\ny" z', '"x\x08y" z', [[]]),
        ("'open", "''", [["open"]]),
    ],
)
def test_literals_and_quoted_identifiers_are_read_as_tokens(text, masked, literals):
    assert es._mask(text) == (masked, literals)


def test_the_planned_policy_and_alias_cannot_fake_plan_lines():
    """A quoted alias with line breaks in it (`memberships "m<LF>  One-Time Filter: false<LF> x"`)
    or a literal with them could print lines the plan does not have: such a plan is reported."""
    plan = _TIED_HASH_JOIN.replace("memberships m\n", 'memberships "m\n  Filter: (x)\n x" m\n')
    assert es._context_filters_rows(_TIED_HASH_JOIN, "datasets") is True
    assert es._context_filters_rows(plan, "datasets") is False
    literal = _TIED_HASH_JOIN.replace(
        f"(subject = {_V_SUB})", f"(subject = {_V_SUB[:-7]}\nx'::text)"
    )
    assert es._context_filters_rows(literal, "datasets") is False
    # a table whose plan names current_setting only inside a quoted name has no row filter
    state = copy.deepcopy(_clean())
    _app(state)["plans"]["datasets"] = "Seq Scan on \"current_setting('app.x')\" datasets"
    assert any("no row filter in its plan" in f for f in es.violations(state))


def _a_fresh_import():
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, rls_end_state as es; "
            "print(json.dumps([es._PROBE_TABLE, es.PRESENT_VALUES]))",
        ],
        cwd=ROOT / "tests" / "security",
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout)


def test_the_probe_table_and_the_set_values_are_new_on_every_run(monkeypatch):
    (name1, values1), (name2, values2) = _a_fresh_import(), _a_fresh_import()
    assert name1 != name2 and all(
        re.fullmatch(r"end_state_probe_[0-9a-f]{16}", n) for n in (name1, name2)
    )
    assert values1.keys() == values2.keys() == es.REVIEWED_SETTINGS
    for setting in values1:
        assert values1[setting] != values2[setting]
        assert re.fullmatch(r"'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}'::text", values1[setting])
    assert len(set(values1.values())) == 3
    # a table a migration made under the old fixed name is just another relation
    monkeypatch.setattr(es, "_PROBE_TABLE", "end_state_probe_0123456789abcdef")
    plan = (
        "Nested Loop Semi Join\n  ->  Seq Scan on end_state_probe_0123456789abcdef datasets\n"
        "        Filter: (id IS NOT NULL)\n  ->  Seq Scan on end_state_probe e\n"
        f"        Filter: (subject = {_V_SUB})"
    )
    assert es._context_filters_rows(plan, "datasets") is False


def test_the_parser_reads_the_probe_the_probe_query_plans():
    assert "pg_temp.{_PROBE_TABLE}" in inspect.getsource(es._probe_absent_context)
    plan = (
        'Seq Scan on "end state" "My Table"\n  ->  Index Scan using "a b" on "x y" "M z"\n'
        '  ->  Seq Scan on "x""y" "M""z"'
    )
    assert [(n["relation"], n["alias"]) for n in es._plan_nodes(plan)] == [
        ('"end\x04state"', '"My\x04Table"'),
        ('"x\x04y"', '"M\x04z"'),
        ('"x""y"', '"M""z"'),
    ]
    assert es._node_after("x {a {b} c} d", "x") == "{a {b} c}"
    assert es._node_after("x {a \\} {b} c} d", "x") == "{a \\} {b} c}"
    assert es._node_after("x {a", "x") is None and es._node_after("x", "y") is None


# GOV-F13: every application-role rule runs for sovra_worker and sovra_upload_sweeper too.
_ALLOW_ALL_PLAN = "Seq Scan on datasets"  # a column SELECT under a policy folded to true
WORKER_CASES = [
    (
        lambda s: _login(s, "sovra_worker").update(bypassrls=True),
        "the application role sovra_worker has BYPASSRLS",
    ),
    (
        lambda s: _login(s, "sovra_worker").update(superuser=True),
        "the application role sovra_worker is a superuser",
    ),
    (
        lambda s: _login(s, "sovra_upload_sweeper").update(createdb=True),
        "the application role sovra_upload_sweeper has CREATEDB",
    ),
    (
        lambda s: _login(s, "sovra_worker").update(createrole=True),
        "the application role sovra_worker has CREATEROLE",
    ),
    (
        lambda s: _login(s, "sovra_worker", create_grants=["schema public"]),
        "the application role sovra_worker may CREATE in schema public",
    ),
    (
        lambda s: (
            _login(s, "sovra_worker"),
            s["memberships"].append(("sovra_worker", "sovra_app")),
        ),
        "the application role sovra_worker is a member of sovra_app",
    ),
    (
        lambda s: s["roles"].append(_role("sovra_other", login=True)),
        "role sovra_other can log in and is not a reviewed login role",
    ),
    (
        lambda s: _login(s, "sovra_worker", {"datasets": _ALLOW_ALL_PLAN}),
        "datasets: readable by the application role sovra_worker with no row filter in its plan: "
        "Seq Scan",
    ),
    (
        lambda s: _login(s, "sovra_upload_sweeper", {"datasets": _ALLOW_ALL_PLAN}),
        "datasets: readable by the application role sovra_upload_sweeper with no row filter",
    ),
    (
        lambda s: _login(
            s,
            "sovra_worker",
            {"datasets": "Delete on datasets\n  ->  Seq Scan on datasets"},
            probes={"datasets": "delete"},
        ),
        "datasets: deletable by the application role sovra_worker with no row filter",
    ),
    (
        lambda s: _login(s, "sovra_worker", {"datasets": "PLAN-ERROR InsufficientPrivilege: x"}),
        "datasets: readable by the application role sovra_worker with no row filter in its plan: "
        "PLAN-ERROR",
    ),
    (
        lambda s: _login(s, "sovra_worker", privileges={"datasets": ["TRUNCATE"]}),
        "datasets: the application role sovra_worker holds TRUNCATE",
    ),
    (
        lambda s: _login(s, "sovra_worker", system_grants=["SELECT on pg_authid (readable by it)"]),
        "the application role sovra_worker holds SELECT on pg_authid",
    ),
    (
        lambda s: _login(s, "sovra_upload_sweeper", exempt_grants=[("alembic_version", "SELECT")]),
        "alembic_version: exempt table, but sovra_upload_sweeper holds SELECT",
    ),
    # GOV-F13 review: an owner may alter or drop what it owns, and a policy that calls it
    (
        lambda s: _login(s, "sovra_worker", owned=["function end_state_narrow()"]),
        "the application role sovra_worker owns function end_state_narrow()",
    ),
    (
        lambda s: _app(s)["owned"].append("function end_state_narrow()"),
        "the application role sovra_app owns function end_state_narrow()",
    ),
    (
        lambda s: _login(s, "sovra_upload_sweeper", owned=["large object 424242"]),
        "the application role sovra_upload_sweeper owns large object 424242",
    ),
    (
        # a role that exists but whose rights collect() did not read is never a silent pass
        lambda s: s["roles"].append(_role("sovra_worker", login=True)),
        "the application role sovra_worker exists but its rights were not read",
    ),
]

CASES = WORKER_CASES + [
    # the two shapes the static gate missed on 2026-12-09
    (lambda s: _p(s).update(using="true"), "policy tenant_isolation USING is a bare `true`"),
    (lambda s: _t(s).update(force=False), "datasets: row-level security is not forced"),
    # the table
    (lambda s: _t(s).update(rls=False), "datasets: row-level security is not enabled"),
    (lambda s: _t(s).update(owner="sovra_app"), "owned by sovra_app, not the migration role"),
    (lambda s: _t(s).update(owner="group_owner"), "owned by group_owner, not the migration role"),
    (lambda s: _t(s).update(kind="f"), "datasets: a foreign table cannot carry row-level security"),
    (
        lambda s: _app(s)["privileges"].update(datasets=["TRUNCATE"]),
        "datasets: the application role sovra_app holds TRUNCATE",
    ),
    (
        lambda s: s["policies"].__setitem__(
            slice(None), [p for p in s["policies"] if p["table"] != "datasets"]
        ),
        "datasets: has no policy",
    ),
    (
        lambda s: s["tables"].append(_table("raw.new_table", rls=False, force=False)),
        "raw.new_table: row-level security is not enabled",
    ),
    (
        lambda s: _app(s)["plans"].update(datasets="Seq Scan on datasets"),
        "datasets: readable by the application role with no row filter in its plan",
    ),
    (
        lambda s: _app(s)["plans"].update(datasets="PLAN-ERROR ProgrammingError: role missing"),
        "datasets: readable by the application role with no row filter in its plan: PLAN-ERROR",
    ),
    # permissive policies
    (lambda s: _p(s).update(with_check="(true)"), "WITH CHECK is a bare `true`"),
    (lambda s: _p(s).update(using="( TRUE )"), "USING is a bare `true`"),
    (lambda s: _p(s).update(using=None), "has no USING expression"),
    (
        lambda s: _extra(s, command="w", using=None, with_check=None),
        "policy extra has no USING expression",
    ),
    (
        lambda s: _extra(s, command="d", using=None, with_check=None),
        "policy extra has no USING expression",
    ),
    (
        lambda s: _extra(s, command="a", using=None, with_check=None),
        "policy extra has no WITH CHECK expression",
    ),
    (
        lambda s: _extra(s, command="r", using="(deleted_at IS NULL)", with_check=None),
        "policy extra USING does not depend on the request's context",
    ),
    (
        lambda s: _extra(
            s, command="r", using="((current_setting('x'::text, true) IS NULL) OR true)"
        ),
        "policy extra USING reads a setting outside the reviewed set: x",
    ),
    (
        lambda s: _p(s).update(
            with_check="((current_setting('app.system'::text, true) = 'on'::text) OR "
            + TENANT
            + ")"
        ),
        "WITH CHECK reads a setting outside the reviewed set: app.system",
    ),
    (
        lambda s: _p(s).update(using="(organization_id = (current_setting(name_column))::uuid)"),
        "USING does not depend on the request's context",
    ),
    (
        lambda s: _p(s).update(references_column=False),
        "policy tenant_isolation does not reference a column of its table",
    ),
    # roles
    (
        lambda s: s["roles"][0].update(bypassrls=True),
        "the application role sovra_app has BYPASSRLS",
    ),
    (
        lambda s: s["roles"][0].update(superuser=True),
        "the application role sovra_app is a superuser",
    ),
    (lambda s: s["roles"][0].update(replication=True), "sovra_app has REPLICATION"),
    (lambda s: s["roles"][0].update(createrole=True), "sovra_app has CREATEROLE"),
    (lambda s: s["roles"][0].update(createdb=True), "sovra_app has CREATEDB"),
    (lambda s: s["roles"].clear(), "the application role sovra_app does not exist"),
    (lambda s: s["roles"].append(_role("worker", bypassrls=True)), "role worker has BYPASSRLS"),
    (lambda s: s["roles"].append(_role("root2", superuser=True)), "role root2 is a superuser"),
    (lambda s: s["roles"].append(_role("repl", replication=True)), "role repl has REPLICATION"),
    (
        lambda s: s["memberships"].append(("sovra_app", "group_owner")),
        "the application role sovra_app is a member of group_owner",
    ),
    (
        lambda s: s["memberships"].append(("worker", "sovra_migrate")),
        "role worker is a member of sovra_migrate",
    ),
    (
        lambda s: s["roles"].append(_role("worker", login=True)),
        "role worker can log in and is not a reviewed login role",
    ),
    (
        lambda s: s["settings"].append("every role in database x: app.current_organization_id=0"),
        "a setting is stored for every role in database x: app.current_organization_id=0",
    ),
    # rows admitted when the request carries no context
    (
        lambda s: _p(s)["absent_context"][0].update(plan="Seq Scan on end_state_probe"),
        "policy tenant_isolation USING admits rows when the request's context is absent: Seq Scan",
    ),
    (
        lambda s: _p(s)["absent_context"][3].update(
            plan="Seq Scan on end_state_probe\n  Filter: (archived = false)"
        ),
        "policy tenant_isolation WITH CHECK admits rows when the request's context is empty",
    ),
    (
        lambda s: _p(s)["absent_context"][1].update(plan="PROBE-ERROR InvalidTextRepresentation"),
        "USING could not be planned with the request's context empty (compare through NULLIF",
    ),
    # the no-rows plan must be the whole plan: not a sub-node of it, not a string inside it
    (
        lambda s: _p(s)["absent_context"][0].update(
            plan="Result\n  One-Time Filter: (NOT $0)\n  InitPlan 1 (returns $0)\n"
            "    ->  Result\n          One-Time Filter: false\n  ->  Seq Scan on end_state_probe"
        ),
        "USING admits rows when the request's context is absent: Result",
    ),
    (
        lambda s: _p(s)["absent_context"][0].update(
            plan="Seq Scan on end_state_probe\n"
            "  Filter: ((name)::text <> 'One-Time Filter: false'::text)"
        ),
        "USING admits rows when the request's context is absent: Seq Scan",
    ),
    (
        lambda s: _p(s)["absent_context"][0].update(plan="Result\n  One-Time Filter: false\nX"),
        "USING admits rows when the request's context is absent",
    ),
    (
        lambda s: _app(s)["plans"].update(
            datasets="Seq Scan on datasets\n  Filter: (name <> 'Result\n  One-Time Filter: false')"
        ),
        "datasets: readable by the application role with no row filter in its plan",
    ),
    # an arm that opens when only some reviewed settings are set
    (
        lambda s: _p(s)["partial_context"][0].update(plan="Seq Scan on end_state_probe datasets"),
        "policy tenant_isolation USING admits every row with only issuer set: Seq Scan",
    ),
    (
        lambda s: _p(s)["partial_context"][0].update(
            plan="Result\n  One-Time Filter: ($0)\n  InitPlan 1\n    ->  Result\n"
            "  ->  Seq Scan on end_state_probe datasets"
        ),
        "policy tenant_isolation USING admits every row with only issuer set: Result",
    ),
    (
        lambda s: _p(s)["partial_context"][0].update(plan="PROBE-ERROR Filter: x"),
        "admits every row with only issuer set: PROBE-ERROR",
    ),
    (
        # an InitPlan runs once and gates the whole scan, even when its condition names a value
        lambda s: _p(s)["partial_context"][4].update(
            plan="Result\n  One-Time Filter: $0\n  InitPlan 1 (returns $0)\n"
            "    ->  Index Only Scan using m_pk on memberships m\n"
            f"          Index Cond: (subject = {es.PRESENT_VALUES['app.current_subject']})\n"
            "  ->  Seq Scan on end_state_probe datasets"
        ),
        "policy tenant_isolation USING admits every row with only issuer and subject set: Result",
    ),
    (
        # a per-row condition that does not depend on what was set
        lambda s: _p(s)["partial_context"][3].update(
            plan="Seq Scan on end_state_probe datasets\n  Filter: (id IS NOT NULL)"
        ),
        "policy tenant_isolation USING admits every row with only subject set: Seq Scan",
    ),
    (
        # the value named only in a one-time filter gates the whole scan, not a row
        lambda s: _p(s)["partial_context"][3].update(
            plan="Result\n  One-Time Filter: (length("
            f"{es.PRESENT_VALUES['app.current_subject']}) > 0)\n  ->  Seq Scan on x"
        ),
        "policy tenant_isolation USING admits every row with only subject set: Result",
    ),
    (
        lambda s: _p(s)["partial_context"].pop(),
        "tenant_isolation WITH CHECK was not planned with only issuer and organization_id and",
    ),
    (
        # a membership subquery whose correlation compares the table's column with itself
        lambda s: _p(s)["partial_context"][4].update(plan=_UNTIED_SEMI_JOIN),
        "policy tenant_isolation USING admits every row with only issuer and subject set: Nested",
    ),
    (
        lambda s: s["altered_builtins"].append("current_setting(text,boolean) is no longer STABLE"),
        "built-in current_setting(text,boolean) is no longer STABLE (a migration altered it)",
    ),
    # a function, operator or cast a migration made decides nothing the planner can vouch for
    (
        lambda s: _p(s)["depends_on"].append("function is_app"),
        "policy tenant_isolation depends on function is_app, which a migration created",
    ),
    (
        lambda s: _app(s)["system_grants"].append("EXECUTE on pg_read_binary_file(text)"),
        "the application role sovra_app holds EXECUTE on pg_read_binary_file(text)",
    ),
    (
        lambda s: _p(s)["absent_context"].pop(2),
        "policy tenant_isolation WITH CHECK was not planned with the context absent",
    ),
    (
        lambda s: _p(s).update(absent_context=[]),
        "policy tenant_isolation USING was not planned with the context absent",
    ),
    (
        lambda s: _app(s)["plans"].update(datasets="Seq Scan on datasets\n  Filter: (name <> 'x')"),
        "datasets: readable by the application role with no row filter in its plan",
    ),
    (
        lambda s: _app(s)["plans"].update(
            datasets="Seq Scan on datasets\n  Filter: (gone = false)"
        ),
        "datasets: readable by the application role with no row filter in its plan",
    ),
    (lambda s: s["rules"].append("datasets: rule leak"), "datasets: rule leak (a rewrite rule"),
    (lambda s: s["foreign_servers"].append("loop"), "foreign server loop"),
    (lambda s: s["leakproof_functions"].append("fast"), "fast: LEAKPROOF function"),
    (lambda s: _app(s)["create_grants"].append("schema public"), "may CREATE in schema public"),
    (
        lambda s: s["default_privileges"].append("sovra_migrate in public: {sovra_app=arwd/x}"),
        "default privileges are defined: sovra_migrate in public",
    ),
    # other objects
    (lambda s: s["views"].append("all_datasets"), "all_datasets: a view"),
    (lambda s: s["definer_functions"].append("read_all"), "read_all: SECURITY DEFINER"),
    (
        lambda s: _app(s)["exempt_grants"].append(("alembic_version", "UPDATE")),
        "alembic_version: exempt table, but sovra_app holds UPDATE",
    ),
]


@pytest.mark.parametrize("mutate,expected", CASES, ids=[c[1][:60] for c in CASES])
def test_each_opened_surface_is_named(mutate, expected):
    state = copy.deepcopy(_clean())
    mutate(state)
    found = es.violations(state)
    assert any(expected in f for f in found), found
    # one fault, and nothing unrelated is reported with it
    assert all("memberships:" not in f for f in found), found


NARROWING = [
    # a restrictive policy can only narrow: none of the permissive rules apply to it
    lambda s: _extra(s, permissive=False, command="d", using="false", with_check=None),
    lambda s: _extra(s, permissive=False, command="r", using="(status <> 'deleted'::text)"),
    lambda s: _extra(s, permissive=False, command="r", using="true", references_column=False),
    # a restrictive policy is not probed at all, and may call what it likes
    lambda s: _extra(s, permissive=False, command="r", using="true", absent_context=[]),
    lambda s: _extra(s, permissive=False, command="r", depends_on=["function archived"]),
    # with only some settings set, a per-row condition may remain (an identity-scoped policy)
    lambda s: _p(s)["partial_context"][4].update(
        plan="Seq Scan on end_state_probe datasets\n"
        f"  Filter: ((subject)::text = {es.PRESENT_VALUES['app.current_subject']})"
    ),
    lambda s: _p(s)["partial_context"][1].update(
        plan="Index Scan using x on end_state_probe datasets\n  Index Cond: (organization_id = "
        f"({es.PRESENT_VALUES['app.current_organization_id']})::uuid)"
    ),
    # a correlated SubPlan the planner's tree shows is an EXISTS
    lambda s: _p(s)["partial_context"][4].update(
        plan="Seq Scan on end_state_probe datasets\n  Filter: (SubPlan 1)\n  SubPlan 1\n"
        "    ->  Index Scan using ix on memberships m\n"
        "          Index Cond: ((organization_id = datasets.organization_id) AND "
        f"(subject = {_V_SUB}))",
        exists=["SubPlan 1"],
    ),
    # a hashed SubPlan the planner's tree shows testing a column of the row
    lambda s: _p(s)["partial_context"][4].update(
        plan=_HASHED.format(test="(hashed SubPlan 2)"), ties=["SubPlan 2"]
    ),
    # a membership subquery joined to the table's own rows (the table is named `datasets.`)
    lambda s: _p(s)["partial_context"][4].update(plan=_TIED_HASH_JOIN),
    # trailing whitespace around the planner's no-rows result is still that result
    lambda s: _p(s)["absent_context"][0].update(plan="Result\n  One-Time Filter: false\n"),
    # a second sound permissive policy
    lambda s: _extra(s, command="r", with_check=None),
    # the application role may lack SELECT: then there is no plan to judge
    lambda s: _app(s)["plans"].pop("datasets"),
    # nothing can be read at all
    lambda s: _app(s)["plans"].update(datasets="Result\n  One-Time Filter: false"),
    # an ordinary extra role without rights of its own
    lambda s: s["roles"].append(_role("reader", createrole=True, createdb=True)),
    # the reviewed login role is the application role itself
    lambda s: s["roles"][0].update(login=False),
    # GOV-F13: sovra_worker with column SELECT on a properly policied table (the probe read
    # only its granted columns), USAGE on a sequence (not judged), a narrow column UPDATE (for
    # SELECT ... FOR SHARE) and an INSERT-only table it is not probed on
    lambda s: _login(
        s,
        "sovra_worker",
        {"datasets": PLAN, "memberships": PLAN.replace("Seq Scan", "Update on x\n  ->  Seq Scan")},
        probes={"datasets": "read", "memberships": "update"},
        skipped={"memberships_log": "holds only INSERT: no row is read through it"},
    ),
    # sovra_upload_sweeper: column SELECT on two tables, no write, nothing else
    lambda s: _login(
        s,
        "sovra_upload_sweeper",
        {"datasets": PLAN, "memberships": NO_ROWS},
        skipped={"alembic_version": "holds no privilege on it"},
    ),
    # both at once, sovra_worker and sovra_upload_sweeper beside sovra_app
    lambda s: (_login(s, "sovra_worker", {"datasets": PLAN}), _login(s, "sovra_upload_sweeper")),
]


@pytest.mark.parametrize("mutate", NARROWING)
def test_what_only_narrows_access_is_not_reported(mutate):
    state = copy.deepcopy(_clean())
    mutate(state)
    assert es.violations(state) == []


def test_a_table_with_only_restrictive_policies_denies_everyone_and_passes():
    state = _clean()
    _p(state).update(permissive=False, using="false", absent_context=[])
    _app(state)["plans"]["datasets"] = "Result\n  One-Time Filter: false"
    assert es.violations(state) == []


def test_an_exempt_table_is_exempt_only_by_its_exact_name():
    state = _clean()
    _t(state, "alembic_version").update(name="other.alembic_version")
    found = es.violations(state)
    assert "other.alembic_version: row-level security is not enabled" in found
    assert "other.alembic_version: has no policy" in found


def test_nothing_read_is_a_finding_not_a_pass():
    state = _clean()
    state["tables"] = [t for t in state["tables"] if t["name"] in es.EXEMPT_TABLES]
    assert es.violations(state) == ["no table was read from the catalog: nothing was judged"]


def test_the_sets_that_widen_the_rule_are_as_reviewed():
    # Adding to any of them is an ask-first change (CLAUDE.md); this pin makes it a visible diff.
    assert es.EXEMPT_TABLES == frozenset({"alembic_version"})
    assert es.REVIEWED_DEFINER_FUNCTIONS == frozenset()
    assert es.REVIEWED_SETTINGS == frozenset(
        {"app.current_organization_id", "app.current_subject", "app.current_issuer"}
    )
    assert es.APP_ROLE == "sovra_app"
    # GOV-F13: the restricted logins of migration 0069, judged by every application-role rule
    assert es.APP_ROLES == ("sovra_app", "sovra_worker", "sovra_upload_sweeper")
    assert es.REVIEWED_LOGIN_ROLES == frozenset(es.APP_ROLES)
    assert es.ABSENT_CONTEXT == (("absent", "NULL::text"), ("empty", "''::text"))
    assert set(es.PRESENT_VALUES) == set(es.SECOND_VALUES) == es.REVIEWED_SETTINGS
    # every combination with at least one setting set, once with each set of values
    combos = es.partial_contexts()
    assert len(combos) == 2 * (2 ** len(es.REVIEWED_SETTINGS) - 1)
    assert len({frozenset(v.items()) for _, v in combos}) == len(combos)
    assert len({label for label, _ in combos}) == len(combos)
    for _, values in combos:
        assert set(values.values()) <= set(es.PRESENT_VALUES.values()) or set(
            values.values()
        ) <= set(es.SECOND_VALUES.values())
    # the second values differ in shape where the type allows: a subject or issuer is not a UUID
    for setting in ("app.current_subject", "app.current_issuer"):
        first, second = es.PRESENT_VALUES[setting], es.SECOND_VALUES[setting]
        assert len(first) != len(second) and "-" not in second
    assert all(0 < len(v) for _, v in combos)
    assert any(len(v) == len(es.REVIEWED_SETTINGS) for _, v in combos)  # all of them set


def test_each_setting_is_replaced_by_its_own_value():
    expression = (
        "((a = current_setting('app.current_subject'::text, true)) AND "
        "(b = current_setting('app.current_issuer'::text, true)))"
    )
    assert es.with_context(expression, {"app.current_subject": "'s'::text"}, "NULL::text") == (
        "((a = 's'::text) AND (b = NULL::text))"
    )


@pytest.mark.parametrize(
    "expression,expected",
    [
        ("(id = (current_setting('app.x'::text, true))::uuid)", "(id = (NULL::text)::uuid)"),
        ("(a = current_setting('app.x'))", "(a = NULL::text)"),
        ("(a = current_setting( 'app.x'::text , false ))", "(a = NULL::text)"),
        ("(a = pg_catalog.current_setting('app.x'::text, true))", "(a = NULL::text)"),
        (
            "((a = current_setting('p'::text, true)) OR (b = current_setting('q'::text, true)))",
            "((a = NULL::text) OR (b = NULL::text))",
        ),
        # forms that cannot be replaced: nothing is proven, so nothing is returned
        ("(a = current_setting(name_column))", None),
        ("(a = current_setting('app.' || 'x'))", None),
        ("(a = current_setting('app.x', missing_ok))", None),
    ],
)
def test_the_context_is_replaced_in_every_call_or_not_at_all(expression, expected):
    assert es.without_context(expression, "NULL::text") == expected


def test_the_catalog_queries_find_objects_by_oid_not_by_schema_name():
    # A table, view or function hidden in a system schema is still created after initdb.
    for sql in (es.TABLES_SQL, es.VIEWS_SQL, es.DEFINER_SQL, es.ROLES_SQL, es.LEAKPROOF_SQL):
        assert "oid >= 16384" in sql, sql
        assert "nspname NOT" not in sql and "information_schema" not in sql, sql
    assert "'r', 'p', 'f'" in es.TABLES_SQL
    assert "polpermissive" in es.POLICIES_SQL and "polwithcheck" in es.POLICIES_SQL
    # every role's membership and every scope of stored setting, not only the application role's
    assert "to_regrole" not in es.MEMBERSHIPS_SQL
    assert "WHERE" not in es.SETTINGS_SQL
    # the probe table cannot be replaced through a search path, and the no-rows result is exact
    source = inspect.getsource(es._probe_absent_context)
    assert source.count("pg_temp.{_PROBE_TABLE}") == 2 and "end_state_probe" not in source
    # the planner's trees go to this client only, never the server (or CI service) log
    assert "SET LOCAL log_min_messages = panic" in source
    assert es._NO_ROWS_PLAN == "Result\n  One-Time Filter: false"
    for kind in ("pg_proc", "pg_operator", "pg_cast"):
        assert f"'{kind}'::regclass" in es.POLICIES_SQL


@pytest.mark.parametrize(
    "changed",
    [
        "apps/api/alembic/versions/0099_new.py",
        "apps/api/alembic/versions/0099_raw.sql",
        "apps/api/alembic/env.py",
        "apps/api/alembic.ini",
        "packages/security/boundary_database.py",
        "tests/security/rls_end_state.py",
        "tests/integration/test_rls_end_state.py",
    ],
)
def test_ci_selects_the_end_state_job_for_every_file_that_can_move_it(changed):
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    jobs = [j for j in cp.workflow_jobs(workflow) if j.endswith("-integration")]
    selected, _ = cp.select_jobs([changed], workflow, workflow, "", jobs, root=ROOT)
    assert "rls-end-state-integration" in selected
    untouched, _ = cp.select_jobs(
        ["apps/web/app/page.tsx"], workflow, workflow, "", jobs, root=ROOT
    )
    assert "rls-end-state-integration" not in untouched


def test_a_role_with_only_column_select_is_probed_on_its_granted_columns():
    """GOV-F13: a table is never skipped when the role may read it, whatever its grant's form."""
    right = {"select_all": False, "select_columns": [], "delete": False, "update_column": None}
    assert es._probe_sql("public.t", right) is None
    assert es._probe_sql("public.t", {**right, "select_columns": ["ctid"]}) == (
        "read",
        "SELECT ctid FROM public.t",
    )
    assert es._probe_sql("public.t", {**right, "select_columns": ["id", '"Org"']}) == (
        "read",
        'SELECT id, "Org" FROM public.t',
    )
    assert es._probe_sql("public.t", {**right, "select_all": True, "select_columns": ["id"]}) == (
        "read",
        "SELECT * FROM public.t",
    )
    # no SELECT of any kind: the first write path that reads rows
    assert es._probe_sql("public.t", {**right, "delete": True, "update_column": "s"}) == (
        "delete",
        "DELETE FROM public.t",
    )
    assert es._probe_sql("public.t", {**right, "update_column": "status"}) == (
        "update",
        "UPDATE public.t SET status = DEFAULT",
    )
    # with column SELECT, the read path comes first even when it may write
    assert es._probe_sql("public.t", {**right, "select_columns": ["id"], "delete": True})[0] == (
        "read"
    )


def test_an_absent_application_role_is_skipped_and_named():
    state = _clean()
    line = es.coverage(state)
    assert "sovra_worker absent (skipped: it cannot log in)" in line
    assert "sovra_upload_sweeper absent (skipped: it cannot log in)" in line
    assert "sovra_app: 2 plans (2 read)" in line
    _login(
        state,
        "sovra_upload_sweeper",
        {"datasets": PLAN},
        skipped={"memberships": "holds no privilege on it", "x": "holds only INSERT: ..."},
    )
    line = es.coverage(state)
    assert "sovra_upload_sweeper: 1 plans (1 read), 1 tables with no privilege, 1 with no" in line
    assert "sovra_upload_sweeper absent" not in line
    assert es.violations(state) == []


def test_the_rights_are_read_for_each_application_role_that_exists():
    source = inspect.getsource(es.collect)
    assert "for role in APP_ROLES if role in existing" in source
    assert 'SET LOCAL ROLE "{role}"' in inspect.getsource(es._collect_rights)
    # column grants count: any column SELECT, the first updatable column, every privilege held
    assert "a.attnum <> 0" in es._COLUMNS  # system columns (ctid) count as readable columns
    assert es.TABLE_RIGHTS_SQL.count(f"FROM {es._COLUMNS}") == 2
    assert "s.deptype = 'o'" in es.OWNED_SQL and "to_regrole(:role)" in es.OWNED_SQL
    for needle in (
        "has_column_privilege(r.oid, c.oid, a.attnum, 'SELECT')",
        "has_column_privilege(r.oid, c.oid, a.attnum, 'UPDATE')",
        "has_any_column_privilege(r.oid, c.oid, p)",
    ):
        assert needle in es.TABLE_RIGHTS_SQL
