# 在 GitHub Actions 升级 Leck

在 Goldbach-Proofs/leck 的 Release 工作流发布稳定版后，打开 [Upgrade Leck](https://github.com/Goldbach-Proofs/goldbach-ci/actions/workflows/leck-upgrade.yml)，选择 Run workflow 和 main。输入正式标签（含前缀 v）及 SHA256SUMS.txt 中 Linux x86_64 GNU 压缩包的 64 位摘要。用 GitHub Release 的资产摘要再核对一次。一次只发一个版本。

GitHub 托管运行器核对来源、稳定版标签、摘要、三个二进制和 Lean 4.36 工具链。工作流成功代表允许安装。两台主机各自的独立运维服务每五分钟查询最新一次 main 手动调度，仅接受本仓库当前 main 对应的成功记录。它们只下载固定仓库的正式资产，不从工作流接收命令、主机名或脚本。Worker 本身不访问 GitHub。无需 GitHub SSH 密钥、PAT 或新增入站端口。

如果主分支在主机接单前又发生变化，核对改动后在新 main 上重新发起。没有成功的调度就不升级。相同版本也会检查资产和沙箱，配置已匹配的实例不重启。自动降级会被拒绝。单独升级 Worker Python 应用仍按原 worker-release 机制。如已配置其固定审计哈希，须先在维护窗口协调更新，两个控制器不能同时切换。

## 一次性安装或更新控制器

在 Linux 运维机上由管理员从已审核的 main 提交安装下面五个文件。只在已确认没有其他发布操作时启用。主机须运行受支持的 systemd Worker 模板，设置 17 小时退出期限与进程级停止，并预装 Python 3.12 以上、Lean 4.36 和沙箱账号。

```bash
install -d -m 755 /usr/local/libexec/goldbach-leck
install -m 644 scripts/leck_release.py scripts/leck_rollout.py scripts/leck-smoke.sh /usr/local/libexec/goldbach-leck/
install -m 644 deploy/systemd/goldbach-leck-release.{service,timer} /etc/systemd/system/
systemctl daemon-reload
touch /etc/goldbach-ci-v4/enable-leck-release
systemctl enable --now goldbach-leck-release.timer
```

## 验收和回退

在每台已启用的主机查看以下记录，并在 CI 监控核对全部在役实例的版本、在线状态与作业结果。主机仅在本地流程完成后记录 applied.json，维护期间的暂停接单设置不会被清除。

```bash
systemctl status goldbach-leck-release.timer
journalctl -u goldbach-leck-release.service -n 40 --no-pager
cat /var/lib/goldbach-leck-release/applied.json
```

主机隔离验证混合导入的正反样例和审计计划，再预检每份 Worker 配置。逐实例等候在途作业结束，新进程心跳成功后才继续。最后原子替换各份配置，保留原权限和旧版本目录。只修改两个 Leck 路径。运行中的进程通过同目录符号链接跟随正式配置。

失败时先停 timer，保留在途作业。可捕获的切换错误会撤掉本次临时覆盖并请求已切换进程恢复。异常中断或预检失败会保留 /var/lib/goldbach-leck-release/pending 阻止重试。检查该文件的 run 编号、服务日志、实例命令行、配置及该次备份。仅在确认没有并发编辑后恢复相应的 .before-编号 文件，清理本次 zz-goldbach-leck-release.conf 临时覆盖，重新加载 systemd，逐实例正常重启并验证。核实全部恢复后将 pending 移到带编号的审计备份，重新发起经校验的调度，再启用 timer。不要强杀作业或覆盖其他人的变更。

## 审计启动器与下载超时

截至 2026-12-30，西邮（XUPT，goldbach-ci-xupt）CI 服务器已停用。生产只使用杭州 goldbach-ci-hz-g9ae。历史离线记录仅供审计，不计入在线容量，不对西邮执行登录、升级、恢复派单或故障重试。 杭州升级前核实 systemd 当前生效的启动器、环境文件和包目录。其他新增路径仍需单独审核。若有并行更新，先等待其结束再处理 pending。

GitHub Release 大文件下载超时时，管理员可将同名官方 Linux 压缩包以 root 权限、0600 模式原子放入 `/var/lib/goldbach-leck-release/`，再启动服务。控制器仍在线核对 Actions、main、Release 元数据与 SHA-256，执行相同的解包及离线测试。请在验收后移走缓存。GitHub 托管的工作流始终直接下载。
