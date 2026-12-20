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


if __name__ == "__main__":
    unittest.main()
