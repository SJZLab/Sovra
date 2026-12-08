#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,union-attr,index,call-arg"
"""FTF-0614-P1 negative-test proof: evaluation case artifact references (Section 6.19
`raw_output_uri encrypted`, `tool_trace_uri`), no database or network.

M  the case-artifact migration (REVISION below), statically: revision chain on DOWN_REVISION, the four nullable columns, the reference
   CHECKs bound to the row's own organization and case, the not_run CHECK, no grant or RLS change,
   a reversible downgrade; each protection removed from a copy of the source turns the findings
   non-empty (fault -> RED). The offline `alembic upgrade --sql` rendering is pinned too.
S  `app.evaluation.evaluation_run_store` over the FTF-R004-P5 SQLite stand-in world: references
   stored, every reference refusal (shape, foreign organization, another case, digest, type,
   not_run) writing nothing, the result document covering a reference only when present (a run
   without references hashes exactly as before the case-artifact migration), tampering detected on read, and the view
   serving references only to `ARTIFACT_READ_ROLES` and never for a final_qualification run.
R  the router passes the authorized caller's role to the store, for every reader role.
W  `workers.evaluation.case_artifact_writer` against an in-memory S3 double that enforces SSE-C
   (a read without the right customer key is refused): configuration parsing, the tenant key, the
   SSE-C headers on write and read, read-back verification, content-free errors, size bound, no
   secret in repr. The real SeaweedFS + PostgreSQL 16 proof is
   `tests/integration/test_ftf_0614_p1_case_artifacts.py`.

Run: `uv run python3 tests/tasks/test_ftf_0614_p1.py`
"""

# ruff: noqa: E501
from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy import text  # noqa: E402
from workers.evaluation import case_artifact_writer as writer  # noqa: E402

from app.auth.rbac_middleware import Role  # noqa: E402
from app.evaluation import evaluation_run_routes as routes  # noqa: E402
from app.evaluation import evaluation_run_store as store  # noqa: E402
from app.services.storage_semantics_client import S3Error  # noqa: E402

CID = "FTF-0614-P1"
FAILURES: list[str] = []
CHECKS = [0]
# the one place the chain position lives (rechained when main gains a migration first)
REVISION = "0049_evaluation_case_artifacts"
DOWN_REVISION = "0048_review_export_binding"
MIGRATION = ROOT / "apps" / "api" / "alembic" / "versions" / f"{REVISION}.py"


def check(area: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID} {area}] {description}")


