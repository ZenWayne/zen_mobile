#!/usr/bin/env bash
set -euo pipefail

# Baton pre-merge quality gate (hooks.pre_merge) for zen_mobile.
# Verifies exact BATON_HEAD_SHA (or current clean worktree) via isolated K3s Job Pod
# in vm-ci namespace, then publishes refs/ci-verified/quality/<tree_sha> on clean pass.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(git -C "$SCRIPT_DIR/../.." rev-parse --show-toplevel 2>/dev/null || (cd "$SCRIPT_DIR/../.." && pwd))"

export GIT_TERMINAL_PROMPT=0

log_info() { printf '[pre-merge-gate] %s\n' "$*"; }
log_warn() { printf '[pre-merge-gate] WARN: %s\n' "$*" >&2; }
log_err()  { printf '[pre-merge-gate] ERROR: %s\n' "$*" >&2; }

TARGET_DIR="$REPO_ROOT"
if [[ -n "${BATON_WORKTREE_PATH:-}" && -d "${BATON_WORKTREE_PATH}" ]]; then
  TARGET_DIR="$(cd "${BATON_WORKTREE_PATH}" && pwd)"
elif [[ -n "${BATON_WORKTREE:-}" && -d "${BATON_WORKTREE}" ]]; then
  TARGET_DIR="$(cd "${BATON_WORKTREE}" && pwd)"
fi

