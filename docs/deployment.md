# Goldbach CI v4 (`4.6.0`) — 生产部署、可控超售扩容与运维交接指南

本指南面向生产运维与交接，完整覆盖：
1. **全新生产部署**（Master + 多实例 `standard` / `grh` / `statement` Worker + 阿里云 OSS + Nginx TLS + GitHub Merge Train）
2. **宿主机平衡内存护栏与 ZRAM 气囊实践**（`Slice MemoryMax + zram mem_limit <= 90% RAM` + 5m `zram-compact` + PSI/Swap 抖动护栏 + 禁用 `apport`）
3. **公网监控面板映射（`https://monitor.goldbach.tech/`）、日常无感滚动升级与生产排障**

> 如需单机无 OSS 小机冒烟，将模板换为 [deploy/master.smoke.toml.example](../deploy/master.smoke.toml.example) 即可。

---

## 1. 环境前置条件

| 节点角色 | 必需组件 | 说明 |
| --- | --- | --- |
| **Master** | Linux (systemd)、`uv`（自动安装 Python 3.14）、`git`、Nginx（生产 TLS） | 无需安装 Node.js、Lean、Docker 或 Jenkins |
| **Worker** | Linux (cgroup v2 + systemd)、`uv`、`lean` `v4.36.0`、`leck` / `leck-worker` (`>= 0.5.3`)、统一全量只读 Base 快照目录 | 无需 Git/GitHub Token、OSS AK/SK 或 Node.js |

部署前核对宿主机基础环境：

```bash
stat -fc %T /sys/fs/cgroup     # 期望输出: cgroup2fs
lean --version                 # 期望包含: 4.36.0
leck --version                 # 期望 >= 0.5.3
leck goal --help               # 期望支持 `leck goal` 与 `leck goal warm`
command -v leck-worker
```

---

## 2. 初始化代码与宿主目录（Master / Worker 通用）

```bash
sudo mkdir -p /opt/goldbach-ci-v4
sudo git clone https://github.com/Goldbach-Proofs/goldbach-ci.git /opt/goldbach-ci-v4
cd /opt/goldbach-ci-v4
sudo bash scripts/bootstrap.sh all    # 纯 Master 可传 master，纯 Worker 可传 worker
```

`bootstrap.sh` 会自动完成：
- 安装 `uv`（若缺失）并执行 `uv sync --frozen` 创建 `/opt/goldbach-ci-v4/.venv`（Python 3.14）；
- 创建配置与运行时目录：`/etc/goldbach-ci-v4/workers`、`/var/lib/goldbach-ci-v4/{logs,storage,work,cache,base,goal-env}`；
- 创建无登录沙箱用户 `goldbach-sandbox`，并预建 `/var/lib/goldbach-ci-v4/cache/leck/{records,objects}`（设置 `0777` 权限以兼容 `root` Worker 与 `goldbach-sandbox` `leck` 双向读写）；`/var/lib/goldbach-ci-v4/goal-env` 保持 `root:root 0755`，由宿主机 Worker 启动时预热 Mathlib 环境快照并只读挂载给题面沙箱。

安装 systemd 服务单元：

```bash
sudo cp /opt/goldbach-ci-v4/deploy/systemd/goldbach-ci-master.service /etc/systemd/system/
sudo cp /opt/goldbach-ci-v4/deploy/systemd/goldbach-ci-worker@.service /etc/systemd/system/
sudo systemctl daemon-reload
```

---

## 3. 准备统一全量只读底座（Mathlib + GRH）

每个 Worker 宿主机需在 `/var/lib/goldbach-ci-v4/base/lean` 下放置锁定版本 `v4.36.0` 的统一只读底座（由同机所有 `statement` / `standard` / `grh` Worker 共享，消除历史双底座分裂）：

```text
/var/lib/goldbach-ci-v4/base/
├── BASELINE_IDENTITY                      # 可选，跨机一致的基线标识
└── lean/
    ├── lean-toolchain                     # leanprover/lean4:v4.36.0
    ├── lakefile.toml
    ├── lake-manifest.json
    └── .lake/
        ├── build/lib/lean/                # Main, Statements, Lib/*, New/*, ResearchSupport/*
        └── packages/                      # Mathlib 及全部依赖 .olean
```

确保 goldbach-sandbox 对底座全树具备可读权限（目录 0755、文件 0644）。

