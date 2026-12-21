"""Tier 1 checks for local_review.py: deterministic docs checks plus related-docs context for the `docs` pass.

Standard library only. Nothing here calls a model. Every check is conservative: it reports what it can show
from the repository (a link that does not resolve, an old version string still present), not guesses.
The model pass gets `related_context()` to judge what a script cannot: prose that describes old behaviour.
"""
from __future__ import annotations

import dataclasses
import fnmatch
import json
import re
import subprocess
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Python 3.10: mini_toml below covers what .ammit.toml uses
    tomllib = None  # type: ignore[assignment]

DOC_EXT = (".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc")
DOC_DIRS = ("docs/", "doc/", "wiki/", ".github/")
CHANGELOG_NAMES = ("CHANGELOG.md", "CHANGELOG", "CHANGES.md", "HISTORY.md", "NEWS.md")
VERSION_FILES = re.compile(
    r"(^|/)(pyproject\.toml|package\.json|Chart\.yaml|Cargo\.toml|setup\.cfg|VERSION|version\.txt|__init__\.py"
    r"|_version\.py|plugin\.json|manifest\.json)$"
)
VERSION_LINE = re.compile(
    r"""(?:\bversion|appVersion|__version__)["']?\s*[:=]\s*["']?v?(\d+\.\d+\.\d+(?:[-+.][0-9A-Za-z.\-]+)?)""",
    re.I,
)
LOCKFILE = re.compile(r"(^|/)(uv\.lock|poetry\.lock|Cargo\.lock|package-lock\.json|yarn\.lock|pnpm-lock\.yaml)$")
MD_LINK = re.compile(r"!?\[[^\]\n]*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)")
REF_LINK = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s|$)")
CODE_SPAN = re.compile(r"`([^`\n]+)`")
PATHLIKE = re.compile(r"^[\w.\-]+(?:/[\w.\-]+)+/?$")
DEFAULT_TIER3_LINES = 400


@dataclasses.dataclass
class DocFinding:
    file: str
    line: int
    severity: str
    title: str
    body: str
    evidence: str = ""
    confidence: float = 0.9


# ----------------------------------------------------------------------------- diff facts

@dataclasses.dataclass
class DiffFacts:
    changed: list[str]                              # new-side paths
    deleted: list[str]
    renamed: dict[str, str]                         # old -> new
    added: dict[str, list[tuple[int, str]]]         # path -> [(new line no, text)]
    removed: dict[str, list[str]]                   # path -> removed lines (old side)
    code_lines: int = 0                             # added + removed lines outside docs


def diff_facts(diff: str) -> DiffFacts:
    f = DiffFacts([], [], {}, {}, {})
    old_path = new_path = None
    new_no = old_left = new_left = 0
    for line in diff.splitlines():
        if old_left > 0 or new_left > 0:
            if line.startswith("\\"):
                continue
            path = new_path or old_path
            if line.startswith("+"):
                if new_path:
                    f.added.setdefault(new_path, []).append((new_no, line[1:]))
                new_no += 1
                new_left -= 1
                if path and not is_doc(path):
                    f.code_lines += 1
            elif line.startswith("-"):
                if old_path:
                    f.removed.setdefault(new_path or old_path, []).append(line[1:])
                old_left -= 1
                if path and not is_doc(path):
                    f.code_lines += 1
            else:
                new_no += 1
                new_left -= 1
                old_left -= 1
            continue
        if line.startswith("diff --git"):
            old_path = new_path = None
        elif line.startswith("rename from "):
            old_path = line[len("rename from "):].strip()
        elif line.startswith("rename to "):
            new_path = line[len("rename to "):].strip()
            if old_path:
                f.renamed[old_path] = new_path
                if new_path not in f.changed:
                    f.changed.append(new_path)
        elif line.startswith("--- "):
            p = line[4:].split("\t")[0].strip()
            old_path = None if p == "/dev/null" else (p[2:] if p.startswith("a/") else p)
        elif line.startswith("+++ "):
            p = line[4:].split("\t")[0].strip()
            if p == "/dev/null":
                new_path = None
                if old_path:
                    f.deleted.append(old_path)
            else:
                new_path = p[2:] if p.startswith("b/") else p
                if new_path not in f.changed:
                    f.changed.append(new_path)
        elif line.startswith("@@"):
            m = re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if m:
                old_left = int(m.group(1)) if m.group(1) is not None else 1
                new_no = int(m.group(2))
                new_left = int(m.group(3)) if m.group(3) is not None else 1
    return f


