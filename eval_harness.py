#!/usr/bin/env python3
"""A/B local review models on your own past pull requests.

  harvest: pull existing review comments (Copilot, Codex, humans) from PRs into a draft answer key.
  run:     review each case with every model in models.json and score against the answer key.

Each case reviews the commit a comment was originally made on, so fixes pushed later in the same PR
do not hide the bug. Standard library only; needs `git` and an authenticated `gh`.
Installed as `ammit eval`.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path

import local_review as LR
import review_prompts as P


def cmd_harvest(a: argparse.Namespace) -> None:
    repo = Path(LR.run(["git", "rev-parse", "--show-toplevel"], cwd=a.repo).strip())
    out_path = Path(a.out)
    cases = json.loads(out_path.read_text()) if out_path.exists() else []
    known = {c["id"] for c in cases}
    authors = [s.lower() for s in a.authors.split(",")] if a.authors else []
    jq = ".[] | {path, line: (.original_line // .line), commit: .original_commit_id, body, user: .user.login, reply: .in_reply_to_id}"
    for pr in a.prs:
        info = json.loads(LR.run(["gh", "pr", "view", str(pr), "--json", "baseRefOid,title,url"], cwd=repo))
        raw = LR.run(["gh", "api", f"repos/{{owner}}/{{repo}}/pulls/{pr}/comments", "--paginate", "--jq", jq], cwd=repo)
        by_commit: dict[str, list[dict]] = defaultdict(list)
        for line in raw.splitlines():
            c = json.loads(line)
            if c["reply"] or not c["path"] or not c["line"] or not c["commit"]:
                continue  # replies and outdated/file-level comments have no stable anchor
            if authors and not any(s in c["user"].lower() for s in authors):
                continue
            by_commit[c["commit"]].append(c)
        for commit, comments in by_commit.items():
            cid = f"{repo.name}#{pr}@{commit[:10]}"
            if cid in known:
                continue
            cases.append({
                "id": cid, "repo": str(repo), "pr": pr, "title": info["title"],
                "base": info["baseRefOid"], "head": commit,
                "expected": [{"file": c["path"], "line": c["line"], "author": c["user"],
                              "description": c["body"].strip()[:1500], "valid": None} for c in comments],
            })
            LR.log(f"{cid}: {len(comments)} comment(s)")
    out_path.write_text(json.dumps(cases, indent=1))
    total = sum(len(c["expected"]) for c in cases)
    print(f"{out_path}: {len(cases)} case(s), {total} comment(s).\n"
          f"Next: open the file and set \"valid\" to true for real defects and false for noise or style.")


def ensure_commit(repo: str, pr: int, sha: str) -> bool:
    def have() -> bool:
        return LR.subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo,
                                 capture_output=True).returncode == 0
    if have():
        return True
    LR.run(["git", "fetch", "--quiet", "origin", f"pull/{pr}/head"], cwd=repo, check=False)
    if not have():
        LR.run(["git", "fetch", "--quiet", "origin", sha], cwd=repo, check=False)
    return have()


def match_by_location(expected: list[dict], findings: list[LR.Finding], tol: int) -> dict[int, int]:
    used: set[int] = set()
    out: dict[int, int] = {}
    for ei, e in enumerate(expected):
        cands = [(abs(f.line - e["line"]), fi) for fi, f in enumerate(findings)
                 if fi not in used and f.file == e["file"] and abs(f.line - e["line"]) <= tol]
        if cands:
            out[ei] = min(cands)[1]
            used.add(out[ei])
    return out


def match_by_judge(expected: list[dict], findings: list[LR.Finding], judge: LR.Config) -> dict[int, int]:
    used: set[int] = set()
    out: dict[int, int] = {}
    for ei, e in enumerate(expected):
        cands = [fi for fi, f in enumerate(findings) if fi not in used and f.file == e["file"]]
        if not cands:
            continue
        listing = "\n".join(f"[{fi}] line {findings[fi].line}: {findings[fi].title}. {findings[fi].body}" for fi in cands)
        user = f"KNOWN defect ({e['file']}:{e['line']}):\n{e['description']}\n\nCANDIDATES:\n{listing}"
        text, _ = LR.chat(judge, P.JUDGE_SYSTEM, user)
        obj = LR.extract_json(text)
        m = obj.get("match") if isinstance(obj, dict) else None
        if isinstance(m, int) and m in cands:
            out[ei] = m
            used.add(m)
    return out


def model_config(m: dict) -> LR.Config:
    if str(m["model"]).lower() == "auto":
        sys.exit(f"model '{m['name']}': 'auto' lets the router choose, so the A/B would not measure one model; pin an id")
    key = m.get("api_key") or (os.environ.get(m["api_key_env"], "") if m.get("api_key_env") else "") \
        or os.environ.get("REVIEW_API_KEY", "local")
    cfg = LR.Config(base_url=m["base_url"], model=m["model"], api_key=key,
                    label=m.get("label", m["name"]))
    passes = m.get("passes", "multi")
    cfg.passes = list(passes) if isinstance(passes, list) else list(P.PR_PASSES if passes == "multi" else P.DEV_PASSES)
    cfg.verify = bool(m.get("verify", False))
    for k in ("max_tokens", "temperature", "max_context_chars", "min_confidence", "min_severity", "retries", "retry_delay", "timeout", "stream", "idle_timeout"):
        if k in m:
            setattr(cfg, k, m[k])
    return cfg


def cmd_run(a: argparse.Namespace) -> None:
    cases = json.loads(Path(a.cases).read_text())
    models = json.loads(Path(a.models).read_text())
    judge = None
    if a.judge:
        jm = next((m for m in models if m["name"] == a.judge), None)
        if jm is None:
            sys.exit(f"--judge {a.judge!r} is not a name in {a.models}")
        judge = model_config(jm)
        judge.max_tokens, judge.temperature = 2048, 0.0
    if a.only:
        models = [m for m in models if m["name"] in a.only.split(",")]

    usable = []
    for c in cases:
        c["repo"] = os.path.expanduser(c["repo"])  # cases written elsewhere use ~ paths
        exp = [e for e in c["expected"] if e.get("valid") is True or (a.include_unlabeled and e.get("valid") is None)]
        if exp:
            usable.append((c, exp))
    if not usable:
        sys.exit('no labelled defects: set "valid": true on real ones in the cases file, or pass --include-unlabeled')

    if a.resume:
        if judge:
            sys.exit("--resume re-scores saved cases by location, so it cannot be combined with --judge")
        out_dir = resume_dir(a, [m["name"] for m in models])
        LR.log(f"resuming {out_dir}")
    else:
        out_dir = Path(a.out) / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        out_dir.mkdir(parents=True)
    summary = []
    try:
        for m in models:
            run_model(a, m, usable, judge, out_dir, summary)
    finally:  # write whatever finished, even after Ctrl-C or an unexpected error
        write_summary(a, judge, summary, out_dir)


def lifecycle(m: dict, action: str) -> str:
    """Run a model's optional "load"/"unload" hook from models.json. Returns "" on success, else the error.

    Hook shape: {"url": ..., "method": "POST", "body": {...} or null, "api_key_env": "ENV_NAME",
                 "timeout": seconds, "ok_status": [extra HTTP codes that count as success]}
    Both oMLX and Unsloth Studio block until a load finishes, so a 2xx reply means the model is ready.
    The key is read from the named env var at run time and never stored.
    """
    hook = m.get(action)
    if not hook:
        return ""
    headers = {"Content-Type": "application/json"}
    if hook.get("api_key_env"):
        key = os.environ.get(hook["api_key_env"], "")
        if not key:
            return f"{action}: env var {hook['api_key_env']} is not set"
        headers["Authorization"] = f"Bearer {key}"
    body = hook.get("body")
    req = urllib.request.Request(hook["url"], method=hook.get("method", "POST"), headers=headers,
                                 data=json.dumps(body).encode() if body is not None else b"")
    t0 = time.time()
    LR.log(f"{action} '{m['name']}' via {hook['url']} ...")
    try:
        with urllib.request.urlopen(req, timeout=hook.get("timeout", 1800)) as r:
            r.read()
    except urllib.error.HTTPError as e:
        if e.code not in hook.get("ok_status", []):
            return f"{action}: {hook['url']} returned {e.code}: {e.read().decode(errors='replace')[:300]}"
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        return f"{action}: cannot reach {hook['url']}: {e}"
    LR.log(f"{action} '{m['name']}' done in {time.time() - t0:.0f}s")
    return ""


def resume_dir(a: argparse.Namespace, names: list[str]) -> Path:
    """The run directory to continue: the one given, or the newest under --out with results for these models."""
    def has_results(d: Path) -> bool:
        return any((d / f"{n}.json").is_file() for n in names)

    if a.resume == "latest":
        found = sorted(d for d in Path(a.out).glob("*") if d.is_dir() and has_results(d))
        if not found:
            sys.exit(f"--resume: no run under {a.out} has results for {', '.join(names) or 'any model'}")
        d = found[-1]
    else:
        d = Path(a.resume)
        if not has_results(d):
            sys.exit(f"--resume: {d} has no results for {', '.join(names) or 'any model'}")
    # Two processes writing the same results file would overwrite each other's cases.
    for line in subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout.splitlines():
        pid, *cmd = line.split()
        if int(pid) == os.getpid() or not cmd or not Path(cmd[0]).name.lower().startswith("python") \
                or not any(c.endswith("eval_harness.py") for c in cmd) or "run" not in cmd:
            continue
        out = cmd[cmd.index("--out") + 1] if "--out" in cmd[:-1] else "eval-results"
        if Path(out).resolve() == d.resolve().parent:
            sys.exit(f"--resume: process {pid} is still running with --out {out}; stop it first")
    return d


def load_results(path: Path, usable: list) -> dict:
    """Saved per-case results, keyed by case id. The old file is copied aside first."""
    if not path.is_file():
        return {}
    shutil.copy2(path, path.with_name(f"{path.name}.before-resume-{dt.datetime.now():%Y%m%d-%H%M%S}"))
    known = {c["id"] for c, _ in usable}
    saved = {e["case"]: e for e in json.loads(path.read_text())}
    if dropped := [i for i in saved if i not in known]:
        LR.log(f"  ignoring {len(dropped)} saved case(s) that are not in this cases file")
    return {i: e for i, e in saved.items() if i in known}


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def add_up(tot: dict, entries) -> None:
    """Fill the totals from per-case results, so saved and new cases are counted the same way."""
    tot.update(expected=0, matched=0, findings=0, seconds=0.0, ctok=0, cases=0, errors=0, partial=0,
               failed_passes=defaultdict(int), full_expected=0, full_matched=0, served=set())
    for e in entries:
        if "error" in e:
            tot["errors"] += 1
            continue
        tot["cases"] += 1
        tot["expected"] += e["expected"]
        tot["matched"] += e["matched"]
        if e["partial"]:
            tot["partial"] += 1
            for p in e["failed_passes"]:
                tot["failed_passes"][p] += 1
        else:
            tot["full_expected"] += e["expected"]
            tot["full_matched"] += e["matched"]
        tot["findings"] += len(e["findings"])
        tot["seconds"] += e["stats"]["seconds"]
        tot["ctok"] += e["stats"]["completion_tokens"]
        tot["served"].update(e["stats"].get("served_models", []))


def run_model(a: argparse.Namespace, m: dict, usable: list, judge: LR.Config | None, out_dir: Path,
              summary: list) -> None:
    """Review every case with one model. Its totals go into `summary` up front, so an interrupted
    model still gets a (partial) row."""
    cfg = model_config(m)
    if a.max_tokens:
        cfg.max_tokens = a.max_tokens
    if a.retries is not None:
        cfg.retries = a.retries
    if a.no_stream:
        cfg.stream = False
    tot = {"skipped": 0,
           "config": str(m.get("config") or ""), "max_tokens": cfg.max_tokens, "stream": cfg.stream, "model": cfg.model}
    results: dict = {}   # case id -> per-case result, in the order reviewed
    unmatched: dict = {}  # case id -> lines for the -unmatched.md file
    path = out_dir / f"{m['name']}.json"

    def record(case_id: str, exp: list, entry: dict, matches: dict | None = None) -> None:
        if "findings" in entry:
            found = [LR.Finding(**f) for f in entry["findings"]]
            if matches is None:
                matches = match_by_location(exp, found, a.line_tolerance)
            entry.update(expected=len(exp), matched=len(matches),
                         missed=[exp[i] for i in range(len(exp)) if i not in matches])
            hit = set(matches.values())
            unmatched[case_id] = [f"- **{case_id}** `{f.file}:{f.line}` [{f.severity}] {f.title}: {f.body}"
                                  for fi, f in enumerate(found) if fi not in hit]
        results[case_id] = entry
        add_up(tot, results.values())

    def flush() -> None:  # after every case, so an interrupted run can be continued with --resume
        write_atomic(path, json.dumps(list(results.values()), indent=1))
        write_atomic(out_dir / f"{m['name']}-unmatched.md", "\n".join(
            [f"# Unmatched findings: {m['name']}", "",
             "Not in the answer key. Each one is either a false positive or a real bug the key missed.", "",
             *(line for lines in unmatched.values() for line in lines)]))

    add_up(tot, [])
    summary.append((m["name"], tot))
    todo = usable
    if a.resume:
        saved = load_results(path, usable)
        for c, exp in usable:
            if c["id"] in saved:
                record(c["id"], exp, saved[c["id"]])
        for k, now in (("max_tokens", cfg.max_tokens), ("stream", cfg.stream), ("config", tot["config"])):
            if any(k in e and e[k] != now for e in saved.values()):
                LR.log(f"  WARNING: some saved cases used a different {k}; the summary mixes both settings")
        if odd := [i for i in tot["served"] if not LR.same_model(cfg.model, i)]:
            sys.exit(f"--resume: saved cases were answered by {', '.join(odd)}, not {cfg.model}")
        done = {i for i, e in saved.items() if "error" not in e and (a.resume_keep_partial or not e.get("partial"))}
        # Failed cases are reviewed again; their saved result counts until the new one replaces it.
        todo = [(c, exp) for c, exp in usable if c["id"] not in done]
        LR.log(f"{m['name']}: {len(done)} case(s) already done, {len(todo)} to go "
               f"({sum(c['id'] in saved for c, _ in todo)} of them partial or failed last time)")
        if not todo:
            flush()
            return
    if a.pause:
        input(f"\nLoad '{m['name']}' in your server, then press Enter ...")
    if not a.no_lifecycle:
        err = lifecycle(m, "load")
        if err:
            LR.log(f"  {err}; skipping {m['name']}")
            tot["load_error"] = err
            return
    try:
        for c, exp in todo:
            LR.log(f"{m['name']} :: {c['id']}")
            if not ensure_commit(c["repo"], c["pr"], c["head"]):
                LR.log(f"  commit {c['head'][:10]} not available (force-pushed away?); skipping")
                tot["skipped"] += 1
                continue
            try:
                diff = LR.run(["git", "diff", "--no-color", "--no-ext-diff", f"{c['base']}...{c['head']}"], cwd=c["repo"])
                with LR.worktree(c["repo"], c["head"]) as wt:
                    res = LR.review(wt, diff, cfg, c.get("title", ""))
                matches = match_by_judge(exp, res.findings, judge) if judge else match_by_location(exp, res.findings, a.line_tolerance)
            except Exception as e:  # noqa: BLE001 - one bad case must not end the run
                LR.log(f"  failed: {e}")
                if "findings" not in results.get(c["id"], {}):  # never replace a partial result with an error
                    record(c["id"], exp, {"case": c["id"], "config": tot["config"], "error": str(e)[:1000]})
                flush()
                continue
            failed = [p["name"] for p in res.stats.get("failed_passes", [])]
            record(c["id"], exp, {"case": c["id"], "config": tot["config"], "max_tokens": cfg.max_tokens,
                                  "stream": cfg.stream, "expected": len(exp), "matched": len(matches),
                                  "partial": bool(failed), "failed_passes": failed, "missed": [],
                                  "findings": [dataclasses.asdict(f) for f in res.findings], "stats": res.stats}, matches)
            flush()
            LR.log(f"  {len(matches)}/{len(exp)} known defects, {len(res.findings)} findings, {res.stats['seconds']:.0f}s"
                   f"{'  PARTIAL (failed: ' + ', '.join(failed) + ')' if failed else ''}")
    finally:
        flush()
        if not a.no_lifecycle:
            err = lifecycle(m, "unload")  # free memory before the next model loads
            if err:
                LR.log(f"  {err} (continuing)")


def served_cell(t: dict) -> str:
    """Served ids, with any that is not the requested model flagged (a router swap or wrong model loaded)."""
    ids = sorted(t.get("served", ()))
    return ", ".join(i if LR.same_model(t["model"], i) else f"{i} (NOT the requested model)" for i in ids) or "n/a"


def write_summary(a: argparse.Namespace, judge: LR.Config | None, summary: list, out_dir: Path) -> None:
    def frac(n: int, d: int) -> str:
        return f"{n}/{d} ({100 * n / d:.0f}%)" if d else "n/a"

    rows = ["| Model | Cases | Partial | Recall | Recall (complete cases) | Precision (lower bound) | Findings "
            "| Min/case | Out tok/s | Errors | Served by |",
            "|---|---|---|---|---|---|---|---|---|---|---|"]
    for name, t in summary:
        prec = f"{100 * t['matched'] / t['findings']:.0f}%" if t["findings"] else "n/a"
        mins = f"{t['seconds'] / t['cases'] / 60:.1f}" if t["cases"] else "n/a"
        tps = f"{t['ctok'] / t['seconds']:.0f}" if t["seconds"] and t["ctok"] else "n/a"
        fp = ", ".join(f"{p} x{n}" for p, n in sorted(t["failed_passes"].items()))
        errs = ", ".join(s for s in ("load failed" if t.get("load_error") else "",
                                     f"{t['errors']} case(s)" if t["errors"] else "",
                                     f"{t['skipped']} skipped" if t["skipped"] else "",
                                     f"passes failed: {fp}" if fp else "") if s) or "0"
        rows.append(f"| {name} | {t['cases']} | {t['partial']} | {frac(t['matched'], t['expected'])} "
                    f"| {frac(t['full_matched'], t['full_expected'])} | {prec} | {t['findings']} | {mins} | {tps} "
                    f"| {errs} | {served_cell(t)} |")
    how = f"LLM judge ({a.judge})" if judge else f"same file, within {a.line_tolerance} lines"
    def launch_line(name: str, t: dict) -> str:
        cfg = f"`{t['config']}`" if t["config"] else "(not recorded)"
        err = f" **LOAD FAILED: {t['load_error']}**" if t.get("load_error") else ""
        return f"- **{name}**: `{t['model']}`, max_tokens {t['max_tokens']}, {'streamed' if t.get('stream', True) else 'not streamed'}, config: {cfg}{err}"

    launch = ["## Launch settings", "", *(launch_line(name, t) for name, t in summary)]
    text = "\n".join(["# Local review eval", "", *rows, "", *launch, "",
                      f"Matching: {how}.",
                      "Partial cases had at least one pass fail after a retry; their other passes still count. "
                      "Recall counts every case; Recall (complete cases) leaves partial ones out, so a gap between "
                      "the two shows how much the failed passes cost. A failed verify pass leaves findings "
                      "unverified, which can lower precision.",
                      "Precision is a lower bound: a finding outside the answer key may still be a real bug. "
                      "Read the `-unmatched.md` files before concluding a model is noisy.",
                      "Out tok/s is wall-clock and includes prompt processing, so it understates decode speed.",
                      "Served by is the model id the endpoint reported; more than one id per row means a router "
                      "swapped models mid-run and that row does not measure one model."])
    (out_dir / "summary.md").write_text(text)
    print("\n" + text + f"\n\nDetails: {out_dir}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="ammit eval", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("harvest", help="build a draft answer key from existing PR review comments")
    h.add_argument("prs", nargs="+", type=int)
    h.add_argument("--repo", default=".", help="path to the local clone (default: current directory)")
    h.add_argument("--authors", help="comma list of login substrings to keep, e.g. 'copilot,codex'")
    h.add_argument("--out", default="cases.json", help="appended to if it exists")
    h.set_defaults(fn=cmd_harvest)
    r = sub.add_parser("run", help="review every case with every model and score")
    r.add_argument("--cases", default="cases.json")
    r.add_argument("--models", default="models.json")
    r.add_argument("--only", help="comma list of model names to run")
    r.add_argument("--judge", help="name of a model in models.json used to match findings to known defects")
    r.add_argument("--line-tolerance", type=int, default=5, help="used when no --judge is given")
    r.add_argument("--include-unlabeled", action="store_true", help='also count comments whose "valid" is still null')
    r.add_argument("--pause", action="store_true", help="wait for Enter before each model (to swap what is loaded)")
    r.add_argument("--no-stream", action="store_true", help="ask for whole replies instead of streamed ones")
    r.add_argument("--no-lifecycle", action="store_true", help="ignore the models' load/unload hooks")
    r.add_argument("--max-tokens", type=int, help="override every model's max_tokens (models.json key \"max_tokens\")")
    r.add_argument("--retries", type=int, help="extra attempts per pass on 5xx/connection errors (default 1)")
    r.add_argument("--out", default="eval-results")
    r.add_argument("--resume", nargs="?", const="latest", metavar="DIR",
                   help="continue an interrupted run: DIR, or the newest run under --out. Finished cases are kept; "
                        "partial and failed ones are reviewed again")
    r.add_argument("--resume-keep-partial", action="store_true", help="with --resume, keep partial cases as they are")
    r.set_defaults(fn=cmd_run)
    a = ap.parse_args(argv)
    try:
        a.fn(a)
    except RuntimeError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
