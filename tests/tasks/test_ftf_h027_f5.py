#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-H027-F5 -- no Temporal dead-letter queue, UI or archival export ships; the FTF-1601 backup
tool backs up the Temporal databases (H027 C11; §12, §48; ruling 2026-12-17).

The exclusion is enumerated, never a fixed allow-list of names: every shipped placement's services,
workloads and images are read from the files that ship them and pinned, so a NEW service, workload,
image or inventory entry is RED here until it is reviewed into these pins.

  X1 the compact placement (infra/internal/compose.yaml): every service with its image repository.
  X2 the chart (infra/internal/helm): every template's workload kinds, and every image in
     values.yaml `images`.
  X3 both dependency inventories: every entry id.
  X4 no Temporal UI image (temporalio/ui) and no service, workload, image or inventory entry named
     for a Temporal UI, archival store or dead-letter queue, in any compose file, the chart or an
     inventory.
  X5 no archival, dead-letter-queue or history-export setting in any shipped infra file (compose
     files, chart templates and files, Temporal start and schema scripts, inventories).
  X6 both Temporal start scripts carry the same block that turns the pinned image's cluster archival
     (history and visibility) off -- the image's template hash, the anchored edit of exactly its
     two state lines and the hash of the result -- and call it where the template is rendered.
  X7 that block fails closed: on a template that is not the pinned image's it stops the start and
     changes nothing.
  B1 the FTF-1601 tool reads a database without Alembic (Temporal's): it asks whether
     alembic_version exists first and records no revision, instead of failing the query (the
     relation was named unconditionally before FTF-H027-F5, so the tool could not back up the
     Temporal databases). An Alembic database still records its revision.

The live proof of the backups (both Temporal databases dumped by the FTF-1601 tool, the dumps
inspected for canaries and restored) is tests/integration/test_ftf_h027_f5_temporal_backup.py
(CI job temporal-history-integration).

Run as CI does: python3 tests/tasks/test_ftf_h027_f5.py
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
INFRA = ROOT / "infra"
CID = "FTF-H027-F5"
FAILURES: list[str] = []
CHECKS = [0]

COMPACT_SERVICES = {
    "argilla-server": "argilla/argilla-server",
    "argilla-worker": "argilla/argilla-server",
    "evaluation-worker": "build",
    "factory-api": "build",
    "factory-buckets": "build",
    "factory-migrate": "build",
    "factory-web": "build",
    "mlflow": "build",
    "mlflow-bucket": "build",
    "openbao": "build",
    "opensearch": "opensearchproject/opensearch",
    "opensearch-tls-volume": "opensearchproject/opensearch",
    "orphan-sweeper": "build",
    "postgres": "postgres",
    "redis": "redis",
    "seaweedfs-factory": "chrislusf/seaweedfs",
    "seaweedfs-mlflow": "chrislusf/seaweedfs",
    "seaweedfs-tls": "python",
    "seaweedfs-upload": "chrislusf/seaweedfs",
    "temporal": "temporalio/server",
    "temporal-schema": "temporalio/admin-tools",
    "temporal-tls": "python",
    "training-worker": "build",
    "upload-bucket": "build",
    "vllm": "vllm/vllm-openai",
}
CHART_WORKLOADS = {
    "argilla.yaml": ["Deployment"],
    "factory.yaml": ["Deployment", "Deployment", "Job", "Job", "Job"],
    "mlflow.yaml": ["Deployment", "Job"],
    "openbao.yaml": ["StatefulSet"],
    "opensearch.yaml": ["StatefulSet"],
    "redis.yaml": ["Deployment"],
    "standin-objectstore.yaml": ["StatefulSet"],
    "standin-postgres.yaml": ["StatefulSet"],
    "temporal.yaml": ["Deployment", "Job"],
    "worker-probe.yaml": ["Job"],
    "workers.yaml": ["Deployment", "PodTemplate"],
}
CHART_IMAGES = {
    "argilla": "argilla/argilla-server",
    "factory": "sovra-internal-factory-api",
    "mlflow": "sovra-internal-mlflow",
    "openbao": "sovra-internal-openbao",
    "opensearch": "opensearchproject/opensearch",
    "postgres": "postgres",
    "redis": "redis",
    "seaweedfs": "chrislusf/seaweedfs",
    "temporal": "temporalio/server",
    "temporalAdminTools": "temporalio/admin-tools",
    "web": "sovra-internal-factory-web",
}
INVENTORY_IDS = {
    "infra/internal/dependency-inventory.yaml": {
        "argilla", "axolotl", "evaluation-worker", "factory-api", "factory-buckets",
        "factory-migrate", "factory-web", "identity-provider", "image-mirror", "inspect-ai",
        "internal-dns", "litellm", "mlflow", "mlflow-bucket", "model-mirror", "observability",
        "openbao", "opensearch", "opensearch-tls-volume", "organization-ca", "orphan-sweeper",
        "package-mirror", "postgres", "redis", "seaweedfs-factory", "seaweedfs-mlflow",
        "seaweedfs-tls", "seaweedfs-upload", "temporal", "temporal-schema", "temporal-tls",
        "time-source", "training-worker", "upload-bucket", "vllm",
    },
    "infra/internal/helm/dependency-inventory.yaml": {
        "argilla", "axolotl", "cluster-dns", "evaluation-worker", "factory-api", "factory-buckets",
        "factory-migrate", "factory-web", "identity-provider", "image-mirror", "inspect-ai",
        "litellm", "mlflow", "model-mirror", "object-store-factory", "object-store-mlflow",
        "object-store-upload", "observability", "openbao", "opensearch", "organization-ca",
        "orphan-sweeper", "package-mirror", "postgres", "redis", "temporal", "time-source",
        "training-worker", "upload-bucket", "vllm",
    },
}  # fmt: skip
# A name or image that is a Temporal UI, an archival store or a dead-letter queue.
FORBIDDEN_NAME = re.compile(r"temporalio/ui|temporal[-_]?ui|archiv|dlq|dead[-_ ]?letter", re.I)
# A setting that turns on archival, a dead-letter queue or a history export.
FORBIDDEN_SETTING = re.compile(
    r"archival|ARCHIVAL|\bdlq\b|DLQ|dead[-_ ]?letter|history[-_ ]?export|TEMPORAL_UI|temporalio/ui",
)
# FTF-H027-F5 (A): both Temporal start scripts turn the pinned image's cluster archival off.
START_SCRIPTS = {
    "infra/internal/temporal/start.sh": "disable_archival /etc/temporal/config\nexec /etc/temporal/entrypoint.sh",
    "infra/internal/helm/files/temporal/start.sh": (
        "\tcp -R /etc/temporal/config/. /sovra-config/\n\tdisable_archival /sovra-config\n\texit 0"
    ),
}
DISABLE_HEADER = """# FTF-H027-F5 (Control-plane ruling 2026-12-18): no Temporal archival ships. The pinned image's
# config template turns cluster archival (history and visibility, a filestore provider) on; only the
# namespace defaults are off, so one namespace API call could archive histories to the container's
# disk. Cluster archival is turned off (the edit below) before the entrypoint renders the
# template. A template that is not the pinned image's, or an edit that does not give the expected
# result, stops the start (fails closed). tests/tasks/test_ftf_h027_f5.py pins this.
"""
# sha256 of the pinned temporalio/server 1.24.2 image's config_template.yaml, and of the same file
# with exactly its two cluster archival state lines set to "disabled" (namespace defaults unchanged:
# already "disabled"), both read from the image.
TEMPLATE_SHA256 = "80419b23c3f12a0b62c4b00e2b25644015d711e233481c19a140b7ba33846fe3"
DISABLED_SHA256 = "717887c36e7b618f171f045da6b0d46193fae8b338dc9e1c01a375f0cbcdb3ac"
DISABLE_BLOCK = (ROOT / "infra/internal/temporal/start.sh").read_text(encoding="utf-8").split(
    DISABLE_HEADER, 1
)[-1].split("\n}\n", 1)[0] + "\n}\n"
# The edit: both cluster states disabled, both enableRead false, the two filestore provider blocks
# and the two namespace-default URIs removed -- what Temporal's validator requires of a disabled
# config (it refuses the server's start otherwise, CI run of #1455 at bdafb181).
ARCHIVAL_OFF_PROGRAM = '# Temporal accepts a disabled archival config only with enableRead false, no provider, and no\n# namespace-default URI (its own validator refuses anything else at start), so the edit is exactly:\n# both cluster states disabled, both enableRead false, the two filestore provider blocks and the two\n# namespace-default URIs removed. Nothing outside the archival and namespaceDefaults blocks changes.\nTEMPORAL_ARCHIVAL_OFF=\'/^archival:$/,/^namespaceDefaults:$/ {\ns/^    state: "enabled"$/    state: "disabled"/\ns/^    enableRead: true$/    enableRead: false/\n/^    provider:$/d\n/^      filestore:$/d\n/^        fileMode: "0666"$/d\n/^        dirMode: "0766"$/d\n }\n/^namespaceDefaults:$/,/^$/ {\n/^      URI: "file:\\/\\/\\/tmp\\/temporal_archival\\/development"$/d\n/^      URI: "file:\\/\\/\\/tmp\\/temporal_vis_archival\\/development"$/d\n }\'\n'
# Files a shipped placement is made of (scanned for settings).
SHIPPED_GLOBS = (
    "infra/internal/compose.yaml",
    "infra/internal/temporal/*",
    "infra/internal/helm/templates/*",
    "infra/internal/helm/files/**/*",
    "infra/internal/helm/values.yaml",
    "infra/internal/dependency-inventory.yaml",
    "infra/internal/helm/dependency-inventory.yaml",
)


def check(check_id: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {check_id} {description}")


def compose_services(path: Path) -> dict[str, str]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {
        name: str(spec.get("image") or "build").split("@")[0].split(":")[0]
        for name, spec in (doc.get("services") or {}).items()
    }


def chart_workloads(templates: Path) -> dict[str, list[str]]:
    kinds = re.compile(
        r"(?m)^kind:\s*(Deployment|StatefulSet|DaemonSet|Job|CronJob|Pod|PodTemplate|ReplicaSet)\s*$"
    )
    found: dict[str, list[str]] = {}
    for template in sorted(templates.glob("*")):
        workload = sorted(kinds.findall(template.read_text(encoding="utf-8")))
        if workload:
            found[template.name] = workload
    return found


def chart_images(values: Path) -> dict[str, str]:
    images = (yaml.safe_load(values.read_text(encoding="utf-8")) or {}).get("images") or {}
    out: dict[str, str] = {}
    for key, value in images.items():
        if isinstance(value, dict) and "repository" in value:
            out[key] = str(value["repository"])
        elif isinstance(value, str) and "/" in value or isinstance(value, str) and "@" in value:
            out[key] = value.split("@")[0].split(":")[0]
    return out


def inventory_ids(path: Path) -> set[str]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {str(e.get("id")) for e in doc.get("entries") or [] if isinstance(e, dict)}


def shipped_files() -> list[Path]:
    files: set[Path] = set()
    for pattern in SHIPPED_GLOBS:
        files.update(p for p in ROOT.glob(pattern) if p.is_file())
    return sorted(files)


def part_x() -> None:
    compact = compose_services(INFRA / "internal" / "compose.yaml")
    check(
        "X1",
        f"the compact placement's services and images are the reviewed set (new: {sorted(set(compact.items()) - set(COMPACT_SERVICES.items()))}; gone: {sorted(set(COMPACT_SERVICES.items()) - set(compact.items()))})",
        compact == COMPACT_SERVICES,
    )
    workloads = chart_workloads(INFRA / "internal" / "helm" / "templates")
    check(
        "X2",
        f"the chart's workloads are the reviewed set ({ {k: v for k, v in workloads.items() if CHART_WORKLOADS.get(k) != v} })",
        workloads == CHART_WORKLOADS,
    )
    images = chart_images(INFRA / "internal" / "helm" / "values.yaml")
    check(
        "X2",
        f"the chart's images are the reviewed set (new or changed: { {k: v for k, v in images.items() if CHART_IMAGES.get(k) != v} })",
        images == CHART_IMAGES,
    )
    for rel, expected in INVENTORY_IDS.items():
        ids = inventory_ids(ROOT / rel)
        check(
            "X3",
            f"{rel}: the inventory's entries are the reviewed set (new: {sorted(ids - expected)}; gone: {sorted(expected - ids)})",
            ids == expected,
        )
    every_compose = sorted(p for p in INFRA.rglob("*compose*.y*ml") if p.is_file())
    names: list[str] = []
    for path in every_compose:
        for service, image in compose_services(path).items():
            names += [f"{path.relative_to(ROOT)}:{service}", f"{path.relative_to(ROOT)}:{image}"]
    names += [f"chart:{k}" for k in workloads] + [f"chart:{v}" for v in images.values()]
    names += [f"{rel}:{i}" for rel in INVENTORY_IDS for i in inventory_ids(ROOT / rel)]
    bad = [n for n in names if FORBIDDEN_NAME.search(n.split(":", 1)[1])]
    check(
        "X4",
        f"no Temporal UI, archival store or dead-letter queue is a service, workload, image or inventory entry ({len(every_compose)} compose files, {len(names)} names; found {bad})",
        len(every_compose) >= 3 and not bad,
    )
    hits = []
    files = shipped_files()
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.relative_to(ROOT).as_posix() in START_SCRIPTS:
            # The only archival lines allowed: the block that turns archival OFF (pinned by X6).
            rel = path.relative_to(ROOT).as_posix()
            text = (
                text.replace(DISABLE_BLOCK, "")
                .replace(DISABLE_HEADER, "")
                .replace(START_SCRIPTS[rel], "")
            )
        for number, line in enumerate(text.splitlines(), 1):
            if FORBIDDEN_SETTING.search(line):
                hits.append(f"{path.relative_to(ROOT)}:{number}")
    check(
        "X5",
        f"no archival, dead-letter-queue or history-export setting in a shipped infra file ({len(files)} files; found {hits[:5]})",
        len(files) > 20 and not hits,
    )


def part_b() -> None:
    spec = importlib.util.spec_from_file_location(
        "ftf_1601_backup_f5", ROOT / "scripts" / "postgres_backup.py"
    )
    assert spec is not None and spec.loader is not None
    backup: Any = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = backup
    spec.loader.exec_module(backup)

    def run(answers: dict[str, list[list[str]]]) -> tuple[dict[str, object], list[str]]:
        """capture_metadata over a fake `psql`: each query answered by the first key it starts with
        (the rows exactly as `_psql_rows` returns them, a trailing empty line included)."""
        asked: list[str] = []

        def rows(dsn: str, sql: str, *, separator: str = "|") -> list[list[str]]:
            asked.append(sql)
            for prefix, answer in answers.items():
                if sql.startswith(prefix):
                    return answer
            raise backup.BackupError(f"unexpected query: {sql}")

        real = backup._psql_rows
        backup._psql_rows = rows
        try:
            return backup.capture_metadata("postgresql://x@h/db", database_name="db"), asked
        except Exception as error:  # noqa: BLE001
            return {"error": repr(error)}, asked
        finally:
            backup._psql_rows = real

    version, exists, revision = "SHOW server_version", "SELECT to_regclass(", "SELECT version_num"
    tables, forced = "SELECT tablename FROM pg_tables", "SELECT relname FROM pg_class"
    policies, roles = "SELECT tablename, policyname", "SELECT DISTINCT grantee"
    # S1: an Alembic database with every kind of row, and the empty rows psql's output carries.
    rich, asked = run(
        {
            version: [["16.4"]],
            exists: [["t"]],
            revision: [["0068_head"]],
            tables: [["executions"], ["history_node"], [""], []],
            forced: [["executions"], [""]],
            policies: [["executions", "tenant_isolation"], ["", ""], ["solo"]],
            roles: [["sovra_app"], [""]],
        }
    )
    check(
        "B1",
        f"an Alembic database: every field read, empty and short rows skipped ({rich})",
        rich
        == {
            "postgres_version": "16.4",
            "migration_head_revision": "0068_head",
            "tables": ["executions", "history_node"],
            "rls_forced_tables": ["executions"],
            "rls_policies": [{"table": "executions", "policy": "tenant_isolation"}],
            "roles": ["sovra_app"],
        }
        and asked[1].startswith("SELECT to_regclass('public.alembic_version') IS NOT NULL")
        and asked.count("SELECT version_num FROM alembic_version;") == 1,
    )
    # S2: a database without Alembic (Temporal's): the version table is never read; every empty
    # answer gives the empty field, never an error.
    bare, asked = run(
        {version: [[]], exists: [["f"]], tables: [[""]], forced: [], policies: [[""]], roles: []}
    )
    check(
        "B1",
        f"a database without Alembic: no revision and the version table never read; empty answers give empty fields ({bare})",
        bare
        == {
            "postgres_version": "unknown",
            "migration_head_revision": None,
            "tables": [],
            "rls_forced_tables": [],
            "rls_policies": [],
            "roles": [],
        }
        and not [q for q in asked if "FROM alembic_version" in q],
    )
    # S3: an Alembic table that exists with no row: no revision, never an error.
    empty, _ = run(
        {
            version: [],
            exists: [["t"]],
            revision: [],
            tables: [],
            forced: [],
            policies: [],
            roles: [],
        }
    )
    check(
        "B1",
        f"an alembic_version table with no row: no revision, no error ({empty})",
        empty.get("migration_head_revision", "missing") is None
        and empty.get("postgres_version") == "unknown",
    )


def part_a() -> None:
    import subprocess
    import tempfile

    expected = (
        f"TEMPORAL_TEMPLATE_SHA256={TEMPLATE_SHA256}\n"
        f"TEMPORAL_TEMPLATE_DISABLED_SHA256={DISABLED_SHA256}\n"
        + ARCHIVAL_OFF_PROGRAM
        + "disable_archival() {\n"
    )
    edit = '''sed "$TEMPORAL_ARCHIVAL_OFF" "$t" >"$t.sovra"'''
    check(
        "X6",
        f"the archival-off block is exactly the reviewed text (sha256 {hashlib.sha256(DISABLE_BLOCK.encode()).hexdigest()[:12]})",
        hashlib.sha256(DISABLE_BLOCK.encode()).hexdigest()
        == "460703d5e1f82fc3fb11657dc263bc195262fa8f00429da6de217922a6b3ba8d",
    )
    check(
        "X6",
        "the archival-off block names the pinned image's template hash and the result's, and runs exactly the reviewed edit inside the archival and namespaceDefaults blocks",
        DISABLE_BLOCK.startswith(expected)
        and DISABLE_BLOCK.count(edit) == 1
        and DISABLE_BLOCK.count("exit 1") == 2,
    )
    for rel, call in START_SCRIPTS.items():
        text = (ROOT / rel).read_text(encoding="utf-8")
        check(
            "X6",
            f"{rel}: the same archival-off block, exactly once",
            text.count(DISABLE_HEADER + DISABLE_BLOCK) == 1,
        )
        check(
            "X6",
            f"{rel}: it is called where the template is about to be rendered (before the entrypoint / right after the init copy)",
            text.count(call) == 1 and text.count("disable_archival ") == 1,
        )
        block = text.split(DISABLE_HEADER, 1)[-1].split("\n}\n", 1)[0] + "\n}\n"
        directory = Path(tempfile.mkdtemp(prefix="ftfh027f5-"))
        template = directory / "config_template.yaml"
        tampered = 'archival:\n  history:\n    state: "enabled"\n'
        template.write_text(tampered, encoding="utf-8")
        script = block + f'disable_archival "{directory}"\necho started\n'
        done = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30)
        check(
            "X7",
            f"{rel}'s block on a template that is not the pinned image's: stops (non-zero, nothing started), the template untouched ({done.returncode}, {done.stderr.strip()[:80]})",
            done.returncode != 0
            and "started" not in done.stdout
            and template.read_text(encoding="utf-8") == tampered
            and not (directory / "config_template.yaml.sovra").exists(),
        )
        template.unlink()
        directory.rmdir()


def main() -> None:
    part_x()
    part_a()
    part_b()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} of {CHECKS[0]} {CID} check(s) failed")
        sys.exit(1)
    print(
        f"{CID} no Temporal DLQ, UI or archival ships; the backup tool reads Temporal's databases: all {CHECKS[0]} checks passed"
    )


if __name__ == "__main__":
    main()
