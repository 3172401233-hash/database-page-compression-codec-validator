"""Offline validator for compressed database pages and dictionary versions."""

from __future__ import annotations

from .analyzer import PageCompressionValidator, evaluate_case, random_read
from .catalog import DictionaryCatalog
from .codec import (
    DecodedTuple,
    decode_tuple,
    encode_tuple,
    compress_value_map,
    make_block,
    make_chunk,
)
from .model import (
    CompressionCase,
    CompressedBlock,
    CompressedChunk,
    CorruptPage,
    DecompressibleRange,
    DictionaryVersion,
    EncodedTuple,
    Page,
    PageAnalysis,
    PageKind,
    PageStatus,
    RandomReadRequest,
    RandomReadResult,
    RecoveryAction,
    RecoveryExecution,
    Segment,
    TupleDirectoryEntry,
    TupleState,
    UpdateEvent,
    ValidationReport,
    VisibleTuple,
    WrongTuple,
    digest_values,
    dictionary_replaced_event,
    page_rebuilt_event,
    partial_compression_event,
)
from .planner import RecoveryPlanner, plan_recovery
from .recovery import recover_case
from .scenarios import (
    DICT_V1,
    DICT_V2,
    build_incident_case,
    build_simple_version_case,
)

__version__ = "1.0.0"

__all__ = [
    "PageCompressionValidator",
    "DictionaryCatalog",
    "evaluate_case",
    "random_read",
    "recover_case",
    "plan_recovery",
    "RecoveryPlanner",
    "build_incident_case",
    "build_simple_version_case",
    "DICT_V1",
    "DICT_V2",
    "CompressionCase",
    "CompressedBlock",
    "CompressedChunk",
    "CorruptPage",
    "DecompressibleRange",
    "DictionaryVersion",
    "EncodedTuple",
    "Page",
    "PageAnalysis",
    "PageKind",
    "PageStatus",
    "RandomReadRequest",
    "RandomReadResult",
    "RecoveryAction",
    "RecoveryExecution",
    "Segment",
    "TupleDirectoryEntry",
    "TupleState",
    "UpdateEvent",
    "ValidationReport",
    "VisibleTuple",
    "WrongTuple",
    "DecodedTuple",
    "decode_tuple",
    "encode_tuple",
    "compress_value_map",
    "make_block",
    "make_chunk",
    "digest_values",
    "dictionary_replaced_event",
    "page_rebuilt_event",
    "partial_compression_event",
    "__version__",
]
