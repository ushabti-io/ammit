"""`ammit watch`: review new pull request heads in the repos you list, one round per call.

launchd runs it every few minutes (see launchd/). Each round:

1. takes a lock, so two rounds never overlap;
2. checks that the model endpoint answers, and skips the round if it does not (model not loaded, Mac busy);
3. lists open PRs in each configured repo with `gh api`, and picks heads it has not reviewed yet;
4. reviews each with `local_review.py pr N --tier auto` in that repo, posting when `post = true`.

Skip rules, in order: draft PRs (unless `drafts = true`), authors not in `authors`, a `ammit:skip` label,
a head already reviewed, and large PRs outside the `night` window. Standard library only.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None  # type: ignore[assignment]

import docs_checks as D

HERE = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get("AMMIT_WATCH_CONFIG", Path.home() / ".config/ammit/watch.toml"))
STATE_DIR = Path(os.environ.get("AMMIT_STATE", Path.home() / ".local/state/ammit"))
SKIP_LABEL = "ammit:skip"
ROUND_KEYS = {"api_key_cmd", "max_load"}  # one endpoint per round (REVIEW_BASE_URL), so these are not per repo
DEFAULTS = {
    "post": False,            # dry run until you turn it on
    "drafts": False,
    "authors": [],            # required: logins whose PRs may be reviewed (their code runs); empty is refused
    "max_lines_day": 1500,    # PRs with more changed lines wait for the night window
    "night": "00:00-07:00",   # local time; empty string = no window, large PRs always wait
    "max_load": 0.0,          # skip the round when the 1-minute load average is above this (0 = off)
    "review_timeout": 3600,   # seconds per review before it is stopped
    "api_key_cmd": [],        # e.g. ["security", "find-generic-password", "-s", "ammit", "-w"]
    "extra_args": [],         # added to every `local_review.py pr` call, e.g. ["--min-severity", "medium"]
}


def log(msg: str) -> None:
    print(f"[watch {dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", file=sys.stderr, flush=True)


# ----------------------------------------------------------------------------- config and state

def load_config(path: Path) -> dict:
    """watch.toml: a [watch] table of DEFAULTS keys, and one [[repo]] table per repository:

        [watch]
        post = true
        authors = ["your-login"]
        api_key_cmd = ["security", "find-generic-password", "-s", "ammit", "-w"]

        [[repo]]
        path = "~/git/some/repo"
        # any [watch] key except api_key_cmd and max_load can be set per repo, for example: post = false
    """
    if not path.is_file():
        sys.exit(f"no config at {path}; copy launchd/watch.example.toml there and edit it")
    try:
        text = path.read_text(encoding="utf-8")
        raw = tomllib.loads(text) if tomllib is not None else parse_simple_toml(text)
    except (OSError, ValueError) as e:  # TOMLDecodeError is a ValueError, and so is the 3.10 fallback's
        sys.exit(f"{path}: cannot parse: {e}")
    if not isinstance(raw.get("watch", {}), dict):
        sys.exit(f"{path}: `watch` must be a [watch] table")
    if not isinstance(raw.get("repo", []), list):
        sys.exit(f"{path}: write each repository as a [[repo]] table (two brackets)")
    base = {**DEFAULTS, **raw.get("watch", {})}
    ml = base.get("max_load")
    if isinstance(ml, bool) or not isinstance(ml, (int, float)) or ml < 0:
        sys.exit(f"{path}: `max_load` must be a number, 0 or more (0 turns it off)")
    akc = base.get("api_key_cmd")
    if not isinstance(akc, list) or not all(isinstance(a, str) and a for a in akc):
        sys.exit(f"{path}: `api_key_cmd` must be a list of strings, for example [\"security\", ...]")
    repos = []
    for r in raw.get("repo", []):
        if not isinstance(r, dict) or not isinstance(r.get("path"), str):
            sys.exit(f"{path}: every [[repo]] needs a path string")
        for k in ROUND_KEYS & set(r):
            log(f"{path}: `{k}` applies to the whole round; set it under [watch], not in [[repo]] {r['path']}")
        rc = {**base, **r, "path": Path(os.path.expanduser(r["path"]))}
        check_repo(path, rc)
        repos.append(rc)
    return {"watch": base, "repos": repos}


def check_repo(path: Path, rc: dict) -> None:
    """Exit with a message for settings that would otherwise fail every round."""
    where = f"{path} ([[repo]] {rc['path']})"
    authors = rc.get("authors")
    # A review checks the PR out and runs linters from it (eslint from its node_modules, cargo build
    # scripts), so the PR author is trusted with code execution on this machine. There is no "anyone".
    if not isinstance(authors, list) or not authors or not all(isinstance(a, str) and a for a in authors):
        sys.exit(f"{where}: `authors` must list the GitHub logins whose PRs may be reviewed (it runs their code)")
    for k in ("post", "drafts"):  # post = "false" is a truthy string: refuse it rather than start posting
        if not isinstance(rc.get(k), bool):
            sys.exit(f"{where}: `{k}` must be true or false, without quotes")
    for k in ("review_timeout", "max_lines_day"):
        if isinstance(rc.get(k), bool) or not isinstance(rc.get(k), int) or rc[k] <= 0:
            sys.exit(f"{where}: `{k}` must be a positive whole number")
    if not isinstance(rc.get("extra_args"), list):
        sys.exit(f"{where}: `extra_args` must be a list of strings")
    try:
        if not isinstance(rc.get("night", ""), str):
            raise TypeError("night")
        in_window(rc.get("night", ""), dt.time(0))
        if rc.get("night") and len({s.strip() for s in rc["night"].split("-")}) == 1:
            raise ValueError("start equals end")  # would mean "never"; use "" for no window
    except (ValueError, TypeError):
        sys.exit(f"{where}: `night` must look like \"00:00-07:00\"")


def parse_simple_toml(text: str) -> dict:
    """Python 3.10 fallback: docs_checks.mini_toml plus [[repo]] array tables."""
    out: dict = {"repo": []}
    chunks: list[tuple[str, list[str]]] = [("", [])]
    for line in text.splitlines():
        s = line.strip()
        head = s.split("#", 1)[0].strip()  # a header may carry a trailing comment
        if head == "[[repo]]":
            chunks.append(("repo", []))
        elif head.startswith("["):
            m = re.fullmatch(r"\[([\w.\-]+)\]", head)
            if not m:
                raise ValueError(f"cannot parse table header: {s}")
            if m.group(1) == "repo":  # tomllib reads [repo] as one table; load_config rejects that
                raise ValueError("write each repository as a [[repo]] table (two brackets)")
            chunks.append((m.group(1), []))
        else:
            chunks[-1][1].append(line)
    for name, lines in chunks:
        table = D.mini_toml("\n".join(lines))
        if name == "repo":
            out["repo"].append(table)
        elif name:
            out[name] = table
        else:
            out.update(table)
    return out


class StateError(RuntimeError):
    """The state file exists but cannot be read; reviewing anyway would re-review and re-post every PR."""


def load_state(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as e:
        raise StateError(f"cannot read {path}: {e}") from e
    try:
        state = json.loads(text)
    except ValueError as e:
        raise StateError(f"{path} is not valid JSON ({e}); fix or remove it") from e
    if not isinstance(state, dict):
        raise StateError(f"{path} does not hold a JSON object; fix or remove it")
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    tmp.replace(path)


@contextlib.contextmanager
def round_lock(path: Path):
    """Non-blocking lock; yields False when another round still holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# ----------------------------------------------------------------------------- checks

