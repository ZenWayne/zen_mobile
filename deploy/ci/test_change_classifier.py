#!/usr/bin/env python3
"""Unit tests for deploy/ci/change_classifier.py and deploy/ci/fetch_aar.py."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import change_classifier  # noqa: E402
import fetch_aar  # noqa: E402


class ChangeClassifierTest(unittest.TestCase):
    def test_pure_docs_short_circuit(self) -> None:
        res = change_classifier.classify_paths(
            ["docs/dev-rules/build.md", "README.md", "AGENTS.md", ".baton/workflow.yaml"]
        )
        self.assertTrue(res.skip_quality)
        self.assertFalse(res.fallback)
        self.assertEqual(res.domains, ())
        out = res.to_outputs()
        self.assertEqual(out["skip_quality"], "true")
        self.assertEqual(out["domains"], "none")
        self.assertEqual(out["run_android"], "false")

    def test_android_domain_routing(self) -> None:
        res = change_classifier.classify_paths(
            ["app/src/main/java/com/zenwayne/zenagent/MainActivity.kt", "README.md"]
        )
        self.assertFalse(res.skip_quality)
        self.assertFalse(res.fallback)
        self.assertEqual(res.domains, ("android",))

    def test_appium_domain_routing(self) -> None:
        res = change_classifier.classify_paths(["tests/appium/tests/01_smoke.test.js"])
        self.assertFalse(res.skip_quality)
        self.assertEqual(res.domains, ("appium",))

    def test_ci_changes_expand_to_all_domains(self) -> None:
        res = change_classifier.classify_paths([".forgejo/workflows/quality.yml"])
        self.assertFalse(res.skip_quality)
        self.assertEqual(res.domains, change_classifier.ALL_DOMAINS)

    def test_unknown_path_fails_closed(self) -> None:
        res = change_classifier.classify_paths(["unexpected_root_file.bin"])
        self.assertFalse(res.skip_quality)
        self.assertTrue(res.fallback)
        self.assertTrue(res.fallback_reason.startswith("unknown_path:"))
        self.assertEqual(res.domains, change_classifier.ALL_DOMAINS)

    def test_empty_paths_fails_closed(self) -> None:
        res = change_classifier.classify_paths([])
        self.assertTrue(res.fallback)
        self.assertEqual(res.fallback_reason, "empty_diff")
        self.assertEqual(res.domains, change_classifier.ALL_DOMAINS)

    def test_zero_base_sha_fails_closed(self) -> None:
        res = change_classifier.classify_git_range(
            repo_root=Path("."),
            base_sha="0" * 40,
            head_sha="HEAD",
        )
        self.assertTrue(res.fallback)
        self.assertEqual(res.fallback_reason, "missing_or_zero_base_sha")

    def test_forced_push_fails_closed(self) -> None:
        res = change_classifier.classify_git_range(
            repo_root=Path("."),
            base_sha="deadbeef",
            head_sha="HEAD",
            forced=True,
        )
        self.assertTrue(res.fallback)
        self.assertEqual(res.fallback_reason, "forced_push")


class FetchAarTest(unittest.TestCase):
    def _make_fake_aar(self, path: Path) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("classes.jar", b"PK\x03\x04fakejar")
            zf.writestr("jni/arm64-v8a/libagentflow_jni.so", b"\x7fELFfake")
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_restores_from_pvc_cache_and_verifies_sha(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_root = root / "cache"
            fake_aar = root / "src.aar"
            sha = self._make_fake_aar(fake_aar)

            cached = cache_root / sha / "agentflow-android.aar"
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_bytes(fake_aar.read_bytes())

            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "repo": "wayne/zen_mobile",
                        "release_tag": "aar-0.1.0",
                        "version": "0.1.0",
                        "filename": "agentflow-android.aar",
                        "sha256": sha,
                    }
                ),
                encoding="utf-8",
            )
            dest = root / "app" / "libs" / "agentflow-android.aar"
            result = fetch_aar.ensure_aar(manifest, dest, cache_root, server_url="")
            self.assertEqual(result, dest)
            self.assertTrue(dest.is_file())
            self.assertEqual(fetch_aar.compute_sha256(dest), sha)


if __name__ == "__main__":
    unittest.main()