def is_doc(path: str) -> bool:
    low = path.lower()
    return low.endswith(DOC_EXT) or low.startswith(DOC_DIRS) or Path(path).name in CHANGELOG_NAMES


def version_changes(f: DiffFacts) -> list[tuple[str, str, str]]:
    """(file, old, new) for version fields changed in known version files."""
    out = []
    for path in f.changed:
        if not VERSION_FILES.search(path):
            continue
        olds = [m.group(1) for l in f.removed.get(path, []) if (m := VERSION_LINE.search(l))]
        news = [m.group(1) for _, l in f.added.get(path, []) if (m := VERSION_LINE.search(l))]
        for old, new in zip(olds, news):
            if old != new:
                out.append((path, old, new))
    return out


VERSION_TOKEN = re.compile(r"v?\d+\.\d+\.\d+(?:[-+.]?[0-9A-Za-z]+)*")


def only_version_lines(f: DiffFacts, path: str) -> bool:
    """True when every changed line differs only in version numbers (fields, pins such as "pkg>=1.2.3")."""
    mask = lambda l: VERSION_TOKEN.sub("<v>", l).strip()
    old = sorted(mask(l) for l in f.removed.get(path, []) if l.strip())
    new = sorted(mask(l) for _, l in f.added.get(path, []) if l.strip())
    return bool(old or new) and old == new


# ----------------------------------------------------------------------------- tier selection

def load_config(root: Path) -> dict:
    """Per-repo settings from .ammit.toml (all keys optional):

        [tiers]
        tier3_paths = ["src/auth/**", "deploy/helm/**"]   # any match -> tier 3
        tier3_lines = 400                                  # changed code lines above this -> tier 3
        [tests]
        command = "uv run pytest -q"                       # used by tier 3 (not built yet)
        [docs]
        changelog = false                                  # turn off the CHANGELOG checks for this repo
        [intent]
        plan_files = ["PLAN.md", "docs/plans/*.md"]        # plan files for the intent pass (intent.py)
    """
    p = root / ".ammit.toml"
    if not p.is_file():
        return {}
    try:
        text = p.read_text(encoding="utf-8")
        return tomllib.loads(text) if tomllib is not None else mini_toml(text)
    except (ValueError, OSError):  # tomllib.TOMLDecodeError is a ValueError
        return {}


def mini_toml(text: str) -> dict:
    """The subset of TOML these config files need, for Python 3.10: [section], and key = string, integer, float,
    true/false, or a one-line list of strings. Raises ValueError on anything else."""
    out: dict = {}
    cur = out
    for raw in text.splitlines():
        line = raw.split(" #")[0].strip() if not raw.strip().startswith("#") else ""
        if not line:
            continue
        if m := re.fullmatch(r"\[([\w.\-]+)\]", line):
            cur = out.setdefault(m.group(1), {})
            continue
        key, eq, val = line.partition("=")
        if not eq:
            raise ValueError(f"cannot parse: {raw}")
        key, val = key.strip(), val.strip()
        if val in ("true", "false"):
            cur[key] = val == "true"
        elif re.fullmatch(r"-?\d+", val):
            cur[key] = int(val)
        elif re.fullmatch(r"[-+]?\d+(\.\d+([eE][-+]?\d+)?|[eE][-+]?\d+)", val):  # TOML floats
            cur[key] = float(val)
        elif re.fullmatch(r'"[^"]*"', val):
            cur[key] = val[1:-1]
        elif re.fullmatch(r"\[.*\]", val):
            cur[key] = re.findall(r'"([^"]*)"', val)
        else:
            raise ValueError(f"cannot parse: {raw}")
    return out


