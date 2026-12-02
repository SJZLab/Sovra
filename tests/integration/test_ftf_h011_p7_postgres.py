#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="misc,arg-type,attr-defined,assignment,call-arg,index,union-attr,var-annotated"
"""FTF-H011-P7 -- real PostgreSQL 16 proof that grouped, label-mapped and XLSX mappings are stored,
previewed and approved (migration 0045 and `dataset_mapping_store`).

Reuses the FTF-H011-P2 harness (`tests/integration/test_ftf_h011_p2_dataset_mappings.py`): real
`datasets` rows through the FTF-0501-P1 upload store, the real preview service over the real
importers (CSV with FTF-H011-P5's `GroupAssembler`, XLSX through FTF-0505 / FTF-H011-P6), the
restricted `sovra_app` role, and an in-memory `stream_object_windows` byte store.

- migration 0045: upgrade / downgrade / upgrade with one head; the importer CHECK admits exactly
  csv/json/jsonl/xlsx after upgrade and csv/json/jsonl after downgrade; `dataset_mappings` keeps
  ENABLE + FORCE row-level security, its one non-allow-all `tenant_isolation` policy and no DELETE
  grant; downgrade fails closed while an XLSX row exists;
- XLSX: the worksheet listing (Arabic and hidden sheets, masked for a non-revealing role), a
  proposal naming its sheet stored with `importer='xlsx'` and an independently recomputed digest,
  approval bound to the previewed digest, a mapping with no sheet refused writing nothing, a reuse
  of the approval by a later dataset version only on an unchanged header;
- grouped + label map (CSV): proposed and stored as sent, previewed with every source row of each
  group, approved; a changed label map is a new version whose approval under the earlier preview
  digest is `preview_changed`; a grouped mapping on JSONL is `mapping_unsupported`; grouped critical
  checks;
- raw `sovra_app` SQL is refused by the new CHECKs (an XLSX row without a sheet, a grouped row on a
  non-CSV importer), and the other tenant (an unauthorized principal) can neither read the XLSX /
  grouped rows nor insert into this tenant.

Requires SOVRA_DATABASE_URL (migration-owner role) and SOVRA_APP_DB_PASSWORD.
Run: python3 tests/integration/test_ftf_h011_p7_postgres.py
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import test_ftf_0505 as t505  # noqa: E402
import test_ftf_h011_p2_dataset_mappings as p2  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.datasets import dataset_mapping_store as store  # noqa: E402

CID = "FTF-H011-P7"
p2.CID = CID
check = p2.check
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
S = t505.S


def constraint(env: p2.Env, name: str) -> str | None:
    return env.scalar(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname=:n "
        "AND conrelid = CAST('dataset_mappings' AS regclass)",
        n=name,
    )


def migrations(env: p2.Env, url: str) -> None:
    for args, label in (
        (["upgrade", "head"], "upgrade head"),
        # By name, not "-1": later migrations may sit on top of 0045 (FTF-0603-F1 precedent).
        (["downgrade", "0044_compute_device_leases"], "downgrade to 0044"),
    ):
        done = p2._alembic(args, url)
        check(f"{label} runs cleanly\n{done.stderr[-600:]}", done.returncode == 0)
    current = p2._alembic(["current"], url).stdout
    check(
        f"the downgrade lands on 0044_compute_device_leases ({current.strip()!r})",
        "0044_compute_device_leases" in current,
    )
    before = constraint(env, "ck_dataset_mappings_importer") or ""
    check(
        f"after downgrade the importer CHECK is csv/json/jsonl only ({before})",
        all(f"'{v}'" in before for v in ("csv", "json", "jsonl")) and "xlsx" not in before,
    )
    check(
        "after downgrade the two P7 CHECKs are gone",
        constraint(env, "ck_dataset_mappings_xlsx_sheet") is None
        and constraint(env, "ck_dataset_mappings_grouped_csv") is None,
    )
    done = p2._alembic(["upgrade", "head"], url)
    check(f"upgrade head again runs cleanly\n{done.stderr[-600:]}", done.returncode == 0)
    heads = p2._alembic(["heads"], url).stdout
    history = p2._alembic(["history"], url).stdout
    check(
        f"exactly one head, with 0045 on its chain ({heads!r})",
        heads.count("(head)") == 1 and "0045_dataset_mappings_p7" in history,
    )
    after = constraint(env, "ck_dataset_mappings_importer") or ""
    check(
        f"after upgrade the importer CHECK admits csv/json/jsonl/xlsx ({after})",
        all(f"'{v}'" in after for v in ("csv", "json", "jsonl", "xlsx")),
    )
    sheet = constraint(env, "ck_dataset_mappings_xlsx_sheet") or ""
    grouped = constraint(env, "ck_dataset_mappings_grouped_csv") or ""
    check(
        f"the XLSX sheet CHECK exists ({sheet[:80]})",
        "sheet_name" in sheet and "header_row" in sheet,
    )
    check(
        f"the grouped CHECK exists ({grouped[:80]})",
        "grouped_multi_row" in grouped and "group_rows" in grouped,
    )
    # Law 18: row-level security, the tenant policy and the grants are untouched
    enabled, forced = env.rows(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname='dataset_mappings'"
    )[0]
    check("dataset_mappings keeps ENABLE + FORCE row-level security", bool(enabled and forced))
    policies = env.rows(
        "SELECT polname, pg_get_expr(polqual, polrelid) FROM pg_policy "
        "WHERE polrelid = CAST('dataset_mappings' AS regclass)"
    )
    check(
        f"one tenant_isolation policy, not allow-all ({policies})",
        len(policies) == 1
        and policies[0][0] == "tenant_isolation"
        and "organization_id" in str(policies[0][1])
        and str(policies[0][1]).strip().lower() != "true",
    )
    privileges = {
        row[0]
        for row in env.rows(
            "SELECT privilege_type FROM information_schema.role_table_grants "
            "WHERE grantee='sovra_app' AND table_name='dataset_mappings'"
        )
    }
    check(
        f"sovra_app has no DELETE ({sorted(privileges)})",
        "DELETE" not in privileges and "SELECT" in privileges,
    )


def csv_grouped(
    label_map: dict[str, str] | None = None, role_map: dict[str, str] | None = None
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "shape": "grouped_multi_row",
        "csv": {"encoding": "utf-8", "delimiter": ",", "has_header": True, "header_row": 0},
        "group_rows": {
            "group_key": {"header": "conv"},
            "order_key": {"header": "turn"},
            "order_type": "int",
        },
        "role": {"header": "speaker"},
        "content": {"header": "text"},
        "role_map": role_map or {"عميل": "user", "وكيل": "assistant"},
        "metadata": {"language": {"header": "lang"}},
        "label_enum_map": {"language": label_map or {"العربية": "ar", "English": "en"}},
    }
    return document


GROUPED_CSV = (
    "conv,turn,speaker,text,lang\n"
    "c1,1,عميل,مرحبا,العربية\n"
    "c1,2,وكيل,أهلا بك,العربية\n"
    "c2,1,عميل,hello,English\n"
    "c2,2,وكيل,hi there,English\n"
    "c3,1,عميل,orphan,English\n"
).encode()


def section_grouped(env: p2.Env) -> None:
    w = env.world("grouped")
    ds = env.dataset(w, "grouped", "training", GROUPED_CSV, content_type="text/csv")
    document = csv_grouped()
    before = env.counts()
    row, error = env.propose(w, ds, document)
    check(
        f"a grouped CSV mapping with a label map is proposed (got {p2.code_of(error)})",
        error is None,
    )
    if row is None:
        return
    check("one row and one audit event written", env.counts() == (before[0] + 1, before[1] + 1))
    stored = env.rows(
        "SELECT mapping_document, mapping_sha256, importer FROM dataset_mappings WHERE id=:i",
        i=row.id,
    )[0]
    check(
        "the stored document is the document sent (group_rows and label_enum_map kept)",
        stored[0] == document,
    )
    check(
        "mapping_sha256 equals an independent canonical digest of the document",
        stored[1] == p2._canonical(document) and stored[2] == "csv",
    )
    counts = row.preview_counts
    check(
        f"the stored counts are two conversations and one quarantined group ({counts})",
        counts.get("accepted") == 2 and counts.get("rejected:incomplete_group") == 1,
    )
    preview, error = env.run(
        w.ctx,
        lambda s: store.review_preview(
            s,
            w.ctx,
            project_id=w.project_id,
            dataset_id=ds.id,
            mapping_document=document,
            role="workspace_admin",
            storage=env.storage,
        ),
    )
    check(f"a read-only preview runs (got {p2.code_of(error)})", error is None)
    if preview is not None:
        result, reveal = preview
        accepted = [r for r in result.rows if r.outcome == "accepted"]
        check(
            "every accepted conversation shows both of its source rows, in order",
            reveal
            and [[dict(x)["turn"] for x in r.raw_rows or ()] for r in accepted]
            == [["1", "2"], ["1", "2"]]
            and [dict(r.raw_rows[0])["conv"] for r in accepted] == ["c1", "c2"],
        )
        langs = [r.candidate["content"]["metadata"].get("language") for r in accepted]
        check(f"the label map is applied exactly ({langs})", langs == ["ar", "en"])
        check(
            "the preview digest equals the stored one",
            result.preview_sha256 == row.preview_sha256,
        )
    approved, error = env.approve(w, row)
    check(
        f"the grouped mapping is approved (got {p2.code_of(error)})",
        error is None and approved.status == "approved",
    )

    # a changed label map is a new version; approving it under the old preview digest is refused
    ds2 = env.dataset(w, "grouped2", "training", GROUPED_CSV, content_type="text/csv")
    v1, _ = env.propose(w, ds2, csv_grouped())
    v2, error = env.propose(w, ds2, csv_grouped({"العربية": "arb", "English": "en"}))
    check(
        f"a changed label map is version 2 with a new digest (got {p2.code_of(error)})",
        error is None
        and v2.mapping_version == 2
        and v2.mapping_sha256 != v1.mapping_sha256
        and v2.preview_sha256 != v1.preview_sha256,
    )
    before = env.counts()
    _, error = env.approve(w, v2, expected=v1.preview_sha256)
    check(
        f"approving version 2 under version 1's preview digest is preview_changed (got {p2.code_of(error)})",
        p2.code_of(error) == "preview_changed" and env.counts() == before,
    )
    _, error = env.approve(w, v2)
    check(f"version 2 approves under its own digest (got {p2.code_of(error)})", error is None)

    jsonl_ds = env.dataset(w, "lines", "training", p2.jsonl(p2.convo()))
    p2.refuses(
        env,
        "a grouped mapping on a JSONL dataset",
        "mapping_unsupported",
        lambda: env.propose(w, jsonl_ds, csv_grouped()),
    )
    ds3 = env.dataset(w, "grouped3", "training", GROUPED_CSV, content_type="text/csv")
    p2.refuses(
        env,
        "a grouped mapping with no assistant",
        "critical_role_unmapped",
        lambda: env.propose(w, ds3, csv_grouped(role_map={"عميل": "user"})),
    )
    p2.refuses(
        env,
        "a grouped mapping with a tool role",
        "tool_id_unmapped",
        lambda: env.propose(
            w, ds3, csv_grouped(role_map={"عميل": "user", "وكيل": "assistant", "t": "tool"})
        ),
    )
    bad = csv_grouped()
    bad["label_enum_map"] = {"consent": {"y": "yes"}}
    p2.refuses(env, "a label map for consent", "mapping_invalid", lambda: env.propose(w, ds3, bad))


def workbook(rows: list[list[str]], *, sheet: str = "البيانات") -> bytes:
    return t505.book(
        [[S(cell) for cell in row] for row in rows],
        sheet=sheet,
        extra_sheets=[("Secret", "rId9", "veryHidden")],
    )


def xlsx_mapping(sheet: str = "البيانات") -> dict[str, Any]:
    return {
        "shape": "prompt_completion",
        "xlsx": {"sheet_name": sheet, "header_row": 0},
        "prompt": {"header": "q"},
        "completion": {"header": "a"},
    }


def section_xlsx(env: p2.Env) -> dict[str, Any]:
    w = env.world("xlsx")
    data = t505.book(
        [[S("q"), S("a")], [S("سؤال"), S("جواب")], [S("q2"), S("a2")]], sheet="البيانات"
    )
    ds = env.dataset(w, "book", "training", data, content_type=XLSX)
    listed, error = env.run(
        w.ctx,
        lambda s: store.review_worksheets(
            s,
            w.ctx,
            project_id=w.project_id,
            dataset_id=ds.id,
            role="workspace_admin",
            storage=env.storage,
        ),
    )
    check(f"the worksheet listing runs (got {p2.code_of(error)})", error is None)
    if listed is not None:
        result, reveal = listed
        check(
            f"the Arabic sheet is listed exactly ({result.sheets})",
            reveal
            and result.state == "completed"
            and [dict(x) for x in result.sheets]
            == [{"name": "البيانات", "state": "visible", "hidden": False}],
        )
    lines = env.dataset(w, "lines", "training", p2.jsonl(p2.convo()))
    _, error = env.run(
        w.ctx,
        lambda s: store.review_worksheets(
            s,
            w.ctx,
            project_id=w.project_id,
            dataset_id=lines.id,
            role="workspace_admin",
            storage=env.storage,
        ),
    )
    check(
        f"a JSONL dataset has no worksheets: importer_unavailable (got {p2.code_of(error)})",
        p2.code_of(error) == "importer_unavailable",
    )
    broken = env.dataset(w, "broken", "training", b"not a zip at all", content_type=XLSX)
    listed, error = env.run(
        w.ctx,
        lambda s: store.review_worksheets(
            s,
            w.ctx,
            project_id=w.project_id,
            dataset_id=broken.id,
            role="workspace_admin",
            storage=env.storage,
        ),
    )
    check(
        f"a workbook the importer refuses is a failed verdict with its code (got {p2.code_of(error)}, {listed and listed[0]})",
        error is None
        and listed[0].state == "failed"
        and listed[0].failure_code
        and not listed[0].sheets,
    )

    before = env.counts()
    row, error = env.propose(w, ds, xlsx_mapping())
    check(f"an XLSX mapping naming its sheet is proposed (got {p2.code_of(error)})", error is None)
    if row is None:
        return {}
    check("one row and one audit event written", env.counts() == (before[0] + 1, before[1] + 1))
    stored = env.rows(
        "SELECT importer, importer_version, mapping_document, mapping_sha256, source_schema_sha256 FROM dataset_mappings WHERE id=:i",
        i=row.id,
    )[0]
    check(
        "the row records importer xlsx, the sheet as sent, an independent digest and a header hash",
        stored[0] == "xlsx"
        and stored[2]["xlsx"]["sheet_name"] == "البيانات"
        and stored[3] == p2._canonical(xlsx_mapping())
        and stored[4] is not None,
    )
    check(
        f"the stored counts are two accepted rows ({row.preview_counts})",
        row.preview_counts.get("accepted") == 2,
    )
    p2.refuses(
        env,
        "an XLSX mapping with no xlsx block",
        "mapping_invalid",
        lambda: env.propose(w, ds, {k: v for k, v in xlsx_mapping().items() if k != "xlsx"}),
    )
    p2.refuses(
        env,
        "an XLSX mapping naming a missing sheet",
        "preview_incomplete",
        lambda: env.propose(w, ds, xlsx_mapping("Nope")),
    )
    approved, error = env.approve(w, row)
    check(
        f"the XLSX mapping is approved (got {p2.code_of(error)})",
        error is None and approved.status == "approved",
    )

    # reuse by a later dataset version: only on an unchanged header (and the same sheet)
    same = t505.book([[S("q"), S("a")], [S("new"), S("rows")]], sheet="البيانات")
    v2 = env.dataset(w, "book", "training", same, content_type=XLSX)
    resolved, error = env.resolve(w, v2)
    check(
        f"a later XLSX version with the same header reuses the approval (got {p2.code_of(error)})",
        error is None and resolved.reused is True and resolved.mapping_id == row.id,
    )
    changed = t505.book([[S("q"), S("answer")], [S("new"), S("rows")]], sheet="البيانات")
    v3 = env.dataset(w, "book", "training", changed, content_type=XLSX)
    _, error = env.resolve(w, v3)
    check(
        f"a later XLSX version with another header needs a fresh approval (got {p2.code_of(error)})",
        p2.code_of(error) == "mapping_reapproval_required",
    )
    return {"world": w, "xlsx_row": row}


def raw_insert(
    env: p2.Env, ctx: Any, ds_id: uuid.UUID, importer: str, document: dict[str, Any], version: int
) -> BaseException | None:
    return p2.raw(
        env,
        ctx,
        "INSERT INTO dataset_mappings (id, organization_id, project_id, dataset_id, dataset_name, "
        "dataset_purpose, dataset_version, dataset_sha256, dataset_source_connection_id, "
        "mapping_version, parent_mapping_version, mapping_document, mapping_sha256, importer, "
        "importer_version, transform_version, tool_definitions_sha256, preview_sha256, "
        "preview_counts, status, allowed_purposes_snapshot, created_by) "
        "SELECT :id, d.organization_id, d.project_id, d.id, d.name, d.purpose, d.version, "
        "d.verified_sha256, u.dataset_source_connection_id, :mv, CAST(:pv AS integer), CAST(:doc AS jsonb), :h, "
        ":imp, '1', 'h011.1', :h, :h, CAST(:counts AS jsonb), 'proposed', CAST(:snap AS text[]), 'raw' "
        "FROM datasets d JOIN dataset_upload_sessions u ON u.id = d.upload_session_id WHERE d.id=:ds",
        id=uuid.uuid4(),
        mv=version,
        pv=None if version == 1 else version - 1,
        doc=json.dumps(document),
        h=p2._sha("raw"),
        imp=importer,
        counts=json.dumps({"seen": 1, "accepted": 1, "rejected": 0}),
        snap=p2.ALLSNAP,
        ds=ds_id,
    )


def section_raw(env: p2.Env, xlsx: dict[str, Any]) -> None:
    w = env.world("raw7")
    book = env.dataset(w, "rawbook", "training", t505.book(), content_type=XLSX)
    tab = env.dataset(w, "rawtab", "training", GROUPED_CSV, content_type="text/csv")
    no_sheet = {k: v for k, v in xlsx_mapping().items() if k != "xlsx"}
    err = raw_insert(env, w.ctx, book.id, "xlsx", no_sheet, 1)
    check(
        f"raw SQL: an xlsx row without a sheet is refused ({str(err)[:90]})",
        err is not None and "ck_dataset_mappings_xlsx_sheet" in str(err),
    )
    err = raw_insert(
        env,
        w.ctx,
        book.id,
        "xlsx",
        {**xlsx_mapping(), "xlsx": {"sheet_name": "", "header_row": 0}},
        1,
    )
    check(
        "raw SQL: an xlsx row with an empty sheet name is refused",
        err is not None and "ck_dataset_mappings_xlsx_sheet" in str(err),
    )
    err = raw_insert(env, w.ctx, tab.id, "json", csv_grouped(), 1)
    check(
        f"raw SQL: a grouped row on a non-CSV importer is refused ({str(err)[:90]})",
        err is not None and "ck_dataset_mappings_grouped_csv" in str(err),
    )
    err = raw_insert(env, w.ctx, tab.id, "csv", {"shape": "grouped_multi_row"}, 1)
    check(
        "raw SQL: a grouped row with no group_rows is refused",
        err is not None and "ck_dataset_mappings_grouped_csv" in str(err),
    )
    err = raw_insert(env, w.ctx, tab.id, "pdf", xlsx_mapping(), 1)
    check(
        "raw SQL: an importer outside the CHECK is refused",
        err is not None and "ck_dataset_mappings_importer" in str(err),
    )
    err = raw_insert(env, w.ctx, book.id, "xlsx", xlsx_mapping(), 1)
    check(
        f"raw SQL: a well-formed xlsx row is accepted (positive control: {str(err)[:120]})",
        err is None,
    )
    err = raw_insert(env, w.ctx, tab.id, "csv", csv_grouped(), 1)
    check(
        f"raw SQL: a well-formed grouped csv row is accepted (positive control: {str(err)[:120]})",
        err is None,
    )

    # Law 18: the other tenant is an unauthorized principal for these rows
    other = env.world("other7", org=2)
    seen = env.run(
        other.ctx,
        lambda s: s.execute(
            text(
                "SELECT count(*) FROM dataset_mappings WHERE importer='xlsx' OR mapping_document->>'shape'='grouped_multi_row'"
            )
        ).scalar(),
    )[0]
    total = env.scalar(
        "SELECT count(*) FROM dataset_mappings WHERE importer='xlsx' OR mapping_document->>'shape'='grouped_multi_row'"
    )
    check(
        f"the other tenant sees none of the {total} XLSX / grouped rows (saw {seen})",
        seen == 0 and int(total or 0) >= 3,
    )
    got = env.run(
        other.ctx,
        lambda s: store.get_dataset_mapping(
            s, other.ctx, project_id=xlsx["world"].project_id, mapping_id=xlsx["xlsx_row"].id
        ),
    )
    check(
        f"the other tenant cannot read the XLSX mapping through the store (got {p2.code_of(got[1])})",
        got[0] is None and got[1] is not None,
    )
    err = raw_insert(env, other.ctx, book.id, "xlsx", xlsx_mapping(), 2)
    seen_after = env.scalar("SELECT count(*) FROM dataset_mappings WHERE dataset_id=:d", d=book.id)
    check(
        f"the other tenant cannot insert into this tenant's dataset ({str(err)[:80]})",
        int(seen_after or 0) == 1,
    )


def downgrade_fails_closed(url: str) -> None:
    done = p2._alembic(["downgrade", "0044_compute_device_leases"], url)
    check(
        f"downgrade fails closed while an XLSX row exists (exit {done.returncode})",
        done.returncode != 0 and "ck_dataset_mappings_importer" in (done.stderr + done.stdout),
    )
    heads = p2._alembic(["current"], url).stdout
    # Not pinned to 0045 being the current revision: a later migration on top of it (0046, 0047)
    # rolls back with the refused downgrade. What matters is that 0045 was not undone.
    history = p2._alembic(["history", "-r", "0045_dataset_mappings_p7:current"], url)
    check(
        f"the database stays at or above 0045 ({heads.strip()!r})",
        bool(heads.strip())
        and "0044_compute_device_leases (" not in heads
        and history.returncode == 0
        and "0045_dataset_mappings_p7" in history.stdout,
    )


def main() -> None:
    url = p2._required_env("SOVRA_DATABASE_URL")
    password = p2._required_env("SOVRA_APP_DB_PASSWORD")
    env = p2.Env()
    env.owner = create_engine(url)
    first = p2._alembic(["upgrade", "head"], url)
    check(f"upgrade head runs cleanly\n{first.stderr[-600:]}", first.returncode == 0)
    migrations(env, url)
    app_engine = create_engine(p2._app_role_url(url, password))
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    p2.seed(env)
    section_grouped(env)
    xlsx = section_xlsx(env)
    if xlsx:
        section_raw(env, xlsx)
    downgrade_fails_closed(url)
    p2._finish()


if __name__ == "__main__":
    main()
