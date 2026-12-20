#!/usr/bin/env python3
"""Single-Source-of-Truth change classifier for zen_mobile CI and pre-merge-gate.

Implements Baton Pipeline Standard §1.2:
  - Pure docs / non-business paths short-circuit (`skip_quality=true`, `domains=none`)
  - Domain routing: `android`, `appium`, `ci` (CI/classifier changes expand to `all`)
  - Fail-Closed fallback to `all` on unknown paths, empty diff, force-push,
    missing/zero/unresolvable base_sha, or conservative workflow_dispatch.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ALL_DOMAINS = ("android", "appium", "ci")

NON_BUSINESS_PREFIXES = (
    "docs/",
    ".agents/",
    ".claude/",
    ".superpowers/",
    ".baton/",
)

NON_BUSINESS_FILES = frozenset(
    {
        "README.md",
        "AGENTS.md",
        "CLAUDE.md",
        ".gitignore",
        "scripts/wf",
        "scripts/workflow",
    }
)

CI_PREFIXES = (
    ".forgejo/",
    ".github/",
    "deploy/ci/",
    "scripts/ops/",
)

ANDROID_PREFIXES = (
    "app/",
    "gradle/",
)

ANDROID_FILES = frozenset(
    {
        "build.gradle.kts",
        "settings.gradle.kts",
        "gradle.properties",
        "gradlew",
        "gradlew.bat",
        "Makefile",
    }
)

APPIUM_PREFIXES = (
    "tests/appium/",
)

APPIUM_FILES = frozenset(
    {
        "scripts/run-appium-test.sh",
    }
)

_ZERO_SHA_RE = re.compile(r"^0{7,}$")


@dataclass(frozen=True)
class ClassificationResult:
    skip_quality: bool
    fallback: bool
    fallback_reason: str
    domains: tuple[str, ...]
    files_count: int

    def to_outputs(self) -> dict[str, str]:
        domain_set = set(self.domains)
        domains_csv = "none" if not self.domains else ",".join(self.domains)
        return {
            "skip_quality": "true" if self.skip_quality else "false",
            "fallback": "true" if self.fallback else "false",
            "fallback_reason": self.fallback_reason,
            "domains": domains_csv,
            "run_android": "true" if "android" in domain_set else "false",
            "run_appium": "true" if "appium" in domain_set else "false",
            "run_ci": "true" if "ci" in domain_set else "false",
            "files_count": str(self.files_count),
        }


def classify_paths(paths: list[str]) -> ClassificationResult:
    cleaned = []
    for p in paths:
        s = (p or "").strip()
        while s.startswith("./"):
            s = s[2:]
        if s:
            cleaned.append(s)
    if not cleaned:
        return ClassificationResult(
            skip_quality=False,
            fallback=True,
            fallback_reason="empty_diff",
            domains=ALL_DOMAINS,
            files_count=0,
        )

    matched_domains: set[str] = set()
    unknown_paths: list[str] = []

    for path in cleaned:
        # CI / workflow changes always trigger full verification (fail-closed)
        if any(path.startswith(pref) for pref in CI_PREFIXES):
            matched_domains.update(ALL_DOMAINS)
            continue
        if path in ANDROID_FILES or any(path.startswith(pref) for pref in ANDROID_PREFIXES):
            matched_domains.add("android")
            continue
        if path in APPIUM_FILES or any(path.startswith(pref) for pref in APPIUM_PREFIXES):
            matched_domains.add("appium")
            continue
        if path in NON_BUSINESS_FILES or any(path.startswith(pref) for pref in NON_BUSINESS_PREFIXES):
            continue
        unknown_paths.append(path)

    if unknown_paths:
        return ClassificationResult(
            skip_quality=False,
            fallback=True,
            fallback_reason=f"unknown_path:{unknown_paths[0]}",
            domains=ALL_DOMAINS,
            files_count=len(cleaned),
        )

    if not matched_domains:
        return ClassificationResult(
            skip_quality=True,
            fallback=False,
            fallback_reason="",
            domains=(),
            files_count=len(cleaned),
        )

    ordered = tuple(d for d in ALL_DOMAINS if d in matched_domains)
    return ClassificationResult(
        skip_quality=False,
        fallback=False,
        fallback_reason="",
        domains=ordered,
        files_count=len(cleaned),
    )


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        text=True,
        capture_output=True,
        check=False,
    )


def classify_git_range(
    repo_root: Path,
    base_sha: str,
    head_sha: str = "HEAD",
    forced: bool = False,
    mode: str = "auto",
) -> ClassificationResult:
    if mode == "conservative":
        return ClassificationResult(
            skip_quality=False,
            fallback=True,
            fallback_reason="conservative_mode",
            domains=ALL_DOMAINS,
            files_count=0,
        )
    if forced:
        return ClassificationResult(
            skip_quality=False,
            fallback=True,
            fallback_reason="forced_push",
            domains=ALL_DOMAINS,
            files_count=0,
        )
    base = (base_sha or "").strip()
    if not base or _ZERO_SHA_RE.match(base):
        return ClassificationResult(
            skip_quality=False,
            fallback=True,
            fallback_reason="missing_or_zero_base_sha",
            domains=ALL_DOMAINS,
            files_count=0,
        )

    verify_base = _git(repo_root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    if verify_base.returncode != 0:
        return ClassificationResult(
            skip_quality=False,
            fallback=True,
            fallback_reason="unresolvable_base_sha",
            domains=ALL_DOMAINS,
            files_count=0,
        )

    diff = _git(repo_root, "diff", "--name-only", f"{base}...{head_sha}")
    if diff.returncode != 0:
        return ClassificationResult(
            skip_quality=False,
            fallback=True,
            fallback_reason="git_diff_failed",
            domains=ALL_DOMAINS,
            files_count=0,
        )
    files = [line for line in diff.stdout.splitlines() if line.strip()]
    return classify_paths(files)


def write_github_outputs(path: Path, outputs: dict[str, str]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for key, value in outputs.items():
            fh.write(f"{key}={value}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Classify changed files for zen_mobile CI")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--head-sha", default="HEAD")
    parser.add_argument("--forced", action="store_true")
    parser.add_argument("--mode", choices=("auto", "scoped", "conservative"), default="auto")
    parser.add_argument("--github-output", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    result = classify_git_range(
        repo_root=args.repo_root,
        base_sha=args.base_sha,
        head_sha=args.head_sha,
        forced=args.forced,
        mode=args.mode,
    )
    outputs = result.to_outputs()
    if args.github_output:
        write_github_outputs(args.github_output, outputs)

    if args.as_json:
        print(json.dumps(outputs, indent=2))
    else:
        for k, v in outputs.items():
            print(f"{k}={v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
