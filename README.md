<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/header-dark.png">
  <img alt="ammit: pull request review with a model that runs on your own machine. An Ushabti tool." src="docs/brand/header-light.png" width="100%">
</picture>

# ammit

In the Egyptian weighing of the heart, Ammit ate the hearts that failed. This one eats bad code before it merges.

Pull request review with a model that runs on your own machine. Point it at any OpenAI-compatible server
(llama.cpp's `llama-server`, Ollama, LM Studio, oMLX, Unsloth Studio, vLLM, or a router in front of them), and it
reviews a working tree or a GitHub PR, sized to the change, and posts the result as a normal PR review.

Why it exists: hosted reviewers (Copilot, Codex and others) have usage limits, and some code should not leave the
machine. ammit is the reviewer you run when either applies. It is built around three ideas:

- **Size the review to the change.** A docs-only PR gets a 2 to 3 minute docs check; a large change to sensitive
  paths gets every pass. See [Tiered reviews](#tiered-reviews---tier).
- **Check facts without a model.** Broken links and anchors, paths that do not exist, docs still naming an old
  version, a missing CHANGELOG entry: plain scripts find these, so the model spends its time on logic.
- **Measure the model on your own code.** `ammit eval` turns review comments already left on your past PRs
  into an answer key, then scores each model against it. See [Pick a model](#pick-a-model-ammit-eval).

Python 3.10+, standard library only. Needs `git`; PR features need an authenticated [`gh`](https://cli.github.com).
Optional and used when found on PATH: `ruff`, `shellcheck`, project-local `eslint`, `cargo clippy` (`--clippy`).
GitHub is the only host supported today.

## Install

```bash
uv tool install git+https://github.com/ushabti-io/ammit     # or: pipx install git+https://...
# for development, from a clone:
uv tool install --editable .
```

An editable install follows the clone; a plain install is a copy and goes stale when you pull.

## Point it at a model

```bash
export REVIEW_BASE_URL=http://localhost:8080/v1     # your server's OpenAI-compatible base URL
export REVIEW_API_KEY=<key, if your server needs one>
curl -s -H "Authorization: Bearer $REVIEW_API_KEY" $REVIEW_BASE_URL/models   # find the exact model id
export REVIEW_MODEL=<that id>
export REVIEW_LABEL="<model name for the review footer>"
```

Common base URLs (check your server's docs; ports are configurable):

| Server | Typical base URL |
| --- | --- |
| llama.cpp `llama-server` | `http://localhost:8080/v1` |
| Ollama | `http://localhost:11434/v1` |
| LM Studio | `http://localhost:1234/v1` |
| A router such as LocalRouter | the router's gateway URL; this was the default during development, `http://localhost:3625/v1` |

Things that matter, especially with a router in the middle:

- **Pin a model id; never use `auto`.** A router's `auto` can fail over to another provider, including a cloud one:
  your code leaves the machine and the review is from a different model. Both commands refuse `auto`
  (`ammit` has `--allow-auto` if you really want it).
- **Failover is detected.** Each reply's `model` field is checked; if it differs from what was asked for, a warning
  is printed and the PR footer says `(served by: ...)`. The eval summary has a "Served by" column for the same reason.
- **Timeouts.** A dense 27B model doing six passes on a big PR can take minutes per call. ammit waits up to
  30 minutes per request, but a router or server may cut a request off sooner. For long reviews, point
  `REVIEW_BASE_URL` at the server itself rather than a router with a short timeout.
- **Context length.** Many servers fix the context at load time. If replies stop with `finish_reason: length` or
  JSON comes back truncated, raise the context there, or lower `--max-context-chars` / `--max-tokens`.

## Dev-time pass (never posts)

```bash
ammit dev                # working tree (committed + staged + unstaged) vs base branch
ammit dev --base origin/develop --verify
```

One `general` pass. Untracked files are not in the diff until you `git add` them.
Reports land in `.ammit/` (self-ignored by git).

## PR pass (record)

```bash
ammit pr            # PR of the current branch, dry run
ammit pr 42 --post  # publish as a COMMENT review
```

Six passes (general, security, errors, concurrency, contract, tests) plus a verify pass that drops
rejected findings. Passes often report one defect in different words; verify also marks each finding that
repeats an earlier one, and ammit folds the two into one comment that lists every pass that found it
(`pass: errors, general · 1 duplicate(s) merged`). Without verify, only findings on nearly the same line with
similar wording are merged. If your checkout is not exactly at the PR head, it reviews in a temporary worktree.
Findings on lines inside the diff become inline comments; the rest go in the review body.
A hidden marker with the commit SHA prevents double-posting the same commit (`--force` overrides).

Useful knobs: `--passes general,security`, `--no-verify`, `--min-severity medium`,
`--min-confidence 0.6`, `--max-tokens`, `--max-context-chars`, `--no-lint`. `--expect-sha SHA` reviews only if
the PR head is still that commit and otherwise exits 4; `ammit watch` passes it so a head that moved is not reviewed.

## Tiered reviews (`--tier`)

`--tier auto|1|2|3` on `dev` or `pr` sizes the review to the change. Without `--tier`, `dev` and `pr`
behave as above.

| Tier | Budget (estimate) | Runs |
| --- | --- | --- |
| 1 docs | 2 to 3 min | docs checks (scripts) + one `docs` model pass, no verify, no linters |
| 2 standard | 4 to 10 min | docs checks + linters + `general`, `intent`, `contract`, `docs` + verify (`docstrings` not built yet) |
| 3 deep | 10 min and up | docs checks + linters + the six PR passes + `intent` + `docs` + verify (test runs not built yet) |

```bash
ammit pr 42 --tier auto --post   # tier from the diff, or an ammit:t1/t2/t3 PR label
ammit dev --tier 1               # docs check of the working tree
```

`auto` picks tier 1 when every changed file is docs, a CHANGELOG, a lockfile, or a version file whose lines
differ only in version numbers. It picks tier 3 for paths in `tier3_paths` or more than 400 changed code lines,
and tier 2 otherwise. A `ammit:tN` label on the PR wins over the diff. `--passes`, `--verify` and
`--no-lint` still override a tier.

The `intent` pass checks the change against what it was meant to do: requirements it misses, behaviour that
contradicts them, and changes nobody asked for. It reads the first of these that exists: the linked issue
(GitHub's closing references, or `Closes #12` / `Fixes owner/repo#12` in the description), the PR description
(40 characters or more once template comments are removed), then a plan file the description names or the change
touches (`PLAN.md`, `plans/*.md`, `docs/plans/*.md`, `*.plan.md`; set your own with `plan_files`).
`--intent-file PATH` overrides all three, which is how `dev` gets one. With none, the pass is skipped and the
review says whether it would have been worth running for a change that size, with a description template to
paste into the PR.

The docs checks (`docs_checks.py`) need no model and report facts: links and `#anchors` on added lines that do
not resolve, repo paths in code spans that do not exist, docs that still link to deleted or renamed files, docs
that still name the old version after a bump (one grouped finding, low severity: history is often fine), and a
missing CHANGELOG entry or version section. The `docs` pass also sees excerpts of other docs that mention the
change's names, including the repo's GitHub wiki when it has one (shallow clone cached in
`~/.cache/ammit/wiki`; `--no-wiki` skips it).

Per-repo settings live in `.ammit.toml` at the repo root (all optional):

```toml
[tiers]
tier3_paths = ["src/auth/**", "deploy/helm/**"]
tier3_lines = 400
[docs]
changelog = false   # this repo keeps no CHANGELOG
[intent]
plan_files = ["notes/*.md"]   # where plan files live, if not the defaults
```

Every run, posted or not, appends one JSON line to `~/.local/share/ammit/runs.jsonl` (tier, model, prompt
hash, stats, findings and the diff) to build a dataset for later training. `REVIEW_DATASET=<path>` moves it;
`REVIEW_DATASET=off` turns it off. Tests: `python -m unittest test_local_review test_docs_checks test_watch test_intent`.

## Watching for new PRs (`ammit watch`)

`ammit watch` runs one round: it lists open PRs in the repos you name, picks heads it has not reviewed, and
runs `local_review.py pr N --tier auto` on each (with `--post` when `post = true`). launchd runs a round every
5 minutes. Rounds never overlap (lock file), a round is skipped when the model endpoint does not answer, and the
last reviewed head per PR is kept in `~/.local/state/ammit/watch-state.json`. A failed review is tried
again next round, twice at most per head. `AMMIT_WATCH_CONFIG` moves the config file and
`AMMIT_STATE` moves the state directory.

`authors` is required: a review checks the PR out and runs linters from it (eslint from its `node_modules`,
cargo build scripts), so only list logins you trust to run code on this machine. There is no "any author" setting.

Skip rules: drafts (unless `drafts = true`), authors not in `authors`, a `ammit:skip` label, a head already
reviewed, and PRs over `max_lines_day` changed lines outside the `night` window (they wait for it). A
`ammit:t1`, `t2` or `t3` label sets the tier.

### macOS (launchd)

```bash
uv tool install --editable /path/to/ammit                   # puts ammit on PATH
mkdir -p ~/.config/ammit
cp launchd/watch.example.toml ~/.config/ammit/watch.toml    # then edit repos, authors, post
# Store the endpoint key in the login Keychain once (launchd jobs cannot prompt):
security add-generic-password -U -s ammit -a "$USER" -w
export REVIEW_BASE_URL=http://localhost:8080/v1 REVIEW_MODEL=<model id>   # the dry run needs these too
ammit watch --dry-run                                        # lists what it would review
launchd/install.sh --base-url "$REVIEW_BASE_URL" --model "$REVIEW_MODEL" --label "<name for the footer>"
tail -f ~/Library/Logs/ammit/watch.log
```

launchd never rotates `watch.log`. An idle round writes a line or two per repo every 5 minutes, and each review
adds its pass summary, so it grows by a few hundred KB a week. To rotate it, add a line to
`/etc/newsyslog.d/ammit.conf` such as `/Users/<you>/Library/Logs/ammit/watch.log 644 3 5120 * N`
(keep 3 files of 5 MB). `launchd/install.sh --uninstall` removes the job.

### Linux (systemd user timer)

```bash
uv tool install --editable /path/to/ammit
mkdir -p ~/.config/ammit ~/.config/systemd/user
cp launchd/watch.example.toml ~/.config/ammit/watch.toml    # set api_key_cmd to the secret-tool line
secret-tool store --label=ammit service ammit         # paste the key once; skip if no key
cp systemd/ammit-watch.service systemd/ammit-watch.timer ~/.config/systemd/user/
# edit REVIEW_BASE_URL, REVIEW_MODEL and REVIEW_LABEL in the .service file, then:
systemctl --user daemon-reload
systemctl --user enable --now ammit-watch.timer
journalctl --user -u ammit-watch -f
```

Run `loginctl enable-linger "$USER"` if the timer should run while you are logged out.

On both, the key is read at run time by `api_key_cmd`, or from `REVIEW_API_KEY` if set; it is never written into
the job file or the config.

### Incomplete reviews

The default `--max-tokens` is 32768, because reasoning models think before they write the JSON; at 8192
most passes on a large PR ran out of tokens. When some passes still fail, the posted header says how many.
When more than half fail, `ammit pr --post` posts nothing and exits 3; when every pass fails it
exits 1 with an error. The watcher counts both as failed attempts. The watcher counts that as a
failed attempt and stops retrying a head after two. A head first reviewed with `post = false` is reviewed
and posted again once `post` is turned on.

## Pick a model (`ammit eval`)

A/B models on your own past pull requests.

```bash
# 1. Draft an answer key from review comments already left (by bots, people, or both)
ammit eval harvest 12 15 23 --repo ~/src/myrepo --authors copilot,codex

# 2. Label it: set "valid": true for real defects, false for noise. This step is the benchmark.
#    Or label in a spreadsheet: uv run --with openpyxl python labels.py export cases.json labels.xlsx
#    and, after filling the "valid" column, python labels.py merge cases.json labels.xlsx

# 3. Describe the models (copy models.example.json to models.json), then run
ammit eval run --pause                 # --pause waits so you can swap the loaded model
ammit eval run --judge model-a         # semantic matching instead of line proximity
```

Each case reviews the commit a comment was originally written on, so later fixes in the PR do not hide it.
Outputs land in `eval-results/<timestamp>/`: `summary.md`, per-model JSON, and `<model>-unmatched.md`.
An entry in `models.json` can carry optional `load` / `unload` blocks (`url`, `body`, `api_key_env`, `timeout`,
`ok_status`) so the harness loads each model before its cases and unloads it after; `--no-lifecycle` ignores them.

Reading the numbers:
- Recall is against your labelled defects only.
- Precision is a lower bound; unmatched findings may be real bugs the key missed. Skim the unmatched file.
- Without `--judge`, a match means same file within 5 lines, which can over-count.
- With `--judge`, a local model grades local models. Spot-check its matches.
- 15 to 20 cases gives a direction, not a statistically tight ranking. Run twice to see variance.

**Your answer key is private data.** `cases.json`, label sheets, `models.json` and `eval-results/` hold your review
comments and code; this repo's `.gitignore` keeps them out, and you should do the same wherever you keep them.

## Development

```bash
python -m unittest test_local_review test_docs_checks test_watch test_intent
```

CI runs the same tests on Python 3.10 and 3.13.

## License

[Apache-2.0](LICENSE).
