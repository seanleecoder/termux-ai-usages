# Changelog

## Unreleased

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
