"""Analysis and random-access validation for compressed pages."""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

from .catalog import DictionaryCatalog, select_effective_page_and_block, sorted_events
from .codec import decode_tuple
from .model import (
    CompressionCase,
    CompressedBlock,
    DecompressibleRange,
    CorruptPage,
    DictionaryVersion,
    Page,
    PageAnalysis,
    PageStatus,
    RandomReadRequest,
    RandomReadResult,
    RecoveryAction,
    TupleDirectoryEntry,
    UpdateEvent,
    ValidationReport,
    VisibleTuple,
    WrongTuple,
    canonical_json,
    digest_text,
)


def group_consecutive_offsets(offsets: Sequence[int]) -> List[Tuple[int, ...]]:
    """Group sorted offsets into maximal consecutive numeric ranges."""

    unique = sorted(set(int(offset) for offset in offsets))
    if not unique:
        return []
    groups: List[Tuple[int, ...]] = []
    members = [unique[0]]
    previous = unique[0]
    for offset in unique[1:]:
        if offset == previous + 1:
            members.append(offset)
        else:
            groups.append(tuple(members))
            members = [offset]
        previous = offset
    groups.append(tuple(members))
    return groups


def chunk_checksum_matches(chunk) -> bool:
    payload = canonical_json(
        {
            "chunk_id": chunk.chunk_id,
            "offsets": list(chunk.offsets),
            "records": [record.compressed_digest for record in chunk.records],
        }
    )
    return chunk.checksum == digest_text(payload)


def decode_block_records(
    block: CompressedBlock, dictionary: Optional[DictionaryVersion]
) -> Tuple[Dict[int, object], Dict[int, str]]:
    decoded: Dict[int, object] = {}
    errors: Dict[int, str] = {}
    if dictionary is None:
        for chunk in block.chunks:
            for record in chunk.records:
                errors[record.offset] = "pinned dictionary version is unavailable"
        return decoded, errors

    for chunk in block.chunks:
        for record in chunk.records:
            try:
                decoded[record.offset] = decode_tuple(record, dictionary)
            except Exception as exc:  # CodecError is expected, but never crash analysis
                errors[record.offset] = "%s: %s" % (type(exc).__name__, exc)
    return decoded, errors


def compute_ranges(
    block: CompressedBlock, dictionary: Optional[DictionaryVersion]
) -> Tuple[List[DecompressibleRange], Dict[int, object], Dict[int, str]]:
    """Compute structural/decodeable offset ranges for one block."""

    decoded, decode_errors = decode_block_records(block, dictionary)
    ranges: List[DecompressibleRange] = []

    for chunk in block.chunks:
        checksum_valid = chunk_checksum_matches(chunk)
        for group in group_consecutive_offsets(chunk.available_offsets):
            reasons: List[str] = []
            decodable = dictionary is not None

            group_errors = [
                decode_errors[offset]
                for offset in group
                if offset in decode_errors
            ]
            if group_errors:
                decodable = False
                reasons.extend(group_errors)
            if dictionary is None:
                reasons.append("pinned dictionary version is unavailable")
            if not chunk.complete:
                reasons.append(
                    "partial compression write: bytes %d/%d; only complete "
                    "self-delimited records in this chunk are available"
                    % (chunk.bytes_written, chunk.bytes_expected)
                )
            if not checksum_valid:
                reasons.append("chunk checksum does not match its records")

            self_digest_ok = True
            for offset in group:
                record = chunk.record_map.get(offset)
                decoded_tuple = decoded.get(offset)
                if record is None or decoded_tuple is None:
                    self_digest_ok = False
                    continue
                if decoded_tuple.digest != record.plaintext_digest:
                    self_digest_ok = False
                    reasons.append(
                        "offset %d decoded summary does not match record summary"
                        % offset
                    )

            verified = (
                chunk.complete
                and checksum_valid
                and decodable
                and self_digest_ok
            )
            if verified:
                reason = "complete chunk verified with pinned dictionary"
            elif decodable and chunk.complete and checksum_valid:
                reason = "range decodes but summary verification failed"
            elif decodable:
                reason = "best-effort range from a partially written chunk"
            else:
                reason = "range cannot be decompressed"
            if reasons:
                reason = reason + " | " + "; ".join(reasons)

            ranges.append(
                DecompressibleRange(
                    page_id=block.page_id,
                    start_offset=group[0],
                    end_offset=group[-1],
                    offsets=group,
                    block_id=block.block_id,
                    chunk_id=chunk.chunk_id,
                    dictionary_version=block.dictionary_version,
                    complete_chunk=chunk.complete,
                    verified=verified,
                    decodable=decodable,
                    reason=reason,
                )
            )

    ranges.sort(key=lambda item: (item.start_offset, item.end_offset, item.block_id))
    return ranges, decoded, decode_errors


