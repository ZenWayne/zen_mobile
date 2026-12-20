#!/usr/bin/env bash
set -euo pipefail

# Executed inside the isolated K3s Job Pod (127.0.0.1:30500/zen-mobile-ci:v1).
# Expects /workspace (source), /ci-coordination (shared cache PVC), /ci-output (artifact out).

RUN_ANDROID="${CI_RUN_ANDROID:-true}"
RUN_APPIUM="${CI_RUN_APPIUM:-true}"
RUN_CI="${CI_RUN_CI:-true}"

echo "=== zen_mobile K3s CI Quality Task ==="
echo "domains: android=${RUN_ANDROID} appium=${RUN_APPIUM} ci=${RUN_CI}"
java -version
python3 --version
node --version

if [[ "$RUN_CI" == "true" ]]; then
  echo "--- [ci] Running deploy/ci unit tests ---"
  python3 -m unittest discover -s deploy/ci -p 'test_*.py' -v
  bash -n scripts/ops/pre-merge-gate.sh
  bash -n deploy/ci/build-ci-images.sh
  bash -n deploy/ci/run_quality_in_pod.sh
fi

if [[ "$RUN_APPIUM" == "true" ]]; then
  echo "--- [appium] Checking Appium JS syntax and runner script ---"
  bash -n scripts/run-appium-test.sh
  while IFS= read -r jsfile; do
    node --check "$jsfile"
  done < <(find tests/appium -type f -name '*.js' ! -path '*/node_modules/*' | sort)
  echo "[appium] syntax check PASSED"
fi

if [[ "$RUN_ANDROID" == "true" ]]; then
  echo "--- [android] Fetching verified agentflow-android.aar ---"
  python3 deploy/ci/fetch_aar.py

  export GRADLE_USER_HOME="${CI_CACHE_MOUNT:-/ci-coordination}/zen_mobile/gradle"
  mkdir -p "$GRADLE_USER_HOME"
  chmod +x ./gradlew

  GRADLE_PROXY_ARGS=()
  if [[ -n "${HTTPS_PROXY:-${HTTP_PROXY:-}}" ]]; then
    read -r PROXY_HOST PROXY_PORT < <(python3 -c '
import os, urllib.parse
u = urllib.parse.urlsplit(os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or "")
if u.hostname and u.port:
    print(u.hostname, u.port)
')
    if [[ -n "${PROXY_HOST:-}" && -n "${PROXY_PORT:-}" ]]; then
      echo "[android] configuring Gradle proxy ${PROXY_HOST}:${PROXY_PORT}"
      GRADLE_PROXY_ARGS+=(
        "-Dhttp.proxyHost=${PROXY_HOST}"
        "-Dhttp.proxyPort=${PROXY_PORT}"
        "-Dhttps.proxyHost=${PROXY_HOST}"
        "-Dhttps.proxyPort=${PROXY_PORT}"
        "-Dhttp.nonProxyHosts=localhost|127.0.0.1|*.svc|*.cluster.local|100.121.231.24"
      )
      export GRADLE_OPTS="${GRADLE_OPTS:-} -Dhttp.proxyHost=${PROXY_HOST} -Dhttp.proxyPort=${PROXY_PORT} -Dhttps.proxyHost=${PROXY_HOST} -Dhttps.proxyPort=${PROXY_PORT}"
    fi
  fi

  GRADLE_CMD="./gradlew"
  if command -v gradle >/dev/null 2>&1; then
    GRADLE_CMD="gradle"
  fi

  echo "--- [android] Running :app:testDebugUnitTest and :app:assembleDebug (${GRADLE_CMD}) ---"
  "${GRADLE_CMD}" --no-daemon --console=plain --stacktrace "${GRADLE_PROXY_ARGS[@]}" :app:testDebugUnitTest :app:assembleDebug

  if [[ -d "app/build/test-results/testDebugUnitTest" ]]; then
    mkdir -p /ci-output/junit
    cp -a app/build/test-results/testDebugUnitTest/. /ci-output/junit/
  fi
  ls -lh app/build/outputs/apk/debug/app-debug.apk
fi

echo "=== zen_mobile K3s CI Quality Task PASSED ==="
