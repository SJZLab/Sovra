"""`serving stage` / `serving unstage`: stage a served deployment as an immutable candidate and
qualify it with a real smoke through the gateway (FTF-1008-P2; Sections 34-38, 77, 81).

A staging is never a production adoption: it writes only its own `deployment_stagings` row
(FTF-1008-P1) and never touches a model role, a tag, or a gateway alias outside the Factory-owned
staging namespace (`sovra-staging/`). Approval, canary and production belong to FTF-1101/1103/1104.

Order of `stage_candidate`, each refusal typed:
1. the deployment is `ready` (else `deployment_not_ready`); nothing is written before step 5;
2. the serving gate is re-run for the deployment's recorded model version (`approve_for_serving`,
   or `approve_adapter_for_serving` when that version is an adapter): the licence read now, the
   version validated and its role still active. A refusal is the gate's own code;
3. the binding is the deployment's, `registered`, and its alias is in the staging namespace (any
   other alias: `alias_not_staging_namespace`) and names something there (`sovra-staging/`,
   empty or dot-led segments: `staging_alias_invalid`);
4. the binding resolves to the recorded version: the engine's ONE base model is read from the
   engine with the deployment's own key, and the gateway's record of the binding's gateway model
   id must route to `openai/<that model>` at the deployment's serving address. Anything else (an
   adapter route loaded beside the base, another model or address) is REFUSED
   `binding_not_recorded_version`; a record the gateway refuses to give is REFUSED
   `gateway_route_unverified`. A secret, engine or gateway that cannot be read here is BLOCKED
   (`secret_unavailable`, `engine_unreachable`, `gateway_unavailable`, Law 17), nothing written;
5. a `created` staging is written with the deployment's and binding's identity and moved to
   `staging`; then the smoke: ONE bounded, uncached chat call goes through the gateway to the
   binding's gateway model id (never the alias, which the gateway may balance across models).
   The gateway rewrites an answer's `model` to the name it was asked for, so the answer names
   the served model through the gateway's own records: its response headers say the binding's
   gateway entry answered, from the deployment's serving address, with no fallback, and its
   record of that entry (read again) still routes to the recorded version. When the version
   serves tool calls, `check_gateway`'s tool-call round trip must pass on the same gateway model
   id; a gateway that does not answer that round trip (no answer or a 5xx on the request it
   stopped on) is `blocked` too, never a tool-call verdict. A gateway that cannot be reached or
   answers 5xx leaves the staging `blocked`
   (`gateway_unavailable`, Law 17); a refused call (`smoke_refused`), an answer that is no
   completion (no choice carrying an assistant message: `smoke_no_completion`), an answer from
   another entry, backend or model (`smoke_wrong_model`) or a failed tool round trip leaves it
   `failed`;
6. the evidence's SHA-256 binds (deployment, serving config SHA-256, gateway model id, alias, the
   run's nonce, the answering model, the tool verdict);
7. `qualified` is committed in ONE transaction that locks the staging (FOR UPDATE) and the
   deployment (FOR SHARE), re-reads the binding (never row-locked: FTF-1006-P3a-F2 keeps that
   table's only lock on registration), finds them unchanged, locks the version's artifact and
   active role assignments (FOR SHARE: a revocation either committed before or waits for this
   commit) and re-runs the serving gate (`qualify_staging`); any drift or a gate refusal there
   leaves it `failed` with that reason.

A whole stage runs within `STAGE_DEADLINE_S` (20 minutes, a monotonic clock checked before each
call and before the commit; each gateway exchange is itself bounded by the outbound guard, and at
most three run after one check): past it, the stage ends BLOCKED `gateway_unavailable` with cause
`stage_deadline_exceeded`, so a stage's gateway work is over before `STAGE_INTERRUPT_AFTER`.

`unstage`: a `qualified` staging becomes `withdrawn`; one a stage left behind (`created` or
`staging`, unchanged for longer than `STAGE_INTERRUPT_AFTER`) becomes `failed stage_interrupted`.
The binding is left as it is (`serving unregister` removes it). Keys are resolved for a call and
dropped: never printed, logged or stored.

Known limits (FTF-1008-P2 review notes, recorded by the Control plane's ruling, not defects):
- A2: some DB-free kills in tests/tasks/test_ftf_1008_p2.py are a fixture's exception rather than
  an assertion (a non-ready check, the commit's drift skip, the size bound, the cache key); each of
  those clauses is also pinned by a check on the live path.
- A4: `serving_gate`'s adapter branch is unreachable today (`create_deployment` records only
  full-weight versions); if it becomes reachable, `lock_gate_rows` must also lock the base
  version's rows.
- A5: "no tag or alias written" is checked as the proxy's model ids and the role rows; an edit of
  an existing entry's `model_name` would not show there.
- A7: the gateway's record is read before the smoke (the route check) and again after it; a record
  edited and restored between those reads is not seen.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final, Protocol
from urllib.parse import urlencode

__all__ = [
    "ProbeOutcome",
    "STAGE_DEADLINE_S",
    "STAGE_INTERRUPT_AFTER",
    "STAGING_NAMESPACE",
    "SmokeAnswer",
    "StagingOutcome",
    "answered_by_deployment",
    "evidence_sha256",
    "gateway_chat",
    "gateway_route",
    "probe_gateway",
    "routes_to_recorded_version",
    "stage_candidate",
    "unstage",
]

STAGING_NAMESPACE: Final = "sovra-staging/"
NOT_SERVED: Final = "not_served"
SMOKE_TAG: Final = "sovra-staging-smoke"
GATEWAY_UNAVAILABLE: Final = "gateway_unavailable"
DEADLINE_EXCEEDED: Final = "stage_deadline_exceeded"
# a stage's whole budget, checked before each call and before the commit. Each gateway exchange
# is itself bounded (60 s to the headers, 60 s for the body: the outbound guard); the most that
# runs after one check is the tool-call round trip's three exchanges (360 s), so a stage's gateway
# work ends by about 26 minutes -- under STAGE_INTERRUPT_AFTER. The secret reads, the engine read
# and the commit's lock wait have their own bounds; an interrupt and a commit exclude each other
# on the staging row's lock
STAGE_DEADLINE_S: Final = 20 * 60.0
# the tool-call check's code for a request the gateway did not answer with 200
_REQUEST_FAILED: Final = "tool_call_request_failed"
# a name under the namespace: one or more non-empty segments, each starting with a letter or digit
# (inside the alias character set registration admits); `sovra-staging/`, `sovra-staging//x`,
# `sovra-staging/x/` and `sovra-staging/.x` are degenerate
_STAGING_ALIAS: Final = re.compile(r"sovra-staging/[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*")
# longer than any one `serving stage` can run: a stage stops at STAGE_DEADLINE_S, at most the
# tool-call round trip's three bounded exchanges (360 s) after its last check
STAGE_INTERRUPT_AFTER: Final = timedelta(minutes=30)
_SMOKE_MAX_BYTES: Final = 64 * 1024


@dataclass(frozen=True)
class StagingOutcome:
    """The command's answer: never a key."""

    status: str  # QUALIFIED | FAILED | BLOCKED | REFUSED | WITHDRAWN | INTERRUPTED
    code: str | None = None
    staging_id: str | None = None
    alias: str | None = None
    gateway_model_id: str | None = None
    tool_calls: str | None = None  # "verified" | "not_served"
    cause: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("QUALIFIED", "WITHDRAWN", "INTERRUPTED")

    def to_dict(self) -> dict[str, object]:
        body: dict[str, object] = {"status": self.status}
        for name in ("code", "staging_id", "alias", "gateway_model_id", "tool_calls", "cause"):
            value = getattr(self, name)
            if value is not None:
                body[name] = value
        return body


