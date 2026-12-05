"""Deterministic dictionary codec used by the offline validator.

The codec is a small, auditable model of database page compression.  It is not
compatible with PostgreSQL's real pglz/lz4 dictionary format and it never reads
or writes database files.  Token ids are one-based indices into a versioned
dictionary's term list; the same id may therefore mean different strings after
a dictionary replacement.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from .model import (
    CODEC_FORMAT,
    CodecError,
    CompressedBlock,
    CompressedChunk,
    DictionaryVersion,
    EncodedTuple,
    Segment,
    canonical_json,
    digest_text,
    digest_values,
)


@dataclass(frozen=True)
class DecodedTuple:
    offset: int
    values: Tuple[str, ...]
    digest: str
    compressed_digest: str
    token_ids: Tuple[int, ...]


def encode_value(value: str, dictionary: DictionaryVersion) -> Tuple[Segment, ...]:
    """Encode one field by longest-prefix dictionary matching.

    Unmatched substrings are retained as literal segments, so decoding with the
    correct dictionary is lossless.
    """

    if not isinstance(value, str):
        raise CodecError("tuple field must be a string")

    segments: List[Segment] = []
    position = 0
    literal_start = 0
    length = len(value)

    while position < length:
        best_length = 0
        best_token_id: Optional[int] = None
        for token_id, term in enumerate(dictionary.terms, start=1):
            term_length = len(term)
            if term_length == 0 or term_length <= best_length:
                continue
            if value.startswith(term, position):
                best_length = term_length
                best_token_id = token_id

        if best_token_id is None:
            position += 1
            continue

        if literal_start < position:
            segments.append(Segment.literal(value[literal_start:position]))
        segments.append(Segment.token(best_token_id))
        position += best_length
        literal_start = position

    if literal_start < length or not segments:
        segments.append(Segment.literal(value[literal_start:length]))

    return tuple(segments)


def decode_segments(
    segments: Sequence[Segment], dictionary: DictionaryVersion
) -> str:
    parts: List[str] = []
    for segment in segments:
        if segment.kind == "token":
            if segment.token_id is None:
                raise CodecError("token segment has no token id")
            parts.append(dictionary.token_text(segment.token_id))
        elif segment.kind == "literal":
            if segment.text is None:
                raise CodecError("literal segment has no text")
            parts.append(segment.text)
        else:
            raise CodecError("unknown segment kind: %r" % segment.kind)
    return "".join(parts)


def encode_tuple(
    offset: int,
    values: Sequence[str],
    dictionary: DictionaryVersion,
) -> EncodedTuple:
    """Encode one logical tuple at a page line-pointer offset."""

    fields = tuple(
        tuple(encode_value(str(value), dictionary)) for value in values
    )
    wire = canonical_json(
        [[segment.to_dict() for segment in field] for field in fields]
    )
    return EncodedTuple(
        offset=int(offset),
        fields=fields,
        dictionary_version=dictionary.version,
        plaintext_digest=digest_values(values),
        compressed_digest=digest_text(wire),
        wire=wire,
    )


def decode_tuple(
    record: EncodedTuple,
    dictionary: DictionaryVersion,
    enforce_version: bool = False,
) -> DecodedTuple:
    """Decode an encoded tuple.

    By default the supplied dictionary is used even if its version differs
    from the record's pinned version.  That is intentional: the validator needs
    to reproduce the wrong tuples produced by a stale shared-dictionary read.
    """

    if enforce_version and record.dictionary_version != dictionary.version:
        raise CodecError(
            "dictionary version mismatch: record=%s requested=%s"
            % (record.dictionary_version, dictionary.version)
        )

    values = tuple(decode_segments(field, dictionary) for field in record.fields)
    return DecodedTuple(
        offset=record.offset,
        values=values,
        digest=digest_values(values),
        compressed_digest=record.compressed_digest,
        token_ids=record.token_ids,
    )


def record_wire_size(record: EncodedTuple) -> int:
    return len(record.wire.encode("utf-8")) + 48


def chunk_size(records: Sequence[EncodedTuple], chunk_id: str) -> int:
    return len(chunk_id.encode("utf-8")) + sum(
        record_wire_size(record) for record in records
    ) + 32


def make_chunk(
    chunk_id: str,
    records: Sequence[EncodedTuple],
    offsets: Optional[Sequence[int]] = None,
    write_complete: bool = True,
    bytes_written: Optional[int] = None,
    bytes_expected: Optional[int] = None,
) -> CompressedChunk:
    record_tuple = tuple(records)
    expected_offsets = tuple(
        offset for offset in (offsets if offsets is not None else
                              sorted(record.offset for record in record_tuple))
    )
    expected_size = bytes_expected
    if expected_size is None:
        expected_size = chunk_size(record_tuple, chunk_id)
    written_size = bytes_written
    if written_size is None:
        written_size = expected_size if write_complete else 0
    checksum = digest_text(
        canonical_json(
            {
                "chunk_id": chunk_id,
                "offsets": list(expected_offsets),
                "records": [record.compressed_digest for record in record_tuple],
            }
        )
    )
    return CompressedChunk(
        chunk_id=chunk_id,
        offsets=expected_offsets,
        records=record_tuple,
        write_complete=write_complete,
        bytes_written=int(written_size),
        bytes_expected=int(expected_size),
        checksum=checksum,
    )


def make_block(
    block_id: str,
    page_id: str,
    dictionary: DictionaryVersion,
    chunks: Sequence[CompressedChunk],
) -> CompressedBlock:
    chunk_tuple = tuple(chunks)
    digest = digest_text(
        canonical_json(
            {
                "format": CODEC_FORMAT,
                "block_id": block_id,
                "page_id": page_id,
                "dictionary_id": dictionary.dictionary_id,
                "dictionary_version": dictionary.version,
                "chunks": [
                    {
                        "chunk_id": chunk.chunk_id,
                        "checksum": chunk.checksum,
                        "complete": chunk.complete,
                    }
                    for chunk in chunk_tuple
                ],
            }
        )
    )
    return CompressedBlock(
        block_id=block_id,
        page_id=page_id,
        dictionary_version=dictionary.version,
        chunks=chunk_tuple,
        dictionary_id=dictionary.dictionary_id,
        format_version=CODEC_FORMAT,
        digest=digest,
    )


def compress_value_map(
    block_id: str,
    page_id: str,
    dictionary: DictionaryVersion,
    tuples: Sequence[Tuple[int, Sequence[str]]],
    chunk_size_tuples: Optional[int] = None,
) -> CompressedBlock:
    """Build a complete block from ``(offset, values)`` pairs."""

    encoded = [encode_tuple(offset, values, dictionary) for offset, values in tuples]
    if not chunk_size_tuples or chunk_size_tuples <= 0:
        chunks = [make_chunk("%s-chunk-1" % block_id, encoded)]
    else:
        chunks = []
        for index, start in enumerate(range(0, len(encoded), chunk_size_tuples), start=1):
            part = encoded[start:start + chunk_size_tuples]
            chunks.append(make_chunk("%s-chunk-%d" % (block_id, index), part))
    return make_block(block_id, page_id, dictionary, chunks)
