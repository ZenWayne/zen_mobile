# 构建、测试与 CI 规范

本文件承接根 [`AGENTS.md`](../../AGENTS.md) 中的 `docs/dev-rules/build.md` 虚接口，定义 `zen_mobile` 的构建约束、AAR 依赖治理与 K3s Forgejo CI 流水线规范。

## 1. 工具链与构建约束

- **工具链**：Gradle 8.13（wrapper 锁定）、AGP 8.7.3、Kotlin 2.0.21、Compose BOM 2024.12.01、JDK 17；`compileSdk = 35` / `minSdk = 26` / `targetSdk = 35`；仅 `arm64-v8a`。
- **Chaquopy 17.0.0 约束**：
  - 构建环境必须具备与 `app/build.gradle.kts` 中 `chaquopy.defaultConfig.version = "3.14"` 同主次版本的 `python3`（3.14）。
  - 必须关闭 Gradle Configuration Cache（`gradle.properties` 已固定 `org.gradle.configuration-cache=false`）。
- **K3s 专用 CI 镜像**：`127.0.0.1:30500/zen-mobile-ci:v2`（Dockerfile 见 [`deploy/ci/images/Dockerfile.android-quality`](../../deploy/ci/images/Dockerfile.android-quality)），预装 OpenJDK 17、Gradle 8.13、Android SDK API 35、Build Tools 35.0.0、Python 3.14 与 Node.js 20。

## 2. `agentflow-android.aar` 制品治理

`app/libs/agentflow-android.aar` 为 `zen` 仓库产出的原生推理 AAR（git-ignored），但 `app/src/main/` 与 `app/src/test/` 均直接引用 `agentflow.dsl.*`。

- CI 锁定清单位于 [`deploy/ci/agentflow-aar.json`](../../deploy/ci/agentflow-aar.json)（记录版本号、SHA256 与 Forgejo Release 资产路径）。
- K3s `Job` Pod 运行 [`deploy/ci/fetch_aar.py`](../../deploy/ci/fetch_aar.py) 自动拉取并校验 SHA256，复用共享缓存 PVC `/ci-coordination/zen_mobile/aar/<sha256>/agentflow-android.aar`。
- 更新 AAR 时，先确认解包后的 `.so` 为 `ARM aarch64`（防 x86-64 误打），再更新 Forgejo Release 资产（或缓存）与 `deploy/ci/agentflow-aar.json`。

## 3. K3s 原生 CI 管线与双远端同步（Option A）

- **单远端/双远端拓扑**：GitHub (`origin`) 为 PR 与代码主仓，Forgejo (`forgejo`, `wayne/zen_mobile`) 为 CI 镜像仓；主干合入由 `.github/workflows/sync-main-to-forgejo.yml` 自动同步并检查 `refs/ci-verified/quality/<tree_sha>`（命中零多余 Action 秒级标绿，未命中 Fail-Closed 派发 `quality.yml`）。
- **K3s 隔离执行**：`.forgejo/workflows/quality.yml` 与 `scripts/ops/pre-merge-gate.sh` 统一通过 [`deploy/ci/k3s_ci_job.py`](../../deploy/ci/k3s_ci_job.py) 在 `vm-ci` 命名空间拉起一次性隔离 `Job` Pod（严禁使用 Job 级 `container:` 或 Docker/Podman socket）。
- **变更分类器（SSOT）**：[`deploy/ci/change_classifier.py`](../../deploy/ci/change_classifier.py) 统一决定纯文档短路与 `android`/`appium`/`ci` 域路由，未知路径一律 Fail-Closed 回退全量。
- **本地验证入口**：
  - 合并前门禁（通过 K3s 隔离 Pod）：`bash scripts/ops/pre-merge-gate.sh`
  - CI 脚本单元测试：`python3 -m unittest discover -s deploy/ci -p 'test_*.py' -v`
  - 镜像构建与自检：`bash deploy/ci/build-ci-images.sh --push --verify`
  - 工作流脚手架自检：`baton workflow sync --check --json`
