#!/usr/bin/env python3
"""ammit: pull request review with a local model behind any OpenAI-compatible endpoint (llama.cpp, Ollama, LM Studio, oMLX, Unsloth Studio, a router).

  dev mode: review the working tree against the base branch, print and save a report.
  pr mode:  multi-pass review of a pull request; posts to the PR only with --post.

Standard library only. Needs `git`; pr mode needs an authenticated `gh`.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import docs_checks as D
import intent as I
import review_prompts as P

SEVERITIES = ["low", "medium", "high", "critical"]
SKIP_FILE = re.compile(
    r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|Cargo\.lock|poetry\.lock|uv\.lock)$"
    r"|\.min\.(js|css)$|\.(png|jpe?g|gif|ico|pdf|zip|gz|woff2?|ttf|bin|lock|map|svg)$"
)
MARKER = "<!-- ammit"
LEGACY_MARKER = "<!-- local-review"  # reviews posted before the rename to ammit


# ----------------------------------------------------------------------------- config

@dataclasses.dataclass
class Config:
    base_url: str = os.environ.get("REVIEW_BASE_URL", "http://localhost:3625/v1")  # LocalRouter gateway
    model: str = os.environ.get("REVIEW_MODEL", "")
    api_key: str = os.environ.get("REVIEW_API_KEY", "local")
    label: str = os.environ.get("REVIEW_LABEL", "")  # e.g. "Qwen3.8-27B MLX 8-bit"
    temperature: float = 0.2
    max_tokens: int = 32768   # reasoning models think before the JSON; 8192 cut most tier 3 passes short
    timeout: int = 1800       # whole request, seconds
    stream: bool = True       # streamed replies keep the connection busy, so gateways don't cut long passes
    idle_timeout: int = 120   # streaming: give up if no chunk arrives for this long
    retries: int = 1          # extra attempts per pass on 5xx / connection errors
    retry_delay: float = 10.0
    max_context_chars: int = 160_000
    passes: list[str] = dataclasses.field(default_factory=lambda: list(P.DEV_PASSES))
    verify: bool = False
    min_severity: str = "low"
    min_confidence: float = 0.4
    lint: bool = True
    clippy: bool = False
    tier: int = 0             # 0 = no tier preset (legacy dev/pr behaviour); 1-3 = tiered review
    tier_reason: str = ""
    docs_checks: bool = False # deterministic docs checks (tier 1 and up)
    wiki: bool = True         # include the repo's GitHub wiki in the docs pass context, when it has one


@dataclasses.dataclass
class Finding:
    file: str
    line: int
    severity: str
    category: str
    title: str
    body: str
    evidence: str = ""
    confidence: float = 0.5
    passes: list[str] = dataclasses.field(default_factory=list)
    verdict: str = ""
    duplicates: list[str] = dataclasses.field(default_factory=list)  # titles of findings merged into this one


@dataclasses.dataclass
class Result:
    findings: list[Finding]
    stats: dict
    lint: str
    notes: list[str] = dataclasses.field(default_factory=list)  # review-level remarks, such as a skipped pass


# ----------------------------------------------------------------------------- shell

def run(cmd: list[str], cwd: str | Path | None = None, check: bool = True,
        timeout: int | None = None, stdin: str | None = None) -> str:
    p = subprocess.run(cmd, cwd=cwd, input=stdin, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed ({p.returncode}): {p.stderr.strip()[:2000]}")
    return p.stdout


def log(msg: str) -> None:
    print(f"[review] {msg}", file=sys.stderr, flush=True)


@contextlib.contextmanager
def worktree(repo: str | Path, sha: str):
    """Temporary detached checkout of `sha`; leaves the user's working tree alone."""
    # `ammit watch` sets AMMIT_TAG so it can find and remove only its own checkout after a kill.
    tag = re.sub(r"[^\w.-]", "", os.environ.get("AMMIT_TAG", ""))
    tmp = tempfile.mkdtemp(prefix=f"ammit-{tag + '-' if tag else ''}")
    try:
        run(["git", "worktree", "add", "--detach", tmp, sha], cwd=repo)
        yield Path(tmp)
    finally:  # SIGTERM waits until the checkout is gone, so cleanup is never cut short
        old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            run(["git", "worktree", "remove", "--force", tmp], cwd=repo, check=False)
            shutil.rmtree(tmp, ignore_errors=True)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old)


# ----------------------------------------------------------------------------- diff

def parse_diff(diff: str) -> dict[str, dict[str, set[int]]]:
    """Map new-side path -> {"added": lines, "commentable": lines GitHub accepts on side RIGHT}."""
    files: dict[str, dict[str, set[int]]] = {}
    cur: dict[str, set[int]] | None = None
    old_left = new_left = new_no = 0
    for line in diff.splitlines():
        if old_left > 0 or new_left > 0:  # inside a hunk body
            if line.startswith("\\"):
                continue
            if line.startswith("+"):
                if cur is not None:
                    cur["added"].add(new_no)
                    cur["commentable"].add(new_no)
                new_no += 1
                new_left -= 1
            elif line.startswith("-"):
                old_left -= 1
            else:
                if cur is not None:
                    cur["commentable"].add(new_no)
                new_no += 1
                new_left -= 1
                old_left -= 1
            continue
        if line.startswith("diff --git"):
            cur = None
        elif line.startswith("+++ "):
            path = line[4:].split("\t")[0].strip()
            if path == "/dev/null":
                cur = None
            else:
                path = path[2:] if path.startswith("b/") else path
                cur = files.setdefault(path, {"added": set(), "commentable": set()})
        elif line.startswith("@@"):
            m = re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if m:
                old_left = int(m.group(1)) if m.group(1) is not None else 1
                new_no = int(m.group(2))
                new_left = int(m.group(3)) if m.group(3) is not None else 1
    return files