#### 杭州共享卷的自动底座构建

执行前先看[触发路径、手动刷新、分节点验收与回退](base-snapshots.md)。首次安装的 `base/` 是只读种子，后续正式任务使用主控指定并由 Worker 复核的 `base-snapshots/<ID>/`。

主控和所有在线 Worker 必须共享同一只读种子和同级 base-snapshots 目录。主控 snapshot_seed_dir 与 Worker base_dir 指向同一个 base。先滚动升级 Worker，再升级主控。部署包要包含 tools/OwnerAudit.lean。保留旧快照供在途任务使用。

主控按上一轮同步的 main 提交比较变更，重启后从数据库恢复比较起点。Lean 工具链、Lake 清单及 toml、ResearchSupport 入口和 Defs、GRH 的 grh_show_term/src 改动触发 build_base_snapshot。其他 Migrated 库仍按 libraries.md 单独注册、审计和固定摘要，不触发全量重建。

仅主控从固定提交读取白名单源码。支持构建的可信 grh Worker 在沙箱内编译，审计新声明并用 Leck 发布、校验全部模块，再做 Lean 导入测试。仅种子对应的固定 GRH 树可复用其产物。编译参数由 CI 固定，禁止执行仓库的 Lake 钩子。升级工具链或 Mathlib 锁文件前需准备匹配种子。依赖不匹配、审计失败或候选版本过期时保留原底座。

监控中检查构建结果和各在线 Worker 心跳的 base_snapshot_id。主控复核摘要后事务切换，Worker 在任务之间复核并切换。初次部署、修复失败或回退证明仓库的底座变更后，可通过管理员 POST /api/admin/v1/base-snapshot/refresh 请求重新构建当前 main。禁止手动改标记文件或覆盖在线快照。

---

## 4. 部署 Master 节点

### 4.1 准备配置与密钥

```bash
sudo cp /opt/goldbach-ci-v4/deploy/master.prod.toml.example /etc/goldbach-ci-v4/master.toml
sudo cp /opt/goldbach-ci-v4/deploy/master.env.example       /etc/goldbach-ci-v4/master.env
sudo chmod 600 /etc/goldbach-ci-v4/master.env
```

核对 `/etc/goldbach-ci-v4/master.toml` 关键配置：
- `public_url`：对外可访问地址（如 `https://ci.goldbach.tech`）
- `web_callback_base_url`：Web 接收回调地址（如 `https://www.goldbach.tech/web/ci-v4`）
- `[storage]`：`backend = "oss"`、`oss_bucket`、`oss_endpoint`（阿里云杭州同地域机房使用内网 Endpoint `https://oss-cn-hangzhou-internal.aliyuncs.com` 免流量费；跨机房 Worker 可单独配置 `oss_use_internal = false`）、`oss_prefix = "maintenance/goldbach-main/ci-v4"`
- `[cache]`：`remote_sync = true`、`max_artifact_upload_mb = 1024`
- `[github_sync]`：`enabled = true`、`repo = "CGandGameEngineLearner/goldbach-proofs"`、`target_branch = "main"`、`dry_run = false`

**五段独立超时预算与资源配额（`v4.6.0` 生产标准，已与 Web 站内公告及 CLI 提示对齐）**：

| 档位 | CPU / RAM | `cache_fetch` | `dep_compile` | `compile` | `replay` | `statement` | `job_timeout` | `fsize_mb` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `statement` | `4C / 16G` | `120s` (2m) | `600s` (10m) | `300s` (5m) | `300s` (5m) | `120s` (2m) | `900s` (15m) | `512 MiB` |
| `standard` | `8C / 32G` | `300s` (5m) | `5400s` (90m) | `7200s` (120m) | `7200s` (120m) | `120s` (2m) | `21600s` (360m) | `1024 MiB` |
| `grh` | `16C / 64G` | `1800s` (30m) | `5400s` (90m) | `10800s` (180m) | `10800s` (180m) | `120s` (2m) | `28800s` (480m) | `1024 MiB` |

