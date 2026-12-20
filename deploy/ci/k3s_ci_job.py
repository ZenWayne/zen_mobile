#!/usr/bin/env python3
"""Run a Baton Forgejo CI job inside an isolated K3s Job Pod in the vm-ci namespace.

Uses only the Python standard library and `kubectl` (in-cluster ServiceAccount or
ambient kubeconfig). Implements the Baton Pipeline Standard §6.3 K3s Job Pod
contract:
  - No Docker/Podman daemon or Job-level `container:` required on `k3s-local:host`
  - Source injection via `snapshot-loader` initContainer (`kubectl exec -i` tar)
  - Isolated `ci-task` container with `automountServiceAccountToken: false`,
    `enableServiceLinks: false`, `allowPrivilegeEscalation: false`,
    `backoffLimit: 0`, `activeDeadlineSeconds`, `ttlSecondsAfterFinished: 600`
  - Shared cache PVC (`vm-ci-deps-cache` -> `/ci-coordination`)
  - Artifact/log collection via `output-collector` sidecar with grace timeout
  - Guaranteed Job cleanup on exit or SIGTERM/SIGINT
"""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, Callable
import urllib.parse

DEFAULT_NAMESPACE = "vm-ci"
DEFAULT_CACHE_PVC = "vm-ci-deps-cache"
DEFAULT_CACHE_MOUNT = "/ci-coordination"
DEFAULT_TIMEOUT_SECONDS = 1500
DEFAULT_CPU_LIMIT = "4"
DEFAULT_MEMORY_LIMIT = "4Gi"
OUTPUT_COLLECTOR_GRACE_SECONDS = 120
TTL_SECONDS_AFTER_FINISHED = 600

_PROXY_URL_ENV_KEYS = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"})
_BLOCKED_WAITING_REASONS = frozenset(
    {
        "ImagePullBackOff",
        "ErrImagePull",
        "ErrImageNeverPull",
        "InvalidImageName",
        "CreateContainerConfigError",
        "CrashLoopBackOff",
    }
)
_EXCLUDED_SEGMENTS = frozenset(
    {
        ".worktree",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".gradle",
        ".kotlin",
        ".claude",
        ".omo",
        ".sisyphus",
        ".superpowers",
    }
)
_EXCLUDED_TOP_DIRS = frozenset(
    {
        "test-results",
        "target",
        "build",
    }
)
_DNS_LABEL_INVALID_RE = re.compile(r"[^a-z0-9-]+")


class K3sCiJobError(RuntimeError):
    """Raised on K3s CI Job submission, scheduling, or runtime errors."""


def _is_loopback_proxy_url(value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return True
    parsed = urllib.parse.urlsplit(stripped if "://" in stripped else f"http://{stripped}")
    return (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}


def _sanitize_dns_fragment(raw: str) -> str:
    cleaned = _DNS_LABEL_INVALID_RE.sub("-", raw.lower()).strip("-")
    return cleaned or "job"


def build_job_name(job_id: str, suffix: str | None = None) -> str:
    frag = _sanitize_dns_fragment(job_id)[:36].rstrip("-") or "job"
    token = (suffix or secrets.token_hex(4)).lower()
    name = f"zen-mobile-ci-{frag}-{token}"
    return name[:63].rstrip("-")


def _validate_rel_dir(raw: str) -> str:
    norm = raw.strip().replace("\\", "/").strip("/")
    if not norm:
        raise ValueError("collect-dir must not be empty")
    parts = norm.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"invalid relative collect-dir: {raw!r}")
    return norm


def build_wrapped_command(inner_command: str, collect_dirs: list[str] | None = None) -> str:
    collect_lines: list[str] = []
    for rel in collect_dirs or []:
        safe_rel = _validate_rel_dir(rel)
        quoted = json.dumps(safe_rel)
        collect_lines.append(
            f'if [ -d "/workspace/"{quoted} ]; then '
            f'mkdir -p "/ci-output/_extra/"{quoted} && '
            f'cp -a "/workspace/"{quoted}"/." "/ci-output/_extra/"{quoted}"/"; '
            f"fi"
        )
    extra_block = "\n".join(collect_lines)
    if extra_block:
        extra_block += "\n"
    return (
        "set -uo pipefail\n"
        "mkdir -p /workspace/test-results /ci-output\n"
        "code=0\n"
        "bash -euo pipefail <<'__ZEN_MOBILE_CI_INNER_EOF__' || code=$?\n"
        f"{inner_command}\n"
        "__ZEN_MOBILE_CI_INNER_EOF__\n"
        "cp -a /workspace/test-results/. /ci-output/ 2>/dev/null || true\n"
        f"{extra_block}"
        "touch /transfer/task-done 2>/dev/null || true\n"
        'exit "$code"\n'
    )