def default_base(repo: Path) -> str:
    out = run(["git", "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], cwd=repo, check=False).strip()
    if out:
        return out.removeprefix("refs/remotes/")
    for cand in ("origin/main", "origin/master", "main", "master"):
        if subprocess.run(["git", "rev-parse", "--verify", "--quiet", cand], cwd=repo,
                          capture_output=True).returncode == 0:
            return cand
    raise RuntimeError("Could not detect a base branch; pass --base.")


# ----------------------------------------------------------------------------- context

def numbered_context(root: Path, changed: dict[str, dict[str, set[int]]], budget: int) -> str:
    """Full new-version files with line numbers; falls back to windows around changes when large."""
    chunks: list[str] = []
    left = budget
    for path in sorted(changed, key=lambda p: -len(changed[p]["added"])):
        fp = root / path
        if SKIP_FILE.search(path) or not fp.is_file():
            continue
        try:
            lines = fp.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        body = "\n".join(f"{i}| {l}" for i, l in enumerate(lines, 1))
        if len(body) > left:
            keep: set[int] = set()
            for n in changed[path]["added"]:
                keep.update(range(max(1, n - 80), min(len(lines), n + 80) + 1))
            out, prev = [], 0
            for i in sorted(keep):
                if i != prev + 1:
                    out.append("... (lines omitted) ...")
                out.append(f"{i}| {lines[i - 1]}")
                prev = i
            body = "\n".join(out)
            if len(body) > left:
                body = body[:left] + "\n... (truncated: context budget reached) ..."
        chunks.append(f"### {path}\n{body}")
        left -= len(body)
        if left <= 0:
            log("context budget reached; remaining files are covered by the diff only")
            break
    return "\n\n".join(chunks) or "(no readable changed files)"


# Substrings, so OPENAI_APIKEY and MYSQL_PWD match too; *_URL and *_DSN often carry a password.
SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSW|.+_PWD$|CREDENTIAL|_PAT$|_DSN$|_URL$|^(AWS|GH|GITHUB|OP)_", re.I)


def linter_env() -> dict[str, str]:
    """The environment without anything that looks like a credential: linters run code from the PR."""
    return {k: v for k, v in os.environ.items() if not SECRET_ENV.search(k)}


def run_linters(root: Path, changed: list[str], clippy: bool) -> str:
    present = [p for p in changed if (root / p).is_file()]
    by_ext = lambda *exts: [p for p in present if p.endswith(exts)]
    out: list[str] = []

    def tool(name: str, cmd: list[str], timeout: int = 180) -> None:
        if not shutil.which(cmd[0]):
            return
        try:
            # Linters run code from the PR (eslint from its node_modules, cargo build scripts): no endpoint key.
            env = linter_env()
            p = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=timeout, env=env)
            text = (p.stdout + p.stderr).strip()
            if text:
                out.append(f"## {name}\n{text[:6000]}")
        except (subprocess.TimeoutExpired, OSError) as e:
            log(f"{name} skipped: {e}")

    if py := by_ext(".py"):
        tool("ruff", ["ruff", "check", "--output-format", "concise", *py])
    sh = by_ext(".sh", ".bash")
    for p in present:  # extensionless scripts with a shell shebang
        if "." not in Path(p).name:
            try:
                first = (root / p).open("rb").readline(100)
            except OSError:
                continue
            if first.startswith(b"#!") and (b"sh" in first):
                sh.append(p)
    if sh:
        tool("shellcheck", ["shellcheck", "-f", "gcc", *sh])
    if (js := by_ext(".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")) and (root / "node_modules/.bin/eslint").exists():
        tool("eslint", [str(root / "node_modules/.bin/eslint"), "-f", "unix", *js])
    if clippy and by_ext(".rs") and (root / "Cargo.toml").exists():
        tool("clippy", ["cargo", "clippy", "--quiet", "--message-format", "short"], timeout=900)
    return "\n\n".join(out)


# ----------------------------------------------------------------------------- model

class EndpointError(RuntimeError):
    """The model endpoint failed. `retryable` is True for 5xx, connection and timeout errors."""

    def __init__(self, msg: str, retryable: bool = False):
        super().__init__(msg)
        self.retryable = retryable


def chat_retry(cfg: Config, system: str, user: str, what: str) -> tuple[str, dict]:
    """chat() with up to cfg.retries extra attempts on retryable endpoint errors."""
    for attempt in range(cfg.retries + 1):
        try:
            return chat(cfg, system, user)
        except EndpointError as e:
            if not e.retryable or attempt == cfg.retries:
                raise
            log(f"{what}: {e}; retrying in {cfg.retry_delay:.0f}s ({attempt + 1}/{cfg.retries})")
            time.sleep(cfg.retry_delay)
    raise AssertionError("unreachable")


def chat(cfg: Config, system: str, user: str) -> tuple[str, dict]:
    payload = {
        "model": cfg.model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
        "stream": cfg.stream,
    }
    if cfg.stream:
        payload["stream_options"] = {"include_usage": True}
    req = urllib.request.Request(
        cfg.base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg.api_key}"},
    )
    t0 = time.time()
    try:
        if cfg.stream:
            return read_stream(cfg, req, t0)
        with urllib.request.urlopen(req, timeout=cfg.timeout) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise EndpointError(f"model endpoint returned {e.code}: {e.read().decode(errors='replace')[:1000]}",
                            retryable=e.code >= 500) from e
    except urllib.error.URLError as e:
        raise EndpointError(f"cannot reach {cfg.base_url}: {e.reason}", retryable=True) from e
    except (TimeoutError, ConnectionError) as e:  # read timeout or reset after the connection was made
        raise EndpointError(f"connection to {cfg.base_url} failed: {e!r}", retryable=True) from e
    msg = data["choices"][0]["message"]
    usage = data.get("usage") or {}
    return msg.get("content") or "", {
        "seconds": time.time() - t0,
        "prompt_tokens": usage.get("prompt_tokens", 0),
        "completion_tokens": usage.get("completion_tokens", 0),
        "finish_reason": data["choices"][0].get("finish_reason"),
        "served_model": str(data.get("model") or ""),
    }


