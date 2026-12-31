# Lean 第三方库登记与发布

## 参与者怎样导入

普通 Mathlib 任务可以同时使用 GRH、共享定义和多个已登记的第三方库。按需保留下面的 `import`，放在文件开头。无需提交依赖源码或二进制文件。

```lean
import Main
import ResearchSupport.Defs
import AllEvenOnePlusFour
import GaussianModel.Signature
import ResearchSupport.DeltaGln.NativeMain
import AutomorphicForms.GeneralLinear.Proofs.RationalPlaces.Main
```

GRH 入口为 `Main`、`Statements` 及其 `Lib.*`、`New.*` 模块。GLN 来自[证明仓 #16568](https://github.com/CGandGameEngineLearner/goldbach-proofs/pull/16568)。`lean/Migrated/` 是源码目录，导入时直接使用登记的 Lean 模块名。CLI 的前缀预检通过后，仍需核对[精确清单](../src/goldbach_ci/shared/libraries.py)。`without-mathlib` 任务使用独立底座，不能使用这些库。

## 可检索的模块

在[公共状态页](https://ci.goldbach.tech/monitor/?tab=status)选择库，搜索并复制单条 import。普通任务按需使用下表的入口或更细的模块。库缩写用于检索，不能用作 Lean 模块名。

| 库 | 模块数 | 示例入口 |
| --- | ---: | --- |
| gln | 6955 | ResearchSupport.DeltaGln.NativeMain |
| ant | 1073 | AnalyticNumberTheory |
| k3 | 157 | BuchstabSwitching |
| k4 | 7 | AllEvenOnePlusFour |
| lana | 96 | FormalSchemes、Iut4Sec1、TateCurvesTheta |

2026-12-31 验收时，五个包共登记 **8,288** 个模块。GRH 和共享定义单独计入底座。可通过 `GET /api/public/v1/status` 的 `library_catalog` 查各库数量，通过 `GET /api/public/v1/libraries/gln` 的 `modules` 查 GLN 的精确模块名。将末尾的 `gln` 换成表内其他库名即可查询对应清单。

[证明仓 #16887](https://github.com/CGandGameEngineLearner/goldbach-proofs/pull/16887) 已移除 K2、ternary-goldbach、subfish-zhou/goldbach-lean、ArithmeticTeichmullerSpaces 及相关适配器（含 `Adapter/SmallEvenInputBinaryGoldbach.lean`）。`BuchstabSwitching` 使用 k3 版本，独立登记的 LANA 模块仍可用。恢复已移除项目需重新审计。其他库新增源码也须完成下方登记，运行[底座刷新](base-snapshots.md)不会自动开放模块。

## 登记

1. 选定证明仓 main 中经审阅的提交。记录来源、许可证、工具链、Mathlib 版本和模块根。排除副本、测试、脚本、缓存和构建插件。不同项目同名模块须先重命名并重验。禁止执行上游 Lake 脚本。
2. 按 owner-pr.md 在隔离目录编译、审计、重放并验证消费入口。只使用可信 Master 发布的只读 owner-packs，不能用参与者提供的 olean、index 或未经核验的源目录。将同一个包分发到全部正式节点，核对文件与原始核验产物一致。保留原始 index.json 字节。
3. 用所有在用包的 name:revision:sha256:index 路径参数生成两份相同清单。revision 是已批准的完整 head，sha256 是受信发布时 index.json 的摘要。模块名变更、库升级都需重新审阅。示例

```sh
python tools/library_registry.py \
  gln:0bd88701673711c04554b2522254e04defad4310:46db70a77351aba8c5b2af2968f1b5af7f7c2708ba38a372d289c126a6f2a5ad:/var/lib/goldbach-ci-v4/owner-packs/0bd88701673711c04554b2522254e04defad4310/index.json \
  --output src/goldbach_ci/shared/libraries.py \
  --output ../goldbach-web/deploy/web/control_plane/libraries.py
```

4. 分别提交 CI 与网站 PR。先部署 Worker，再部署 Master，最后发布网站。旧节点上线前同步包和 Worker 版本。测试直接导入、混合导入、社区间接导入、缺包及无 Mathlib 拒绝。运行独立 Lean 编译与 Leck match。按库更新参与说明。回滚时先停止网站开放，排空相关任务，再回退 Master 与 Worker，保留已有证明依赖包。
5. 公共状态 library_catalog 显示登记数量，非磁盘健康检查。任务 libraries 记录直接或经社区模块引入的库，历史任务无此记录。grh 为兼容的重算档位名称。默认任务的 baseline_imports 传送库选择，Worker 将这些模块作为待重放输入，不能直接加入可信底座。受限任务仍只使用独立基座清单。

## 接入已经在主分支中的独立库

在杭州受信目录运行。工作区必须为空且仅管理员可写。使用固定的证明仓提交并记录许可证，逐项指定 Migrated 下的相对目录与要导出的 Lean 顶级模块。不要把多个相互独立的项目以同一个根目录交给编译器。

```sh
tools=/path/to/goldbach-ci/tools
python "$tools/library_stage.py" "$revision" \
  Visio-Vanitas/buchstab-switching/k4/lean/AllEvenOnePlusFour:AllEvenOnePlusFour \
  --option autoImplicit=false --jobs 4
```

多项目参数不同时，用 --local-option TateCurvesTheta:maxSynthPendingDepth=3 为单一模块根指定选项。可先在另一个空目录加 --inspect，只检查提取和导入闭包。浅镜像使用当前 main 的提交，或使用 Migrated 子树内容完全相同的已固定提交。只读取普通 Git 文件，忽略上游插件、构建脚本和比较器。缺少依赖、重名、声明审计失败或重放失败都必须先处理。工具只生成候选包，不修改生产环境。

审阅 audit.jsonl、receipt.json 和来源，再把所有库的参数一起传给 library_registry.py。对照前后清单，既有模块的源码不可无审查替换。用已合入新登记表的 CI 版本执行以下命令，工作目录仍为原始受信目录，不能使用外部上传的回执。

```sh
python "$tools/library_install.py" k4 /path/to/verified-candidate
```

只读文件通过硬链接发布到本机 owner-packs/<库名>-<完整提交>，目录必须位于同一个文件系统。相同提交可以登记多个互不重名的库。仅导入其中一个时不会附加其他独立库。随后按上述顺序升级并验收。此流程不合并新证明、不签发积分，不能取代大型 PR 的仓库主批准。
