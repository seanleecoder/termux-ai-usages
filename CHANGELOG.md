# Changelog

## Unreleased

- The macOS LaunchAgent renderer now preserves `CODEX_HOME` and
  `CLAUDE_CONFIG_DIR` and checks that the selected Python is 3.11 or newer.
  Re-render and reload existing agents to pick up these settings.
- `run --launchd` now lets launchd retry when the lock stays busy without
  a published daemon PID. A confirmed running daemon still prevents retries.

## 0.3.0

- `install-statuslines` now also sets a Claude Code status line,
  `claude_statusline.py`, in the format agy's already matched:
  `dir · 5h 34% · 7d 61% ↻3d · ctx 42%`. It saves the plan usage itself, so it
  needs no `install-claude-hook`, and the hook leaves it unwrapped. An existing
  Claude status line is left alone; `uninstall-statuslines` restores the
  original. Restore records are kept per Claude settings profile.
- The agy/Claude format test and the byte-for-byte hook test now always run,
  against the bundled status line.

## 0.2.1

- Live Claude usage refreshes again when `/usage` includes progress such
  as `2h 53m of 5h` or `day 2 of 7`.

## 0.2.0

- The notifier can run under Termux services, whose supervisor restarts it
  after an exit. The README covers setting it up, starting it at boot with
  its own Termux:Boot script, and returning to the regular daemon.
- A failed Grok Build poll now says why when grok's error is recognized
  (timed out, sign-in needed, rate-limited, network error, plan not supported,
  grok-termux wrapper failure) instead of only `grok usage failed (exit 1)`.
  The note is chosen from a fixed list; grok's own text is still never shown.

## 0.1.0

First public release.

- Claude Code, Codex, Antigravity and Grok Build plan usage in one ongoing
  Termux notification, with a Refresh button.
- Optional Claude Code statusLine hook, and matching status lines for agy and
  Codex.
- Tools that are not installed and have left no data are hidden.
