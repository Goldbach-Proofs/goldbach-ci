# 仓库主批准的大型 Lean PR

此模式只在受信 Master 上按登记运行。普通提交的文件、容量、导入上限及鉴权保持原样。
只有证明仓个人所有者 GitHub 数字 ID 103875245 对登记的完整 head SHA 提交 Approve 才能启动。
其他管理员、标签、评论和历史版本的批准均无效。撤销、要求修改、换头、改投分支、草稿或关闭都会阻止合并。
不要开放来自 PR 的登记文件、CI 脚本、二进制或 Lake 钩子。

1. 在受信 CI 仓外准备只读 JSON，格式见 tools/16568.json。base 是分叉点，targets 将完整定理名映射到该版本的正式任务文件。逐项复核题目的声明、状态、验证策略、模块和作者。只适用于标准 Mathlib 证明。不同于示例的编译选项需要单独适配。
2. 在杭州 Master 的专用空目录用当前 CI 虚拟环境执行 `python -u /path/to/tools/owner_pr.py /path/to/registration.json --merge`。用 systemd-run 托管长任务。省略 --merge 只核验。每次新版本重新登记。配置中仅接受已人工审查过的 lakefile.toml、LICENSE、NOTICE 的完整 Git blob ID。
3. 任务轮询 GitHub App，读取固定提交全部 git 对象。依赖仅来自锁定基座和受信主仓。单模块 systemd 沙箱编译，Leck 分批强制重放所有项目模块，再以独立 Mathlib 环境冻结每个题面并 match，最后编译仅包含 import 与 #check 的下游文件。
4. 合并前重新检查 owner、head、base、作者和 GitHub 检查状态。输入路径在 main 变化时停止。合并 API 携带 sha。网络中断时先核实 PR 状态和归档回执，禁止盲重试。保留构建目录和 results.json、merged.json 供审计。
5. 仅合并成功后原子发布本机 owner-packs 目录。当前只支持杭州单节点，新增节点须先同步已验收包和核验缓存。普通 Worker 按入口源码 SHA 加载辅助模块，继续将它们作为 Leck 的待验证输入。受限的无 Mathlib 任务不会加载。退回时停止对应新任务并将包目录移出 owner-packs，保留归档。
6. 发布后按站点正式入账流程核对作者 UID、冻结声明 SHA、题目状态及已入账记录。以任务为单位登记，不给辅助文件重复加分。