def find_range_for_offset(
    ranges: Sequence[DecompressibleRange], offset: int
) -> Optional[DecompressibleRange]:
    for range_info in ranges:
        if offset in range_info.offsets:
            return range_info
    return None


def _safe_correct_values(
    record, pinned_dictionary: Optional[DictionaryVersion]
) -> Optional[Tuple[str, ...]]:
    if pinned_dictionary is None:
        return None
    try:
        decoded = decode_tuple(record, pinned_dictionary)
    except Exception:
        return None
    if decoded.digest != record.plaintext_digest:
        return None
    return decoded.values


def perform_random_read(
    catalog: DictionaryCatalog,
    page: Page,
    requested_dictionary_version: str,
    block: Optional[CompressedBlock],
    tuple_offset: int,
    digest: Optional[str] = None,
    request_id: Optional[str] = None,
) -> RandomReadResult:
    """Read one tuple using exactly the dictionary version supplied by caller."""

    pinned_version = page.dictionary_version
    dictionary_id = page.dictionary_id
    result = RandomReadResult(
        request_id=request_id,
        page_id=page.page_id,
        tuple_offset=int(tuple_offset),
        ok=False,
        status="NOT_READ",
        used_dictionary_version=requested_dictionary_version,
        pinned_dictionary_version=pinned_version,
        actual_digest=None,
        expected_digest=digest,
    )

    if block is None:
        result.status = "NO_COMPRESSED_BLOCK"
        result.errors.append("page has no compressed block after event timeline")
        return result

    pinned_version = block.dictionary_version or pinned_version
    dictionary_id = block.dictionary_id or dictionary_id
    result.pinned_dictionary_version = pinned_version

    try:
        records = block.record_map()
    except Exception as exc:
        result.status = "BLOCK_STRUCTURE_ERROR"
        result.errors.append(str(exc))
        return result

    record = records.get(int(tuple_offset))
    if record is None:
        chunk = block.chunk_for_offset(int(tuple_offset))
        if chunk is not None and int(tuple_offset) in chunk.offsets:
            result.status = "OFFSET_PARTIALLY_WRITTEN"
            result.errors.append(
                "offset %d belongs to chunk %s but its complete record is absent"
                % (tuple_offset, chunk.chunk_id)
            )
        else:
            result.status = "OFFSET_NOT_IN_BLOCK"
            result.errors.append(
                "tuple offset %d is not present in block %s"
                % (tuple_offset, block.block_id)
            )
        return result

    requested_dictionary = catalog.get(dictionary_id, requested_dictionary_version)
    if requested_dictionary is None:
        result.status = "DICTIONARY_VERSION_MISSING"
        result.errors.append(
            "dictionary %s/%s is not available"
            % (dictionary_id, requested_dictionary_version)
        )
        return result

    pinned_dictionary = catalog.get(dictionary_id, pinned_version)
    ranges, _, _ = compute_ranges(block, pinned_dictionary)
    result.range_info = find_range_for_offset(ranges, int(tuple_offset))

    try:
        decoded = decode_tuple(record, requested_dictionary)
    except Exception as exc:
        result.status = "DICTIONARY_DECODE_ERROR"
        result.errors.append("%s: %s" % (type(exc).__name__, exc))
        if requested_dictionary_version != pinned_version:
            result.wrong_tuple = WrongTuple(
                page_id=page.page_id,
                offset=record.offset,
                used_dictionary_version=requested_dictionary_version,
                pinned_dictionary_version=pinned_version,
                expected_digest=digest or record.plaintext_digest,
                actual_digest=None,
                decoded_values=None,
                correct_values=_safe_correct_values(record, pinned_dictionary),
                token_ids=record.token_ids,
                reason="dictionary version mismatch caused decode failure",
                request_id=request_id,
            )
        return result

    expected_digest = digest or record.plaintext_digest
    result.actual_digest = decoded.digest
    result.expected_digest = expected_digest
    result.values = decoded.values

    if decoded.digest == expected_digest:
        result.ok = True
        result.status = "OK"
        return result

    reason = (
        "dictionary_version_mismatch"
        if requested_dictionary_version != pinned_version
        else "tuple_digest_mismatch"
    )
    result.status = "WRONG_TUPLE_DIGEST_MISMATCH"
    result.errors.append(
        "decoded digest %s does not match expected %s"
        % (decoded.digest, expected_digest)
    )
    result.wrong_tuple = WrongTuple(
        page_id=page.page_id,
        offset=record.offset,
        used_dictionary_version=requested_dictionary_version,
        pinned_dictionary_version=pinned_version,
        expected_digest=expected_digest,
        actual_digest=decoded.digest,
        decoded_values=decoded.values,
        correct_values=_safe_correct_values(record, pinned_dictionary),
        token_ids=record.token_ids,
        reason=reason,
        request_id=request_id,
    )
    return result


