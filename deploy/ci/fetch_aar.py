#!/usr/bin/env python3
"""Fetch and verify app/libs/agentflow-android.aar for CI builds.

Resolution order (all verified against pinned SHA256 in deploy/ci/agentflow-aar.json):
  1. Existing destination file (app/libs/agentflow-android.aar)
  2. Shared PVC cache (/ci-coordination/zen_mobile/aar/<sha256>/agentflow-android.aar)
  3. Forgejo Release asset (requires repo read access via FORGEJO_TOKEN / GITHUB_TOKEN)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile

DEFAULT_MANIFEST = Path("deploy/ci/agentflow-aar.json")
DEFAULT_DEST = Path("app/libs/agentflow-android.aar")
DEFAULT_CACHE_ROOT = Path("/ci-coordination/zen_mobile/aar")


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def verify_aar_structure(path: Path) -> None:
    """Verify the AAR is a valid zip archive containing classes.jar and arm64-v8a JNI."""
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        if "classes.jar" not in names:
            raise RuntimeError(f"AAR missing classes.jar: {path}")
        if "jni/arm64-v8a/libagentflow_jni.so" not in names:
            raise RuntimeError(f"AAR missing jni/arm64-v8a/libagentflow_jni.so: {path}")


def verify_file(path: Path, expected_sha256: str) -> bool:
    if not path.is_file():
        return False
    actual = compute_sha256(path)
    if actual != expected_sha256.lower():
        return False
    verify_aar_structure(path)
    return True


def _download_from_forgejo_release(
    manifest: dict[str, str],
    server_url: str,
    token: str,
    dest_tmp: Path,
) -> None:
    repo = manifest["repo"].strip("/")
    tag = manifest["release_tag"]
    filename = manifest["filename"]
    base = server_url.rstrip("/")

    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"token {token}"

    rel_url = f"{base}/api/v1/repos/{repo}/releases/tags/{tag}"
    req = urllib.request.Request(rel_url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        release = json.loads(resp.read().decode("utf-8"))

    assets = release.get("assets") or []
    asset = next((a for a in assets if a.get("name") == filename), None)
    if not asset or not asset.get("browser_download_url"):
        raise RuntimeError(f"Release {tag} on {repo} has no asset named {filename}")

    dl_url = asset["browser_download_url"]
    # Rewrite external host to in-cluster/configured server_url if needed
    if base.startswith("http://forgejo.") or base.startswith("http://127.0.0.1:"):
        idx = dl_url.find("/attachments/")
        if idx == -1:
            idx = dl_url.find(f"/{repo}/releases/download/")
        if idx != -1:
            dl_url = base + dl_url[idx:]

    dl_headers = {}
    if token:
        dl_headers["Authorization"] = f"token {token}"
    req_dl = urllib.request.Request(dl_url, headers=dl_headers)
    with urllib.request.urlopen(req_dl, timeout=120) as resp, dest_tmp.open("wb") as out:
        shutil.copyfileobj(resp, out)


def ensure_aar(
    manifest_path: Path,
    dest_path: Path,
    cache_root: Path,
    server_url: str = "",
    token: str = "",
) -> Path:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_sha256 = manifest["sha256"].strip().lower()
    filename = manifest["filename"]

    if verify_file(dest_path, expected_sha256):
        print(f"[fetch_aar] verified existing {dest_path} (sha256={expected_sha256[:12]})")
        return dest_path

    cache_path = cache_root / expected_sha256 / filename
    if verify_file(cache_path, expected_sha256):
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cache_path, dest_path)
        print(f"[fetch_aar] restored from PVC cache {cache_path} -> {dest_path}")
        return dest_path

    if not server_url:
        raise RuntimeError(
            f"AAR not found at {dest_path} or cache {cache_path}, and FORGEJO_SERVER_URL is not set."
        )

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest_path.parent, delete=False, suffix=".aar.tmp") as tf:
        tmp_path = Path(tf.name)
    try:
        print(f"[fetch_aar] downloading {manifest['release_tag']}/{filename} from {server_url} ...")
        _download_from_forgejo_release(manifest, server_url, token, tmp_path)
        actual = compute_sha256(tmp_path)
        if actual != expected_sha256:
            raise RuntimeError(
                f"Downloaded AAR SHA256 mismatch: expected {expected_sha256}, got {actual}"
            )
        verify_aar_structure(tmp_path)
        tmp_path.replace(dest_path)
        # Best-effort populate shared PVC cache
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_tmp = cache_path.with_suffix(".tmp")
            shutil.copy2(dest_path, cache_tmp)
            cache_tmp.replace(cache_path)
        except OSError as exc:
            print(f"[fetch_aar] WARN: could not populate cache {cache_path}: {exc}", file=sys.stderr)
        print(f"[fetch_aar] downloaded and verified {dest_path} (sha256={expected_sha256[:12]})")
        return dest_path
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch and verify agentflow-android.aar")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    parser.add_argument("--cache-root", type=Path, default=DEFAULT_CACHE_ROOT)
    parser.add_argument(
        "--server-url",
        default=os.environ.get("FORGEJO_SERVER_URL", "http://forgejo.vm-forgejo.svc.cluster.local:3000"),
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("FORGEJO_TOKEN") or os.environ.get("GITHUB_TOKEN") or "",
    )
    args = parser.parse_args(argv)
    ensure_aar(
        manifest_path=args.manifest,
        dest_path=args.dest,
        cache_root=args.cache_root,
        server_url=args.server_url,
        token=args.token,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
