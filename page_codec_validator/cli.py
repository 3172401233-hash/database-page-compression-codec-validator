"""Command-line rendering for the offline page-compression validator."""

from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from .analyzer import evaluate_case
from .model import ValidationReport
from .recovery import recover_case
from .scenarios import build_incident_case


def render_report(report: ValidationReport) -> str:
    lines: List[str] = []
    lines.append("Case: %s" % report.case_name)
    lines.append(
        "Summary: pages=%(pages)d healthy=%(healthy_pages)d corrupt=%(corrupt_pages)d "
        "partial=%(partial_pages)d stale_dict=%(dictionary_stale_pages)d "
        "visible_tuples=%(visible_tuples)d wrong_tuples=%(wrong_tuples)d "
        "missing_offsets=%(missing_tuple_offsets)d recovery_actions=%(recovery_actions)d"
        % report.summary
    )

    lines.append("\nCorrupt/problem pages:")
    if not report.corrupt_pages:
        lines.append("  - none")
    for page in report.corrupt_pages:
        lines.append(
            "  - [%s/%s] %s block=%s pinned=%s active=%s"
            % (
                page.severity,
                page.status,
                page.page_id,
                page.block_id,
                page.dictionary_version,
                page.active_dictionary_version,
            )
        )
        for reason in page.reasons:
            lines.append("      * %s" % reason)
        lines.append("      recovery action ids: %s" % page.recovery_action_ids)

    lines.append("\nWrong tuples:")
    if not report.wrong_tuples:
        lines.append("  - none")
    for item in report.wrong_tuples:
        lines.append(
            "  - %s#%s used=%s pinned=%s"
            % (
                item.page_id,
                item.offset,
                item.used_dictionary_version,
                item.pinned_dictionary_version,
            )
        )
        lines.append("      decoded=%s" % list(item.decoded_values or ()))
        if item.correct_values is not None:
            lines.append("      correct=%s" % list(item.correct_values))
        lines.append("      reason=%s" % item.reason)

    lines.append("\nDecompressible ranges:")
    for analysis in report.page_analyses:
        for range_info in analysis.ranges:
            lines.append(
                "  - %s [%d-%d] offsets=%s chunk=%s complete=%s verified=%s"
                % (
                    analysis.page_id,
                    range_info.start_offset,
                    range_info.end_offset,
                    list(range_info.offsets),
                    range_info.chunk_id,
                    range_info.complete_chunk,
                    range_info.verified,
                )
            )

    lines.append("\nRecovery order:")
    for action in report.recovery_order:
        dependency = (
            " depends=%s" % action.depends_on if action.depends_on else ""
        )
        lines.append(
            "  %2d. [%s] %s -> %s%s"
            % (
                action.order,
                action.phase,
                action.action_type,
                action.target,
                dependency,
            )
        )
        lines.append("      %s" % action.rationale)

    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline dictionary page-compression validator"
    )
    parser.add_argument(
        "--json", action="store_true", help="print the full report as JSON"
    )
    parser.add_argument(
        "--recover",
        action="store_true",
        help="run the recovery simulation and print the healed summary",
    )
    args = parser.parse_args(argv)

    case = build_incident_case()
    report = evaluate_case(case)

    if args.recover:
        execution = recover_case(case, report)
        if args.json:
            payload = {
                "before": report.to_dict(),
                "after": execution.report_after.to_dict(),
                "repaired_pages": execution.repaired_pages,
                "rewritten_blocks": execution.rewritten_blocks,
                "restored_dictionaries": execution.restored_dictionaries,
                "blocked_pages": execution.blocked_pages,
                "verified_reads_ok": sum(
                    1 for result in execution.verified_reads if result.ok
                ),
                "verified_reads_total": len(execution.verified_reads),
                "success": execution.success,
            }
            json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
            sys.stdout.write("\n")
        else:
            print(render_report(report))
            print("\nRecovery simulation:")
            print("  repaired pages: %s" % execution.repaired_pages)
            print("  rewritten blocks: %s" % execution.rewritten_blocks)
            print("  restored dictionaries: %s" % execution.restored_dictionaries)
            print("  blocked pages: %s" % execution.blocked_pages)
            print(
                "  verified random reads: %d/%d ok"
                % (
                    sum(1 for result in execution.verified_reads if result.ok),
                    len(execution.verified_reads),
                )
            )
            after_summary = execution.report_after.summary
            print(
                "  post-recovery report: corrupt=%(corrupt_pages)d wrong=%(wrong_tuples)d "
                "visible=%(visible_tuples)d reads_failed=%(random_read_failures)d"
                % after_summary
            )
            print("  success=%s" % execution.success)
        return 0

    if args.json:
        json.dump(report.to_dict(), sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        print(render_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
