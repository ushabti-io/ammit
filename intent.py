"""Find what a change is meant to do, for the tier 2 `intent` pass.

Sources, first one found wins: a linked issue, then the PR description, then a plan file. With none of
them the pass is skipped, and the review says whether it would have been worth running and what the author
can add so it runs next time. Standard library only; issue lookups go through `gh`.
"""
from __future__ import annotations

import dataclasses
import fnmatch
import json
import re
import subprocess
from pathlib import Path

MAX_CHARS = 20_000           # intent text sent to the model
MIN_DESCRIPTION_CHARS = 40   # shorter PR bodies ("wip", "fix") say too little to check against
WORTH_LINES = 30             # changed code lines at or above which a missing intent source is worth fixing
WORTH_FILES = 3

# A closing keyword followed by an issue in this repo (#12) or another (owner/repo#12), as GitHub reads them.
CLOSES = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+([\w.-]+/[\w.-]+)?#(\d+)\b", re.I)
ISSUE_URL = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/issues/(\d+)")
PLAN_GLOBS = ["PLAN.md", "*/PLAN.md", "plans/*.md", "docs/plans/*.md", "*.plan.md", "*/*.plan.md"]

SUGGESTED_DESCRIPTION = """\
## Goal
<what this change should do, in one or two sentences>

## Done when
- <behaviour a reviewer can check>

## Out of scope
- <what this PR should not change>"""


@dataclasses.dataclass
class Intent:
    source: str  # "issue", "description" or "plan"
    ref: str     # issue URL, "PR description", or the plan file's path
    text: str

    def block(self) -> str:
        names = {"issue": "LINKED ISSUE", "description": "PR DESCRIPTION", "plan": "PLAN FILE"}
        return f"INTENT ({names[self.source]}: {self.ref})\n{self.text}"


def _clip(text: str) -> str:
    text = text.strip()
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS] + "\n... (truncated) ..."


def strip_template(body: str) -> str:
    """Drop HTML comments (PR templates are full of them) and surrounding whitespace."""
    return re.sub(r"<!--.*?-->", "", body or "", flags=re.S).strip()


def issue_refs(info: dict) -> list[tuple[str, str, int]]:
    """(owner, repo, number) for each linked issue: GitHub's closing references first, then closing keywords
    in the body (GitHub links those only when the PR targets the default branch). Empty owner means this repo."""
    out: list[tuple[str, str, int]] = []
    for node in info.get("closingIssuesReferences") or []:
        m = ISSUE_URL.match(str((node or {}).get("url", "")))
        if m:
            out.append((m.group(1), m.group(2), int(m.group(3))))
    for m in CLOSES.finditer(strip_template(info.get("body") or "")):
        owner, _, name = (m.group(1) or "").partition("/")
        out.append((owner, name, int(m.group(2))))
    seen, uniq = set(), []
    for r in out:
        if r not in seen:
            seen.add(r)
            uniq.append(r)
    return uniq


def fetch_issue(repo: Path, owner: str, name: str, number: int) -> Intent | None:
    path = f"repos/{owner}/{name}/issues/{number}" if owner else f"repos/{{owner}}/{{repo}}/issues/{number}"
    try:
        p = subprocess.run(["gh", "api", path], cwd=repo, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    try:
        issue = json.loads(p.stdout or "null")
    except ValueError:
        return None
    if not isinstance(issue, dict) or "pull_request" in issue:  # "#12" can name a PR, not an issue
        return None
    title, body = str(issue.get("title") or ""), strip_template(str(issue.get("body") or ""))
    if not (title or body):
        return None
    url = str(issue.get("html_url") or f"#{number}")
    return Intent("issue", url, _clip(f"{title}\n\n{body}"))


def plan_file(root: Path, changed: list[str], description: str, globs: list[str]) -> Intent | None:
    """A plan file named in the description, else one the change touches. Paths only from the repo."""
    named = [p for p in re.findall(r"[\w./-]+\.md\b", description or "") if not p.startswith(("http", "/"))]
    candidates = named + [p for p in changed if any(fnmatch.fnmatch(p, g) for g in globs)]
    base = root.resolve()
    for rel in candidates:
        p = (root / rel).resolve()
        if base not in p.parents or not p.is_file():  # keep `../` and symlinks inside the repo
            continue
        if not any(fnmatch.fnmatch(rel, g) for g in globs) and rel not in named:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if text.strip():
            return Intent("plan", rel, _clip(text))
    return None


def find(root: Path, changed: list[str], info: dict | None = None, gh_root: Path | None = None,
         globs: list[str] | None = None) -> Intent | None:
    """Linked issue > PR description > plan file. `info` is the PR from `gh pr view` (None in dev mode)."""
    info = info or {}
    for owner, name, number in issue_refs(info):
        got = fetch_issue(gh_root or root, owner, name, number)
        if got:
            return got
    body = strip_template(info.get("body") or "")
    if len(body) >= MIN_DESCRIPTION_CHARS:
        return Intent("description", "PR description", _clip(f"{info.get('title', '')}\n\n{body}"))
    return plan_file(root, changed, body, globs or PLAN_GLOBS)  # body has template comments removed


def missing_note(code_lines: int, files: int) -> str:
    """Review text for a change with no intent source: is the check worth having here, and how to get it."""
    if code_lines >= WORTH_LINES or files >= WORTH_FILES:
        verdict = (f"It is worth running for this change ({code_lines} changed code lines in {files} file(s)): "
                   "without a stated goal, nothing checks that the code does what was asked and no more.")
    else:
        verdict = (f"For a change this small ({code_lines} changed code lines in {files} file(s)) it is "
                   "probably not worth it.")
    return ("**Intent check skipped:** no linked issue, PR description or plan file was found. " + verdict +
            " To turn it on, link an issue (`Closes #123`) or paste this into the PR description:\n\n```markdown\n"
            + SUGGESTED_DESCRIPTION + "\n```")
