# Changelog

## Unreleased

- **Breaking:** `install-claude-hook` and `uninstall-claude-hook` are removed. Run
  `uninstall-claude-hook` with 0.4.0 before you upgrade, then use the bundled line
  (`install-statuslines`) or your own. Without the bundled line, Claude usage comes
  from `claude -p /usage`.
- **Breaking:** `start` and `stop` are removed. Run `ai-usages stop` before you
  upgrade. Then use the supervised Termux service in `docs/services.md`, the macOS
  LaunchAgent (stop it with `launchctl bootout`), or `ai-usages run` in a terminal.
- Grok Build support is removed: `grok` is no longer run and its usage is no longer
  shown.
- Claude usage that drops before its reset now shows on the next live poll
  instead of staying at the old high. Live readings are kept in the new
  `claude-live.json`, so a restart or failed polls do not bring the old high
  back. While polls fail, growth below the old high is not shown.
- Each Claude window now shows the age of its own reading: a change in one
  window, or a redraw of the same percentage, no longer makes the other look
  new. With live polls off, a steady percentage therefore shows an age.
- Corrected Claude reset times are kept, a late `/usage` answer about a finished
  window is ignored, and a percentage that `/usage` prints without its decimals
  no longer counts as a drop.
- The README is now a short start page. Services, status lines, macOS, sources and
  privacy have their own pages in `docs/`.

## 0.4.0

- Idle Antigravity polls now back off to 30 minutes by default. Fresh session
  readings reset the delay, and Refresh bypasses it. The bundled status line
  ignores the collector's own probes when saving quota. Notifications and the
  menu bar show the age of cached Antigravity readings after one minute.

- The macOS LaunchAgent renderer now preserves `CODEX_HOME` and
  `CLAUDE_CONFIG_DIR` and checks that the selected Python is 3.11 or newer.
  Re-render and reload existing agents to pick up these settings.
- `run --launchd` now lets launchd retry when the lock stays busy without
  a published daemon PID. A confirmed running daemon still prevents retries.
- The LaunchAgent renderer now also honours `AI_USAGES_STATE` for the agent's
  state, working directory and log, and the menu bar plugin reads that state
  directory from the installed plist. `ai-usages stop` in a shell with the same
  setting stops the agent again. Re-render and reload existing agents.
- Under `run --launchd`, a notification configuration error exits 0, so launchd
  stops instead of retrying it every 30 seconds.
- The menu bar plugin no longer probes Apple's `/usr/bin/python3`, which opens
  the Command Line Tools installer on Macs without them.
- Snapshots record when collection finished, so consecutive slow CLI polls no
  longer mark a healthy daemon "(stale)".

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
