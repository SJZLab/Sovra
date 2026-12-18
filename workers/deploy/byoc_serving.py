"""FTF-1003-P4 -- vLLM serving on a customer Kubernetes cluster (BYOC), Control-plane rulings
2026-12-02.

The serving engine runs as one FTF-0804 Job (restartPolicy Never, backoffLimit 0,
activeDeadlineSeconds = the declared maximum serving duration) whose single container runs
`python -m workers.deploy serving pod` (serving_pod.py: the verified compile that must reproduce
this controller's plan, the installed-engine identity, the bounded front, the supervised engine).
Everything around it is reused, not rebuilt:

  * `ServingKubernetesProvider` is the FTF-0804 `BYOCKubernetesProvider` (admission through
    FTF-0805 `admit_provisioning`, the namespace/tenant checks, the GPU pool, the durable job lease,
    the signed Job identity, the template-drift check, verified deletion) with the serving
    container's additions: its port (no hostPort), the endpoint key by `secretKeyRef` to the
    declared Secret, the declared weights claim mounted read-only, and a kubelet readinessProbe on
    the pod's own `/health/ready`. Before anything is created the serving pod is dry-run on the
    server and re-checked (`pod_exposure`); afterwards a ClusterIP Service and the isolation +
    declared-client ingress NetworkPolicies are dry-run, re-checked (`service_exposure`,
    `ingress_exposure`), created and read back. A finding at any step removes what was created
    and releases the lease. Deletion removes the Service and policies before the Job.
  * `ByocServingController` keeps the same `serving_deployments` record as the local controller
    (provider `byoc_kubernetes`). Its lifecycle comes from the Job's verified state and the pod's
    readiness, never from a guess: ready only while the Job reports a Ready pod (the kubelet's
    probe of the pod's own `/health/ready`, which is the engine's health plus the authenticated,
    uncached inference probe). A failed Job ends the record `failed` with a typed code --
    `serving_duration_elapsed` when Kubernetes ended it at the declared maximum duration -- then the
    objects are deleted, verified gone, the lease released and the record `terminated`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast

from workers.deploy.adapters.vllm_adapter.serving_config_compiler import (
    VLLM_PINNED_VERSION,
    ApprovedAdapterRef,
    VerifiedArtifactRef,
    VllmServingConfigError,
    plan_serving_inputs,
)
from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import (
    _CONTROLLER_KEYS,
    ADAPTER_VERSIONS_KEY,
    ENGINE_HOST,
    ServingOutcome,
    ServingStatus,
    ServingStore,
    resolve_adapter_versions,
)
from workers.deploy.byoc_serving_manifests import (
    ClientSelector,
    ServingPodDeclaration,
    build_network_policies,
    build_service,
    ingress_exposure,
    pod_exposure,
    service_exposure,
    serving_container_additions,
)
from workers.deploy.serving_pod import (
    POD_OUTCOME_CODES,
    POD_PROBE_INTERVAL_S,
    POD_STARTUP_FLOOR_S,
    POD_STOP_GRACE_S,
    TERMINATION_MESSAGE_MAX_BYTES,
    PodPlan,
    plan_arguments,
    pod_declaration,
)
from workers.training.byoc_kubernetes_provider import (
    DELETE_TIMEOUT_SECONDS,
    KUBECTL_TIMEOUT_SECONDS,
    LEASE_LABEL,
    BYOCKubernetesProvider,
    KubernetesJobLease,
    KubernetesJobRequest,
    KubernetesJobStatus,
    _api_error,
    _ClusterUnreadable,
    _dict,
    _first_line,
)

PROVIDER: Final = "byoc_kubernetes"
# The production pod entry. A test-side entry is only ever passed in by a test (no default).
POD_ENTRY: Final = ("python", "-m", "workers.deploy", "serving", "pod")
_OUTCOME: Final = re.compile(r'"outcome": "([a-z][a-z0-9_]{0,63})"')
_KEY: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_DIGEST_IMAGE: Final = re.compile(r"[a-z0-9./_:-]{1,255}@sha256:[0-9a-f]{64}")
# what each Job reading means for a live record
_LIVE: Final = frozenset({"starting", "ready", "unknown"})
# Past the `_LIVE` guard a record's state is one of these exact strings, so what a not-ready
# reading means for it, and whether a reading leaves it unchanged, are table lookups on the
# canonical value (no second comparison that could tolerate a non-canonical spelling).
_NOT_READY: Final[Mapping[str, str]] = {
    "starting": "starting",
    "ready": "unknown",
    "unknown": "unknown",
}
_UNCHANGED: Final = frozenset((state, state) for state in _LIVE)
_CLOSED: Final[Mapping[str, bool]] = {"terminated": True}
TEMPLATE_REF_PREFIX: Final = "serving-template:sha256:"


class ServingPodRefused(ValueError):
    """The built serving pod has an exposure or probe finding (see `pod_exposure`)."""

    def __init__(self, findings: list[str]) -> None:
        super().__init__(",".join(findings))
        self.findings = tuple(findings)


class ServingKubernetesProvider(BYOCKubernetesProvider):
    """FTF-0804's provider with the serving container's additions (see the module docstring)."""

    WORKLOAD = "serving"

    def __init__(self, *, serving: ServingPodDeclaration, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._serving = serving

    def _template_refs(self, projection: Mapping[str, object]) -> frozenset[str]:
        # The pod's plan travels in its command as `--plan-part` chunks, beside the image, args,
        # env, mounts and the readiness probe: the digest of the admitted template's compared
        # fields is signed into the Job's identity, so a Job carrying any other plan, entry,
        # image or probe than the one the controller admitted never verifies (reads as no Job).
        canonical = json.dumps(projection, sort_keys=True, separators=(",", ":"))
        return frozenset({TEMPLATE_REF_PREFIX + hashlib.sha256(canonical.encode()).hexdigest()})

    def _pod_manifest(self, policy: Any, request: Any, name: str, lease_id: str, pool: Any) -> Any:
        target, pod = super()._pod_manifest(policy, request, name, lease_id, pool)
        additions = serving_container_additions(self._serving)
        spec = cast(dict, pod["spec"])
        container = spec["containers"][0]
        container["ports"] = additions["ports"]
        container["env"] = additions["env"]
        container["volumeMounts"] = [*container["volumeMounts"], additions["volumeMount"]]
        container["readinessProbe"] = additions["readinessProbe"]
        container["terminationMessagePath"] = additions["terminationMessagePath"]
        container["terminationMessagePolicy"] = additions["terminationMessagePolicy"]
        spec["volumes"] = [*spec["volumes"], additions["volume"]]
        if self._serving.priority_class is not None:
            # FTF-R008-P2c-S: the declared class, from configuration only (never a request).
            spec["priorityClassName"] = self._serving.priority_class
        findings = pod_exposure(pod, self._serving)
        if findings:
            # The builder never hands the API server a pod it would itself refuse.
            raise ServingPodRefused(findings)
        return target, pod

    def _template_drift(
        self, job: Mapping[str, object], admitted: Mapping[str, object], sent: Mapping[str, object]
    ) -> list[str]:
        """FTF-0804's drift check plus, when a class is declared, the PriorityClass: the live
        Job's template keeps the class that was sent (the API server's Priority plugin resolves
        it on the pod, never on the template, so it is compared with what was sent, as
        tolerations are). Undeclared, the template's class is the cluster's business, as before."""
        drift = super()._template_drift(job, admitted, sent)
        if self._serving.priority_class is not None:
            template = _dict(_dict(_dict(job).get("spec")).get("template"))
            live = _dict(template.get("spec")).get("priorityClassName")
            if live != self._serving.priority_class:
                drift.append("priorityClassName")
        return drift

    # -- before anything exists ----------------------------------------------------------------

    def preflight(self, request: KubernetesJobRequest) -> list[str] | str:
        """The serving pod as the API server would admit it (server dry run), re-checked for any
        exposure. A list of findings (empty = clean), or what could not be checked."""
        if self._admission is None:
            return "admission_not_configured"
        try:
            _target, pod = self._pod_manifest(
                self._admission, request, "sovra-serving-preflight", str(uuid.uuid4()), None
            )
        except ServingPodRefused as exc:
            return list(exc.findings)
        except ValueError:
            return "invalid_request"
        admitted = self._dry_run(pod)
        if not isinstance(admitted, dict):
            return admitted
        return pod_exposure(admitted, self._serving)

    def _dry_run(self, manifest: Mapping[str, object]) -> dict | str:
        result = self._kubectl(
            ("create", "--dry-run=server", "-o", "json", "-f", "-"),
            stdin=_json(manifest),
            timeout=KUBECTL_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            return "dry_run_refused"
        try:
            document = json.loads(result.stdout)
        except ValueError:
            return "dry_run_unreadable"
        return document if isinstance(document, dict) else "dry_run_unreadable"

    # -- around the Job ------------------------------------------------------------------------

    def service_name(self, lease_id: str) -> str:
        return f"sovra-serve-{uuid.UUID(lease_id).hex[:20]}"

    def expose(self, lease_id: str) -> str | None:
        """Create the ClusterIP Service and the two NetworkPolicies for the lease's pods, each dry
        run, re-checked, created and read back. None when exposed exactly as built; otherwise what
        failed (the caller terminates the lease, which deletes whatever was created)."""
        name = self.service_name(lease_id)
        labels = {**self._tenant_labels(), LEASE_LABEL: lease_id}
        selector = {LEASE_LABEL: lease_id}
        service = build_service(
            name=name,
            namespace=self._namespace,
            labels=labels,
            selector=selector,
            port=self._serving.front_port,
        )
        policies = build_network_policies(
            name=name,
            namespace=self._namespace,
            organization_id=self._org,
            project_id=self._project,
            selector=selector,
            declaration=self._serving,
        )
        for policy in policies:
            _dict(policy["metadata"])["labels"] = {
                **_dict(_dict(policy["metadata"]).get("labels")),
                **labels,
            }
        for manifest in (*policies, service):
            for stage, submit in (("dry_run", self._dry_run), ("created", self._create)):
                live = submit(manifest)
                if not isinstance(live, dict):
                    return live
                findings = self._exposure(manifest, live)
                if findings:
                    return f"{stage}_exposed:{','.join(findings)}"
        return None

    def _create(self, manifest: Mapping[str, object]) -> dict | str:
        result = self._kubectl(
            ("create", "-o", "json", "-f", "-"),
            stdin=_json(manifest),
            timeout=KUBECTL_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            return "create_refused"
        metadata = _dict(manifest.get("metadata"))
        kind = str(manifest.get("kind")).lower()
        try:
            live = self._get_json(("-n", self._namespace, "get", kind, str(metadata.get("name"))))
        except _ClusterUnreadable:
            return "readback_failed"
        return live if isinstance(live, dict) else "readback_failed"

    def _exposure(self, built: Mapping[str, object], live: Mapping[str, object]) -> list[str]:
        kind = built.get("kind")
        if not self._owned(
            live, _dict(_dict(built.get("metadata")).get("labels")).get(LEASE_LABEL)
        ):
            return ["labels"]
        if kind == "Service":
            findings = service_exposure(live)
            if _dict(live.get("spec")).get("selector") != _dict(built.get("spec")).get("selector"):
                findings.append("selector")
            return findings
        spec, expected = _dict(live.get("spec")), _dict(built.get("spec"))
        if expected.get("policyTypes") == ["Ingress"]:
            findings = ingress_exposure(live, self._serving)
        else:
            # the isolation policy: deny everything, exactly as built
            findings = [
                key
                for key in ("podSelector", "policyTypes", "ingress", "egress")
                if spec.get(key, []) != expected.get(key)
            ]
        if spec.get("podSelector") != expected.get("podSelector"):
            findings.append("podSelector")
        return findings

    def _delete_and_verify(self, name: str, lease_id: str) -> str | None:
        """The Service and policies first (the endpoint disappears before the engine stops),
        then FTF-0804's verified Job deletion."""
        withdrawn = self.withdraw_exposure(lease_id)
        if withdrawn is not None:
            return withdrawn
        return super()._delete_and_verify(name, lease_id)

    def withdraw_exposure(self, lease_id: str) -> str | None:
        """Delete the lease's Service and policies (selected by the tenant and lease labels this
        provider put on them) and verify none remain. None when gone; otherwise what failed."""
        deleted = self._kubectl(
            (
                "-n",
                self._namespace,
                "delete",
                "service,networkpolicy",
                "-l",
                self._selector(lease_id),
                "--wait=true",
                f"--timeout={DELETE_TIMEOUT_SECONDS}s",
            ),
            timeout=DELETE_TIMEOUT_SECONDS + 30,
        )
        if deleted.returncode != 0 and not _api_error(deleted, "NotFound"):
            return _first_line(deleted)
        try:
            left = len(self._list("services", lease_id)) + len(
                self._list("networkpolicies", lease_id)
            )
        except _ClusterUnreadable as exc:
            return str(exc)
        if left:
            return f"{left} serving object(s) of the job remain"
        return None

    def pod_ready(self, lease_id: str) -> bool:
        """A pod of THIS verified Job (its controller ownerReference names the Job's uid) that
        carries the tenant and lease labels and whose kubelet Ready condition is True."""
        job = self._job_for("get_status", lease_id)
        if not isinstance(job, dict):
            return False
        uid = _dict(job.get("metadata")).get("uid")
        try:
            pods = self._list("pods", lease_id)
        except _ClusterUnreadable:
            return False
        for pod in pods:
            status = _dict(pod.get("status"))
            owned = _job_owned(pod, uid)
            ready = any(
                isinstance(c, dict) and (c.get("type"), c.get("status")) == ("Ready", "True")
                for c in status.get("conditions") or []
            )
            if uid and owned and ready and self._owned(pod, lease_id):
                return True
        return False

    def termination_message(self, lease_id: str) -> str | None:
        """The serving container's termination message on THIS lease's own pods (the same
        labelled pod list `pod_ready` reads: no other namespace, no other verb), from pods the
        lease's verified Job controls, newest pod first, cut to TERMINATION_MESSAGE_MAX_BYTES.
        None when there is none or the cluster cannot be read. Untrusted pod output: the
        controller accepts only a known typed code."""
        job = self._job_for("get_status", lease_id)
        if not isinstance(job, dict):
            return None
        uid = _dict(job.get("metadata")).get("uid")
        try:
            listed = self._list("pods", lease_id)
        except _ClusterUnreadable:
            return None
        # `_list` keeps only pods whose labels name this tenant and this lease (`_owned`); a pod
        # another principal labelled alike is not the verified Job's own, so it is never read.
        pods = [pod for pod in listed if uid and _job_owned(pod, uid)]
        pods.sort(key=lambda p: str(_dict(p.get("metadata")).get("creationTimestamp", "")))
        for pod in reversed(pods):
            for status in _dict(pod.get("status")).get("containerStatuses") or []:
                if not isinstance(status, dict):
                    continue
                for state in (_dict(status.get("state")), _dict(status.get("lastState"))):
                    message = _dict(state.get("terminated")).get("message")
                    if isinstance(message, str) and message:
                        raw = message.encode("utf-8")[:TERMINATION_MESSAGE_MAX_BYTES]
                        return raw.decode("utf-8", errors="ignore")
        return None

    def deadline_elapsed(self, lease_id: str) -> bool:
        """True when Kubernetes failed the Job at its activeDeadlineSeconds."""
        job = self._job_for("get_status", lease_id)
        if not isinstance(job, dict):
            return False
        for condition in _dict(job.get("status")).get("conditions") or []:
            if (
                isinstance(condition, dict)
                and condition.get("type") in ("Failed", "FailureTarget")
                and condition.get("status") == "True"
                and condition.get("reason") == "DeadlineExceeded"
            ):
                return True
        return False


