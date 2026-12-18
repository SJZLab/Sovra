#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,func-returns-value,union-attr,index,no-untyped-def,var-annotated,call-arg"
# ruff: noqa: E501
"""FTF-0702-P2 real proof: the recorded AUTO inputs on a live PostgreSQL 16, through the REAL
`create_app()` and the live FTF-0103A auth path, as the restricted `sovra_app` role.

Migration 0047 runs (upgrade head, downgrade to 0046_review_exports by name, upgrade head). Then:

- catalog: the three tables have row-level security ENABLED and FORCED, one non-allow-all
  `tenant_isolation` policy, SELECT + INSERT only for `sovra_app`, the insert guards and the
  immutability trigger;
- the worker path, end to end: `record_artifact_inputs` verifies a real llama-layout private_s3
  base artifact (FTF-0706, served by the versioned bucket double), derives its model facts from
  the verified bytes and records them, then runs the FTF-0510 analyzer itself over the LOCKED split
  manifest's 200 train records (real canonical hashes, checked against the frozen manifest) with
  that artifact's own verified tokenizer; the real `python -m workers.training validate-environment
  --record-organization-id` on this GPU-less runner records BLOCKED with its failed probe;
  `record_hardware_profile` records a SUPPORTED profile VALUE (an A100-80GB as test data: a profile
  from a real GPU run is BLOCKED_EXTERNAL, the FTF-0705 owner action);
- the live route, in order: nothing recorded -> 409 `auto_model_facts_unavailable`; facts + tokens,
  no profile -> 409 `auto_hardware_profile_unavailable`; an EXPIRED SUPPORTED profile -> the same
  409; the real BLOCKED profile -> 409 `auto_hardware_profile_blocked`; a SUPPORTED profile with
  records over the p95 bucket -> 409 `auto_sequence_length_decision_required` WITH the Section 15.2
  impact; `fit_longest` -> 201 with mode `auto`, every resolved setting with its rule and inputs,
  the inputs bound to the recorded facts / statistics / profile; GET returns the same document;
  another artifact whose tokenizer measured nothing -> 409 `auto_token_statistics_unavailable`;
- isolation: organization 2 gets none of organization 1's inputs (route and provider), cannot
  record facts for organization 1's artifact, cannot read or insert organization 1's rows;
- tampering: UPDATE / DELETE refused for `sovra_app` and the owner; the insert guards refuse facts
  for a not-ready artifact or another digest and statistics of another frozen hash;
- faults (a patched copy of `RecordedAutoInputs`), each RED: the provider reads another tenant's
  row; an expired profile is used; facts not bound to the artifact digest; the token report of
  another manifest is used.

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
`uv run python3 tests/integration/test_ftf_0702_p2_auto_inputs.py`.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))
sys.path.insert(0, str(ROOT / "tests" / "integration"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import test_ftf_0519_p1_split_manifests as split_proof  # noqa: E402
import test_ftf_0701_p2_training_experiments as p2  # noqa: E402
import test_ftf_0701_routes as routes_proof  # noqa: E402
import test_ftf_0702_p2 as unit  # noqa: E402
import test_ftf_0706 as t6  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.data.canonical_conversation_normalizer import SCHEMA_VERSION  # noqa: E402
from workers.training import auto_input_derivation as deriv  # noqa: E402
from workers.training import auto_input_recording as recording  # noqa: E402
from workers.training import base_artifact_loading as bal  # noqa: E402

from app.artifacts import artifact_crud  # noqa: E402
from app.auth import membership_store  # noqa: E402
from app.auth.rbac_middleware import Role  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.training import auto_inputs_store as inputs_store  # noqa: E402

CID = "FTF-0702-P2"
FAILURES: list[str] = []
CHECKS = [0]
TABLES = ("auto_model_facts", "auto_token_statistics", "worker_hardware_profiles")
ACTOR = inputs_store.RecordingActor("training-worker", "req-0702-p2")
LONG_POSITIONS = (
    3  # per source dataset: records longer than the 1024 bucket, few enough that p95 stays below it
)
TRAIN_SOURCE_RECORDS = (
    300  # the split sends ~88% of a training dataset to `train`: >= 200 AUTO needs
)
LONG_CHUNKS = 120  # x 10 words each


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} recorded AUTO inputs real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} recorded AUTO inputs real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


# -- records with their real canonical hash (the FTF-0506 normalizer's `canonical_hash`) --------


def _canonical(content: dict[str, Any]) -> str:
    body = {"schema_version": SCHEMA_VERSION, **content}
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _auto_row(prefix: str, position: int) -> dict[str, str]:
    """A stored row: the first LONG_POSITIONS prompts are long (over 1,024 words)."""
    if position < LONG_POSITIONS:
        text_body = " ".join(
            split_proof._words(f"{prefix}-{position}-{i}") for i in range(LONG_CHUNKS)
        )
    else:
        text_body = split_proof._words(f"{prefix}-{position}")
    return {"prompt": text_body, "completion": f"ok {position}"}


# Every dataset the shared Env seeds is stored from these rows (FTF-0513-F1b: the split store
# reads the stored version; its records carry the reader's real canonical hashes).
split_proof._row = _auto_row


def train_records(env: Any, fx: Any) -> dict[str, dict[str, Any]]:
    """Exactly the locked manifest's train records, as the worker's dataset mount yields them."""
    ids = {
        r["record_id"]
        for r in rows(
            env,
            "SELECT record_id FROM dataset_split_assignments WHERE manifest_id=:m AND role='train'",
            m=fx.manifest_id,
        )
    }
    contents = {
        f"{dataset.id}:{position}": dict(content)
        for dataset in fx.datasets.values()
        for position, content in env.contents[dataset.id].items()
    }
    return {record_id: contents[record_id] for record_id in ids}


def long_train_records(env: Any, fx: Any) -> int:
    return sum(
        1
        for content in train_records(env, fx).values()
        if len(content["messages"][0]["content"][0]["text"].split()) > 1024
    )


class AutoFixture(p2.Fixture):
    """The FTF-0701-P2 fixture with a training source large enough for AUTO (>= 200 train)."""

    def __init__(self, env: Any, label: str, *, org: int = 1) -> None:
        self.env = env
        self.world = env.world(label, org=org)
        self.ctx = self.world.ctx
        self.project_id = self.world.project_id
        self.datasets = {
            "train": env.dataset(self.world, "train-a", "training", TRAIN_SOURCE_RECORDS),
            "val": env.dataset(self.world, "val-b", "validation", 40),
            "dev": env.dataset(self.world, "dev-set", "candidate_development", 8),
            "held": env.dataset(self.world, "held-out", "held_out_evaluation", 8),
        }
        proposed, error = env.propose(self.world, "campaign", list(self.datasets.values()))
        if error is not None:
            raise error
        locked, error = env.approve(self.world, proposed)
        if error is not None:
            raise error
        self.manifest_id = proposed.id
        row = rows(
            env,
            "SELECT status, frozen_manifest_sha256 FROM dataset_split_manifests WHERE id=:m",
            m=self.manifest_id,
        )[0]
        assert row["status"] == "locked", row
        self.frozen = row["frozen_manifest_sha256"]
        self.artifact_id = self.new_artifact(f"{label}-base")


# -- a private_s3 base artifact in the bucket double -------------------------------------------


class Artifact:
    def __init__(self, fx: Any, label: str, files: dict[str, bytes]) -> None:
        self.files = files
        self.store = t6.Store()
        manifest = t6.manifest_for(self.store, files)
        self.version = self.store.put(t6.PREFIX + bal.MANIFEST_NAME, manifest)
        self.digest = "sha256:" + hashlib.sha256(manifest).hexdigest()

        def build(session: Session) -> uuid.UUID:
            artifact = artifact_crud.create_artifact(
                session,
                fx.ctx,
                display_name=f"{label}-{uuid.uuid4().hex[:6]}",
                source_type="private_s3",
                source_uri=f"s3://{t6.BUCKET}/{t6.PREFIX}{bal.MANIFEST_NAME}",
                model_family="llama",
                base_model_revision=self.version,
                license_id="apache-2.0",
                actor=p2.ARTIFACT_ACTOR,
            )
            session.flush()
            artifact_crud.update_artifact(
                session, fx.ctx, artifact.id, weights_digest=self.digest, actor=p2.ARTIFACT_ACTOR
            )
            artifact_crud.accept_license(session, fx.ctx, artifact.id, actor=p2.ARTIFACT_ACTOR)
            artifact_crud.mark_ready(session, fx.ctx, artifact.id, actor=p2.ARTIFACT_ACTOR)
            artifact_id: uuid.UUID = artifact.id
            return artifact_id

        artifact_id, error = fx.run(build)
        if error is not None:
            raise error
        self.id: uuid.UUID = artifact_id


def record_all(env: Any, fx: Any, art: Artifact) -> recording.RecordedArtifactInputs:
    work = Path(tempfile.mkdtemp(prefix="ftf0702p2-work-"))
    try:
        return recording.record_artifact_inputs(
            env.factory,
            fx.ctx.organization_id,
            project_id=fx.project_id,
            artifact_id=art.id,
            split_manifest_id=fx.manifest_id,
            train_records=train_records(env, fx),
            connection=t6.CONNECTION,
            work_dir=work,
            request_id="req-0702-p2-record",
            fetch=art.store.fetch,
        )
    finally:
        check("the worker removed the verified files", list(work.iterdir()) == [])
        shutil.rmtree(work, ignore_errors=True)


def auto_body(
    fx: Any, art: Artifact, key: str, policy: str = "p95_bucket", **over: Any
) -> dict[str, Any]:
    body = routes_proof.post(
        fx,
        "exp-auto",
        key,
        base__trainable_artifact_id=str(art.id),
        tokenizer__revision=art.version,
        **over,
    )
    cfg = {
        k: v
        for k, v in body["config"].items()
        if k not in ("method", "precision", "hyperparameters", "adapter")
    }
    cfg.update(
        {"mode": "auto", "auto_rule_version": "auto_rules.v1", "sequence_length_policy": policy}
    )
    return {**body, "config": cfg}


def counts(env: Any) -> tuple[int, ...]:
    return tuple(
        int(env.scalar(f"SELECT count(*) FROM {t}") or 0) for t in (*TABLES, "training_experiments")
    )


def provider_inputs(env: Any, ctx: TenantContext, cls: Any = None, **ask: Any) -> Any:
    provider_cls = cls or inputs_store.RecordedAutoInputs
    with tenant_scoped_session_for(env.factory, ctx) as session:
        return provider_cls(session, ctx).auto_inputs(**ask)


def owner_inputs(env: Any, ctx: TenantContext, cls: Any = None, **ask: Any) -> Any:
    """The provider on a session that bypasses row-level security (the owner): only the
    provider's own organization predicate stands between it and another tenant's rows."""
    provider_cls = cls or inputs_store.RecordedAutoInputs
    with Session(env.owner) as session, session.begin():
        session.execute(
            text("SELECT set_config('app.current_organization_id', :o, true)"),
            {"o": str(ctx.organization_id)},
        )
        superuser = session.execute(
            text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        ).scalar()
        assert superuser is True, "the owner session must bypass row-level security"
        return provider_cls(session, ctx).auto_inputs(**ask)


def ask_for(fx: Any, art: Artifact) -> dict[str, Any]:
    return {
        "artifact_id": str(art.id),
        "weights_digest": art.digest[len("sha256:") :],
        "split_manifest_id": str(fx.manifest_id),
        "frozen_manifest_sha256": fx.frozen,
        "tokenizer_revision": art.version,
    }


# -- fault copies of the provider class ---------------------------------------------------------


def provider_copy(name: str, patches: list[tuple[str, str]]) -> Any:
    """`RecordedAutoInputs` re-executed from its own source with each patch applied once, in the
    real module's namespace (so the ORM classes and helpers are the real ones)."""
    source = Path(inputs_store.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    node = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "RecordedAutoInputs"
    )
    segment = ast.get_source_segment(source, node)
    assert segment is not None
    for old, new in patches:
        if segment.count(old) != 1:
            raise AssertionError(f"patch text occurs {segment.count(old)} times: {old!r}")
        segment = segment.replace(old, new)
    namespace = dict(vars(inputs_store))
    exec(compile(textwrap.dedent(segment), f"<{name}>", "exec"), namespace)  # noqa: S102
    return namespace["RecordedAutoInputs"]


