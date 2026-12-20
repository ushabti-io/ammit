"""Tests for watch.py. Run: python -m unittest test_watch (standard library only, no network)."""
import datetime as dt
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import watch as W


def pr(n, sha, login="me", draft=False, labels=()):
    return {"number": n, "head": {"sha": sha}, "user": {"login": login}, "draft": draft,
            "labels": [{"name": l} for l in labels]}


class Pending(unittest.TestCase):
    def setUp(self):
        self.cfg = {**W.DEFAULTS, "path": Path("/r"), "authors": ["Me"]}
        self.day = dt.datetime(2026, 12, 18, 14, 0)

    def numbers(self, prs, state=None, now=None, size=10):
        return [(p["number"], why) for p, why in W.pending(self.cfg, prs, state or {}, now or self.day,
                                                           size=lambda n: size)]

    def test_skip_rules(self):
        prs = [pr(1, "a"), pr(2, "b", login="someone"), pr(3, "c", draft=True), pr(4, "d", labels=[W.SKIP_LABEL]),
               pr(5, "e")]
        self.assertEqual(self.numbers(prs, state={"/r": {"5": "e"}}), [(1, "")])

    def test_skip_reasons_are_reported(self):
        skipped = []
        W.pending(self.cfg, [pr(2, "b", login="claude[bot]"), pr(3, "c", draft=True)], {}, self.day,
                  size=lambda n: 1, skipped=skipped)
        self.assertEqual(skipped, ["#2 author claude[bot]", "#3 draft"])

    def test_local_only_review_is_posted_once_post_is_on(self):
        state = {"/r": {"5": {"sha": "e", "reviewed": True, "posted": False, "attempts": 0}}}
        self.assertEqual(self.numbers([pr(5, "e")], state=state), [])  # post off: done
        self.cfg["post"] = True
        self.assertEqual(self.numbers([pr(5, "e")], state=state), [(5, "")])

    def test_old_state_format_and_giving_up(self):
        self.assertEqual(self.numbers([pr(5, "e")], state={"/r": {"5": "e"}}), [])
        failed = {"/r": {"5": {"sha": "e", "reviewed": False, "posted": False, "attempts": 1}}}
        self.assertEqual(self.numbers([pr(5, "e")], state=failed), [(5, "")])
        failed["/r"]["5"].update(attempts=2, gave_up=True)
        self.assertEqual(self.numbers([pr(5, "e")], state=failed), [])

    def test_new_head_is_reviewed_again(self):
        self.assertEqual(self.numbers([pr(5, "f")], state={"/r": {"5": "e"}}), [(5, "")])

    def test_drafts_when_configured_and_no_authors_means_nobody(self):
        self.cfg.update(drafts=True)
        self.assertEqual([n for n, _ in self.numbers([pr(2, "b", login="x"), pr(3, "c", draft=True)])], [3])
        self.cfg.update(authors=[])
        self.assertEqual(self.numbers([pr(3, "c")]), [])

    def test_pr_without_a_head_skips_only_that_pr(self):
        broken = {**pr(1, "a"), "head": None}
        self.assertEqual(self.numbers([broken, pr(2, "b")]), [(2, "")])

    def test_failed_size_lookup_skips_only_that_pr(self):
        def size(n):
            if n == 1:
                raise RuntimeError("gh api failed")
            return 3
        got = W.pending(self.cfg, [pr(1, "a"), pr(2, "b")], {}, dt.datetime(2026, 12, 18, 12), size=size)
        self.assertEqual([p["number"] for p, _ in got], [2])

    def test_large_pr_waits_for_night(self):
        self.assertTrue(self.numbers([pr(1, "a")], size=5000)[0][1].startswith("waits"))
        night = dt.datetime(2026, 12, 18, 2, 0)
        self.assertEqual(self.numbers([pr(1, "a")], now=night, size=5000), [(1, "")])

    def test_window_wraps_midnight(self):
        self.assertTrue(W.in_window("22:00-06:00", dt.time(23, 30)))
        self.assertTrue(W.in_window("22:00-06:00", dt.time(5, 59)))
        self.assertFalse(W.in_window("22:00-06:00", dt.time(12, 0)))
        self.assertFalse(W.in_window("", dt.time(1, 0)))


