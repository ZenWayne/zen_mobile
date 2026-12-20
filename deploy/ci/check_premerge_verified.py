#!/usr/bin/env python3
"""Verify whether HEAD's Git Tree SHA was already validated by Baton pre-merge gate.

Standard library only so it runs directly in lightweight CI containers and on hosts.
Implements Baton Pipeline Standard §2.2:
  1. Enabled strictly for `push` events targeting `refs/heads/<default_branch>` (default: `main`).
  2. Resolves `HEAD^{tree}` locally and queries the exact remote ref:
       `refs/ci-verified/<suite>/<tree_sha>`
     via `git ls-remote` with `GIT_TERMINAL_PROMPT=0` and a bounded timeout.
  3. Fail-closed on every error condition (non-push, non-default branch, invalid inputs,
     unresolved tree SHA, timeout, network/auth failure, unexpected ls-remote output),
     returning `premerge_verified=false` so CI falls back to full classification & testing.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

HEX_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
SUITE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
URL_CREDENTIAL_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/@\s]+)@")
DEFAULT_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class VerificationResult:
    premerge_verified: bool
    reason: str
    suite: str
    remote: str
    event_name: str
    ref: str
    default_branch: str
    tree_sha: str = ""
    verified_ref: str = ""
    matched_oid: str = ""
    error_detail: str = ""

    def to_github_outputs(self) -> dict[str, str]:
        return {
            "premerge_verified": "true" if self.premerge_verified else "false",
            "reason": self.reason,
            "tree_sha": self.tree_sha,
            "verified_ref": self.verified_ref,
            "matched_oid": self.matched_oid,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "premerge_verified": self.premerge_verified,
            "reason": self.reason,
            "suite": self.suite,
            "remote": self.remote,
            "event_name": self.event_name,
            "ref": self.ref,
            "default_branch": self.default_branch,
            "tree_sha": self.tree_sha,
            "verified_ref": self.verified_ref,
            "matched_oid": self.matched_oid,
            "error_detail": self.error_detail,
        }


def _redact_url_credentials(value: str) -> str:
    return URL_CREDENTIAL_RE.sub(r"\1***@", value)


def _sanitize_single_line(value: str) -> str:
    return _redact_url_credentials(value.replace("\r", " ").replace("\n", " ").strip())


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _is_safe_suite(suite: str) -> bool:
    if not suite or ".." in suite:
        return False
    return bool(SUITE_NAME_RE.fullmatch(suite))


def _is_safe_git_arg(value: str) -> bool:
    return (
        bool(value)
        and not value.startswith("-")
        and "\n" not in value
        and "\r" not in value
        and "\x00" not in value
    )


def _resolve_tree_sha(repo_root: str | Path, head_sha: str, timeout: float) -> tuple[str | None, str]:
    if not _is_safe_git_arg(head_sha):
        return None, f"invalid head ref: {head_sha!r}"
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", f"{head_sha}^{{tree}}"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_git_env(),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"git rev-parse timed out after {timeout}s"
    except OSError as exc:
        return None, f"git rev-parse failed to execute: {exc}"

    if proc.returncode != 0:
        detail = _sanitize_single_line(proc.stderr or proc.stdout)
        return None, detail or f"git rev-parse exited with status {proc.returncode}"

    tree_sha = proc.stdout.strip().lower()
    if not HEX_SHA_RE.fullmatch(tree_sha):
        return None, f"unexpected tree SHA format: {tree_sha!r}"
    return tree_sha, ""


def _parse_ls_remote_exact_match(stdout: str, verified_ref: str) -> str | None:
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2:
            parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        oid, refname = parts[0].strip().lower(), parts[1].strip()
        if refname == verified_ref and HEX_SHA_RE.fullmatch(oid):
            return oid
    return None


def verify_premerge_tree(
    *,
    repo_root: str | Path = ".",
    head_sha: str = "HEAD",
    suite: str = "quality",
    remote: str = "origin",
    event_name: str = "",
    ref: str = "",
    default_branch: str = "main",
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> VerificationResult:
    suite = suite.strip()
    remote = remote.strip()
    head_sha = head_sha.strip()
    event_name = event_name.strip()
    ref = ref.strip()
    default_branch = default_branch.strip()

    safe_remote = _redact_url_credentials(remote)

    def _fail(reason: str, *, tree_sha: str = "", verified_ref: str = "", error_detail: str = "") -> VerificationResult:
        return VerificationResult(
            premerge_verified=False,
            reason=reason,
            suite=suite,
            remote=safe_remote,
            event_name=event_name,
            ref=ref,
            default_branch=default_branch,
            tree_sha=tree_sha,
            verified_ref=verified_ref,
            error_detail=_sanitize_single_line(error_detail),
        )

    if not math.isfinite(timeout) or timeout <= 0:
        return _fail("invalid_timeout", error_detail=f"timeout must be finite and > 0, got {timeout}")
    if not _is_safe_suite(suite):
        return _fail("invalid_suite", error_detail=f"invalid suite name: {suite!r}")
    if not _is_safe_git_arg(remote):
        return _fail("invalid_remote", error_detail=f"invalid remote name: {remote!r}")
    if not _is_safe_git_arg(default_branch) or ".." in default_branch:
        return _fail("invalid_default_branch", error_detail=f"invalid default branch: {default_branch!r}")

    if event_name != "push":
        return _fail("event_not_push")

    expected_ref = f"refs/heads/{default_branch}"
    if ref != expected_ref:
        return _fail("ref_not_default_branch")

    tree_sha, tree_err = _resolve_tree_sha(repo_root, head_sha, timeout)
    if not tree_sha:
        return _fail("tree_sha_unresolved", error_detail=tree_err)

    verified_ref = f"refs/ci-verified/{suite}/{tree_sha}"

    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "ls-remote", "--", remote, verified_ref],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_git_env(),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _fail(
            "ls_remote_timeout",
            tree_sha=tree_sha,
            verified_ref=verified_ref,
            error_detail=f"git ls-remote timed out after {timeout}s",
        )
    except OSError as exc:
        return _fail(
            "ls_remote_error",
            tree_sha=tree_sha,
            verified_ref=verified_ref,
            error_detail=f"git ls-remote failed to execute: {exc}",
        )

    if proc.returncode != 0:
        detail = _sanitize_single_line(proc.stderr or proc.stdout)
        return _fail(
            "ls_remote_error",
            tree_sha=tree_sha,
            verified_ref=verified_ref,
            error_detail=detail or f"git ls-remote exited with status {proc.returncode}",
        )

    matched_oid = _parse_ls_remote_exact_match(proc.stdout, verified_ref)
    if not matched_oid:
        return _fail(
            "not_found",
            tree_sha=tree_sha,
            verified_ref=verified_ref,
        )

    return VerificationResult(
        premerge_verified=True,
        reason="verified",
        suite=suite,
        remote=safe_remote,
        event_name=event_name,
        ref=ref,
        default_branch=default_branch,
        tree_sha=tree_sha,
        verified_ref=verified_ref,
        matched_oid=matched_oid,
    )


def write_github_output(path: str | Path, outputs: dict[str, str]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        for key, value in outputs.items():
            fh.write(f"{key}={_sanitize_single_line(value)}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check whether HEAD^{tree} has a pre-merge verified ref on the remote."
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the git repository root (default: current directory).",
    )
    parser.add_argument(
        "--head-sha",
        default="HEAD",
        help="Commit SHA or ref whose tree SHA is checked (default: HEAD).",
    )
    parser.add_argument(
        "--suite",
        default="quality",
        help="CI suite namespace under refs/ci-verified/<suite>/<tree_sha> (default: quality).",
    )
    parser.add_argument(
        "--remote",
        default="origin",
        help="Git remote name or URL to query via git ls-remote (default: origin).",
    )
    parser.add_argument(
        "--event-name",
        default=None,
        help="CI event name (defaults to GITHUB_EVENT_NAME env var).",
    )
    parser.add_argument(
        "--ref",
        default=None,
        help="CI git ref (defaults to GITHUB_REF env var).",
    )
    parser.add_argument(
        "--default-branch",
        default="main",
        help="Default branch name allowed to short-circuit (default: main).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Subprocess timeout in seconds for git commands (default: {DEFAULT_TIMEOUT_SECONDS}).",
    )
    parser.add_argument(
        "--github-output",
        default="",
        help="Path to GITHUB_OUTPUT file to append key=value outputs.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output to stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    event_name = (
        args.event_name
        if args.event_name is not None
        else os.environ.get("GITHUB_EVENT_NAME", "")
    )
    ref = (
        args.ref
        if args.ref is not None
        else os.environ.get("GITHUB_REF", "")
    )

    result = verify_premerge_tree(
        repo_root=args.repo_root,
        head_sha=args.head_sha,
        suite=args.suite,
        remote=args.remote,
        event_name=event_name,
        ref=ref,
        default_branch=args.default_branch,
        timeout=args.timeout,
    )

    if args.github_output:
        write_github_output(args.github_output, result.to_github_outputs())

    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        for key, value in result.to_github_outputs().items():
            print(f"{key}={value}")
        if result.error_detail:
            print(f"detail={result.error_detail}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
