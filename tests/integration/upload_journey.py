"""FTF-R008-P2c-U -- the dataset upload journey both placement proofs run against a running stack.

A browser's real resumable upload through the front doors, and the upload store's refusals
(Control-plane conditions 1, 2 and 3), as one function: `run_journey(PARAMS)`. The compact proof
(tests/integration/test_internal_placement.py, P12) calls it on the host, where the browser is;
the chart proof (tests/integration/test_internal_production.py, L19) ships this file's source to a
probe pod outside the release on stdin (never a command line: PARAMS carry a session cookie and
keys) and runs it there. Standard library only, plus the Factory's own SigV4 signer
(app.services.storage_semantics_client) for the signed negative probes.

PARAMS (a dict):
  repo        the repository root (the signer's import path)
  api         {"scheme", "host", "port", "cafile"}: the API front door
  store       {"name", "port", "dial", "cafile"}: the upload store's front door; `name` is the one
              name the API signs and the browser sends (SNI and Host), `dial` the address the
              browser's resolver gives for it
  origin      the web front door's origin (the browser's Origin)
  other_origin  an origin the store must not answer
  cookie      "<name>=<value>" (a session minted for `subject`)
  org, project, connection  the seeded tenant's ids
  bucket      the upload bucket
  api_keys, reader_keys, factory_keys  [access, secret] of the store's two identities and of the
              Factory's own store identity (which the upload store must not accept)
  foreign     (FTF-R008-P2c-MA, U-F2) a second organization: {"org", "project", "connection",
              "cookie"}, seeded like the first with its own member and session. Without it the
              journey's U-F2 step is RED.

Returns {"steps": {name: [ok, detail]}}; every step must be ok.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import socket
import ssl
import sys
from typing import Any
from urllib.parse import parse_qs, urlsplit

BODY = b'{"text": "sovra upload journey", "n": 1}\n{"text": "second record", "n": 2}\n'
FOREIGN_BODY = b'{"text": "the second organization", "n": 1}\n'
MAX_EXPIRES = 300
# The upload store's refusal of a request whose signature does not cover it (S3 error codes).
STORE_REFUSALS = (b"<Code>SignatureDoesNotMatch</Code>", b"<Code>AccessDenied</Code>")


def _connection(target: dict[str, Any]) -> http.client.HTTPConnection:
    name, port = target.get("name") or target["host"], int(target["port"])
    dial = target.get("dial") or name
    if target.get("scheme", "https") == "http":
        return http.client.HTTPConnection(dial, port, timeout=30)
    ctx = ssl.create_default_context(cafile=target["cafile"])

    class _Named(http.client.HTTPSConnection):
        def connect(self) -> None:
            raw = socket.create_connection((dial, port), timeout=30)
            self.sock = ctx.wrap_socket(raw, server_hostname=name)

    return _Named(name, port, context=ctx, timeout=30)


def _call(
    target: dict[str, Any],
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = _connection(target)
    sent = dict(headers or {})
    if not any(k.lower() == "host" for k in sent):
        name = target.get("name") or target["host"]
        sent["Host"] = f"{name}:{int(target['port'])}"
    try:
        conn.request(method, path, body=body, headers=sent)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def _text(body: Any) -> str:
    if isinstance(body, bytes):
        return body.decode("utf-8", "replace")
    if isinstance(body, str):
        return body
    return json.dumps(body)


def carries_url(body: Any) -> bool:
    """Whether an API answer carries a URL or a part grant (U-F2: a refusal never does)."""
    text = _text(body)
    return any(mark in text for mark in ("http://", "https://", '"parts"', '"url"'))


def leaks(body: Any, key_path: str, data: bytes) -> list[str]:
    """What an API refusal discloses of A's upload: a URL, its object key (the path or the key
    within the bucket), or its object data (any line of it). Empty for a clean refusal."""
    text = _text(body)
    found = ["a URL"] if carries_url(body) else []
    key = key_path.strip("/")
    in_bucket = key.partition("/")[2]
    if key and (key in text or (in_bucket and in_bucket in text)):
        found.append("the object key")
    lines = [ln for ln in data.decode("utf-8", "replace").splitlines() if ln.strip()]
    # As sent, or JSON-escaped inside an answer's string.
    if any(ln in text or json.dumps(ln)[1:-1] in text for ln in lines):
        found.append("the object data")
    return found


def refused_without_url(
    status: int, body: Any, expect: int, detail: str, key_path: str = "", data: bytes = b""
) -> bool:
    """The API refused with exactly `expect` and `detail` and disclosed no URL, no object key and
    no object data of A's upload."""
    return (
        status == expect
        and isinstance(body, dict)
        and body.get("detail") == detail
        and not leaks(body, key_path, data)
    )


