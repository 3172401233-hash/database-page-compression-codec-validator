"""Deterministic offline incident scenarios used by demos and tests."""

from __future__ import annotations

from typing import List

from .codec import (
    compress_value_map,
    encode_tuple,
    make_block,
    make_chunk,
    record_wire_size,
)
from .model import (
    CompressionCase,
    DictionaryVersion,
    EventKind,
    Page,
    PageKind,
    RandomReadRequest,
    TupleDirectoryEntry,
    UpdateEvent,
    dictionary_replaced_event,
    digest_values,
    page_rebuilt_event,
    partial_compression_event,
)


DICTIONARY_ID = "shared-dict"
DICT_V1 = DictionaryVersion(
    version="dict-v1",
    dictionary_id=DICTIONARY_ID,
    seq=1,
    terms=(
        "order",
        "alice",
        "active",
        "billing",
        "USD",
        "100",
    ),
)
DICT_V2 = DictionaryVersion(
    version="dict-v2",
    dictionary_id=DICTIONARY_ID,
    seq=10,
    status="available",
    terms=(
        "order",
        "bob",
        "inactive",
        "billing",
        "EUR",
        "200",
    ),
)


def _directory(values_by_offset) -> List[TupleDirectoryEntry]:
    return [
        TupleDirectoryEntry.from_values(offset, values)
        for offset, values in values_by_offset
    ]


