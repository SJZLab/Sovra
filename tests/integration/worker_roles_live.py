# ruff: noqa: E501
"""FTF-R008-P3c -- the live probes of the restricted worker roles, shared by both placements' live
checks (P19 compact, L26 chart). Each probe is a Python program run inside the deployed process's
own image, with its own secret files and network position, so what it proves is what that process
can do: nothing here connects from the host.

* `DB_PROBE` connects to the Factory database as the role named in SOVRA_PROBE_ROLE (its password
  read from the secret file in SOVRA_PROBE_SECRET) and tries each statement in SOVRA_PROBE_CASES
  (JSON: label -> SQL) under one organisation's tenant context, printing JSON: the role it is, and
  per label "ok", "refused" (insufficient privilege) or the error class.
* `S3_PROBE` uses the upload sweeper's own identity on the upload store: it lists the bucket's
  multipart uploads (allowed); writing, reading or listing another bucket and creating a bucket
  (an Admin action) are refused. SeaweedFS lists multipart
  uploads only for Read, so the identity holds Read on sovra-uploads; its scope is that one bucket.
* `STAGE_UPLOADS` (the API's upload identity) starts one multipart upload at each given session key.
* `judge_db`, `judge_s3`: the expected outcome of each, as (label, ok, detail) rows.
"""

from __future__ import annotations

import json
from typing import Any

WORKER_REFUSED = ("memberships", "organizations", "review_items", "component_bindings")
WORKER_ALLOWED = ("projects", "compute_device_leases", "evaluation_runs")
UPLOAD_CONTENT_COLUMNS = ("object_key", "created_by", "declared_sha256", "declared_content_type")

DB_PROBE = r"""
import json, os, uuid
import psycopg
role = os.environ["SOVRA_PROBE_ROLE"]
password = open(os.environ["SOVRA_PROBE_SECRET"]).read().strip()
cases = json.loads(os.environ["SOVRA_PROBE_CASES"])
kwargs = {}
if os.environ.get("SOVRA_PROBE_SSLROOTCERT"):
    kwargs = {"sslmode": "verify-full", "sslrootcert": os.environ["SOVRA_PROBE_SSLROOTCERT"]}
out = {"results": {}}
# The chart's pods name the provided PostgreSQL in SOVRA_DB_HOST/PORT and carry libpq's TLS
# settings
# (PGSSLMODE verify-full, PGSSLROOTCERT) in their environment; compose names the service.
host = os.environ.get("SOVRA_PROBE_HOST") or os.environ["SOVRA_DB_HOST"]
port = int(os.environ.get("SOVRA_PROBE_PORT") or os.environ.get("SOVRA_DB_PORT") or "5432")
with psycopg.connect(host=host, port=port,
                     dbname="factory", user=role, password=password, connect_timeout=10, **kwargs) as conn:
    out["user"] = conn.execute("SELECT current_user").fetchone()[0]
    out["attrs"] = list(conn.execute(
        "SELECT rolsuper, rolbypassrls, rolinherit, rolcreaterole, rolcreatedb FROM pg_roles WHERE rolname = current_user"
    ).fetchone())
    for label, statement in cases.items():
        try:
            with conn.transaction():
                conn.execute("SELECT set_config('app.current_organization_id', %s, true)", (str(uuid.uuid4()),))
                conn.execute(statement)
            out["results"][label] = "ok"
        except psycopg.errors.InsufficientPrivilege:
            out["results"][label] = "refused"
        except psycopg.Error as e:
            out["results"][label] = "error:" + type(e).__name__
print("PROBE=" + json.dumps(out))
"""


def db_cases(role: str) -> dict[str, str]:
    """The statements each restricted role is probed with (label -> SQL)."""
    if role == "sovra_worker":
        cases = {
            f"select {t}": f"SELECT 1 FROM {t} LIMIT 1" for t in WORKER_REFUSED + WORKER_ALLOWED
        }
        cases["insert memberships"] = "INSERT INTO memberships DEFAULT VALUES"
        cases["delete projects"] = "DELETE FROM projects"
        return cases
    cases = {
        "select dating columns": "SELECT id, organization_id, expires_at FROM dataset_upload_sessions",
        "select projects": "SELECT 1 FROM projects LIMIT 1",
        "select *": "SELECT * FROM dataset_upload_sessions LIMIT 1",
        "update expiry": "UPDATE dataset_upload_sessions SET expires_at = expires_at",
    }
    for column in UPLOAD_CONTENT_COLUMNS:
        cases[f"select {column}"] = f"SELECT {column} FROM dataset_upload_sessions LIMIT 1"
    return cases