def in_window(window: str, now: dt.time) -> bool:
    """True when `now` is inside "HH:MM-HH:MM" (may wrap past midnight). Empty window = never."""
    if not window:
        return False
    start_s, end_s = window.split("-")  # ValueError for anything but one dash; load_config checks this
    start = dt.time.fromisoformat(start_s.strip())
    end = dt.time.fromisoformat(end_s.strip())
    return start <= now < end if start <= end else (now >= start or now < end)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # urllib then raises HTTPError for the 3xx, which endpoint_up treats as down


class EndpointRefused(RuntimeError):
    """The endpoint answered GET /models with a 4xx: a key or URL problem, not an outage."""


def endpoint_up(base_url: str, api_key: str, timeout: int = 10) -> bool:
    try:
        req = urllib.request.Request(base_url.rstrip("/") + "/models",
                                     headers={"Authorization": f"Bearer {api_key}"})
        # No redirects: urllib would carry the Authorization header to wherever a 3xx points.
        with urllib.request.build_opener(NoRedirect).open(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except urllib.error.HTTPError as e:
        if 400 <= e.code < 500:
            raise EndpointRefused(f"GET /models answered {e.code}: check the key may list models and the URL "
                                  "ends in /v1") from None
        return False
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError, OSError):
        # HTTPException: something answers on the port but does not speak HTTP (wrong port, TLS-only)
        return False
    except ValueError:  # a malformed URL, or a key with a newline in it (never echoed)
        raise EndpointRefused("REVIEW_BASE_URL or the API key is malformed") from None


