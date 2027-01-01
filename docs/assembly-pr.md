# 非任务型 Lean 组装库：审核、核验与合入

仅适用于证明仓 `Conjectures.<专题>.Assembly.*` 下新增的组装源码。它不是答题接口，不能领取积分、结算任务、替代冻结声明或改写旧证明。普通 `owner_pr.py` 的审核条件不变。只在杭州受信 Master 上由运维人员运行已审阅的本工具，不能使用证明 PR 自带的脚本、注册表、二进制或缓存。

## 1. 独立审阅登记

在证明仓之外、仅管理员可写的目录，按代码审阅结果建立 JSON。仅包含以下六个字段：

- `pr`：证明仓 PR 数字编号。`head`、`base`：完整小写提交 ID，分别是待合入版本和它与当前 main 的合并基点。
- `assembly_root`：例如 `Conjectures.LanglandsBridges.Assembly`。根下只允许新增常规 Lean 源码。
- `groups`：数组的数组。每组包含在同一环境中测试导入的完整新模块名；各组须精确分割新增模块。单入口传递闭包最多 1024。重叠依赖分别重编。不同组并不保证可以混合导入。
- `metadata`：相对路径到完整 Git blob ID 的映射。逐项人工审阅说明、复现程序和工作流；这些文件仅被比对，不在 Master 运行。未登记改动、额外路径、替换既有证明均拒绝。

### 仓库主使用短指令

仓库主核对提交、授权范围、分组、元数据、来源和许可证后，在当前提交的 **Pull Request Review** 正文只写 `/approve`。控制器检查 GitHub 数字账户 ID、Review 所属提交和当前 PR 的目标仓库及分支。普通评论无效。

准备人先取得 PR 号，按上面的六字段建立登记文件。用当前提交号暂填 `head`，运行 `python tools/assembly_pr.py /absolute/registration.json --show-trailer`。把输出的唯一一行 `Assembly-Plan-SHA256: …` 放在最终提交消息末尾，推送后将登记文件的 `head` 更新为实际提交号，再请仓库主审核。摘要覆盖除 `head` 外的全部字段，提交本身由 Review 绑定。控制器从 GitHub 读取该提交的消息，拒绝摘要缺失、重复或不匹配。计划变更须更新提交并重新审核。

旧 PR 或没有摘要的提交仍可运行 `python tools/assembly_pr.py /absolute/registration.json --show-command`，由仓库主在 Review 正文提交输出的整行 `/approve-assembly <head> <plan-sha256>`。

非仓库主发起的 PR 需要仓库主选择 Approve；仅对仓库主本人发起的 PR，因 GitHub 不允许自批，仓库主使用 Review → Comment 显式授权。普通 issue 评论、标签、聊天消息或其他账户均不生效。这是自建流程的发布授权，不代表 GitHub 的独立评审；GitHub 自身合并限制仍生效。任何后续仓库主复核（包括撤销或要求更改）都会使原授权失效。换头或变更计划必须重新审核。

## 2. 受信主机核验

在隔离的运维目录使用正式 CI 虚拟环境及其绝对 `PYTHONPATH`，上级目录允许沙箱穿越但不可写。使用受信服务环境注入凭据，不在命令行、日志或源码写入凭据。不要从 PR 分支运行此控制器。先确认当前有效的 Lean、Leck、基座、磁盘和后台资源余量。建议用 systemd 托管长任务。

```sh
python -u /approved/ci/tools/assembly_pr.py /absolute/registration.json
```

默认只核验。新的独立目录会从 GitHub 固定 head 和分叉点，复核主干输入，按批提取源码。先冷编译，再逐声明审计、Leck `verify_project` 全目标强制回放、独立消费文件导入测试。只有每批的 `verified.json` 都通过检查，才写 `checked.json`。不得把该文件作为已合入回执。

## 3. 合入和网站登记

确认已批准上线后，在另一个全新目录运行同一命令并加 `--merge`，完整重验。控制器再次比对审批、作者、head、输入及 GitHub 绿色状态，再使用固定 head 请求 merge。不使用强制合入。若 main 在请求期间变化，合并父提交不符，不签发回执。失败时先检查 GitHub 实际状态及 `merged.json`，不要盲目重试、人工构造回执或重放未确认的变更。

签名仅在确认合入、复核 Git 父提交和主仓中全部来源未变后产生。`receipt.signed` 是受限运维材料，签名域为 `goldbach-assembly-v1` 后接 NUL，独立于正式答题回执。通过受控通道传给网站端 `python -m ops.import_assembly`，先 dry-run，审阅新增及复用范围再 `--apply`。仅导入固定模块与核验过的完整依赖，不更换其他作者的记录。核对官网索引逐项 SHA、主仓归档、CLI 搜索和参与者标准预检。异常时停止后续导入，保留两端审计证据，按变更管理处理，不自行删库或回退已有依赖。
