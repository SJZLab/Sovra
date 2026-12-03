#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,assignment,misc,no-untyped-def,call-arg,return-value,type-var,func-returns-value,var-annotated,method-assign"
# ruff: noqa: E501
"""FTF-0807-P1-F1 negative-test proof (no network, no cluster, no GPU, no database server): the
"rounded up" money rule of the actual compute cost is pinned.

FTF-0807-P1's certifier found that replacing `ROUND_CEILING` in `actual_compute_cost._money` with
the default (half-even) rounding left every proof green, because every amount in them rounds the
same way under both rules. A started instance that is billed less than it cost is user-visible
money, so each amount below is chosen to round DIFFERENTLY under ceiling, half-even and floor:

R  `_money` itself: 0.00012 -> 0.0002 (half-even 0.0001, floor 0.0001); 0.00001 -> 0.0001 (half-even
   and floor 0.0000); an exact four-place amount is unchanged; a tie 0.00015 -> 0.0002;
L  the lifetime path: seconds x rate x GPUs / 3600 between two four-place values is rounded UP (one
   second at 0.40 per GPU hour is 0.000111.. -> 0.0002; three GPUs 0.000333.. -> 0.0004);
O  a partial invoice of 4.99995 against an accrual of 5 leaves outstanding 0.0001 (half-even
   0.0000), so the uncovered half of a hundredth is never written off;
V  the variance to an estimate is computed from the rounded-up amount;
C  through the `compute-cost` entry: the PRINTED accrued amount and the amount handed to the ledger
   writer are the rounded-up ones, not only the helper's.

Each fault below (half-even, floor) is applied to a copy of `_money` and must turn this file RED:
see `FAULTS` and the loop at the end of `main`.

Run: `uv run python3 tests/tasks/test_ftf_0807_p1_f1.py`
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.training import __main__ as entry  # noqa: E402
from workers.training import actual_compute_cost as ac  # noqa: E402
from workers.training import actual_cost_binding as binding  # noqa: E402
from workers.training.compute_estimation import EstimatedMoney, RateProfile  # noqa: E402

CID = "FTF-0807-P1-F1"
FAILURES: list[str] = []
CHECKS = [0]
D = Decimal
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
ORG = "1a1a1a1a-2b2b-4c3c-8d4d-5e5e5e5e5e5e"
PROJECT = "3a3a3a3a-2b2b-4c3c-8d4d-5e5e5e5e5e5e"
LEASE = "6a6a6a6a-2b2b-4c3c-8d4d-5e5e5e5e5e5e"


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


def rate(amount: str = "2.00") -> RateProfile:
    return RateProfile(
        profile_id="rate-1",
        profile_type="local_hardware",
        rate_unit="per_gpu_hour",
        rate_amount=D(amount),
        currency="USD",
        source="owner",
        effective_at=T0 - timedelta(days=1),
        verified_at=T0 - timedelta(days=1),
        expires_at=None,
    )


def seconds(n: float, *, verified: bool = True) -> ac.InstanceLifetime:
    return ac.InstanceLifetime(T0, T0 + timedelta(seconds=n), verified)


def req(**kw: Any) -> ac.CostRequest:
    base: dict[str, Any] = {
        "organization_id": "org-1",
        "project_id": "proj-1",
        "job_id": "job-1",
        "lease_id": "lease-1",
        "provider": "local_nvidia",
        "invoice_required": False,
        "lifetime": seconds(3600),
        "as_of": T0 + timedelta(hours=5),
        "rate_profile": rate(),
    }
    base.update(kw)
    return ac.CostRequest(**base)


def cost(**kw: Any) -> ac.ActualCost:
    got = ac.reconcile_actual_cost(req(**kw))
    assert isinstance(got, ac.ActualCost), got
    return got


def part_r_helper() -> None:
    for value, expected in (
        ("0.00012", "0.0002"),
        ("0.00001", "0.0001"),
        ("0.00010", "0.0001"),
        ("0.00015", "0.0002"),
        ("0.00019", "0.0002"),
        ("0.00005", "0.0001"),
        ("0.0001", "0.0001"),
        ("2", "2.0000"),
        ("1.99991", "2.0000"),
        ("0", "0.0000"),
    ):
        got = ac._money(D(value))
        check(
            "R",
            f"_money({value}) rounds UP to four places ({got} == {expected})",
            got == D(expected) and format(got, "f") == expected,
        )


def part_l_lifetime() -> None:
    # 1 s at 0.40 per GPU hour = 0.000111..: ceiling 0.0002, half-even and floor 0.0001.
    one = cost(lifetime=seconds(1), rate_profile=rate("0.40"))
    check(
        "L", "one second at 0.40/GPU-hour is 0.0002 (rounded up)", one.accrued_cost == D("0.0002")
    )
    check(
        "L", "the string form is the rounded-up amount", one.to_dict()["accrued_cost"] == "0.0002"
    )
    # three GPUs: 0.000333..: ceiling 0.0004, half-even and floor 0.0003.
    three = cost(lifetime=seconds(1), rate_profile=rate("0.40"), gpu_count=3)
    check("L", "three GPUs for one second at 0.40 is 0.0004", three.accrued_cost == D("0.0004"))
    # 7 s at 0.50: 7*0.5/3600 = 0.000972..: ceiling 0.0010, half-even 0.0010, floor 0.0009.
    seven = cost(lifetime=seconds(7), rate_profile=rate("0.50"))
    check(
        "L",
        "seven seconds at 0.50 is 0.0010 (floor would be 0.0009)",
        seven.accrued_cost == D("0.0010"),
    )
    # 2 s at 0.40: 0.000222..: ceiling 0.0003, half-even 0.0002, floor 0.0002.
    two = cost(lifetime=seconds(2), rate_profile=rate("0.40"))
    check("L", "two seconds at 0.40 is 0.0003", two.accrued_cost == D("0.0003"))
    # a started instance is never free, even at a tiny rate: 1 s at 0.0001/h rounds UP to 0.0001.
    tiny = cost(lifetime=seconds(1), rate_profile=rate("0.0001"))
    check(
        "L",
        "a started instance at a tiny rate is 0.0001, never 0.0000",
        tiny.accrued_cost == D("0.0001"),
    )
    # the open lifetime path (runs to as_of) rounds the same way
    open_ = cost(
        lifetime=ac.InstanceLifetime(T0, None, True),
        as_of=T0 + timedelta(seconds=1),
        rate_profile=rate("0.40"),
    )
    check("L", "an open lifetime is rounded up too", open_.accrued_cost == D("0.0002"))


def part_o_outstanding() -> None:
    # accrual 5.0000 (2.5 h at 2.00); a partial invoice of 4.99995 covers all but 0.00005.
    partial = ac.ProviderInvoice("inv-1", D("4.99995"), "USD", False)
    got = cost(lifetime=seconds(9000), invoice=partial, invoice_required=True)
    check("O", "the accrual is 5.0000", got.accrued_cost == D("5.0000"))
    check(
        "O",
        f"outstanding after a partial invoice of 4.99995 is 0.0001, not 0.0000 ({got.outstanding})",
        got.outstanding == D("0.0001") and got.to_dict()["outstanding"] == "0.0001",
    )
    check(
        "O",
        "the cost is PENDING, not settled",
        got.status == "PENDING" and got.settled_cost is None,
    )
    # no invoice at all: the whole accrual (rounded up) is outstanding
    none = cost(lifetime=seconds(1), rate_profile=rate("0.40"), invoice_required=True)
    check(
        "O",
        "no invoice: the whole rounded-up accrual is outstanding",
        none.outstanding == D("0.0002"),
    )
    # a final invoice below the accrual: the difference is rounded UP
    low = ac.ProviderInvoice("inv-2", D("4.99991"), "USD", True)
    got = cost(lifetime=seconds(9000), invoice=low, invoice_required=True)
    check(
        "O",
        f"a final invoice 4.99991 below an accrual of 5 leaves 0.0001 outstanding ({got.outstanding})",
        got.outstanding == D("0.0001") and "invoice_below_accrual" in got.pending_reasons,
    )


def part_v_variance() -> None:
    got = cost(
        lifetime=seconds(1),
        rate_profile=rate("0.40"),
        estimate=EstimatedMoney(D("0.0001"), "USD"),
    )
    check(
        "V",
        f"variance is the rounded-up amount minus the estimate (0.0002 - 0.0001 = {got.variance_to_estimate})",
        got.variance_to_estimate == D("0.0001"),
    )


def part_c_entry() -> None:
    """Through the real `compute-cost` entry: the printed and the recorded amounts."""
    saved = (entry._cost_inputs_loader, entry._cost_recorder)
    recorded: list[Any] = []
    stored = binding.StoredCostInputs(seconds(1), rate("0.40"), False, None, 1, False)

    def loader(environ: Any) -> Any:
        return lambda organization_id, **ids: stored

    def recorder(environ: Any) -> Any:
        def record(organization_id: Any, **kw: Any) -> Any:
            recorded.append(kw)
            return SimpleNamespace(seq=1, appended=True)

        return record

    entry._cost_inputs_loader, entry._cost_recorder = loader, recorder
    env = {"SOVRA_DATABASE_URL": "postgresql+psycopg://unused:unused@localhost:1/unused"}

    def run(*extra: str) -> tuple[int, Any]:
        out = io.StringIO()
        argv = [
            "compute-cost",
            "--provider",
            "local_nvidia",
            "--organization-id",
            ORG,
            "--project-id",
            PROJECT,
            "--job-id",
            "job-1",
            "--lease-id",
            LEASE,
            "--cost-profile-id",
            "4a4a4a4a-2b2b-4c3c-8d4d-5e5e5e5e5e5e",
            *extra,
        ]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = entry.main(argv, env=env, host=None)
        return code, json.loads(out.getvalue())

    try:
        code, body = run()
        check(
            "C",
            f"the printed accrued amount is rounded up ({body.get('accrued_cost')})",
            code == 0 and body["accrued_cost"] == "0.0002" and body["outstanding"] == "0.0000",
        )
        recorded.clear()
        code, body = run("--record")
        written = recorded[0]["result"] if recorded else None
        check(
            "C",
            "the amount handed to the ledger writer is the rounded-up one, the same as printed",
            code == 0
            and written is not None
            and written.accrued_cost == D("0.0002")
            and written.settled_cost == D("0.0002")
            and body["accrued_cost"] == "0.0002"
            and body["settled_cost"] == "0.0002",
        )
        check(
            "C",
            "the request handed to the writer prices the same lifetime (one second, one GPU)",
            recorded[0]["request"].gpu_count == 1
            and recorded[0]["request"].lifetime.ended_at
            - recorded[0]["request"].lifetime.started_at
            == timedelta(seconds=1),
        )
    finally:
        entry._cost_inputs_loader, entry._cost_recorder = saved


def run_all() -> None:
    part_r_helper()
    part_l_lifetime()
    part_o_outstanding()
    part_v_variance()
    part_c_entry()


def main() -> None:
    run_all()
    if FAILURES:
        for failure in FAILURES[:60]:
            print(failure, file=sys.stderr)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    # Each wrong rounding rule, applied to `_money`, must turn the same checks RED.
    real = ac._money
    faults = {
        "half-even": lambda value: value.quantize(ac.MONEY_PLACES, rounding=ROUND_HALF_EVEN),
        "floor": lambda value: value.quantize(ac.MONEY_PLACES, rounding=ROUND_FLOOR),
    }
    for name, wrong in faults.items():
        before = (len(FAILURES), CHECKS[0])
        ac._money = wrong
        try:
            run_all()
        finally:
            ac._money = real
        reddened = len(FAILURES) - before[0]
        del FAILURES[before[0] :]
        CHECKS[0] = before[1]
        check(
            "FAULT",
            f"_money on {name} rounding turns {reddened} checks RED (must be at least 5)",
            reddened >= 5,
        )
    if FAILURES:
        for failure in FAILURES:
            print(failure, file=sys.stderr)
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
