"""Offline recovery simulation.

This module applies the planned repairs to a deep-copied scenario.  It does not
touch a real database; it only re-encodes plain Python tuple values into the
same deterministic codec and re-runs validation.
"""

from __future__ import annotations

import copy
from typing import List

from .analyzer import PageCompressionValidator, evaluate_case
from .catalog import select_effective_page_and_block
from .codec import compress_value_map
from .model import (
    CompressionCase,
    RecoveryExecution,
    RecoveryActionType,
    ValidationReport,
    page_rebuilt_event,
)


def recover_case(
    case: CompressionCase,
    report: ValidationReport = None,
) -> RecoveryExecution:
    """Return an execution result after applying the recovery plan."""

    before = report or evaluate_case(case)
    work = copy.deepcopy(case)
    execution = RecoveryExecution(
        order=list(before.recovery_order),
        report_before=before,
        report_after=None,
    )

    dictionaries = {
        (dictionary.dictionary_id, dictionary.version): dictionary
        for dictionary in work.dictionaries
    }
    pages_by_id = {page.page_id: page for page in work.pages}
    analyses_by_page = {
        analysis.page_id: analysis for analysis in before.page_analyses
    }
    event_list = list(work.events)
    next_seq = max((event.seq for event in event_list), default=0) + 1
    new_blocks = list(work.blocks)

    for corrupt_page in before.corrupt_pages:
        analysis = analyses_by_page[corrupt_page.page_id]
        page = pages_by_id[corrupt_page.page_id]
        dictionary_id = analysis.dictionary_id

        partial_only = (
            corrupt_page.status == "partial"
            and corrupt_page.active_dictionary_version
            == corrupt_page.dictionary_version
            and not corrupt_page.wrong_tuple_offsets
        )
        target_version = (
            corrupt_page.dictionary_version
            if partial_only
            else (
                corrupt_page.active_dictionary_version
                or corrupt_page.dictionary_version
            )
        )
        target_dictionary = dictionaries.get((dictionary_id, target_version))
        if target_dictionary is None:
            execution.blocked_pages.append(corrupt_page.page_id)
            continue

        entries = work.directory.get(corrupt_page.page_id, ())
        live_entries = [entry for entry in entries if entry.state == "live"]
        source_values = {}
        for entry in live_entries:
            if entry.values is not None:
                source_values[entry.offset] = tuple(entry.values)
        for visible_tuple in analysis.visible_tuples:
            source_values.setdefault(visible_tuple.offset, visible_tuple.values)

        required_offsets = [entry.offset for entry in live_entries]
        if not required_offsets:
            required_offsets = sorted(
                set(page.tuple_offsets)
                | {
                    offset
                    for range_info in analysis.ranges
                    for offset in range_info.offsets
                }
            )

        missing_source = [
            offset for offset in required_offsets if offset not in source_values
        ]
        if missing_source:
            execution.blocked_pages.append(corrupt_page.page_id)
            continue

        tuples = [
            (offset, source_values[offset]) for offset in sorted(required_offsets)
        ]
        recovered_block_id = "%s-recovered-%d" % (
            corrupt_page.block_id or corrupt_page.page_id,
            len(execution.repaired_pages) + 1,
        )
        recovered_block = compress_value_map(
            block_id=recovered_block_id,
            page_id=corrupt_page.page_id,
            dictionary=target_dictionary,
            tuples=tuples,
        )
        new_blocks.append(recovered_block)

        page.dictionary_version = target_version
        page.block_id = recovered_block_id
        page.state = "rebuilt"
        page.rebuild_seq = next_seq

        event_list.append(
            page_rebuilt_event(
                seq=next_seq,
                page_id=corrupt_page.page_id,
                block_id=recovered_block_id,
                dictionary_version=target_version,
                note="offline recovery: complete rebuild and digest verification",
            )
        )
        next_seq += 1
        execution.repaired_pages.append(corrupt_page.page_id)
        execution.rewritten_blocks.append(recovered_block_id)

    work.blocks = tuple(new_blocks)
    work.events = tuple(event_list)

    for action in before.recovery_order:
        if action.action_type == RecoveryActionType.RESTORE_DICTIONARY.value:
            execution.restored_dictionaries.append(action.target)

    execution.report_after = evaluate_case(work)

    validator = PageCompressionValidator(
        dictionaries=work.dictionaries,
        events=work.events,
        active_dictionary=work.active_dictionary,
    )
    blocks_by_id = {block.block_id: block for block in work.blocks}
    for page in work.pages:
        effective_page, effective_block, _ = select_effective_page_and_block(
            page, work.events, blocks_by_id
        )
        if effective_block is None:
            continue
        for entry in work.directory.get(page.page_id, ()):
            if entry.state != "live":
                continue
            verification = validator.read(
                page=effective_page,
                dictionary_version=effective_page.dictionary_version,
                block=effective_block,
                tuple_offset=entry.offset,
                digest=entry.digest,
                request_id="recovery-verify-%s-%d" % (page.page_id, entry.offset),
            )
            execution.verified_reads.append(verification)

    return execution
