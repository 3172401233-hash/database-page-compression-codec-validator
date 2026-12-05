"""Versioned dictionary catalog and update-event timeline helpers."""

from __future__ import annotations

from dataclasses import replace
from typing import Dict, Mapping, Optional, Sequence, Tuple

from .model import (
    DictionaryVersion,
    EventKind,
    Page,
    PageStatus,
    CompressedBlock,
    UpdateEvent,
)


class DictionaryCatalog:
    """Lookup for immutable dictionary versions and active pointers."""

    def __init__(
        self,
        dictionaries: Optional[Sequence[DictionaryVersion]] = None,
        active_dictionary: Optional[Mapping[str, str]] = None,
    ) -> None:
        self._versions: Dict[Tuple[str, str], DictionaryVersion] = {}
        self.active_versions: Dict[str, str] = dict(active_dictionary or {})
        self.status_overrides: Dict[Tuple[str, str], str] = {}
        for dictionary in dictionaries or ():
            self.add(dictionary)

    def add(self, dictionary: DictionaryVersion) -> None:
        key = (dictionary.dictionary_id, dictionary.version)
        self._versions[key] = dictionary
        self.status_overrides.setdefault(key, dictionary.status)

    def get(
        self, dictionary_id: str, version: str
    ) -> Optional[DictionaryVersion]:
        return self._versions.get((dictionary_id, version))

    def require(self, dictionary_id: str, version: str) -> DictionaryVersion:
        dictionary = self.get(dictionary_id, version)
        if dictionary is None:
            raise KeyError(
                "missing dictionary %s/%s" % (dictionary_id, version)
            )
        return dictionary

    def active_version(self, dictionary_id: str) -> Optional[str]:
        return self.active_versions.get(dictionary_id)

    def status(self, dictionary_id: str, version: str) -> str:
        return self.status_overrides.get(
            (dictionary_id, version), "available"
        )

    def apply_event(self, event: UpdateEvent) -> None:
        if event.kind == EventKind.DICTIONARY_REPLACED.value:
            dictionary_id = event.dictionary_id or "shared-dictionary"
            if event.dictionary_version:
                self.active_versions[dictionary_id] = event.dictionary_version
            if event.previous_version:
                self.status_overrides[
                    (dictionary_id, event.previous_version)
                ] = "superseded"
            if event.overwrite and event.previous_version:
                self.status_overrides[
                    (dictionary_id, event.previous_version)
                ] = "overwritten"
        elif event.kind == EventKind.DICTIONARY_PUBLISHED.value:
            dictionary_id = event.dictionary_id or "shared-dictionary"
            if event.dictionary_version and event.overwrite:
                self.active_versions[dictionary_id] = event.dictionary_version

    def apply_events(self, events: Sequence[UpdateEvent]) -> None:
        for event in sorted(events, key=lambda item: item.seq):
            self.apply_event(event)


def sorted_events(events: Sequence[UpdateEvent]) -> Tuple[UpdateEvent, ...]:
    return tuple(sorted(events, key=lambda event: (event.seq, event.kind)))


def page_rebuild_events(
    page_id: str, events: Sequence[UpdateEvent]
) -> Tuple[UpdateEvent, ...]:
    return tuple(
        sorted(
            (
                event
                for event in events
                if event.page_id == page_id
                and event.kind == EventKind.PAGE_REBUILT.value
            ),
            key=lambda event: event.seq,
        )
    )


def select_effective_page_and_block(
    page: Page,
    events: Sequence[UpdateEvent],
    blocks_by_id: Mapping[str, CompressedBlock],
) -> Tuple[Page, Optional[CompressedBlock], Tuple[UpdateEvent, ...]]:
    """Apply page-rebuild events to the initial page/block references."""

    rebuilds = page_rebuild_events(page.page_id, events)
    effective_page = page
    effective_block = (
        blocks_by_id.get(page.block_id) if page.block_id else None
    )

    for event in rebuilds:
        if event.block_id and event.block_id in blocks_by_id:
            effective_block = blocks_by_id[event.block_id]
        if event.dictionary_version:
            effective_page = replace(
                effective_page,
                dictionary_version=event.dictionary_version,
                block_id=event.block_id or effective_page.block_id,
                state=PageStatus.REBUILT.value,
                rebuild_seq=event.seq,
            )

    return effective_page, effective_block, rebuilds