def _job_owned(pod: Mapping[str, object], uid: object) -> bool:
    """The pod's controlling owner is the Job whose uid the lease's verified Job carries."""
    return any(
        isinstance(ref, dict)
        and (ref.get("kind"), ref.get("uid"), ref.get("controller")) == ("Job", uid, True)
        for ref in _dict(pod.get("metadata")).get("ownerReferences") or []
    )


def _outcome(
    status: str,
    code: str | None = None,
    deployment: Any = None,
    *,
    blocked_external: bool = False,
) -> ServingOutcome:
    return ServingOutcome(status, code, deployment, blocked_external, provider=PROVIDER)


def _status(deployment: Any, observed_state: str, observation: str) -> ServingStatus:
    return ServingStatus(deployment, observed_state, observation, provider=PROVIDER)


def _json(manifest: Mapping[str, object]) -> str:
    return json.dumps(manifest)


# -- the controller ------------------------------------------------------------------------------


@dataclass(frozen=True)
class ByocServingSettings:
    """The operator's serving declaration for one namespace (env `SOVRA_SERVING_BYOC_*`)."""

    image: str
    engine_port: int
    serving: ServingPodDeclaration
    cpu_millicores: int
    memory_mib: int
    ephemeral_storage_mib: int
    gpu_count: int
    max_serving_seconds: int
    startup_timeout_s: float = 900.0
    poll_interval_s: float = 5.0
    # FTF-1006-P2b-A2-F1: allowance for clock skew between this controller and the pod's node
    # (normal NTP skew) and for reporting, kept between the pod's deadline and this controller's
    # own close (`SOVRA_SERVING_POD_DEADLINE_BUFFER_S`)
    pod_deadline_buffer_s: float = 30.0

    def __post_init__(self) -> None:
        if not _DIGEST_IMAGE.fullmatch(self.image):
            raise ValueError("the serving image must be pinned by sha256 digest")
        if type(self.engine_port) is not int or not 1024 <= self.engine_port <= 65535:
            raise ValueError("the engine port must lie in [1024, 65535]")
        if self.engine_port == self.serving.front_port:
            raise ValueError("the engine and front ports must differ")
        if (
            type(self.max_serving_seconds) is not int
            or not 60 <= self.max_serving_seconds <= 7 * 24 * 3600
        ):
            raise ValueError("the maximum serving duration must lie in [60 s, 7 days]")
        if not 0 <= self.pod_deadline_buffer_s <= 600:
            raise ValueError("the pod deadline buffer must lie in [0 s, 600 s]")
        if not self.startup_timeout_s - self.pod_deadline_margin_s >= POD_STARTUP_FLOOR_S:
            raise ValueError(
                "the startup timeout leaves a pod less than its startup floor before its "
                "deadline: raise it or lower the pod deadline buffer"
            )

    @property
    def pod_deadline_margin_s(self) -> float:
        """FTF-1006-P2b-A2-F1: how far ahead of this controller's own close the pod's absolute
        deadline is set, so this controller reads the pod's own ending first: past its deadline
        the pod notices within one probe round (`readiness_window_s` at its probe interval),
        stops its engine within its stop grace, and this controller reads the ended Job within
        one poll interval; the declared buffer covers clock skew between the two."""
        from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import (
            readiness_window_s,
        )

        return (
            self.pod_deadline_buffer_s
            + readiness_window_s(POD_PROBE_INTERVAL_S)
            + POD_STOP_GRACE_S
            + self.poll_interval_s
        )

    @classmethod
    def from_environment(cls, env: Mapping[str, str]) -> ByocServingSettings:
        def required(name: str) -> str:
            value = env.get(name, "")
            if not value:
                raise ValueError(f"{name} is not set")
            return value

        def labels(name: str) -> dict[str, str]:
            raw = env.get(name, "")
            pairs = [p for p in raw.split(",") if p]
            if not all("=" in p for p in pairs):
                raise ValueError(f"{name} must be key=value pairs")
            return dict(p.split("=", 1) for p in pairs)

        return cls(
            image=required("SOVRA_SERVING_BYOC_IMAGE"),
            engine_port=int(required("SOVRA_SERVING_ENGINE_PORT")),
            serving=ServingPodDeclaration(
                weights_claim=required("SOVRA_SERVING_BYOC_WEIGHTS_CLAIM"),
                weights_mount=env.get("SOVRA_SERVING_BYOC_WEIGHTS_MOUNT", "/weights"),
                api_key_secret=required("SOVRA_SERVING_BYOC_KEY_SECRET"),
                api_key_secret_key=required("SOVRA_SERVING_BYOC_KEY_SECRET_KEY"),
                front_port=int(required("SOVRA_SERVING_PORT")),
                client=ClientSelector(
                    labels("SOVRA_SERVING_BYOC_CLIENT_NAMESPACE_LABELS"),
                    labels("SOVRA_SERVING_BYOC_CLIENT_POD_LABELS"),
                ),
                # FTF-R008-P2c-S: unset, no class; set (even empty), it must be a valid class.
                priority_class=env.get("SOVRA_SERVING_BYOC_PRIORITY_CLASS"),
            ),
            cpu_millicores=int(env.get("SOVRA_SERVING_BYOC_CPU_MILLICORES", "4000")),
            memory_mib=int(env.get("SOVRA_SERVING_BYOC_MEMORY_MIB", "32768")),
            ephemeral_storage_mib=int(env.get("SOVRA_SERVING_BYOC_EPHEMERAL_MIB", "20480")),
            gpu_count=int(env.get("SOVRA_SERVING_BYOC_GPU_COUNT", "1")),
            max_serving_seconds=int(required("SOVRA_SERVING_BYOC_MAX_SERVING_SECONDS")),
            startup_timeout_s=float(env.get("SOVRA_SERVING_STARTUP_TIMEOUT_S", "900")),
            poll_interval_s=float(env.get("SOVRA_SERVING_PROBE_INTERVAL_S", "5")),
            pod_deadline_buffer_s=float(env.get("SOVRA_SERVING_POD_DEADLINE_BUFFER_S", "30")),
        )

    @property
    def key_reference(self) -> str:
        return (
            f"kubernetes-secret://{self.serving.api_key_secret}/{self.serving.api_key_secret_key}"
        )


