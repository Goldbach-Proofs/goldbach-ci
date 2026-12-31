# 离线核对 Leck 重放工作量

正式 `match --fresh` 仍可复用依赖。这个工具统计有完整计划和报告的调用实际重放了多少模块。它只用 Python 标准库，从标准输入读取已脱敏事件，向标准输出写汇总 JSON。

**适用范围**　[正式观察](deployment.md)需要包含 [Leck #38](https://github.com/Goldbach-Proofs/leck/pull/38) 的构建，例如启用逐模块计划的 [v0.5.8](https://github.com/Goldbach-Proofs/leck/blob/v0.5.8/src/lib.rs#L87-L120)。[影子路径](../src/goldbach_ci/worker/leck_shadow.py)默认固定的 [v0.5.4](https://github.com/Goldbach-Proofs/leck/blob/v0.5.4/src/lib.rs#L87-L99) 仅报告计划总数等信息，无法还原[问题 #170](https://github.com/Goldbach-Proofs/goldbach-ci/issues/170) 的历史窗口。影子统计只适用于实际提供完整计划的构建。

```sh
python tools/leck_replay_workload.py < redacted.jsonl
```

## 输入

每行一条 UTF-8 JSON，单行最多 1 MiB（含换行）。在有权限的环境中先选定时间窗口，对同一构建、参数和资源配置单独导出。仅保留以下字段，去掉原始请求、作业标识、令牌、路径和日志。不要上传输入文件。

- 正式调用取 [完成事件](../src/goldbach_ci/master/scheduler.py) 的 `event_type="completed"`、`verdict="accepted"` 和 `leck_observation`。保留其 `schema_version=1`、原有 `status`、`adopted` 和 `calls`。只计唯一匹配 `adopted` 的正式调用，避免重复计算降档前的尝试。
- 影子调用取 [独立观察事件](../src/goldbach_ci/master/routes_worker.py) 的 `schema_version=1`、`event_type="leck_observation"`、`kind` 和 `call`。只用 `path="shadow"`、`kind="finished"` 的完整记录统计工作量。可同时提供 `started` 和 `plan` 事件以查看行数。
- 两类调用使用 [Worker 已脱敏的字段](../src/goldbach_ci/worker/leck_observation.py)。保留 `path`、`invocation_key`、`entry_key`、`kernel`、`termination`、`exit_code`、`report_status` 和可选的 `elapsed_ms`。计划取 `plan.kernel`、`module_count`、`modules`，报告取 `report.schema_version`、`outcome`、`module_outcome`、`matches_goal`、`modules`。同次调用内按模块 `key` 和 `artifact` 一一核对，另取计划中的 `target`、`role` 与报告中的 `state`、`replay_count`。

下面的合成示例可在仓库根目录用 Bash 运行。输出的 `shadow.groups` 应有一组 `all_replayed`，目标和依赖各重放一个模块，缺失的耗时保留为 `null`。

```bash
python - <<'PY' | python tools/leck_replay_workload.py
import json

entry = {"key": "a" * 64, "artifact": "b" * 64}
dep = {"key": "c" * 64, "artifact": "d" * 64}
call = {
    "path": "shadow", "invocation_key": "1" * 32, "entry_key": entry["key"],
    "kernel": "independent", "termination": "exit", "exit_code": 0, "report_status": "captured",
    "plan": {"kernel": "independent", "module_count": 2, "modules": [
        {**entry, "role": "entry", "target": True},
        {**dep, "role": "external", "target": False},
    ]},
    "report": {"schema_version": None, "outcome": "verified", "modules": [
        {**dep, "state": "replayed", "replay_count": 1},
        {**entry, "state": "replayed", "replay_count": 1},
    ]},
}
print(json.dumps({"schema_version": 1, "event_type": "leck_observation", "kind": "finished", "call": call}))
PY
```

## 如何解读

`formal` 和 `shadow` 按内核及依赖工作量独立分组。两条路径均要求正常退出、完整计划、报告 `outcome=verified` 且唯一入口目标实际重放。正式报告还须满足 schema 2、模块验证通过、目标匹配。影子路径只接纳独立内核。

| `dependencies` | 本次观察 |
| --- | --- |
| `all_replayed` | 所有依赖都重放 |
| `mixed` | 部分依赖复用，部分重放 |
| `all_reused` | 所有依赖都复用 |
| `no_dependencies` | 计划只有目标 |

`target_*` 和 `dependency_*` 按计划的 `target` 标记拆分。分别统计重放模块数、复用模块数和重放次数总和。回退时[一个模块可能重放多次](https://github.com/Goldbach-Proofs/leck/blob/83c2b3c55b1fca908c0e9bfb6338aa2976ac8f66/tests/integration.py#L483-L484)。基线清单不计入依赖。每组 `elapsed_ms_total` 仅累加 `timed_calls` 个有记录的调用耗时，缺测时不估算。

影子组中的 `worker_incompatible_calls` 计入有依赖复用或模块重放多次的报告。这些工作量可观察，但不满足 [Worker 的额外判定条件](../src/goldbach_ci/worker/leck_shadow.py)。脱敏报告没有原始 `targets`，即使该计数为零也无法据此确认 Worker 的 `replay=verified`。

## 覆盖范围

[Worker](../src/goldbach_ci/worker/agent.py) 对正式观察整包和独立事件分别设有 512 KiB 限制。大任务、多次降档和投递失败会使样本偏向小任务。空组只说明没有可用样本。

- `formal_unavailable_rows` 分列没有观察、整包超限、采集失败和缺少采纳键的正式完成行。它们计入 `ignored`。不从正式独立事件猜测采纳结果。
- `shadow_event_rows` 分列收到的各阶段原始行，含重投。只有前两阶段而缺少 `finished` 时也不会补算。未投递的事件不可见，不能按阶段行数之差推算失败数。
- `rows` 为 `ignored`、损坏或不合法的 `invalid`、额外投递的 `duplicates` 和两条路径唯一调用数之和。唯一调用分为组内 `calls` 和 `insufficient`，其中 `missing_plan` 是后者缺计划的子集。同路径、同调用键的内容冲突（包括数组顺序变化）另计 `conflicts`，所有副本排除。去重只在本次运行有效，内存占用随唯一调用数增长。

两条路径使用不同的随机脱敏密钥。工具不会跨路径配对，不输出调用标识。工作量分组无法证明缓存起始状态、OSS 下载次数、纯内核耗时、空间不足或正式裁决。尤其不要根据这两组总耗时计算内核加速比。报告结果时另附数据来源、时间窗口和筛选条件。