def build_job_manifest(
    *,
    job_name: str,
    namespace: str,
    job_id: str,
    image: str,
    inner_command: str,
    env_map: dict[str, str] | None = None,
    cache_pvc: str | None = DEFAULT_CACHE_PVC,
    cache_mount: str = DEFAULT_CACHE_MOUNT,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    cpu_limit: str = DEFAULT_CPU_LIMIT,
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    collect_dirs: list[str] | None = None,
) -> dict[str, Any]:
    if not image or not image.strip():
        raise ValueError("image must not be empty")
    if timeout_seconds <= 0:
        raise ValueError(f"timeout_seconds must be > 0, got {timeout_seconds}")

    resolved_env: dict[str, str] = {
        "CI": "true",
        "GIT_TERMINAL_PROMPT": "0",
    }
    for key, value in (env_map or {}).items():
        if key in _PROXY_URL_ENV_KEYS and _is_loopback_proxy_url(value):
            continue
        if value != "":
            resolved_env[key] = value

    env_list = [{"name": k, "value": v} for k, v in sorted(resolved_env.items())]
    security_context: dict[str, Any] = {"allowPrivilegeEscalation": False}

    task_volume_mounts: list[dict[str, Any]] = [
        {"name": "workspace", "mountPath": "/workspace"},
        {"name": "output", "mountPath": "/ci-output"},
        {"name": "transfer", "mountPath": "/transfer"},
    ]
    volumes: list[dict[str, Any]] = [
        {"name": "workspace", "emptyDir": {}},
        {"name": "transfer", "emptyDir": {}},
        {"name": "output", "emptyDir": {}},
    ]

    pvc_name = (cache_pvc or "").strip()
    if pvc_name:
        volumes.append(
            {
                "name": "ci-coordination",
                "persistentVolumeClaim": {"claimName": pvc_name},
            }
        )
        task_volume_mounts.append(
            {"name": "ci-coordination", "mountPath": cache_mount}
        )

    labels = {
        "app.kubernetes.io/managed-by": "baton-ci",
        "ci.baton.internal/job": _sanitize_dns_fragment(job_id)[:63].rstrip("-") or "job",
    }

    wrapped_script = build_wrapped_command(inner_command, collect_dirs=collect_dirs)

    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name,
            "namespace": namespace,
            "labels": labels,
        },
        "spec": {
            "activeDeadlineSeconds": timeout_seconds,
            "backoffLimit": 0,
            "ttlSecondsAfterFinished": TTL_SECONDS_AFTER_FINISHED,
            "template": {
                "metadata": {
                    "labels": labels,
                },
                "spec": {
                    "restartPolicy": "Never",
                    "enableServiceLinks": False,
                    "automountServiceAccountToken": False,
                    "initContainers": [
                        {
                            "name": "snapshot-loader",
                            "image": image,
                            "imagePullPolicy": "IfNotPresent",
                            "command": [
                                "sh",
                                "-ec",
                                "until test -f /transfer/ready; do sleep 1; done",
                            ],
                            "volumeMounts": [
                                {"name": "workspace", "mountPath": "/workspace"},
                                {"name": "transfer", "mountPath": "/transfer"},
                            ],
                            "securityContext": dict(security_context),
                        }
                    ],
                    "containers": [
                        {
                            "name": "ci-task",
                            "image": image,
                            "imagePullPolicy": "IfNotPresent",
                            "workingDir": "/workspace",
                            "command": ["bash", "-c", wrapped_script],
                            "env": env_list,
                            "resources": {
                                "requests": {"cpu": "500m", "memory": "1Gi"},
                                "limits": {"cpu": cpu_limit, "memory": memory_limit},
                            },
                            "securityContext": dict(security_context),
                            "volumeMounts": task_volume_mounts,
                        },
                        {
                            "name": "output-collector",
                            "image": image,
                            "imagePullPolicy": "IfNotPresent",
                            "command": [
                                "sh",
                                "-ec",
                                (
                                    "waited=0; "
                                    "while [ ! -f /transfer/collected ]; do "
                                    "if [ -f /transfer/task-done ]; then "
                                    "waited=$((waited + 1)); "
                                    f'if [ "$waited" -ge {OUTPUT_COLLECTOR_GRACE_SECONDS} ]; then exit 0; fi; '
                                    "fi; "
                                    "sleep 1; "
                                    "done"
                                ),
                            ],
                            "resources": {
                                "requests": {"cpu": "50m", "memory": "64Mi"},
                                "limits": {"cpu": "200m", "memory": "128Mi"},
                            },
                            "securityContext": dict(security_context),
                            "volumeMounts": [
                                {"name": "output", "mountPath": "/ci-output", "readOnly": True},
                                {"name": "transfer", "mountPath": "/transfer"},
                            ],
                        },
                    ],
                    "volumes": volumes,
                },
            },
        },
    }