# ---------------------------------------------------------------------------------------------


def section_catalog(env: Any) -> None:
    for table in TABLES:
        row = rows(
            env,
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname=:t",
            t=table,
        )
        check(
            f"{table}: RLS enabled and forced",
            row == [{"relrowsecurity": True, "relforcerowsecurity": True}],
        )
        policies = rows(
            env, "SELECT policyname, qual, with_check FROM pg_policies WHERE tablename=:t", t=table
        )
        check(
            f"{table}: one tenant_isolation policy, not allow-all ({policies})",
            len(policies) == 1
            and policies[0]["policyname"] == "tenant_isolation"
            and "app.current_organization_id" in (policies[0]["qual"] or "")
            and "app.current_organization_id" in (policies[0]["with_check"] or "")
            and policies[0]["qual"].strip().lower() != "true",
        )
        grants = {
            r["privilege_type"]
            for r in rows(
                env,
                "SELECT privilege_type FROM information_schema.role_table_grants "
                "WHERE table_name=:t AND grantee='sovra_app'",
                t=table,
            )
        }
        check(
            f"{table}: sovra_app has SELECT and INSERT only ({grants})",
            grants == {"SELECT", "INSERT"},
        )
        triggers = {
            r["tgname"]
            for r in rows(
                env,
                "SELECT tgname FROM pg_trigger WHERE tgrelid = CAST(:t AS regclass) AND NOT tgisinternal",
                t=table,
            )
        }
        check(f"{table}: immutable trigger present ({triggers})", f"{table}_immutable" in triggers)