class PageCompressionValidator:
    """Stateful offline validator bound to a dictionary catalog/event log."""

    def __init__(
        self,
        dictionaries: Optional[Sequence[DictionaryVersion]] = None,
        events: Optional[Sequence[UpdateEvent]] = None,
        active_dictionary: Optional[Dict[str, str]] = None,
        catalog: Optional[DictionaryCatalog] = None,
    ) -> None:
        self.catalog = catalog or DictionaryCatalog(dictionaries, active_dictionary)
        self.events = sorted_events(events or ())
        self.catalog.apply_events(self.events)

    def read(
        self,
        page: Page,
        dictionary_version: str,
        block: Optional[CompressedBlock],
        tuple_offset: int,
        digest: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> RandomReadResult:
        return perform_random_read(
            catalog=self.catalog,
            page=page,
            requested_dictionary_version=dictionary_version,
            block=block,
            tuple_offset=tuple_offset,
            digest=digest,
            request_id=request_id,
        )

    def analyze_page(
        self,
        page: Page,
        block: Optional[CompressedBlock],
        directory_entries: Sequence[TupleDirectoryEntry] = (),
        rebuild_events: Sequence[UpdateEvent] = (),
    ) -> PageAnalysis:
        pinned_version = page.dictionary_version
        dictionary_id = page.dictionary_id
        analysis = PageAnalysis(
            page_id=page.page_id,
            status=PageStatus.HEALTHY.value,
            pinned_dictionary_version=pinned_version,
            active_dictionary_version=self.catalog.active_version(dictionary_id),
            block_id=block.block_id if block is not None else page.block_id,
            dictionary_id=dictionary_id,
            rebuild_events=list(rebuild_events),
        )

        if block is None:
            analysis.status = PageStatus.CORRUPT.value
            analysis.errors.append("page has no compressed block")
            analysis.missing_offsets = list(page.tuple_offsets)
            return analysis

        if block.page_id != page.page_id:
            analysis.errors.append(
                "block %s belongs to page %s but was supplied for page %s"
                % (block.block_id, block.page_id, page.page_id)
            )
        if block.dictionary_version != page.dictionary_version:
            analysis.errors.append(
                "page header pins %s but block %s is encoded with %s"
                % (
                    page.dictionary_version,
                    block.block_id,
                    block.dictionary_version,
                )
            )

        pinned_version = block.dictionary_version or page.dictionary_version
        dictionary_id = block.dictionary_id or page.dictionary_id
        analysis.pinned_dictionary_version = pinned_version
        analysis.dictionary_id = dictionary_id
        analysis.active_dictionary_version = self.catalog.active_version(
            dictionary_id
        )

        pinned_dictionary = self.catalog.get(dictionary_id, pinned_version)
        if pinned_dictionary is None:
            analysis.errors.append(
                "pinned dictionary %s/%s is missing"
                % (dictionary_id, pinned_version)
            )

        ranges, decoded, decode_errors = compute_ranges(block, pinned_dictionary)
        analysis.ranges = ranges
        for offset, error in sorted(decode_errors.items()):
            analysis.errors.append("offset %d decode failed: %s" % (offset, error))

        try:
            records = block.record_map()
        except Exception as exc:
            analysis.errors.append("block structure error: %s" % exc)
            analysis.status = PageStatus.CORRUPT.value
            return analysis

        entries_by_offset = {entry.offset: entry for entry in directory_entries}
        all_offsets = sorted(
            set(page.tuple_offsets)
            | set(block.all_offsets)
            | set(entries_by_offset)
        )

        for offset in all_offsets:
            entry = entries_by_offset.get(offset)
            if entry is not None and entry.state != "live":
                continue

            record = records.get(offset)
            if record is None:
                if offset not in analysis.missing_offsets:
                    analysis.missing_offsets.append(offset)
                continue

            if offset in decode_errors or offset not in decoded:
                analysis.corrupt_offsets.append(offset)
                continue

            decoded_tuple = decoded[offset]
            expected_digest = (
                entry.digest if entry is not None else record.plaintext_digest
            )
            if decoded_tuple.digest != expected_digest:
                analysis.corrupt_offsets.append(offset)
                analysis.errors.append(
                    "tuple offset %d summary mismatch: expected %s got %s"
                    % (offset, expected_digest, decoded_tuple.digest)
                )
                continue

            range_info = find_range_for_offset(ranges, offset)
            analysis.visible_tuples.append(
                VisibleTuple(
                    page_id=page.page_id,
                    offset=offset,
                    values=decoded_tuple.values,
                    digest=decoded_tuple.digest,
                    dictionary_version=pinned_version,
                    block_id=block.block_id,
                    chunk_id=range_info.chunk_id if range_info else None,
                    range_start=range_info.start_offset if range_info else offset,
                    range_end=range_info.end_offset if range_info else offset,
                    best_effort_partial=(
                        range_info is not None and not range_info.complete_chunk
                    ),
                )
            )

        analysis.missing_offsets = sorted(set(analysis.missing_offsets))
        analysis.corrupt_offsets = sorted(set(analysis.corrupt_offsets))

        for range_info in ranges:
            if not range_info.complete_chunk:
                analysis.warnings.append(
                    "range %d-%d in chunk %s is partial"
                    % (
                        range_info.start_offset,
                        range_info.end_offset,
                        range_info.chunk_id,
                    )
                )
            if range_info.decodable and not range_info.verified:
                analysis.warnings.append(
                    "range %d-%d is decodable but not fully verified"
                    % (range_info.start_offset, range_info.end_offset)
                )

        active_version = analysis.active_dictionary_version
        if active_version and active_version != pinned_version:
            legacy_dictionary = self.catalog.get(dictionary_id, active_version)
            if legacy_dictionary is None:
                analysis.errors.append(
                    "活动字典 %s/%s 不在版本目录中；旧随机读无法解析"
                    % (dictionary_id, active_version)
                )
                analysis.corrupt_offsets.extend(
                    tuple_visible.offset for tuple_visible in analysis.visible_tuples
                )
                analysis.corrupt_offsets = sorted(set(analysis.corrupt_offsets))
            else:
                for visible_tuple in analysis.visible_tuples:
                    record = records[visible_tuple.offset]
                    try:
                        legacy_decoded = decode_tuple(record, legacy_dictionary)
                    except Exception as exc:
                        analysis.wrong_tuples.append(
                            WrongTuple(
                                page_id=page.page_id,
                                offset=visible_tuple.offset,
                                used_dictionary_version=active_version,
                                pinned_dictionary_version=pinned_version,
                                expected_digest=visible_tuple.digest,
                                actual_digest=None,
                                decoded_values=None,
                                correct_values=visible_tuple.values,
                                token_ids=record.token_ids,
                                reason=(
                                    "legacy active-dictionary read failed: %s" % exc
                                ),
                                request_id="legacy-audit",
                            )
                        )
                        continue

                    if legacy_decoded.digest != visible_tuple.digest:
                        analysis.wrong_tuples.append(
                            WrongTuple(
                                page_id=page.page_id,
                                offset=visible_tuple.offset,
                                used_dictionary_version=active_version,
                                pinned_dictionary_version=pinned_version,
                                expected_digest=visible_tuple.digest,
                                actual_digest=legacy_decoded.digest,
                                decoded_values=legacy_decoded.values,
                                correct_values=visible_tuple.values,
                                token_ids=record.token_ids,
                                reason=(
                                    "active dictionary %s overwrote shared "
                                    "version; old page pins %s"
                                    % (active_version, pinned_version)
                                ),
                                request_id="legacy-audit",
                            )
                        )
                    else:
                        analysis.warnings.append(
                            "offset %d uses non-pinned %s but digest is unchanged"
                            % (visible_tuple.offset, active_version)
                        )

        if analysis.corrupt_offsets or analysis.errors or pinned_dictionary is None:
            analysis.status = PageStatus.CORRUPT.value
        elif analysis.missing_offsets or any(
            not range_info.complete_chunk for range_info in ranges
        ):
            analysis.status = PageStatus.PARTIAL.value
        elif analysis.wrong_tuples:
            analysis.status = PageStatus.DICTIONARY_STALE.value
        elif rebuild_events:
            analysis.status = PageStatus.REBUILT.value
        else:
            analysis.status = PageStatus.HEALTHY.value

        return analysis


def random_read(
    page: Page,
    dictionary_version: str,
    block: Optional[CompressedBlock],
    tuple_offset: int,
    digest: Optional[str] = None,
    dictionaries: Optional[Sequence[DictionaryVersion]] = None,
    catalog: Optional[DictionaryCatalog] = None,
    events: Optional[Sequence[UpdateEvent]] = None,
    active_dictionary: Optional[Dict[str, str]] = None,
) -> RandomReadResult:
    """Convenience function for one explicit random-access validation."""

    active_catalog = catalog or DictionaryCatalog(dictionaries or ())
    validator = PageCompressionValidator(
        catalog=active_catalog,
        events=events,
        active_dictionary=active_dictionary,
    )
    return validator.read(
        page=page,
        dictionary_version=dictionary_version,
        block=block,
        tuple_offset=tuple_offset,
        digest=digest,
    )


def evaluate_case(case: CompressionCase) -> ValidationReport:
    """Run the complete timeline, page analysis, reads, and recovery plan."""

    validator = PageCompressionValidator(
        dictionaries=case.dictionaries,
        events=case.events,
        active_dictionary=case.active_dictionary,
    )
    blocks_by_id = {block.block_id: block for block in case.blocks}
    report = ValidationReport(case_name=case.name)

    for page in case.pages:
        effective_page, effective_block, rebuilds = select_effective_page_and_block(
            page, case.events, blocks_by_id
        )
        directory_entries = case.directory.get(page.page_id, ())
        analysis = validator.analyze_page(
            effective_page, effective_block, directory_entries, rebuilds
        )

        for request in case.reads:
            if request.page_id != page.page_id:
                continue
            result = validator.read(
                page=effective_page,
                dictionary_version=request.dictionary_version,
                block=effective_block,
                tuple_offset=request.tuple_offset,
                digest=request.digest,
                request_id=request.request_id,
            )
            analysis.random_read_results.append(result)
            report.random_read_results.append(result)

        report.page_analyses.append(analysis)

    wrong_by_key: Dict[Tuple[str, int, str], WrongTuple] = {}
    for analysis in report.page_analyses:
        candidates = list(analysis.wrong_tuples)
        for result in analysis.random_read_results:
            if result.wrong_tuple is not None:
                candidates.append(result.wrong_tuple)
        for item in candidates:
            key = item.key()
            existing = wrong_by_key.get(key)
            if existing is None or (
                existing.request_id == "legacy-audit" and item.request_id != "legacy-audit"
            ):
                wrong_by_key[key] = item
    report.wrong_tuples = [
        wrong_by_key[key]
        for key in sorted(wrong_by_key, key=lambda item: (item[0], item[1], item[2]))
    ]

    for analysis in report.page_analyses:
        if analysis.status in (PageStatus.HEALTHY.value, PageStatus.REBUILT.value):
            continue

        reasons = list(analysis.errors)
        if analysis.missing_offsets:
            reasons.append(
                "缺失或未完整写入 tuple offsets: %s"
                % ", ".join(str(offset) for offset in analysis.missing_offsets)
            )
        if analysis.corrupt_offsets:
            reasons.append(
                "摘要/解码损坏 tuple offsets: %s"
                % ", ".join(str(offset) for offset in analysis.corrupt_offsets)
            )
        if analysis.wrong_tuples:
            reasons.append(
                "错误 tuple offsets: %s"
                % ", ".join(
                    str(item.offset)
                    for item in sorted(analysis.wrong_tuples, key=lambda x: x.offset)
                )
            )
        if any(not range_info.complete_chunk for range_info in analysis.ranges):
            reasons.append("存在部分压缩块，页范围未全部完整")

        severity = "error"
        if analysis.status == PageStatus.DICTIONARY_STALE.value and analysis.wrong_tuples:
            severity = "error"
        elif analysis.status == PageStatus.DICTIONARY_STALE.value:
            severity = "warning"

        report.corrupt_pages.append(
            CorruptPage(
                page_id=analysis.page_id,
                status=analysis.status,
                severity=severity,
                reasons=reasons,
                corrupt_offsets=list(analysis.corrupt_offsets),
                missing_offsets=list(analysis.missing_offsets),
                wrong_tuple_offsets=sorted(
                    {item.offset for item in analysis.wrong_tuples}
                ),
                dictionary_version=analysis.pinned_dictionary_version,
                active_dictionary_version=analysis.active_dictionary_version,
                block_id=analysis.block_id,
            )
        )

    report.corrupt_pages.sort(key=lambda item: item.page_id)

    from .planner import RecoveryPlanner

    report.recovery_order = RecoveryPlanner().plan(report)
    for corrupt_page in report.corrupt_pages:
        analysis = next(
            item for item in report.page_analyses if item.page_id == corrupt_page.page_id
        )
        corrupt_page.recovery_action_ids = [
            action.order
            for action in report.recovery_order
            if action.target == corrupt_page.page_id
            or action.params.get("page_id") == corrupt_page.page_id
            or corrupt_page.page_id in action.params.get("page_ids", [])
            or (
                action.params.get("dictionary_id") == analysis.dictionary_id
                and action.params.get("version")
                in {
                    corrupt_page.dictionary_version,
                    corrupt_page.active_dictionary_version,
                }
            )
        ]

    visible_count = sum(len(analysis.visible_tuples) for analysis in report.page_analyses)
    missing_count = sum(len(analysis.missing_offsets) for analysis in report.page_analyses)
    report.summary = {
        "pages": len(report.page_analyses),
        "healthy_pages": sum(
            1
            for analysis in report.page_analyses
            if analysis.status
            in (PageStatus.HEALTHY.value, PageStatus.REBUILT.value)
        ),
        "corrupt_pages": len(report.corrupt_pages),
        "partial_pages": sum(
            1
            for analysis in report.page_analyses
            if analysis.status == PageStatus.PARTIAL.value
        ),
        "dictionary_stale_pages": sum(
            1
            for analysis in report.page_analyses
            if analysis.status == PageStatus.DICTIONARY_STALE.value
        ),
        "visible_tuples": visible_count,
        "wrong_tuples": len(report.wrong_tuples),
        "missing_tuple_offsets": missing_count,
        "random_reads": len(report.random_read_results),
        "random_read_failures": sum(
            1 for result in report.random_read_results if not result.ok
        ),
        "recovery_actions": len(report.recovery_order),
    }
    return report
