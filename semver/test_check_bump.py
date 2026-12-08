"""Unit tests for maskservice/.github/semver/check_bump.py."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_bump  # noqa: E402


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def _init_repo(tmp: Path, *, policy: dict | None = None) -> Path:
    root = tmp / "repo"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "src").mkdir()
    (root / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (root / "README.md").write_text("# Test\n", encoding="utf-8")
    (root / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    (root / "package.json").write_text('{"name": "app", "version": "1.0.0"}\n', encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "app"\ndynamic = ["version"]\n\n[tool.setuptools.dynamic]\nversion = {file = "VERSION"}\n',
        encoding="utf-8",
    )
    if policy is not None:
        (root / ".governance").mkdir()
        (root / ".governance" / "semver-policy.json").write_text(json.dumps(policy, indent=2), encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "init")
    return root


class TestCheckBump(unittest.TestCase):
    def _policy(self) -> dict:
        return {
            "schema": "wellmanifest.semver/bump-policy/v1",
            "version": "0.2.0",
            "authority": "none",
            "effect_model": "read-only-conformance",
            "enforcement": "enforce",
            "primary_version_file": "VERSION",
            "default_bump": "patch",
            "require_changelog": False,
            "synchronized_files": [
                {"path": "pyproject.toml", "format": "toml-project"},
                {"path": "package.json", "format": "json-version"},
            ],
            "material_paths": ["src/**"],
            "non_material_paths": ["README.md", "docs/**", ".governance/**"],
        }

    def test_material_change_requires_bump_and_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _init_repo(Path(td), policy=self._policy())
            _git(root, "checkout", "-b", "ticket/001-feat")
            (root / "src" / "main.py").write_text("x = 2\n", encoding="utf-8")
            _git(root, "add", "src/main.py")
            _git(root, "commit", "-m", "feat: change x")

            fail_res = check_bump.check_bump_against_base(root, base="main", head="HEAD")
            self.assertFalse(fail_res["ok"])
            self.assertTrue(any(f["code"] == "SEMVER-025" for f in fail_res["findings"]))

            bump_res = check_bump.apply_bump(root, part="patch")
            self.assertTrue(bump_res["ok"])
            self.assertEqual(bump_res["new_version"], "1.0.1")
            self.assertIn("pyproject.toml", bump_res["skipped_dynamic_files"])
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "chore: bump")

            pass_res = check_bump.check_bump_against_base(root, base="main", head="HEAD")
            self.assertTrue(pass_res["ok"])
            self.assertEqual(pass_res["findings"], [])

            # Drift in package.json fails SEMVER-026
            (root / "package.json").write_text('{"name": "app", "version": "1.0.0"}\n', encoding="utf-8")
            _git(root, "add", "package.json")
            _git(root, "commit", "-m", "bad drift")
            drift_res = check_bump.check_bump_against_base(root, base="main", head="HEAD")
            self.assertFalse(drift_res["ok"])
            self.assertTrue(any(f["code"] == "SEMVER-026" for f in drift_res["findings"]))

    def test_non_material_change_and_staged_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _init_repo(Path(td), policy=self._policy())
            _git(root, "checkout", "-b", "ticket/002-docs")
            (root / "README.md").write_text("# Updated\n", encoding="utf-8")
            _git(root, "add", "README.md")
            _git(root, "commit", "-m", "docs: readme")
            res = check_bump.check_bump_against_base(root, base="main", head="HEAD")
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "skipped_non_material")

            (root / "src" / "main.py").write_text("x = 3\n", encoding="utf-8")
            _git(root, "add", "src/main.py")
            staged_fail = check_bump.check_bump_against_base(root, staged=True)
            self.assertFalse(staged_fail["ok"])

            check_bump.apply_bump(root, part="minor")
            _git(root, "add", "VERSION", "package.json")
            staged_pass = check_bump.check_bump_against_base(root, staged=True)
            self.assertTrue(staged_pass["ok"])

    def test_worktree_head_resolves_merge_base_against_head(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _init_repo(Path(td), policy=self._policy())
            _git(root, "checkout", "-b", "ticket/003-worktree-mode")
            (root / "src" / "main.py").write_text("x = 99\n", encoding="utf-8")

            fail_res = check_bump.check_bump_against_base(root, base="main", head="WORKTREE")
            self.assertFalse(fail_res["ok"])
            self.assertTrue(any(f["code"] == "SEMVER-025" for f in fail_res["findings"]))

            bump_res = check_bump.apply_bump(root, part="patch")
            self.assertTrue(bump_res["ok"])
            self.assertEqual(bump_res["new_version"], "1.0.1")

            pass_res = check_bump.check_bump_against_base(root, base="main", head="WORKTREE")
            self.assertTrue(pass_res["ok"])
            self.assertEqual(pass_res["status"], "ok")
            self.assertEqual(pass_res["findings"], [])


if __name__ == "__main__":
    unittest.main()