def section_live(
    env: Any, client: Any, base: str, fx: Any, art: Artifact, app_url: str
) -> dict[str, Any]:
    state: dict[str, Any] = {}

    def post_auto(key: str, policy: str = "p95_bucket", art_: Artifact = art) -> Any:
        return client.call("POST", base, "org1:ml_engineer", auto_body(fx, art_, key, policy))

    def refuses(
        label: str, key: str, code: str, policy: str = "p95_bucket", art_: Artifact = art
    ) -> Any:
        before = counts(env)
        got = post_auto(key, policy, art_)
        check(
            f"{label}: 409 {code} ({got.status} {got.json})",
            (got.status, got.detail) == (409, code),
        )
        check(f"{label}: nothing written", counts(env) == before)
        return got

    refuses("nothing recorded", "k-none", "auto_model_facts_unavailable")

    # The worker records facts and token statistics.
    recorded = record_all(env, fx, art)
    state["recorded"] = recorded
    facts = rows(env, "SELECT * FROM auto_model_facts WHERE id=:i", i=recorded.model_facts_id)[0]
    loaded_files = art.files
    want_params = unit.param_count(unit.llama_tensors())
    check(
        "facts: derived from the verified bytes and bound to the artifact digest",
        facts["model_family"] == "llama"
        and facts["parameter_count"] == want_params
        and facts["max_context_tokens"] == unit.CONTEXT
        and facts["method_support"] == ["lora", "qlora"]
        and facts["quantization_support"] == ["nf4"]
        and facts["supports_gradient_checkpointing"] is True
        and facts["weights_digest"] == art.digest
        and facts["trainable_artifact_id"] == art.id
        and facts["organization_id"] == fx.ctx.organization_id
        and facts["tokenizer_json_sha256"]
        == hashlib.sha256(loaded_files["tokenizer.json"]).hexdigest()
        and dict(map(tuple, facts["source_files"]))
        == {n: hashlib.sha256(b).hexdigest() for n, b in loaded_files.items()},
    )
    tokens = rows(
        env, "SELECT * FROM auto_token_statistics WHERE id=:i", i=recorded.token_statistics_id
    )[0]
    train_count = len(train_records(env, fx))
    state["train_count"] = train_count
    state["long"] = long_train_records(env, fx)
    check(
        "every seeded record's normalized hash is the FTF-0506 canonical hash of the content "
        "the reader yields (recomputed here)",
        all(
            r.normalized_sha256 == _canonical(dict(env.contents[dataset.id][r.batch_position]))
            for dataset in fx.datasets.values()
            for r in env.records[dataset.id]
        ),
    )
    check(
        f"token statistics: the analyzer's report of the {train_count} locked train records ({tokens['record_count']})",
        train_count >= 200
        and tokens["record_count"] == train_count
        and tokens["split_manifest_id"] == fx.manifest_id
        and tokens["frozen_manifest_sha256"] == fx.frozen
        and tokens["tokenizer_revision"] == art.version
        and 0 < tokens["p50_tokens"] <= tokens["p95_tokens"] < 1024 < tokens["max_tokens"]
        and tokens["records_over"][0] == state["long"] > 0,
    )
    state["tokens"] = tokens
    before = counts(env)
    again = record_all(env, fx, art)
    check(
        "re-recording the same inputs returns the same rows and writes nothing",
        again == recorded and counts(env) == before,
    )
    audits = rows(
        env,
        "SELECT action, details_json AS details FROM audit_events WHERE action IN "
        "('auto_model_facts.record', 'auto_token_statistics.record')",
    )
    check(
        f"one content-free audit row per recorded input ({len(audits)})",
        sorted(a["action"] for a in audits)
        == ["auto_model_facts.record", "auto_token_statistics.record"]
        and all("messages" not in json.dumps(a["details"]) for a in audits),
    )
    # A record set that is not exactly the manifest's train records is refused, nothing written.
    tampered = train_records(env, fx)
    first = sorted(tampered)[0]
    tampered[first] = {**tampered[first], "metadata": {"changed": True}}
    _, error = fx.run(
        lambda s: inputs_store.record_token_statistics(
            s,
            fx.ctx,
            project_id=fx.project_id,
            split_manifest_id=fx.manifest_id,
            train_records=tampered,
            tokenizer=deriv.analysis_tokenizer(
                bal.verify_base_artifact(
                    _artifact_row(fx, art.id),
                    connection=t6.CONNECTION,
                    directory=Path(tempfile.mkdtemp()) / "b",
                    fetch=art.store.fetch,
                )
            ),
            tokenizer_revision=art.version,
            actor=ACTOR,
        )
    )
    check(
        f"a train record whose content differs from the frozen hash: token_records_mismatch ({error})",
        isinstance(error, inputs_store.AutoInputsRecordError)
        and error.code == "token_records_mismatch",
    )

    refuses("facts and tokens, no profile", "k-nohw", "auto_hardware_profile_unavailable")

    # An expired SUPPORTED profile is treated as absent.
    past = datetime.now(UTC) - inputs_store.HARDWARE_PROFILE_TTL - timedelta(hours=1)
    _, error = fx.run(
        lambda s: inputs_store.record_hardware_profile(
            s,
            fx.ctx,
            result=unit.supported_profile(),
            worker_id="worker-old",
            actor=ACTOR,
            now=lambda: past,
        )
    )
    check(f"an old SUPPORTED profile is recorded ({error})", error is None)
    refuses("only an expired SUPPORTED profile", "k-expired", "auto_hardware_profile_unavailable")
    state["expired_hardware_real"] = provider_inputs(env, fx.ctx, **ask_for(fx, art)).hardware
    expired_fault = provider_copy(
        "no_expiry",
        [("if row is None or _aware(row.expires_at) <= self._now():", "if row is None:")],
    )
    state["expired_hardware_fault"] = provider_inputs(
        env, fx.ctx, expired_fault, **ask_for(fx, art)
    ).hardware

    # The REAL worker entry on this GPU-less runner: BLOCKED, recorded with its failed probe.
    work = tempfile.mkdtemp(prefix="ftf0702p2-validate-")
    full = {k: v for k, v in os.environ.items() if not k.startswith("SOVRA_")}
    full.update({"SOVRA_DATABASE_URL": app_url, "SOVRA_TRAINING_WORKER_ID": "ci-runner-1"})
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "workers.training",
            "validate-environment",
            "--min-gpu-vram-gb",
            "16",
            "--precision",
            "bf16",
            "--min-free-storage-gb",
            "1",
            "--work-dir",
            work,
            "--record-organization-id",
            str(fx.ctx.organization_id),
        ],
        cwd=ROOT,
        env=full,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    has_gpu = shutil.which("nvidia-smi") is not None
    out = json.loads(run.stdout) if run.stdout.strip().startswith("{") else {}
    check(
        f"validate-environment --record-organization-id: BLOCKED here, exit 3, recorded ({run.returncode} {run.stderr[-300:]})",
        has_gpu
        or (
            run.returncode == 3 and out.get("status") == "BLOCKED" and "recorded_profile_id" in out
        ),
    )
    stored = rows(
        env,
        "SELECT * FROM worker_hardware_profiles WHERE id=:i",
        i=uuid.UUID(out.get("recorded_profile_id", str(uuid.UUID(int=0)))),
    )
    check(
        "the stored BLOCKED profile carries the failed probe, the worker identity and an expiry",
        has_gpu
        or (
            len(stored) == 1
            and stored[0]["status"] == "BLOCKED"
            and stored[0]["failed_probe"] == out.get("failed_probe")
            and stored[0]["worker_id"] == "ci-runner-1"
            and stored[0]["expires_at"] - stored[0]["recorded_at"]
            == inputs_store.HARDWARE_PROFILE_TTL
            and stored[0]["profile_json"]
            == {k: v for k, v in out.items() if k != "recorded_profile_id"}
        ),
    )
    if not has_gpu:
        refuses(
            "the latest profile is the real BLOCKED one",
            "k-blocked",
            "auto_hardware_profile_blocked",
        )

    # A SUPPORTED profile value (test data: an A100-80GB) recorded now.
    _, error = fx.run(
        lambda s: inputs_store.record_hardware_profile(
            s, fx.ctx, result=unit.supported_profile(), worker_id="worker-a100", actor=ACTOR
        )
    )
    check(f"a SUPPORTED profile value is recorded ({error})", error is None)

    # Section 15.2: records over the p95 bucket -> the decision is the user's, with the impact.
    got = refuses(
        "records over the selected bucket", "k-trunc", "auto_sequence_length_decision_required"
    )
    impact = (got.json or {}).get("impact")
    check(
        f"the 409 carries the Section 15.2 truncation impact ({got.json})",
        impact
        == {
            "selected_max_seq_length": 1024,
            "records_over": state["long"],
            "max_tokens": tokens["max_tokens"],
            "model_max_context_tokens": unit.CONTEXT,
            "fit_longest_max_seq_length": 2048,
        }
        and set(got.json) == {"detail", "impact"},
    )

    # fit_longest: the live route resolves AUTO from the recorded inputs.
    before = counts(env)
    got = post_auto("k-ok", "fit_longest")
    check(
        f"fit_longest: AUTO resolves on the live route (201) ({got.status} {str(got.json)[:300]})",
        got.status == 201,
    )
    config = (got.json or {}).get("config") or {}
    resolution = config.get("auto_resolution") or {}
    settings = {s["setting"]: s for s in resolution.get("settings", [])}
    inputs = resolution.get("inputs") or {}
    check("a row is written", counts(env)[-1] == before[-1] + 1)
    check(
        "the resolved document is mode auto under auto_rules.v1",
        config.get("mode") == "auto" and resolution.get("rule_set_version") == "auto_rules.v1",
    )
    check(
        f"the resolved settings are shown with their rule and inputs ({len(settings)})",
        len(settings) >= 15
        and all(set(s) == {"setting", "value", "rule", "inputs"} for s in settings.values())
        and settings["hyperparameters.max_seq_length"]["value"] == 2048
        and config["hyperparameters"]["max_seq_length"] == 2048
        and settings["method"]["value"] == config["method"] == "lora"
        and config["hyperparameters"]["epochs"] == 4,
    )
    check(
        "the inputs are the recorded facts, statistics and profile",
        inputs.get("model", {}).get("parameter_count") == want_params
        and inputs.get("model", {}).get("weights_digest") == art.digest[len("sha256:") :]
        and inputs.get("tokens", {}).get("p95_tokens") == tokens["p95_tokens"]
        and inputs.get("tokens", {}).get("records_over") == tokens["records_over"]
        and inputs.get("hardware", {}).get("min_device_memory_bytes") == 81920 * unit.MIB
        and inputs.get("train_count") == state["train_count"],
    )
    exp_id = (got.json or {}).get("id")
    read = client.call("GET", f"{base}/{exp_id}", "org1:ml_engineer")
    check(
        "GET returns the same resolved document",
        read.status == 200 and read.json.get("config") == config,
    )

    # Another approved artifact whose tokenizer measured nothing: token statistics unavailable.
    vocab = {**t6.VOCAB, "extra": 5}
    files2 = {**unit.llama_files(), "tokenizer.json": t6.tokenizer_json(vocab)}
    art2 = Artifact(fx, "auto-second", files2)
    loaded2 = bal.verify_base_artifact(
        _artifact_row(fx, art2.id),
        connection=t6.CONNECTION,
        directory=Path(tempfile.mkdtemp()) / "b",
        fetch=art2.store.fetch,
    )
    _, error = fx.run(
        lambda s: inputs_store.record_model_facts(
            s, fx.ctx, deriv.derive_model_facts(loaded2), actor=ACTOR
        )
    )
    check(f"facts of the second artifact are recorded ({error})", error is None)
    refuses(
        "facts of an artifact whose tokenizer measured no statistics",
        "k-tok2",
        "auto_token_statistics_unavailable",
        art_=art2,
    )
    state["art2"] = art2
    return state