HEAD_SHA="${BATON_HEAD_SHA:-}"
HEAD_SHA="${HEAD_SHA#"${HEAD_SHA%%[![:space:]]*}"}"
HEAD_SHA="${HEAD_SHA%"${HEAD_SHA##*[![:space:]]}"}"

TMP_WORKTREE=""
OUT_TMP_DIR=""
GIT_REPO="$REPO_ROOT"
if git -C "$TARGET_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  GIT_REPO="$TARGET_DIR"
fi

cleanup() {
  if [[ -n "$OUT_TMP_DIR" && -d "$OUT_TMP_DIR" ]]; then
    rm -rf "$OUT_TMP_DIR" >/dev/null 2>&1 || true
  fi
  if [[ -n "$TMP_WORKTREE" ]]; then
    git -C "$GIT_REPO" worktree remove --force "$TMP_WORKTREE" >/dev/null 2>&1 || true
    rm -rf "$TMP_WORKTREE" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

RUN_DIR="$TARGET_DIR"
WORKTREE_IS_CLEAN=0
if [[ -z "$(git -C "$TARGET_DIR" status --porcelain --untracked-files=normal 2>/dev/null || true)" ]]; then
  WORKTREE_IS_CLEAN=1
fi

if [[ -n "$HEAD_SHA" ]]; then
  CURRENT_HEAD="$(git -C "$TARGET_DIR" rev-parse --verify HEAD 2>/dev/null || true)"
  if [[ "$CURRENT_HEAD" != "$HEAD_SHA" || "$WORKTREE_IS_CLEAN" -ne 1 ]]; then
    TMP_WORKTREE="$(mktemp -d /tmp/zen-mobile-premerge-XXXXXX)"
    log_info "Checking out exact BATON_HEAD_SHA=${HEAD_SHA} into temporary detached worktree"
    git -C "$GIT_REPO" worktree add --detach "$TMP_WORKTREE" "$HEAD_SHA" >/dev/null
    RUN_DIR="$TMP_WORKTREE"
    WORKTREE_IS_CLEAN=1
  fi
fi

BASE_SHA="${BATON_BASE_SHA:-}"
if [[ -z "$BASE_SHA" ]]; then
  BASE_SHA="$(git -C "$RUN_DIR" merge-base origin/main HEAD 2>/dev/null || git -C "$RUN_DIR" merge-base main HEAD 2>/dev/null || true)"
fi

log_info "Running git diff --check in ${RUN_DIR}"
git -C "$RUN_DIR" diff --check

CLASSIFY_JSON="$(python3 "${RUN_DIR}/deploy/ci/change_classifier.py" \
  --repo-root "$RUN_DIR" \
  --base-sha "$BASE_SHA" \
  --head-sha HEAD \
  --json)"

SKIP_QUALITY="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["skip_quality"])' "$CLASSIFY_JSON")"
RUN_ANDROID="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["run_android"])' "$CLASSIFY_JSON")"
RUN_APPIUM="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["run_appium"])' "$CLASSIFY_JSON")"
RUN_CI="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["run_ci"])' "$CLASSIFY_JSON")"
DOMAINS="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["domains"])' "$CLASSIFY_JSON")"

log_info "Classification: skip_quality=${SKIP_QUALITY} domains=${DOMAINS}"

if [[ "$SKIP_QUALITY" != "true" ]]; then
  OUT_TMP_DIR="$(mktemp -d /tmp/zen-mobile-premerge-out-XXXXXX)"
  CI_IMAGE="${CI_IMAGE_ANDROID:-127.0.0.1:30500/zen-mobile-ci:v2}"
  CI_PVC="${CI_DEPS_CACHE_PVC:-vm-ci-deps-cache}"

  export CI_RUN_ANDROID="$RUN_ANDROID"
  export CI_RUN_APPIUM="$RUN_APPIUM"
  export CI_RUN_CI="$RUN_CI"
  export FORGEJO_SERVER_URL="${FORGEJO_SERVER_URL:-http://forgejo.vm-forgejo.svc.cluster.local:3000}"

  POD_PROXY_ARGS=()
  CI_POD_PROXY="${CI_POD_PROXY:-http://10.42.0.1:10809}"
  CI_POD_NO_PROXY="${CI_POD_NO_PROXY:-localhost,127.0.0.1,.svc,.cluster.local,10.42.0.0/16,10.43.0.0/16,100.121.231.24}"
  if [[ -n "$CI_POD_PROXY" ]]; then
    POD_PROXY_ARGS+=(
      --env "HTTP_PROXY=${CI_POD_PROXY}"
      --env "HTTPS_PROXY=${CI_POD_PROXY}"
      --env "http_proxy=${CI_POD_PROXY}"
      --env "https_proxy=${CI_POD_PROXY}"
      --env "NO_PROXY=${CI_POD_NO_PROXY}"
      --env "no_proxy=${CI_POD_NO_PROXY}"
    )
  fi

  python3 "${RUN_DIR}/deploy/ci/k3s_ci_job.py" \
    --job pre-merge-quality \
    --image "$CI_IMAGE" \
    --workspace "$RUN_DIR" \
    --output "$OUT_TMP_DIR" \
    --namespace vm-ci \
    --cache-pvc "$CI_PVC" \
    --cache-mount /ci-coordination \
    --timeout 1500 \
    --cpu-limit 4 \
    --memory-limit 4Gi \
    "${POD_PROXY_ARGS[@]}" \
    --passthrough-env FORGEJO_TOKEN \
    --passthrough-env FORGEJO_SERVER_URL \
    --passthrough-env CI_RUN_ANDROID \
    --passthrough-env CI_RUN_APPIUM \
    --passthrough-env CI_RUN_CI \
    --command-file "${RUN_DIR}/deploy/ci/run_quality_in_pod.sh"
fi

# Publish refs/ci-verified/quality/<tree_sha> when verified on a clean commit (non-blocking)
if [[ "$WORKTREE_IS_CLEAN" -eq 1 ]] && git -C "$GIT_REPO" remote get-url forgejo >/dev/null 2>&1; then
  TREE_SHA="$(git -C "$RUN_DIR" rev-parse --verify 'HEAD^{tree}' | tr '[:upper:]' '[:lower:]')"
  VERIFIED_REF="refs/ci-verified/quality/${TREE_SHA}"
  if ! push_out="$(timeout 15s git -C "$RUN_DIR" push --no-verify forgejo "+HEAD:${VERIFIED_REF}" 2>&1)"; then
    safe_out="$(printf '%s' "$push_out" | sed -E 's#([A-Za-z][A-Za-z0-9+.-]*://)[^/@[:space:]]+@#\1***@#g')"
    log_warn "Failed to publish ${VERIFIED_REF} (non-blocking): ${safe_out}"
  else
    log_info "Published ${VERIFIED_REF} to forgejo"
  fi
fi

log_info "pre-merge-gate PASSED"
