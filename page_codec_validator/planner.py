"""Deterministic recovery-order planning."""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence

from .model import (
    CorruptPage,
    PageAnalysis,
    PageStatus,
    RecoveryAction,
    RecoveryActionType,
    ValidationReport,
    canonical_json,
)


class RecoveryPlanner:
    """Build an ordered, dependency-aware recovery plan from a report."""

    def plan(self, report: ValidationReport) -> List[RecoveryAction]:
        actions: List[RecoveryAction] = []
        seen_keys = set()
        analyses_by_page: Dict[str, PageAnalysis] = {
            analysis.page_id: analysis for analysis in report.page_analyses
        }

        def add(
            action_type: str,
            target: str,
            phase: str,
            rationale: str,
            params: Optional[Dict[str, object]] = None,
            depends_on: Optional[Sequence[int]] = None,
            dedupe_key: Optional[tuple] = None,
        ) -> int:
            key = dedupe_key or (
                action_type,
                target,
                canonical_json(params or {}),
            )
            if key in seen_keys:
                for action in actions:
                    if (
                        action.action_type == action_type
                        and action.target == target
                    ):
                        return action.order
            order = len(actions) + 1
            action = RecoveryAction(
                order=order,
                action_type=action_type,
                target=target,
                phase=phase,
                rationale=rationale,
                params=dict(params or {}),
                depends_on=list(dict.fromkeys(depends_on or [])),
            )
            actions.append(action)
            seen_keys.add(key)
            return order

        dictionary_versions = self._dictionary_versions(report.corrupt_pages, analyses_by_page)
        preserve_orders: Dict[tuple, int] = {}
        restore_orders: Dict[tuple, int] = {}
        verify_orders: Dict[tuple, int] = {}
        dictionary_page_refs: Dict[tuple, List[str]] = {}
        restore_page_refs: Dict[tuple, List[str]] = {}

        for corrupt_page in report.corrupt_pages:
            analysis = analyses_by_page.get(corrupt_page.page_id)
            dictionary_id = analysis.dictionary_id if analysis else "shared-dictionary"
            pinned_key = (dictionary_id, corrupt_page.dictionary_version)
            active_version = corrupt_page.active_dictionary_version
            active_key = (dictionary_id, active_version or "")
            dictionary_page_refs.setdefault(pinned_key, []).append(corrupt_page.page_id)
            if active_version:
                dictionary_page_refs.setdefault(active_key, []).append(corrupt_page.page_id)

            needs_restore = (
                corrupt_page.status in (
                    PageStatus.DICTIONARY_STALE.value,
                    PageStatus.CORRUPT.value,
                    PageStatus.PARTIAL.value,
                )
                and (
                    active_version != corrupt_page.dictionary_version
                    or corrupt_page.status == PageStatus.CORRUPT.value
                )
            )
            if needs_restore:
                restore_page_refs.setdefault(pinned_key, []).append(corrupt_page.page_id)

        # Phase 1: preserve and restore versioned dictionaries before page writes.
        for dictionary_id, version in sorted(dictionary_versions):
            key = (dictionary_id, version)
            target = "%s/%s" % key
            preserve_orders[key] = add(
                RecoveryActionType.PRESERVE_DICTIONARY.value,
                target,
                "dictionary-safety",
                "先冻结并备份该字典版本，防止共享字典再次被覆盖或在恢复中丢失。",
                {
                    "dictionary_id": dictionary_id,
                    "version": version,
                    "page_ids": sorted(set(dictionary_page_refs.get(key, []))),
                },
            )

        for pinned_key, page_ids in sorted(restore_page_refs.items()):
            if pinned_key in preserve_orders:
                restore_orders[pinned_key] = add(
                    RecoveryActionType.RESTORE_DICTIONARY.value,
                    "%s/%s" % pinned_key,
                    "dictionary-restore",
                    "恢复旧页钉扎的字典版本，使旧压缩块在页重建前仍可按版本解码。",
                    {
                        "dictionary_id": pinned_key[0],
                        "version": pinned_key[1],
                        "restore_source": "dictionary backup/replica or forensic catalog",
                        "page_ids": sorted(set(page_ids)),
                    },
                    depends_on=[preserve_orders[pinned_key]],
                    dedupe_key=("restore", pinned_key),
                )

        for dictionary_id, version in sorted(dictionary_versions):
            key = (dictionary_id, version)
            dependencies = []
            if key in restore_orders:
                dependencies.append(restore_orders[key])
            elif key in preserve_orders:
                dependencies.append(preserve_orders[key])
            verify_orders[key] = add(
                RecoveryActionType.VERIFY_DICTIONARY.value,
                "%s/%s" % key,
                "dictionary-verification",
                "校验字典摘要和 token id 映射，确认恢复后的版本与页头引用一致。",
                {
                    "dictionary_id": dictionary_id,
                    "version": version,
                    "page_ids": sorted(set(dictionary_page_refs.get(key, []))),
                },
                depends_on=dependencies,
                dedupe_key=("verify-dict", key),
            )

        dictionary_gate = list(verify_orders.values())

        # Phase 2: runtime containment and version pinning.
        pin_order = add(
            RecoveryActionType.PIN_PAGE_DICTIONARY.value,
            "all-affected-pages",
            "containment",
            "随机读取必须使用页头钉扎的 dictionary version，禁止直接使用活动共享字典指针。",
            {
                "page_ids": [page.page_id for page in report.corrupt_pages],
                "rule": "page.dictionary_version -> DictionaryCatalog.get",
            },
            depends_on=dictionary_gate,
        )
        quarantine_order = add(
            RecoveryActionType.QUARANTINE_READS.value,
            "random-read-path",
            "containment",
            "隔离摘要不匹配和部分写入 offset，避免把错误 tuple 返给表/索引扫描。",
            {
                "page_ids": [page.page_id for page in report.corrupt_pages],
                "wrong_offsets": {
                    page.page_id: page.wrong_tuple_offsets
                    for page in report.corrupt_pages
                },
            },
            depends_on=[pin_order],
        )

        # Phase 3: complete partial blocks or rebuild affected pages.
        repair_orders: Dict[str, int] = {}
        for corrupt_page in sorted(report.corrupt_pages, key=lambda item: item.page_id):
            analysis = analyses_by_page.get(corrupt_page.page_id)
            dictionary_id = analysis.dictionary_id if analysis else "shared-dictionary"
            pinned_key = (dictionary_id, corrupt_page.dictionary_version)
            active_key = (dictionary_id, corrupt_page.active_dictionary_version or "")
            dependencies = [quarantine_order]
            if pinned_key in verify_orders:
                dependencies.append(verify_orders[pinned_key])
            if active_key[1] and active_key in verify_orders:
                dependencies.append(verify_orders[active_key])

            partial_only = (
                corrupt_page.status == PageStatus.PARTIAL.value
                and corrupt_page.active_dictionary_version
                == corrupt_page.dictionary_version
                and not corrupt_page.wrong_tuple_offsets
            )
            partial_chunks = []
            if analysis is not None:
                partial_chunks = [
                    range_info.chunk_id
                    for range_info in analysis.ranges
                    if not range_info.complete_chunk and range_info.chunk_id
                ]

            if partial_only and corrupt_page.missing_offsets:
                repair_orders[corrupt_page.page_id] = add(
                    RecoveryActionType.REWRITE_PARTIAL_BLOCK.value,
                    corrupt_page.block_id or corrupt_page.page_id,
                    "data-repair",
                    "重写未完成压缩块，补齐缺失 tuple offset，并重新计算块/摘要校验。",
                    {
                        "page_id": corrupt_page.page_id,
                        "block_id": corrupt_page.block_id,
                        "chunk_ids": sorted(set(partial_chunks)),
                        "missing_offsets": list(corrupt_page.missing_offsets),
                    },
                    depends_on=dependencies,
                )
            else:
                target_version = (
                    corrupt_page.active_dictionary_version
                    or corrupt_page.dictionary_version
                )
                repair_orders[corrupt_page.page_id] = add(
                    RecoveryActionType.REBUILD_PAGE.value,
                    corrupt_page.page_id,
                    "page-rebuild",
                    "使用已验证的权威 tuple 或正确旧字典解码结果重建页，"
                    "并写入完整压缩块与新的页字典版本。",
                    {
                        "page_id": corrupt_page.page_id,
                        "old_block_id": corrupt_page.block_id,
                        "pinned_dictionary_version": corrupt_page.dictionary_version,
                        "target_dictionary_version": target_version,
                        "corrupt_offsets": list(corrupt_page.corrupt_offsets),
                        "missing_offsets": list(corrupt_page.missing_offsets),
                        "wrong_tuple_offsets": list(corrupt_page.wrong_tuple_offsets),
                        "partial_chunk_ids": sorted(set(partial_chunks)),
                    },
                    depends_on=dependencies,
                )

        # Phase 4: random-access verification for every affected page.
        verify_read_orders: Dict[str, int] = {}
        for corrupt_page in sorted(report.corrupt_pages, key=lambda item: item.page_id):
            analysis = analyses_by_page.get(corrupt_page.page_id)
            offsets = set(corrupt_page.corrupt_offsets)
            offsets.update(corrupt_page.missing_offsets)
            if analysis is not None:
                offsets.update(tuple_item.offset for tuple_item in analysis.visible_tuples)
            verify_read_orders[corrupt_page.page_id] = add(
                RecoveryActionType.VERIFY_RANDOM_ACCESS.value,
                corrupt_page.page_id,
                "verification",
                "按 tuple offset 随机读取并比对摘要；覆盖原错误 offset 和曾经缺失的范围。",
                {
                    "page_id": corrupt_page.page_id,
                    "tuple_offsets": sorted(offsets),
                    "expected_digest": "tuple directory digest",
                },
                depends_on=[repair_orders[corrupt_page.page_id]],
            )

        # Phase 5: publish only after verification succeeds.
        for corrupt_page in sorted(report.corrupt_pages, key=lambda item: item.page_id):
            add(
                RecoveryActionType.PUBLISH_REBUILT_PAGE.value,
                corrupt_page.page_id,
                "publish",
                "校验通过后切换页头/块指针并恢复随机读；失败则保留隔离状态并回滚。",
                {
                    "page_id": corrupt_page.page_id,
                    "block_id": corrupt_page.block_id,
                },
                depends_on=[verify_read_orders[corrupt_page.page_id]],
            )

        return actions

    @staticmethod
    def _dictionary_versions(
        corrupt_pages: Sequence[CorruptPage],
        analyses_by_page: Dict[str, PageAnalysis],
    ) -> List[tuple]:
        versions = set()
        for page in corrupt_pages:
            analysis = analyses_by_page.get(page.page_id)
            dictionary_id = analysis.dictionary_id if analysis else "shared-dictionary"
            if page.dictionary_version:
                versions.add((dictionary_id, page.dictionary_version))
            if page.active_dictionary_version:
                versions.add((dictionary_id, page.active_dictionary_version))
        return sorted(versions)


def plan_recovery(report: ValidationReport) -> List[RecoveryAction]:
    return RecoveryPlanner().plan(report)