def _artifact_row(fx: Any, artifact_id: uuid.UUID) -> Any:
    def read(session: Session) -> Any:
        row = artifact_crud.get_artifact(session, fx.ctx, artifact_id)
        session.expunge(row)
        return row

    row, error = fx.run(read)
    if error is not None:
        raise error
    return row


def section_isolation(env: Any, client: Any, fx: Any, foreign: Any, art: Artifact) -> None:
    base2 = routes_proof.base_path(foreign)
    art3 = Artifact(foreign, "auto-foreign", unit.llama_files())
    before = counts(env)
    got = client.call("POST", base2, "org2:ml_engineer", auto_body(foreign, art3, "k-foreign"))
    check(
        f"organization 2 gets none of organization 1's inputs on the live route ({got.status} {got.json})",
        (got.status, got.detail) == (409, "auto_model_facts_unavailable") and counts(env) == before,
    )
    seen = provider_inputs(env, foreign.ctx, **ask_for(fx, art))
    check(
        "organization 2's provider asked for organization 1's artifact and manifest gets nothing",
        seen.model is None and seen.tokens is None and seen.hardware is None,
    )
    owner_seen = owner_inputs(env, foreign.ctx, **ask_for(fx, art))
    check(
        "even with row-level security bypassed, the provider's own organization predicate holds",
        owner_seen.model is None and owner_seen.tokens is None and owner_seen.hardware is None,
    )
    for table in TABLES:

        def count(session: Session, table: str = table) -> int:
            return int(session.execute(text(f"SELECT count(*) FROM {table}")).scalar() or 0)

        seen_rows, error = foreign.run(count)
        check(
            f"organization 2 reads no row of {table} ({seen_rows} {error})",
            error is None and seen_rows == 0,
        )
    loaded = bal.verify_base_artifact(
        _artifact_row(fx, art.id),
        connection=t6.CONNECTION,
        directory=Path(tempfile.mkdtemp()) / "b",
        fetch=art.store.fetch,
    )
    _, error = foreign.run(
        lambda s: inputs_store.record_model_facts(
            s, foreign.ctx, deriv.derive_model_facts(loaded), actor=ACTOR
        )
    )
    check(
        f"organization 2 cannot record facts for organization 1's artifact ({error})",
        isinstance(error, inputs_store.AutoInputsRecordError)
        and error.code == "artifact_not_found",
    )

    def forge(session: Session) -> None:
        session.execute(
            text(
                "INSERT INTO worker_hardware_profiles (organization_id, worker_id, status, "
                "profile_json, profile_sha256, recorded_by, expires_at) VALUES (:o, 'w', "
                "'BLOCKED', CAST(:j AS jsonb), :h, 'x', now() + interval '1 hour')"
            ),
            {"o": fx.ctx.organization_id, "j": json.dumps({"status": "BLOCKED"}), "h": "0" * 64},
        )

    _, error = foreign.run(forge)
    check(
        f"organization 2 cannot insert a row for organization 1 ({error})",
        error is not None and "row-level security" in str(error),
    )
    with Session(env.factory.kw["bind"]) as raw:
        try:
            rows = raw.execute(text("SELECT count(*) FROM auto_model_facts")).scalar()
        except Exception as exc:  # noqa: BLE001
            rows = f"refused: {type(exc).__name__}"
    check(
        f"no tenant set: no row is visible ({rows})", rows == 0 or str(rows).startswith("refused")
    )