def store_refused(status: int, body: bytes) -> bool:
    """The upload store refused the request on its signature or its access, never served it."""
    return status == 403 and any(code in (body or b"") for code in STORE_REFUSALS)


def swap_key(target: str, key_path: str) -> str:
    """A presigned request target with its object key replaced, its query (signature) kept."""
    return f"{key_path}?{target.partition('?')[2]}"


def _parsed(data: bytes) -> Any:
    try:
        return json.loads(data or b"null")
    except ValueError:
        return data[:200]


def foreign_steps(
    params: dict[str, Any], session: str, target: str, call: Any = None
) -> dict[str, list[Any]]:
    """U-F2 (FTF-R008-P2c-MA): a second organization B, with its own member and session, against
    organization A's upload `session` and A's presigned part request `target` (path?query), before
    A finalizes. B's session gets no URL for A's upload (404 in B's own tenant, 403 on A's path);
    A's presigned URL edited to B's object key neither writes nor reads it, nor GETs A's own key;
    B's own upload finalizes with B's bytes only. `call` is `_call` (a test passes its own)."""
    call = call or _call
    steps: dict[str, list[Any]] = {}

    def step(name: str, ok: object, detail: object = "") -> None:
        steps["U-F2: " + name] = [bool(ok), str(detail)[:400]]

    foreign = params.get("foreign") or {}
    if not all(foreign.get(k) for k in ("org", "project", "connection", "cookie")):
        step("a second organization is seeded for the journey", False, "no foreign tenant given")
        return steps
    api, store, origin = params["api"], params["store"], params["origin"]
    tenant = "/api/v1/organizations/{}/projects/{}/upload-sessions"
    base_a = tenant.format(params["org"], params["project"])
    base_b = tenant.format(foreign["org"], foreign["project"])
    as_b = {"Cookie": foreign["cookie"], "Origin": origin, "Content-Type": "application/json"}
    key_a = target.partition("?")[0]

    def b_call(path: str, payload: dict[str, Any]) -> tuple[int, Any]:
        status, _h, data = call(api, "POST", path, as_b, json.dumps(payload).encode())
        return status, _parsed(data)

    # B's own upload: a session and a one-part grant in B's organization.
    digest_b = hashlib.sha256(FOREIGN_BODY).hexdigest()
    status, created = b_call(
        base_b,
        {
            "dataset_source_connection_id": foreign["connection"],
            "purpose": "training",
            "declared_size_bytes": len(FOREIGN_BODY),
            "declared_sha256": digest_b,
            "declared_content_type": "application/jsonl",
        },
    )
    step("B creates its own upload session (201)", status == 201, f"{status} {created}")
    if status != 201 or not isinstance(created, dict):
        return steps
    status, granted = b_call(f"{base_b}/{created['id']}/part-urls", {"part_numbers": [1]})
    parts = granted.get("parts") if isinstance(granted, dict) else None
    step("B gets its own part grant (200)", status == 200 and bool(parts), status)
    if not parts:
        return steps
    url_b = urlsplit(parts[0]["url"])
    target_b, key_b = f"{url_b.path}?{url_b.query}", url_b.path
    step("B's object key is not A's", key_b != target.partition("?")[0], key_b)
    # (1) A's upload with B's session: no URL, in either tenant's path.
    for verb, payload in (
        ("part-urls", {"part_numbers": [1]}),
        ("finalize", {"dataset_name": "foreign-finalize"}),
    ):
        status, body = b_call(f"{base_b}/{session}/{verb}", payload)
        step(
            f"{verb} on A's upload with B's session, in B's tenant: 404 not_found,"
            " no URL, object key or data",
            refused_without_url(status, body, 404, "not_found", key_a, BODY),
            f"{status} {body}",
        )
        status, body = b_call(f"{base_a}/{session}/{verb}", payload)
        step(
            f"{verb} on A's upload with B's session, on A's path: 403 role_not_authorized,"
            " no URL, object key or data",
            refused_without_url(status, body, 403, "role_not_authorized", key_a, BODY),
            f"{status} {body}",
        )
    # B's part, through B's own grant.
    status, _h, _ = call(
        store,
        "PUT",
        target_b,
        {"Origin": origin, "Content-Length": str(len(FOREIGN_BODY))},
        FOREIGN_BODY,
    )
    step("B's part stored through B's own grant (200)", status == 200, status)
    # (2) A's presigned URL edited so its key is B's: the signature does not cover it.
    status, _h, data = call(
        store, "PUT", swap_key(target, key_b), {"Content-Length": str(len(BODY))}, BODY
    )
    step(
        "A's presigned URL edited to B's object key cannot write it (403, the store's refusal)",
        store_refused(status, data),
        f"{status} {data[:160]!r}",
    )
    status, _h, data = call(store, "GET", swap_key(target, key_b))
    step(
        "A's presigned URL edited to B's object key cannot read it (403, the store's refusal)",
        store_refused(status, data) and FOREIGN_BODY not in data,
        f"{status} {data[:160]!r}",
    )
    status, _h, data = call(store, "GET", target)
    step(
        "A's presigned URL cannot GET, even its own key (403, the store's refusal)",
        store_refused(status, data) and BODY not in data,
        f"{status} {data[:160]!r}",
    )
    status, dataset = b_call(
        f"{base_b}/{created['id']}/finalize", {"dataset_name": "upload-journey-b"}
    )
    step(
        "B's upload finalizes with B's own bytes (verified sha256)",
        status == 201 and isinstance(dataset, dict) and dataset.get("verified_sha256") == digest_b,
        f"{status} {dataset if status != 201 else dataset.get('verified_sha256')}",
    )
    steps["_key_b"] = [True, key_b]
    return steps


