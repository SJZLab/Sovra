# ruff: noqa: E501 -- fault tables keep one fault per line
"""FTF-R008-P3b -- the operator's OpenBao snapshot script (infra/internal/openbao/snapshot.sh, the
same file in the chart's files/openbao): its static rules, its faults, and the live scenario both
placements run (compose P18 in test_internal_placement.py, chart L25 in test_internal_production.py)
and tests/tasks/test_ftf_r008_p3b.py runs against throwaway OpenBao containers.

Route (A), Control plane 2026-12-16: `restore` rolls back a running cluster and never passes
-force (OpenBao's own HTTP 400 is the typed OTHER_CLUSTER refusal); `rebuild` is the only -force
path, only onto a fresh, empty cluster (uninitialised, or initialised with default mounts only, no
secret, a tiny raft index), only for the operator-named cluster id, and is checked after: sealed,
then unsealed by the ORIGINAL key into the sidecar's cluster id.

OpenBao 2.0, measured live: a snapshot sealed by another cluster's unseal keys is refused without
-force with HTTP 400 (OTHER_CLUSTER_TEXT); so is the original cluster's own snapshot on a node
whose storage was lost and re-initialised (new keys), which is why lost storage needs `rebuild`.
After a forced restore the node is sealed and only the snapshot's cluster's key unseals it.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = ROOT / "infra/internal/openbao/snapshot.sh"
CHART_SCRIPT = ROOT / "infra/internal/helm/files/openbao/snapshot.sh"
# OpenBao 2.0's refusal of a snapshot sealed by another cluster's keys (HTTP 400), measured live.
OTHER_CLUSTER_TEXT = "could not verify hash file, possibly the snapshot is using a different set of unseal keys; use the snapshot-force API to bypass this check"
EXIT = {
    "USAGE": 2,
    "STALE": 3,
    "WRONG_INDEX": 4,
    "OTHER_CLUSTER": 5,
    "CLUSTER_MISMATCH": 6,
    "NOT_FRESH": 7,
    "POSTCHECK": 8,
    "FILE": 9,
    "BAO": 10,
}
# The script's checks, each one line the faults below replace.
FORCE_FREE_RESTORE = (
    'INNER_RESTORE="${INNER_TOKEN}exec bao operator raft snapshot restore /dev/stdin"'
)
FORCED_REBUILD = 'rc = subprocess.call(["bao", "operator", "raft", "snapshot", "restore", "-force", "/dev/stdin"], env=env)'
STALE_CHECK = 'if [ "$s_index" -lt "$newest" ]; then # STALE-CHECK'
OLDER_CHECK = 'if [ "$older" != "$s_index" ]; then # RESTORE-OLDER-CHECK'
CLUSTER_CHECK = 'if [ "$s_cluster" != "$want" ]; then # CLUSTER-ID-CHECK'
FRESH_CHECK = "if found or index > limit:  # FRESHNESS-CHECK"
SAVE_MODE = 'chmod 600 "$snap" "$meta"'
PRIVATE_SNAP = 'private "$snap" 0600 || refuse $EXIT_FILE FILE'
PRIVATE_META = 'private "$meta" 0600 || refuse $EXIT_FILE FILE'
PRIVATE_DIR = 'private "$DIR" 0700 || refuse $EXIT_FILE FILE'
# Round 1 of the pre-review (B1, A1-A3): every remaining check is one line a fault replaces.
ACCESSOR_CHECK = 'tokens = ["%d other token(s), each with its own cubbyhole" % len(others)] if others else []  # ACCESSOR-CHECK'
ACCESSOR_LIST = 'call("LIST", "/v1/auth/token/accessors", token=token)'
STORED_FOUND = ") + stored + tokens\n"
FRESH_INDEX = "FRESH_INDEX_MAX=30\n"
UNINIT_TOKEN = 'stop("NOT_FRESH", "the target is uninitialised but a token was given", 7)  # UNINIT-TOKEN-CHECK'
INDEX_DIGITS = """case $s_index in '' | *[!0-9]*) refuse $EXIT_FILE FILE "$meta names no numeric raft index" ;; esac"""
SHA_CHECK = '[ "$(digest "$snap")" = "$(field sha256 "$meta")" ] || refuse $EXIT_FILE FILE'
ARCHIVE_INDEX = '[ "$(meta_index "$snap")" = "$s_index" ] || refuse $EXIT_FILE FILE'
IN_DIR = '[ "$(cd "$(dirname "$snap")" && pwd -P)" = "$(cd "$DIR" && pwd -P)" ] ||'
RESTORE_POST = '[ "$st_sealed" = false ] && [ "$st_cluster_id" = "$s_cluster" ] ||'
NEWEST_FILTER = '[ "$(field cluster_id "$m")" = "$1" ] || continue'
SAVE_RC = 'if [ $rc -ne 0 ] || [ -z "$index" ]; then'
MV_CHECK = '\tmv "$partial" "$snap" || {\n\t\trm -f "$partial"\n\t\trefuse $EXIT_FILE FILE "cannot move the snapshot into $DIR"\n\t}\n'
SIDECAR_CHECK = '\t} >"$meta" || {\n\t\trm -f "$snap" "$meta"\n\t\trefuse $EXIT_FILE FILE "cannot write the sidecar $meta"\n\t}\n'
# The only reads of a snapshot's bytes: streamed into the OpenBao container, hashed, or its
# meta.json (metadata) listed from the archive. Nothing else touches "$snap" or "$partial".
SNAPSHOT_READS = (
    '{ { printf \'%s\\n\' "$tok"; cat; } <"$snap" | bao_exec sh -c "$INNER_RESTORE" >/dev/null; }',
    '{ printf \'%s\\n%s\\n\' "$keys" "$fresh"; cat; } <"$snap" | bao_exec python3 -c "$PY_REBUILD"',
)
PRINTERS = re.compile(
    r"\b(cat|tee|head|tail|od|xxd|hexdump|base64|strings|less|more|dd|cp|scp|curl|nc)\b[^|;&\n]*\"\$(snap|partial)\""
)
TOKENISH = re.compile(rb"\b(s|hvs|b)\.[A-Za-z0-9]{20,}")


def script_block(text: str, name: str) -> str:
    """The body of the shell variable `name='...'` (an embedded Python program)."""
    start = text.index(f"\n{name}='\n") + len(name) + 4
    return text[start : text.index("\n'\n", start)]


def script_findings(text: str, tag: str) -> list[str]:
    """The script's static rules; each is a line of the route (A) ruling or of P3b's file rules."""
    from script_argv import argv_secret_findings

    out: list[str] = []

    def need(ok: object, what: str) -> None:
        if not ok:
            out.append(f"{tag}: {what}")

    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    try:
        rebuild = script_block(text, "PY_REBUILD")
    except ValueError:
        return [f"{tag}: no snapshot script with its rebuild program"]
    need(
        text.count(FORCE_FREE_RESTORE) == 1,
        "restore calls bao operator raft snapshot restore WITHOUT -force",
    )
    need(
        code.count("-force") == text.count(FORCED_REBUILD) == rebuild.count(FORCED_REBUILD) == 1
        and "snapshot-force" not in code.replace(OTHER_CLUSTER_TEXT, ""),
        "-force appears exactly once, in rebuild's restore (no snapshot-force API call)",
    )
    need(
        text.count(STALE_CHECK) == 1
        and text.count("refuse $EXIT_STALE STALE") == 1
        and text.index(STALE_CHECK) < text.index("refuse $EXIT_STALE STALE"),
        "a snapshot that is not the newest for its cluster is refused (STALE)",
    )
    need(
        text.count(OLDER_CHECK) == 1 and text.count("refuse $EXIT_WRONG_INDEX WRONG_INDEX") == 1,
        "--restore-older must name the snapshot's exact recorded index (WRONG_INDEX)",
    )
    need(
        'oplog "operator chose an older snapshot:' in text,
        "an older restore is written to the operator log",
    )
    need(
        text.count('check_stale "$older"') == 2,
        "both restore and rebuild run the stale check",
    )
    need(
        text.count(CLUSTER_CHECK) == 1 and "refuse $EXIT_CLUSTER_MISMATCH CLUSTER_MISMATCH" in text,
        "rebuild refuses a sidecar cluster id that is not the operator-named one",
    )
    need(
        rebuild.count(FRESH_CHECK) == 1
        and '{"cubbyhole/", "identity/", "sys/"}' in rebuild
        and '{"token/"}' in rebuild
        and '{"default", "root"}' in rebuild
        and rebuild.index(FRESH_CHECK) < rebuild.index(FORCED_REBUILD),
        "rebuild refuses, before -force, a target with any non-default mount, auth, policy, stored secret or raft history",
    )
    need(
        'sealed = wait(lambda s: s["sealed"])' in rebuild
        and '"/v1/sys/unseal", {"key": key}' in rebuild
        and '[ "$got" = "$s_cluster" ]' in text,
        "rebuild is checked after: sealed, then unsealed by the original key into the sidecar's cluster id",
    )
    for line, what in (
        (
            ACCESSOR_CHECK,
            "rebuild refuses a target where any token but the presented one exists (each has its own cubbyhole)",
        ),
        (ACCESSOR_LIST, "rebuild lists every token accessor"),
        (
            STORED_FOUND,
            "rebuild refuses a target with an entry in the presented token's cubbyhole or in identity",
        ),
        (FRESH_INDEX, "the fresh raft index bound is the measured 29 plus a margin of 1"),
        (UNINIT_TOKEN, "rebuild refuses an uninitialised target that was handed a token"),
        (
            INDEX_DIGITS,
            "a sidecar raft index that is not a number is refused (the stale check never fails open)",
        ),
        (SHA_CHECK, "a snapshot that does not match its sidecar's sha256 is refused"),
        (ARCHIVE_INDEX, "a sidecar index that is not the archive's own is refused"),
        (IN_DIR, "a snapshot outside the snapshot directory is refused"),
        (RESTORE_POST, "restore is checked after: unsealed, the sidecar's cluster id"),
        (NEWEST_FILTER, "the newest index is read for the snapshot's own cluster only"),
        (SAVE_RC, "a failed bao save never writes a snapshot"),
        (MV_CHECK, "save refuses when the snapshot cannot be moved into place"),
        (SIDECAR_CHECK, "save refuses when the sidecar cannot be written"),
    ):
        need(text.count(line) == 1, what)
    need(
        "umask 077" in text
        and text.count(SAVE_MODE) == 1
        and PRIVATE_SNAP in text
        and PRIVATE_META in text
        and PRIVATE_DIR in text
        and 'chmod 700 "$DIR"' in text,
        "snapshots and sidecars are 0600 in a 0700 directory, and anything else is refused",
    )
    need(
        not re.search(r"set\s+-[a-z]*x|^#!.*\s-[a-z]*x", text, re.M),
        "no shell trace (it would print the token)",
    )
    reads = [line.strip() for line in text.splitlines() if '"$snap"' in line and "<" in line]
    printers = [m.group(0) for m in PRINTERS.finditer(code)]
    need(
        not printers
        and all(r in text for r in SNAPSHOT_READS)
        and sum('<"$snap"' in r for r in reads) == len(SNAPSHOT_READS),
        f"a snapshot's bytes only stream into OpenBao (never printed, copied or uploaded): {printers}",
    )
    bare_cats = [line.strip() for line in code.splitlines() if re.search(r"\bcat\b", line)]
    need(
        all('<"$snap" | bao_exec' in line for line in bare_cats),
        f"every cat is the snapshot streamed into the OpenBao container: {bare_cats}",
    )
    secret_lines = [
        line.strip()
        for line in code.splitlines()
        if re.search(r"\$\{?(tok|keys|fresh)\b", line) or "BAO_TOKEN=" in line
    ]
    allowed = (
        "tok=$BAO_TOKEN",
        '[ -n "$tok" ] ||',
        '[ -n "$keys" ] ||',
        "INNER_TOKEN='IFS= read -r BAO_TOKEN; export BAO_TOKEN; '",
        'printf \'%s\\n\' "$tok" | bao_exec sh -c "$INNER_SAVE" >"$partial"',
        *SNAPSHOT_READS,
        'if [ -n "${BAO_TOKEN:-}" ]; then',
        "env = dict(os.environ, BAO_TOKEN=token)",
    )
    need(
        all(any(line.startswith(a) or a in line for a in allowed) for line in secret_lines)
        and "env = dict(os.environ, BAO_TOKEN=token)" in rebuild,
        f"tokens and keys only from stdin or BAO_TOKEN, only into the container's stdin or environment: {[x for x in secret_lines if not any(x.startswith(a) or a in x for a in allowed)]}",
    )
    said = re.findall(r"^\s*say\((.*)\)", rebuild, re.M)
    need(
        not any(
            re.search(r"\b(token|material|key|original|env)\b", re.sub(r'"[^"]*"', '""', s))
            for s in said
        )
        and not re.search(r"(?<![a-z])open\(", rebuild)
        and "print(" not in rebuild.replace('print("%s=%s" % (key, value), flush=True)', ""),
        "the throwaway init key and token are never printed or written (rebuild says only states)",
    )
    need(
        "operator unseal" not in code and 'X-Vault-Token", token)' in rebuild,
        "no unseal key or token on a command line",
    )
    found = argv_secret_findings("snapshot.sh", text)
    need(not found, f"no secret on a command line (S18/R13 rules): {found}")
    return out


def copies_findings(tag: str) -> list[str]:
    a, b = SCRIPT.read_bytes(), CHART_SCRIPT.read_bytes()
    out = (
        []
        if a == b
        else [f"{tag}: the chart's files/openbao/snapshot.sh is not the compact script"]
    )
    for path in (SCRIPT, CHART_SCRIPT):
        if not os.access(path, os.X_OK):
            out.append(f"{tag}: {path.relative_to(ROOT)} is not executable")
    return out


# Where a snapshot lives: the operator's private directory (the default), and the live proofs'
# own temporary directories (outside the checkout).
SNAPSHOT_SAMPLES = (
    "/root/.sovra/openbao-snapshots/openbao-0a-35-20261216T000000Z-1.snap",
    "/home/runner/.sovra/openbao-snapshots/openbao-0a-35-20261216T000000Z-1.snap.meta",
    "/tmp/sovra-openbao-snapshots-x/openbao-0a-35-20261216T000000Z-1.snap",
    "openbao-0a-35-20261216T000000Z-1.snap",
    ".sovra/openbao-snapshots/operator.log",
)


def ci_artifact_findings(ci_text: str, tag: str) -> list[str]:
    """No upload-artifact path in ci.yml can match a snapshot, a sidecar or the operator log: every
    path is a file under reports/ and none names a snapshot."""
    out = []
    doc = yaml.safe_load(ci_text)
    for job_name, job in (doc.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            if not str(step.get("uses", "")).startswith("actions/upload-artifact"):
                continue
            for pattern in str((step.get("with") or {}).get("path", "")).split("\n"):
                pattern = pattern.strip()
                if not pattern:
                    continue
                hit = [
                    s
                    for s in SNAPSHOT_SAMPLES
                    if fnmatch.fnmatch(s, pattern) or fnmatch.fnmatch(s.rsplit("/", 1)[-1], pattern)
                ]
                if (
                    not pattern.startswith("reports/")
                    or any(w in pattern for w in ("..", "**", "snap", "sovra", "openbao"))
                    or hit
                ):
                    out.append(
                        f"{tag}: ci.yml job {job_name} uploads {pattern!r}, which can match a snapshot ({hit})"
                    )
    return out


def placement_findings(texts: dict[str, str], tag: str) -> list[str]:
    """Neither placement mounts, ships or runs the script or a snapshot directory: compose and the
    chart's templates do not name them, and the OpenBao image copies only its config."""
    out = []
    for name, text in texts.items():
        for word in ("snapshot.sh", "openbao-snapshots", ".snap"):
            if word in text:
                out.append(
                    f"{tag}: {name} names {word!r} (the script and snapshots stay on the operator's host)"
                )
    return out


