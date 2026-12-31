# Lean 底座自动构建与故障处理

杭州主控跟踪**证明仓**的 `main`。底座输入发生变化时，主控固定提交、创建 `build_base_snapshot` 任务。旧快照继续服务，核验通过后，空闲 Worker 先切换，忙碌的 Worker 完成当前任务后再切换。参与者只需在源码中[导入可用模块](libraries.md)。

## 哪些改动触发构建

以下是 [GitHubSyncConfig.base_trigger_paths](../src/goldbach_ci/shared/config.py) 的默认值。文件按完整路径匹配，目录按带尾斜杠的前缀匹配。一次同步命中多项也只排一个构建任务。

| 证明仓路径 | 处理方式 |
| --- | --- |
| `lean/ResearchSupport.lean`、`lean/ResearchSupport/Defs.lean` | 从固定提交编译共享定义和入口 |
| `lean/Migrated/lsernau/grh-lean/grh_show_term/src/` | 仅当 Git 树与受信种子完全一致时复用 GRH 产物，否则从源码重编 |
| `lean/lean-toolchain`、`lean/lake-manifest.json` | 与种子逐字节比对。升级前准备匹配的受信种子，否则拒绝发布 |
| `lean/lakefile.toml` | 纳入快照摘要。编译选项由 CI 固定，变更选项时还要检查构建器配置 |

普通参与者证明、`ResearchSupport/DeltaGln/` 和其他独立库变更不触发底座重建。新增库走[登记、审计与发布](libraries.md#登记)。管理员的后台项目编译和题面 `goal-env` 预热也各自独立。

主控重启时从数据库恢复上次同步的提交。若 Git 无法比较新旧提交，主控会请求重建。首次同步没有历史比较点，可等主控记录 `current_main_sha` 后手动刷新。

## 部署与手动刷新

1. 按[部署手册](deployment.md)准备只读种子。主控的 `snapshot_seed_dir` 和 Worker 的 `base_dir` 同指 `/var/lib/goldbach-ci-v4/base`。所有节点须共享其同级 `base-snapshots/` 目录，并支持同文件系统硬链接。沙箱用户须能读取种子与快照。
2. 先滚动升级 Worker，再升级主控。确认发布包包含 `tools/OwnerAudit.lean`，至少一台可信 `grh` Worker 在线、可接单并声明 `supports_base_build`。仅主控读取 Git。
3. 先查是否已有构建在运行。需要首建、修复后重试或回退时，用管理员身份发送下列请求。请求使用主控已同步的提交，不能指定任意分支。返回的 `job_id` 用于跟踪结果。

```http
POST /api/admin/v1/base-snapshot/refresh
Content-Type: application/json

{"reason":"verify-base-after-upgrade"}
```

重复刷新会产生新任务。只有最新请求有资格切换目标，较早的构建即使先完成也不能发布。

## 怎样确认生效

1. **构建结果**。按 `job_id` 查看 `building_base` 阶段及 `[BASE]` 日志。Worker 在沙箱内编译并审计新声明，运行 `leck imports publish`、`leck imports validate` 和 Lean 导入测试。确认任务最终为 `accepted`。
2. **主控目标**。读取 `GET /api/public/v1/status` 的 `target_base_snapshot_id`，核对发布日志的完整 ID。主控复核来源、配置、Leck 清单和产物摘要，再事务提交目标。快照目录为 `base-snapshots/<ID>/`，含 `receipt.json` 和 `leck-manifest.json`。相同输入和产物可以复用 ID，普通证明提交也可使 `current_main_sha` 继续前进。
3. **节点切换**。逐台对比在线正式 Worker 心跳的 `base_snapshot_id` 与目标。旧任务结束前允许暂时不同。若空闲节点一直不一致，检查同步日志。主控会阻止它领取普通任务。单独统计已暂停接单的后台节点。
4. **参与者路径**。在普通 Mathlib 环境运行下面的导入检查，再用同样的导入核验一条小证明。检查题面和证明任务的最终结果。公共库目录只能说明模块已登记。

```lean
import Main
import ResearchSupport.Defs
import ResearchSupport.DeltaGln.NativeMain
import AllEvenOnePlusFour

#check riemannHypothesis
#check GoldbachGL.Native.analyticInput
```

## 常见故障

| 现象 | 操作 |
| --- | --- |
| 刷新返回 HTTP 409 | 等待首次 Git 同步成功，再重试 |
| 长期排队，或历史记录有 `base_builder_not_configured` | 查可信构建节点的版本、能力声明、空闲槽和暂停接单状态。历史错误保留，按新任务 ID 验收 |
| `base_build_failed` | 查首个失败的编译、声明审计、依赖锁比对或 Leck 步骤。修正输入后重建 |
| `invalid_snapshot` | 核对主控与 Worker 的共享路径、种子、来源摘要、清单和文件权限。禁止手改收据 |
| `stale_or_missing_snapshot` | 先找更新的请求，再核对构建提交和快照引用，避免连续刷新 |
| `Base snapshot sync failed` | 检查该节点的挂载、路径、读取权限及摘要。修复后等待心跳和下一次空闲切换 |
| 混合导入 GLN 时找不到 `ResearchSupport/Defs.olean` | 核对 Worker 包含 [#211](https://github.com/Goldbach-Proofs/goldbach-ci/pull/211) 的修复。挂载 GLN 时需同时提供当前底座的共享定义，防止同名目录遮蔽 |

**回退**。发布前核验失败会保留旧目标。已发布后如需回退，在证明仓恢复此前核验通过的底座输入，确认种子兼容，待同步后跟踪新构建。未自动触发时手动刷新。重复上述四项验收。保留旧任务仍在使用的目录，禁止覆盖在线快照或手改 `SNAPSHOT_ID`。

## 首次生产验收记录

2026-12-31 杭州通过[构建器 #210](https://github.com/Goldbach-Proofs/goldbach-ci/pull/210) 的管理员刷新入口构建 `base-snap-846dd8116de2-347cb59e`，耗时 7 分 44 秒。805 个底座模块通过核验，快照 ID 前缀为 `2a407f2f2671`。完成混合导入修复后，10 台普通、3 台重算和 2 台题面 Worker 全部上报相同 ID。11 项混合导入通过 Lean 编译，小证明另经 Leck 核验通过。观察窗口内新提交的 17 项任务全部通过。以上数量仅记录当次验收。