def api_key(cfg: dict) -> str:
    """REVIEW_API_KEY from the environment, else the output of api_key_cmd (never stored in a file)."""
    if os.environ.get("REVIEW_API_KEY"):
        return os.environ["REVIEW_API_KEY"]
    cmd = cfg.get("api_key_cmd") or []
    if not cmd:
        return ""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        log("api_key_cmd took over 30s (a Keychain prompt?); continuing without a key")
        return ""
    except OSError as e:
        log(f"api_key_cmd could not run ({e.strerror}); continuing without a key")
        return ""
    if p.returncode != 0:
        log(f"api_key_cmd failed with exit {p.returncode}; continuing without a key")  # never echo output
        return ""
    return p.stdout.strip()


# ----------------------------------------------------------------------------- picking work

def gh_json(args: list[str], cwd: Path):
    p = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])} failed: {p.stderr.strip()[:300]}")
    return json.loads(p.stdout or "null")


MAX_PR_PAGES = 10


def open_prs(repo: Path) -> tuple[list[dict], bool]:
    """Open PRs, and whether that is all of them (False when the page cap cut the listing short)."""
    prs: list[dict] = []
    for page in range(1, MAX_PR_PAGES + 1):
        got = gh_json(["api", f"repos/{{owner}}/{{repo}}/pulls?state=open&per_page=100&page={page}"], repo)
        if not isinstance(got, list):
            raise RuntimeError("gh api pulls did not return a list")
        prs += got
        if len(got) < 100:
            return prs, True
    return prs, False


def pr_size(repo: Path, number: int) -> int:
    pr = gh_json(["api", f"repos/{{owner}}/{{repo}}/pulls/{number}"], repo)
    if not isinstance(pr, dict):
        raise RuntimeError(f"gh api pulls/{number} did not return a PR")
    return int(pr.get("additions", 0)) + int(pr.get("deletions", 0))


MAX_ATTEMPTS = 2  # failed reviews of one head before the watcher gives up on it


def entry(done: dict, n: int) -> dict:
    """State for one PR: {"sha", "posted", "attempts", "gave_up"}; older state files stored the bare SHA."""
    e = done.get(str(n))
    if isinstance(e, str):
        return {"sha": e, "posted": True, "attempts": 0}
    return e or {}