def build_incident_case() -> CompressionCase:
    """Build the canonical shared-dictionary overwrite incident.

    Timeline:

    1. Table and index pages are compressed with ``dict-v1``.
    2. One old page has an interrupted partial chunk.
    3. A compression update replaces the shared dictionary with ``dict-v2``;
       token ids 2, 3, 5 and 6 now refer to different terms.
    4. A new partial ``dict-v2`` block is also interrupted.
    5. One affected table page is rebuilt with ``dict-v2`` and verifies.
    """

    orders_values = [
        (1, ("order", "alice", "active", "billing", "USD", "100")),
        (2, ("order", "alice", "active")),
        (3, ("order-42", "plain-note")),
    ]
    orders_block = compress_value_map(
        "block-orders-v1", "table-orders", DICT_V1, orders_values
    )
    table_orders = Page(
        page_id="table-orders",
        dictionary_version=DICT_V1.version,
        page_kind=PageKind.TABLE,
        dictionary_id=DICTIONARY_ID,
        block_id=orders_block.block_id,
        tuple_offsets=[offset for offset, _ in orders_values],
        note="旧表页仍钉扎 dict-v1，字典被覆盖后未重建",
    )

    index_values = [
        (10, ("alice", "active")),
        (11, ("alice", "active-index")),
    ]
    index_block = compress_value_map(
        "block-index-users-v1", "index-users", DICT_V1, index_values
    )
    index_users = Page(
        page_id="index-users",
        dictionary_version=DICT_V1.version,
        page_kind=PageKind.INDEX,
        dictionary_id=DICTIONARY_ID,
        block_id=index_block.block_id,
        tuple_offsets=[offset for offset, _ in index_values],
        note="用户索引页同样引用旧字典版本",
    )

    stale_partial_values = [
        (1, ("order", "alice")),
        (2, ("active", "billing")),
        (3, ("USD", "100")),
        (4, ("alice", "active")),
    ]
    stale_encoded = [
        encode_tuple(offset, values, DICT_V1)
        for offset, values in stale_partial_values
    ]
    stale_chunk_ok = make_chunk(
        "chunk-stale-partial-a", stale_encoded[0:2], offsets=[1, 2]
    )
    stale_chunk_gap = make_chunk(
        "chunk-stale-partial-b",
        stale_encoded[2:3],
        offsets=[3, 4],
        write_complete=False,
        bytes_written=record_wire_size(stale_encoded[2]) + 8,
        bytes_expected=sum(
            record_wire_size(record) for record in stale_encoded[2:4]
        )
        + 64,
    )
    stale_partial_block = make_block(
        "block-partial-stale-v1",
        "table-partial-stale",
        DICT_V1,
        [stale_chunk_ok, stale_chunk_gap],
    )
    table_partial_stale = Page(
        page_id="table-partial-stale",
        dictionary_version=DICT_V1.version,
        page_kind=PageKind.TABLE,
        dictionary_id=DICTIONARY_ID,
        block_id=stale_partial_block.block_id,
        tuple_offsets=[1, 2, 3, 4],
        note="旧字典页且第二个压缩 chunk 只写入一条记录",
    )

    current_partial_values = [
        (1, ("order", "bob")),
        (2, ("inactive", "billing")),
        (3, ("EUR", "200")),
        (4, ("bob", "inactive")),
    ]
    current_encoded = [
        encode_tuple(offset, values, DICT_V2)
        for offset, values in current_partial_values
    ]
    current_chunk_ok = make_chunk(
        "chunk-current-partial-a", current_encoded[0:2], offsets=[1, 2]
    )
    current_chunk_gap = make_chunk(
        "chunk-current-partial-b",
        current_encoded[2:3],
        offsets=[3, 4],
        write_complete=False,
        bytes_written=record_wire_size(current_encoded[2]) + 8,
        bytes_expected=sum(
            record_wire_size(record) for record in current_encoded[2:4]
        )
        + 64,
    )
    current_partial_block = make_block(
        "block-partial-current-v2",
        "table-partial-only",
        DICT_V2,
        [current_chunk_ok, current_chunk_gap],
    )
    table_partial_only = Page(
        page_id="table-partial-only",
        dictionary_version=DICT_V2.version,
        page_kind=PageKind.TABLE,
        dictionary_id=DICTIONARY_ID,
        block_id=current_partial_block.block_id,
        tuple_offsets=[1, 2, 3, 4],
        note="新字典页，但压缩写入在 offset 4 前中断",
    )

    rebuilt_values = [
        (1, ("order", "bob", "inactive", "billing", "EUR", "200")),
        (2, ("order", "bob")),
    ]
    rebuilt_block = compress_value_map(
        "block-rebuilt-orders-v2",
        "table-rebuilt",
        DICT_V2,
        rebuilt_values,
    )
    table_rebuilt = Page(
        page_id="table-rebuilt",
        dictionary_version=DICT_V2.version,
        page_kind=PageKind.TABLE,
        dictionary_id=DICTIONARY_ID,
        block_id=rebuilt_block.block_id,
        tuple_offsets=[1, 2],
        state="rebuilt",
        rebuild_seq=20,
        note="字典替换后已用 dict-v2 重建并验证",
    )

    events = [
        UpdateEvent(
            seq=1,
            kind=EventKind.DICTIONARY_PUBLISHED.value,
            dictionary_id=DICTIONARY_ID,
            dictionary_version=DICT_V1.version,
            overwrite=True,
            note="共享字典 dict-v1 发布",
        ),
        UpdateEvent(
            seq=2,
            kind=EventKind.BLOCK_WRITTEN.value,
            page_id="table-orders",
            block_id=orders_block.block_id,
            note="旧订单表压缩块写入",
        ),
        UpdateEvent(
            seq=3,
            kind=EventKind.BLOCK_WRITTEN.value,
            page_id="index-users",
            block_id=index_block.block_id,
            note="用户索引压缩块写入",
        ),
        partial_compression_event(
            seq=5,
            page_id="table-partial-stale",
            block_id=stale_partial_block.block_id,
            chunk_id=stale_chunk_gap.chunk_id,
            offsets=[3, 4],
            note="旧页压缩写入中断，offset 4 记录缺失",
        ),
        dictionary_replaced_event(
            seq=10,
            version=DICT_V2.version,
            previous_version=DICT_V1.version,
            dictionary_id=DICTIONARY_ID,
            overwrite=True,
            note="压缩更新覆盖共享字典页；活动指针切到 dict-v2",
        ),
        UpdateEvent(
            seq=11,
            kind=EventKind.BLOCK_WRITTEN.value,
            page_id="table-partial-only",
            block_id=current_partial_block.block_id,
            note="新字典页开始压缩写入",
        ),
        partial_compression_event(
            seq=12,
            page_id="table-partial-only",
            block_id=current_partial_block.block_id,
            chunk_id=current_chunk_gap.chunk_id,
            offsets=[3, 4],
            note="新字典块同样在 offset 4 前中断",
        ),
        UpdateEvent(
            seq=19,
            kind=EventKind.BLOCK_WRITTEN.value,
            page_id="table-rebuilt",
            block_id=rebuilt_block.block_id,
            note="重建后的完整 dict-v2 块写入",
        ),
        page_rebuilt_event(
            seq=20,
            page_id="table-rebuilt",
            block_id=rebuilt_block.block_id,
            dictionary_version=DICT_V2.version,
            note="页重建完成，页头切换到 dict-v2",
        ),
    ]

    reads = [
        RandomReadRequest(
            request_id="read-orders-1-pinned-v1",
            page_id="table-orders",
            tuple_offset=1,
            dictionary_version=DICT_V1.version,
            digest=digest_values(orders_values[0][1]),
            note="正确随机读：使用页钉扎的 v1",
        ),
        RandomReadRequest(
            request_id="read-orders-1-current-v2",
            page_id="table-orders",
            tuple_offset=1,
            dictionary_version=DICT_V2.version,
            digest=digest_values(orders_values[0][1]),
            note="故障随机读：错误使用被覆盖后的活动 v2",
        ),
        RandomReadRequest(
            request_id="read-orders-3-literal",
            page_id="table-orders",
            tuple_offset=3,
            dictionary_version=DICT_V1.version,
            digest=digest_values(orders_values[2][1]),
            note="含未变化 token/字面量的 tuple",
        ),
        RandomReadRequest(
            request_id="read-index-10-current-v2",
            page_id="index-users",
            tuple_offset=10,
            dictionary_version=DICT_V2.version,
            digest=digest_values(index_values[0][1]),
            note="索引随机读命中字典版本错配",
        ),
        RandomReadRequest(
            request_id="read-stale-partial-3-v1",
            page_id="table-partial-stale",
            tuple_offset=3,
            dictionary_version=DICT_V1.version,
            digest=digest_values(stale_partial_values[2][1]),
            note="部分块中已完整写入的 prefix offset",
        ),
        RandomReadRequest(
            request_id="read-stale-partial-4-missing",
            page_id="table-partial-stale",
            tuple_offset=4,
            dictionary_version=DICT_V1.version,
            digest=digest_values(stale_partial_values[3][1]),
            note="部分块缺失 offset",
        ),
        RandomReadRequest(
            request_id="read-current-partial-3-v2",
            page_id="table-partial-only",
            tuple_offset=3,
            dictionary_version=DICT_V2.version,
            digest=digest_values(current_partial_values[2][1]),
            note="新部分块中可用 offset",
        ),
        RandomReadRequest(
            request_id="read-current-partial-4-missing",
            page_id="table-partial-only",
            tuple_offset=4,
            dictionary_version=DICT_V2.version,
            digest=digest_values(current_partial_values[3][1]),
            note="新部分块缺失 offset",
        ),
        RandomReadRequest(
            request_id="read-rebuilt-1-v2",
            page_id="table-rebuilt",
            tuple_offset=1,
            dictionary_version=DICT_V2.version,
            digest=digest_values(rebuilt_values[0][1]),
            note="重建页随机读成功",
        ),
    ]

    directory = {
        "table-orders": _directory(orders_values),
        "index-users": _directory(index_values),
        "table-partial-stale": _directory(stale_partial_values),
        "table-partial-only": _directory(current_partial_values),
        "table-rebuilt": _directory(rebuilt_values),
    }

    return CompressionCase(
        name="shared-dictionary-overwrite-incident",
        dictionaries=[DICT_V1, DICT_V2],
        pages=[
            table_orders,
            index_users,
            table_partial_stale,
            table_partial_only,
            table_rebuilt,
        ],
        blocks=[
            orders_block,
            index_block,
            stale_partial_block,
            current_partial_block,
            rebuilt_block,
        ],
        directory=directory,
        events=events,
        reads=reads,
        active_dictionary={DICTIONARY_ID: DICT_V1.version},
    )


def build_simple_version_case() -> CompressionCase:
    """A minimal two-version case for focused dictionary-version tests."""

    old_dictionary = DictionaryVersion(
        version="v-old",
        dictionary_id="dict",
        terms=("alpha", "beta"),
    )
    new_dictionary = DictionaryVersion(
        version="v-new",
        dictionary_id="dict",
        terms=("gamma", "delta"),
    )
    values = [(1, ("alpha", "beta"))]
    block = compress_value_map("block-simple", "page-simple", old_dictionary, values)
    page = Page(
        page_id="page-simple",
        dictionary_version="v-old",
        dictionary_id="dict",
        block_id=block.block_id,
        tuple_offsets=[1],
    )
    return CompressionCase(
        name="simple-dictionary-version",
        dictionaries=[old_dictionary, new_dictionary],
        pages=[page],
        blocks=[block],
        directory={"page-simple": _directory(values)},
        events=[
            dictionary_replaced_event(
                seq=1,
                version="v-new",
                previous_version="v-old",
                dictionary_id="dict",
            )
        ],
        active_dictionary={"dict": "v-old"},
    )