def pick_tier(diff: str, root: Path) -> tuple[int, str]:
    """First matching rule wins: docs/version-only -> 1; sensitive path or large -> 3; else 2."""
    f = diff_facts(diff)
    paths = f.changed + f.deleted
    if not paths:
        return 1, "empty diff"
    non_doc = [p for p in paths if not is_doc(p) and not (VERSION_FILES.search(p) and only_version_lines(f, p))
               and not LOCKFILE.search(p)]
    if not non_doc:
        return 1, "only docs, version fields or lockfiles changed"
    cfg = load_config(root).get("tiers", {})
    for pat in cfg.get("tier3_paths", []):
        hit = [p for p in non_doc if fnmatch.fnmatch(p, pat)]
        if hit:
            return 3, f"{hit[0]} matches tier3_paths '{pat}'"
    limit = int(cfg.get("tier3_lines", DEFAULT_TIER3_LINES))
    if f.code_lines > limit:
        return 3, f"{f.code_lines} changed code lines (> {limit})"
    return 2, f"{len(non_doc)} code file(s), {f.code_lines} changed code lines"


# ----------------------------------------------------------------------------- deterministic checks

def git_grep(root: Path, needle: str) -> list[tuple[str, int, str]]:
    p = subprocess.run(["git", "grep", "-n", "-I", "-F", "--", needle], cwd=root, capture_output=True, text=True)
    out = []
    for l in p.stdout.splitlines():
        parts = l.split(":", 2)
        if len(parts) == 3 and parts[1].isdigit():
            out.append((parts[0], int(parts[1]), parts[2]))
    return out


def tracked_suffix(root: Path, rel: str) -> bool:
    """True when some tracked file or directory path ends with `rel` (docs often name paths from a subdir)."""
    p = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True)
    want = "/" + rel.strip("/")
    for l in p.stdout.splitlines():
        full = "/" + l
        if full.endswith(want) or (want + "/") in full:
            return True
    return False


def slugify(heading: str) -> str:
    """GitHub-style anchor for a Markdown heading."""
    h = re.sub(r"`|\*\*|__|\[([^\]]*)\]\([^)]*\)", lambda m: m.group(1) or "", heading.strip().lower())
    h = re.sub(r"[^\w\- ]", "", h)
    return h.replace(" ", "-")


