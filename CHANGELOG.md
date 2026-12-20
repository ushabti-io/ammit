# Changelog

## Unreleased

- README header and brand images in `docs/brand/` (header, social preview, avatar), from the Ushabti brand kit.
- First public release, moved from a private repo: tiered `ammit dev` and `pr`, docs checks that need no
  model, `ammit watch` with launchd and systemd jobs, and the `ammit eval` harness with `labels.py`.
- Renamed from local-review. The command is `ammit` (`ammit dev`, `ammit pr`, `ammit watch`, `ammit eval`).
  Moving from local-review: config is now `~/.config/ammit/watch.toml`, state `~/.local/state/ammit`, the run log
  `~/.local/share/ammit/runs.jsonl`, per-repo settings `.ammit.toml`, PR labels `ammit:t1`..`ammit:t3` and
  `ammit:skip`, the Keychain service `ammit`, and the env vars `AMMIT_*`. Reviews already posted by local-review are
  still recognised, so a commit is not reviewed twice.
