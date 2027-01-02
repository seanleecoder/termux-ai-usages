# Where the numbers come from

[Back to the README](../README.md)

| Tool | Where the numbers come from | Fresh when |
| --- | --- | --- |
| Claude Code | `claude -p /usage --no-session-persistence` every 10 minutes (no model turn, no transcript), merged by window with the `rate_limits` saved by the bundled status line | always |
| Codex | `account/rateLimits/read` via `codex app-server` every 10 minutes (no thread or turn), plus the last `rate_limits` event in `~/.codex/sessions/**/rollout-*.jsonl`; the newer wins | always |
| Antigravity | `agy -p /usage` every 10 minutes (Gemini quota; no conversation is saved), merged by window with the `quota` saved by the bundled status line | always |

## Live readings

These rules are the same for all three tools:

- The daemon checks local files on each tick and polls a tool once the poll
  interval has passed since the last attempt ended. If the clock is set back,
  it polls at once.
- A reading gets the time its poll ended. It replaces what a session saved
  before that.
- The last successful reading is kept in `claude-live.json`, `codex-live.json`
  or `agy-live.json`, so it survives a restart. `ai-usages status` and the daemon
  share it: the daemon shows a newer one on its next tick and waits a full
  interval from it. If you use several accounts for one tool, give each its own
  `AI_USAGES_STATE`.
- After a failed poll the last good reading stays, with its age and an error
  note, or `?` when there is none. The note stays until a poll succeeds, even if
  a session saves newer usage meanwhile.
- With `--poll-interval 0`, or without the tool's CLI, only what the tool's own
  sessions saved counts, at any age, even on **Refresh**.

## Claude Code and Antigravity

The status lines of both tools save the usage that their sessions report. It
carries no server time, so an idle session may redraw old numbers. The same
rules therefore apply to each window of both tools:

- A live reading wins over older ones even when it is lower, since usage can
  drop before its reset. It is kept in the `-live.json` file, apart from what
  the status line saved, also after a restart.
- A later status line reading of the same window counts only when it is higher
  than the live one, and after a drop only above the old high. A new window
  always counts.
- Two reset times up to an hour apart mean the same window, since `/usage` can
  be imprecise. But if one had already passed and the other had not, they are
  two windows, unless they are at most a minute apart.
- The notifier can therefore show too much after a drop until the next poll or
  **Refresh**. The status lines show what their own session reports. While polls fail, growth below the old high is not shown: the
  last live value stays, with its age and the error note. With
  `--poll-interval 0`, or without the CLI, a drop cannot be detected and the old
  high stays.
- Each window keeps the time its percentage was first seen in that window. A
  redraw of the same percentage, or a change in the other window, does not make
  it look new. With live reads off or failing a steady percentage shows an age.
- If a poll prints a whole number less than one point below a saved reading
  with decimals, the two count as equal, which can hide a real drop of that size.
- A window without a value shows `?`. So does one whose reset has passed when a
  later poll leaves it out. Until its reset it keeps its last value and age. A
  saved reading from the future, after the
  clock was set back, is ignored.

If Claude's `/usage` gives only the hour of a reset, a late answer about a
finished window can show until that hour has passed.

agy may report only the seconds until a reset. An idle session can repeat an old
countdown, so only agy's own line shows it, and it is never saved as a reset
time. A countdown that ends more than an hour before the saved reset is from an
earlier window and does not count. After the saved reset, other usage counts, and
the reset time follows with the next poll. Until then the notifier can show an
idle session's old number. A new window with exactly the old percentage is
recognised at the next poll or change. Headless runs (`agy -p`) draw no status
line, so their usage shows on the next poll.

Once the weekly limit is used up, agy reports the 5h window as `disabled`. A
disabled window shows `?` until a poll reports a percentage again or a session
reports a window that began after that poll.

## Codex

Codex can report several limits. The main one is shown, and another one only
while no reading of the main one is known. If a poll reports only another limit,
the last main reading stays, with its age.

## Refresh and missing tools

**Refresh** bypasses the wait when live reads are enabled. The next wait starts
from that attempt. Neither a manual nor a scheduled probe counts as session
activity.

A tool whose CLI is missing still shows what it saved earlier (Claude's
statusLine record, Codex's session logs, agy's status line), without live
reads. If nothing at all is found, the notification says so.

These are not documented, stable interfaces: the `/usage` text of `claude` and
`agy`, the `codex app-server` JSON-RPC and the statusLine
inputs can change with any CLI update. A changed format shows up as `?` or a
note such as `gave no usage`, never as a wrong 0%.
