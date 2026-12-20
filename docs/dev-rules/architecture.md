# 架构与测试规范

本文件汇总 `zen_mobile` 的核心分层与测试约束，完整细节见根目录 [`AGENTS.md`](../../AGENTS.md)。

## 1. 三层测试分工

| 层级 | 位置 | 执行方式 | CI 归属 |
| --- | --- | --- | --- |
| **JVM 单元测试** | `app/src/test/` | `./gradlew :app:testDebugUnitTest` | Forgejo K3s CI 必跑门禁 |
| **Debug APK 编译** | `app/` | `./gradlew :app:assembleDebug` | Forgejo K3s CI 必跑门禁 |
| **Appium 静态检查** | `tests/appium/` | `node --check tests/appium/**/*.js` | Forgejo K3s CI（`appium` 域触发） |
| **Appium 真机 E2E** | `tests/appium/` | `make <suite>-bc72` / `make start-all-bc72` | 本地真机 `bc72` 手动回归 |

## 2. 核心架构红线

- **工具并发安全**：所有 `agentflow.dsl.HostTool` 实现必须满足并发 dispatch 安全；`fs_write` / `python_run` 等副作用工具必须经过 `ApprovalGate`。
- **工具参数解码**：约束解码传入的 JSON 字符串统一经 `tools/JsonArgs.kt` 的 `jsonUnescape` 处理。
- **`python_run`（Chaquopy）**：通过 `PythonEngine` 接口隔离单测；单 worker 串行执行；`Python.start()` 延迟到首次执行。
- **`/shared` 共享存储（SAF）**：通过 `DocNode` 可测缝覆盖遍历与路径校验策略；`sharedSegments()` 逐段拒绝 `..` 与控制字符；每次调用实时校验持久化 URI 权限。
- **Compose 测试锚点**：所有 UI 锚点统一登记在 `ui/TestTags.kt`，禁止 `adb shell input tap/text` 盲点盲打。