def run_journey(params: dict[str, Any]) -> dict[str, Any]:
    sys.path[:0] = [params["repo"], f"{params['repo']}/apps/api"]
    from app.services.storage_semantics_client import S3Credentials, S3Endpoint, sign_request

    steps: dict[str, list[Any]] = {}

    def step(name: str, ok: object, detail: object = "") -> None:
        steps[name] = [bool(ok), str(detail)[:400]]

    api, store, origin = params["api"], params["store"], params["origin"]
    endpoint = S3Endpoint("https", store["name"], int(store["port"]))
    bucket = params["bucket"]

    def signed(
        keys: list[str], method: str, path: str, body: bytes = b"", query: Any = None
    ) -> int:
        req = sign_request(
            method=method,
            endpoint=endpoint,
            credentials=S3Credentials(keys[0], keys[1]),
            canonical_uri=path,
            query=query,
            headers=None,
            body=body,
        )
        parts = urlsplit(req.url)
        target = parts.path + (f"?{parts.query}" if parts.query else "")
        return _call(store, method, target, dict(req.headers), body or None)[0]

    base = f"/api/v1/organizations/{params['org']}/projects/{params['project']}/upload-sessions"
    browser = {"Cookie": params["cookie"], "Origin": origin, "Content-Type": "application/json"}

    def api_call(path: str, payload: dict[str, Any]) -> tuple[int, Any]:
        status, _h, data = _call(api, "POST", path, browser, json.dumps(payload).encode())
        try:
            return status, json.loads(data or b"null")
        except ValueError:
            return status, data[:200]

    digest = hashlib.sha256(BODY).hexdigest()
    status, created = api_call(
        base,
        {
            "dataset_source_connection_id": params["connection"],
            "purpose": "training",
            "declared_size_bytes": len(BODY),
            "declared_sha256": digest,
            "declared_content_type": "application/jsonl",
        },
    )
    step("create: 201 through the API front door", status == 201, f"{status} {created}")
    if status != 201:
        return {"steps": steps}
    session = created["id"]
    status, granted = api_call(f"{base}/{session}/part-urls", {"part_numbers": [1]})
    parts = (granted or {}).get("parts") if isinstance(granted, dict) else None
    step("part-urls: 200, one grant", status == 200 and parts and len(parts) == 1, f"{status}")
    if not parts:
        return {"steps": steps}
    grant = parts[0]
    url = urlsplit(grant["url"])
    query = parse_qs(url.query)
    prefix = f"https://{store['name']}:{int(store['port'])}/{bucket}/"
    step(
        "the grant: the upload store's one name, PUT, one part, at most 300 s",
        grant["url"].startswith(prefix)
        and grant["method"] == "PUT"
        and query.get("partNumber") == ["1"]
        and 0 < int((query.get("X-Amz-Expires") or ["0"])[0]) <= MAX_EXPIRES,
        grant["url"].split("?")[0],
    )
    target = url.path + "?" + url.query
    key_path = url.path
    # (2) CORS: the store answers the web origin's preflight and no other origin's.
    # As the web client sends it: it PUTs a Blob, so the browser also asks for content-type.
    preflight = {
        "Access-Control-Request-Method": "PUT",
        "Access-Control-Request-Headers": "content-type",
    }
    s, h, _ = _call(store, "OPTIONS", target, {"Origin": origin, **preflight})
    step(
        "preflight from the web origin: answered for exactly that origin",
        s == 200 and h.get("access-control-allow-origin") == origin,
        f"{s} {h.get('access-control-allow-origin')}",
    )
    s, h, _ = _call(store, "OPTIONS", target, {"Origin": params["other_origin"], **preflight})
    step(
        "preflight from another origin: refused, no CORS grant",
        s >= 400 and "access-control-allow-origin" not in h,
        f"{s} {h.get('access-control-allow-origin')}",
    )
    # the PUT itself, as the browser sends it
    s, h, _ = _call(
        store, "PUT", target, {"Origin": origin, "Content-Length": str(len(BODY))}, BODY
    )
    step(
        "PUT of the presigned part from the web origin: stored, granted to that origin",
        s == 200 and h.get("access-control-allow-origin") == origin,
        f"{s} {h.get('access-control-allow-origin')}",
    )
    other_key = key_path.rsplit("/", 1)[0] + "/not-the-granted-key"
    s, _h, _ = _call(
        store, "PUT", f"{other_key}?{url.query}", {"Content-Length": str(len(BODY))}, BODY
    )
    step("the grant bound to its key: another key refused", s == 403, s)
    s, _h, _ = _call(store, "GET", target)
    step("the grant bound to its method: GET refused", s == 403, s)
    # U-F2 (FTF-R008-P2c-MA): a second organization, before A finalizes.
    foreign = foreign_steps(params, session, target)
    key_b = foreign.pop("_key_b", [False, ""])[1]
    steps.update(foreign)
    status, dataset = api_call(f"{base}/{session}/finalize", {"dataset_name": "upload-journey"})
    step(
        "finalize: 201, a dataset whose verified sha256 is the bytes' own",
        status == 201
        and isinstance(dataset, dict)
        and dataset.get("verified_sha256") == digest
        and dataset.get("verified_size_bytes") == len(BODY),
        f"{status} {dataset if status != 201 else dataset.get('verified_sha256')}",
    )
    # (2) unsigned requests refused for every verb, object and bucket operations
    for method, path, body in (
        ("GET", "/", None),
        ("GET", f"/{bucket}", None),
        ("HEAD", f"/{bucket}", None),
        ("GET", key_path, None),
        ("HEAD", key_path, None),
        ("PUT", f"/{bucket}/unsigned", b"x"),
        ("POST", f"/{bucket}/unsigned?uploads", None),
        ("DELETE", key_path, None),
        ("PUT", "/unsigned-bucket", None),
        ("DELETE", f"/{bucket}", None),
        ("PUT", f"/{bucket}?cors", b"<CORSConfiguration/>"),
    ):
        s, _h, _ = _call(store, method, path, {"Content-Length": str(len(body or b""))}, body)
        step(f"unsigned {method} {path.replace(key_path, '<object>')}: refused", s == 403, s)
    # (1) the API's identity: its own bucket only
    s = signed(params["api_keys"], "GET", key_path)
    step("upload-api reads the stored object", s == 200, s)
    s = signed(params["api_keys"], "PUT", "/sovra-training/escape", b"x")
    step("upload-api refused on another bucket", s == 403, s)
    s = signed(params["api_keys"], "PUT", "/upload-api-made-bucket")
    step("upload-api cannot create a bucket", s == 403, s)
    s = signed(params["api_keys"], "DELETE", f"/{bucket}")
    step("upload-api cannot delete the bucket", s == 403, s)
    # (3) the reader identity: read-only on the upload bucket
    req = sign_request(
        method="GET",
        endpoint=endpoint,
        credentials=S3Credentials(*params["reader_keys"]),
        canonical_uri=key_path,
        query=None,
        headers=None,
        body=b"",
    )
    s, _h, data = _call(store, "GET", key_path, dict(req.headers))
    step(
        "upload-reader reads the stored bytes (sha256 equal)",
        s == 200 and hashlib.sha256(data).hexdigest() == digest,
        s,
    )
    if key_b:
        req = sign_request(
            method="GET",
            endpoint=endpoint,
            credentials=S3Credentials(*params["reader_keys"]),
            canonical_uri=key_b,
            query=None,
            headers=None,
            body=b"",
        )
        s, _h, data = _call(store, "GET", key_b, dict(req.headers))
        step(
            "U-F2: B's object holds B's bytes only (A's edited URL wrote nothing)",
            s == 200 and data == FOREIGN_BODY,
            s,
        )
    s = signed(params["reader_keys"], "PUT", f"/{bucket}/reader-write", b"x")
    step("upload-reader refused a write", s == 403, s)
    s = signed(params["reader_keys"], "DELETE", key_path)
    step("upload-reader refused a delete", s == 403, s)
    s = signed(params["reader_keys"], "POST", f"/{bucket}/reader-mpu", query={"uploads": ""})
    step("upload-reader refused a multipart upload", s == 403, s)
    # (1) no Factory identity is accepted at the upload door
    s = signed(params["factory_keys"], "GET", key_path)
    step("the Factory's store identity refused at the upload door", s == 403, s)
    s = signed(params["factory_keys"], "GET", "/")
    step("the Factory's store identity cannot list buckets there", s == 403, s)
    return {"steps": steps}