def pending(repo_cfg: dict, prs: list[dict], state: dict, now: dt.datetime, size=None,
            skipped: list[str] | None = None) -> list[tuple[dict, str]]:
    """(pr, reason) for every PR this round should review, or that waits. reason "" means review now.
    PRs passed over for good are appended to `skipped` as "#n reason" when a list is given."""
    skip = skipped.append if skipped is not None else (lambda _m: None)
    key = str(repo_cfg["path"])
    done = state.get(key, {})
    authors = {a.lower() for a in repo_cfg.get("authors") or []}
    out = []
    prs = [p for p in prs if isinstance(p, dict)]
    for pr in sorted(prs, key=lambda p: p["number"] if isinstance(p.get("number"), int) else 0):
        n, sha = pr.get("number"), (pr.get("head") or {}).get("sha")
        if not isinstance(n, int) or not sha:  # e.g. a fork PR whose head repository was deleted
            skip(f"#{n} has no head commit")
            continue
        labels = {l.get("name", "") for l in pr.get("labels") or []}
        login = (pr.get("user") or {}).get("login", "")
        if pr.get("draft") and not repo_cfg.get("drafts"):
            skip(f"#{n} draft")
            continue
        if login.lower() not in authors:  # empty means nobody: load_config requires a list
            skip(f"#{n} author {login}")
            continue
        if SKIP_LABEL in labels:
            skip(f"#{n} {SKIP_LABEL}")
            continue
        e = entry(done, n)
        if e.get("sha") == sha:
            if e.get("gave_up"):
                skip(f"#{n} gave up after {e.get('attempts')} failed attempts")
                continue
            if e.get("posted") or (e.get("reviewed") and not repo_cfg.get("post")):
                skip(f"#{n} reviewed")
                continue
            # else: reviewed locally while post was off and post is now on, or earlier attempts failed
        try:
            lines = (size or (lambda num: pr_size(repo_cfg["path"], num)))(n)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError,
                subprocess.SubprocessError) as err:
            skip(f"#{n} size lookup failed ({type(err).__name__})")  # this PR only; the rest still run
            continue
        if lines > int(repo_cfg["max_lines_day"]) and not in_window(repo_cfg.get("night", ""), now.time()):
            out.append((pr, f"waits for the night window ({lines} changed lines)"))
            continue
        out.append((pr, ""))
    return out


# ----------------------------------------------------------------------------- running reviews

HEAD_MOVED = 4  # local_review.py pr exit code when the PR head is no longer the one we scheduled