class ByocServingController:
    def __init__(
        self,
        *,
        organization_id: uuid.UUID,
        settings: ByocServingSettings,
        store: ServingStore,
        provider: ServingKubernetesProvider,
        namespace: str,
        pod_entry: tuple[str, ...],
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
        emit: Callable[[dict[str, object]], None] = lambda _event: None,
    ) -> None:
        self._organization_id = organization_id
        self._settings = settings
        self._store = store
        self._provider = provider
        self._namespace = namespace
        self._pod_entry = pod_entry
        self._clock = clock
        self._sleep = sleep
        self._wall_clock = wall_clock
        self._emit = emit

    # -- start ---------------------------------------------------------------------------------

    def start(
        self,
        *,
        project_id: uuid.UUID,
        model_version_id: uuid.UUID,
        deployment_key: str,
        serving: Mapping[str, object],
    ) -> ServingOutcome:
        from app.serving.serving_deployment_store import ServingDeploymentError

        if not isinstance(deployment_key, str) or _KEY.fullmatch(deployment_key) is None:
            return _outcome("REFUSED", "invalid_request")
        if set(serving) & _CONTROLLER_KEYS:
            return _outcome("REFUSED", "serving_flag_not_allowed")
        try:
            approved = self._store.approve(project_id, model_version_id)
        except ServingDeploymentError as exc:
            return _outcome("REFUSED", exc.code)
        adapters = resolve_adapter_versions(self._store, project_id, serving)
        if isinstance(adapters, ServingOutcome):
            return adapters
        deployment_id = uuid.uuid4()
        mount = Path(self._settings.serving.weights_mount)
        artifact = VerifiedArtifactRef(
            organization_id=approved.organization_id,
            project_id=approved.project_id,
            model_version_id=approved.model_version_id,
            approved_root=mount,
            source_uri=approved.source_uri,
            registry_weights_digest=approved.weights_digest,
            tool_call_parser=approved.tool_call_parser,
        )
        declaration = pod_declaration(
            self._settings.key_reference, self._settings.engine_port, mount
        )
        # each adapter lies on the same read-only weights claim, at the approved version's own
        # recorded location under the mount; the request supplies no path
        references = tuple(
            ApprovedAdapterRef(
                name=name,
                organization_id=adapter.organization_id,
                project_id=adapter.project_id,
                model_version_id=adapter.model_version_id,
                approved_root=mount,
                source_uri=adapter.source_uri,
                registry_weights_digest=adapter.weights_digest,
                base_weights_digest=adapter.base_weights_digest,
            )
            for name, adapter in adapters.items()
        )
        engine_request = dict(serving)
        # the version ids are this controller's own key: they never travel to the pod
        engine_request.pop(ADAPTER_VERSIONS_KEY, None)
        request = {
            **engine_request,
            "organization_id": approved.organization_id,
            "project_id": approved.project_id,
            "model_version_id": approved.model_version_id,
            "deployment_id": deployment_key,
            "host": ENGINE_HOST,
            "port": self._settings.engine_port,
        }
        try:
            planned = plan_serving_inputs(
                request, declaration=declaration, artifact=artifact, adapters=references
            )
        except VllmServingConfigError as exc:
            return _outcome("REFUSED", exc.code)
        plan = PodPlan(
            request=request,
            artifact=artifact,
            declaration=declaration,
            serving_config_sha256=planned.serving_config_sha256,
            front_port=self._settings.serving.front_port,
            engine_port=self._settings.engine_port,
            deployment_id=str(deployment_id),
            adapters=references,
            # FTF-1006-P2b-A2-F1: an absolute deadline ahead of this controller's own close (which
            # starts later, once the Job exists): the pod's schedule and pull time come out of
            # its budget, so it always ends first and reports its own cause
            startup_deadline_utc=self._wall_clock()
            + self._settings.startup_timeout_s
            - self._settings.pod_deadline_margin_s,
        )
        job = KubernetesJobRequest(
            holder_ref=f"serving:{project_id}:{deployment_key}",
            image=self._settings.image,
            command=(*self._pod_entry, *plan_arguments(plan)),
            cpu_millicores=self._settings.cpu_millicores,
            memory_mib=self._settings.memory_mib,
            ephemeral_storage_mib=self._settings.ephemeral_storage_mib,
            gpu_count=self._settings.gpu_count,
            active_deadline_seconds=self._settings.max_serving_seconds,
        )
        findings = self._provider.preflight(job)
        if isinstance(findings, str):
            return _outcome("BLOCKED", "serving_preflight_failed", blocked_external=True)
        if findings:
            return _outcome("REFUSED", "serving_pod_exposed")
        lease = self._provider.provision_now(job)
        if not isinstance(lease, KubernetesJobLease):
            code = getattr(lease, "code", "job_state_unknown")
            if code == "holder_conflict":
                return _outcome("REFUSED", "deployment_key_in_use")
            return _outcome(
                str(getattr(lease, "status", "BLOCKED")),
                code,
                blocked_external=bool(getattr(lease, "blocked_external", False)),
            )
        if lease.replayed:
            # this key's Job already runs: never touch a deployment this call did not create
            return _outcome("REFUSED", "deployment_key_in_use")
        problem = self._provider.expose(lease.lease_id)
        if problem is not None:
            self._provider.terminate_now(lease.lease_id)
            return _outcome("BLOCKED", "serving_exposure_refused")
        name = self._provider.service_name(lease.lease_id)
        address = f"{name}.{self._namespace}.svc:{self._settings.serving.front_port}"
        try:
            row = self._store.create(
                deployment_id=deployment_id,
                project_id=project_id,
                model_version_id=model_version_id,
                deployment_key=deployment_key,
                serving_provider=PROVIDER,
                serving_config_sha256=planned.serving_config_sha256,
                weights_digest=approved.weights_digest,
                vllm_version=VLLM_PINNED_VERSION,
                endpoint=address,
                health_endpoint=f"{address}/health",
                provider_ref=lease.lease_id,
                # FTF-1006-P2b-A1: the parser this configuration was compiled with
                tool_call_parser=planned.tool_call_parser,
            )
        except ServingDeploymentError as exc:
            self._provider.terminate_now(lease.lease_id)
            return _outcome("REFUSED", exc.code)
        self._emit({"event": "starting", "deployment": {"id": row.id, "state": row.state}})
        return self._await_ready(project_id, uuid.UUID(row.id))

    def _await_ready(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> ServingOutcome:
        started = self._clock()
        while True:
            observed = self.status(project_id, deployment_id)
            if isinstance(observed, ServingOutcome):
                return observed
            if observed.observed_state == "ready":
                return _outcome("STARTED", None, observed.deployment)
            if (
                _CLOSED.get(observed.deployment.state, False)
                or observed.deployment.state == "failed"
            ):
                return _outcome("FAILED", observed.deployment.failure_code, observed.deployment)
            if self._clock() - started > self._settings.startup_timeout_s:
                return self._end(observed.deployment, "startup_timeout")
            self._sleep(self._settings.poll_interval_s)

    # -- status / stop -------------------------------------------------------------------------

    def status(
        self, project_id: uuid.UUID, deployment_id: uuid.UUID
    ) -> ServingStatus | ServingOutcome:
        """The Job's verified state, reconciled into the record (see the module docstring)."""
        from app.serving.serving_deployment_store import ServingDeploymentError

        try:
            row = self._store.get(project_id, deployment_id)
        except ServingDeploymentError as exc:
            return _outcome("REFUSED", exc.code)
        if row.serving_provider != PROVIDER:
            return _outcome("REFUSED", "deployment_not_found")
        if row.state not in _LIVE:
            return _status(row, row.state, "recorded")
        job = self._provider.get_status_now(row.provider_ref)
        if not isinstance(job, KubernetesJobStatus):
            if getattr(job, "code", None) == "job_not_found":
                ended = self._end(row, "serving_job_missing")
                closed = ended.deployment or row
                return _status(closed, closed.state, "serving_job_missing")
            return _status(row, "unknown", str(getattr(job, "code", "job_state_unknown")))
        if job.state in ("failed", "failing", "succeeded", "succeeding"):
            code = (
                "serving_duration_elapsed"
                if self._provider.deadline_elapsed(row.provider_ref)
                else self._pod_code(row.provider_ref)
            )
            ended = self._end(row, code)
            closed = ended.deployment or row
            return _status(closed, closed.state, code)
        # Ready = the verified Job's identity (above) AND its ready count AND a Ready pod of
        # that Job carrying the lease label (the kubelet's /health/ready probe is its only signal)
        ready = (
            job.state == "running" and job.ready >= 1 and self._provider.pod_ready(row.provider_ref)
        )
        target = "ready" if ready else _NOT_READY[row.state]
        if (target, row.state) not in _UNCHANGED:
            row = self._store.transition(
                project_id, deployment_id, observed=row.state, state=target
            )
            self._emit({"event": target, "deployment": {"id": row.id, "state": row.state}})
        return _status(row, target, f"job_{job.state}_ready_{job.ready}")

    def _pod_code(self, lease_id: str) -> str:
        """The typed code the serving pod ended with (e.g. a refused engine identity, a plan the
        mounted files do not reproduce, an unsafe engine), from the first source that holds a
        KNOWN code (serving_pod.POD_OUTCOME_CODES -- pod output is untrusted, so a pod can never
        write itself a success or an unknown code):

          1. the container's termination message: the pod's final answer, written to the file
             Kubernetes reads when the container ends (at most 4096 bytes). It does not depend
             on the log, whose size grows with the front's events for the whole serving life;
          2. the container log's head (the provider reads at most 64 KiB from the start): the
             LAST line carrying an outcome -- the pod prints its answer, then its log event;
          3. otherwise `engine_exited`.

        A node that dies before its kubelet records the termination message leaves the log, then
        `engine_exited`: the deployment ends FAILED either way, never as a success (Law 17)."""
        message = self._provider.termination_message(lease_id)
        if isinstance(message, str):
            try:
                document = json.loads(message)
            # at most 4096 bytes nest at most ~2048 deep, which the supported runtime's parser
            # (Python 3.12+, CI and the Factory image) reads without recursing out (proven: a
            # message nested 4000 deep falls back like any malformed one)
            except ValueError:
                document = None
            outcome = document.get("outcome") if isinstance(document, dict) else None
            if isinstance(outcome, str) and outcome in POD_OUTCOME_CODES:
                return outcome
        logs = self._provider.get_logs_now(lease_id)
        text = getattr(logs, "text", "")
        lines = text.splitlines() if isinstance(text, str) else []
        for line in reversed(lines):
            found = _OUTCOME.search(line)
            if found and found.group(1) in POD_OUTCOME_CODES:
                return found.group(1)
        return "engine_exited"

    def stop(self, project_id: uuid.UUID, deployment_id: uuid.UUID) -> ServingOutcome:
        from app.serving.serving_deployment_store import ServingDeploymentError

        try:
            row = self._store.get(project_id, deployment_id)
        except ServingDeploymentError as exc:
            return _outcome("REFUSED", exc.code)
        if row.serving_provider != PROVIDER:
            return _outcome("REFUSED", "deployment_not_found")
        if _CLOSED.get(row.state, False):
            return _outcome("TERMINATED", row.failure_code, row)
        return self._end(row, None)

    def _end(self, row: Any, failure_code: str | None) -> ServingOutcome:
        """Delete the Job, Service and policies (verified), release the lease, close the record.
        A failure is recorded first, so the record keeps why it ended."""
        project, deployment = uuid.UUID(row.project_id), uuid.UUID(row.id)
        if failure_code is not None and row.failure_code is None and row.state != "failed":
            row = self._store.transition(
                project, deployment, observed=row.state, state="failed", failure_code=failure_code
            )
        result = self._provider.terminate_now(row.provider_ref)
        status, code = getattr(result, "status", None), getattr(result, "code", None)
        if code == "job_not_found":
            # No verified Job (gone, or one whose signed identity does not hold): its endpoint is
            # withdrawn so no declared client reaches an unverified pod. The lease could not be
            # released through it: the record stays failed (never terminated) until FTF-0808
            # reconciliation releases the lease.
            withdrawn = self._provider.withdraw_exposure(row.provider_ref)
            if withdrawn is not None:
                self._emit(
                    {"event": "exposure_withdrawal_unverified", "deployment": {"id": row.id}}
                )
            if row.state != "failed":
                row = self._store.transition(
                    project,
                    deployment,
                    observed=row.state,
                    state="failed",
                    failure_code="serving_job_missing",
                )
            return _outcome("BLOCKED", "serving_job_missing", row)
        if status != "TERMINATED":
            if row.state != "failed":
                row = self._store.transition(
                    project,
                    deployment,
                    observed=row.state,
                    state="failed",
                    failure_code="termination_unverified",
                )
            return _outcome("BLOCKED", "termination_unverified", row)
        row = self._store.transition(project, deployment, observed=row.state, state="terminated")
        self._emit({"event": "terminated", "deployment": {"id": row.id, "state": row.state}})
        return _outcome("TERMINATED", row.failure_code, row)


def settings_from_environment(env: Mapping[str, str] | None = None) -> ByocServingSettings:
    return ByocServingSettings.from_environment(os.environ if env is None else env)