> **题面核验（`check_statement`）路由与执行约定**：
> - **按实际依赖自动分档**：纯基础库（如 `Mathlib` / `ResearchSupport.Defs`）优先走 `statement`（无在线节点时回落 `grh` 或 `standard`）；带普通社区依赖（`Conjectures.*` 且不传递导入 GRH）走 `standard`（若开启 `route_all_to_grh = true` 则统一走 `grh`）；直接或间接导入 GRH 基础库（`Main` / `Statements` / `Lib.*` / `New.*`）走 `grh`；
> - **提交 SHA 锁定回源**：入队时记录 `target_main_sha` 并在本地 bare 镜像保留 `refs/goldbach-ci/pins/<sha>`，直至关联作业终态后再由清理循环回收；
> - **Leck 题面核验与只读快照**：统一调用 `leck goal`（推荐 `>= v0.5.3`），宿主机启动时自动将纯 Mathlib 环境预热到 `/var/lib/goldbach-ci-v4/goal-env`（`root:root 0755`），题面沙箱严格以只读方式挂载；新版 `leck` 与 `leck-worker` 按版本目录并存安装，切流时不覆盖在途作业使用的旧二进制。

> **沙箱内核级硬限（内置，无需手配）**：
> - **512 MiB 栈上限**：`systemd-run` 显式设置 `LimitSTACK=536870912`，Lean 统一传入 `--tstack=400000`，Leck 内核重放统一注入 `RUST_MIN_STACK=134217728`；
> - **线程与核心转储上限**：`TasksMax=4096` + `LimitCORE=0`。

在 `/etc/goldbach-ci-v4/master.env`（`chmod 600`）填入密钥：
- `CI_WEB_TOKEN`（必填，>= 16 字符）：与 `goldbach-web` 约定的唯一共享密钥（入站 Bearer 鉴权 + 出站回调 HMAC-SHA256 签名）
- `CI_ADMIN_TOKEN`（可选，>= 8 字符）：`/admin` 面板登录密码（留空首次启动自动生成至 `/var/lib/goldbach-ci-v4/.admin_token`）
- `OSS_ACCESS_KEY_ID` / `OSS_ACCESS_KEY_SECRET`（开启 OSS 且未挂 ECS RAM Role 时必填）
- `CI_JWT_SECRET`：**无需手配**，首次启动自动生成并持久化在 `/var/lib/goldbach-ci-v4/.jwt_secret`（`0600`）
- **GitHub 归档/合入认证**：在 `/etc/goldbach-ci-v4/master.toml` 的 `[github_sync]` 段配置 `app_id`、`installation_id` 与 `private_key_path = "/etc/goldbach-ci/github-app.pem"`（自动换取短时 installation token，无需静态 PAT）

### 4.2 启动前自检与拉起 Master

```bash
set -a && source /etc/goldbach-ci-v4/master.env && set +a
/opt/goldbach-ci-v4/.venv/bin/goldbach-ci master check-config --config /etc/goldbach-ci-v4/master.toml

sudo systemctl enable --now goldbach-ci-master
sudo systemctl status goldbach-ci-master --no-pager
curl -s http://127.0.0.1:8780/healthz
```

### 4.3 配置 Nginx HTTPS 反向代理与公网监控面板

- **控制面与跨机 Worker 反代**：参考 [deploy/nginx.conf.example](../deploy/nginx.conf.example)（`client_max_body_size 1024M;`、`proxy_request_buffering off;`、`proxy_read_timeout 65s;` 兼容长轮询 `lease?wait=20`）。
- **公网状态与管理面板（`https://monitor.goldbach.tech/`）**：参考 [deploy/nginx.monitor.conf.example](../deploy/nginx.monitor.conf.example)：
  - `/`、`/admin`、`/assets/`、`/api/public/v1/status` 反代至 Master；
  - `/api/admin/v1/` 开放 `GET/POST/HEAD`（由 FastAPI 强制校验 Bearer `CI_ADMIN_TOKEN`）；
  - **显式对 `/ci/`、`/api/worker/`、`/api/storage/`、`/metrics` 返回 `404`**，确保内部提交、Worker 协议与 Prometheus 指标绝不暴露到公网监控域名。

### 后台编译断点续做

准备按模块路径排布的源码 `sources.tar.gz`，并选取由同一份源码、同一 Lean 工具链及依赖基座生成的缓存。管理员负责确认这些输入来自同一次兼容构建。可以使用本地 Lake 的 `.lake/build/lib/lean`，也可以解包此前后台工单的产物导出。

```bash
uv run python tools/pack_background_checkpoint.py sources.tar.gz /path/to/.lake/build/lib/lean resume.tar.gz \
  --baseline "$BUILD_BASELINE" --target Statements.DedekindConjectureProvedE
```