def review(repo_cfg: dict, number: int, key: str, sha: str = "") -> tuple[bool, str]:
    cmd = [sys.executable, str(HERE / "local_review.py"), "pr", str(number), "--tier", "auto",
           *(["--expect-sha", sha] if sha else []),
           *(["--post"] if repo_cfg.get("post") else []), *[str(a) for a in repo_cfg.get("extra_args") or []]]
    env = dict(os.environ)
    tag = f"watch{os.getpid()}x{number}x{int(time.time())}"
    env["AMMIT_TAG"] = tag  # names this review's checkout, so a kill removes only that one
    if key:
        env["REVIEW_API_KEY"] = key
    t0 = time.time()
    # Own process group, so a timeout stops the reviewer and everything it started (linters, git, clippy).
    p = subprocess.Popen(cmd, cwd=repo_cfg["path"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, start_new_session=True)
    try:
        _out, err = p.communicate(timeout=int(repo_cfg["review_timeout"]))
    except subprocess.TimeoutExpired:
        stop_group(p)
        reap_worktrees(repo_cfg["path"], tag)
        return False, f"timed out after {repo_cfg['review_timeout']}s"
    except BaseException:  # SIGTERM or Ctrl-C on the watcher: stop the reviewer before the round lock is released
        stop_group(p)
        reap_worktrees(repo_cfg["path"], tag)
        raise
    tail = "\n".join(l for l in err.splitlines() if l.startswith("[review]"))[-1500:]
    if tail:
        print(tail, file=sys.stderr, flush=True)
    if p.returncode == HEAD_MOVED:
        return False, "head moved"
    if p.returncode != 0:
        return False, f"exit {p.returncode}: {err.strip().splitlines()[-1][:300] if err.strip() else ''}"
    return True, f"done in {time.time() - t0:.0f}s"


def reap_worktrees(repo: Path, tag: str) -> None:
    """Remove the checkout of the review tagged `tag` in `repo`. local_review.py's own cleanup runs on SIGTERM,
    not SIGKILL. Only that review's checkout goes: a manual `ammit pr` in the same repo is left alone."""
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})  # a second SIGTERM waits for this
    try:
        p = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=repo, capture_output=True, text=True,
                           timeout=60)
        if p.returncode != 0:
            log(f"{repo.name}: git worktree list failed (exit {p.returncode}); review checkout not cleaned up")
            return
        for line in p.stdout.splitlines():
            path = line[len("worktree "):] if line.startswith("worktree ") else ""
            if tag and Path(path).name.startswith(f"ammit-{tag}-"):
                r = subprocess.run(["git", "worktree", "remove", "--force", path], cwd=repo, capture_output=True,
                                   timeout=60)
                if r.returncode == 0:
                    log(f"{repo.name}: removed leftover review checkout {path}")
                else:
                    log(f"{repo.name}: could not remove review checkout {path} (exit {r.returncode})")
        subprocess.run(["git", "worktree", "prune"], cwd=repo, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:  # never hold the round lock on a stuck git
        log(f"{repo.name}: could not clean up review checkouts: {type(e).__name__}")
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def stop_group(p: subprocess.Popen, grace: float = 15.0) -> None:
    """SIGTERM the whole process group (local_review.py cleans up its worktree on it), then SIGKILL.
    A second SIGTERM to the watcher waits until this returns, so the escalation always finishes."""
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        _stop_group(p, grace)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def _stop_group(p: subprocess.Popen, grace: float) -> None:
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(p.pid, sig)
        except ProcessLookupError:
            return
        try:
            p.communicate(timeout=wait)
        except subprocess.TimeoutExpired:
            continue
        for _ in range(int(wait * 10)):  # the leader exited; give the rest of the group time to go
            try:
                os.killpg(p.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
    p.poll()  # reap the leader if it has exited by now; one stuck in uninterruptible I/O cannot be helped


def run_round(conf: dict, dry: bool = False) -> int:
    state_path = STATE_DIR / "watch-state.json"
    with round_lock(STATE_DIR / "watch.lock") as got:
        if not got:
            log("another round is still running; skipping")
            return 0
        w = conf["watch"]
        if w.get("max_load") and os.getloadavg()[0] > float(w["max_load"]):
            log(f"load average {os.getloadavg()[0]:.1f} > {w['max_load']}; skipping this round")
            return 0
        base_url = os.environ.get("REVIEW_BASE_URL", "")
        if not base_url or not os.environ.get("REVIEW_MODEL"):
            log("REVIEW_BASE_URL and REVIEW_MODEL must be set (see README.md, 'Watching for new PRs')")
            return 2
        key = api_key(w)
        try:
            up = endpoint_up(base_url, key)
        except EndpointRefused as e:
            log(f"{e}; skipping this round")
            return 2  # visible in launchd's last exit status, unlike an outage
        if not up:
            log(f"model endpoint {base_url} is not answering; skipping this round")
            return 0
        try:
            state = load_state(state_path)
        except StateError as e:
            log(f"{e}; skipping this round")
            return 2
        now = dt.datetime.now()
        reviewed = 0
        pruned = False
        for rc in conf["repos"]:
            if not (rc["path"] / ".git").exists():
                log(f"{rc['path']}: not a git checkout; skipping")
                continue
            skipped: list[str] = []
            sizes: dict[int, int] = {}

            def size(n: int, path=rc["path"]) -> int:
                if n not in sizes:
                    sizes[n] = pr_size(path, n)
                return sizes[n]

            try:
                prs, complete = open_prs(rc["path"])
                # Prune closed or merged PRs only from a full, non-empty listing, and never in a dry run:
                # dropping the record of a reviewed head means reviewing it again.
                if complete and prs and not dry:
                    open_numbers = {str(p.get("number")) for p in prs if isinstance(p, dict)}
                    known = state.get(str(rc["path"]), {})
                    for gone in set(known) - open_numbers:
                        del known[gone]
                        pruned = True
                work = pending(rc, prs, state, now, size=size, skipped=skipped)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError,
                    subprocess.SubprocessError) as e:
                log(f"{rc['path'].name}: {type(e).__name__}: {e}")
                continue
            # One line per repo, so the log shows why nothing happened (open PRs only; local commits are not seen).
            log(f"{rc['path'].name}: {len(prs)} open PR(s), {sum(1 for _, w in work if not w)} to review"
                + (f"; skipped {', '.join(skipped)}" if skipped else ""))
            for pr, wait in work:
                try:
                    reviewed += review_one(rc, pr, wait, dry, key, state, state_path, size)
                except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError,
                        subprocess.SubprocessError) as e:
                    # One bad PR (checkout gone, gh failing, full disk) must not stop the other PRs and repos.
                    log(f"{rc['path'].name}#{pr.get('number')}: {type(e).__name__}: {e}")
        if pruned:
            try:
                save_state(state_path, state)
            except OSError as e:
                log(f"could not save {state_path}: {e}")
        log(f"round finished: {reviewed} review(s)")
        return 0


