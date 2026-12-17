#!/usr/bin/env python3
"""FTF-H027-P3c-3b -- the deployment's wiring made to agree with the declared private boundary.

Control-plane ruling (2026-12-09): agreement, never a widening.

- PREVIEW: the S3/MinIO metadata preview reads the customer's own source, so its transport
  `preview_fetch` goes through the boundary on `source`, the surface the ingestion fetches use
  (app.datasets.source_s3), never on `preview`. Proven by calling it: the surface it hands the
  boundary is recorded. The routed/refused pair on a real boundary (declared on `source`: reached;
  nothing declared, or declared only on `data`: the module's typed refusal with no request) is
  the certified sweep tests/tasks/test_ftf_h027_p4c_b.py, whose S3/MinIO row now names `source`.
- CHART: the chart's manifest and the local-stack manifest (infra/policies/private_data_plane.yaml)
  declare nothing on `preview` (the API's own address had no caller); the data-flow map follows.
- STANDIN: CI's identity-provider and gateway stand-ins are TLS peers that answer HTTP, with a
  certificate for both names from the proof's own CA; the chart evidence pins neither as
  unreached any more, and nothing but OpenBao at L05.
- MAP: the data-flow map routes the preview (call site and flow F06) on `source`.
- COMPACT (ruling, option A): the compact manifest declares nothing on `secrets` (no Factory
  process calls OpenBao there), the compact evidence pins nothing unreached, and the API does not
  join the `secrets` network (OpenBao's init stays reachable from OpenBao alone; FTF-0803 D198).

Static plus one in-process call; every fault (FAULTS) is applied to a copy of the text in memory
and must be reported; nothing on disk is changed.

Run directly: uv run python3 tests/tasks/test_ftf_h027p3c3b.py
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

PREVIEW = ROOT / "apps/api/app/datasets/s3_minio_source_validation_metadata_preview.py"
BOUNDARY_TEMPLATE = ROOT / "infra/internal/helm/templates/boundary.yaml"
PRODUCTION = ROOT / "tests/integration/test_internal_production.py"
MAP = ROOT / "docs/operations/data_flow_diagrams.md"
SWEEP = ROOT / "tests/tasks/test_ftf_h027_p4c_b.py"
COMPACT_MANIFEST = ROOT / "infra/internal/boundary.json"
LOCAL_STACK = ROOT / "infra/policies/private_data_plane.yaml"
PLACEMENT = ROOT / "tests/integration/test_internal_placement.py"
COMPOSE = ROOT / "infra/internal/compose.yaml"

FAILURES: list[str] = []


def check(cid: str, description: str, condition: bool) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{cid}] {description}")
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def _literal(text: str, name: str) -> Any:
    for node in ast.parse(text).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
        ):
            return ast.literal_eval(node.value)
    return None


def preview_problems(text: str) -> list[str]:
    found: list[str] = []
    if _literal(text, "SOURCE_SURFACE") != "source":
        found.append("the preview's surface constant is not `source`")
    if "PREVIEW_SURFACE" in text or 'surface="preview"' in text:
        found.append("the preview still names `preview`")
    if text.count("guarded_fetch_in_boundary(url, policy, surface=SOURCE_SURFACE, **kwargs)") != 1:
        found.append("preview_fetch does not hand the boundary SOURCE_SURFACE")
    return found


def local_problems(text: str, map_text: str) -> list[str]:
    import yaml

    found: list[str] = []
    if (yaml.safe_load(text).get("surfaces") or {}).get("preview") != []:
        found.append("the local-stack manifest declares something on `preview`")
    if not re.search(r"^  preview: \{[^}]*endpoints: \[\]\}$", map_text, re.M):
        found.append("the map's `preview` surface lists endpoints")
    if "The API is declared on the `preview` surface" in map_text:
        found.append("the map still says the API is declared on `preview`")
    return found


def chart_problems(text: str) -> list[str]:
    found: list[str] = []
    if not re.search(r"^      preview: \[\]$", text, re.M):
        found.append("the chart's `preview` surface is not empty")
    if "factory-api." in text or "{name: api," in text:
        found.append("the chart's manifest still declares the API's own Service")
    return found


def standin_problems(text: str) -> list[str]:
    found: list[str] = []
    if _literal(text, "EVIDENCE_UNREACHED") != {
        "secrets_routed": {"openbao": "unreachable:timed_out"}
    }:
        found.append(f"the chart evidence pins {_literal(text, 'EVIDENCE_UNREACHED')}")
    for needle, what in (
        ('ctx.load_cert_chain("/etc/stub-tls/tls.crt", "/etc/stub-tls/tls.key")', "a TLS server"),
        ("server.socket = ctx.wrap_socket(server.socket, server_side=True)", "TLS on the socket"),
        ("threading.Thread(target=tls, args=(4000,), daemon=True).start()", "TLS on 4000"),
        ("          tls(9443)\n", "TLS on 9443"),
        ("self.send_response(404)", "an HTTP answer"),
        ('["DNS:sovra-idp-stub", "DNS:sovra-litellm-stub"]', "a certificate for both names"),
        ('proof_cert(\n        ca,\n        "node",', "the upload store signed by the same CA"),
        ("extra = stub_values(start_stub(ca), start_upload_store(ca))", "one CA for both"),
    ):
        if text.count(needle) != 1:
            found.append(f"the stand-in lacks {what}")
    if "c.recv(65536)" in text:
        found.append("the plain TCP stub is back")
    return found


def map_problems(text: str) -> list[str]:
    found: list[str] = []
    if (
        text.count(
            "symbol: preview_fetch, transports: [guarded_fetch_in_boundary], route: boundary, "
            "surface: source, flow: F06"
        )
        != 1
    ):
        found.append("the map's preview call site is not on `source`")
    if not re.search(
        r"^  F06: \{category: source, from: api, to: datasrc, surface: source,", text, re.M
    ):
        found.append("flow F06 is not on `source`")
    return found


def sweep_problems(text: str) -> list[str]:
    row = '    (\n        "source",\n        "S3/MinIO metadata preview",\n'
    return [] if text.count(row) == 1 else ["the sweep's S3/MinIO row is not on `source`"]


def compact_problems(manifest: str, placement: str, compose: str) -> list[str]:
    import yaml

    found: list[str] = []
    try:
        declared = json.loads(manifest)["surfaces"]["secrets"]
    except (ValueError, KeyError, TypeError):
        declared = None
    if declared != []:
        found.append(f"the compact manifest declares {declared!r} on `secrets`")
    if _literal(placement, "EVIDENCE_UNREACHED") != {}:
        found.append(f"the compact evidence pins {_literal(placement, 'EVIDENCE_UNREACHED')}")
    services = yaml.safe_load(compose)["services"]
    on_secrets = sorted(
        n for n, svc in services.items() if "secrets" in (svc.get("networks") or [])
    )
    if on_secrets != ["openbao"]:
        found.append(f"the `secrets` network holds {on_secrets}")
    if "SOVRA_OPENBAO_ADDR" in compose:
        found.append("a compact service is given an OpenBao address")
    return found


def problems(texts: dict[str, str]) -> list[str]:
    return [
        *compact_problems(texts["manifest"], texts["placement"], texts["compose"]),
        *preview_problems(texts["preview"]),
        *chart_problems(texts["chart"]),
        *local_problems(texts["local"], texts["map"]),
        *standin_problems(texts["production"]),
        *map_problems(texts["map"]),
        *sweep_problems(texts["sweep"]),
    ]


FAULTS: list[tuple[str, str, str, str]] = [
    (
        "local",
        "the local stack declares the API on `preview` again",
        r"  preview: \[\]\n",
        "  preview:\n    - {name: api, scheme: http, host: 127.0.0.1, port: 8080,"
        " network: 127.0.0.1/32}\n",
    ),
    (
        "map",
        "the map lists the API on `preview` again",
        r"preview: \{category: data, effect_surface: data, crosses: content, trust_boundary: TB1, "
        r"endpoints: \[\]\}",
        "preview: {category: data, effect_surface: data, crosses: content, trust_boundary: TB1,"
        " endpoints: [api]}",
    ),
    (
        "manifest",
        "OpenBao declared on `secrets` again",
        r'"secrets": \[\],',
        '"secrets": [{"name": "openbao", "scheme": "http", "host": "openbao", "port": 8200,'
        ' "network": "10.231.4.0/24"}],',
    ),
    (
        "placement",
        "the compact evidence pins OpenBao unreached again",
        r"EVIDENCE_UNREACHED: dict\[str, dict\[str, str\]\] = \{\}",
        'EVIDENCE_UNREACHED = {"secrets_routed": {"openbao": "unreachable:name_not_resolved"}}',
    ),
    (
        "compose",
        "the API joins the `secrets` network",
        r"networks: \[edge, data, control, upload\]",
        "networks: [edge, data, control, upload, secrets]",
    ),
    (
        "compose",
        "the API given an OpenBao address",
        # FTF-R008-P3c: the upload sweeper sets the same CA file, so the API's own line before it.
        r"      SOVRA_UPLOAD_S3_REGION: us-east-1\n"
        r"      SOVRA_UPLOAD_CA_FILE: /etc/sovra/upload-ca/ca\.pem\n",
        "      SOVRA_UPLOAD_S3_REGION: us-east-1\n"
        "      SOVRA_UPLOAD_CA_FILE: /etc/sovra/upload-ca/ca.pem\n"
        "      SOVRA_OPENBAO_ADDR: http://openbao:8200\n",
    ),
    (
        "preview",
        "the preview on `preview` again",
        r'SOURCE_SURFACE = "source"',
        'SOURCE_SURFACE = "preview"',
    ),
    ("preview", "the preview on `data`", r'SOURCE_SURFACE = "source"', 'SOURCE_SURFACE = "data"'),
    (
        "preview",
        "preview_fetch handing the boundary a literal surface",
        r"surface=SOURCE_SURFACE, \*\*kwargs\)",
        'surface="preview", **kwargs)',
    ),
    (
        "chart",
        "the API's own Service declared on `preview` again",
        r"      preview: \[\]\n",
        "      preview:\n        - {name: api, scheme: https, host: factory-api.x, port: 8443,"
        " network: 10.96.0.0/12}\n",
    ),
    (
        "production",
        "the identity provider pinned unreached again",
        r'    "secrets_routed": \{"openbao": "unreachable:timed_out"\},\n',
        '    "secrets_routed": {"openbao": "unreachable:timed_out"},\n'
        '    "identity_routed": {"identity-provider": "unreachable:tls_other"},\n',
    ),
    (
        "production",
        "OpenBao's L05 pin dropped",
        r'    "secrets_routed": \{"openbao": "unreachable:timed_out"\},\n',
        "",
    ),
    (
        "production",
        "the gateway stand-in plain TCP",
        r"threading\.Thread\(target=tls, args=\(4000,\)",
        "threading.Thread(target=plain, args=(4000,)",
    ),
    ("production", "no HTTP answer", r"self\.send_response\(404\)", "pass"),
    (
        "production",
        "the stub's certificate missing the gateway's name",
        r', "DNS:sovra-litellm-stub"\]',
        "]",
    ),
    (
        "map",
        "the map's preview call site on `preview`",
        r"route: boundary, surface: source, flow: F06",
        "route: boundary, surface: preview, flow: F06",
    ),
    (
        "map",
        "flow F06 on `preview`",
        r"to: datasrc, surface: source, trust_boundary: TB3, crosses: content, summary: \"S3",
        'to: datasrc, surface: preview, trust_boundary: TB3, crosses: content, summary: "S3',
    ),
    (
        "sweep",
        "the sweep's S3/MinIO row on `preview`",
        r'        "source",\n        "S3/MinIO metadata preview",',
        '        "preview",\n        "S3/MinIO metadata preview",',
    ),
]


def called_surface() -> list[str]:
    """Call preview_fetch with the boundary function replaced by a recorder: the surface it
    hands the boundary, as the code really runs."""
    from app.datasets import s3_minio_source_validation_metadata_preview as preview

    seen: list[str] = []
    real = preview.guarded_fetch_in_boundary

    def recorder(url: str, policy: Any, *, surface: str, **kwargs: Any) -> Any:
        seen.append(surface)
        return None

    preview.guarded_fetch_in_boundary = recorder
    try:
        preview.preview_fetch("https://source.example.internal/bucket", object())  # type: ignore[arg-type]
    finally:
        preview.guarded_fetch_in_boundary = real
    return seen


def main() -> int:
    texts = {
        "preview": PREVIEW.read_text(encoding="utf-8"),
        "chart": BOUNDARY_TEMPLATE.read_text(encoding="utf-8"),
        "production": PRODUCTION.read_text(encoding="utf-8"),
        "map": MAP.read_text(encoding="utf-8"),
        "sweep": SWEEP.read_text(encoding="utf-8"),
        "manifest": COMPACT_MANIFEST.read_text(encoding="utf-8"),
        "local": LOCAL_STACK.read_text(encoding="utf-8"),
        "placement": PLACEMENT.read_text(encoding="utf-8"),
        "compose": COMPOSE.read_text(encoding="utf-8"),
    }
    seen = called_surface()
    check(
        "FTF-H027P3C3B-PREVIEW",
        f"preview_fetch hands the boundary `source`, once ({seen})",
        seen == ["source"],
    )
    for cid, found in (
        (
            "FTF-H027P3C3B-PREVIEW",
            preview_problems(texts["preview"]) + sweep_problems(texts["sweep"]),
        ),
        (
            "FTF-H027P3C3B-CHART",
            chart_problems(texts["chart"]) + local_problems(texts["local"], texts["map"]),
        ),
        ("FTF-H027P3C3B-STANDIN", standin_problems(texts["production"])),
        ("FTF-H027P3C3B-MAP", map_problems(texts["map"])),
        (
            "FTF-H027P3C3B-COMPACT",
            compact_problems(texts["manifest"], texts["placement"], texts["compose"]),
        ),
    ):
        check(cid, f"as ruled ({found})", not found)
    for which, description, pattern, replacement in FAULTS:
        mutated, count = re.subn(pattern, replacement, texts[which])
        reported = problems({**texts, which: mutated}) if count == 1 else []
        check(
            "FTF-H027P3C3B-FAULT",
            f"fault -> RED: {description} ({count} match; {reported[:1]})",
            count == 1 and bool(reported),
        )
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P3c-3b: {len(FAILURES)} failure(s)")
        return 1
    print(f"FTF-H027-P3c-3b: all checks passed ({len(FAULTS)} faults RED)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
