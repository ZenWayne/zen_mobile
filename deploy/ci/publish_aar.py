#!/usr/bin/env python3
"""Publish app/libs/agentflow-android.aar to a Forgejo Release and update deploy/ci/agentflow-aar.json."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile

DEFAULT_AAR = Path("app/libs/agentflow-android.aar")
DEFAULT_MANIFEST = Path("deploy/ci/agentflow-aar.json")


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def verify_aar(path: Path) -> None:
    if not path.is_file():
        raise FileNotFoundError(f"AAR not found: {path}")
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        if "classes.jar" not in names or "jni/arm64-v8a/libagentflow_jni.so" not in names:
            raise RuntimeError(f"AAR {path} missing classes.jar or jni/arm64-v8a/libagentflow_jni.so")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish agentflow-android.aar to Forgejo Release")
    parser.add_argument("--aar", type=Path, default=DEFAULT_AAR)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--version", required=True, help="Release version, e.g. 0.1.0")
    parser.add_argument("--repo", default="wayne/zen_mobile")
    parser.add_argument("--server-url", default=os.environ.get("FORGEJO_SERVER_URL", "http://127.0.0.1:3001"))
    parser.add_argument("--token", default=os.environ.get("FORGEJO_TOKEN", ""))
    args = parser.parse_args(argv)

    if not args.token:
        raise SystemExit("FORGEJO_TOKEN is required (env or --token)")

    verify_aar(args.aar)
    sha256 = compute_sha256(args.aar)
    tag = f"aar-{args.version}"
    base = args.server_url.rstrip("/")
    repo = args.repo.strip("/")
    headers = {
        "Authorization": f"token {args.token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    # Find or create release
    release_id = None
    try:
        req = urllib.request.Request(f"{base}/api/v1/repos/{repo}/releases/tags/{tag}", headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            rel = json.loads(resp.read().decode("utf-8"))
            release_id = rel["id"]
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise

    if release_id is None:
        payload = {
            "tag_name": tag,
            "name": f"agentflow-android {args.version}",
            "body": f"SHA256: `{sha256}`",
            "draft": False,
            "prerelease": False,
        }
        req = urllib.request.Request(
            f"{base}/api/v1/repos/{repo}/releases",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            rel = json.loads(resp.read().decode("utf-8"))
            release_id = rel["id"]
            print(f"[publish_aar] created release {tag} (id={release_id})")

    # Delete existing asset with same name if present
    req_list = urllib.request.Request(
        f"{base}/api/v1/repos/{repo}/releases/{release_id}/assets", headers=headers
    )
    with urllib.request.urlopen(req_list, timeout=20) as resp:
        assets = json.loads(resp.read().decode("utf-8"))
    for asset in assets:
        if asset.get("name") == args.aar.name:
            req_del = urllib.request.Request(
                f"{base}/api/v1/repos/{repo}/releases/{release_id}/assets/{asset['id']}",
                headers=headers,
                method="DELETE",
            )
            with urllib.request.urlopen(req_del, timeout=20):
                pass

    # Upload asset via multipart/form-data
    boundary = "----BatonAarUploadBoundary7MA4YWxkTrZu0gW"
    aar_bytes = args.aar.read_bytes()
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="attachment"; filename="{args.aar.name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8") + aar_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    qs = urllib.parse.urlencode({"name": args.aar.name})
    req_up = urllib.request.Request(
        f"{base}/api/v1/repos/{repo}/releases/{release_id}/assets?{qs}",
        data=body,
        headers={
            "Authorization": f"token {args.token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
        method="POST",
    )
    with urllib.request.urlopen(req_up, timeout=120) as resp:
        assert 200 <= resp.getcode() < 300
        print(f"[publish_aar] uploaded {args.aar.name} ({len(aar_bytes)} bytes) to {tag}")

    manifest = {
        "repo": repo,
        "release_tag": tag,
        "version": args.version,
        "filename": args.aar.name,
        "sha256": sha256,
    }
    args.manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"[publish_aar] updated {args.manifest} (sha256={sha256[:12]})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