def anchors(md: Path) -> set[str]:
    try:
        text = md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return set()
    seen: dict[str, int] = {}
    out: set[str] = set()
    fence = False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence:
            continue
        m = re.match(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$", line)
        if m:
            s = slugify(m.group(1))
            n = seen.get(s, 0)
            out.add(s if n == 0 else f"{s}-{n}")
            seen[s] = n + 1
    out.update(re.findall(r"""<a\s+(?:name|id)=["']([^"']+)["']""", text))
    return out


def outside_fences(lines: list[tuple[int, str]], full: list[str]) -> list[tuple[int, str]]:
    """Drop added lines that sit inside fenced code blocks of the new file."""
    inside: set[int] = set()
    fence = False
    for i, l in enumerate(full, 1):
        if l.lstrip().startswith(("```", "~~~")):
            fence = not fence
            inside.add(i)
        elif fence:
            inside.add(i)
    return [(n, l) for n, l in lines if n not in inside]


def check_link(root: Path, src: str, target: str) -> str | None:
    """Return a problem description, or None when the link resolves (or is external)."""
    if re.match(r"^[a-z][a-z0-9+.\-]*:", target, re.I) or target.startswith("//"):
        return None  # http(s), mailto, etc.: no network here
    path, _, frag = target.partition("#")
    path = path.split("?")[0]
    if not path:
        dest = root / src
    elif path.startswith("/"):
        dest = root / path.lstrip("/")
    else:
        dest = (root / src).parent / path
    try:
        dest = dest.resolve()
        dest.relative_to(root.resolve())
    except (OSError, ValueError):
        return None  # points outside the repo (for example a sibling wiki); not ours to judge
    if not dest.exists():
        return f"`{path}` does not exist"
    if frag and dest.is_file() and dest.suffix.lower() in (".md", ".markdown", ".mdx"):
        if frag.lower().startswith(("l", "user-content-")) and re.match(r"^L\d+", frag):
            return None  # line anchors on code views
        if frag not in anchors(dest):
            return f"`{dest.relative_to(root.resolve())}` has no heading for `#{frag}`"
    return None


def check_docs(root: Path, diff: str, default_branch_files: set[str] | None = None) -> list[DocFinding]:
    f = diff_facts(diff)
    out: list[DocFinding] = []

    # 1. Links on added lines of changed docs.
    for path in f.changed:
        if not path.lower().endswith((".md", ".markdown", ".mdx")) or not (root / path).is_file():
            continue
        full = (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
        for n, line in outside_fences(f.added.get(path, []), full):
            for target in [m.group(1) for m in MD_LINK.finditer(line)] + [m.group(1) for m in REF_LINK.finditer(line)]:
                if problem := check_link(root, path, target):
                    out.append(DocFinding(path, n, "medium", "Broken link", f"Link target {problem}.",
                                          line.strip()))
            # 2. Repo paths named in code spans on added lines.
            for span in CODE_SPAN.findall(line):
                s = span.strip()
                if not PATHLIKE.match(s) or s.startswith(("http", "~", "$", "/")) or re.search(r"[*<>{}]", s):
                    continue
                if "." not in Path(s.rstrip("/")).name and not s.endswith("/"):
                    continue  # bare words like `owner/repo` are too often not paths
                cands = [root / s, (root / path).parent / s]
                if not any(c.exists() for c in cands) and not tracked_suffix(root, s.rstrip("/")):
                    out.append(DocFinding(path, n, "low", "Path not found in the repo",
                                          f"`{s}` does not exist in this checkout, at the repo root, next to "
                                          "this doc, or as the end of any tracked path. If it was renamed, "
                                          "update the doc; if it lives outside the repo, ignore this.",
                                          line.strip(), 0.6))

    # 3. Docs anywhere that still link to deleted or renamed files.
    gone = {p: f.renamed.get(p) for p in f.deleted} | dict(f.renamed)
    for old, new in gone.items():
        name = Path(old).name
        for file, n, text in git_grep(root, name):
            if not is_doc(file) or file in (new or "",) or Path(file).name in CHANGELOG_NAMES:
                continue
            for target in [m.group(1) for m in MD_LINK.finditer(text)] + [m.group(1) for m in REF_LINK.finditer(text)]:
                if name in target and check_link(root, file, target):
                    hint = f" It was renamed to `{new}`." if new else " It was deleted."
                    out.append(DocFinding(file, n, "medium", f"Link to `{old}`, which this change removes",
                                          f"`{file}` still links to `{old}`.{hint}", text.strip()))

    # 4. Old version strings still present in docs after a version bump: one finding per old version.
    #    Code and tests are left out (they often hold versions as test data); the docs pass judges history.
    bumps = version_changes(f)
    by_old: dict[str, tuple[str, str]] = {}
    for vfile, old, new in bumps:
        by_old.setdefault(old, (vfile, new))
    for old, (vfile, new) in by_old.items():
        hits = [(file, n, text) for file, n, text in git_grep(root, old)
                if is_doc(file) and Path(file).name not in CHANGELOG_NAMES and file not in f.changed
                and re.search(rf"(?<![\w.]){re.escape(old)}(?![\w])", text)]
        if not hits:
            continue
        where = "\n".join(f"- `{file}:{n}`: {text.strip()[:120]}" for file, n, text in hits[:12])
        more = f"\n- ...and {len(hits) - 12} more" if len(hits) > 12 else ""
        out.append(DocFinding(hits[0][0], hits[0][1], "low", f"Docs still name version {old}",
                              f"`{vfile}` moved from {old} to {new}. These docs outside the change still name "
                              f"{old}; update any that describe the current release, leave history alone:\n"
                              f"{where}{more}", hits[0][2].strip(), 0.5))

    # 5. CHANGELOG.
    log = next((root / d / n for d in ("", "docs") for n in CHANGELOG_NAMES if (root / d / n).is_file()), None)
    if load_config(root).get("docs", {}).get("changelog", True) is False:
        log = None
    if log is not None:
        rel = str(log.relative_to(root))
        touched = [p for p in f.changed if Path(p).name in CHANGELOG_NAMES]  # docs/CHANGELOG.md counts too
        if touched:
            log, rel = root / touched[0], touched[0]
        else:
            code = any(not is_doc(p) for p in f.changed + f.deleted)
            out.append(DocFinding(rel, 1, "medium" if (bumps or code) else "low", "No CHANGELOG entry",
                                  f"`{rel}` is not part of this change. Add a line if the change is "
                                  "user-visible" + (" or ships a new version." if bumps else "."), "", 0.7))
        text = log.read_text(encoding="utf-8", errors="replace")
        for vfile, _old, new in bumps:
            if new not in text and not re.search(r"(?im)^#+\s*\[?unreleased", text):
                out.append(DocFinding(rel, 1, "medium", f"CHANGELOG has no section for {new}",
                                      f"`{vfile}` sets version {new}, but `{rel}` has neither a {new} "
                                      "heading nor an Unreleased section.", "", 0.8))
    return out


# ----------------------------------------------------------------------------- related docs for the model

def doc_files(root: Path) -> list[Path]:
    p = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True)
    return [root / l for l in p.stdout.splitlines() if is_doc(l) and l.lower().endswith(DOC_EXT)]


def keywords(f: DiffFacts) -> list[str]:
    """Names worth searching other docs for: changed file names, code spans and versions in the change."""
    words: set[str] = set()
    for p in f.changed + f.deleted + list(f.renamed):
        stem = Path(p).stem
        if len(stem) >= 4 and stem.lower() not in ("readme", "index", "changelog", "__init__"):
            words.add(Path(p).name)
    for path, lines in f.added.items():
        for _, l in lines:
            words.update(s.strip() for s in CODE_SPAN.findall(l))
    for lines in f.removed.values():
        for l in lines:
            words.update(s.strip() for s in CODE_SPAN.findall(l))
    for _, old, new in version_changes(f):
        words.update((old, new))
    return sorted(w for w in words if 4 <= len(w) <= 80 and "\n" not in w)


def related_context(root: Path, diff: str, wiki: Path | None = None, budget: int = 60_000) -> str:
    """Excerpts of docs NOT in the change that mention the change's names: where stale text hides."""
    f = diff_facts(diff)
    words = keywords(f)
    if not words:
        return ""
    sources: list[tuple[str, Path]] = [(str(p.relative_to(root)), p) for p in doc_files(root)]
    if wiki is not None and wiki.is_dir():
        sources += [(f"wiki:{p.relative_to(wiki)}", p) for p in sorted(wiki.rglob("*.md"))]
    scored = []
    for label, p in sources:
        if label in f.changed:
            continue
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        hits = [i for i, l in enumerate(lines) if any(w in l for w in words)]
        if hits:
            scored.append((len(hits), label, lines, hits))
    scored.sort(key=lambda x: -x[0])
    chunks, left = [], budget
    for _, label, lines, hits in scored:
        keep: set[int] = set()
        for i in hits[:20]:
            keep.update(range(max(0, i - 6), min(len(lines), i + 7)))
        out, prev = [], -2
        for i in sorted(keep):
            if i != prev + 1:
                out.append("...")
            out.append(f"{i + 1}| {lines[i]}")
            prev = i
        body = f"### {label}\n" + "\n".join(out)
        if len(body) > left:
            break
        chunks.append(body)
        left -= len(body)
    return "\n\n".join(chunks)


def wiki_checkout(repo: Path, cache: Path) -> Path | None:
    """Shallow clone or update the repo's GitHub wiki, if it has one. Returns None when there is none."""
    p = subprocess.run(["gh", "repo", "view", "--json", "nameWithOwner,hasWikiEnabled"], cwd=repo,
                       capture_output=True, text=True)
    if p.returncode != 0:
        return None
    info = json.loads(p.stdout)
    if not info.get("hasWikiEnabled"):
        return None
    dest = cache / info["nameWithOwner"].replace("/", "__")
    if (dest / ".git").is_dir():
        subprocess.run(["git", "pull", "--quiet", "--ff-only"], cwd=dest, capture_output=True)
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    url = f"https://github.com/{info['nameWithOwner']}.wiki.git"
    r = subprocess.run(["git", "clone", "--quiet", "--depth", "1", url, str(dest)], capture_output=True)
    return dest if r.returncode == 0 else None  # wiki enabled but no pages yet: the clone fails