class Config(unittest.TestCase):
    TEXT = ('[watch]\npost = true\nauthors = ["me"]\n\n[[repo]]\npath = "~/a"\n\n'
            '[[repo]]\npath = "~/b"\npost = false\n')

    def test_both_parsers_agree(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "watch.toml"
            p.write_text(self.TEXT)
            got = W.load_config(p)
            with mock.patch.object(W, "tomllib", None):
                fallback = W.load_config(p)
        self.assertEqual(got, fallback)
        self.assertEqual([r["post"] for r in got["repos"]], [True, False])
        self.assertEqual(got["repos"][0]["path"], Path(os.path.expanduser("~/a")))
        self.assertEqual(got["repos"][1]["authors"], ["me"])

    def test_example_config_loads_with_both_parsers(self):
        example = Path(__file__).resolve().parent / "launchd/watch.example.toml"
        got = W.load_config(example)
        with mock.patch.object(W, "tomllib", None):
            self.assertEqual(W.load_config(example), got)
        self.assertEqual(got["watch"]["max_load"], 0.0)

    def test_round_keys_in_a_repo_are_warned_about(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "watch.toml"
            p.write_text('[watch]\nauthors = ["me"]\n[[repo]]\npath = "~/a"\napi_key_cmd = ["true"]\n')
            msgs = []
            with mock.patch.object(W, "log", msgs.append):
                W.load_config(p)
        self.assertTrue(any("api_key_cmd" in m and "[watch]" in m for m in msgs), msgs)

    def test_missing_state_is_empty_but_corrupt_state_stops_the_round(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "watch-state.json"
            self.assertEqual(W.load_state(f), {})
            f.write_text('{"/r": {"5": ')
            with self.assertRaises(W.StateError):
                W.load_state(f)

    def test_api_key_cmd_that_cannot_run_gives_no_key(self):
        with mock.patch.dict(os.environ, {"REVIEW_API_KEY": ""}):
            self.assertEqual(W.api_key({"api_key_cmd": ["/nonexistent/security"]}), "")

    def test_config_needs_authors_and_sane_values(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "watch.toml"
            for body, want in (('[[repo]]\npath = "~/a"\n', "authors"),
                               ('[watch]\nauthors = ["me"]\nnight = "1-2-3"\n[[repo]]\npath = "~/a"\n', "night"),
                               ('[watch]\nauthors = ["me"]\nreview_timeout = "x"\n[[repo]]\npath = "~/a"\n',
                                "review_timeout"),
                               ('[watch]\nauthors = ["me"]\n[repo]\npath = "~/a"\n', "two brackets"),
                               ('[watch]\nauthors = ["me"]\npost = "false"\n[[repo]]\npath = "~/a"\n', "`post`"),
                               ('[watch]\nauthors = ["me"]\nnight = "07:00-07:00"\n[[repo]]\npath = "~/a"\n', "night"),
                               ('[watch]\nauthors = ["me"]\napi_key_cmd = "security"\n[[repo]]\npath = "~/a"\n',
                                "api_key_cmd")):
                f.write_text(body)
                with self.assertRaises(SystemExit) as cm:
                    W.load_config(f)
                self.assertIn(want, str(cm.exception.code))

    def test_fallback_parser_header_comments_and_single_bracket_repo(self):
        got = W.parse_simple_toml('[watch]  # settings\nauthors = ["me"]\n[[repo]] # one\npath = "~/a"\n')
        self.assertEqual(got["watch"], {"authors": ["me"]})
        self.assertEqual(got["repo"], [{"path": "~/a"}])
        with self.assertRaises(ValueError):
            W.parse_simple_toml('[repo]\npath = "~/a"\n')

    def test_leftover_review_checkouts_are_removed(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            g = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
            repo.mkdir()
            g("init", "-q")
            g("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x")
            left = Path(d) / "ammit-watch1x2x3-abc"
            manual = Path(d) / "ammit-def"  # a manual review running at the same time
            g("worktree", "add", "-q", "--detach", str(left))
            g("worktree", "add", "-q", "--detach", str(manual))
            with mock.patch.object(W, "log", lambda m: None):
                W.reap_worktrees(repo, "watch1x2x3")
            listed = subprocess.run(["git", "worktree", "list"], cwd=repo, capture_output=True, text=True).stdout
            self.assertNotIn("ammit-watch1x2x3-abc", listed)
            self.assertFalse(left.exists())
            self.assertTrue(manual.exists(), "a checkout from another review was removed")

    def test_unparsable_config_exits_with_a_message(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "watch.toml"
            f.write_text("[watch]\npost = maybe\n")
            with self.assertRaises(SystemExit) as cm:
                W.load_config(f)
        self.assertIn("cannot parse", str(cm.exception.code))

    def test_lock_is_exclusive(self):
        with tempfile.TemporaryDirectory() as d:
            lock = Path(d) / "watch.lock"
            with W.round_lock(lock) as first, W.round_lock(lock) as second:
                self.assertEqual((first, second), (True, False))


class Review(unittest.TestCase):
    def test_timeout_stops_the_whole_process_group(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            marker = d / "child-finished"
            fake = d / "local_review.py"  # stands in for the reviewer: starts a child that outlives a plain kill
            fake.write_text("import subprocess, sys, time\n"
                            f"subprocess.Popen(['sh', '-c', 'sleep 3; touch {marker}'])\n"
                            "time.sleep(60)\n")
            with mock.patch.object(W, "HERE", d):
                ok, msg = W.review({**W.DEFAULTS, "path": d, "review_timeout": 1}, 1, "")
            time.sleep(4)
            child_finished = marker.exists()
        self.assertFalse(ok)
        self.assertIn("timed out", msg)
        self.assertFalse(child_finished, "child kept running after the timeout")


    def test_moved_head_is_reported_and_sha_is_passed(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            args = d / "args"
            (d / "local_review.py").write_text(f"import sys\nopen({str(args)!r}, 'w').write(' '.join(sys.argv))\n"
                                               "sys.exit(4)\n")
            with mock.patch.object(W, "HERE", d):
                ok, msg = W.review({**W.DEFAULTS, "path": d}, 1, "", "abc123")
            seen = args.read_text()
        self.assertEqual((ok, msg), (False, "head moved"))
        self.assertIn("--expect-sha abc123", seen)

    def test_interrupt_stops_the_review_too(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            marker = d / "child-finished"
            (d / "local_review.py").write_text(f"import time\ntime.sleep(3)\nopen({str(marker)!r}, 'w').close()\n")
            real = subprocess.Popen.communicate
            calls = []

            def interrupted(self, *a, **k):  # the first wait is cut short as if the watcher got SIGTERM
                if not calls:
                    calls.append(1)
                    raise SystemExit(143)
                return real(self, *a, **k)

            with mock.patch.object(W, "HERE", d), mock.patch.object(subprocess.Popen, "communicate", interrupted):
                with self.assertRaises(SystemExit):
                    W.review({**W.DEFAULTS, "path": d, "review_timeout": 60}, 1, "")
            time.sleep(4)
            finished = marker.exists()
        self.assertFalse(finished, "reviewer kept running after the watcher was interrupted")


class Round(unittest.TestCase):
    """A dry round against a fake `gh` on PATH and a local stand-in for the model's /models endpoint."""

    def test_dry_round_lists_new_heads(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            repo = d / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (d / "bin").mkdir()
            data = json.dumps([pr(7, "abc123"), pr(8, "def456", login="other")])
            gh = d / "bin/gh"
            gh.write_text(f"#!/bin/sh\ncase \"$2\" in *pulls\\?*) echo '{data}';; *) echo '{{\"additions\": 3}}';; esac\n")
            gh.chmod(0o755)

            class Models(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"data": []}')

                def log_message(self, *a):
                    pass

            srv = http.server.HTTPServer(("127.0.0.1", 0), Models)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            env = {"PATH": f"{d / 'bin'}:{os.environ['PATH']}", "REVIEW_MODEL": "test-model",
                   "REVIEW_BASE_URL": f"http://127.0.0.1:{srv.server_port}/v1", "REVIEW_API_KEY": "x"}
            conf = {"watch": {**W.DEFAULTS, "authors": ["me"]},
                    "repos": [{**W.DEFAULTS, "authors": ["me"], "path": repo}]}
            err = []
            with mock.patch.dict(os.environ, env), mock.patch.object(W, "STATE_DIR", d / "state"), \
                    mock.patch.object(W, "log", lambda m: err.append(m)):
                code = W.run_round(conf, dry=True)
            srv.shutdown()
            srv.server_close()
        self.assertEqual(code, 0)
        self.assertTrue(any("#7 abc123" in m and "would review" in m for m in err), err)
        self.assertFalse(any("#8" in m and "would review" in m for m in err), err)
        self.assertIn("repo: 2 open PR(s), 1 to review; skipped #8 author other", err)

    def run_fake_round(self, d: Path, dry: bool, status: int = 200, reviewer: str = ""):
        """One round over a repo with PR 7 open, a fake gh, a fake /models answering `status`."""
        repo = d / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (d / "bin").mkdir()
        data = json.dumps([pr(7, "abc123")])
        gh = d / "bin/gh"
        gh.write_text(f"#!/bin/sh\ncase \"$2\" in *pulls\\?*) echo '{data}';; *) echo '{{\"additions\": 3}}';; esac\n")
        gh.chmod(0o755)
        if reviewer:
            (d / "local_review.py").write_text(reviewer)

        class Models(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b'{"data": []}')

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Models)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        env = {"PATH": f"{d / 'bin'}:{os.environ['PATH']}", "REVIEW_MODEL": "test-model",
               "REVIEW_BASE_URL": f"http://127.0.0.1:{srv.server_port}/v1", "REVIEW_API_KEY": "x"}
        conf = {"watch": {**W.DEFAULTS, "authors": ["me"]},
                "repos": [{**W.DEFAULTS, "authors": ["me"], "path": repo}]}
        err: list[str] = []
        try:
            with mock.patch.dict(os.environ, env), mock.patch.object(W, "STATE_DIR", d / "state"), \
                    mock.patch.object(W, "HERE", d), mock.patch.object(W, "log", lambda m: err.append(m)):
                code = W.run_round(conf, dry=dry)
        finally:
            srv.shutdown()
            srv.server_close()
        return code, err, repo

    def test_failed_reviews_are_retried_then_given_up(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            code, err, repo = self.run_fake_round(d, dry=False, reviewer="import sys\nsys.exit(1)\n")
            state = json.loads((d / "state/watch-state.json").read_text())
        self.assertEqual(code, 0)
        self.assertEqual(state[str(repo)]["7"]["attempts"], 1)
        self.assertFalse(state[str(repo)]["7"]["reviewed"])

    def test_a_reviewer_that_cannot_start_does_not_stop_the_round(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            with mock.patch.object(W, "review", side_effect=FileNotFoundError("gone")):
                code, err, _ = self.run_fake_round(d, dry=False)
        self.assertEqual(code, 0)
        self.assertTrue(any("could not start the reviewer" in m for m in err), err)
        self.assertTrue(any("round finished" in m for m in err), err)

    def test_refused_key_is_not_reported_as_an_outage(self):
        with tempfile.TemporaryDirectory() as d:
            code, err, _ = self.run_fake_round(Path(d), dry=True, status=401)
        self.assertEqual(code, 2)
        self.assertTrue(any("answered 401" in m for m in err), err)

    def test_round_skips_when_endpoint_down(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"REVIEW_MODEL": "test-model", "REVIEW_BASE_URL": "http://127.0.0.1:9/v1", "REVIEW_API_KEY": "x"}
            err = []
            with mock.patch.dict(os.environ, env), mock.patch.object(W, "STATE_DIR", Path(d)), \
                    mock.patch.object(W, "log", lambda m: err.append(m)):
                self.assertEqual(W.run_round({"watch": dict(W.DEFAULTS), "repos": []}), 0)
        self.assertTrue(any("not answering" in m for m in err), err)


if __name__ == "__main__":
    unittest.main()