def _parsed(output: str, marker: str) -> dict[str, Any] | None:
    for line in output.splitlines():
        if line.startswith(marker):
            try:
                value = json.loads(line[len(marker) :])
            except ValueError:
                return None
            return value if isinstance(value, dict) else None
    return None


def judge_db(role: str, output: str) -> list[tuple[str, bool, str]]:
    probe = _parsed(output, "PROBE=")
    if probe is None:
        return [(f"{role}: the probe ran in its own image", False, output[-800:])]
    results = probe.get("results") or {}
    rows = [
        (
            f"{role}: connected as itself, no SUPERUSER or BYPASSRLS, NOINHERIT",
            probe.get("user") == role and probe.get("attrs") == [False, False, False, False, False],
            json.dumps(probe)[:400],
        )
    ]
    if role == "sovra_worker":
        refused = [f"select {t}" for t in WORKER_REFUSED] + [
            "insert memberships",
            "delete projects",
        ]
        allowed = [f"select {t}" for t in WORKER_ALLOWED]
        rows.append(
            (
                "sovra_worker: the API-only tables refused, no DELETE",
                all(results.get(k) == "refused" for k in refused),
                json.dumps({k: results.get(k) for k in refused}),
            )
        )
        rows.append(
            (
                "sovra_worker: the tables its commands use readable",
                all(results.get(k) == "ok" for k in allowed),
                json.dumps({k: results.get(k) for k in allowed}),
            )
        )
    else:
        refused = ["select projects", "select *", "update expiry"] + [
            f"select {c}" for c in UPLOAD_CONTENT_COLUMNS
        ]
        rows.append(
            (
                "sovra_upload_sweeper: the dating columns readable",
                results.get("select dating columns") == "ok",
                str(results.get("select dating columns")),
            )
        )
        rows.append(
            (
                "sovra_upload_sweeper: every content column, SELECT *, other tables and writes refused",
                all(results.get(k) == "refused" for k in refused),
                json.dumps({k: results.get(k) for k in refused}),
            )
        )
    return rows


S3_PROBE = r"""
import json, os, ssl
ca = os.environ.get("SOVRA_UPLOAD_CA_FILE")
if ca:
    system = ssl.get_default_verify_paths().openssl_cafile
    with open("/tmp/probe-ca.pem", "w") as f:
        f.write(open(system).read() + "\n" + open(ca).read())
    os.environ["SSL_CERT_FILE"] = "/tmp/probe-ca.pem"
from urllib.parse import urlsplit
from app.services.storage_semantics_client import S3Client, S3Credentials, S3Endpoint, S3Error
u = urlsplit(os.environ["SOVRA_UPLOAD_S3_ENDPOINT"])
client = S3Client(
    S3Endpoint(u.scheme, u.hostname, u.port or 443),
    S3Credentials(open("/run/secrets/sovra_s3_upload_sweeper_access_key").read().strip(),
                  open("/run/secrets/sovra_s3_upload_sweeper_secret_key").read().strip()),
    timeout_seconds=15,
)
out = {}
def attempt(label, call):
    try:
        call()
        out[label] = "ok"
    except S3Error as e:
        out[label] = "refused:" + str(e.status_code)
    except Exception as e:
        out[label] = "error:" + type(e).__name__
attempt("list uploads", lambda: client.list_multipart_uploads("sovra-uploads", prefix="tenants/"))
attempt("write other bucket", lambda: client.put_object("sovra-other", "probe", b"x"))
attempt("read other bucket", lambda: client.get_object("sovra-other", "probe"))
attempt("list other bucket", lambda: client.list_object_versions("sovra-other"))
# An Admin action: creating a bucket (the identity holds no Admin).
attempt("admin: create bucket", lambda: client.create_bucket("sovra-probe-admin"))
print("S3PROBE=" + json.dumps(out))
"""