def section_tamper(env: Any, fx: Any, art: Artifact) -> None:
    for table in TABLES:
        for sql in (f"UPDATE {table} SET recorded_by = 'x'", f"DELETE FROM {table}"):
            _, error = fx.run(lambda s, sql=sql: s.execute(text(sql)))
            check(f"sovra_app: {sql} refused ({type(error).__name__})", error is not None)
            failed = _owner_fails(env, sql)
            check(
                f"owner: {sql} refused by the immutability trigger ({failed})",
                failed is not None and "auto_config_input_immutable" in failed,
            )
    facts = rows(env, "SELECT * FROM auto_model_facts WHERE trainable_artifact_id=:a", a=art.id)[0]
    cols = [c for c in facts if c not in ("id", "recorded_at")]
    insert = (
        f"INSERT INTO auto_model_facts ({', '.join(cols)}) VALUES ("
        + ", ".join(
            f"CAST(:{c} AS jsonb)"
            if c in ("method_support", "quantization_support", "source_files")
            else f":{c}"
            for c in cols
        )
        + ")"
    )
    params = {
        c: (
            json.dumps(facts[c])
            if c in ("method_support", "quantization_support", "source_files")
            else facts[c]
        )
        for c in cols
    }
    failed = _owner_fails(
        env,
        insert,
        **{
            **params,
            "weights_digest": "sha256:" + "1" * 64,
            "derivation_version": "model_facts.vX",
        },
    )
    check(
        f"the guard refuses facts at another digest ({failed})",
        failed is not None
        and "model facts name a ready licensed artifact at its current digest" in failed,
    )
    tokens = rows(
        env, "SELECT * FROM auto_token_statistics WHERE split_manifest_id=:m", m=fx.manifest_id
    )[0]
    tcols = [c for c in tokens if c not in ("id", "recorded_at")]
    tinsert = (
        f"INSERT INTO auto_token_statistics ({', '.join(tcols)}) VALUES ("
        + ", ".join(f"CAST(:{c} AS jsonb)" if c == "records_over" else f":{c}" for c in tcols)
        + ")"
    )
    tparams = {c: (json.dumps(tokens[c]) if c == "records_over" else tokens[c]) for c in tcols}
    failed = _owner_fails(
        env,
        tinsert,
        **{**tparams, "frozen_manifest_sha256": "2" * 64, "tokenizer_revision": "other"},
    )
    check(
        f"the guard refuses statistics of another frozen hash ({failed})",
        failed is not None
        and "token statistics name a locked manifest of their project at its frozen hash" in failed,
    )


