# Lean 第三方库登记与发布

参与者在普通 Mathlib 任务中每行写一个 import。例如

```lean
import Main
import GaussianModel.Signature
import ResearchSupport.DeltaGln.NativeMain
import AutomorphicForms.GeneralLinear.Proofs.RationalPlaces.Main
```

GRH 保留 Main、Statements、Lib.*、New.*。gln 来自证明仓 #16568。精确模块清单见 src/goldbach_ci/shared/libraries.py，路径前缀仅供 CLI 预检。库不能覆盖社区定理或基础库，不适用于 without-mathlib。无需在提交中附带依赖源码或二进制。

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
