#!/usr/bin/env python3
"""Run the canonical offline page-compression incident demo."""

from __future__ import annotations

from page_codec_validator.analyzer import evaluate_case
from page_codec_validator.cli import render_report
from page_codec_validator.recovery import recover_case
from page_codec_validator.scenarios import build_incident_case


def main() -> int:
    case = build_incident_case()
    report = evaluate_case(case)
    print(render_report(report))

    execution = recover_case(case, report)
    print("\n" + "=" * 72)
    print("Recovery simulation result")
    print("=" * 72)
    print("repaired pages:", execution.repaired_pages)
    print("rewritten blocks:", execution.rewritten_blocks)
    print("restored dictionaries:", execution.restored_dictionaries)
    print("blocked pages:", execution.blocked_pages)
    print(
        "post-recovery report:",
        {
            "corrupt_pages": execution.report_after.summary["corrupt_pages"],
            "wrong_tuples": execution.report_after.summary["wrong_tuples"],
            "visible_tuples": execution.report_after.summary["visible_tuples"],
            "random_read_failures": execution.report_after.summary[
                "random_read_failures"
            ],
        },
    )
    print("verified random reads:",
          sum(1 for item in execution.verified_reads if item.ok),
          "/", len(execution.verified_reads))
    print("success:", execution.success)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
