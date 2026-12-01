"""Zero-egress profile qualification entry point (FTF-0909).

Where the zero-egress profile is qualified: runs the FTF-0907/FTF-0908 denial probes, reads
the evidence the FTF-0902 and FTF-0906 probe runs wrote into the same directory, and writes the
qualification report built by `packages.security.zero_egress_qualification_report`. The verdict
comes only from that evidence; this command never supplies an outcome of its own.

    python -m app.services.zero_egress_qualification --evidence-dir DIR --out report.json \
        [--run-denial-probes] [--require-qualified]

Exit status: 0 when the report was written (whatever its verdict), 2 with
``--require-qualified`` when the verdict is not ``qualified``, 1 when no report could be built.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from packages.security.zero_egress_qualification_report import (
    ZeroEgressReportError,
    build_qualification_report,
    current_target,
    run_denial_probes,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the zero-egress qualification report.")
    parser.add_argument("--evidence-dir", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--run-denial-probes", action="store_true")
    parser.add_argument("--require-qualified", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.run_denial_probes:
            run_denial_probes(args.evidence_dir)
        report = build_qualification_report(args.evidence_dir, current_target())
    except ZeroEgressReportError as exc:
        print(f"zero-egress qualification: no report ({exc.code}): {exc}", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    statuses = ", ".join(f"{p['probe_id']}={p['status']}" for p in report["probes"])
    print(f"zero-egress qualification: verdict={report['verdict']} ({statuses})")
    print(f"report: {args.out} sha256={report['report_sha256']}")
    if args.require_qualified and report["verdict"] != "qualified":
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
