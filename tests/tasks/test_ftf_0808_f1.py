#!/usr/bin/env python3
"""FTF-0808-F1 -- a verified termination that lands between provision's lease acquire and its Job
create (FTF-0808 certifier advisory; Control-plane ruling 2026-12-02).

The race: `terminate-verified` for a lease id whose Job does not exist yet sees no Job and no pod,
releases the lease (FTF-0808-P2-F1: the provider releases a lease of its own scope with nothing
left) and records CLEARED; provision then created the Job anyway -- running on a released lease
with a cleared charge.

workers/training/byoc_kubernetes_provider.py (`_create_leased`, `_lease_fence`):
  W1  before the create the stored lease is re-read; it must still be exactly the held one (same
      record, Job, scope digest and fencing epoch) and active. A released or superseded lease is
      REFUSED `lease_not_active` and NOTHING is created; an unreadable store is BLOCKED
      `lease_store_unavailable`, nothing created.
  W2  the lease released after that fence and before the create returns: the template read-back
      step re-reads the lease, deletes the Job and verifies it gone -> REFUSED `lease_not_active`
      (or BLOCKED `termination_unverified` when the Job cannot be shown gone).
  E   end to end through the real CLI: a real `byoc-kubernetes terminate-verified` run in window W1
      records CLEARED, and provision then refuses: no Job exists, the reconciliation record and the
      lease agree that nothing runs.
Each interleaving is forced on the scripted kubectl/lease store; each check is RED without the
fence (section M runs the provider with the fence removed and shows the bad outcome).

The kind half: the window is inside one `provision` call (acquire -> sign -> create, in one
process, with no seam to pause it), so it cannot be forced deterministically on a real cluster
without a test-only pause in production code, which this change does not add.

Run: `uv run python3 tests/tasks/test_ftf_0808_f1.py`
"""

from __future__ import annotations

import dataclasses
import importlib.util
import io
import sys
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import workers.training.byoc_kubernetes_provider as bk  # noqa: E402

CID = "FTF-0808-F1"
CHECKS = [0]
FAILURES: list[str] = []


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if condition is not True:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


t4 = _load("t0804_for_0808f1", "tests/tasks/test_ftf_0804.py")
p2 = _load("t0808p2_for_0808f1", "tests/tasks/test_ftf_0808_p2.py")


class Between(t4.JobLeases):  # type: ignore[name-defined]
    """The lease store, with `hook(lease_id)` run right after the lease is acquired -- the window
    between provision's acquire and its create."""

    def __init__(self, hook: Any) -> None:
        super().__init__()
        self.hook = hook

    def acquire(self, holder_ref, resource_id, scope_digest=None):
        row, replayed = super().acquire(holder_ref, resource_id, scope_digest)
        if self.hook is not None:
            hook, self.hook = self.hook, None
            hook(resource_id)
        return row, replayed


class DuringCreate(t4.FakeK8s):  # type: ignore[name-defined]
    """A cluster that runs `hook()` while it answers the create (after the Job exists)."""

    def __init__(self) -> None:
        super().__init__()
        self.during_create: Any = None

    def __call__(self, args, *, stdin=None, timeout=60.0):
        result = super().__call__(args, stdin=stdin, timeout=timeout)
        if list(args)[:1] == ["create"] and self.during_create is not None:
            hook, self.during_create = self.during_create, None
            hook()
        return result


def lease_row(leases: Any, lease_id: str) -> Any:
    rows = [r for r in leases.rows.values() if r.resource_id == lease_id]
    return rows[-1] if rows else None


def section_w1() -> None:
    k = t4.FakeK8s()
    leases = Between(None)
    k.job_leases = leases
    seen: dict[str, str] = {}

    def terminate_in_window(lease_id: str) -> None:
        # The verified termination's own inventory step: no Job, no pod -> it releases the lease.
        seen["lease"] = lease_id
        seen["state"] = t4.provider(k).job_lease_state_now(lease_id)

    leases.hook = terminate_in_window
    result = t4.provider(k, leases=leases).provision_now(t4.request())
    check(
        "W1.1",
        f"the termination in the window released the lease ({seen.get('state')})",
        seen.get("state") == "released",
    )
    check(
        "W1.2",
        f"provision then refuses lease_not_active and creates NOTHING ({result})",
        t4.is_refused(result, "lease_not_active", "provision") and not t4.creates(k) and not k.jobs,
    )
    row = lease_row(leases, seen.get("lease", ""))
    check("W1.3", "the lease stays released", row is not None and row.state == "released")

    # Superseded: the row now carries another fencing epoch (a newer lease for the same record).
    k = t4.FakeK8s()
    leases = Between(None)
    k.job_leases = leases

    def supersede(lease_id: str) -> None:
        row = lease_row(leases, lease_id)
        leases.rows[row.lease_record_id] = dataclasses.replace(
            row, fencing_epoch=row.fencing_epoch + 1
        )

    leases.hook = supersede
    result = t4.provider(k, leases=leases).provision_now(t4.request())
    check(
        "W1.4",
        f"a superseded lease (another epoch) is refused before the create ({result})",
        t4.is_refused(result, "lease_not_active", "provision") and not t4.creates(k),
    )
    for field, value in (("scope_digest", "f" * 64), ("resource_id", str(uuid.uuid4()))):
        k = t4.FakeK8s()
        leases = Between(None)
        k.job_leases = leases

        def change(
            lease_id: str, field: str = field, value: str = value, leases: Any = leases
        ) -> None:
            row = lease_row(leases, lease_id)
            leases.rows[row.lease_record_id] = dataclasses.replace(row, **{field: value})

        leases.hook = change
        result = t4.provider(k, leases=leases).provision_now(t4.request())
        check(
            f"W1.5 {field}",
            f"a stored lease whose {field} changed is not the held one: refused, nothing created",
            t4.is_refused(result, "lease_not_active", "provision") and not t4.creates(k),
        )

    k = t4.FakeK8s()
    leases = Between(None)
    k.job_leases = leases

    def break_store(lease_id: str) -> None:
        def broken(_record_id: Any) -> Any:
            raise RuntimeError("store down")

        leases.get = broken

    leases.hook = break_store
    result = t4.provider(k, leases=leases).provision_now(t4.request())
    check(
        "W1.6",
        f"store unreadable at the fence: BLOCKED lease_store_unavailable, no Job ({result})",
        t4.is_blocked(result, "lease_store_unavailable", "provision") and not t4.creates(k),
    )