省略 `--target` 时保留源码包里的全部目标。打包器只保留项目内依赖均有缓存的模块。源码已修改时，用 `--rebuild <模块名>` 让该模块及其下游重新编译。管理员可在 Monitor 的「后台编译」勾选「从已编译的断点续做」，或向 `POST /api/admin/v1/background-builds/resume?baseline=<sha256>` 提交此包。

归档以 `checkpoint.json` 开头，清单记录基座和每个缓存模块的源码与产物 SHA-256。每个缓存存为 `checkpoint/<Lean 模块路径>.tar`，使用 Worker 的 `.olean`、`.olean.private`、`.olean.server` 和 `.ir` 格式。Master 检查基座、哈希、归档格式及缓存依赖闭包，再原子提交工单。待编译源码通过原有预检，在原有沙箱内编译。缓存只作为管理员工单的后台依赖，任何产物进入正式判题库仍需走正常审核。

默认源码解包上限为 512 MiB，单模块产物为 512 MiB，断点产物合计为 32 GiB。配置项为 `[background_build]` 下的 `max_source_mb`、`max_artifact_mb` 和 `max_checkpoint_mb`。使用 Monitor 反代时，将单独的 `/resume` 上传路由及其超时与应用配置对齐。

---

## 5. 部署与扩容 Worker 节点

### 5.1 配置公共 `worker.toml`

```bash
sudo cp /opt/goldbach-ci-v4/deploy/worker.toml.example /etc/goldbach-ci-v4/worker.toml
```

核心默认行为（详见 [deploy/worker.toml.example](../deploy/worker.toml.example)）：
- **本地共享缓存并排布局**：同机所有 Worker 共享 `/var/lib/goldbach-ci-v4/cache`，`olean/{cache_key}.olean` 与 `{cache_key}.leck.tar.{gz,zst}` 同名并排存放，`leck/{records,objects}` 为 Leck 独立活动存储；远端上传默认 Zstd Level-4（`olean_zstd_level = 4`、`leck_zstd_level = 4`）。
- **自适应并发与 OOM / PSI+Swap 抖动阶梯降级**：默认 `max_parallel_modules = 8`、`oom_backoff_ladder = [[8,1], [4,1], [2,1], [1,1]]`、`leck_oom_backoff_ladder = [[4,1], [2,1], [1,1]]`。开启 `thrash_watch_enabled = true` 后，若单沙箱同时满足 `swap >= 16 GiB` 且 `PSI some avg60 >= 15%`，持续 `120s` 主动降并发、`1j1t` 持续 `300s` 无产出则带内存提示中止。

### 5.2 签发无状态 Worker JWT

可通过 `/admin` 面板（`JWT 签发` 页签）或 Master CLI 签发：

```bash
set -a && source /etc/goldbach-ci-v4/master.env && set +a

# standard 节点
/opt/goldbach-ci-v4/.venv/bin/goldbach-ci master issue-token \
  --config /etc/goldbach-ci-v4/master.toml \
  --worker-id std-1 --tier standard --trust trusted --days 180 \
  | sudo tee /etc/goldbach-ci-v4/workers/std-1.env >/dev/null

# grh 节点
/opt/goldbach-ci-v4/.venv/bin/goldbach-ci master issue-token \
  --config /etc/goldbach-ci-v4/master.toml \
  --worker-id grh-1 --tier grh --trust trusted --days 180 \
  | sudo tee /etc/goldbach-ci-v4/workers/grh-1.env >/dev/null

sudo chmod 600 /etc/goldbach-ci-v4/workers/*.env
```

> 若系统 `lean` / `leck` 位于非标准路径，可在 `/etc/goldbach-ci-v4/worker.toml` 写绝对路径（如 `/opt/goldbach-toolchains/leck-v0.5.3/bin/leck`）。

### 5.3 Worker 自检与拉起待命

```bash
set -a && source /etc/goldbach-ci-v4/workers/std-1.env && set +a
/opt/goldbach-ci-v4/.venv/bin/goldbach-ci worker check --config /etc/goldbach-ci-v4/worker.toml

sudo systemctl enable --now goldbach-ci-worker@std-1 goldbach-ci-worker@grh-1
```