def read_stream(cfg: Config, req: urllib.request.Request, t0: float) -> tuple[str, dict]:
    """Read an OpenAI-style SSE reply. The socket timeout is the idle limit between chunks; the overall
    limit is checked per chunk. A stream that ends with no finish_reason counts as a dropped connection."""
    content, finish, served, usage, reasoning_chunks = [], None, "", {}, 0
    deadline = t0 + cfg.timeout
    with urllib.request.urlopen(req, timeout=cfg.idle_timeout) as r:
        for raw in r:
            if time.time() > deadline:
                raise TimeoutError(f"stream ran past {cfg.timeout}s")
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            body = line[5:].strip()
            if body == "[DONE]":
                break
            try:
                chunk = json.loads(body)
            except json.JSONDecodeError:
                continue
            if chunk.get("error"):
                err = chunk["error"]
                raise EndpointError(f"stream error: {err.get('message', err) if isinstance(err, dict) else err}",
                                    retryable=True)
            served = served or str(chunk.get("model") or "")
            usage = chunk.get("usage") or usage
            for ch in chunk.get("choices") or []:
                delta = ch.get("delta") or {}
                if delta.get("content"):
                    content.append(delta["content"])
                if delta.get("reasoning_content") or delta.get("reasoning"):
                    reasoning_chunks += 1
                finish = ch.get("finish_reason") or finish
    if finish is None:
        raise ConnectionError(f"stream ended without a finish_reason after {time.time() - t0:.0f}s")
    text = "".join(content)
    return text, {
        "seconds": time.time() - t0,
        "prompt_tokens": usage.get("prompt_tokens", 0),
        # Without a usage chunk, fall back to one token per streamed chunk (a close estimate for these servers).
        "completion_tokens": usage.get("completion_tokens") or (len(content) + reasoning_chunks),
        "finish_reason": finish,
        "served_model": served,
    }