def section_w2() -> None:
    k = DuringCreate()
    leases = t4.leases_of(k)

    def release_now() -> None:
        lease_id = next(iter(k.jobs.values()))["metadata"]["labels"][bk.LEASE_LABEL]
        row = lease_row(leases, lease_id)
        leases.rows[row.lease_record_id] = dataclasses.replace(row, state="released")

    k.during_create = release_now
    result = t4.provider(k).provision_now(t4.request())
    check(
        "W2.1",
        f"lease released during the create: Job deleted, REFUSED lease_not_active ({result})",
        t4.is_refused(result, "lease_not_active", "provision")
        and len(t4.creates(k)) == 1
        and not k.jobs
        and any("delete" in c[0] for c in k.calls),
    )
    k = DuringCreate()
    leases = t4.leases_of(k)
    k.during_create = release_now
    k.delete_keeps = True
    result = t4.provider(k).provision_now(t4.request())
    check(
        "W2.2",
        f"...and when that Job cannot be shown gone: BLOCKED termination_unverified ({result})",
        t4.is_blocked(result, "termination_unverified", "provision") and bool(k.jobs),
    )
    k = DuringCreate()
    result = t4.provider(k).provision_now(t4.request())
    check(
        "W2.3",
        "no interleaving: the lease and the Job as before (the fence only re-reads)",
        isinstance(result, bk.KubernetesJobLease) and len(k.jobs) == 1,
    )


def section_e() -> None:
    """The real CLI terminate-verified in window W1, over the durable reconciliation record."""
    saved = {
        n: getattr(p2.worker, n)
        for n in ("KUBECTL_FACTORY", "BYOC_CONTROLS", "BYOC_JOB_LEASES", "BYOC_IDENTITY_KEY")
    }
    try:
        with p2.world() as w:
            p2.CLI(w)
            k = t4.FakeK8s()
            leases = Between(None)
            k.job_leases = leases
            ran: dict[str, Any] = {}

            def cli_terminate(lease_id: str) -> None:
                argv = [
                    "byoc-kubernetes",
                    "terminate-verified",
                    *t4.scope(),
                    "--job-id",
                    str(uuid.uuid4()),
                    "--lease-id",
                    lease_id,
                ]
                ran["rc"], ran["out"], _ = t4.run_cli(argv, k)

            leases.hook = cli_terminate
            result = t4.provider(k, leases=leases).provision_now(t4.request())
            rows = w.rows()
            check(
                "E1",
                f"the real terminate-verified in the window: CLEARED, exit 0 ({ran.get('rc')})",
                ran.get("rc") == 0 and ran.get("out", {}).get("status") == "CLEARED",
            )
            check(
                "E2",
                f"provision refuses lease_not_active; no Job; the record is CLEARED ({result})",
                t4.is_refused(result, "lease_not_active", "provision")
                and not k.jobs
                and not t4.creates(k)
                and len(rows) == 1
                and rows[0]["state"] == "CLEARED",
            )
    finally:
        for name, value in saved.items():
            setattr(p2.worker, name, value)
        p2.restore()


def section_m() -> None:
    """RED without the fence: the same interleavings on a provider whose fence admits anything."""
    original = bk.BYOCKubernetesProvider._lease_fence
    bk.BYOCKubernetesProvider._lease_fence = lambda self, held, when: None  # type: ignore[method-assign]
    try:
        k = t4.FakeK8s()
        leases = Between(None)
        k.job_leases = leases
        leases.hook = lambda lease_id: t4.provider(k).job_lease_state_now(lease_id)
        result = t4.provider(k, leases=leases).provision_now(t4.request())
        check(
            "M1",
            "without the fence, window W1 creates a Job on a released lease (the defect)",
            isinstance(result, bk.KubernetesJobLease) and bool(k.jobs),
        )
        k = DuringCreate()
        leases = t4.leases_of(k)

        def release_now() -> None:
            lease_id = next(iter(k.jobs.values()))["metadata"]["labels"][bk.LEASE_LABEL]
            row = lease_row(leases, lease_id)
            leases.rows[row.lease_record_id] = dataclasses.replace(row, state="released")

        k.during_create = release_now
        result = t4.provider(k).provision_now(t4.request())
        check(
            "M2",
            "without the fence, window W2 leaves a Job running on a released lease (the defect)",
            isinstance(result, bk.KubernetesJobLease) and bool(k.jobs),
        )
    finally:
        bk.BYOCKubernetesProvider._lease_fence = original  # type: ignore[method-assign]


def section_c() -> None:
    check(
        "C1",
        "lease_not_active is a REFUSED code of the provider (and of 08-interface, compared by "
        "test_ftf_0804)",
        "lease_not_active" in bk.REFUSAL_CODES and "lease_not_active" not in bk.BLOCKED_CODES,
    )


def main() -> None:
    section_w1()
    section_w2()
    section_e()
    section_m()
    section_c()
    if FAILURES:
        for failure in FAILURES:
            print(failure, file=sys.stderr)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