class StagingStore(Protocol):
    def deployment(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> Any: ...

    def binding(self, deployment_id: uuid.UUID, binding_id: uuid.UUID) -> Any: ...

    def connection(self, connection_id: uuid.UUID) -> Any: ...

    def gate(self, project_id: uuid.UUID, model_version_id: uuid.UUID) -> None: ...

    def tool_calls(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> str: ...

    def create(self, deployment_id: uuid.UUID, binding_id: uuid.UUID) -> uuid.UUID: ...

    def transition(
        self, staging_id: uuid.UUID, *, observed: str, state: str, failure_code: str | None = None
    ) -> None: ...

    def qualify(
        self,
        staging_id: uuid.UUID,
        *,
        smoke_evidence_sha256: str,
        project_id: uuid.UUID,
        model_version_id: uuid.UUID,
    ) -> str | None: ...

    def withdraw(
        self, project_id: uuid.UUID, staging_id: uuid.UUID, *, interrupt_after: timedelta
    ) -> bool: ...


@dataclass(frozen=True)
class ProbeOutcome:
    """The tool-call round trip's answer as a stage reads it: `ok`, the probe's own `code`, and
    whether the probe failed because the gateway could not answer (`unavailable`: the request it
    stopped on got no answer or a 5xx), as opposed to answering wrongly."""

    ok: bool
    code: str
    unavailable: bool = False


def probe_gateway(
    check: Callable[..., Any],
    http: Callable[..., tuple[int, bytes]],
    base_url: str,
    model: str,
    api_key: str,
) -> ProbeOutcome:
    """`check(http=...)` is the tool-call check (`ToolCallCompatibility`); its gateway round trip
    runs on `http`, whose statuses are recorded: a refusal on a request that got status 0 (no
    answer) or a 5xx is `unavailable` -- the gateway is out, which is `blocked` (Law 17), never a
    tool-call verdict."""
    statuses: list[int] = []

    def recording(method: str, url: str, **fields: Any) -> tuple[int, bytes]:
        answer = http(method, url, **fields)
        statuses.append(answer[0])
        return answer

    report = check(http=recording).check_gateway(base_url=base_url, model=model, api_key=api_key)
    ok, code = report.ok is True, str(report.code)
    last = statuses[-1] if statuses else 0
    unavailable = not ok and code == _REQUEST_FAILED and (last == 0 or last >= 500)
    return ProbeOutcome(ok, code, unavailable)


def evidence_sha256(
    *,
    deployment_id: str,
    serving_config_sha256: str,
    gateway_model_id: str,
    alias: str,
    nonce: str,
    answered_by: str,
    tool_calls: str,
) -> str:
    """The SHA-256 of the smoke's evidence: what was smoked, on which route, in which run."""
    document = {
        "deployment_id": deployment_id,
        "serving_config_sha256": serving_config_sha256,
        "gateway_model_id": gateway_model_id,
        "alias": alias,
        "nonce": nonce,
        "answered_by": answered_by,
        "tool_calls": tool_calls,
    }
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class SmokeAnswer:
    """What the gateway said about the smoke call: its status (the chat call's, or the record
    read's when the chat answered 200), the model entry and backend that answered (the gateway's
    own response headers), how many fallbacks it tried, and its record of that entry now."""

    status: int
    answered_id: str | None = None
    answered_api_base: str | None = None
    fallbacks: str | None = None
    routed_model: str | None = None
    routed_api_base: str | None = None
    completed: bool = False  # the answer carries a completion: a choice with an assistant message


def _completed(raw: bytes) -> bool:
    """The chat answer is a completion: a JSON object whose `choices` is a non-empty list whose
    first entry carries a `message` from the `assistant` with non-blank text `content` (an answer
    without one -- no choice, no message, null or blank content -- is no smoke)."""
    try:
        document = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False
    choices = document.get("choices") if isinstance(document, dict) else None
    first = choices[0] if isinstance(choices, list) and choices else None
    message = first.get("message") if isinstance(first, dict) else None
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return False
    content = message.get("content")
    return type(content) is str and len(content) > 0 and not content.isspace()


def _lowered(headers: Mapping[str, str]) -> dict[str, list[str]]:
    """Header values by lower-cased name (a name sent twice keeps both values)."""
    lowered: dict[str, list[str]] = {}
    for key, value in headers.items():
        lowered.setdefault(key.lower(), []).append(value)
    return lowered


def _one(values: list[str] | None) -> str | None:
    return values[0] if values is not None and len(values) == 1 else None


def gateway_chat(
    http: Callable[..., tuple[int, Mapping[str, str], bytes]],
    base_url: str,
    model: str,
    api_key: str,
    nonce: str,
) -> SmokeAnswer:
    """ONE chat call through the gateway to `model` (a gateway model id), bypassing the gateway's
    cache, then the gateway's record of that id. The gateway rewrites an answer's `model` to the
    name it was asked for, so the answering entry and backend are read from its own headers
    (`x-litellm-model-id`, `x-litellm-model-api-base`, `x-litellm-attempted-fallbacks`). Status 0
    when a call could not be made."""
    root = base_url.removesuffix("/")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {
        "model": model,
        "messages": [{"role": "user", "content": f"Staging smoke {nonce}. Reply with one word."}],
        "cache": {"no-cache": True},
        "user": SMOKE_TAG,
        "metadata": {"tags": [SMOKE_TAG]},
    }
    status, answer_headers, raw = http(
        "POST",
        f"{root}/v1/chat/completions",
        headers={**headers, "Cache-Control": "no-cache"},
        body=json.dumps(body).encode("utf-8"),
    )
    if status != 200 or len(raw) > _SMOKE_MAX_BYTES:
        return SmokeAnswer(status)
    named = _lowered(answer_headers)
    answered = SmokeAnswer(
        200,
        _one(named.get("x-litellm-model-id")),
        _one(named.get("x-litellm-model-api-base")),
        _one(named.get("x-litellm-attempted-fallbacks")),
    )
    route = gateway_route(http, root, model, api_key)
    if route.status != 200:
        return SmokeAnswer(route.status)
    return SmokeAnswer(
        200,
        answered.answered_id,
        answered.answered_api_base,
        answered.fallbacks,
        route.routed_model,
        route.routed_api_base,
        _completed(raw),
    )


def gateway_route(
    http: Callable[..., tuple[int, Mapping[str, str], bytes]],
    base_url: str,
    model: str,
    api_key: str,
) -> SmokeAnswer:
    """The gateway's record of the gateway model id `model`: the model and api base it routes to
    (`routed_model`, `routed_api_base`; None when the record does not name them for exactly
    this id). Status 0 when the call could not be made."""
    root = base_url.removesuffix("/")
    status, _, raw = http(
        "GET",
        f"{root}/model/info?{urlencode({'litellm_model_id': model})}",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    if status != 200:
        return SmokeAnswer(status)
    try:
        listing = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return SmokeAnswer(200)
    data = listing.get("data") if isinstance(listing, dict) else None
    entry = data[0] if isinstance(data, list) and len(data) == 1 else None
    params = entry.get("litellm_params") if isinstance(entry, dict) else None
    info = entry.get("model_info") if isinstance(entry, dict) else None
    if not isinstance(params, dict) or not isinstance(info, dict) or info.get("id") != model:
        return SmokeAnswer(200)
    routed_model, routed_base = params.get("model"), params.get("api_base")
    return SmokeAnswer(
        200,
        routed_model=routed_model if type(routed_model) is str else None,
        routed_api_base=routed_base if type(routed_base) is str else None,
    )


def routes_to_recorded_version(route: SmokeAnswer, served: str, api_base: str) -> bool:
    """The gateway routes the binding's model id to the deployment's recorded version: the
    engine's ONE base model (`served`, what `serving start` launched from the recorded version's
    weights; an adapter loaded beside it is listed with a parent and is never `served`) at the
    deployment's own serving address."""
    return route.routed_model == f"openai/{served}" and route.routed_api_base == api_base


def answered_by_deployment(answer: SmokeAnswer, model_id: str, served: str, api_base: str) -> bool:
    """The smoke was answered by the binding's own gateway entry, from the deployment's serving
    address, with no fallback, and the gateway routes that entry to the engine's served model."""
    return (
        answer.answered_id == model_id
        and answer.answered_api_base == api_base
        and answer.fallbacks == "0"
        and answer.routed_model == f"openai/{served}"
        and answer.routed_api_base == api_base
    )


def stage_candidate(
    *,
    store: StagingStore,
    resolve: Callable[[str], str],
    engine_models: Callable[[str, str], str | None],
    gateway_chat: Callable[[str, str, str, str], SmokeAnswer],
    gateway_route: Callable[[str, str, str], SmokeAnswer],
    gateway_probe: Callable[[str, str, str], Any],
    project_id: uuid.UUID,
    deployment_id: uuid.UUID,
    binding_id: uuid.UUID,
    nonce: str,
    clock: Callable[[], float] = time.monotonic,
    deadline_s: float = STAGE_DEADLINE_S,
) -> StagingOutcome:
    """`gateway_chat(base_url, gateway_model_id, management_key, nonce)` is `gateway_chat` above
    bound to the connection's policy; `gateway_probe(base_url, model, management_key)` is
    `check_gateway`; `gateway_route(base_url, gateway_model_id, management_key)` is
    `gateway_route` above; `engine_models(endpoint, engine_key)` is the engine's served model.
    The whole stage runs within `deadline_s` on `clock`, checked before each call it makes and
    before the commit: past it, the stage ends BLOCKED `gateway_unavailable` with cause
    `stage_deadline_exceeded` and never qualifies."""
    started = clock()

    def late() -> bool:
        return clock() - started > deadline_s

    from app.serving.serving_deployment_store import ServingDeploymentError

    deployment = store.deployment(project_id, deployment_id)
    if deployment.state != "ready":
        return StagingOutcome("REFUSED", "deployment_not_ready")
    version_id = uuid.UUID(str(deployment.model_version_id))
    try:
        store.gate(project_id, version_id)
    except ServingDeploymentError as exc:
        return StagingOutcome("REFUSED", exc.code)
    binding = store.binding(deployment_id, binding_id)
    if binding is None:
        return StagingOutcome("REFUSED", "binding_not_found")
    if str(binding.deployment_id) != str(deployment_id):
        return StagingOutcome("REFUSED", "binding_not_of_deployment")
    if binding.state != "registered" or not binding.gateway_model_id:
        return StagingOutcome("REFUSED", "binding_not_registered")
    alias, model_id = str(binding.alias), str(binding.gateway_model_id)
    if not alias.startswith(STAGING_NAMESPACE):
        return StagingOutcome("REFUSED", "alias_not_staging_namespace", alias=alias)
    if _STAGING_ALIAS.fullmatch(alias) is None:
        return StagingOutcome("REFUSED", "staging_alias_invalid", alias=alias)
    connection = store.connection(binding.connection_id)

    def blocked(code: str, cause: str | None = None) -> StagingOutcome:
        return StagingOutcome("BLOCKED", code, alias=alias, gateway_model_id=model_id, cause=cause)

    if not connection.management_secret_ref or not deployment.engine_key_ref:
        return blocked("secret_unavailable")
    try:
        management_key = resolve(connection.management_secret_ref)
        engine_key = resolve(deployment.engine_key_ref)
    except Exception:  # noqa: BLE001 -- a secret backend failure is typed, never shown
        return blocked("secret_unavailable")
    served = engine_models(deployment.endpoint, engine_key)
    del engine_key
    if served is None:
        del management_key
        return blocked("engine_unreachable")
    # before anything is written: the binding's gateway model id must route to the deployment's
    # recorded version (never an adapter loaded beside it, nor any other model or address)
    api_base = f"http://{deployment.endpoint}/v1"
    if late():
        del management_key
        return blocked(GATEWAY_UNAVAILABLE, DEADLINE_EXCEEDED)
    try:
        route = gateway_route(connection.base_url, model_id, management_key)
    except Exception:  # noqa: BLE001 -- a call that cannot be made is an unreachable gateway
        route = SmokeAnswer(0)
    if route.status == 0 or route.status >= 500:
        del management_key
        return blocked("gateway_unavailable")
    if route.status != 200:
        del management_key
        return StagingOutcome("REFUSED", "gateway_route_unverified", alias=alias)
    if not routes_to_recorded_version(route, served, api_base):
        del management_key
        return StagingOutcome("REFUSED", "binding_not_recorded_version", alias=alias)
    if late():
        del management_key
        return blocked(GATEWAY_UNAVAILABLE, DEADLINE_EXCEEDED)
    # FTF-1006-P2b-A1: the deployment's own compiled parser, never its version's record
    tool_calls = store.tool_calls(project_id, deployment_id)
    staging = store.create(deployment_id, binding_id)
    store.transition(staging, observed="created", state="staging")

    def ended(state: str, code: str, cause: str | None = None) -> StagingOutcome:
        store.transition(staging, observed="staging", state=state, failure_code=code)
        return StagingOutcome(state.upper(), code, str(staging), alias, model_id, cause=cause)

    if late():
        del management_key
        return ended("blocked", GATEWAY_UNAVAILABLE, DEADLINE_EXCEEDED)
    try:
        answer = gateway_chat(connection.base_url, model_id, management_key, nonce)
    except Exception:  # noqa: BLE001 -- a call that cannot be made is an unreachable gateway
        answer = SmokeAnswer(0)
    if answer.status == 0 or answer.status >= 500:
        del management_key
        return ended("blocked", "gateway_unavailable")
    if answer.status != 200:
        del management_key
        return ended("failed", "smoke_refused")
    if answer.completed is not True:
        del management_key
        return ended("failed", "smoke_no_completion")
    if not answered_by_deployment(answer, model_id, served, api_base):
        del management_key
        return ended("failed", "smoke_wrong_model")
    verdict = NOT_SERVED
    if tool_calls != NOT_SERVED:
        if late():
            del management_key
            return ended("blocked", GATEWAY_UNAVAILABLE, DEADLINE_EXCEEDED)
        try:
            report = gateway_probe(connection.base_url, model_id, management_key)
            ok, cause = report.ok is True, str(report.code)
            unavailable = getattr(report, "unavailable", False) is True
        except Exception:  # noqa: BLE001 -- a probe that cannot run is a failed probe
            ok, cause, unavailable = False, "tool_call_probe_error", False
        if unavailable:
            del management_key
            return ended("blocked", "gateway_unavailable", cause)
        if not ok:
            del management_key
            return ended("failed", "smoke_tool_call_unverified", cause)
        verdict = "verified"
    del management_key
    evidence = evidence_sha256(
        deployment_id=str(deployment_id),
        serving_config_sha256=str(deployment.serving_config_sha256),
        gateway_model_id=model_id,
        alias=alias,
        nonce=nonce,
        answered_by=f"openai/{served}@{api_base}",
        tool_calls=verdict,
    )
    if late():
        return ended("blocked", GATEWAY_UNAVAILABLE, DEADLINE_EXCEEDED)
    refused = store.qualify(
        staging, smoke_evidence_sha256=evidence, project_id=project_id, model_version_id=version_id
    )
    if refused is not None:
        return StagingOutcome("FAILED", refused, str(staging), alias, model_id)
    return StagingOutcome("QUALIFIED", None, str(staging), alias, model_id, tool_calls=verdict)


def unstage(
    *,
    store: StagingStore,
    project_id: uuid.UUID,
    staging_id: uuid.UUID,
    interrupt_after: timedelta = STAGE_INTERRUPT_AFTER,
) -> StagingOutcome:
    """A `qualified` staging becomes `withdrawn` (its binding is left for `serving unregister`).
    A staging a stage left behind -- still `created` or `staging`, unchanged for longer than
    `interrupt_after` by the database's clock -- becomes `failed stage_interrupted`
    (INTERRUPTED), so the deployment can be staged again; a younger one is refused
    `staging_in_progress`."""
    interrupted = store.withdraw(project_id, staging_id, interrupt_after=interrupt_after)
    if interrupted:
        return StagingOutcome("INTERRUPTED", "stage_interrupted", str(staging_id))
    return StagingOutcome("WITHDRAWN", None, str(staging_id))