def extract_json(text: str):
    """Pull the first JSON object/array out of a model reply (handles <think> blocks and fences)."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = text.split("</think>")[-1]  # unterminated opening tag stripped by some servers
    candidates = re.findall(r"```(?:json)?\s*(.*?)```", text, flags=re.S) + [text]
    dec = json.JSONDecoder()
    for cand in candidates:
        for m in re.finditer(r"[{\[]", cand):
            try:
                obj, _ = dec.raw_decode(cand[m.start():])
                return obj
            except json.JSONDecodeError:
                continue
    return None


# ----------------------------------------------------------------------------- findings

def normalise(raw, changed: dict, root: Path, pass_name: str, extra_paths: set[str] = frozenset()) -> list[Finding]:
    if isinstance(raw, dict):
        raw = raw.get("findings", [])
    out: list[Finding] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        path = re.sub(r"^(\./|a/|b/)", "", str(item.get("file", "")).strip())
        if path not in changed and path not in extra_paths and not (root / path).is_file():
            continue  # hallucinated path
        try:
            line = int(item.get("line") or 0)
            conf = float(item.get("confidence", 0.5))
        except (TypeError, ValueError):
            continue
        sev = str(item.get("severity", "medium")).lower()
        out.append(Finding(
            file=path, line=max(line, 1), severity=sev if sev in SEVERITIES else "medium",
            category=str(item.get("category", "correctness")), title=str(item.get("title", "")).strip(),
            body=str(item.get("body", "")).strip(), evidence=str(item.get("evidence", "")).strip(),
            confidence=min(max(conf, 0.0), 1.0), passes=[pass_name],
        ))
    return out


def _tokens(f: Finding) -> set[str]:
    return set(re.findall(r"[a-z_]{4,}", f"{f.title} {f.body}".lower()))


def dedupe(findings: list[Finding]) -> list[Finding]:
    kept: list[Finding] = []
    for f in sorted(findings, key=lambda x: (-SEVERITIES.index(x.severity), -x.confidence)):
        for k in kept:
            if k.file == f.file and abs(k.line - f.line) <= 2:
                a, b = _tokens(k), _tokens(f)
                if a and b and len(a & b) / len(a | b) >= 0.3:
                    k.passes = sorted(set(k.passes + f.passes))
                    k.confidence = max(k.confidence, f.confidence)
                    break
        else:
            kept.append(f)
    return kept


def merge_duplicates(findings: list[Finding], links: dict[int, int]) -> list[Finding]:
    """Fold each finding the verify pass marked `duplicate_of` an earlier one into that one. Only links to a lower
    id count, so chains end and cannot loop. A finding is never folded into a rejected one."""
    def root(i: int) -> int:
        while i in links and 0 <= links[i] < i and findings[links[i]].verdict != "rejected":
            i = links[i]
        return i
    gone: set[int] = set()
    for i, f in enumerate(findings):
        r = root(i)
        if r == i or f.verdict == "rejected":
            continue
        k = findings[r]
        k.passes = sorted(set(k.passes + f.passes))
        k.confidence = max(k.confidence, f.confidence)
        if SEVERITIES.index(f.severity) > SEVERITIES.index(k.severity):
            k.severity = f.severity
        if f.verdict == "confirmed":
            k.verdict = "confirmed"
        k.duplicates += [f.title] + f.duplicates
        gone.add(i)
    return [f for i, f in enumerate(findings) if i not in gone]


def verify(cfg: Config, findings: list[Finding], diff: str, files: str) -> tuple[dict, dict[int, int]]:
    """Ask the model to confirm or reject each finding and to mark duplicates. Returns (stats, id -> duplicate_of)."""
    listing = json.dumps([{"id": i, **{k: getattr(f, k) for k in ("file", "line", "title", "body", "evidence")}}
                          for i, f in enumerate(findings)], indent=1)
    user = f"FINDINGS\n{listing}\n\n=====\n\nUNIFIED DIFF\n{diff}\n\n=====\n\nFILES WITH LINE NUMBERS\n{files}"
    text, st = chat_retry(cfg, P.VERIFY_SYSTEM, user, "verify pass")
    obj = extract_json(text)
    verdicts = obj.get("verdicts", []) if isinstance(obj, dict) else []
    links: dict[int, int] = {}
    for v in verdicts if isinstance(verdicts, list) else []:
        try:
            i = int(v["id"])
            if not 0 <= i < len(findings):
                continue
            findings[i].verdict = str(v.get("verdict", "")).lower()
            if v.get("duplicate_of") is not None:
                links[i] = int(v["duplicate_of"])
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    if not verdicts:
        log("verify pass returned no usable verdicts; keeping all findings")
    return st, links


def review(root: Path, diff: str, cfg: Config, title: str = "", description: str = "",
           intent: I.Intent | None = None) -> Result:
    """Core pipeline. `root` must hold the NEW version of the changed files. `intent` feeds the intent pass,
    which is skipped (with a note in the result) when it is None."""
    changed = parse_diff(diff)
    stats = {"passes": [], "seconds": 0.0, "prompt_tokens": 0, "completion_tokens": 0, "files": len(changed),
             "served_models": [], "failed_passes": [], "skipped_passes": []}
    notes: list[str] = []
    if not changed:
        if cfg.docs_checks:  # a pure delete can still leave docs pointing at the removed files
            checked = [Finding(file=d.file, line=d.line, severity=d.severity, category="docs", title=d.title,
                               body=d.body, evidence=d.evidence, confidence=d.confidence, passes=["docs-check"])
                       for d in D.check_docs(root, diff)]
            return Result(checked, stats, "", notes)
        return Result([], stats, "", notes)
    lint = run_linters(root, list(changed), cfg.clippy) if cfg.lint else ""
    files = numbered_context(root, changed, cfg.max_context_chars)
    stats["tier"], stats["tier_reason"] = cfg.tier, cfg.tier_reason
    checked: list[Finding] = []
    related, wiki_labels = "", set()
    if cfg.docs_checks:
        t0 = time.time()
        checked = [Finding(file=d.file, line=d.line, severity=d.severity, category="docs", title=d.title,
                           body=d.body, evidence=d.evidence, confidence=d.confidence, passes=["docs-check"])
                   for d in D.check_docs(root, diff)]
        stats["docs_checks"] = {"findings": len(checked), "seconds": round(time.time() - t0, 1)}
        log(f"docs checks: {len(checked)} findings in {time.time() - t0:.0f}s")
    if any(p in P.NEEDS_RELATED for p in cfg.passes):
        wiki = D.wiki_checkout(root, Path.home() / ".cache" / "ammit" / "wiki") if cfg.wiki else None
        stats["wiki"] = bool(wiki)
        related = D.related_context(root, diff, wiki, budget=min(60_000, cfg.max_context_chars // 2))
        wiki_labels = set(re.findall(r"^### (\S+)$", related, flags=re.M))
        checks = "\n".join(f"- {f.file}:{f.line} {f.title}" for f in checked) or "(none)"
        related = (f"DETERMINISTIC CHECKS (already reported; do not repeat)\n{checks}\n\n=====\n\n"
                   f"RELATED DOCS (excerpts of docs outside this change that mention the same names; "
                   f"format `<line>| <text>`)\n{related or '(none found)'}")
    if any(p in P.NEEDS_INTENT for p in cfg.passes):
        if intent:
            stats["intent"] = {"source": intent.source, "ref": intent.ref, "text": intent.text}  # kept for training
            log(f"intent from {intent.source}: {intent.ref}")
        else:
            code_lines = D.diff_facts(diff).code_lines
            stats["intent"] = {"source": None, "worth_running": code_lines >= I.WORTH_LINES
                               or len(changed) >= I.WORTH_FILES}
            stats["skipped_passes"] += [p for p in cfg.passes if p in P.NEEDS_INTENT]
            notes.append(I.missing_note(code_lines, len(changed)))
            log("no linked issue, PR description or plan file; skipping the intent pass")
    diff_text = diff if len(diff) <= cfg.max_context_chars else diff[:cfg.max_context_chars] + "\n... (diff truncated) ..."

    def account(name: str, st: dict) -> None:
        stats["passes"].append({"name": name, **st})
        for k in ("seconds", "prompt_tokens", "completion_tokens"):
            stats[k] += st[k]
        served = st.get("served_model", "")
        if served and served not in stats["served_models"]:
            stats["served_models"].append(served)
        if served and not same_model(cfg.model, served):
            log(f"WARNING: pass '{name}' asked for '{cfg.model}' but was served by '{served}' "
                "(router failover?). The footer will record the served model.")

    found: list[Finding] = []
    for name in cfg.passes:
        if name in stats["skipped_passes"]:
            continue
        log(f"pass '{name}' ...")
        try:
            extra = related if name in P.NEEDS_RELATED else intent.block() if name in P.NEEDS_INTENT else ""
            text, st = chat_retry(cfg, P.PASS_SYSTEM.get(name, P.SYSTEM),
                                  P.user_prompt(P.PASSES[name], title, description, diff_text, files, lint, extra),
                                  f"pass '{name}'")
        except EndpointError as e:
            # Keep the other passes' findings; the caller sees the gap in stats["failed_passes"].
            log(f"pass '{name}' FAILED, continuing without it: {e}")
            stats["failed_passes"].append({"name": name, "error": str(e)[:500]})
            continue
        account(name, st)
        obj = extract_json(text)
        if obj is None:
            hint = " (hit max_tokens; raise --max-tokens)" if st["finish_reason"] == "length" else ""
            log(f"pass '{name}': reply was not JSON{hint}; skipping")
            stats["failed_passes"].append({"name": name, "error": f"reply was not JSON{hint}",
                                           "finish_reason": st["finish_reason"]})
            continue
        got = normalise(obj, changed, root, name, wiki_labels)
        log(f"pass '{name}': {len(got)} findings in {st['seconds']:.0f}s")
        found += got

    if run_passes(cfg, stats) and len(stats["failed_passes"]) == len(run_passes(cfg, stats)):
        raise RuntimeError(f"every review pass failed; last error: {stats['failed_passes'][-1]['error']}")
    found = dedupe(found)
    if cfg.verify and found:
        log("verify pass ...")
        try:
            st, links = verify(cfg, found, diff_text, files)
            account("verify", st)
            before = len(found)
            found = [f for f in merge_duplicates(found, links) if f.verdict != "rejected"]
            stats["duplicates_merged"] = sum(len(f.duplicates) for f in found)
            log(f"verify: kept {len(found)} of {before} findings, {stats['duplicates_merged']} merged as duplicates")
        except EndpointError as e:
            log(f"verify pass FAILED, keeping all findings unverified: {e}")
            stats["failed_passes"].append({"name": "verify", "error": str(e)[:500]})
    found += checked  # script findings skip verify: they are facts about the repo, not model claims
    floor = SEVERITIES.index(cfg.min_severity)
    found = [f for f in found if SEVERITIES.index(f.severity) >= floor and f.confidence >= cfg.min_confidence]
    found.sort(key=lambda f: (-SEVERITIES.index(f.severity), f.file, f.line))
    return Result(found, stats, lint, notes)


def run_passes(cfg: Config, stats: dict) -> list[str]:
    """The configured review passes minus those skipped for want of input (an intent pass with no intent)."""
    return [p for p in cfg.passes if p not in stats.get("skipped_passes", [])]


# ----------------------------------------------------------------------------- output

def comment_body(f: Finding) -> str:
    tail = f" · verify: {f.verdict}" if f.verdict else ""
    if f.duplicates:
        tail += f" · {len(f.duplicates)} duplicate(s) merged"
    return (f"**[{f.severity}] {f.title}**\n\n{f.body}\n\n"
            f"<sub>{f.category} · confidence {f.confidence:.2f} · pass: {', '.join(f.passes)}{tail}</sub>")


def same_model(requested: str, served: str) -> bool:
    """Routers and servers often echo a normalised id (prefix added or dropped, case changed)."""
    a, b = requested.lower().strip(), served.lower().strip()
    if a == b or a.endswith("/" + b) or b.endswith("/" + a) or a.split("/")[-1] == b.split("/")[-1]:
        return True
    # Engines such as Unsloth Studio report the repo without the ":quant" tag that picked the file
    # (asked "org/Model-GGUF:UD-Q4_K_XL", answered "org/Model-GGUF"). A reply with a different tag still differs.
    return ":" in a and ":" not in b and same_model(a.split(":", 1)[0], b)


def footer(cfg: Config, sha: str, stats: dict) -> str:
    tps = stats["completion_tokens"] / stats["seconds"] if stats["seconds"] else 0
    label = cfg.label or cfg.model or "unspecified model"
    odd = [m for m in stats.get("served_models", []) if not same_model(cfg.model, m)]
    if odd:
        label += f" (served by: {', '.join(odd)})"
    failed = [p["name"] for p in stats.get("failed_passes", [])]
    tier = f"tier {cfg.tier} · " if cfg.tier else ""
    skipped = stats.get("skipped_passes", [])
    return (f"<sub>Automated local review · {tier}{label} · passes: {', '.join(run_passes(cfg, stats))}"
            f"{' (skipped: ' + ', '.join(skipped) + ')' if skipped else ''}"
            f"{' + verify' if cfg.verify else ''}{' + docs checks' if cfg.docs_checks else ''}"
            f"{' · **failed: ' + ', '.join(failed) + '**' if failed else ''} · commit {sha[:10]} · {stats['seconds']:.0f}s"
            f"{f' · {tps:.0f} tok/s overall' if tps else ''}</sub>\n{MARKER} sha={sha} -->")


def report(res: Result, cfg: Config, sha: str, heading: str) -> str:
    lines = [f"# {heading}", ""]
    for n in res.notes:
        lines += [n, ""]
    if not res.findings:
        lines.append("No findings above the configured thresholds.")
    for f in res.findings:
        lines += [f"## `{f.file}:{f.line}`", "", comment_body(f), ""]
        if f.evidence:
            lines += ["```", f.evidence, "```", ""]
    lines += ["---", footer(cfg, sha, res.stats)]
    return "\n".join(lines)


def save(repo: Path, name: str, text: str, res: Result) -> Path:
    out = repo / ".ammit"
    out.mkdir(exist_ok=True)
    (out / ".gitignore").write_text("*\n")
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    md = out / f"{stamp}-{name}.md"
    md.write_text(text)
    md.with_suffix(".json").write_text(json.dumps(
        {"findings": [dataclasses.asdict(f) for f in res.findings], "stats": res.stats}, indent=1))
    return md


def too_incomplete(res, cfg) -> bool:
    """True when more than half of the review passes failed, so the result says little."""
    ran = run_passes(cfg, res.stats)
    failed = {p["name"] for p in res.stats.get("failed_passes", [])} & set(ran)
    return len(failed) * 2 > len(ran)


def post_review(repo: Path, pr: int, sha: str, res: Result, cfg: Config, force: bool) -> bool:
    """Post the review; False when one for this commit is already on the PR."""
    api = f"repos/{{owner}}/{{repo}}/pulls/{pr}/reviews"
    if not force:
        existing = run(["gh", "api", api, "--paginate", "--jq", ".[].body"], cwd=repo, check=False)
        if any(f"{m} sha={sha}" in existing for m in (MARKER, LEGACY_MARKER)):
            log(f"a local review for {sha[:10]} is already on the PR; use --force to post again")
            return False
    changed = parse_diff(run(["gh", "pr", "diff", str(pr)], cwd=repo))
    inline = [f for f in res.findings if f.line in changed.get(f.file, {}).get("commentable", ())]
    rest = [f for f in res.findings if f not in inline]

    def body(extra: list[Finding]) -> str:
        head = f"**Local review:** {len(res.findings)} finding(s)." if res.findings else "**Local review:** no findings."
        failed = [p["name"] for p in res.stats.get("failed_passes", [])]
        if failed:
            head += (f" **Incomplete:** {len(failed)} of {len(run_passes(cfg, res.stats)) + int(cfg.verify)} "
                     f"passes failed ({', '.join(failed)}), so this is not a clean bill of health.")
        parts = [head] + res.notes + [f"`{f.file}:{f.line}`\n\n{comment_body(f)}" for f in extra]
        return "\n\n---\n\n".join(parts) + "\n\n" + footer(cfg, sha, res.stats)

    def send(comments: list[Finding], extra: list[Finding]) -> None:
        payload = {"commit_id": sha, "event": "COMMENT", "body": body(extra),
                   "comments": [{"path": f.file, "line": f.line, "side": "RIGHT", "body": comment_body(f)}
                                for f in comments]}
        run(["gh", "api", "--method", "POST", api, "--input", "-"], cwd=repo, stdin=json.dumps(payload))

    try:
        send(inline, rest)
    except RuntimeError as e:  # GitHub rejects the whole review if one line is not in the diff
        log(f"inline comments rejected ({str(e)[:200]}); posting everything in the review body")
        send([], res.findings)
    log(f"posted review to PR #{pr} ({len(inline)} inline, {len(rest)} in body)")
    return True


# ----------------------------------------------------------------------------- tiers and dataset

TIER_LABEL = re.compile(r"^ammit:t([123])$")


def apply_tier(cfg: Config, a: argparse.Namespace, diff: str, root: Path, labels: list[str] = ()) -> None:
    """Resolve --tier (auto, 1, 2, 3) once the diff is known. A `ammit:tN` PR label beats auto.
    Explicit --passes, --verify and --no-lint still override the preset."""
    want = getattr(a, "tier", None)
    if not want:
        return
    if want == "auto":
        lab = [int(m.group(1)) for l in labels if (m := TIER_LABEL.match(l))]
        if lab:
            cfg.tier, cfg.tier_reason = max(lab), f"PR label ammit:t{max(lab)}"
        else:
            cfg.tier, cfg.tier_reason = D.pick_tier(diff, root)
    else:
        cfg.tier, cfg.tier_reason = int(want), "--tier"
    preset = P.TIERS[cfg.tier]
    if not a.passes:
        cfg.passes = list(preset["passes"])
    if a.verify is None:
        cfg.verify = preset["verify"]
    cfg.lint = preset["lint"] and not a.no_lint
    cfg.docs_checks = True
    log(f"tier {cfg.tier} ({cfg.tier_reason}): passes {', '.join(cfg.passes)}"
        f"{' + verify' if cfg.verify else ''} + docs checks")


def dataset_path() -> Path:
    return Path(os.environ.get("REVIEW_DATASET") or Path.home() / ".local/share/ammit/runs.jsonl")


def record_run(repo: Path, kind: str, sha: str, cfg: Config, res: Result, diff: str,
               pr: int | None = None, posted: bool = False) -> None:
    """Append one line per review to the dataset file, posted or not, so runs can be labelled and reused for
    training later. Holds the diff and findings, never the API key. Disable with REVIEW_DATASET=off."""
    if os.environ.get("REVIEW_DATASET", "").lower() == "off":
        return
    here = Path(__file__).resolve().parent
    prompt_hash = __import__("hashlib").sha256(
        b"".join((here / n).read_bytes() for n in ("review_prompts.py", "docs_checks.py", "intent.py") if (here / n).exists())
    ).hexdigest()[:12]
    row = {
        "time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "kind": kind, "remote": run(["git", "remote", "get-url", "origin"], cwd=repo, check=False).strip(),
        "pr": pr, "sha": sha, "tier": cfg.tier, "tier_reason": cfg.tier_reason,
        "model": cfg.model, "label": cfg.label, "base_url": cfg.base_url, "passes": cfg.passes,
        "verify": cfg.verify, "prompt_hash": prompt_hash, "posted": posted, "stats": res.stats,
        "findings": [dataclasses.asdict(f) for f in res.findings], "diff": diff,
    }
    out = dataset_path()
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(row) + "\n").encode()
        # One os.write with SIGTERM blocked, so a watcher timeout cannot leave half a line in runs.jsonl.
        old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            fd = os.open(out, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                done = 0
                while done < len(line):  # write() may return short on a regular file too
                    done += os.write(fd, line[done:])
            finally:
                os.close(fd)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old)
    except OSError as e:
        log(f"could not append to dataset {out}: {e}")


# ----------------------------------------------------------------------------- cli

def build_config(a: argparse.Namespace, default_passes: list[str], default_verify: bool) -> Config:
    cfg = Config()
    for k in ("base_url", "model", "api_key", "label", "max_tokens", "max_context_chars",
              "min_severity", "min_confidence", "temperature"):
        if getattr(a, k, None) is not None:
            setattr(cfg, k, getattr(a, k))
    cfg.passes = a.passes.split(",") if a.passes else list(default_passes)
    if bad := [p for p in cfg.passes if p not in P.PASSES]:
        sys.exit(f"unknown pass(es): {bad}; available: {list(P.PASSES)}")
    cfg.verify = default_verify if a.verify is None else a.verify
    cfg.lint, cfg.clippy = not a.no_lint, a.clippy
    cfg.wiki = getattr(a, "wiki", True)
    if not cfg.model:
        sys.exit("set --model or REVIEW_MODEL to the model id your server exposes (see GET /v1/models)")
    if cfg.model.lower() == "auto" and not getattr(a, "allow_auto", False):
        sys.exit("model 'auto' lets the router pick (and fail over to) any provider, including cloud ones; "
                 "pin a model id, or pass --allow-auto if that is really what you want")
    return cfg


def find_intent(cfg: Config, a: argparse.Namespace, root: Path, diff: str, info: dict | None = None,
                gh_root: Path | None = None) -> I.Intent | None:
    """The intent for the intent pass, only when a pass needs it. --intent-file beats every other source."""
    if not any(p in P.NEEDS_INTENT for p in cfg.passes):
        return None
    if getattr(a, "intent_file", None):
        f = Path(a.intent_file)
        try:
            return I.Intent("plan", str(f), I._clip(f.read_text(encoding="utf-8", errors="replace")))
        except OSError as e:
            sys.exit(f"cannot read --intent-file: {e}")
    section = D.load_config(root).get("intent")
    globs = section.get("plan_files") if isinstance(section, dict) else None
    if not isinstance(globs, list) or not globs:
        globs = I.PLAN_GLOBS
    return I.find(root, list(parse_diff(diff)), info, gh_root, [str(g) for g in globs])


def cmd_dev(a: argparse.Namespace) -> None:
    repo = Path(run(["git", "rev-parse", "--show-toplevel"]).strip())
    cfg = build_config(a, P.DEV_PASSES, False)
    base = a.base or default_base(repo)
    mb = run(["git", "merge-base", base, "HEAD"], cwd=repo).strip()
    diff = run(["git", "diff", "--no-color", "--no-ext-diff", mb], cwd=repo)  # committed + staged + unstaged
    if not diff.strip():
        sys.exit(f"no changes against {base}")
    sha = run(["git", "rev-parse", "HEAD"], cwd=repo).strip()
    apply_tier(cfg, a, diff, repo)
    res = review(repo, diff, cfg, intent=find_intent(cfg, a, repo, diff))
    text = report(res, cfg, sha, f"Local review: working tree vs {base}")
    print(text)
    log(f"saved {save(repo, 'dev', text, res)}")
    record_run(repo, "dev", sha, cfg, res, diff)


def cmd_pr(a: argparse.Namespace) -> None:
    repo = Path(run(["git", "rev-parse", "--show-toplevel"]).strip())
    cfg = build_config(a, P.PR_PASSES, True)
    fields = "number,title,body,headRefOid,url,labels,closingIssuesReferences"
    info = json.loads(run(["gh", "pr", "view", *([str(a.number)] if a.number else []), "--json", fields], cwd=repo))
    pr, sha = info["number"], info["headRefOid"]
    if a.expect_sha and sha != a.expect_sha:
        log(f"head moved: expected {a.expect_sha[:10]}, PR is now at {sha[:10]}; not reviewing")
        sys.exit(4)  # `ammit watch` reschedules with the new head and its size
    diff = run(["gh", "pr", "diff", str(pr)], cwd=repo)
    head = run(["git", "rev-parse", "HEAD"], cwd=repo).strip()
    dirty = run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=repo).strip()

    labels = [l.get("name", "") for l in info.get("labels") or []]

    def go(root: Path) -> Result:
        apply_tier(cfg, a, diff, root, labels)
        return review(root, diff, cfg, info["title"], info.get("body") or "",
                      find_intent(cfg, a, root, diff, info, gh_root=repo))

    if head == sha and not dirty:
        res = go(repo)
    else:  # review exactly what GitHub has, without touching the working tree
        log(f"working tree differs from PR head {sha[:10]}; using a temporary worktree")
        run(["git", "fetch", "--quiet", "origin", f"pull/{pr}/head"], cwd=repo, check=False)
        with worktree(repo, sha) as wt:
            res = go(wt)
    text = report(res, cfg, sha, f"Local review: PR #{pr} {info['title']}")
    print(text)
    log(f"saved {save(repo, f'pr{pr}', text, res)}")
    too_many = a.post and too_incomplete(res, cfg)
    if too_many:
        log("most review passes failed; not posting a review that would look clean")
    posted = a.post and not too_many and post_review(repo, pr, sha, res, cfg, a.force)
    record_run(repo, "pr", sha, cfg, res, diff, pr=pr, posted=posted)
    if too_many:
        sys.exit(3)  # `ammit watch` counts this as a failed attempt
    if not a.post:
        log("dry run: nothing posted. Re-run with --post to publish this review to the PR.")


def main() -> None:
    # SIGTERM (for example from `ammit watch` on timeout) unwinds normally, so temporary worktrees
    # are removed by their `finally` blocks instead of being left behind.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    if len(sys.argv) > 1 and sys.argv[1] == "watch":  # `ammit watch`: see watch.py
        import watch
        watch.main(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "eval":  # `ammit eval`: see eval_harness.py
        import eval_harness
        eval_harness.main(sys.argv[2:])
        return
    ap = argparse.ArgumentParser(prog="ammit", epilog="Also: ammit watch (review new PR heads), ammit eval (score models on your past PRs).", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--base-url", help="OpenAI-compatible base URL incl. /v1 (env REVIEW_BASE_URL)")
    common.add_argument("--model", help="model id as the server lists it (env REVIEW_MODEL)")
    common.add_argument("--api-key", help="env REVIEW_API_KEY; a LocalRouter client key or sk-unsloth-... key")
    common.add_argument("--allow-auto", action="store_true",
                        help="permit model 'auto' (router chooses; may leave the machine)")
    common.add_argument("--label", help="human label recorded in the review footer, e.g. 'Qwen3.8-27B MLX 8-bit'")
    common.add_argument("--passes", help=f"comma list from: {','.join(P.PASSES)}")
    common.add_argument("--verify", action=argparse.BooleanOptionalAction, default=None,
                        help="second-opinion pass that drops rejected findings (default: on for pr, off for dev)")
    common.add_argument("--min-severity", choices=SEVERITIES)
    common.add_argument("--min-confidence", type=float)
    common.add_argument("--max-tokens", type=int)
    common.add_argument("--max-context-chars", type=int)
    common.add_argument("--temperature", type=float)
    common.add_argument("--no-lint", action="store_true", help="skip ruff/shellcheck/eslint")
    common.add_argument("--clippy", action="store_true", help="also run cargo clippy (slow on a cold build)")
    common.add_argument("--tier", choices=["auto", "1", "2", "3"],
                        help="review depth: 1 docs (2-3 min), 2 standard (4-10 min), 3 deep (10+ min); auto picks "
                             "from the diff and an ammit:tN PR label. Omit for the old dev/pr defaults")
    common.add_argument("--no-wiki", dest="wiki", action="store_false", help="skip the repo's GitHub wiki")
    common.add_argument("--intent-file", help="file stating what the change should do, for the intent pass "
                        "(default: linked issue, then PR description, then a plan file)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("dev", parents=[common], help="review working tree vs base branch (never posts)")
    d.add_argument("--base", help="base ref (default: origin's default branch)")
    d.set_defaults(fn=cmd_dev)
    p = sub.add_parser("pr", parents=[common], help="review a pull request")
    p.add_argument("number", nargs="?", type=int, help="PR number (default: PR of the current branch)")
    p.add_argument("--post", action="store_true", help="publish the review to the PR")
    p.add_argument("--force", action="store_true", help="post even if this commit was already reviewed")
    p.add_argument("--expect-sha", default="", help="exit 4 without reviewing unless the PR head is this commit")
    p.set_defaults(fn=cmd_pr)
    a = ap.parse_args()
    try:
        a.fn(a)
    except RuntimeError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
