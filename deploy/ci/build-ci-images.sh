#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGES_DIR="$SCRIPT_DIR/images"

REGISTRY_PREFIX="${REGISTRY_PREFIX:-127.0.0.1:30500}"
IMAGE_NAME="${IMAGE_NAME:-zen-mobile-ci}"
IMAGE_TAG="${IMAGE_TAG:-v2}"
DO_PUSH=0
DO_VERIFY=0
DRY_RUN=0
INSECURE_REGISTRY="${INSECURE_REGISTRY:-}"

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Build, verify, and optionally push the dedicated zen_mobile Android K3s CI image:
  ${REGISTRY_PREFIX}/${IMAGE_NAME}:${IMAGE_TAG}

Options:
  --registry PREFIX      Registry prefix (default: ${REGISTRY_PREFIX})
  --name NAME            Image repository name (default: ${IMAGE_NAME})
  --tag TAG              Image tag (default: ${IMAGE_TAG})
  --push                 Push built image to registry
  --insecure-registry    Pass --tls-verify=false for podman push (auto-enabled for 127.0.0.1/localhost)
  --verify               Run toolchain smoke test inside built image
  --dry-run              Print commands without executing
  -h, --help             Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --registry) REGISTRY_PREFIX="$2"; shift 2 ;;
    --name) IMAGE_NAME="$2"; shift 2 ;;
    --tag) IMAGE_TAG="$2"; shift 2 ;;
    --push) DO_PUSH=1; shift ;;
    --insecure-registry) INSECURE_REGISTRY="1"; shift ;;
    --verify) DO_VERIFY=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

CONTAINER_CLI="${CONTAINER_CLI:-}"
if [[ -z "$CONTAINER_CLI" ]]; then
  if command -v podman >/dev/null 2>&1; then
    CONTAINER_CLI="podman"
  elif command -v docker >/dev/null 2>&1; then
    CONTAINER_CLI="docker"
  else
    echo "Error: neither podman nor docker found in PATH" >&2
    exit 1
  fi
fi

FULL_IMAGE="${REGISTRY_PREFIX%/}/${IMAGE_NAME}:${IMAGE_TAG}"

if [[ -z "$INSECURE_REGISTRY" ]]; then
  case "$REGISTRY_PREFIX" in
    127.0.0.1:*|localhost:*|*.svc.cluster.local:*|100.*:*) INSECURE_REGISTRY="1" ;;
    *) INSECURE_REGISTRY="0" ;;
  esac
fi

BUILD_ARGS=(
  "$CONTAINER_CLI" build
  -f "$IMAGES_DIR/Dockerfile.android-quality"
  -t "$FULL_IMAGE"
)

if [[ -n "${BUILD_NETWORK:-}" ]]; then
  BUILD_ARGS+=(--network "$BUILD_NETWORK")
elif [[ "${HTTP_PROXY:-}${HTTPS_PROXY:-}${http_proxy:-}${https_proxy:-}" == *127.0.0.1* || "${HTTP_PROXY:-}${HTTPS_PROXY:-}${http_proxy:-}${https_proxy:-}" == *localhost* ]]; then
  BUILD_ARGS+=(--network host)
fi

for proxy_var in HTTP_PROXY HTTPS_PROXY NO_PROXY http_proxy https_proxy no_proxy; do
  if [[ -n "${!proxy_var:-}" ]]; then
    BUILD_ARGS+=(--build-arg "${proxy_var}=${!proxy_var}")
  fi
done

BUILD_ARGS+=("$IMAGES_DIR")

run_cmd() {
  echo "+ $*"
  if [[ "$DRY_RUN" -eq 0 ]]; then
    "$@"
  fi
}

run_cmd "${BUILD_ARGS[@]}"

if [[ "$DO_VERIFY" -eq 1 ]]; then
  run_cmd "$CONTAINER_CLI" run --rm "$FULL_IMAGE" bash -lc '
    set -euo pipefail
    java -version
    pyver="$(python3 --version)"
    echo "python3: $pyver"
    [[ "$pyver" == Python\ 3.14.* ]] || { echo "Expected Python 3.14.x, got $pyver" >&2; exit 1; }
    node --version
    test -d "$ANDROID_HOME/platforms/android-35"
    test -d "$ANDROID_HOME/build-tools/35.0.0"
    echo "android-quality image verification PASSED"
  '
fi

if [[ "$DO_PUSH" -eq 1 ]]; then
  PUSH_ARGS=("$CONTAINER_CLI" push)
  if [[ "$CONTAINER_CLI" == "podman" && "$INSECURE_REGISTRY" == "1" ]]; then
    PUSH_ARGS+=(--tls-verify=false)
  fi
  PUSH_ARGS+=("$FULL_IMAGE")
  run_cmd "${PUSH_ARGS[@]}"
fi
