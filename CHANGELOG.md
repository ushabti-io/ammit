# Changelog

## Unreleased

- Duplicate findings across passes are merged: the verify pass marks a finding that repeats an earlier one, and
  the review shows one comment naming every pass that found it. Duplicates were the main noise in tier 3 runs.
- Tier 2 and 3 run a new `intent` pass that checks the change against its linked issue, else the PR
  description, else a plan file. With none of these it is skipped, and the review says whether it was worth
  running and gives a description template. New `--intent-file` and `[intent] plan_files` in `.ammit.toml`.
- README header and brand images in `docs/brand/` (header, social preview, avatar), from the Ushabti brand kit.
- First public release, moved from a private repo: tiered `ammit dev` and `pr`, docs checks that need no
  model, `ammit watch` with launchd and systemd jobs, and the `ammit eval` harness with `labels.py`.
- Renamed from local-review. The command is `ammit` (`ammit dev`, `ammit pr`, `ammit watch`, `ammit eval`).
  Moving from local-review: config is now `~/.config/ammit/watch.toml`, state `~/.local/state/ammit`, the run log
  `~/.local/share/ammit/runs.jsonl`, per-repo settings `.ammit.toml`, PR labels `ammit:t1`..`ammit:t3` and
  `ammit:skip`, the Keychain service `ammit`, and the env vars `AMMIT_*`. Reviews already posted by local-review are
  still recognised, so a commit is not reviewed twice.
- Watcher and reviewer hardening from local reviews of this code: linters run without credential-like variables
  in their environment; `post` and `drafts` must be real booleans; `api_key_cmd` must be a list and the night
  window cannot start and end at the same time; review checkouts are cleaned up on interrupt and after a kill,
  with timeouts and checked exit codes; state is pruned only from a complete PR listing and never in a dry run;
  a non-HTTP answer on the endpoint port counts as down; `--expect-sha` is documented.