# -- faults (each turns a static rule RED; the live matrix runs most of them) --------------------

FAULTS: tuple[tuple[str, str, str], ...] = (
    (
        "restore passes -force",
        FORCE_FREE_RESTORE,
        FORCE_FREE_RESTORE.replace("restore /dev/stdin", "restore -force /dev/stdin"),
    ),
    ("rebuild without the freshness check", FRESH_CHECK, "if False:  # FRESHNESS-CHECK"),
    ("rebuild's cluster-id check removed", CLUSTER_CHECK, "if false; then # CLUSTER-ID-CHECK"),
    ("the stale check removed", STALE_CHECK, "if false; then # STALE-CHECK"),
    (
        "the --restore-older index check removed",
        OLDER_CHECK,
        "if false; then # RESTORE-OLDER-CHECK",
    ),
    ("a snapshot saved world-readable", SAVE_MODE, 'chmod 644 "$snap" "$meta"'),
    ("a world-readable snapshot accepted", PRIVATE_SNAP, "true || refuse $EXIT_FILE FILE"),
    (
        "the snapshot printed",
        '\tmv "$partial" "$snap" || {\n',
        '\tcat "$partial"\n\tmv "$partial" "$snap" || {\n',
    ),
    ("rebuild's stored-entries check dropped", STORED_FOUND, ") + tokens\n"),
    ("rebuild's token-accessor check removed", ACCESSOR_CHECK, "tokens = []  # ACCESSOR-CHECK"),
    ("the fresh raft index bound loosened (30 -> 100000)", FRESH_INDEX, "FRESH_INDEX_MAX=100000\n"),
    ("an uninitialised target handed a token accepted", UNINIT_TOKEN, "pass  # UNINIT-TOKEN-CHECK"),
    ("a non-numeric sidecar index accepted", INDEX_DIGITS, "true"),
    ("the sha256 check removed", SHA_CHECK, "true || refuse $EXIT_FILE FILE"),
    ("the archive-index check removed", ARCHIVE_INDEX, "true || refuse $EXIT_FILE FILE"),
    ("a snapshot outside the directory accepted", IN_DIR, "true ||"),
    ("restore's post-check removed", RESTORE_POST, "true ||"),
    ("newest_index reads every cluster's snapshots", NEWEST_FILTER, "true || continue"),
    ("save's bao exit status ignored", SAVE_RC, 'if [ -z "$index" ]; then'),
    ("save's mv unchecked", MV_CHECK, '\tmv "$partial" "$snap"\n'),
    ("save's sidecar write unchecked", SIDECAR_CHECK, '\t} >"$meta"\n'),
    ("shell trace on", "set -u\n", "set -xu\n"),
    (
        "the token on the container's command line",
        'bao_exec sh -c "$INNER_SAVE"',
        'bao_exec env "BAO_TOKEN=$tok" sh -c "$INNER_SAVE"',
    ),
    (
        "the throwaway token printed",
        "    material = None\n",
        '    say("throwaway", token)\n    material = None\n',
    ),
)