def review_one(rc: dict, pr: dict, wait: str, dry: bool, key: str, state: dict, state_path: Path, size) -> int:
    """Review one pending PR head and record the outcome; returns 1 for a completed review."""
    name, n, sha = rc["path"].name, pr["number"], pr["head"]["sha"]
    if wait:
        log(f"{name}#{n}: {wait}")
        return 0
    if dry:
        log(f"{name}#{n} {sha[:10]}: would review")
        return 0
    # Earlier reviews in this round may have run past the night window: check the clock again.
    if size(n) > int(rc["max_lines_day"]) and not in_window(rc.get("night", ""), dt.datetime.now().time()):
        log(f"{name}#{n}: night window ended during this round; waits ({size(n)} lines)")
        return 0
    log(f"{name}#{n} {sha[:10]}: reviewing{' and posting' if rc.get('post') else ' (dry run)'}")
    try:
        ok, msg = review(rc, n, key, sha)
    except OSError as e:  # could not start the reviewer (checkout gone, interpreter missing): a failed attempt
        ok, msg = False, f"could not start the reviewer: {type(e).__name__}: {e}"
    log(f"{name}#{n}: {msg}")
    if msg == "head moved":  # not an attempt: next round lists the new head and checks its size
        return 0
    prev = entry(state.get(str(rc["path"]), {}), n)
    tries = (prev.get("attempts", 0) if prev.get("sha") == sha else 0) + (0 if ok else 1)
    new = {"sha": sha, "reviewed": ok, "posted": ok and bool(rc.get("post")), "attempts": tries}
    if not ok and tries >= MAX_ATTEMPTS:
        new["gave_up"] = True
        log(f"{name}#{n}: giving up on {sha[:10]} after {tries} failed attempts")
    state.setdefault(str(rc["path"]), {})[str(n)] = new  # a failure below the limit is retried
    save_state(state_path, state)
    return int(ok)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="ammit watch", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, default=CONFIG, help=f"default {CONFIG}")
    ap.add_argument("--dry-run", action="store_true", help="list what would be reviewed; review nothing")
    a = ap.parse_args(argv)
    # Unwind on SIGTERM (launchd unload) so review() stops its reviewer, whichever entry point started us.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    sys.exit(run_round(load_config(a.config), dry=a.dry_run))


if __name__ == "__main__":
    main()