def judge_s3(output: str) -> list[tuple[str, bool, str]]:
    probe = _parsed(output, "S3PROBE=")
    if probe is None:
        return [("the upload sweeper's S3 probe ran in its own image", False, output[-800:])]
    return [
        (
            "the sweeper's identity lists multipart uploads on sovra-uploads",
            probe.get("list uploads") == "ok",
            json.dumps(probe),
        ),
        (
            "the sweeper's identity is refused on any other bucket (write, read, list)",
            all(
                str(probe.get(k, "")).startswith("refused:")
                for k in ("write other bucket", "read other bucket", "list other bucket")
            ),
            json.dumps(probe),
        ),
        (
            "the sweeper's identity is refused an Admin action (creating a bucket)",
            str(probe.get("admin: create bucket", "")).startswith("refused:"),
            json.dumps(probe),
        ),
    ]


STAGE_UPLOADS = r"""
import json, os, ssl
ca = os.environ.get("SOVRA_UPLOAD_CA_FILE")
if ca:
    system = ssl.get_default_verify_paths().openssl_cafile
    with open("/tmp/probe-ca.pem", "w") as f:
        f.write(open(system).read() + "\n" + open(ca).read())
    os.environ["SSL_CERT_FILE"] = "/tmp/probe-ca.pem"
from urllib.parse import urlsplit
from app.services.storage_semantics_client import S3Client, S3Credentials, S3Endpoint
u = urlsplit(os.environ["SOVRA_UPLOAD_S3_ENDPOINT"])
client = S3Client(
    S3Endpoint(u.scheme, u.hostname, u.port or 443),
    S3Credentials(open("/run/secrets/sovra_s3_upload_api_access_key").read().strip(),
                  open("/run/secrets/sovra_s3_upload_api_secret_key").read().strip()),
    timeout_seconds=15,
)
keys = json.loads(os.environ["SOVRA_PROBE_KEYS"])
ids = {k: client.create_multipart_upload("sovra-uploads", k) for k in keys}
live = {u["Key"] for u in client.list_multipart_uploads("sovra-uploads", prefix="tenants/")}
print("STAGED=" + json.dumps({"ids": ids, "listed": sorted(k for k in keys if k in live)}))
"""

LIST_UPLOADS = r"""
import json, os, ssl
ca = os.environ.get("SOVRA_UPLOAD_CA_FILE")
if ca:
    system = ssl.get_default_verify_paths().openssl_cafile
    with open("/tmp/probe-ca.pem", "w") as f:
        f.write(open(system).read() + "\n" + open(ca).read())
    os.environ["SSL_CERT_FILE"] = "/tmp/probe-ca.pem"
from urllib.parse import urlsplit
from app.services.storage_semantics_client import S3Client, S3Credentials, S3Endpoint
u = urlsplit(os.environ["SOVRA_UPLOAD_S3_ENDPOINT"])
client = S3Client(
    S3Endpoint(u.scheme, u.hostname, u.port or 443),
    S3Credentials(open("/run/secrets/sovra_s3_upload_api_access_key").read().strip(),
                  open("/run/secrets/sovra_s3_upload_api_secret_key").read().strip()),
    timeout_seconds=15,
)
print("LISTED=" + json.dumps({"keys": sorted(u["Key"] for u in client.list_multipart_uploads("sovra-uploads", prefix="tenants/"))}))
"""


def session_rows_sql(org: str, project: str, connection: str, expired: str, fresh: str) -> str:
    """Two upload sessions of an existing organisation's project (written by the superuser as a
    fixture): one that expires two seconds after it is written (the insert guard pins created_at
    to the database clock, so a session cannot be written already expired; the caller waits past
    it) and one that is current for two hours."""
    rows = []
    for sid, created, expires in (
        (expired, "now()", "now() + interval '2 seconds'"),
        (fresh, "now()", "now() + interval '2 hours'"),
    ):
        key = f"tenants/{org}/projects/{project}/uploads/{sid}/source"
        rows.append(
            "INSERT INTO dataset_upload_sessions (id, organization_id, project_id, "
            "dataset_source_connection_id, purpose, object_key, declared_size_bytes, max_bytes, "
            "declared_sha256, declared_content_type, status, created_by, created_at, expires_at, "
            f"updated_at) VALUES ('{sid}', '{org}', '{project}', '{connection}', 'training', "
            f"'{key}', 10, 100, '{'a' * 64}', 'text/plain', 'open', 'p3c-live', {created}, "
            f"{expires}, now());"
        )
    return "\n".join(rows)


# Seconds a caller waits after writing the fixture, so the first session has expired.
EXPIRY_WAIT_SECONDS = 5


def session_key(org: str, project: str, sid: str) -> str:
    return f"tenants/{org}/projects/{project}/uploads/{sid}/source"
