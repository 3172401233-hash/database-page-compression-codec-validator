"""Core data models for the offline page-compression validator.

All objects are plain Python data structures.  The validator never opens a
database file; it models the versioned dictionary and compressed page records
described by the task.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple


DIGEST_PREFIX = "sha256:"
CODEC_FORMAT = "dict-page-codec/1"


class CodecError(ValueError):
    """Raised when a compressed record cannot be decoded safely."""


def canonical_json(value: Any) -> str:
    """Return a stable JSON representation used by all summaries."""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def digest_text(text: str) -> str:
    return DIGEST_PREFIX + hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest_values(values: Sequence[str]) -> str:
    """Digest a logical tuple represented as ordered field strings."""
    return digest_text(canonical_json(list(values)))


def digest_segments(segments: Sequence["Segment"]) -> str:
    return digest_text(canonical_json([segment.to_dict() for segment in segments]))


class PageKind(str, Enum):
    TABLE = "table"
    INDEX = "index"


class TupleState(str, Enum):
    LIVE = "live"
    DELETED = "deleted"
    UPDATED = "updated"
    VACUUMED = "vacuumed"


class EventKind(str, Enum):
    DICTIONARY_PUBLISHED = "dictionary_published"
    DICTIONARY_REPLACED = "dictionary_replaced"
    BLOCK_WRITTEN = "block_written"
    PARTIAL_COMPRESSION = "partial_compression"
    PAGE_REBUILT = "page_rebuilt"
    READ_REQUESTED = "read_requested"


class PageStatus(str, Enum):
    HEALTHY = "healthy"
    REBUILT = "rebuilt"
    PARTIAL = "partial"
    DICTIONARY_STALE = "dictionary_stale"
    CORRUPT = "corrupt"


class RecoveryActionType(str, Enum):
    PRESERVE_DICTIONARY = "preserve_dictionary"
    RESTORE_DICTIONARY = "restore_dictionary_version"
    VERIFY_DICTIONARY = "verify_dictionary_digest"
    PIN_PAGE_DICTIONARY = "pin_page_dictionary_version"
    QUARANTINE_READS = "quarantine_stale_random_reads"
    REWRITE_PARTIAL_BLOCK = "rewrite_partial_compressed_block"
    REBUILD_PAGE = "rebuild_page"
    VERIFY_RANDOM_ACCESS = "verify_random_access"
    PUBLISH_REBUILT_PAGE = "publish_rebuilt_page"


@dataclass(frozen=True)
class Segment:
    """One lossless segment of an encoded field.

    A token segment references a one-based dictionary term id.  A literal
    segment stores the exact original substring.
    """

    kind: str
    token_id: Optional[int] = None
    text: Optional[str] = None

    @classmethod
    def token(cls, token_id: int) -> "Segment":
        return cls(kind="token", token_id=token_id)

    @classmethod
    def literal(cls, text: str) -> "Segment":
        return cls(kind="literal", text=text)

    def to_dict(self) -> Dict[str, Any]:
        if self.kind == "token":
            return {"t": "tok", "id": self.token_id}
        return {"t": "lit", "v": self.text}


@dataclass(frozen=True)
class DictionaryVersion:
    """An immutable version of a shared compression dictionary."""

    version: str
    terms: Sequence[str]
    dictionary_id: str = "shared-dictionary"
    seq: int = 0
    status: str = "available"
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        terms = tuple(str(term) for term in self.terms)
        object.__setattr__(self, "terms", terms)
        payload = canonical_json(
            {
                "dictionary_id": self.dictionary_id,
                "version": self.version,
                "terms": terms,
            }
        )
        object.__setattr__(self, "digest", digest_text(payload))

    def token_text(self, token_id: int) -> str:
        if not isinstance(token_id, int) or isinstance(token_id, bool):
            raise CodecError("dictionary token id must be an integer")
        if token_id < 1 or token_id > len(self.terms):
            raise CodecError(
                "token id %s is outside dictionary %s/%s with %d terms"
                % (token_id, self.dictionary_id, self.version, len(self.terms))
            )
        return self.terms[token_id - 1]


@dataclass(frozen=True)
class EncodedTuple:
    """A compressed tuple located by its page line-pointer offset."""

    offset: int
    fields: Tuple[Tuple[Segment, ...], ...]
    dictionary_version: str
    plaintext_digest: str
    compressed_digest: str
    wire: str

    @property
    def token_ids(self) -> Tuple[int, ...]:
        ids = []
        for field_segments in self.fields:
            for segment in field_segments:
                if segment.kind == "token" and segment.token_id is not None:
                    ids.append(segment.token_id)
        return tuple(ids)


@dataclass
class CompressedChunk:
    """A contiguous or explicitly offset-listed compression chunk."""

    chunk_id: str
    offsets: Sequence[int]
    records: Sequence[EncodedTuple] = field(default_factory=list)
    write_complete: bool = True
    bytes_written: int = 0
    bytes_expected: int = 0
    checksum: Optional[str] = None

    def __post_init__(self) -> None:
        self.offsets = tuple(int(offset) for offset in self.offsets)
        self.records = tuple(self.records)

    @property
    def record_map(self) -> Dict[int, EncodedTuple]:
        return {record.offset: record for record in self.records}

    @property
    def available_offsets(self) -> Tuple[int, ...]:
        return tuple(sorted(record.offset for record in self.records))

    @property
    def complete(self) -> bool:
        if not self.write_complete:
            return False
        if self.bytes_expected and self.bytes_written < self.bytes_expected:
            return False
        return True

    @property
    def missing_offsets(self) -> Tuple[int, ...]:
        present = self.record_map
        return tuple(offset for offset in self.offsets if offset not in present)


@dataclass
class CompressedBlock:
    """A compressed block belonging to one page and one dictionary version."""

    block_id: str
    page_id: str
    dictionary_version: str
    chunks: Sequence[CompressedChunk] = field(default_factory=list)
    dictionary_id: str = "shared-dictionary"
    format_version: str = CODEC_FORMAT
    digest: Optional[str] = None

    def __post_init__(self) -> None:
        self.chunks = tuple(self.chunks)

    def record_map(self) -> Dict[int, EncodedTuple]:
        records: Dict[int, EncodedTuple] = {}
        for chunk in self.chunks:
            for offset, record in chunk.record_map.items():
                if offset in records:
                    raise CodecError(
                        "duplicate tuple offset %d in block %s"
                        % (offset, self.block_id)
                    )
                records[offset] = record
        return records

    def chunk_for_offset(self, offset: int) -> Optional[CompressedChunk]:
        for chunk in self.chunks:
            if offset in chunk.record_map or offset in chunk.offsets:
                return chunk
        return None

    @property
    def all_offsets(self) -> Tuple[int, ...]:
        offsets = []
        for chunk in self.chunks:
            offsets.extend(chunk.offsets)
        return tuple(sorted(set(offsets)))


@dataclass
class Page:
    """A table or index page descriptor.

    ``dictionary_version`` is the version pinned by the page header and by the
    compressed records.  The active dictionary pointer may move later.
    """

    page_id: str
    dictionary_version: str
    page_kind: PageKind = PageKind.TABLE
    dictionary_id: str = "shared-dictionary"
    block_id: Optional[str] = None
    tuple_offsets: Sequence[int] = field(default_factory=list)
    state: str = "active"
    rebuild_seq: Optional[int] = None
    expected_digest: Optional[str] = None
    note: str = ""

    def __post_init__(self) -> None:
        self.tuple_offsets = tuple(int(offset) for offset in self.tuple_offsets)
        if isinstance(self.page_kind, str):
            self.page_kind = PageKind(self.page_kind)


@dataclass
class TupleDirectoryEntry:
    """Page line-pointer/directory metadata and optional authoritative values."""

    offset: int
    digest: str
    values: Optional[Sequence[str]] = None
    state: str = TupleState.LIVE.value
    note: str = ""

    def __post_init__(self) -> None:
        if self.values is not None:
            self.values = tuple(str(value) for value in self.values)

    @classmethod
    def from_values(
        cls,
        offset: int,
        values: Sequence[str],
        state: str = TupleState.LIVE.value,
        note: str = "",
    ) -> "TupleDirectoryEntry":
        return cls(
            offset=offset,
            digest=digest_values(values),
            values=tuple(values),
            state=state,
            note=note,
        )


@dataclass(frozen=True)
class UpdateEvent:
    """An ordered compression/dictionary/page lifecycle event."""

    seq: int
    kind: str
    timestamp: Optional[str] = None
    page_id: Optional[str] = None
    dictionary_id: Optional[str] = None
    dictionary_version: Optional[str] = None
    previous_version: Optional[str] = None
    block_id: Optional[str] = None
    chunk_id: Optional[str] = None
    offset: Optional[int] = None
    offsets: Tuple[int, ...] = ()
    overwrite: bool = False
    note: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "offsets", tuple(int(x) for x in self.offsets))


def dictionary_replaced_event(
    seq: int,
    version: str,
    previous_version: Optional[str] = None,
    dictionary_id: str = "shared-dictionary",
    overwrite: bool = True,
    timestamp: Optional[str] = None,
    note: str = "",
) -> UpdateEvent:
    return UpdateEvent(
        seq=seq,
        kind=EventKind.DICTIONARY_REPLACED.value,
        timestamp=timestamp,
        dictionary_id=dictionary_id,
        dictionary_version=version,
        previous_version=previous_version,
        overwrite=overwrite,
        note=note,
    )


def partial_compression_event(
    seq: int,
    page_id: str,
    block_id: str,
    chunk_id: str,
    offsets: Sequence[int],
    timestamp: Optional[str] = None,
    note: str = "",
) -> UpdateEvent:
    return UpdateEvent(
        seq=seq,
        kind=EventKind.PARTIAL_COMPRESSION.value,
        timestamp=timestamp,
        page_id=page_id,
        block_id=block_id,
        chunk_id=chunk_id,
        offsets=tuple(offsets),
        note=note,
    )


def page_rebuilt_event(
    seq: int,
    page_id: str,
    block_id: str,
    dictionary_version: str,
    timestamp: Optional[str] = None,
    note: str = "",
) -> UpdateEvent:
    return UpdateEvent(
        seq=seq,
        kind=EventKind.PAGE_REBUILT.value,
        timestamp=timestamp,
        page_id=page_id,
        block_id=block_id,
        dictionary_version=dictionary_version,
        note=note,
    )


@dataclass(frozen=True)
class RandomReadRequest:
    """A random tuple read with the dictionary version selected by the reader."""

    request_id: str
    page_id: str
    tuple_offset: int
    dictionary_version: str
    digest: Optional[str] = None
    note: str = ""


@dataclass
class CompressionCase:
    """Complete offline input bundle for one validation scenario."""

    name: str = "page-compression-incident"
    dictionaries: Sequence[DictionaryVersion] = field(default_factory=list)
    pages: Sequence[Page] = field(default_factory=list)
    blocks: Sequence[CompressedBlock] = field(default_factory=list)
    directory: Mapping[str, Sequence[TupleDirectoryEntry]] = field(
        default_factory=dict
    )
    events: Sequence[UpdateEvent] = field(default_factory=list)
    reads: Sequence[RandomReadRequest] = field(default_factory=list)
    active_dictionary: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.dictionaries = tuple(self.dictionaries)
        self.pages = tuple(self.pages)
        self.blocks = tuple(self.blocks)
        self.events = tuple(self.events)
        self.reads = tuple(self.reads)
        self.directory = {
            page_id: tuple(entries) for page_id, entries in self.directory.items()
        }
        self.active_dictionary = dict(self.active_dictionary)


@dataclass
class DecompressibleRange:
    """A contiguous tuple-offset range exposed by a compressed chunk."""

    page_id: str
    start_offset: int
    end_offset: int
    offsets: Tuple[int, ...]
    block_id: str
    chunk_id: Optional[str]
    dictionary_version: str
    complete_chunk: bool
    verified: bool
    decodable: bool
    reason: str

    @property
    def span(self) -> int:
        return self.end_offset - self.start_offset + 1


@dataclass
class VisibleTuple:
    """A tuple decoded with the page-pinned dictionary and matching summary."""

    page_id: str
    offset: int
    values: Tuple[str, ...]
    digest: str
    dictionary_version: str
    block_id: str
    chunk_id: Optional[str]
    range_start: int
    range_end: int
    best_effort_partial: bool = False


@dataclass
class WrongTuple:
    """A tuple produced by a non-pinned/wrong dictionary or corrupted data."""

    page_id: str
    offset: int
    used_dictionary_version: str
    pinned_dictionary_version: str
    expected_digest: Optional[str]
    actual_digest: Optional[str]
    decoded_values: Optional[Tuple[str, ...]]
    correct_values: Optional[Tuple[str, ...]]
    token_ids: Tuple[int, ...]
    reason: str
    request_id: Optional[str] = None

    def key(self) -> Tuple[str, int, str]:
        return self.page_id, self.offset, self.used_dictionary_version


@dataclass
class CorruptPage:
    """A page that is corrupt, partially compressed, or dictionary-stale."""

    page_id: str
    status: str
    severity: str
    reasons: List[str]
    corrupt_offsets: List[int] = field(default_factory=list)
    missing_offsets: List[int] = field(default_factory=list)
    wrong_tuple_offsets: List[int] = field(default_factory=list)
    dictionary_version: str = ""
    active_dictionary_version: Optional[str] = None
    block_id: Optional[str] = None
    recovery_action_ids: List[int] = field(default_factory=list)


@dataclass
class RecoveryAction:
    """One ordered recovery step."""

    order: int
    action_type: str
    target: str
    phase: str
    rationale: str
    params: Dict[str, Any] = field(default_factory=dict)
    depends_on: List[int] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order": self.order,
            "action_type": self.action_type,
            "phase": self.phase,
            "target": self.target,
            "params": self.params,
            "depends_on": list(self.depends_on),
            "rationale": self.rationale,
        }


@dataclass
class RandomReadResult:
    """Result of one random tuple-offset read."""

    request_id: Optional[str]
    page_id: str
    tuple_offset: int
    ok: bool
    status: str
    used_dictionary_version: str
    pinned_dictionary_version: str
    actual_digest: Optional[str]
    expected_digest: Optional[str]
    values: Optional[Tuple[str, ...]] = None
    range_info: Optional[DecompressibleRange] = None
    wrong_tuple: Optional[WrongTuple] = None
    errors: List[str] = field(default_factory=list)


@dataclass
class PageAnalysis:
    page_id: str
    status: str
    pinned_dictionary_version: str
    active_dictionary_version: Optional[str]
    block_id: Optional[str]
    dictionary_id: str = "shared-dictionary"
    ranges: List[DecompressibleRange] = field(default_factory=list)
    visible_tuples: List[VisibleTuple] = field(default_factory=list)
    wrong_tuples: List[WrongTuple] = field(default_factory=list)
    random_read_results: List[RandomReadResult] = field(default_factory=list)
    corrupt_offsets: List[int] = field(default_factory=list)
    missing_offsets: List[int] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    rebuild_events: List[UpdateEvent] = field(default_factory=list)


@dataclass
class ValidationReport:
    case_name: str
    page_analyses: List[PageAnalysis] = field(default_factory=list)
    corrupt_pages: List[CorruptPage] = field(default_factory=list)
    wrong_tuples: List[WrongTuple] = field(default_factory=list)
    random_read_results: List[RandomReadResult] = field(default_factory=list)
    recovery_order: List[RecoveryAction] = field(default_factory=list)
    summary: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case_name": self.case_name,
            "summary": dict(self.summary),
            "corrupt_pages": [
                {
                    "page_id": page.page_id,
                    "status": page.status,
                    "severity": page.severity,
                    "reasons": list(page.reasons),
                    "corrupt_offsets": list(page.corrupt_offsets),
                    "missing_offsets": list(page.missing_offsets),
                    "wrong_tuple_offsets": list(page.wrong_tuple_offsets),
                    "dictionary_version": page.dictionary_version,
                    "active_dictionary_version": page.active_dictionary_version,
                    "block_id": page.block_id,
                    "recovery_action_ids": list(page.recovery_action_ids),
                }
                for page in self.corrupt_pages
            ],
            "wrong_tuples": [
                {
                    "page_id": item.page_id,
                    "offset": item.offset,
                    "request_id": item.request_id,
                    "used_dictionary_version": item.used_dictionary_version,
                    "pinned_dictionary_version": item.pinned_dictionary_version,
                    "expected_digest": item.expected_digest,
                    "actual_digest": item.actual_digest,
                    "decoded_values": list(item.decoded_values or ()),
                    "correct_values": list(item.correct_values or ()),
                    "token_ids": list(item.token_ids),
                    "reason": item.reason,
                }
                for item in self.wrong_tuples
            ],
            "recovery_order": [action.to_dict() for action in self.recovery_order],
            "pages": [
                {
                    "page_id": analysis.page_id,
                    "status": analysis.status,
                    "pinned_dictionary_version": analysis.pinned_dictionary_version,
                    "active_dictionary_version": analysis.active_dictionary_version,
                    "block_id": analysis.block_id,
                    "ranges": [
                        {
                            "start_offset": item.start_offset,
                            "end_offset": item.end_offset,
                            "offsets": list(item.offsets),
                            "block_id": item.block_id,
                            "chunk_id": item.chunk_id,
                            "dictionary_version": item.dictionary_version,
                            "complete_chunk": item.complete_chunk,
                            "verified": item.verified,
                            "decodable": item.decodable,
                            "reason": item.reason,
                        }
                        for item in analysis.ranges
                    ],
                    "visible_tuples": [
                        {
                            "offset": item.offset,
                            "values": list(item.values),
                            "digest": item.digest,
                            "dictionary_version": item.dictionary_version,
                            "best_effort_partial": item.best_effort_partial,
                        }
                        for item in analysis.visible_tuples
                    ],
                    "errors": list(analysis.errors),
                    "warnings": list(analysis.warnings),
                }
                for analysis in self.page_analyses
            ],
        }


@dataclass
class RecoveryExecution:
    """Result of applying the planned offline recovery simulation."""

    order: List[RecoveryAction]
    report_before: ValidationReport
    report_after: ValidationReport
    repaired_pages: List[str] = field(default_factory=list)
    rewritten_blocks: List[str] = field(default_factory=list)
    restored_dictionaries: List[str] = field(default_factory=list)
    verified_reads: List[RandomReadResult] = field(default_factory=list)
    blocked_pages: List[str] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return (
            not self.report_after.corrupt_pages
            and not self.report_after.wrong_tuples
            and not self.blocked_pages
        )
