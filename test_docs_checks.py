"""Tests for docs_checks.py. Run: python -m unittest test_docs_checks (standard library only)."""
import subprocess
import tempfile
import unittest
from pathlib import Path

import docs_checks as D


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.root = Path(self.tmp.name)
        git(r, "init", "-q", "-b", "main")
        git(r, "config", "user.email", "t@example.invalid")
        git(r, "config", "user.name", "t")
        (r / "docs").mkdir()
        (r / "src").mkdir()
        (r / "README.md").write_text("# Demo\n\nInstall version 1.2.3. See [guide](docs/guide.md#setup) "
                                     "and [old](docs/old.md).\n")
        (r / "docs/guide.md").write_text("# Guide\n\n## Setup\n\nUse `src/app.py`.\n")
        (r / "docs/old.md").write_text("# Old\n")
        (r / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.2.3"\n'
                                          'dependencies = ["lib>=1.2.3"]\n')
        (r / "src/app.py").write_text("print(1)\n")
        (r / "CHANGELOG.md").write_text("# Changelog\n\n## 1.2.3\n- first\n")
        git(r, "add", "-A")
        git(r, "commit", "-qm", "init")

    def tearDown(self):
        self.tmp.cleanup()

    def change(self):
        git(self.root, "add", "-A")
        return git(self.root, "diff", "--cached", "HEAD")

    def titles(self, diff):
        return sorted(f.title for f in D.check_docs(self.root, diff))

    def test_version_bump_is_tier1_and_flags_old_version_and_changelog(self):
        p = self.root / "pyproject.toml"
        p.write_text(p.read_text().replace("1.2.3", "1.3.0"))
        diff = self.change()
        self.assertEqual(D.pick_tier(diff, self.root)[0], 1)
        self.assertEqual(self.titles(diff), ["CHANGELOG has no section for 1.3.0", "Docs still name version 1.2.3",
                                             "No CHANGELOG entry"])

    def test_broken_links_paths_and_deleted_targets(self):
        git(self.root, "rm", "-q", "docs/old.md")
        with (self.root / "docs/guide.md").open("a") as fh:
            fh.write("\nSee [x](nothing.md), [y](#setupx), [z](#setup) and [w](https://example.invalid).\n"
                     "Edit `config/settings.toml` or `app.py`.\n\n```\n[in fence](nowhere.md)\n```\n")
        found = D.check_docs(self.root, self.change())
        got = sorted((f.file, f.title) for f in found)
        self.assertIn(("README.md", "Link to `docs/old.md`, which this change removes"), got)
        self.assertEqual(sum(t == "Broken link" for _, t in got), 2)  # nothing.md and #setupx; not the fence
        self.assertIn(("docs/guide.md", "Path not found in the repo"), got)  # config/settings.toml, not app.py
        self.assertEqual(sum(t == "Path not found in the repo" for _, t in got), 1)

    def test_code_change_is_tier2_and_sensitive_path_is_tier3(self):
        (self.root / "src/app.py").write_text("print(2)\n")
        diff = self.change()
        self.assertEqual(D.pick_tier(diff, self.root)[0], 2)
        (self.root / ".ammit.toml").write_text('[tiers]\ntier3_paths = ["src/*"]\n')
        self.assertEqual(D.pick_tier(diff, self.root)[0], 3)

    def test_changelog_in_docs_counts_and_can_be_turned_off(self):
        (self.root / "docs/guide.md").write_text("# Guide\n\n## Setup\n\nUse `src/app.py` now.\n")
        diff = self.change()
        self.assertIn("No CHANGELOG entry", self.titles(diff))
        (self.root / ".ammit.toml").write_text("[docs]\nchangelog = false\n")
        self.assertNotIn("No CHANGELOG entry", self.titles(diff))

    def test_mini_toml_matches_tomllib_subset(self):
        text = '[tiers]\ntier3_paths = ["src/*", "deploy/**"]  # sensitive\ntier3_lines = 300\nratio = 0.5\n[docs]\nchangelog = false\n'
        self.assertEqual(D.mini_toml(text), {"tiers": {"tier3_paths": ["src/*", "deploy/**"], "tier3_lines": 300,
                                                       "ratio": 0.5},
                                             "docs": {"changelog": False}})

    def test_slugify_matches_github(self):
        self.assertEqual(D.slugify("Install `uv` & run (fast)!"), "install-uv--run-fast")

    def test_related_context_finds_other_docs(self):
        (self.root / "docs/guide.md").write_text("# Guide\n\n## Setup\n\nUse `src/app.py` and `pyproject.toml`.\n")
        ctx = D.related_context(self.root, self.change())
        self.assertNotIn("### docs/guide.md", ctx)  # the changed doc itself is shown elsewhere


class MiniToml(unittest.TestCase):
    def test_float_forms_tomllib_accepts(self):
        got = D.mini_toml("a = 1e3\nb = 1.5e-2\nc = +0.5\n")
        self.assertEqual(got, {"a": 1000.0, "b": 0.015, "c": 0.5})
        for bad in (".5", "2.", "1.2.3"):  # tomllib rejects these too
            with self.assertRaises(ValueError):
                D.mini_toml(f"a = {bad}\n")


if __name__ == "__main__":
    unittest.main()
