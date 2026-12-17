"""FTF-R008-P3c -- the Factory's two restricted non-API database roles and every grant they hold.

`sovra_worker` runs every worker process (the training and evaluation commands and the orphan
sweeper's `device-lease sweep`); `sovra_upload_sweeper` runs only the upload sweeper. The API
keeps `sovra_app`. Migration 0069 creates both roles and grants exactly `ROLE_GRANTS`; nothing
else may grant either role anything (Law 18: default deny).

Two pure checks, importable without a database (scripts/data_exposure_check.py may lift them):

* `grant_findings(rows)` judges grant rows (role, object, privilege, column-or-None) -- read from
  the live catalog or from migration text -- against `ROLE_GRANTS`, both ways: a grant nobody
  declared, and a declared grant that is missing.
* `migration_grant_findings(sources)` reads every migration's text. Each statement naming a
  restricted role must be one this module can parse (a literal GRANT/REVOKE, or the role's own
  CREATE/ALTER/DROP ROLE in the owning migration); anything else -- an f-string, a DO block, a
  grant in a later migration -- is a finding, so it fails closed.

Why each grant exists is written next to it; the trace is in the P3c PR.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Mapping

WORKER_ROLE = "sovra_worker"
UPLOAD_SWEEPER_ROLE = "sovra_upload_sweeper"
RESTRICTED_ROLES = (WORKER_ROLE, UPLOAD_SWEEPER_ROLE)
# The one migration allowed to create, alter, grant to or drop the restricted roles.
OWNING_MIGRATION = "0069_worker_roles.py"

# (object, privilege, column or None). Sequences are written "sequence:<name>".
Grant = tuple[str, str, str | None]
GrantRow = tuple[str, str, str, str | None]

_LEASE_INSERT_COLUMNS = (
    # Every lease column but fencing_epoch, which the BEFORE INSERT trigger draws from the
    # sequence (0058), exactly the columns sovra_app may insert.
    "acquired_at",
    "created_by",
    "device_index",
    "device_memory_total_bytes",
    "device_name",
    "device_uuid",
    "first_beat_seconds",
    "holder_ref",
    "id",
    "min_vram_bytes",
    "organization_id",
    "provider",
    "released_at",
    "resource_id",
    "scope_digest",
    "state",
)
_HEARTBEAT_UPDATE_COLUMNS = (
    "beat_sha256",
    "expires_at",
    "expiry_seconds",
    "interval_seconds",
    "last_state",
    "reap_request_id",
    "reaped_at",
    "received_at",
    "sent_at",
    "seq",
    "valid_until",
)
_RECONCILIATION_UPDATE_COLUMNS = (
    "attempts",
    "generation",
    "last_code",
    "pending_charges_open",
    "request_id",
    "state",
)

# Tables the workers only read.
_WORKER_READ_ONLY = (
    "budget_policies",
    "cost_profiles",
    "dataset_issue_resolutions",
    "dataset_mappings",
    "dataset_quality_issues",
    "dataset_quality_reports",
    "dataset_source_connections",
    "dataset_split_assignments",
    "dataset_split_manifest_roles",
    "dataset_split_manifest_sources",
    "dataset_split_manifests",
    "dataset_upload_sessions",  # training-job prepare opens an uploaded source by its session
    "datasets",
    "evaluation_cases",
    "evaluation_suite_sample_plans",
    "evaluation_suites",
    "litellm_connections",  # run-development-suite resolves its gateway route
    "model_catalog_entries",
    "model_import_jobs",
    "projects",
    "tool_definitions",
    "training_experiments",
)
# Tables the workers read and append to (no UPDATE, no DELETE).
_WORKER_APPEND = (
    "audit_events",  # INSERT ... RETURNING id needs SELECT too
    "auto_model_facts",
    "auto_token_statistics",
    "compute_cost_bindings",
    "compute_cost_ledger",
    "compute_lease_trainers",
    "evaluation_case_results",
    "evaluation_runs",
    "model_versions",
    "training_preflight_calibrations",
    "training_run_metrics",
    "worker_hardware_profiles",
)


def _worker_grants() -> frozenset[Grant]:
    # The lease table's BEFORE INSERT trigger draws fencing_epoch with nextval() on this sequence,
    # as the inserting role (no SECURITY DEFINER), so an inserter needs USAGE on it (0044, 0058).
    grants: set[Grant] = {("sequence:compute_device_lease_epoch_seq", "USAGE", None)}
    grants |= {(t, "SELECT", None) for t in _WORKER_READ_ONLY}
    for table in _WORKER_APPEND:
        grants |= {(table, "SELECT", None), (table, "INSERT", None)}
    grants |= {("compute_device_leases", "SELECT", None)}
    grants |= {("compute_device_leases", "INSERT", c) for c in _LEASE_INSERT_COLUMNS}
    grants |= {("compute_device_leases", "UPDATE", c) for c in ("released_at", "state")}
    grants |= {("compute_lease_heartbeats", p, None) for p in ("SELECT", "INSERT")}
    grants |= {("compute_lease_heartbeats", "UPDATE", c) for c in _HEARTBEAT_UPDATE_COLUMNS}
    grants |= {("compute_reconciliation_records", p, None) for p in ("SELECT", "INSERT")}
    grants |= {
        ("compute_reconciliation_records", "UPDATE", c) for c in _RECONCILIATION_UPDATE_COLUMNS
    }
    grants |= {("trainable_artifacts", p, None) for p in ("SELECT", "INSERT")}
    # `SELECT ... FOR SHARE` (adapter registration locks its base artifact) needs UPDATE on at
    # least one column; the timestamp is the one whose change carries no meaning.
    grants.add(("trainable_artifacts", "UPDATE", "updated_at"))
    return frozenset(grants)


ROLE_GRANTS: Mapping[str, frozenset[Grant]] = {
    WORKER_ROLE: _worker_grants(),
    # Only what dates an upload: its id, its tenant (the row-level policy's column) and expiry.
    UPLOAD_SWEEPER_ROLE: frozenset(
        {
            ("dataset_upload_sessions", "SELECT", "id"),
            ("dataset_upload_sessions", "SELECT", "organization_id"),
            ("dataset_upload_sessions", "SELECT", "expires_at"),
            ("dataset_source_ingestions", "SELECT", "organization_id"),
            ("dataset_source_ingestions", "SELECT", "extract_session_id"),
            ("dataset_source_ingestions", "SELECT", "expires_at"),
        }
    ),
}
# Grants on the schema itself (USAGE) are not table grants; both roles hold USAGE on public only.
SCHEMA_USAGE = "public"


def grant_findings(
    rows: Iterable[GrantRow], declared: Mapping[str, frozenset[Grant]] = ROLE_GRANTS
) -> list[str]:
    """Every difference between the grant rows and the declaration, for the restricted roles
    only. A table-level row (column None) and a column-level row are distinct: a table-level
    grant where only columns are declared is undeclared."""
    actual: dict[str, set[Grant]] = {role: set() for role in declared}
    found: list[str] = []
    for role, obj, privilege, column in rows:
        if role not in declared:
            continue
        actual[role].add((obj, privilege.upper(), column))
    for role in sorted(declared):
        for obj, privilege, column in sorted(actual[role] - declared[role], key=_sort_key):
            on = f"{obj}({column})" if column else obj
            found.append(f"{role} holds an undeclared {privilege} on {on}")
        for obj, privilege, column in sorted(declared[role] - actual[role], key=_sort_key):
            on = f"{obj}({column})" if column else obj
            found.append(f"{role} is missing its declared {privilege} on {on}")
    return found


def _sort_key(grant: Grant) -> tuple[str, str, str]:
    return (grant[0], grant[1], grant[2] or "")


_ROLE_PATTERN = "|".join(RESTRICTED_ROLES)
_MENTION = re.compile(rf"\b({_ROLE_PATTERN})\b")
# Module constants a migration might hold the role names in; a formatted string using one is
# as unreadable as one spelling the name.
_ROLE_CONSTANT_NAMES = frozenset({"WORKER_ROLE", "UPLOAD_SWEEPER_ROLE", "WORKER_ROLE_NAME"})
_GRANT = re.compile(
    r"^\s*GRANT\s+(?P<privs>[A-Z ,()_a-z0-9]+?)\s+ON\s+(?:(?P<kind>TABLE|SEQUENCE|SCHEMA)\s+)?"
    rf"(?P<obj>[A-Za-z_][A-Za-z0-9_]*)\s+TO\s+\"?(?P<role>{_ROLE_PATTERN})\"?\s*;?\s*$"
)
# What may stand between two privileges of one GRANT: spaces and commas only.
_SEPARATOR = re.compile(r"[ ,]*")
_PRIV = re.compile(
    r"(SELECT|INSERT|UPDATE|DELETE|TRUNCATE|REFERENCES|TRIGGER|USAGE)(?:\s*\(([^)]*)\))?"
)
# The only role DDL a migration may hold: each role created with every attribute pinned (no
# password -- infra/internal/factory/migrate.py sets it, its CONNECT and its connection limit at
# deploy time), and dropped. ALTER ROLE has no place in a migration.
ROLE_ATTRIBUTES = "LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT"
_ROLE_DDL = re.compile(
    rf"^\s*(?:CREATE\s+ROLE\s+\"?({_ROLE_PATTERN})\"?\s+WITH\s+{ROLE_ATTRIBUTES}"
    rf"|DROP\s+ROLE\s+\"?({_ROLE_PATTERN})\"?)\s*;?\s*$"
)
# The one dynamic statement allowed: revoking the database's privileges (its name is only known
# at run time) from the restricted roles, exactly this text.
_DATABASE_REVOKE = (
    "DO $$ BEGIN EXECUTE format('REVOKE ALL ON DATABASE %I FROM "
    "sovra_worker, sovra_upload_sweeper', current_database()); END $$"
)
# A read of who is connected (0069's downgrade refuses while a restricted role has a session).
_SESSION_QUERY = re.compile(r"^\s*SELECT\b[^;]*\bFROM\s+pg_stat_activity\b[^;]*$")
# A REVOKE from one or more restricted roles (a revoke only narrows).
_REVOKE = re.compile(
    rf"^\s*REVOKE\s+[^;]+\s+FROM\s+(?:{_ROLE_PATTERN})(?:\s*,\s*(?:{_ROLE_PATTERN}))*\s*;?\s*$",
    re.IGNORECASE,
)


def parse_grant(statement: str) -> list[GrantRow] | None:
    """The rows one literal GRANT statement gives a restricted role, or None if it is not one
    this module can read exactly."""
    match = _GRANT.match(statement)
    if match is None:
        return None
    kind, obj, role = match["kind"], match["obj"], match["role"]
    if kind == "SCHEMA":
        return [] if (match["privs"], obj) == ("USAGE", SCHEMA_USAGE) else None
    target = f"sequence:{obj}" if kind == "SEQUENCE" else obj
    privs = match["privs"]
    rows: list[GrantRow] = []
    position = 0
    for item in _PRIV.finditer(privs):
        if not _SEPARATOR.fullmatch(privs[position : item.start()]):
            return None
        position = item.end()
        columns = [c.strip() for c in item[2].split(",")] if item[2] else [None]
        if any(c is not None and not re.fullmatch(r"[a-z_][a-z0-9_]*", c) for c in columns):
            return None
        rows.extend((role, target, item[1], c) for c in columns)
    if not _SEPARATOR.fullmatch(privs[position:]) or not rows:
        return None
    return rows


def _string_constants(source: str, name: str) -> tuple[list[str], list[str]]:
    """The plain string constants of a migration (its module docstring aside) and findings for
    any formatted string that names a restricted role (its value cannot be read statically)."""
    tree = ast.parse(source, filename=name)
    # The module docstring is prose, skipped by its text (a GRANT never equals it).
    docstring = ast.get_docstring(tree, clean=False)
    constants: list[str] = []
    found: list[str] = []
    formatted_parts: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            formatted_parts |= {id(v) for v in node.values}
            text = ast.unparse(node)
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            if _MENTION.search(text) or names & _ROLE_CONSTANT_NAMES:
                found.append(f"{name}: a formatted string names a restricted role")
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value != docstring
            and id(node) not in formatted_parts
        ):
            constants.append(node.value)
    return constants, found


def migration_grant_findings(
    sources: Mapping[str, str], declared: Mapping[str, frozenset[Grant]] = ROLE_GRANTS
) -> list[str]:
    """Judges migration source texts (file name -> text). Every string literal that names a
    restricted role must be, in the owning migration, a literal GRANT this module parses, a
    REVOKE, or that role's CREATE/ALTER/DROP ROLE; outside it, any mention is a finding. The
    owning migration's GRANTs must then equal the declaration exactly."""
    found: list[str] = []
    rows: list[GrantRow] = []
    owner_seen = False
    for name in sorted(sources):
        text = sources[name]
        # A mention in the text, or in a string the parser joins (implicit concatenation spells a
        # role in pieces) or formats.
        constants, formatted = _string_constants(text, name)
        if not (_MENTION.search(text) or formatted or any(_MENTION.search(c) for c in constants)):
            continue
        if name != OWNING_MIGRATION:
            found.append(f"{name} names a restricted role ({OWNING_MIGRATION} alone may)")
            continue
        owner_seen = True
        found.extend(formatted)
        for constant in constants:
            if not _MENTION.search(constant):
                continue
            parsed = parse_grant(constant)
            if parsed is not None:
                rows.extend(parsed)
            elif not (
                _ROLE_DDL.match(constant)
                or _REVOKE.match(constant)
                or _SESSION_QUERY.match(constant)
                or constant == _DATABASE_REVOKE
            ):
                found.append(
                    f"{name}: a statement naming a restricted role is not a literal grant: "
                    f"{constant!r}"
                )
    if not owner_seen:
        found.append(f"{OWNING_MIGRATION} is missing")
        return found
    found.extend(grant_findings(rows, declared))
    return found


# The grant rows `grant_findings` judges, as the catalog holds them (run as any role that can
# read information_schema): table-level grants; column grants not implied by a table grant;
# sequence USAGE; and a table- or column-level privilege on any other object kind is a table row
# too, so nothing a restricted role holds is left out.
CATALOG_GRANTS_SQL = """
SELECT grantee, table_name, privilege_type, NULL::text
  FROM information_schema.role_table_grants
 WHERE grantee = ANY(:roles) AND table_schema = 'public'
UNION ALL
SELECT c.grantee, c.table_name, c.privilege_type, c.column_name::text
  FROM information_schema.column_privileges c
 WHERE c.grantee = ANY(:roles) AND c.table_schema = 'public'
   AND NOT EXISTS (
       SELECT 1 FROM information_schema.role_table_grants t
        WHERE t.grantee = c.grantee AND t.table_schema = c.table_schema
          AND t.table_name = c.table_name AND t.privilege_type = c.privilege_type)
UNION ALL
SELECT grantee, 'sequence:' || object_name, privilege_type, NULL::text
  FROM information_schema.usage_privileges
 WHERE grantee = ANY(:roles) AND object_type = 'SEQUENCE' AND object_schema = 'public'
"""
