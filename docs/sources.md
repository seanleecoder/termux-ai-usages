# Where the numbers come from

[Back to the README](../README.md)

| Tool | Where the numbers come from | Fresh when |
| --- | --- | --- |
| Claude Code | `claude -p /usage --no-session-persistence` every 3 minutes (no model turn, no transcript), merged by window with the `rate_limits` saved by `claude_tee.py` from the statusLine input | always |
| Codex | `account/rateLimits/read` via `codex app-server` every 3 minutes (no thread or turn), plus the last `rate_limits` event in `~/.codex/sessions/**/rollout-*.jsonl`; the newer wins | always |
| Antigravity | Gemini quota from the agy status line or `agy -p /usage` with idle backoff (no conversation is saved) | on a fresh status line or successful poll |

## Antigravity

The daemon checks local files on each tick. `ai-usages status` and the daemon
share successful `agy -p /usage` readings through `agy-live.json`. A successful
poll takes precedence over status lines saved up to and including its completion.
The daemon picks up a newer shared poll on its next tick without having to run
agy again. With `--poll-interval 0` or no agy executable, the daemon only uses
`agy-statusline.json`, at any age, even on **Refresh**.

An unchanged session redraw keeps the time the quota was first seen. The age
in the expanded notification can therefore increase even with agy open.
Without a fresh change, the default waits between live polls are **3, 6, 12,
24, then 30 minutes**, including after failures. A fresh accepted change resets
the wait and supplies the reading for up to one base interval. Even if changes
keep arriving, the daemon checks live usage on the first tick after 30 minutes
since the last attempt or newer shared success. A longer configured base
interval replaces the 30-minute cap. This uses the existing loop, not a new
timer. The cap limits the wait between attempts, not the age of a successful
reading if polls fail or the device sleeps.

If a later status line reports more than one percentage point less than the
last live reading for the same unexpired window (resets within 60 seconds),
the daemon waits for live confirmation. It ignores the whole conflicting
reading, since both windows have one capture time. A successful poll can
always confirm a drop. A real drop, a change in the other window, or an update
that arrived during a poll may therefore wait for the next poll or **Refresh**.
Without a reliable reset time the collector relies on observation order.
Incomplete readings, alternating sessions and cached higher values can still
disagree with live usage.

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
activity. A failed poll keeps the last good reading and its age with an error
note, or shows `?` when no reading is available.

A tool whose CLI is missing still shows what it saved earlier (Claude's
statusLine record, Codex's session logs, agy's status line), without live
reads. If nothing at all is found, the notification says so.

These are not documented, stable interfaces: the `/usage` text of `claude` and
`agy`, the `codex app-server` JSON-RPC and the statusLine
inputs can change with any CLI update. A changed format shows up as `?` or a
note such as `gave no usage`, never as a wrong 0%.
