# ai-usages

Live Claude Code, Codex, Antigravity and Grok Build plan usage in an ongoing Android
notification, from Termux. Python standard library only.

```
CC 34/61 · CX –/27 · AGY 2/0 · GB 12
CC: 5h 34% ↻2h10m · 7d 61% ↻3d
CX: 5h reset · 7d 27% ↻3d (2d old)
AGY: 5h 2% ↻3h11m · 7d 0% ↻6d
GB: 1mo 12% ↻12d
```

Every number is the percent **used**. `?` means unknown (never shown as 0%),
`reset` means the window has rolled over since the last reading, and
`(2d old)` marks data older than 15 minutes. Claude shows that age beside
the affected window. In the title, `–` is a window
that has reset and `⚠` marks a window at 80% or more (also in the lines).

## Sources

| Tool | Where the numbers come from | Fresh when |
| --- | --- | --- |
| Claude Code | `claude -p /usage --no-session-persistence` every 3 minutes (no model turn, no transcript), merged by window with the `rate_limits` saved by `claude_tee.py` from the statusLine input | always |
| Codex | `account/rateLimits/read` via `codex app-server` every 3 minutes (no thread or turn), plus the last `rate_limits` event in `~/.codex/sessions/**/rollout-*.jsonl`; the newer wins | always |
| Antigravity | Gemini quota from the agy status line while a session runs, otherwise `agy -p /usage` every 3 minutes (no conversation is saved) | always |
| Grok Build | `grok usage --json` every 3 minutes. Shown when `grok` is installed: `?` with a note until a signed-in poll succeeds (signed out, failing or polling disabled), then the last reading. The reported plan period is shown in short form, such as `1mo` or `7d`. | on a successful poll |

Only the percentages and reset times are kept, in `~/.local/state/ai-usages/`.
Prompts, history and credential files are never read.

## Setup

Needs the Termux:API app and `pkg install termux-api`.

```sh
ln -s ~/src/personal/termux-ai-usages/ai-usages ~/.local/bin/ai-usages
ai-usages status                # print once
ai-usages install-claude-hook   # wrap Claude's statusLine (backup: settings.json.bak-ai-usages)
ai-usages start                 # background loop
ai-usages stop
```

The loop takes no wake lock: it pauses while the phone sleeps and updates as
soon as it wakes, so the notification is current whenever you look at it.

Before upgrading an older checkout with a running notifier, stop it with that
checkout's `ai-usages stop` and start it again after upgrading.

`install-claude-hook` keeps the existing status line output unchanged and
`uninstall-claude-hook` restores it. Re-running agent-config's
`install-statusline.py` replaces the wrapper; run `install-claude-hook` again.

The notification's **Refresh** button forces an immediate update, including
Antigravity and Grok Build. To start at boot, install Termux:Boot and add
`~/.termux/boot/ai-usages` containing `ai-usages start`. Set Termux's battery
usage to Unrestricted so Android does not pause it.
Under Termux:Boot, PATH lacks your shell's additions: the CLIs are found on
PATH or in `~/.local/bin`.

## Matching status lines

```sh
ai-usages install-statuslines     # backups: *.bak-ai-usages
ai-usages uninstall-statuslines
```

- **agy:** sets `statusLine` in `~/.gemini/antigravity-cli/settings.json` to
  `agy_statusline.py`, which prints Claude's format from agy's `quota` input:
  `dir · 5h 34% · 7d 61% ↻3d · ctx 42%` (Gemini buckets only, percent used,
  countdown from 50%). An existing custom command is left alone.
- **Codex** can only show built-in items, so its `[tui] status_line` is set to
  the same order: `project-name, five-hour-limit, weekly-limit, context-used`.
  Codex still uses its own labels.

## Tests

```sh
python3 -B -m unittest discover -s tests
```
