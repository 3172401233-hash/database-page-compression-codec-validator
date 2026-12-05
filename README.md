# database-page-compression-codec-validator

数据库表/索引页字典压缩与版本错配的**离线验证器**。它用可执行的确定性
编解码模型复现“共享字典被压缩更新覆盖、旧页仍引用旧字典版本、随机读取
解压出错误 tuple”的故障，并计算每页可解压范围、可见 tuple、损坏页、
错误 tuple 和有序恢复计划。

> 本项目是纯 Python 标准库实现的元数据/编解码模拟器，**不连接数据库，
> 不读取真实数据库文件**，也不依赖 `psycopg2`、`lz4`、`zstandard` 等驱动或
> 压缩库。所有输入都是普通 Python dataclass、序列和摘要字符串。目标运行
> 版本为 **Python 3.8.2+**；代码使用 `from __future__ import annotations`
> 与 `typing` 兼容写法，未使用 Python 3.9+ 专属语法。

## 快速开始

```bash
# 在仓库根目录运行全部 unittest（默认发现 tests/ 下的 test_*.py）
python -m unittest

# 等价的显式发现方式
python -m unittest discover -s tests -v

# 运行内置共享字典覆盖事故场景，打印页范围、错误 tuple 和恢复顺序
python demo.py

# 或使用包入口
python -m page_codec_validator
python -m page_codec_validator --json
python -m page_codec_validator --recover
```

内置场景包含 5 个页、2 个字典版本、9 次随机读和 9 个更新事件。初始分析
结果为：4 个问题页、7 个去重后的错误 tuple、2 个缺失 offset、19 个恢复
动作；执行离线恢复模拟后，4 个问题页全部重建，15 个 live tuple 的随机读
摘要全部验证通过。

## 故障模型

真实系统中，页压缩通常把重复字符串替换为字典 token。随机读取某个 tuple
时，读取路径必须使用**该页页头/压缩块钉扎的字典版本**。若压缩更新覆盖
共享字典并把活动指针切到新版本，而旧页没有重建，同一 token id 在新版本
中可能指向不同字符串；解码器仍可“成功”解压，但得到的是错误 tuple。

本仓库把该过程建模为：

1. `DictionaryVersion(version, terms)`：不可变字典版本，token id 从 1 开始，
   `terms[token_id - 1]` 是该 id 的文本；字典摘要由规范化 JSON 计算。
2. `Page`：表或索引页描述，保存页钉扎的 `dictionary_version`、字典 ID、
   当前块 ID 和页内 tuple offset 目录。
3. `CompressedBlock` / `CompressedChunk` / `EncodedTuple`：压缩块由 chunk
   组成；每个 tuple 按页内 offset 定位，编码为 token/literal segment。
4. `TupleDirectoryEntry`：tuple offset、权威摘要和可选的明文值；`state`
   支持 `live/deleted/updated/vacuumed`。
5. `RandomReadRequest` / `RandomReadResult`：一次带 `tuple_offset`、调用方
   选择的 `dictionary_version` 和期望摘要的随机读。
6. `UpdateEvent`：字典发布/替换、块写入、部分压缩、页重建等有序事件。
7. `CompressionCase`：上述输入组成的完整离线场景。

编解码是无损且可审计的：编码器在字段中做最长前缀字典匹配，未命中部分
保留为 literal；用正确字典解码可还原原值，用替换后的字典解码会复现
token 复用导致的错误值，并由 tuple 摘要捕获。

## 判定规则

`evaluate_case(case)` 按事件序号重建时间线：

- 字典替换事件更新 `DictionaryCatalog` 的活动版本，并把旧版本标记为
  `superseded/overwritten`（离线目录仍可保留取证版本）。
- `PAGE_REBUILT` 事件把有效页/块切换到新块和新字典版本；已重建页不会
  再被误报为旧字典页。
- 每个 chunk 根据 `write_complete`、`bytes_written/bytes_expected`、
  checksum 和记录是否存在计算结构范围；连续可用 offset 被合并为
  `DecompressibleRange`。
- 只有使用页钉扎字典解码、且解码摘要与目录/请求摘要一致的 tuple 才进入
  `VisibleTuple`。
- 分析器还会模拟旧随机读路径使用活动字典审计所有可见 tuple；版本不同且
  摘要不一致时生成 `WrongTuple`，包含实际错误值、正确值、token ids、
  期望/实际摘要和原因。
- 显式 `RandomReadRequest` 使用调用方传入的字典版本；传入旧版本是正确
  随机访问，传入被覆盖后的新版本会得到结构化失败和 `WrongTuple`。

页状态优先级为：

- `corrupt`：钉扎字典缺失、块结构错误、解码失败或摘要不匹配。
- `partial`：chunk 未完整写入或存在缺失 tuple offset；已完整编码的前缀
  仍作为 `best_effort_partial` 可见范围输出。
- `dictionary_stale`：页仍引用旧字典，活动版本已替换且审计发现错误 tuple。
- `rebuilt`：存在页重建事件且当前块/字典验证正常。
- `healthy`：无上述问题。

`ValidationReport` 输出：

