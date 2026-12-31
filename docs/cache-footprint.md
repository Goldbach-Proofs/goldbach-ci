# 离线核对候选缓存的容量和访问次数

在仓库根目录运行 [cache_footprint.py](../tools/cache_footprint.py)。脚本只用 Python 标准库读取脱敏 CSV，输出 JSON 到标准输出。它无需访问数据库、对象存储或 Worker，也不会触发缓存查询、预热或清理。

```bash
python tools/cache_footprint.py --candidates candidates.csv --inventory inventory.csv \
  --ci-hits hits.csv --oss-pv pv.csv
python tests/test_cache_footprint.py -v
```

## 准备一个批次

每次运行选择一个候选版本快照、一份库存快照，每种历史计数各用一个明确的统计窗口。CSV 使用 UTF-8，首行表头，字段顺序任意。只保留下表列出的字段。

| 参数 | 表头 | 每行含义 |
| --- | --- | --- |
| `--candidates` | `module,cache_key` | 一个候选模块的目标版本 |
| `--inventory` | `module,cache_key,suffix,size_bytes,raw_bytes` | 一个对象的存储字节数。可省略整列 `raw_bytes`，或留空未实测的原始大小 |
| `--ci-hits`（可选） | `module,cache_key,kind,hit_count` | 同版本、同类型的历史 CI 查询命中数 |
| `--oss-pv`（可选） | `module,cache_key,suffix,pv` | 同版本、同后缀实际成功返回有效载荷的 OSS GET 请求数 |

各表采用一致的模块别名和一一映射的版本标识。按 [compute_cache_key](../src/goldbach_ci/shared/hashing.py) 使用完整的 64 位小写十六进制键，或使用同格式的唯一脱敏代号。不得截短、跨版本复用或按模块名补键。数值使用最多 20 位的非负十进制整数，字节数必须大于零。缺测留空，只有明确测得零次才填 `0`。

按 [scheduler](../src/goldbach_ci/master/scheduler.py) 的对象后缀划分格式，每组独立统计。同一版本可能有多种格式，跨列累加会重复计算模块。

| `kind` | 可用的 `suffix` |
| --- | --- |
| `olean` | `.olean.zst`、`.oleanz`、`.olean` |
| `leck_record`（重放包） | `.leck.tar.zst`、`.leck.tar.gz` |

## 解释和发布结果

- `candidate_modules` 按模块去重。候选键缺失、格式错误、同模块有多个键、多个模块共用一键时，该模块计入 `unresolved_modules`，仍保留在分母中。
- 每张表独立匹配完整的 `(module, cache_key)`。每组的合计仅覆盖 `known_modules`。旧版本、缺行、空值都计为未知。同组重复观测即使数值相同也计入 `duplicate_modules`，它是 `unknown_modules` 的子集。完全没有有效观测时合计为 `null`，未提供的可选表也为 `null`。
- `raw_per_stored` 仅对 `.olean.zst` 和 `.oleanz` 分别计算，等于 `paired_raw_bytes / paired_size_bytes`。例如 180 字节压到 40 字节为 4.5 倍。分子、分母均限于 `paired_modules` 中的实测配对。原始字节须覆盖该对象实际封装的全部分段，包括存在的 `.server`、`.private`。不要从另一条 `.olean` 库存记录推算原始大小，分段容器也可能用此后缀。
- [CI 的查询逻辑](../src/goldbach_ci/master/db_cache.py) 在命中记录时增加 `hit_count`，按类型计数，无从据此分摊到各压缩格式。报告时注明计数来源及累计截至时点，或经核对的区间起止与重置处理。源码引用次数、查询命中数和实际下载请求数分别报告。
- OSS PV 提供方须注明日志来源、UTC 起止时间（左闭右开）及覆盖缺口，只计成功且有响应体的 GET，剔除 HEAD、列举、健康检查、预热探测和失败请求。注明 Range 分片和重试的计数方式。请求数不能直接折算为完整下载次数或流量。这些条件无法从对象元数据推断，无法核实时省略 PV 表。
- 发布时另附候选与库存快照时点、各表来源和上述时间窗口。工具仅输出固定分组和聚合值，仍需检查小样本是否可识别。可附合成样例或获准公开的脱敏表，排除私有别名映射、内部对象路径、原始访问日志和凭据。
