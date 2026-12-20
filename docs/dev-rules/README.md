# ZenAgent (`zen_mobile`) 开发规范

本目录是 `zen_mobile` 仓库开发、构建、测试与代码审查规范的索引入口。开始需求、设计、编码或审查前先读本索引与仓库根目录 [`AGENTS.md`](../../AGENTS.md)。

## 工作区与授权边界

- 功能开发与自动化阶段在 `.worktree/<name>` 独立分支进行，禁止擅自直接推送 `main` 或未经审查强制合并。
- 仓库采用 `execution_policy: forgejo-ci-only`：宿主机无 Android SDK，构建与 JVM 单测统一经 K3s 隔离 CI 容器执行（`scripts/ops/pre-merge-gate.sh` 或 Forgejo Actions `quality.yml`）；真机 Appium E2E 仅在连接真机 `bc72` 时手动执行。

## 共同规则

- **TDD 优先**：实现任何逻辑（ViewModel 状态机、工具实现、解析）先写 RED 测试再实现；每个任务完成必须附带真实测试命令与通过证据。
- **可测缝设计**：Android 框架依赖（`Chaquopy`、`DocumentFile`/`ContentResolver`、JNI）一律隔离在接口后面，核心策略逻辑用 JVM 单元测试全覆盖。
- **一次性验收证据不入库**：测试日志、覆盖率报告、截图等产物统一放 `test-results/` 或 CI Artifacts，严禁提交入 Git。

## 按任务与领域必读索引

| 触发条件 / 当前任务 | 必读规范 |
| --- | --- |
| 构建、Gradle/Chaquopy 约束、`agentflow-android.aar` 更新与 K3s Forgejo CI 管线 | [构建、测试与 CI 规范](build.md) |
| Agent 工具（`fs_*` / `python_run` / `/shared` SAF）、Compose UI 测试锚点与 Appium 约定 | [架构与测试规范](architecture.md) · [`AGENTS.md`](../../AGENTS.md) |