def _workspace_tar_filter(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    rel = info.name.lstrip("./")
    if not rel:
        return info
    parts = rel.split("/")
    if parts[0] in _EXCLUDED_TOP_DIRS:
        return None
    if any(part in _EXCLUDED_SEGMENTS for part in parts):
        return None
    if rel == "desktop/src-tauri/target" or rel.startswith("desktop/src-tauri/target/"):
        return None
    return info


def create_workspace_tarball(workspace: Path, archive_path: Path) -> None:
    with tarfile.open(archive_path, "w:gz") as tf:
        for entry in sorted(workspace.iterdir(), key=lambda p: p.name):
            if entry.name in _EXCLUDED_TOP_DIRS or entry.name in _EXCLUDED_SEGMENTS:
                continue
            tf.add(entry, arcname=entry.name, filter=_workspace_tar_filter)


def _safe_extract_tar_bytes(raw: bytes, dest_dir: Path) -> None:
    if not raw:
        return
    dest_resolved = dest_dir.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
        for member in tf.getmembers():
            raw_name = member.name
            if raw_name.startswith("/"):
                raise K3sCiJobError(f"unsafe absolute tar entry path: {raw_name!r}")
            name = raw_name
            while name.startswith("./"):
                name = name[2:]
            if not name or name == ".":
                continue
            target = (dest_resolved / name).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise K3sCiJobError(f"unsafe tar entry path: {member.name!r}")
            if member.issym() or member.islnk():
                link_target = (target.parent / member.linkname).resolve()
                if link_target != dest_resolved and dest_resolved not in link_target.parents:
                    raise K3sCiJobError(f"unsafe tar symlink target: {member.name!r} -> {member.linkname!r}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is not None:
                    with src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    if member.mode:
                        os.chmod(target, member.mode & 0o777)


def _kubectl_env() -> dict[str, str]:
    env = dict(os.environ)
    no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
    extra = ["127.0.0.1", "localhost", "10.43.0.1", ".svc", ".cluster.local"]
    parts = [p.strip() for p in no_proxy.split(",") if p.strip()]
    for item in extra:
        if item not in parts:
            parts.append(item)
    joined = ",".join(parts)
    env["NO_PROXY"] = joined
    env["no_proxy"] = joined
    return env


def default_kubectl_runner(
    cmd: list[str],
    *,
    input_text: str | None = None,
    input_bytes: bytes | None = None,
    binary_stdout: bool = False,
) -> subprocess.CompletedProcess[Any]:
    if binary_stdout or input_bytes is not None:
        raw_in = input_bytes if input_bytes is not None else (input_text.encode("utf-8") if input_text is not None else None)
        return subprocess.run(
            cmd,
            input=raw_in,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_kubectl_env(),
            check=False,
        )
    return subprocess.run(
        cmd,
        input=input_text,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_kubectl_env(),
        check=False,
    )


def _stderr_str(res: subprocess.CompletedProcess[Any]) -> str:
    if isinstance(res.stderr, bytes):
        return res.stderr.decode("utf-8", errors="replace").strip()
    return (res.stderr or "").strip()


def _poll_pod_status(
    namespace: str,
    job_name: str,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> tuple[str | None, str]:
    cmd = ["kubectl", "get", "pods", "-n", namespace, "-l", f"job-name={job_name}", "-o", "json"]
    res = runner(cmd)
    if res.returncode != 0:
        raise K3sCiJobError(f"failed to query pods for job {job_name}: {_stderr_str(res)}")
    items = (json.loads(res.stdout or "{}").get("items")) or []
    if not items:
        return None, "pending"
    pod = items[0]
    pod_name = str((pod.get("metadata") or {}).get("name", ""))
    status = pod.get("status") or {}

    for init_cs in status.get("initContainerStatuses") or []:
        if init_cs.get("name") == "snapshot-loader":
            state = init_cs.get("state") or {}
            waiting_reason = (state.get("waiting") or {}).get("reason", "")
            if waiting_reason in _BLOCKED_WAITING_REASONS:
                return pod_name, f"blocked:{waiting_reason}"
            if "terminated" in state:
                init_exit = int(state["terminated"].get("exitCode", 1))
                if init_exit != 0:
                    return pod_name, f"blocked:InitFailed(exit={init_exit})"
            if "running" in state:
                return pod_name, "load"

    for cs in status.get("containerStatuses") or []:
        if cs.get("name") == "ci-task":
            state = cs.get("state") or {}
            waiting_reason = (state.get("waiting") or {}).get("reason", "")
            if waiting_reason in _BLOCKED_WAITING_REASONS:
                return pod_name, f"blocked:{waiting_reason}"
            if "terminated" in state:
                return pod_name, f"exit:{int(state['terminated'].get('exitCode', 1))}"
            if "running" in state:
                return pod_name, "running"

    if status.get("phase") == "Failed":
        reason = status.get("reason") or "unknown"
        return pod_name, f"blocked:PodFailed({reason})"

    return pod_name, "pending"


def _collect_ci_output(
    namespace: str,
    pod_name: str,
    output_dir: Path,
    workspace: Path,
    collect_dirs: list[str],
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> None:
    try:
        res = runner(
            ["kubectl", "exec", pod_name, "-n", namespace, "-c", "output-collector", "--", "tar", "-cf", "-", "-C", "/ci-output", "."],
            binary_stdout=True,
        )
        if res.returncode == 0 and res.stdout:
            _safe_extract_tar_bytes(res.stdout, output_dir)
            extra_root = output_dir / "_extra"
            if extra_root.is_dir():
                for rel in collect_dirs:
                    safe_rel = _validate_rel_dir(rel)
                    src = extra_root / safe_rel
                    if src.is_dir():
                        dst = workspace / safe_rel
                        if dst.exists():
                            shutil.rmtree(dst)
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copytree(src, dst)
                shutil.rmtree(extra_root, ignore_errors=True)
        elif res.returncode != 0:
            print(f"warning: failed to collect /ci-output from {pod_name}: {_stderr_str(res)}", file=sys.stderr, flush=True)
    finally:
        runner(
            ["kubectl", "exec", pod_name, "-n", namespace, "-c", "output-collector", "--", "touch", "/transfer/collected"],
        )


def _delete_job(
    namespace: str,
    job_name: str,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> None:
    res = runner(
        [
            "kubectl",
            "delete",
            "job",
            job_name,
            "-n",
            namespace,
            "--ignore-not-found",
            "--cascade=background",
            "--wait=false",
        ]
    )
    if res.returncode != 0:
        print(f"warning: failed to delete CI job {namespace}/{job_name}: {_stderr_str(res)}", file=sys.stderr, flush=True)


def run_k3s_ci_job(
    *,
    job_id: str,
    image: str,
    workspace: Path,
    output_dir: Path,
    inner_command: str,
    namespace: str = DEFAULT_NAMESPACE,
    cache_pvc: str | None = DEFAULT_CACHE_PVC,
    cache_mount: str = DEFAULT_CACHE_MOUNT,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    cpu_limit: str = DEFAULT_CPU_LIMIT,
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    env_map: dict[str, str] | None = None,
    collect_dirs: list[str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = default_kubectl_runner,
    install_signals: bool = True,
) -> int:
    if not workspace.is_dir():
        raise ValueError(f"workspace directory does not exist: {workspace}")

    output_dir.mkdir(parents=True, exist_ok=True)
    resolved_collect_dirs = [_validate_rel_dir(d) for d in (collect_dirs or [])]
    job_name = build_job_name(job_id)

    manifest = build_job_manifest(
        job_name=job_name,
        namespace=namespace,
        job_id=job_id,
        image=image,
        inner_command=inner_command,
        env_map=env_map,
        cache_pvc=cache_pvc,
        cache_mount=cache_mount,
        timeout_seconds=timeout_seconds,
        cpu_limit=cpu_limit,
        memory_limit=memory_limit,
        collect_dirs=resolved_collect_dirs,
    )

    cancelled_signal: list[int] = []
    log_proc_holder: list[subprocess.Popen[str] | None] = [None]
    prev_handlers: dict[int, Any] = {}
    cleaning_up = False

    def _on_signal(signum: int, _frame: Any) -> None:
        if not cancelled_signal:
            cancelled_signal.append(signum)
        if cleaning_up:
            return
        proc = log_proc_holder[0]
        if proc is not None and proc.poll() is None:
            proc.terminate()
        raise KeyboardInterrupt(f"received signal {signum}")

    if install_signals:
        for sig in (signal.SIGTERM, signal.SIGINT):
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_signal)

    job_created = False
    archive_path: Path | None = None

    try:
        with tempfile.NamedTemporaryFile(prefix=f"{job_name}-", suffix=".tar.gz", delete=False) as tf:
            archive_path = Path(tf.name)
        create_workspace_tarball(workspace, archive_path)

        print(f"[k3s-ci-job] creating Job {namespace}/{job_name} (image={image})", flush=True)
        create_res = runner(["kubectl", "create", "-f", "-"], input_text=json.dumps(manifest))
        if create_res.returncode != 0:
            raise K3sCiJobError(f"failed to create CI Job {job_name}: {_stderr_str(create_res)}")
        job_created = True

        deadline = time.monotonic() + timeout_seconds
        transferred = False
        logs_streamed = False
        log_file_path = output_dir / f"{job_id}.log"

        while time.monotonic() < deadline:
            if cancelled_signal:
                break
            pod_name, state = _poll_pod_status(namespace, job_name, runner)
            if state.startswith("blocked:"):
                raise K3sCiJobError(f"CI Job {namespace}/{job_name} blocked: {state}")

            if state == "load" and pod_name and not transferred:
                print(f"[k3s-ci-job] uploading workspace snapshot to {pod_name}", flush=True)
                exec_res = runner(
                    [
                        "kubectl",
                        "exec",
                        "-i",
                        pod_name,
                        "-n",
                        namespace,
                        "-c",
                        "snapshot-loader",
                        "--",
                        "sh",
                        "-ec",
                        "tar -xzf - -C /workspace && touch /transfer/ready",
                    ],
                    input_bytes=archive_path.read_bytes(),
                )
                if exec_res.returncode != 0:
                    raise K3sCiJobError(f"failed to upload workspace snapshot: {_stderr_str(exec_res)}")
                transferred = True
                continue

            if state == "running" and pod_name and not logs_streamed and log_proc_holder[0] is None:
                logs_cmd = ["kubectl", "logs", "-f", pod_name, "-n", namespace, "-c", "ci-task"]
                proc = subprocess.Popen(
                    logs_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    env=_kubectl_env(),
                )
                log_proc_holder[0] = proc
                with log_file_path.open("w", encoding="utf-8") as log_fp:
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        sys.stdout.write(line)
                        sys.stdout.flush()
                        log_fp.write(line)
                rc_logs = proc.wait()
                log_proc_holder[0] = None
                if rc_logs == 0:
                    logs_streamed = True
                time.sleep(1.0)
                continue

            if state.startswith("exit:"):
                exit_code = int(state.split(":", 1)[1])
                if pod_name:
                    _collect_ci_output(namespace, pod_name, output_dir, workspace, resolved_collect_dirs, runner)
                if not logs_streamed and pod_name:
                    logs_res = runner(["kubectl", "logs", pod_name, "-n", namespace, "-c", "ci-task"])
                    if logs_res.returncode == 0 and logs_res.stdout:
                        sys.stdout.write(logs_res.stdout)
                        sys.stdout.flush()
                        log_file_path.write_text(logs_res.stdout, encoding="utf-8")
                return exit_code

            time.sleep(1.0)

        if cancelled_signal:
            return 128 + cancelled_signal[0]
        raise K3sCiJobError(f"CI Job {namespace}/{job_name} timed out after {timeout_seconds}s")
    except KeyboardInterrupt:
        sig = cancelled_signal[0] if cancelled_signal else signal.SIGINT
        return 128 + sig
    finally:
        cleaning_up = True
        proc = log_proc_holder[0]
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if job_created:
            _delete_job(namespace, job_name, runner)
        if archive_path is not None and archive_path.exists():
            archive_path.unlink(missing_ok=True)
        if install_signals:
            for sig, handler in prev_handlers.items():
                signal.signal(sig, handler)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="k3s_ci_job.py",
        description="Execute a Baton CI job inside an isolated K3s Job Pod in vm-ci.",
    )
    parser.add_argument("--job", required=True, help="Logical job name (e.g. go-test, web-wasm, ops-scripts)")
    parser.add_argument("--image", required=True, help="Container image in local registry (e.g. 127.0.0.1:30500/baton-ci/go-quality:v1)")
    parser.add_argument("--workspace", type=Path, default=Path("."), help="Workspace directory to upload")
    parser.add_argument("--output", type=Path, default=Path("test-results"), help="Directory for collected logs/artifacts")
    cmd_group = parser.add_mutually_exclusive_group(required=True)
    cmd_group.add_argument("--command", help="Shell command string to execute inside ci-task")
    cmd_group.add_argument("--command-file", type=Path, help="Path to shell script to execute inside ci-task")
    parser.add_argument("--namespace", default=os.environ.get("CI_K3S_NAMESPACE", DEFAULT_NAMESPACE))
    parser.add_argument("--cache-pvc", default=os.environ.get("CI_DEPS_CACHE_PVC", DEFAULT_CACHE_PVC))
    parser.add_argument("--cache-mount", default=DEFAULT_CACHE_MOUNT)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--cpu-limit", default=DEFAULT_CPU_LIMIT)
    parser.add_argument("--memory-limit", default=DEFAULT_MEMORY_LIMIT)
    parser.add_argument("--env", action="append", default=[], help="Explicit KEY=VALUE env var to pass into ci-task")
    parser.add_argument("--passthrough-env", action="append", default=[], help="Host env var name to pass into ci-task if non-empty")
    parser.add_argument("--collect-dir", action="append", default=[], help="Relative workspace directory to copy back from ci-task (e.g. web/dist)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command_file is not None:
        inner_command = args.command_file.read_text(encoding="utf-8")
    else:
        inner_command = args.command

    env_map: dict[str, str] = {}
    for proxy_key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy"):
        val = os.environ.get(proxy_key, "")
        if val != "":
            env_map[proxy_key] = val
    for key in args.passthrough_env:
        val = os.environ.get(key, "")
        if val != "":
            env_map[key] = val
    for item in args.env:
        if "=" not in item:
            print(f"error: --env must be KEY=VALUE, got {item!r}", file=sys.stderr)
            return 2
        key, val = item.split("=", 1)
        env_map[key.strip()] = val

    return run_k3s_ci_job(
        job_id=args.job,
        image=args.image,
        workspace=args.workspace.resolve(),
        output_dir=args.output.resolve(),
        inner_command=inner_command,
        namespace=args.namespace,
        cache_pvc=args.cache_pvc or None,
        cache_mount=args.cache_mount,
        timeout_seconds=args.timeout,
        cpu_limit=args.cpu_limit,
        memory_limit=args.memory_limit,
        env_map=env_map,
        collect_dirs=args.collect_dir,
    )


if __name__ == "__main__":
    sys.exit(main())