在管理看板核对 Git 同步、构建结果和每台接单 Worker 的快照 ID，再按[验收步骤](base-snapshots.md#怎样确认生效)测试参与者导入与核验。

#### 正式 Leck 审计采集发布门槛

1. 先核对 Web 写入库已装载 `leck_observation_events`（已有 core 缺表时走 Web 的 `migrate-leck-observation` 维护流程），监控的只读审计函数已绑定到同一活跃 core。上线 Master 时确认其包含 Leck observation 路由和待投递队列配额修复。
2. 使用同一次受控构建的 `leck` 与 `leck-worker`，来源必须包含 [Leck #38 合并提交](https://github.com/Goldbach-Proofs/leck/commit/83c2b3c55b1fca908c0e9bfb6338aa2976ac8f66)。`v0.5.7` 标签不包含该提交，不能用 `--version` 代替来源核验。记录源码提交和成对二进制的 SHA-256；先在隔离环境用非零退出样本核对实际 `plan_schema=1` 完整清单、逐模块报告及 Web→监控对账。
3. 将两个版本化绝对路径填入实际生效的 `worker.toml`，并在所有可接正式核验的目标实例的环境文件中配置 `GOLDBACH_LECK_OBSERVATION=1`。对可信、使用 systemd 沙箱且非后台专用的真实 Worker，缺开关或合成样本无法在实际沙箱中产出匹配的 schema-1 计划和 schema-2 报告，都会阻止启动；`--skip-preflight` 也不能跳过该门槛。样本不领单、不上传、不产生生产裁决。通过时输出成对构建摘要，发布时需与受控构建记录比对。
4. 先在隔离候选安装中验证真实服务配置，再在已授权的单实例宿主机验证，最后扩大范围。不要从旧版脚本启动这次更新。旧 Worker 会监测磁盘上的包版本及 `worker.toml` 工具链路径并自行退出；在共享安装目录上，哪怕使用 `--worker <实例>` 或 `--role master`，也不能当成在线单实例滚动。候选 `update.sh` 若发现宿主机有未停止的 Worker，会在更新磁盘前退出；不要通过修改仍在用的配置来绕过。若没有独立的单实例宿主机或经批准的隔离发布路径，阻断上线。脚本按 systemd 的方式读取所选实例的实际 `EnvironmentFile` 并自检，模板不匹配、有未知 drop-in 或任一检查失败时不发出重启命令。脚本不会安装外部二进制、改写实例环境文件或回滚磁盘上的代码和依赖。回退时恢复之前的代码、依赖与工具链组合，而不是只删开关。
5. 用真实正常流量确认同一作业、尝试和修订的 `started/plan/finished` 与终态 `_leck_audit` 已落库，`admission.adopted` 指向同一正式调用；同时对账采集失败、积压与平台作业分母。此步骤通过后才开始正式 UTC 观察窗口。不制造生产拒绝；无自然 `goal_mismatch` 时按零案例汇报。

### 5.4 宿主机平衡内存护栏（Slice + ZRAM `mem_limit` + 定期 Compact）

为兼顾高吞吐与宿主机绝对稳定，所有生产机遵循统一红线：**`Slice MemoryMax + zram mem_limit <= 90% 物理内存`**，为内核页缓存、Master（`OOMScoreAdjust=-900`）与 SSH 隧道留足安全垫：

| 护栏层级 | 配置位置 | `g9ae` (32C / 128G) | 作用 |
| --- | --- | --- | --- |
| **1. ZRAM 压缩气囊** | `goldbach-zram-swap.service` + `goldbach-zram-compact.timer` | `zram0 mem_limit=24G` + 5m compact | 吸收脉冲尖峰与冷页，硬顶防 ZRAM 吃光物理 RAM |
| **2. 总内存护栏 Slice** | `goldbach-ci-workers.slice` + `10-slice.conf` | `MemoryHigh=86G` / `MemoryMax=92G` | 将全部 Worker 及瞬态 `gbci-job-*` 沙箱纳入同一 cgroup v2 父级 |
| **3. 单沙箱与 PSI 护栏** | `/etc/goldbach-ci-v4/worker.toml` | `sandbox_swap_mb=32768`，PSI `16G / 15% / 2m / 5m` | 放行静态冷页与瞬时 spike，拦截持续 swap 死抖 |

#### 一键部署护栏与禁用 Ubuntu `apport`

```bash
# 1. 安装 zstd ZRAM、5 分钟定时 compact 与内核参数
sudo cp /opt/goldbach-ci-v4/deploy/scripts/goldbach-zram-setup.sh /usr/local/sbin/
sudo chmod 755 /usr/local/sbin/goldbach-zram-setup.sh
sudo cp /opt/goldbach-ci-v4/deploy/systemd/goldbach-zram-swap.service /etc/systemd/system/
sudo cp /opt/goldbach-ci-v4/deploy/systemd/goldbach-zram-compact.service /etc/systemd/system/
sudo cp /opt/goldbach-ci-v4/deploy/systemd/goldbach-zram-compact.timer /etc/systemd/system/
sudo cp /opt/goldbach-ci-v4/deploy/sysctl/99-goldbach-zram.conf /etc/sysctl.d/
sudo sysctl --system

# 2. 安装总护栏 Slice 与 Worker drop-in（按物理内存调整 MemoryHigh / MemoryMax）
sudo cp /opt/goldbach-ci-v4/deploy/systemd/goldbach-ci-workers.slice /etc/systemd/system/
sudo mkdir -p /etc/systemd/system/goldbach-ci-worker@.service.d
sudo cp /opt/goldbach-ci-v4/deploy/systemd/goldbach-ci-worker@.service.d/10-slice.conf \
        /etc/systemd/system/goldbach-ci-worker@.service.d/

sudo systemctl daemon-reload
sudo systemctl enable --now goldbach-zram-swap.service goldbach-zram-compact.timer
sudo systemctl start goldbach-ci-workers.slice

# 3. 永久关闭 Ubuntu apport（防止 Lean 崩溃时被桌面崩溃收集器锁死在 Dsl 态）
if [ -f /etc/default/apport ]; then
  sudo sed -i 's/^enabled=1/enabled=0/' /etc/default/apport
fi
sudo systemctl disable --now apport.service 2>/dev/null || true
sudo sysctl -w kernel.core_pattern=core

# 4. 验收 ZRAM、Compact Timer 与 Slice
zramctl && swapon --show
systemctl list-timers goldbach-zram-compact.timer --no-pager
systemctl show -p ControlGroup,MemoryHigh,MemoryMax,MemorySwapMax goldbach-ci-workers.slice
```

---

## 6. 日常滚动升级、按 Tag 发布/回滚与运维交接

### 6.1 一条命令升级或回滚（支持 Branch / Release Tag）

`scripts/update.sh` 已内置代理兼容、`uv sync --frozen`、`check-config` 预检与平滑重启：

```bash
# 1. 升级到最新 main（同时更新 Master 和所有 Worker）
sudo bash /opt/goldbach-ci-v4/scripts/update.sh

# 2. 精准升级或回滚到指定 Release Tag（如 v4.6.0）
sudo bash /opt/goldbach-ci-v4/scripts/update.sh --ref v4.6.0

# 3. 仅改了 Master / 前端 UI（未改 Worker 代码），只重启 Master（<1s 无感，在途 Worker 不受影响）
sudo bash /opt/goldbach-ci-v4/scripts/update.sh --ref v4.6.0 --role master

# 4. 仅在未来新增且已获准的外部主机上单独升级 Worker
sudo bash /opt/goldbach-ci-v4/scripts/update.sh --ref v4.6.0 --role worker
```

> **零中断升级机制**：Worker 收到 `SIGTERM` 或检测到本机包版本变更（`auto_restart_on_upgrade = true`）后，会持续保活心跳直至在途作业完成并正常上报结果（配合 `KillMode=process` + `TimeoutStopSec=18000`），空闲 Worker 秒级重启、忙碌 Worker 零丢单零重排。

### 6.2 杭州单节点交接清单

截至 2026-12-30，西邮（XUPT，goldbach-ci-xupt）CI 服务器已停用。生产只使用杭州 goldbach-ci-hz-g9ae。历史离线记录仅供审计，不计入在线容量，不对西邮执行登录、升级、恢复派单或故障重试。

- 杭州 Master 与正式 Worker 共用只读底座。此次发布核对到 standard 10 个、grh 3 个、statement 2 个，后台构建单独统计。实际在线数量以心跳为准。
- 平台版本 4.6.3，Lean 4.36.0，Leck 0.5.8。grh 是第三方库重算档，详见[库登记与回滚](libraries.md)。
- 在杭州本机检查 /healthz 和 /api/public/v1/status。核对 library_catalog、各档位在线数、队列和任务回执。公开看板为 https://ci.goldbach.tech/monitor/ 。
- 杭州不可用时检查本机 Master、Worker、磁盘、缓存与网站到杭州的隧道。无西邮故障转移。新增节点前必须先同步受信依赖包及基座。

### 6.3 SQLite 热备与 Prometheus 监控

- **SQLite 热备**（禁止直接 `cp` 写入中的 WAL 文件）：
  ```bash
  sqlite3 /var/lib/goldbach-ci-v4/master.sqlite ".backup '/backup/master-$(date +%F).sqlite'"
  ```
- **Prometheus**：内网本机采集 `GET http://127.0.0.1:8780/metrics`（`goldbach_ci_jobs_submitted_total`、`goldbach_ci_jobs_finished_total`、`goldbach_ci_workers_online`、`goldbach_ci_queue_depth`；公网 `monitor.goldbach.tech/metrics` 已封禁）。

### 6.4 常见问题排查

| 现象 | 排查命令 / 原因与解法 |
| --- | --- |
| Worker 启动即报 `HTTP 401` | 核对 `CI_WORKER_JWT` 是否过期或与 Master `.jwt_secret` 不一致 |
| `worker check` 报 `systemd-run` 失败 | 确认宿主机启用 cgroup v2 且 `goldbach-sandbox` 对 `base_dir` / `lean` / `leck` 有读/执行权限 |
| `leck` 报权限拒绝（`Permission denied`） | 确认 `/var/lib/goldbach-ci-v4/cache/leck/{records,objects}` 存在且 `chmod 0777` |
| 日志出现 `[ZRAM-THRASH-BACKOFF]` 或 `zram_thrash` 中止 | 证明单模块常驻工作集超出单槽物理内存并在 ZRAM 持续换页；建议拆分重计算模块、压缩内核项规模或显式声明低并发 `compile_profile` |
| 深层 `@Nat.rec` / `let rec` 触发 `maxRecDepth` 或栈溢出 | 确认已升级至 `leck >= 0.5.3` 且 Worker 已注入 `LimitSTACK=512 MiB` / `--tstack=400000` / `RUST_MIN_STACK=128 MiB` |
| 沙箱崩溃后长期卡在 `Dsl` 状态无日志输出 | 检查 `cat /proc/sys/kernel/core_pattern` 是否仍被 Ubuntu `apport` 接管；按 §5.4 禁用 `apport` |
| 作业出现 `dep_compile_timeout` | 检查 `master.toml` 五段超时配置，并确认 OSS / 本机依赖缓存正常同步 |
| Web 收不到回调 | 查看 `/admin` `Outbox 待投递回调` 及 `journalctl -u goldbach-ci-master -n 100`，核对 `web_callback_base_url` 与 `CI_WEB_TOKEN` |

## 7. 后台编译使用空闲 CPU

在 Master 的宿主机配置设置 `use_idle_cpus = true`，并把 `cpus` 设为该机允许使用的逻辑 CPU 数。在专用 Worker 环境设置 `CI_WORKER_BACKGROUND_BUILD_USE_IDLE_CPUS=1`，令 `CI_WORKER_BACKGROUND_BUILD_SLOTS` 与宿主机配额一致。固定配额模式可继续用于旧 Worker。

在宿主机安装 `deploy/systemd/goldbach-ci-workers-background.slice`，为该 slice 设置宿主机适用的 `MemoryMax`。在专用 Worker 的 unit drop-in 设置 `Slice=goldbach-ci-workers-background.slice`，并在其环境设置 `CI_WORKER_SANDBOX_SLICE=goldbach-ci-workers-background.slice`。普通编译继续使用原有 slice。重载 systemd 后启动后台 slice，确认 `cpu.idle` 为 `1`，再启动专用 Worker。

Worker 从宿主机 CPU 使用量中扣除后台 slice 自身用量。Master 按剩余 CPU、可用内存和已预留的模块内存决定是否派单。`max_cpu_pct` 在该模式下针对后台 slice 之外的负载。出现 CPU 争用时，Linux 优先调度普通编译，已领模块仍受原有墙钟超时限制。内存预算也受父级 CI slice 的内存限制、后台配额和保留内存约束。