def _load_p5() -> Any:
    spec = importlib.util.spec_from_file_location(
        "ftf_r004_p5_world", ROOT / "tests" / "tasks" / "test_ftf_r004_p5.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


P5 = _load_p5()
ORG1, ORG2 = P5.ORG1, P5.ORG2
KINDS = ("raw_output", "tool_trace")
ARTIFACT_KEYS = {f"{k}_{p}" for k in KINDS for p in ("uri", "sha256")}
BUCKET = "sovra-eval-artifacts"


def uri(
    case: uuid.UUID, org: uuid.UUID = ORG1, kind: str = "raw_output", bucket: str = BUCKET
) -> str:
    return (
        f"s3://{bucket}/organizations/{org}/evaluation-case-artifacts/{case}/0123abcd.{kind}.json"
    )


def digest(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def ref(case: uuid.UUID, kind: str = "raw_output", **over: Any) -> store.ArtifactReference:
    values = {"uri": uri(case, kind=kind), "sha256": digest(f"{case}{kind}")}
    values.update(over)
    return store.ArtifactReference(**values)


def with_refs(
    w: Any, refs: dict[int, dict[str, Any]], categories: tuple[str, ...] = P5.CATEGORIES_HAPPY
) -> Any:
    data = P5.run_input(w, categories)
    cases = []
    for i, case in enumerate(data.cases):
        cases.append(
            store.CaseResultInput(case_id=case.case_id, category=case.category, **refs.get(i, {}))
        )
    return P5.run_input(w, categories, cases=tuple(cases))


def code_of(fn: Any) -> str | None:
    try:
        fn()
    except store.EvaluationRunError as exc:
        return exc.code
    except writer.CaseArtifactError as exc:
        return exc.code
    except BaseException as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return None


def rec(w: Any, data: Any, ctx: Any = None, bucket: Any = BUCKET) -> Any:
    """Records through the store with the configured artifact bucket (FTF-0614-P2 bucket pin)."""
    return store.record_evaluation_run(
        w.session, ctx or w.ctx, data, actor=P5.WRITER, artifact_bucket=bucket
    )


def refuses(w: Any, label: str, code: str, fn: Any) -> None:
    before = w.counts()
    got = code_of(fn)
    check("REFUSE", f"{label}: refused with {code} (got {got})", got == code)
    check("REFUSE", f"{label}: wrote nothing", w.counts() == before)


# ---------------------------------------------------------------------------------------------
# M: the case-artifact migration
# ---------------------------------------------------------------------------------------------


def migration_findings(src: str) -> list[str]:
    findings: list[str] = []
    module: dict[str, Any] = {}
    try:
        exec(compile(src, REVISION, "exec"), module)  # noqa: S102 -- the repository's own migration
    except Exception as exc:  # noqa: BLE001
        return [f"does not load: {exc}"]
    if module.get("revision") != REVISION:
        findings.append("revision")
    if module.get("down_revision") != DOWN_REVISION:
        findings.append("down_revision")
    ops: list[tuple[str, tuple[Any, ...]]] = []

    class Op:
        def __getattr__(self, name: str) -> Any:
            return lambda *a, **k: ops.append((name, a + tuple(sorted(k.items()))))

    module["op"] = Op()
    module["upgrade"]()
    added = {
        a[1].name: a[1]
        for name, a in ops
        if name == "add_column" and a[0] == "evaluation_case_results"
    }
    for kind in KINDS:
        for part, length in (("uri", 512), ("sha256", 64)):
            col = added.get(f"{kind}_{part}")
            if col is None or not col.nullable or getattr(col.type, "length", None) != length:
                findings.append(f"column {kind}_{part}")
    if set(added) != ARTIFACT_KEYS:
        findings.append(f"exactly the four columns: {sorted(added)}")
    checks = {
        a[0]: a[2]
        for name, a in ops
        if name == "create_check_constraint" and a[1] == "evaluation_case_results"
    }
    for kind in KINDS:
        sql = checks.get(f"ck_evaluation_case_results_{kind}_reference", "")
        for needle in (
            f"num_nulls({kind}_uri, {kind}_sha256) <> 1 AND ({kind}_uri IS NULL OR (",
            f"{kind}_sha256 ~ '^[0-9a-f]{{64}}$'",
            f"split_part({kind}_uri, '/', 5) = organization_id::text",
            f"split_part({kind}_uri, '/', 7) = case_id::text",
            "/evaluation-case-artifacts/",
            "^s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]/organizations/",
            "/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$'",
        ):
            if needle not in sql:
                findings.append(f"{kind} check lacks {needle!r}")
    not_run = checks.get("ck_evaluation_case_results_not_run_artifacts", "")
    if not_run != "status <> 'not_run' OR (raw_output_uri IS NULL AND tool_trace_uri IS NULL)":
        findings.append("not_run check")
    if len(checks) != 3:
        findings.append("exactly three checks")
    forbidden = {
        "execute",
        "drop_table",
        "alter_column",
        "drop_constraint",
        "drop_column",
        "create_table",
    }
    if forbidden & {name for name, _ in ops}:
        findings.append("upgrade touches more than columns and checks (grants / RLS unchanged)")
    ops.clear()
    module["downgrade"]()
    dropped = {a[1] for name, a in ops if name == "drop_column"}
    if dropped != ARTIFACT_KEYS or sum(1 for name, _ in ops if name == "drop_constraint") != 3:
        findings.append("downgrade does not remove exactly what upgrade added")
    return findings


def part_m() -> None:
    src = MIGRATION.read_text(encoding="utf-8")
    check(
        "MIGRATION",
        f"{REVISION} as written: {migration_findings(src)}",
        migration_findings(src) == [],
    )
    faults = {
        "organization binding removed": (
            "AND split_part({uri}, '/', 5) = organization_id::text ",
            "",
        ),
        "case binding removed": ("AND split_part({uri}, '/', 7) = case_id::text))", "))"),
        "digest pattern removed": ("{digest} ~ {_HEX64} AND ", ""),
        "pairing removed": ('f"num_nulls({uri}, {digest}) <> 1 AND ', 'f"'),
        "null short-circuit widened": ("({uri} IS NULL OR (", "({uri} IS NOT NULL OR ("),
        "resource segment loosened": ('+ "/evaluation-case-artifacts/"', '+ "/[a-z-]+/"'),
        "not_run check removed": ("status <> 'not_run' OR ", ""),
        "column made wider": ("sa.String(512)", "sa.Text()"),
        "re-chained": (
            f'down_revision = "{DOWN_REVISION}"',
            'down_revision = "0041_evaluation_runs"',
        ),
    }
    for label, (old, new) in faults.items():
        check("MIGRATION", f"fault present in source: {label}", old in src)
        check(
            "MIGRATION",
            f"fault -> RED: {label}",
            migration_findings(src.replace(old, new, 1)) != [],
        )


def part_m_sql() -> None:
    env = {**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://u@localhost/x"}
    done = subprocess.run(
        [
            "uv",
            "run",
            "--no-sync",
            "alembic",
            "upgrade",
            "--sql",
            f"{DOWN_REVISION}:{REVISION}",
        ],
        cwd=ROOT / "apps" / "api",
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
        check=False,
    )
    sql = done.stdout
    check(
        "MIGRATION",
        f"offline upgrade renders ({done.returncode}): {done.stderr[-300:]}",
        done.returncode == 0,
    )
    for kind in KINDS:
        check(
            "MIGRATION", f"{kind}_uri column rendered", f"ADD COLUMN {kind}_uri VARCHAR(512)" in sql
        )
        check(
            "MIGRATION",
            f"{kind}_sha256 column rendered",
            f"ADD COLUMN {kind}_sha256 VARCHAR(64)" in sql,
        )
        check(
            "MIGRATION",
            f"{kind} reference check rendered",
            f"ck_evaluation_case_results_{kind}_reference" in sql,
        )
    check(
        "MIGRATION",
        "no grant, policy or RLS statement in the migration",
        not re.search(r"GRANT|REVOKE|POLICY|ROW LEVEL", sql),
    )
    check(
        "MIGRATION",
        f"alembic_version moves {DOWN_REVISION} -> {REVISION}",
        f"version_num='{REVISION}'" in sql,
    )
    heads = subprocess.run(
        ["uv", "run", "--no-sync", "alembic", "heads"],
        cwd=ROOT / "apps" / "api",
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
        check=False,
    )
    # The head moves with every later migration, so pin the chain, not the head: exactly one
    # head, and this revision on the way to it (2026-12-02: a literal head pin turned main red
    # when 0050 landed).
    history = subprocess.run(
        ["uv", "run", "--no-sync", "alembic", "history", "-r", f"{DOWN_REVISION}:heads"],
        cwd=ROOT / "apps" / "api",
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
        check=False,
    )
    check(
        "MIGRATION",
        f"exactly one alembic head, with {REVISION} on its chain ({heads.stdout.strip()})",
        heads.stdout.count("(head)") == 1
        and len(heads.stdout.split()) == 2
        and f"{DOWN_REVISION} -> {REVISION}" in history.stdout,
    )


# ---------------------------------------------------------------------------------------------
# S: the store
# ---------------------------------------------------------------------------------------------


def part_s_record() -> None:
    with P5.sqlite_world() as w:
        c = w.cases
        data = with_refs(
            w,
            {
                0: {"raw_output": ref(c[0]), "tool_trace": ref(c[0], "tool_trace")},
                3: {"tool_trace": ref(c[3], "tool_trace")},
            },
        )
        got = rec(w, data)
        rows = {r["case_id"]: r for r in w.raw_cases(got.run.id)}
        r0, r3, r1 = rows[c[0].hex], rows[c[3].hex], rows[c[1].hex]
        check(
            "STORE",
            "case 0 stores both references and digests",
            (
                r0["raw_output_uri"],
                r0["raw_output_sha256"],
                r0["tool_trace_uri"],
                r0["tool_trace_sha256"],
            )
            == (
                uri(c[0]),
                digest(f"{c[0]}raw_output"),
                uri(c[0], kind="tool_trace"),
                digest(f"{c[0]}tool_trace"),
            ),
        )
        check(
            "STORE",
            "case 3 stores only its tool trace",
            (r3["raw_output_uri"], r3["raw_output_sha256"], r3["tool_trace_uri"])
            == (None, None, uri(c[3], kind="tool_trace")),
        )
        check(
            "STORE",
            "a case without references stores none",
            all(r1[k] is None for k in ARTIFACT_KEYS),
        )
        raw = w.raw_run(got.run.id)
        doc = store.result_document(got.run, P5.got_cases(w, got.run.id))
        docs = {d["case_id"]: d for d in doc["cases"]}
        check(
            "STORE",
            "the result document carries present references",
            {k for k in docs[str(c[0])] if k in ARTIFACT_KEYS} == ARTIFACT_KEYS,
        )
        check(
            "STORE",
            "the result document omits absent references",
            not ARTIFACT_KEYS & set(docs[str(c[1])])
            and set(docs[str(c[3])]) & ARTIFACT_KEYS == {"tool_trace_uri", "tool_trace_sha256"},
        )
        check(
            "STORE",
            "result_sha256 covers the references",
            raw["result_sha256"] == store.canonical_sha256(doc),
        )
        check("STORE", "replaying the same run is idempotent", rec(w, data).replayed is True)
        other = with_refs(w, {0: {"raw_output": ref(c[0], sha256=digest("other"))}})
        check(
            "STORE",
            "the same bridge run with a different reference is a conflict",
            code_of(lambda: rec(w, other)) == "evaluation_run_conflict",
        )
        check(
            "STORE",
            "the audit event names no reference",
            "s3://" not in json.dumps(w.audit.events, default=str),
        )

    with P5.sqlite_world() as w:
        plain = rec(w, P5.run_input(w))
        doc = store.result_document(plain.run, P5.got_cases(w, plain.run.id))
        check(
            "STORE",
            "a run without references hashes exactly as before the case-artifact migration (no artifact key)",
            all(not ARTIFACT_KEYS & set(d) for d in doc["cases"])
            and plain.run.result_sha256
            == P5.independent_sha(
                P5.independent_document(w.raw_run(plain.run.id), w.raw_cases(plain.run.id))
            ),
        )


def part_s_refusals() -> None:
    with P5.sqlite_world() as w:
        c = w.cases
        bad = {
            "a reference under another organization": ref(c[0], uri=uri(c[0], org=ORG2)),
            "a reference to another case": ref(c[0], uri=uri(c[1])),
            "a reference to another resource type": ref(
                c[0], uri=uri(c[0]).replace("evaluation-case-artifacts", "datasets")
            ),
            "a non-s3 scheme": ref(c[0], uri=uri(c[0]).replace("s3://", "https://")),
            "a traversal in the file name": ref(
                c[0], uri=uri(c[0]).replace("0123abcd.raw_output.json", "..")
            ),
            "free text instead of a reference": ref(c[0], uri="the model said: hello"),
            "an upper-case bucket": ref(c[0], uri=uri(c[0], bucket="Bucket")),
            "an over-long reference": ref(
                c[0], uri=uri(c[0]).replace("0123abcd.raw_output.json", "a" * 128) + "x" * 400
            ),
            "a trailing newline": ref(c[0], uri=uri(c[0]) + "\n"),
            "an upper-case digest": ref(c[0], sha256=digest("x").upper()),
            "a short digest": ref(c[0], sha256="ab" * 31),
            "a non-string digest": ref(c[0], sha256=None),
            "a non-string reference": ref(c[0], uri=b"s3://x"),
            "a plain tuple instead of a reference": (uri(c[0]), digest("x")),
            "a mapping instead of a reference": {"uri": uri(c[0]), "sha256": digest("x")},
        }
        for label, value in bad.items():
            for kind in KINDS:
                data = with_refs(w, {0: {kind: value}})
                refuses(w, f"{label} ({kind})", "invalid_evaluation_run", lambda d=data: rec(w, d))
        for label, category in (("an upper-case category", "PASS"), ("a padded category", " pass")):
            data = P5.run_input(
                w,
                cases=tuple(
                    store.CaseResultInput(
                        case_id=x,
                        category=category if i == 0 else "pass",
                        raw_output=ref(x) if i == 0 else None,
                    )
                    for i, x in enumerate(c)
                ),
            )
            refuses(
                w,
                f"{label} with a reference",
                "invalid_evaluation_run",
                lambda d=data: rec(w, d),
            )
        longest = (
            "s3://"
            + "b" * 63
            + uri(c[0]).split(BUCKET, 1)[1].replace("0123abcd.raw_output.json", "f" * 128)
        )
        check(
            "STORE",
            f"the longest valid reference ({len(longest)} chars) fits the 512 column",
            len(longest) < 512 and store.ARTIFACT_URI_PATTERN.fullmatch(longest) is not None,
        )
        blocked = P5.CATEGORIES_BLOCKED  # case 5 is not_run
        for kind in KINDS:
            data = with_refs(w, {5: {kind: ref(c[5], kind)}}, blocked)
            refuses(
                w,
                f"a not_run case with a {kind}",
                "invalid_evaluation_run",
                lambda d=data: rec(w, d),
            )
        ok_blocked = with_refs(w, {4: {"raw_output": ref(c[4])}}, blocked)
        check(
            "STORE",
            "a cancelled case may carry its partial output",
            code_of(lambda: rec(w, ok_blocked)) is None,
        )
    with P5.sqlite_world() as w:
        c = w.cases
        # the same organization-2 reference is accepted for organization 2's own world only
        data = with_refs(w, {0: {"raw_output": ref(c[0])}})
        refuses(
            w,
            "org1 references recorded under org2's tenant context",
            "invalid_evaluation_run",
            lambda: rec(w, data, ctx=w.ctx2),
        )


def part_s_reads() -> None:
    with P5.sqlite_world() as w:
        c = w.cases
        data = with_refs(w, {0: {"raw_output": ref(c[0]), "tool_trace": ref(c[0], "tool_trace")}})
        run_id = rec(w, data).run.id

        def view(role: Any) -> dict[str, Any]:
            return store.get_evaluation_engine_evidence(
                w.session, w.ctx, w.project, run_id, role=role
            )

        for role in Role:
            v = view(role.value)
            allowed = role.value in {
                "evaluator",
                "ml_engineer",
                "workspace_admin",
                "organization_admin",
            }
            case0 = next(x for x in v["cases"] if x["case_id"] == str(c[0]))
            case1 = next(x for x in v["cases"] if x["case_id"] == str(c[1]))
            if allowed:
                check(
                    "VIEW",
                    f"{role.value} sees the references",
                    case0["raw_output_uri"] == uri(c[0])
                    and case0["tool_trace_sha256"] == digest(f"{c[0]}tool_trace")
                    and v["case_artifacts_restricted"] is False,
                )
                check(
                    "VIEW",
                    f"{role.value} sees null for a case without references",
                    all(case1[k] is None for k in ARTIFACT_KEYS),
                )
            else:
                check(
                    "VIEW",
                    f"{role.value} sees no reference",
                    not any(ARTIFACT_KEYS & set(x) for x in v["cases"])
                    and v["case_artifacts_restricted"] is True,
                )
            check(
                "VIEW", f"{role.value}: the Role enum member itself works the same", view(role) == v
            )
        check(
            "VIEW",
            "the reader roles are exactly the four",
            store.ARTIFACT_READ_ROLES
            == frozenset({"evaluator", "ml_engineer", "workspace_admin", "organization_admin"}),
        )
        no_role = store.get_evaluation_engine_evidence(w.session, w.ctx, w.project, run_id)
        check(
            "VIEW",
            "no role given -> no reference (fail closed)",
            no_role["case_artifacts_restricted"] is True
            and not any(ARTIFACT_KEYS & set(x) for x in no_role["cases"]),
        )
        check(
            "VIEW",
            "an unknown role -> no reference",
            view("auditor")["case_artifacts_restricted"] is True,
        )

        # tampering with a reference after the fact is caught on read
        for column, value in (
            ("raw_output_uri", uri(c[0]).replace("0123abcd", "99999999")),
            ("raw_output_sha256", digest("swapped")),
            ("tool_trace_uri", None),
        ):
            saved = w.session.execute(
                text(f"SELECT {column} FROM evaluation_case_results WHERE case_id = :c"),
                {"c": c[0].hex},
            ).scalar_one()
            w.session.execute(
                text(f"UPDATE evaluation_case_results SET {column} = :v WHERE case_id = :c"),
                {"v": value, "c": c[0].hex},
            )
            check(
                "VIEW",
                f"a changed {column} is evaluation_run_integrity_failed",
                code_of(lambda: view("evaluator")) == "evaluation_run_integrity_failed",
            )
            w.session.execute(
                text(f"UPDATE evaluation_case_results SET {column} = :v WHERE case_id = :c"),
                {"v": saved, "c": c[0].hex},
            )
        w.session.execute(
            text(
                "UPDATE evaluation_case_results SET raw_output_uri = :v, raw_output_sha256 = :d WHERE case_id = :c"
            ),
            {"v": uri(c[1]), "d": digest("added"), "c": c[1].hex},
        )
        check(
            "VIEW",
            "a reference added later is evaluation_run_integrity_failed",
            code_of(lambda: view("evaluator")) == "evaluation_run_integrity_failed",
        )
        w.session.execute(
            text(
                "UPDATE evaluation_case_results SET raw_output_uri = NULL, raw_output_sha256 = NULL WHERE case_id = :c"
            ),
            {"c": c[1].hex},
        )
        check("VIEW", "restored -> served again", code_of(lambda: view("evaluator")) is None)

        final_id = P5.insert_final_row(w)
        final_cases = w.raw_cases(final_id)
        w.session.execute(
            text(
                "UPDATE evaluation_case_results SET raw_output_uri = :v, raw_output_sha256 = :d WHERE id = :i"
            ),
            {
                "v": uri(uuid.UUID(final_cases[0]["case_id"])),
                "d": digest("final"),
                "i": final_cases[0]["id"],
            },
        )
        w.session.expire_all()
        final_run = w.session.get(store.EvaluationRun, final_id)
        rehash = store.canonical_sha256(store.result_document(final_run, P5.got_cases(w, final_id)))
        w.session.execute(
            text("UPDATE evaluation_runs SET result_sha256 = :h WHERE id = :i"),
            {"h": rehash, "i": final_id.hex},
        )
        w.session.expire_all()
        check(
            "VIEW",
            "the final row carries a reference and still verifies",
            "s3://" in json.dumps(w.raw_cases(final_id))
            and code_of(
                lambda: store.get_evaluation_engine_evidence(w.session, w.ctx, w.project, final_id)
            )
            is None,
        )
        for role in Role:
            final = store.get_evaluation_engine_evidence(
                w.session, w.ctx, w.project, final_id, role=role.value
            )
            check(
                "VIEW",
                f"a final_qualification run never serves a reference ({role.value})",
                "s3://" not in json.dumps(final) and "cases" not in final,
            )


# ---------------------------------------------------------------------------------------------
# R: the router passes the caller's role
# ---------------------------------------------------------------------------------------------


def part_r() -> None:
    with P5.served(routes) as (client, stub):
        for role in routes.READ_ROLES:
            stub.roles.clear()
            r = client.get(
                P5.PATH.format(
                    organization_id=ORG1, project_id=uuid.uuid4(), evaluation_run_id=uuid.uuid4()
                ),
                headers={"x-test-principal": f"org1:{role.value}"},
            )
            check(
                "ROUTER",
                f"{role.value}: 200 and its own role reaches the store",
                r.status_code == 200 and stub.roles == [role.value],
            )


# ---------------------------------------------------------------------------------------------
# W: the writer
# ---------------------------------------------------------------------------------------------

KEY = bytes(range(32))
ENV = {
    "SOVRA_EVALUATION_S3_ENDPOINT": "http://127.0.0.1:8333",
    "SOVRA_EVALUATION_S3_BUCKET": BUCKET,
    "SOVRA_EVALUATION_S3_ACCESS_KEY": "access-id",
    "SOVRA_EVALUATION_S3_SECRET_KEY": "secret-value",
    "SOVRA_EVALUATION_S3_SSE_C_KEY": base64.b64encode(KEY).decode(),
}


class FakeS3:
    """In-memory S3 that enforces SSE-C: an object written with a customer key is served only to
    a read presenting the same key (as the real SeaweedFS does, proven in the integration)."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str | None]] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.fail: str | None = None
        self.corrupt = False

    @staticmethod
    def _key(headers: Any) -> str | None:
        headers = dict(headers or {})
        key = headers.get("x-amz-server-side-encryption-customer-key")
        if key is None:
            return None
        md5 = base64.b64encode(
            hashlib.md5(base64.b64decode(key), usedforsecurity=False).digest()
        ).decode()
        ok = (
            headers.get("x-amz-server-side-encryption-customer-algorithm") == "AES256"
            and headers.get("x-amz-server-side-encryption-customer-key-MD5") == md5
        )
        return key if ok else "malformed"

    def put_object(
        self,
        bucket: str,
        key: str,
        body: bytes,
        *,
        sse_c_headers: Any = None,
        retention_headers: Any = None,
    ) -> dict[str, str]:
        self.calls.append(("PUT", bucket, key))
        if self.fail == "put":
            raise S3Error(500, "InternalError", "boom")
        if self.fail == "put-oserror":
            raise ConnectionRefusedError("refused")
        self.objects[(bucket, key)] = (bytes(body), self._key(sse_c_headers))
        return {"etag": "e", "version_id": "", "status": "200"}

    def get_object(
        self, bucket: str, key: str, *, version_id: Any = None, sse_c_headers: Any = None
    ) -> tuple[bytes, dict[str, str]]:
        self.calls.append(("GET", bucket, key))
        if self.fail == "get":
            raise S3Error(403, "AccessDenied", "nope")
        body, sse = self.objects[(bucket, key)]
        if sse is not None and self._key(sse_c_headers) != sse:
            raise S3Error(400, "InvalidRequest", "SSE-C key required")
        return (body + b"x" if self.corrupt else body), {}


def storage() -> writer.CaseArtifactStorage:
    return writer.CaseArtifactStorage.from_env(ENV)


def part_w_config() -> None:
    s = storage()
    check(
        "WRITER",
        "from_env reads the endpoint, bucket, credentials and key",
        (
            s.endpoint.scheme,
            s.endpoint.host,
            s.endpoint.port,
            s.endpoint.region,
            s.bucket,
            s.credentials.access_key,
            s.credentials.secret_key,
            s.sse_c_key,
        )
        == ("http", "127.0.0.1", 8333, "us-east-1", BUCKET, "access-id", "secret-value", KEY),
    )
    padded = writer.CaseArtifactStorage.from_env(
        {**{k: f"  {v}  " for k, v in ENV.items()}, "SOVRA_EVALUATION_S3_REGION": "  eu-west-1  "}
    )
    check(
        "WRITER",
        "surrounding whitespace is stripped from every value",
        (
            padded.endpoint.host,
            padded.bucket,
            padded.credentials.access_key,
            padded.credentials.secret_key,
            padded.sse_c_key,
            padded.endpoint.region,
        )
        == ("127.0.0.1", BUCKET, "access-id", "secret-value", KEY, "eu-west-1"),
    )
    check("WRITER", "the client has a 30 s timeout", s.client()._timeout == 30.0)
    check(
        "WRITER",
        "unconfigured -> None",
        writer.CaseArtifactStorage.from_env({}) is None
        and writer.CaseArtifactStorage.from_env({k: " " for k in ENV}) is None,
    )
    region = writer.CaseArtifactStorage.from_env(
        {
            **ENV,
            "SOVRA_EVALUATION_S3_REGION": "eu-west-1",
            "SOVRA_EVALUATION_S3_ENDPOINT": "https://s3.internal",
        }
    )
    check(
        "WRITER",
        "region and default https port",
        (region.endpoint.region, region.endpoint.port, region.endpoint.scheme)
        == ("eu-west-1", 443, "https"),
    )
    check(
        "WRITER",
        "default http port",
        writer.CaseArtifactStorage.from_env(
            {**ENV, "SOVRA_EVALUATION_S3_ENDPOINT": "http://s3.internal"}
        ).endpoint.port
        == 80,
    )
    bad = {
        **{f"missing {name}": {**ENV, name: ""} for name in ENV},
        "a non-http endpoint": {**ENV, "SOVRA_EVALUATION_S3_ENDPOINT": "ftp://h:1"},
        "an endpoint without a host": {**ENV, "SOVRA_EVALUATION_S3_ENDPOINT": "http://:9000"},
        "a non-base64 key": {**ENV, "SOVRA_EVALUATION_S3_SSE_C_KEY": "not base64!!"},
        "a 16-byte key": {
            **ENV,
            "SOVRA_EVALUATION_S3_SSE_C_KEY": base64.b64encode(KEY[:16]).decode(),
        },
        "a 33-byte key": {
            **ENV,
            "SOVRA_EVALUATION_S3_SSE_C_KEY": base64.b64encode(KEY + b"!").decode(),
        },
        "an invalid bucket": {**ENV, "SOVRA_EVALUATION_S3_BUCKET": "Bad_Bucket"},
        "a bucket with a slash": {**ENV, "SOVRA_EVALUATION_S3_BUCKET": "a/b-c"},
    }
    for label, env in bad.items():
        try:
            writer.CaseArtifactStorage.from_env(env)
            raised = False
        except ValueError as exc:
            raised = "secret-value" not in str(exc) and ENV[
                "SOVRA_EVALUATION_S3_SSE_C_KEY"
            ] not in str(exc)
        check("WRITER", f"{label} -> ValueError (no secret in the message)", raised)
    with contextlib.suppress(ValueError):
        writer.CaseArtifactStorage(s.endpoint, s.credentials, BUCKET, "k" * 32)
        check("WRITER", "a str key is refused", False)
    check(
        "WRITER",
        "repr shows no secret or key",
        "secret-value" not in repr(s)
        and "access-id" not in repr(s)
        and str(KEY) not in repr(s)
        and BUCKET in repr(s),
    )
    headers = s.sse_c_headers()
    check(
        "WRITER",
        "SSE-C headers: AES256, the key and its MD5",
        headers
        == {
            "x-amz-server-side-encryption-customer-algorithm": "AES256",
            "x-amz-server-side-encryption-customer-key": base64.b64encode(KEY).decode(),
            "x-amz-server-side-encryption-customer-key-MD5": base64.b64encode(
                hashlib.md5(KEY, usedforsecurity=False).digest()
            ).decode(),
        },
    )
    check(
        "WRITER",
        "the client is the certified S3 client on this endpoint",
        type(s.client()).__name__ == "S3Client" and s.client()._endpoint == s.endpoint,
    )
    os.environ.update(ENV)
    try:
        check(
            "WRITER",
            "from_env() reads the process environment by default",
            writer.CaseArtifactStorage.from_env() == s,
        )
    finally:
        for name in ENV:
            os.environ.pop(name, None)


def part_w_write() -> None:
    s, fake = storage(), FakeS3()
    project, case = uuid.uuid4(), uuid.uuid4()
    run_key = writer.artifact_run_key(project, "bridge-run-1")
    check(
        "WRITER",
        "the run key is sha256(project, bridge run)[:32]",
        run_key == hashlib.sha256(f"{project}\0bridge-run-1".encode()).hexdigest()[:32],
    )
    check(
        "WRITER",
        "another run -> another key; same run -> same key",
        writer.artifact_run_key(project, "bridge-run-2") != run_key
        and writer.artifact_run_key(project, "bridge-run-1") == run_key
        and writer.artifact_run_key(uuid.uuid4(), "bridge-run-1") != run_key,
    )
    for label, args in (
        ("a str project", ("p", "r")),
        ("an empty run", (project, "")),
        ("a non-str run", (project, 7)),
    ):
        check(
            "WRITER",
            f"run key refuses {label}",
            code_of(lambda a=args: writer.artifact_run_key(*a)) == writer.CODE_INVALID_REQUEST,
        )
    document = {"turns": [{"role": "assistant", "content": "ok ✓"}], "b": 1}
    got = writer.write_case_artifact(
        s,
        organization_id=ORG1,
        case_id=case,
        run_key=run_key,
        kind="raw_output",
        document=document,
        client=fake,
    )
    key = f"organizations/{ORG1}/evaluation-case-artifacts/{case}/{run_key}.raw_output.json"
    body = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    check("WRITER", "the reference is s3://bucket/<tenant key>", got.uri == f"s3://{BUCKET}/{key}")
    check(
        "WRITER",
        "the digest is the sha256 of the canonical UTF-8 JSON",
        got.sha256 == hashlib.sha256(body).hexdigest(),
    )
    check(
        "WRITER",
        "the stored body is that JSON, written with SSE-C",
        fake.objects[(BUCKET, key)]
        == (body, s.sse_c_headers()["x-amz-server-side-encryption-customer-key"]),
    )
    check(
        "WRITER", "write then read back", fake.calls == [("PUT", BUCKET, key), ("GET", BUCKET, key)]
    )
    check(
        "WRITER",
        "the reference passes the store's own pattern for this case",
        store.ARTIFACT_URI_PATTERN.fullmatch(got.uri).group("case") == str(case),
    )
    trace = writer.write_case_artifact(
        s,
        organization_id=ORG1,
        case_id=case,
        run_key=run_key,
        kind="tool_trace",
        document={"steps": []},
        client=fake,
    )
    check("WRITER", "tool_trace kind file name", trace.uri.endswith(f"/{run_key}.tool_trace.json"))
    check(
        "WRITER",
        "read_case_artifact returns the plaintext",
        writer.read_case_artifact(s, got, organization_id=ORG1, client=fake) == body,
    )
    check(
        "WRITER",
        "a read without the customer key is refused by storage",
        code_of(lambda: fake.get_object(BUCKET, key)) is not None,
    )

    fake.calls.clear()
    refused = {
        "another organization's reference": (
            store.ArtifactReference(got.uri.replace(str(ORG1), str(ORG2)), got.sha256),
            ORG1,
        ),
        "a reference read as another organization": (got, ORG2),
        "another bucket": (
            store.ArtifactReference(got.uri.replace(BUCKET, "other-bucket"), got.sha256),
            ORG1,
        ),
        "a malformed reference": (store.ArtifactReference("s3://x/y", got.sha256), ORG1),
        "a non-str reference": (store.ArtifactReference(None, got.sha256), ORG1),
        "not a reference": ((got.uri, got.sha256), ORG1),
    }
    for label, (reference, org) in refused.items():
        check(
            "WRITER",
            f"read refuses {label} before any storage call",
            code_of(
                lambda r=reference, o=org: writer.read_case_artifact(
                    s, r, organization_id=o, client=fake
                )
            )
            == writer.CODE_INVALID_REQUEST
            and fake.calls == [],
        )
    check(
        "WRITER",
        "a digest mismatch is verify_failed",
        code_of(
            lambda: writer.read_case_artifact(
                s, store.ArtifactReference(got.uri, digest("x")), organization_id=ORG1, client=fake
            )
        )
        == writer.CODE_VERIFY_FAILED,
    )
    check(
        "WRITER",
        "a non-str digest is verify_failed",
        code_of(
            lambda: writer.read_case_artifact(
                s, store.ArtifactReference(got.uri, None), organization_id=ORG1, client=fake
            )
        )
        == writer.CODE_VERIFY_FAILED,
    )

    def write(**over: Any) -> Any:
        values = {
            "organization_id": ORG1,
            "case_id": case,
            "run_key": run_key,
            "kind": "raw_output",
            "document": {"a": 1},
            "client": fake,
        }
        values.update(over)
        return lambda: writer.write_case_artifact(s, **values)

    for label, over, code in (
        ("an unknown kind", {"kind": "raw"}, writer.CODE_INVALID_REQUEST),
        ("an upper-case kind", {"kind": "RAW_OUTPUT"}, writer.CODE_INVALID_REQUEST),
        ("a padded kind", {"kind": " raw_output"}, writer.CODE_INVALID_REQUEST),
        ("a list document", {"document": [1]}, writer.CODE_INVALID_REQUEST),
        ("a non-JSON value", {"document": {"a": object()}}, writer.CODE_INVALID_REQUEST),
        ("NaN", {"document": {"a": float("nan")}}, writer.CODE_INVALID_REQUEST),
        ("a str organization", {"organization_id": str(ORG1)}, writer.CODE_INVALID_REQUEST),
        ("a str case", {"case_id": str(case)}, writer.CODE_INVALID_REQUEST),
        ("an unsafe run key", {"run_key": "../x"}, writer.CODE_INVALID_REQUEST),
        (
            "an oversized document",
            {"document": {"a": "x" * writer.MAX_ARTIFACT_BYTES}},
            writer.CODE_TOO_LARGE,
        ),
    ):
        fake.calls.clear()
        check(
            "WRITER",
            f"write refuses {label} before any storage call",
            code_of(write(**over)) == code and fake.calls == [],
        )
    check(
        "WRITER",
        "a document of exactly the size bound is written",
        code_of(write(document={"a": "x" * (writer.MAX_ARTIFACT_BYTES - 8)})) is None,
    )
    check(
        "WRITER",
        "a non-storage settings object is refused",
        code_of(
            lambda: writer.write_case_artifact(
                SimpleNamespace(),
                organization_id=ORG1,
                case_id=case,
                run_key=run_key,
                kind="raw_output",
                document={},
                client=fake,
            )
        )
        == writer.CODE_INVALID_REQUEST,
    )
    for fail, label in (
        ("put", "an S3 error on write"),
        ("put-oserror", "a connection error on write"),
        ("get", "an S3 error on read-back"),
    ):
        fake.fail = fail
        err = code_of(write())
        check(
            "WRITER",
            f"{label} -> storage_unavailable, never a reference",
            err == writer.CODE_STORAGE_UNAVAILABLE,
        )
    fake.fail, fake.corrupt = None, True
    check(
        "WRITER",
        "read-back bytes that differ -> verify_failed",
        code_of(write()) == writer.CODE_VERIFY_FAILED,
    )
    try:
        writer.write_case_artifact(
            s,
            organization_id=ORG1,
            case_id=case,
            run_key=run_key,
            kind="raw_output",
            document={"secret": "PROMPT-TEXT"},
            client=fake,
        )
    except writer.CaseArtifactError as exc:
        check(
            "WRITER",
            "errors are content-free",
            str(exc) == writer.CODE_VERIFY_FAILED and "PROMPT-TEXT" not in repr(exc),
        )
    fake.corrupt = False
    default = writer.CaseArtifactStorage.from_env(ENV)
    calls: list[str] = []

    class Spy(FakeS3):
        def put_object(self, *a: Any, **k: Any) -> Any:
            calls.append("put")
            return super().put_object(*a, **k)

    spy = Spy()
    original = writer.CaseArtifactStorage.client
    writer.CaseArtifactStorage.client = lambda self: spy
    try:
        r = writer.write_case_artifact(
            default,
            organization_id=ORG1,
            case_id=case,
            run_key=run_key,
            kind="raw_output",
            document={"a": 2},
        )
        check(
            "WRITER",
            "without an explicit client the storage's own client is used",
            calls == ["put"]
            and writer.read_case_artifact(default, r, organization_id=ORG1) == b'{"a":2}',
        )
    finally:
        writer.CaseArtifactStorage.client = original


def part_p5_regression() -> None:
    """Law 15: this slice changes `record_evaluation_run` (references, bucket pin), so the
    certified FTF-R004-P5 store proofs are re-run here, as part of this file, against the changed
    store: CI's mutation gate re-runs only the task tests a PR changes, and these are the proofs
    that pin the store's authorization, accounting, scoring and race handling."""
    before = len(P5.FAILURES)
    for part in (
        P5.part_s_constants,
        P5.part_s_record,
        P5.part_s_refusals,
        P5.part_s_race,
        P5.part_s_reads,
        P5.part_s_hash_properties,
    ):
        part()
    new = P5.FAILURES[before:]
    check(
        "P5", f"the certified R004-P5 store proofs pass on the changed store: {new[:5]}", new == []
    )


def main() -> None:
    part_m()
    part_m_sql()
    part_s_record()
    part_s_refusals()
    part_s_reads()
    part_r()
    part_w_config()
    part_w_write()
    part_p5_regression()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} case artifacts: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
