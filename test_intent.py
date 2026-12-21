"""Tests for intent.py and the intent pass. Run: python -m unittest test_intent (standard library only)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import intent as I
import local_review as L

DIFF = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -1,1 +1,2 @@
 x = 1
+y = 2
"""


class Sources(unittest.TestCase):
    def test_issue_refs_reads_links_and_closing_keywords_once(self):
        info = {"closingIssuesReferences": [{"url": "https://github.com/o/r/issues/7"}],
                "body": "Fixes o/r#7 and closes #9.\n<!-- closes #99 is template text -->\nSee #12 too."}
        self.assertEqual(I.issue_refs(info), [("o", "r", 7), ("", "", 9)])

    def test_issue_beats_description_beats_plan(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "PLAN.md").write_text("# Plan\nadd y\n")
            body = "This adds y so the exporter can read it; nothing else changes. Closes #3"
            issue = I.Intent("issue", "https://github.com/o/r/issues/3", "Add y\n\nwe need y")
            with mock.patch.object(I, "fetch_issue", return_value=issue):
                self.assertEqual(I.find(root, ["PLAN.md"], {"title": "t", "body": body}).source, "issue")
            with mock.patch.object(I, "fetch_issue", return_value=None):
                got = I.find(root, ["PLAN.md"], {"title": "t", "body": body})
                self.assertEqual(got.source, "description")
                self.assertIn("exporter", got.text)
                self.assertEqual(I.find(root, ["PLAN.md"], {"title": "t", "body": "wip"}).source, "plan")
            self.assertIsNone(I.find(root, ["app.py"], {"title": "t", "body": "<!-- template -->"}))

    def test_template_comments_do_not_count_as_a_description(self):
        body = "<!-- Describe your change here. What does it do and why? Link the issue it closes. -->"
        self.assertIsNone(I.find(Path("."), [], {"title": "t", "body": body}))

    def test_plan_file_named_only_in_a_template_comment_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "PLAN.md").write_text("# Plan\nsomething else\n")
            body = "<!-- Template: see PLAN.md before describing your change -->"
            self.assertIsNone(I.find(root, ["app.py"], {"title": "t", "body": body}))
            self.assertEqual(I.find(root, ["app.py"], {"title": "t", "body": "see PLAN.md"}).ref, "PLAN.md")

    def test_plan_file_stays_inside_the_repo(self):
        with tempfile.TemporaryDirectory() as d:
            outer = Path(d)
            (outer / "secret.md").write_text("not yours\n")
            root = outer / "repo"
            root.mkdir()
            self.assertIsNone(I.plan_file(root, [], "see ../secret.md", I.PLAN_GLOBS))

    def test_fetch_issue_skips_pull_requests(self):
        done = mock.Mock(returncode=0, stdout='{"title": "a PR", "body": "x", "pull_request": {}}')
        with mock.patch.object(I.subprocess, "run", return_value=done):
            self.assertIsNone(I.fetch_issue(Path("."), "", "", 4))

    def test_missing_note_says_whether_it_is_worth_running(self):
        self.assertIn("worth running", I.missing_note(120, 2))
        self.assertIn("probably not worth it", I.missing_note(3, 1))
        self.assertIn("## Goal", I.missing_note(3, 1))


class IntentPass(unittest.TestCase):
    def run_review(self, intent):
        calls = []

        def fake(cfg, system, user, what):
            calls.append((system, user))
            return '{"findings": []}', {"seconds": 1.0, "prompt_tokens": 1, "completion_tokens": 1,
                                        "finish_reason": "stop", "served_model": "m"}
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "app.py").write_text("x = 1\ny = 2\n")
            cfg = L.Config(model="m", passes=["general", "intent"], lint=False)
            with mock.patch.object(L, "chat_retry", fake), mock.patch.object(L, "log"):
                res = L.review(root, DIFF, cfg, intent=intent)
        return res, cfg, calls

    def test_without_intent_the_pass_is_skipped_with_a_note(self):
        res, cfg, calls = self.run_review(None)
        self.assertEqual(len(calls), 1)
        self.assertEqual(res.stats["skipped_passes"], ["intent"])
        self.assertIn("Intent check skipped", res.notes[0])
        self.assertIn("(skipped: intent)", L.footer(cfg, "abc", res.stats))
        self.assertIn("Intent check skipped", L.report(res, cfg, "abc", "h"))

    def test_with_intent_the_pass_sees_it(self):
        res, _, calls = self.run_review(I.Intent("issue", "https://github.com/o/r/issues/3", "Add y"))
        system, user = calls[1]
        self.assertIs(system, L.P.INTENT_SYSTEM)
        self.assertIn("INTENT (LINKED ISSUE: https://github.com/o/r/issues/3)\nAdd y", user)
        self.assertNotIn("INTENT (", calls[0][1])  # other passes keep the shared prompt prefix
        self.assertEqual(res.stats["intent"]["source"], "issue")

    def test_skipped_pass_does_not_count_towards_incomplete(self):
        cfg = L.Config(passes=["general", "contract", "intent", "docs"])
        stats = {"skipped_passes": ["intent"], "failed_passes": [{"name": "general", "error": "x"}]}
        self.assertFalse(L.too_incomplete(L.Result([], stats, ""), cfg))
        stats["failed_passes"].append({"name": "docs", "error": "x"})
        self.assertTrue(L.too_incomplete(L.Result([], stats, ""), cfg))

    def test_tier_2_and_3_run_the_intent_pass(self):
        self.assertIn("intent", L.P.TIERS[2]["passes"])
        self.assertIn("intent", L.P.TIERS[3]["passes"])


if __name__ == "__main__":
    unittest.main()