- `page_analyses[].ranges`：每个页可解压/可尽力读取的 offset 范围及验证状态。
- `page_analyses[].visible_tuples`：正确字典下可见且摘要匹配的 tuple。
- `corrupt_pages`：损坏、部分压缩或字典过期页，含原因、损坏/缺失/错误
  offset 和关联恢复动作。
- `wrong_tuples`：去重后的错误 tuple。
- `random_read_results`：所有显式随机读的成功/失败细节。
- `recovery_order`：带阶段、目标、参数和依赖的恢复动作序列。
- `summary`：页数、各类问题数、可见 tuple、错误 tuple 和随机读失败数。

## 恢复顺序

`RecoveryPlanner.plan(report)` 生成确定性顺序：

1. `preserve_dictionary`：冻结并备份所有被问题页引用的字典版本。
2. `restore_dictionary_version`：恢复旧页钉扎的字典版本。
3. `verify_dictionary_digest`：校验字典摘要和 token 映射。
4. `pin_page_dictionary_version`：随机读强制按页头版本解析字典。
5. `quarantine_stale_random_reads`：隔离摘要不匹配和部分写入 offset。
6. `rewrite_partial_compressed_block` 或 `rebuild_page`：
   - 仅部分写入且字典版本仍正确的块补齐/重写；
   - 字典过期、摘要损坏或部分块叠加版本错配的页，用权威 tuple 或正确
     旧字典解码结果重建为完整块，并切换到目标字典版本。
7. `verify_random_access`：对每个受影响页的全部相关 offset 做随机读和
   摘要比对。
8. `publish_rebuilt_page`：验证通过后才切换页头/块指针；失败则保持隔离。

`recover_case(case, report)` 在 `copy.deepcopy(case)` 上执行该模拟：构造
新的完整压缩块、追加页重建事件、重新评估场景，并对目录中的 live tuple
逐个执行最终钉扎随机读。它不会修改输入场景；若目标字典或权威 tuple 来源
缺失，页面进入 `blocked_pages` 而不是伪造恢复结果。

## 编程用法

```python
from page_codec_validator import (
    build_incident_case,
    evaluate_case,
    recover_case,
    random_read,
    Page,
    DictionaryVersion,
    CompressedBlock,
)

case = build_incident_case()
report = evaluate_case(case)

for page in report.corrupt_pages:
    print(page.page_id, page.status, page.reasons)

for wrong in report.wrong_tuples:
    print(wrong.page_id, wrong.offset, wrong.decoded_values,
          wrong.correct_values, wrong.reason)

for action in report.recovery_order:
    print(action.order, action.action_type, action.target, action.depends_on)

execution = recover_case(case, report)
assert execution.success
assert execution.report_after.corrupt_pages == []
```

单个随机读也可以直接调用：

```python
result = random_read(
    page=page,
    dictionary_version="dict-v1",  # 必须与 page/block 钉扎版本一致
    block=block,
    tuple_offset=1,
    digest=expected_tuple_digest,
    dictionaries=[old_dictionary, new_dictionary],
)
assert result.ok
```

自定义场景可使用 `encode_tuple`、`make_chunk`、`make_block` 或
`compress_value_map` 构造压缩块，并用 `dictionary_replaced_event`、
`partial_compression_event`、`page_rebuilt_event` 描述更新历史。

## 目录结构

```text
page_codec_validator/
  model.py       # 数据模型、枚举、事件和报告 DTO
  codec.py       # 确定性字典编解码、摘要和块构造
  catalog.py     # 字典版本目录与事件时间线
  analyzer.py    # 范围计算、随机读、页分析和 evaluate_case
  planner.py     # 恢复顺序与依赖规划
  recovery.py    # 深拷贝场景上的恢复执行/复验
  scenarios.py    # 内置事故场景和最小版本场景
  cli.py         # 文本/JSON 命令行输出
  __main__.py    # python -m page_codec_validator
demo.py          # 端到端演示
tests/           # 35 个 unittest 用例
```

## 测试覆盖

- `tests/test_codec.py`：token/literal 无损往返、最长匹配、未知 token、
  重复 offset、同一 token id 在不同字典版本中的含义变化。
- `tests/test_dictionary_versions.py`：v1/v2 钉扎、活动字典替换、错误版本
  随机读、缺失字典、缺失活动字典和字典摘要。
- `tests/test_random_access.py`：表/索引 tuple offset 随机访问、摘要捕获
  错误值、部分块可用前缀、缺失 offset、重建页和未知 offset。
- `tests/test_partial_rebuild_recovery.py`：部分压缩范围、损坏页/错误 tuple
  汇总、恢复阶段与依赖顺序、恢复后 15 个 tuple 全量复验、阻断场景和输入
  不可变性。
- `tests/test_project_contract.py`：README 离线说明和 CLI JSON/恢复输出契约。

运行 `python -m unittest` 应看到全部用例通过。

## 边界说明

该项目验证的是题目所述故障模式和恢复逻辑，不是某个数据库内核的真实存储
格式实现。它不模拟 WAL、事务可见性完整 MVCC、HOT 链、真实字典页布局或
数据库特定压缩算法；tuple 可见性仅通过目录状态和摘要验证建模。所有数据
均为进程内构造，可安全在无数据库、无网络、无额外依赖的环境中运行。