def rows(env: Any, sql: str, **params: Any) -> list[dict[str, Any]]:
    with env.owner.connect() as conn:
        return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]


def _owner_fails(env: Any, sql: str, **params: Any) -> str | None:
    try:
        with env.owner.begin() as conn:
            conn.execute(text(sql), params)
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    return None


def section_faults(env: Any, fx: Any, foreign: Any, art: Artifact, state: dict[str, Any]) -> None:
    # F1: the provider reads another tenant's row (its organization predicates removed), on a
    # session where row-level security does not hide it.
    cross = provider_copy(
        "cross_tenant",
        [
            ("                AutoModelFactsRow.organization_id == org,\n", ""),
            (
                "                    AutoTokenStatisticsRow.organization_id == self._context.organization_id,\n",
                "",
            ),
            (
                ".where(WorkerHardwareProfileRow.organization_id == self._context.organization_id)",
                "",
            ),
        ],
    )
    leaked = owner_inputs(env, foreign.ctx, cross, **ask_for(fx, art))
    check(
        "F1 RED: a provider without its organization predicate hands organization 2 organization 1's facts",
        leaked.model is not None,
    )
    # F2: an expired profile used.
    check(
        "F2 real: the expired profile was treated as absent", state["expired_hardware_real"] is None
    )
    check(
        "F2 RED: without the expiry check the expired profile is used",
        state["expired_hardware_fault"] is not None,
    )
    # F3: facts not bound to the artifact digest.
    other_digest = {**ask_for(fx, art), "weights_digest": "3" * 64}
    real = provider_inputs(env, fx.ctx, **other_digest)
    check("F3 real: facts of another digest are not used", real.model is None)
    unbound = provider_copy(
        "no_digest",
        [
            (
                "                AutoModelFactsRow.weights_digest == _SHA_PREFIX + weights_digest,\n",
                "",
            )
        ],
    )
    check(
        "F3 RED: without the digest predicate the facts of another digest are used",
        provider_inputs(env, fx.ctx, unbound, **other_digest).model is not None,
    )
    # F4: the token report of another manifest used.
    other_manifest = {
        **ask_for(fx, art),
        "split_manifest_id": str(uuid.uuid4()),
        "frozen_manifest_sha256": "4" * 64,
    }
    real = provider_inputs(env, fx.ctx, **other_manifest)
    check(
        "F4 real: another manifest has no token statistics",
        real.model is not None and real.tokens is None,
    )
    any_manifest = provider_copy(
        "any_manifest",
        [
            ("                    AutoTokenStatisticsRow.split_manifest_id == manifest,\n", ""),
            (
                "                    AutoTokenStatisticsRow.frozen_manifest_sha256 == frozen_manifest_sha256,\n",
                "",
            ),
        ],
    )
    check(
        "F4 RED: without the manifest predicates another manifest's report is used",
        provider_inputs(env, fx.ctx, any_manifest, **other_manifest).tokens is not None,
    )


