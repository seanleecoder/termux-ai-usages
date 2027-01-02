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
- Live readings now follow the same rules for every tool. `ai-usages status` and
  the notifier share them in `claude-live.json`, `codex-live.json` and
  `agy-live.json`, so a poll by one also moves the other's next poll, and a
  restart or failed polls keep the last reading. If the clock is set back, every
  tool is polled at once. An error note stays until a poll succeeds.
- Antigravity follows Claude's rules for each window: after a live reading, a
  session's number counts only when it is higher, or belongs to a new window. An
  idle session can no longer undo a drop, and a conflict in one window no longer
  holds back the other. Each window shows its own age, and a window without a
  value shows `?`. Only Gemini quota is saved. The Antigravity status line still
  shows what its own session reports.
- A Claude or Antigravity window whose reset has passed shows `?` instead of
  `reset` once a poll leaves it out. A new window that ends within an hour of the
  old one's reset is recognised.
- An Antigravity window that agy reports as `disabled`, as it does with 5h once the
  weekly limit is used up, shows `?` at the next poll instead of its last
  percentage.
- Saved Claude and Antigravity readings from the future, after the clock was set
  back, are ignored.
- Claude, Codex and Antigravity are all polled every 10 minutes by default
  (`--poll-interval 600`, before 180). Antigravity no longer backs off to 30
  minutes: headless `agy -p` runs draw no status line, so their usage could stay
  unseen that long.
- Every tool shows the age of a reading only once it is more than 15 minutes old.
  Antigravity showed it after one minute. An age that all windows share is shown
  once, at the end of the line.
- Claude usage that drops before its reset now shows on the next live poll
  instead of staying at the old high, and a restart or failed polls do not bring
  the old high back. While polls fail, growth below the old high is not shown.
- Each Claude window now shows the age of its own reading: a change in one
  window, or a redraw of the same percentage, no longer makes the other look
  new. With live polls off, a steady percentage therefore shows an age.
- The Claude and Antigravity status lines share their format and saving code in
  `statusline_common.py`, which must stay beside them. An unexpected error in
  Claude's line now prints `status: error` instead of failing.
- Corrected Claude reset times are kept, a late `/usage` answer about a finished
  window is ignored, and a percentage that `/usage` prints without its decimals
  no longer counts as a drop.
- Claude's reset times show again: `/usage` now prints them as `Dec 31 at 6:50pm`
  or `Jan 7, 2027 at 1pm`, which was not understood.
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

Older entries are in the [GitHub releases](https://github.com/seanleecoder/termux-ai-usages/releases) and in this file's Git history.
