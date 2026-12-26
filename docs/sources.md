# Where the numbers come from

[Back to the README](../README.md)

| Tool | Where the numbers come from | Fresh when |
| --- | --- | --- |
| Claude Code | `claude -p /usage --no-session-persistence` every 10 minutes (no model turn, no transcript), merged by window with the `rate_limits` saved by `claude_tee.py` from the statusLine input | always |
| Codex | `account/rateLimits/read` via `codex app-server` every 10 minutes (no thread or turn), plus the last `rate_limits` event in `~/.codex/sessions/**/rollout-*.jsonl`; the newer wins | always |
| Antigravity | Gemini quota from the agy status line or `agy -p /usage` every 10 minutes (no conversation is saved); the newer wins, apart from the conflicts below | always |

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

## Antigravity

An unchanged session redraw keeps the time the quota was first seen. The age
in the expanded notification can therefore increase between polls even with agy
open. Headless runs (`agy -p`) draw no status line, so their usage shows on the
next poll. Neither kind of session changes when that poll happens.

If a later status line reports more than one percentage point less than the
last live reading for the same unexpired window (resets within 60 seconds),
the daemon waits for live confirmation. It ignores the whole conflicting
reading, since both windows have one capture time. A successful poll can
always confirm a drop. A real drop, a change in the other window, or an update
that arrived during a poll may therefore wait for the next poll or **Refresh**.
Without a reliable reset time the collector relies on observation order.
Incomplete readings, alternating sessions and cached higher values can still
disagree with live usage.

## Codex

Codex can report several limits. The main one is shown, and another one only
while no reading of the main one is known. If a poll reports only another limit,
the last main reading stays, with its age.

## Claude Code

Claude usage can drop before its reset. The last live read is kept in
`claude-live.json`, apart from the status line readings in `claude.json`, and
wins over older ones even when it is lower, also after a restart. Status line
readings carry no server time, so an idle session may still redraw numbers from
before the drop. After a drop, a status line reading therefore counts only when
it is above the old high or belongs to a new window. While live reads fail,
growth below the old high is not shown: the last live value stays, with its age
and the error note. With `--poll-interval 0`, or without the `claude` CLI, a
drop cannot be detected and the old high stays.

Each Claude window keeps the time its percentage was first seen in that window,
so with live reads off or failing a steady percentage shows an age. If `/usage`
prints a whole number less than one point below a saved reading with decimals,
the two count as equal, which can hide a real drop of that size. If `/usage`
gives only the hour of a reset, a late answer about a finished window can show
until that hour has passed.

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