def program(params: dict[str, Any], prelude: str = "") -> str:
    """This module's source, then `prelude` (setup statements run before the journey), then one
    call, for a probe pod. The prelude follows the source: its `from __future__` import must stay
    the file's first statement."""
    with open(__file__, encoding="utf-8") as fh:
        source = fh.read()
    literal = json.dumps(json.dumps(params))
    return (
        f"{source}\n{prelude}PARAMS = json.loads({literal})\n"
        "print('JOURNEY=' + json.dumps(run_journey(PARAMS)))\n"
    )


def verdict(out: str) -> dict[str, list[Any]] | None:
    """The steps a probe printed (`JOURNEY=<json>`), or None when it printed none."""
    for line in out.splitlines():
        if line.startswith("JOURNEY="):
            try:
                return dict(json.loads(line[len("JOURNEY=") :])["steps"])
            except (ValueError, KeyError, TypeError):
                return None
    return None


def seed_sql(
    *, org: str, workspace: str, project: str, connection: str, issuer: str, subject: str
) -> str:
    """The tenant the journey uploads into, as the database superuser (RLS does not bind it):
    an organization, its workspace and project, an active ml_engineer membership for the minted
    session's (issuer, subject), and an upload source granted `training`. Ids are UUIDs and the
    other values are fixed literals."""
    suffix = org.replace("-", "")[:12]
    return (
        "INSERT INTO organizations (id, name, slug) VALUES "
        f"('{org}', 'Upload journey {suffix}', 'upload-{suffix}'); "
        "INSERT INTO workspaces (id, organization_id, name, slug) VALUES "
        f"('{workspace}', '{org}', 'Main', 'main'); "
        "INSERT INTO projects (id, organization_id, workspace_id, name, project_type, status, "
        "security_profile, row_version, created_by) VALUES "
        f"('{project}', '{org}', '{workspace}', 'uploads', 'generic_model_tuning', 'active', "
        "'standard', 1, 'upload-journey'); "
        "INSERT INTO memberships (organization_id, issuer, subject, role) VALUES "
        f"('{org}', '{issuer}', '{subject}', 'ml_engineer'); "
        "INSERT INTO dataset_source_connections (id, organization_id, project_id, source_type, "
        "display_name, allowed_purposes_json, security_classification, connection_status, "
        f"created_by) VALUES ('{connection}', '{org}', '{project}', 'upload', 'browser upload', "
        "CAST('[\"training\"]' AS jsonb), 'internal', 'active', 'upload-journey');"
    )


def session_cookie(repo: str, signing_key: bytes, *, issuer: str, subject: str) -> str:
    """A session the API accepts, minted with its own signing key the way its login does."""
    sys.path[:0] = [repo, f"{repo}/apps/api"]
    import app.auth.oidc_login as oidc_login

    token, _csrf, _jti = oidc_login._issue_session_cookie(
        signing_key, subject=subject, issuer=issuer, email=None
    )
    return f"{oidc_login.SESSION_COOKIE_NAME}={token}"