def main() -> None:
    migration_url = split_proof._required_env("SOVRA_DATABASE_URL")
    app_password = split_proof._required_env("SOVRA_APP_DB_PASSWORD")
    # Downgrade by name, not "-1": later migrations will sit on top of 0047, and the round trip
    # must still drop and restore this migration's tables (PR #1152 precedent).
    owner = create_engine(migration_url)
    for args in (["upgrade", "head"], ["downgrade", "0046_review_exports"], ["upgrade", "head"]):
        result = split_proof._alembic(args, migration_url)
        check(f"alembic {' '.join(args)}\n{result.stdout}\n{result.stderr}", result.returncode == 0)
        if result.returncode != 0:
            _finish()
        with owner.connect() as conn:
            present = {
                name
                for (name,) in conn.execute(
                    text(
                        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename"
                        " IN ('auto_model_facts', 'auto_token_statistics',"
                        " 'worker_hardware_profiles')"
                    )
                )
            }
        expected = 0 if args[0] == "downgrade" else 3
        check(
            f"after alembic {' '.join(args)}: {expected} of the 0047 tables ({sorted(present)})",
            len(present) == expected,
        )
    owner.dispose()
    heads = split_proof._alembic(["heads"], migration_url).stdout
    history = split_proof._alembic(["history"], migration_url).stdout
    check(
        f"exactly one Alembic head, with 0047 on its chain ({heads!r})",
        heads.count("(head)") == 1 and "0046_review_exports -> 0047_auto_config_inputs" in history,
    )

    env = split_proof.Env()
    env.owner = create_engine(migration_url)
    app_url = split_proof._app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url)
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    split_proof.seed(env)
    section_catalog(env)
    fx = AutoFixture(env, "auto-p2")
    fx.budget()
    foreign = AutoFixture(env, "auto-p2-foreign", org=2)
    foreign.budget()
    art = Artifact(fx, "auto-base", unit.llama_files())

    with routes_proof.serve_real_app(app_url) as host:
        client = routes_proof.Client(host)
        with Session(env.owner) as session:
            for label, org in (("org1", env.org1), ("org2", env.org2)):
                subject = client.login(label, Role.ML_ENGINEER)
                membership_store.grant_membership(
                    session,
                    organization_id=org,
                    issuer=routes_proof.ISSUER,
                    subject=subject,
                    role=Role.ML_ENGINEER.value,
                )
            session.commit()
        state = section_live(env, client, routes_proof.base_path(fx), fx, art, app_url)
        section_isolation(env, client, fx, foreign, art)
    section_tamper(env, fx, art)
    section_faults(env, fx, foreign, art, state)
    _finish()


if __name__ == "__main__":
    main()
