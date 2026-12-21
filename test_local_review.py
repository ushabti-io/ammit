"""Tests for local_review.py posting rules. Run: python -m unittest test_local_review (standard library only)."""
import unittest

import local_review as L


def result(*failed):
    return L.Result(findings=[], stats={"failed_passes": [{"name": n, "error": "x"} for n in failed]}, lint="")


class Incomplete(unittest.TestCase):
    cfg = L.Config(passes=["a", "b", "c", "d"])

    def test_default_max_tokens_fits_reasoning_models(self):
        self.assertGreaterEqual(L.Config().max_tokens, 32768)

    def test_most_passes_failed_is_not_posted(self):
        self.assertTrue(L.too_incomplete(result("a", "b", "c"), self.cfg))

    def test_half_or_fewer_failed_is_posted(self):
        self.assertFalse(L.too_incomplete(result("a", "b"), self.cfg))
        self.assertFalse(L.too_incomplete(result("verify"), self.cfg))  # verify is not a review pass


class Linters(unittest.TestCase):
    def test_linter_env_drops_credentials_and_keeps_the_rest(self):
        import os
        from unittest import mock
        env = {"PATH": "/bin", "HOME": "/h", "GH_TOKEN": "t", "GITHUB_TOKEN": "t", "AWS_PROFILE": "p",
               "OPENAI_API_KEY": "k", "MY_SECRET": "s", "REVIEW_API_KEY": "k", "CARGO_HOME": "/c",
               "OPENAI_APIKEY": "k", "MYSQL_PWD": "p", "DATABASE_URL": "postgres://u:p@h", "PWD": "/w"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(L.linter_env(), {"PATH": "/bin", "HOME": "/h", "CARGO_HOME": "/c", "PWD": "/w"})

    def test_linters_do_not_see_the_endpoint_key(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a.py").write_text("x = 1\n")
            seen = {}

            def fake_run(cmd, **kw):
                seen.update(kw.get("env") or {"REVIEW_API_KEY": "leaked"})
                return mock.Mock(stdout="", stderr="")
            with mock.patch.dict(os.environ, {"REVIEW_API_KEY": "secret"}), \
                    mock.patch.object(L.shutil, "which", return_value="/bin/true"), \
                    mock.patch.object(L.subprocess, "run", fake_run):
                L.run_linters(root, ["a.py"], clippy=False)
        self.assertNotIn("REVIEW_API_KEY", seen)


def finding(title, sev="low", passes=("general",), verdict="plausible", conf=0.5):
    return L.Finding(file="a.py", line=10, severity=sev, category="correctness", title=title, body="",
                     confidence=conf, passes=list(passes), verdict=verdict)


class Duplicates(unittest.TestCase):
    def test_marked_duplicates_fold_into_the_earlier_finding(self):
        fs = [finding("loop unguarded", passes=["concurrency"]),
              finding("review() unguarded", sev="medium", passes=["errors"], verdict="confirmed", conf=0.9),
              finding("uncaught exceptions abort the round", passes=["general"]),
              finding("no test covers it", passes=["tests"])]
        out = L.merge_duplicates(fs, {1: 0, 2: 1})  # 2 -> 1 -> 0 is one defect
        self.assertEqual([f.title for f in out], ["loop unguarded", "no test covers it"])
        k = out[0]
        self.assertEqual(k.passes, ["concurrency", "errors", "general"])
        self.assertEqual((k.severity, k.verdict, k.confidence), ("medium", "confirmed", 0.9))
        self.assertEqual(k.duplicates, ["review() unguarded", "uncaught exceptions abort the round"])
        self.assertIn("2 duplicate(s) merged", L.comment_body(k))

    def test_forward_self_and_rejected_links_are_ignored(self):
        fs = [finding("a"), finding("b"), finding("c", verdict="rejected"), finding("d")]
        out = L.merge_duplicates(fs, {0: 1, 1: 1, 3: 2})
        self.assertEqual([f.title for f in out], ["a", "b", "c", "d"])

    def test_verify_reads_duplicate_links_and_survives_bad_entries(self):
        reply = ('{"verdicts": [{"id": 0, "verdict": "confirmed"}, {"id": "1", "verdict": "plausible", '
                 '"duplicate_of": "0"}, {"id": 2, "verdict": "rejected", "duplicate_of": "x"}, '
                 '{"id": 9, "duplicate_of": 0}, "junk"]}')
        st = {"seconds": 1.0, "prompt_tokens": 1, "completion_tokens": 1, "finish_reason": "stop"}
        fs = [finding("a"), finding("b"), finding("c")]
        from unittest import mock
        with mock.patch.object(L, "chat_retry", return_value=(reply, st)):
            _, links = L.verify(L.Config(model="m"), fs, "", "")
        self.assertEqual(links, {1: 0})
        self.assertEqual([f.verdict for f in fs], ["confirmed", "plausible", "rejected"])


if __name__ == "__main__":
    unittest.main()