def mutate(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old
    return text.replace(old, new)


# -- live ------------------------------------------------------------------------------------------

STATUS = """
import json, os, ssl, urllib.request
addr = os.environ["BAO_ADDR"].rstrip("/")
ctx = None
if addr.startswith("https"):
    ctx = ssl.create_default_context(cafile=os.environ.get("BAO_CACERT") or None)
    ctx.check_hostname = False
def get(path):
    with urllib.request.urlopen(addr + path, timeout=10, context=ctx) as r:
        return json.load(r)
s = get("/v1/sys/seal-status")
print(json.dumps({"initialized": s["initialized"], "sealed": s["sealed"], "cluster_id": s.get("cluster_id") or ""}))
"""
UNSEAL = """
import json, os, ssl, time, urllib.error, urllib.request
addr = os.environ["BAO_ADDR"].rstrip("/")
ctx = None
if addr.startswith("https"):
    ctx = ssl.create_default_context(cafile=os.environ.get("BAO_CACERT") or None)
    ctx.check_hostname = False
req = urllib.request.Request(addr + "/v1/sys/unseal", data=json.dumps({"key": os.environ["SOVRA_UNSEAL_KEY"]}).encode(), method="PUT")
print("sealed=%s" % json.load(urllib.request.urlopen(req, timeout=10, context=ctx))["sealed"])
for _ in range(90):
    try:
        urllib.request.urlopen(addr + "/v1/sys/health", timeout=3, context=ctx)
        print("active=true")
        break
    except (OSError, ValueError):
        time.sleep(1)
"""


@dataclass
class Cluster:
    """One OpenBao reached through an exec transport (docker, compose or kubectl)."""

    name: str
    prefix: list[str]
    addr: str = "http://127.0.0.1:8200"
    cacert: str = ""
    tls_name: str = ""
    host_env: dict[str, str] | None = None
    lose: Callable[[], None] | None = None
    destroy: Callable[[], None] | None = None
    token: str = field(default="", repr=False)
    key: str = field(default="", repr=False)
    child: str = field(default="", repr=False)

    def child_secret(self) -> str:
        """The secret in the child token's cubbyhole (freshness targets)."""
        out = self.run(
            [
                "sh",
                "-c",
                "IFS= read -r BAO_TOKEN; export BAO_TOKEN; bao read -field=v cubbyhole/precious",
            ],
            stdin=self.child + "\n",
        )
        return out.stdout.strip()

    def run(
        self, args: list[str], stdin: str = "", timeout: float = 180
    ) -> subprocess.CompletedProcess[str]:
        env = [
            "env",
            f"BAO_ADDR={self.addr}",
            f"BAO_CACERT={self.cacert}",
            f"BAO_TLS_SERVER_NAME={self.tls_name}",
        ]
        return subprocess.run(
            [*self.prefix, *env, *args],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=self.host_env,
            check=False,
        )

    def status(self, wait: float = 120) -> dict[str, Any]:
        deadline = time.monotonic() + wait
        last = ""
        while time.monotonic() < deadline:
            out = self.run(["python3", "-c", STATUS], timeout=60)
            try:
                return dict(json.loads(out.stdout.strip().splitlines()[-1]))
            except (ValueError, IndexError):
                last = (out.stdout + out.stderr)[-300:]
                time.sleep(2)
        return {"error": last}

    def init(self) -> None:
        out = self.run(
            ["bao", "operator", "init", "-key-shares=1", "-key-threshold=1", "-format=json"]
        )
        material = json.loads(out.stdout)
        self.token, self.key = material["root_token"], material["unseal_keys_b64"][0]

    def unseal(self, key: str | None = None) -> str:
        out = self.run(
            [
                "sh",
                "-c",
                'IFS= read -r SOVRA_UNSEAL_KEY; export SOVRA_UNSEAL_KEY; exec python3 -c "$0"',
                UNSEAL,
            ],
            stdin=(key or self.key) + "\n",
        )
        return out.stdout + out.stderr[-300:]

    def bao(self, command: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        """`command` in the container with the token in BAO_TOKEN, read from stdin's first line."""
        return self.run(
            ["sh", "-c", "IFS= read -r BAO_TOKEN; export BAO_TOKEN; " + command],
            stdin=self.token + "\n" + stdin,
        )

    def init_unseal(self) -> None:
        """Initialised (keys kept here, in memory) and unsealed, with nothing added."""
        self.init()
        self.unseal()

    def ready(self) -> None:
        """Initialised and unsealed, with a kv-v2 mount at p3b/."""
        self.init_unseal()
        self.bao("bao secrets enable -path=p3b kv-v2 >/dev/null 2>&1 || true")

    def put(self, path: str, value: str) -> bool:
        return self.bao(f"bao kv put p3b/{path} v=- >/dev/null", value).returncode == 0

    def get(self, path: str) -> str | None:
        out = self.bao(f"bao kv get -field=v p3b/{path}")
        return out.stdout.strip() if out.returncode == 0 else None

    def exec_prefix(self) -> str:
        return " ".join(self.prefix)


@dataclass
class Run:
    rc: int
    out: bytes
    err: bytes

    @property
    def text(self) -> str:
        return (self.out + self.err).decode("utf-8", "replace")


def snapshot_dir() -> Path:
    """A private snapshot directory outside the checkout (0700)."""
    path = Path(tempfile.mkdtemp(prefix="sovra-openbao-snapshots-"))
    path.chmod(0o700)
    return path


def run_script(
    script: Path,
    cluster: Cluster,
    directory: Path,
    args: list[str],
    stdin: str,
) -> Run:
    env = dict(cluster.host_env or os.environ)
    env.pop("BAO_TOKEN", None)
    env.update(
        SOVRA_BAO_EXEC=cluster.exec_prefix(),
        SOVRA_BAO_ADDR=cluster.addr,
        SOVRA_BAO_CACERT=cluster.cacert,
        SOVRA_BAO_TLS_SERVER_NAME=cluster.tls_name,
        SOVRA_SNAPSHOT_DIR=str(directory),
    )
    out = subprocess.run(
        ["sh", str(script), *args],
        input=stdin.encode(),
        capture_output=True,
        env=env,
        timeout=600,
        check=False,
    )
    return Run(out.returncode, out.stdout, out.stderr)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def sidecar(path: Path) -> dict[str, str]:
    meta = Path(str(path) + ".meta").read_text(encoding="utf-8")
    return dict(line.split("=", 1) for line in meta.splitlines() if "=" in line)


def leaks(runs: list[Run], known: list[str]) -> list[str]:
    """What a script run printed that it must not: a known token or key, a token-shaped string,
    or a snapshot's bytes (gzip magic, the archive's member names)."""
    found = []
    for r in runs:
        blob = r.out + r.err
        for k in known:
            if k and k.encode() in blob:
                found.append("a known token or key")
        if TOKENISH.search(blob):
            found.append("a token-shaped string")
        if b"\x1f\x8b" in blob or b"SHA256SUMS" in blob or b"state.bin" in blob:
            found.append("snapshot bytes")
    return sorted(set(found))


Row = tuple[str, bool, object]


def scenario(
    script: Path,
    main: Cluster,
    make_other: Callable[[str], Cluster],
    directory: Path | None = None,
    faults: bool = True,
) -> list[Row]:
    """The P3b scenario on `main` (initialised and unsealed, its token and key set): save, lose the
    storage, rebuild; rollback, stale, --restore-older, world-readable and other-cluster refusals
    through restore; cluster-id and freshness refusals through rebuild. With `faults`, each script
    fault is run against throwaway clusters and must turn its check RED. Returns (label, ok,
    detail) rows; `main` ends unsealed with its original keys and data."""
    rows: list[Row] = []
    directory = directory or snapshot_dir()
    runs: list[Run] = []
    known: list[str] = [main.token, main.key]
    others: list[Cluster] = []

    def run(args: list[str], stdin: str, on: Cluster | None = None, path: Path = script) -> Run:
        r = run_script(path, on or main, directory, args, stdin)
        if path == script:
            runs.append(r)
        return r

    def row(label: str, ok: object, detail: object = "") -> None:
        rows.append((label, bool(ok), detail))

    try:
        cluster_id = str(main.status().get("cluster_id"))
        main.bao("bao secrets enable -path=p3b kv-v2 >/dev/null 2>&1 || true")
        value_a, value_b = secrets.token_hex(8), secrets.token_hex(8)
        main.put("a", value_a)
        s1 = run(["save"], main.token + "\n")
        snap1 = Path(s1.out.decode().strip())
        meta1 = sidecar(snap1) if s1.rc == 0 else {}
        row(
            "save: the snapshot and its sidecar (cluster id from OpenBao, the snapshot's raft index, the time) are written",
            s1.rc == 0
            and meta1.get("cluster_id") == cluster_id
            and meta1.get("raft_index", "").isdigit()
            and meta1.get("saved_at"),
            (s1.rc, s1.text[-400:], meta1),
        )
        row(
            "save: the snapshot and the sidecar are 0600, the directory 0700, outside the checkout",
            s1.rc == 0
            and mode(snap1) == 0o600
            and mode(Path(str(snap1) + ".meta")) == 0o600
            and mode(directory) == 0o700
            and not directory.resolve().is_relative_to(ROOT),
            (oct(mode(snap1)) if snap1.is_file() else None, oct(mode(directory))),
        )
        main.put("b", value_b)
        # Lose the storage: OpenBao comes back uninitialised.
        assert main.lose is not None
        main.lose()
        lost = main.status()
        row(
            "the storage is lost: OpenBao is back uninitialised",
            lost.get("initialized") is False,
            lost,
        )
        before = sorted(p.name for p in directory.iterdir())
        rb = run(["rebuild", str(snap1), "--cluster-id", cluster_id], main.key + "\n\n")
        after = main.status()
        row(
            "rebuild (lost storage, the only -force path) onto the fresh node, unsealed with the original key on stdin: the cluster id is the sidecar's",
            rb.rc == 0 and after.get("sealed") is False and after.get("cluster_id") == cluster_id,
            (rb.rc, rb.text[-600:], after),
        )
        row(
            "after rebuild: secret A reads back, secret B (written after the save) does not",
            main.get("a") == value_a and main.get("b") is None,
            (main.get("a") == value_a, main.get("b")),
        )
        log = (directory / "operator.log").read_bytes()
        row(
            "rebuild's throwaway init key and token are neither printed nor persisted (no new file, none in the log)",
            sorted(p.name for p in directory.iterdir()) == before
            and not TOKENISH.search(log + rb.out + rb.err)
            and b"rebuilt cluster" in log,
            sorted(p.name for p in directory.iterdir()),
        )
        # Rollback through restore.
        main.put("c", "1")
        s2 = run(["save"], main.token + "\n")
        snap2 = Path(s2.out.decode().strip())
        main.put("c", "2")
        main.put("d", "1")
        r = run(["restore", str(snap2)], main.token + "\n")
        row(
            "restore (rollback, no -force) of the newest snapshot: C is back to 1, D is gone",
            s2.rc == 0 and r.rc == 0 and main.get("c") == "1" and main.get("d") is None,
            (s2.rc, r.rc, r.text[-400:], main.get("c"), main.get("d")),
        )
        index1 = meta1.get("raft_index", "0")
        r = run(["restore", str(snap1)], main.token + "\n")
        row(
            "a stale snapshot (not the newest for its cluster) is refused, typed, and nothing changes",
            r.rc == EXIT["STALE"] and "refused (STALE)" in r.text and main.get("c") == "1",
            (r.rc, r.text[-400:]),
        )
        r = run(["restore", str(snap1), "--restore-older", str(int(index1) + 1)], main.token + "\n")
        row(
            "--restore-older with a wrong index is refused, typed",
            r.rc == EXIT["WRONG_INDEX"]
            and "refused (WRONG_INDEX)" in r.text
            and main.get("c") == "1",
            (r.rc, r.text[-400:]),
        )
        r = run(["restore", str(snap1), "--restore-older", index1], main.token + "\n")
        older_log = (directory / "operator.log").read_text(encoding="utf-8")
        row(
            "--restore-older with the exact recorded index restores the older snapshot (A back, C gone) and logs the operator's choice",
            r.rc == 0
            and main.get("a") == value_a
            and main.get("c") is None
            and f"operator chose an older snapshot: {snap1.name} raft index {index1}" in older_log,
            (r.rc, r.text[-400:], older_log[-400:]),
        )
        snap2.chmod(0o644)
        r = run(["restore", str(snap2)], main.token + "\n")
        snap2.chmod(0o600)
        row(
            "a world-readable snapshot is refused, typed",
            r.rc == EXIT["FILE"] and "refused (FILE)" in r.text,
            (r.rc, r.text[-300:]),
        )
        # Another cluster: a second throwaway OpenBao.
        other = make_other("o1")
        others.append(other)
        other.ready()
        known += [other.token, other.key]
        other.put("o", "1")
        so = run(["save"], other.token + "\n", on=other)
        snap_o = Path(so.out.decode().strip())
        r = run(["restore", str(snap_o)], main.token + "\n")
        row(
            f"a snapshot from a second throwaway OpenBao is refused by OpenBao (HTTP 400: {OTHER_CLUSTER_TEXT!r}), typed OTHER_CLUSTER, and the cluster is unchanged",
            so.rc == 0
            and r.rc == EXIT["OTHER_CLUSTER"]
            and "refused (OTHER_CLUSTER)" in r.text
            and OTHER_CLUSTER_TEXT in r.text
            and main.get("a") == value_a,
            (so.rc, r.rc, r.text[-500:]),
        )
        r = run(
            ["rebuild", str(snap_o), "--cluster-id", cluster_id],
            main.key + "\n" + main.token + "\n",
        )
        row(
            "rebuild of another cluster's snapshot under this cluster's id is refused before -force (CLUSTER_MISMATCH)",
            r.rc == EXIT["CLUSTER_MISMATCH"]
            and "refused (CLUSTER_MISMATCH)" in r.text
            and main.get("a") == value_a,
            (r.rc, r.text[-400:]),
        )
        r = run(
            ["rebuild", str(snap2), "--cluster-id", cluster_id], main.key + "\n" + main.token + "\n"
        )
        row(
            "rebuild onto a cluster with a mount and secrets is refused before -force (NOT_FRESH), and it is unchanged",
            r.rc == EXIT["NOT_FRESH"]
            and "refused (NOT_FRESH)" in r.text
            and "p3b/" in r.text
            and main.get("a") == value_a,
            (r.rc, r.text[-400:]),
        )
        r = run(["rebuild", str(snap2), "--cluster-id", cluster_id], main.key + "\n\n")
        row(
            "rebuild onto an initialised cluster without its fresh token is refused (NOT_FRESH)",
            r.rc == EXIT["NOT_FRESH"] and main.get("a") == value_a,
            (r.rc, r.text[-300:]),
        )
        # Freshness (pre-review round 1, B1): targets with NO extra mount, whose only content is a
        # secret in the presented token's cubbyhole, another token's cubbyhole, or raft history.
        fresh = freshness_targets(make_other, others, known)
        t1, t2, t3 = fresh
        r = run(
            ["rebuild", str(snap2), "--cluster-id", cluster_id],
            main.key + "\n" + t1.token + "\n",
            on=t1,
        )
        row(
            "rebuild onto a cluster with no extra mount whose only content is a secret in the presented (root) token's cubbyhole is refused (NOT_FRESH), and the secret stays",
            r.rc == EXIT["NOT_FRESH"]
            and "cubbyhole/precious" in r.text
            and t1.bao("bao read -field=v cubbyhole/precious").stdout.strip() == "1",
            (r.rc, r.text[-400:]),
        )
        r = run(
            ["rebuild", str(snap2), "--cluster-id", cluster_id],
            main.key + "\n" + t2.token + "\n",
            on=t2,
        )
        row(
            "the reviewer's repro: a child token with a cubbyhole secret, rebuild with the fresh root token -> refused (NOT_FRESH, exit 7), the child's secret stays",
            r.rc == EXIT["NOT_FRESH"] and "1 other token(s)" in r.text and t2.child_secret() == "1",
            (r.rc, r.text[-400:]),
        )
        r = run(
            ["rebuild", str(snap2), "--cluster-id", cluster_id],
            main.key + "\n" + t3.token + "\n",
            on=t3,
        )
        row(
            "rebuild onto a cluster with no mount, secret or token left but a mount's history (raft index 32 > 30) is refused (NOT_FRESH)",
            r.rc == EXIT["NOT_FRESH"] and "no extra mount; raft index" in r.text,
            (r.rc, r.text[-400:]),
        )
        found = leaks(runs, known)
        row(
            "nothing printed: no token, key or snapshot bytes in any run's output", not found, found
        )
        if faults:
            rows += fault_matrix(script, other, make_other, directory, others, main, fresh)
        # A7: the test mount and its values are removed; OpenBao is left as the scenario found it
        # but for its raft history.
        main.bao("bao secrets disable p3b >/dev/null")
        mounts = main.bao("bao secrets list -format=json").stdout
        row(
            "the scenario's p3b/ test mount and its values are removed at the end",
            '"p3b/"' not in mounts and '"sys/"' in mounts and main.get("a") is None,
            mounts[-300:],
        )
    finally:
        for o in others:
            if o.destroy:
                o.destroy()
        shutil.rmtree(directory, ignore_errors=True)
    return rows


def freshness_targets(
    make_other: Callable[[str], Cluster], others: list[Cluster], known: list[str]
) -> tuple[Cluster, Cluster, Cluster]:
    """Three throwaway clusters with no extra mount: a secret in the root token's cubbyhole
    (raft index 30); a child token with a secret in its own cubbyhole (34); a mount enabled and
    disabled again, nothing left (32)."""
    made = []
    for suffix in ("f1", "f2", "f3"):
        c = make_other(suffix)
        others.append(c)
        c.init_unseal()
        made.append(c)
    t1, t2, t3 = made
    t1.bao("bao write cubbyhole/precious v=1 >/dev/null")
    child = t2.bao("bao token create -field=token").stdout.strip()
    t2.child = child
    t2.run(
        [
            "sh",
            "-c",
            "IFS= read -r BAO_TOKEN; export BAO_TOKEN; bao write cubbyhole/precious v=1 >/dev/null",
        ],
        stdin=child + "\n",
    )
    t3.bao("bao secrets enable -path=x kv >/dev/null && bao secrets disable x >/dev/null")
    known += [c.token for c in made] + [c.key for c in made] + [child]
    return t1, t2, t3


def fault_matrix(
    script: Path,
    other: Cluster,
    make_other: Callable[[str], Cluster],
    directory: Path,
    others: list[Cluster],
    main: Cluster,
    fresh: tuple[Cluster, Cluster, Cluster],
) -> list[Row]:
    """Each script fault, run live: the honest script gives the typed refusal, the faulty one does
    not (RED). Destructive faults run against throwaway clusters only."""
    rows: list[Row] = []
    text = script.read_text(encoding="utf-8")
    work = Path(tempfile.mkdtemp(prefix="sovra-p3b-faults-"))

    def faulty(old: str, new: str, *more: tuple[str, str]) -> Path:
        path = work / f"snapshot-{secrets.token_hex(4)}.sh"
        body = mutate(text, old, new)
        for o, n in more:
            body = mutate(body, o, n)
        path.write_text(body, encoding="utf-8")
        return path

    def both(
        label: str,
        old: str,
        new: str,
        args: list[str],
        stdin: str,
        on: Cluster,
        honest: int,
        *more: tuple[str, str],
    ) -> None:
        h = run_script(script, on, directory, args, stdin)
        f = run_script(faulty(old, new, *more), on, directory, args, stdin)
        rows.append(
            (
                f"fault '{label}' -> RED (the honest script: {h.rc}, typed; the faulty one: {f.rc})",
                h.rc == honest and f.rc != honest,
                (h.rc, f.rc, f.text[-300:]),
            )
        )

    try:
        cid = str(other.status().get("cluster_id"))
        main_id = str(main.status().get("cluster_id"))
        so1 = Path(
            run_script(script, other, directory, ["save"], other.token + "\n").out.decode().strip()
        )
        other.put("o", "2")
        so2 = Path(
            run_script(script, other, directory, ["save"], other.token + "\n").out.decode().strip()
        )
        older = sidecar(so1)["raft_index"]
        tok = other.token + "\n"
        both(
            "the stale check removed",
            STALE_CHECK,
            "if false; then # STALE-CHECK",
            ["restore", str(so1)],
            tok,
            other,
            EXIT["STALE"],
        )
        both(
            "the --restore-older index check removed",
            OLDER_CHECK,
            "if false; then # RESTORE-OLDER-CHECK",
            ["restore", str(so1), "--restore-older", str(int(older) + 1)],
            tok,
            other,
            EXIT["WRONG_INDEX"],
        )
        both(
            "rebuild's cluster-id check removed",
            CLUSTER_CHECK,
            "if false; then # CLUSTER-ID-CHECK",
            ["rebuild", str(so2), "--cluster-id", main_id],
            main.key + "\n" + main.token + "\n",
            main,
            EXIT["CLUSTER_MISMATCH"],
        )
        # A2: the newest index is per cluster. `main`'s snapshots in the same directory have a
        # higher index than `other`'s newest, so reading every cluster's makes it look stale.
        main_newest = max(
            int(sidecar(Path(str(m)[: -len(".meta")]))["raft_index"])
            for m in directory.glob("*.snap.meta")
            if sidecar(Path(str(m)[: -len(".meta")]))["cluster_id"] == main_id
        )
        rows.append(
            (
                "precondition: another cluster's snapshot in the directory has a higher raft index",
                main_newest > int(sidecar(so2)["raft_index"]),
                (main_newest, sidecar(so2)["raft_index"]),
            )
        )
        both(
            "newest_index reads every cluster's snapshots",
            NEWEST_FILTER,
            "true || continue",
            ["restore", str(so2)],
            tok,
            other,
            0,
        )

        # A2: a copy altered after its save (one byte appended), its sidecar renamed with it.
        def copy_of(source: Path, target: Path, index: str | None = None) -> Path:
            shutil.copyfile(source, target)
            meta = Path(str(source) + ".meta").read_text(encoding="utf-8")
            if index is not None:
                meta = re.sub(r"(?m)^raft_index=.*$", f"raft_index={index}", meta)
            Path(str(target) + ".meta").write_text(meta, encoding="utf-8")
            target.chmod(0o600)
            Path(str(target) + ".meta").chmod(0o600)
            return target

        def drop(path: Path) -> None:
            path.unlink(missing_ok=True)
            Path(str(path) + ".meta").unlink(missing_ok=True)

        altered = copy_of(so2, directory / "altered.snap")
        with altered.open("ab") as fh:
            fh.write(b"x")
        both(
            "the sha256 check removed",
            SHA_CHECK,
            "true || refuse $EXIT_FILE FILE",
            ["restore", str(altered)],
            tok,
            other,
            EXIT["FILE"],
        )
        drop(altered)
        relabelled = copy_of(
            so2, directory / "relabelled.snap", str(int(sidecar(so2)["raft_index"]) + 1000)
        )
        both(
            "the archive-index check removed",
            ARCHIVE_INDEX,
            "true || refuse $EXIT_FILE FILE",
            ["restore", str(relabelled)],
            tok,
            other,
            EXIT["FILE"],
        )
        drop(relabelled)
        elsewhere_dir = snapshot_dir()
        try:
            elsewhere = copy_of(so2, elsewhere_dir / so2.name)
            both(
                "a snapshot outside the directory accepted",
                IN_DIR,
                "true ||",
                ["restore", str(elsewhere)],
                tok,
                other,
                EXIT["FILE"],
            )
        finally:
            shutil.rmtree(elsewhere_dir, ignore_errors=True)
        so2.chmod(0o644)
        both(
            "a world-readable snapshot accepted",
            PRIVATE_SNAP,
            "true || refuse $EXIT_FILE FILE",
            ["restore", str(so2)],
            tok,
            other,
            EXIT["FILE"],
        )
        so2.chmod(0o600)
        # Saved world-readable: the faulty save leaves a 0644 snapshot.
        f = run_script(
            faulty(SAVE_MODE, 'chmod 644 "$snap" "$meta"'), other, directory, ["save"], tok
        )
        saved = Path(f.out.decode().strip())
        rows.append(
            (
                "fault 'a snapshot saved world-readable' -> RED (the saved file is not 0600)",
                f.rc == 0 and saved.is_file() and mode(saved) != 0o600,
                (f.rc, oct(mode(saved)) if saved.is_file() else None),
            )
        )
        for p in (saved, Path(str(saved) + ".meta")):
            p.unlink(missing_ok=True)
        # Destructive: freshness removed (on the throwaway cluster `other`, initialised, with a mount).
        both(
            "rebuild without the freshness check",
            FRESH_CHECK,
            "if False:  # FRESHNESS-CHECK",
            ["rebuild", str(so2), "--cluster-id", cid],
            other.key + "\n" + other.token + "\n",
            other,
            EXIT["NOT_FRESH"],
        )
        # Freshness faults (B1), each on the target that only that check catches. The faulty
        # script then forces `other`'s newest snapshot onto it (destructive, throwaway only).
        t1, t2, t3 = fresh
        forced = ["rebuild", str(so2), "--cluster-id", cid]
        both(
            "rebuild's stored-entries check dropped",
            STORED_FOUND,
            ") + tokens\n",
            forced,
            other.key + "\n" + t1.token + "\n",
            t1,
            EXIT["NOT_FRESH"],
        )
        both(
            "the fresh raft index bound loosened (30 -> 100000)",
            FRESH_INDEX,
            "FRESH_INDEX_MAX=100000\n",
            forced,
            other.key + "\n" + t3.token + "\n",
            t3,
            EXIT["NOT_FRESH"],
        )
        # The child-token case is above the index bound too (34 > 30): the accessor check is shown
        # to hold on its own, with the bound loosened in both runs.
        loose = faulty(FRESH_INDEX, "FRESH_INDEX_MAX=100000\n")
        h = run_script(loose, t2, directory, forced, other.key + "\n" + t2.token + "\n")
        f = run_script(
            faulty(
                FRESH_INDEX,
                "FRESH_INDEX_MAX=100000\n",
                (ACCESSOR_CHECK, "tokens = []  # ACCESSOR-CHECK"),
            ),
            t2,
            directory,
            forced,
            other.key + "\n" + t2.token + "\n",
        )
        rows.append(
            (
                f"fault 'rebuild's token-accessor check removed' -> RED (the index bound loosened in both runs: honest {h.rc}, faulty {f.rc})",
                h.rc == EXIT["NOT_FRESH"] and "other token" in h.text and f.rc != EXIT["NOT_FRESH"],
                (h.rc, f.rc, f.text[-300:]),
            )
        )
        # An uninitialised target handed a token, on a fresh throwaway node.
        blank = make_other("u1")
        others.append(blank)
        both(
            "an uninitialised target handed a token accepted",
            UNINIT_TOKEN,
            "pass  # UNINIT-TOKEN-CHECK",
            ["rebuild", str(so2), "--cluster-id", cid],
            other.key + "\n" + "x" + secrets.token_hex(8) + "\n",
            blank,
            EXIT["NOT_FRESH"],
        )
        # Destructive: -force in restore, onto a second throwaway cluster.
        target = make_other("o2")
        others.append(target)
        target.ready()
        both(
            "restore passes -force",
            FORCE_FREE_RESTORE,
            FORCE_FREE_RESTORE.replace("restore /dev/stdin", "restore -force /dev/stdin"),
            ["restore", str(so2)],
            target.token + "\n",
            target,
            EXIT["OTHER_CLUSTER"],
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return rows


def docker_cluster(name: str, image: str, volume: bool = True) -> Cluster:
    """A throwaway OpenBao container (the pinned image, its own server-mode config), with no
    network; lose() removes it and its volume and starts it again uninitialised."""

    def start() -> None:
        args = ["docker", "run", "-d", "--network", "none", "--name", name]
        if volume:
            args += ["-v", f"{name}:/openbao/data"]
        subprocess.run([*args, image], capture_output=True, check=True, timeout=120)

    def destroy() -> None:
        subprocess.run(
            ["docker", "rm", "-f", "-v", name], capture_output=True, timeout=120, check=False
        )
        subprocess.run(
            ["docker", "volume", "rm", "-f", name], capture_output=True, timeout=120, check=False
        )

    def lose() -> None:
        destroy()
        start()

    destroy()
    start()
    cluster = Cluster(name=name, prefix=["docker", "exec", "-i", name], lose=lose, destroy=destroy)
    cluster.status()
    return cluster
