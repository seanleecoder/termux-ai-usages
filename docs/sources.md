# Where the numbers come from

[Back to the README](../README.md)

| Tool | Where the numbers come from | Fresh when |
| --- | --- | --- |
| Claude Code | `claude -p /usage --no-session-persistence` every 3 minutes (no model turn, no transcript), merged by window with the `rate_limits` saved by `claude_tee.py` from the statusLine input | always |
| Codex | `account/rateLimits/read` via `codex app-server` every 3 minutes (no thread or turn), plus the last `rate_limits` event in `~/.codex/sessions/**/rollout-*.jsonl`; the newer wins | always |
| Antigravity | Gemini quota from the agy status line or `agy -p /usage` with idle backoff (no conversation is saved) | on a fresh status line or successful poll |
| Grok Build | `grok usage --json` every 3 minutes: `?` with a note until a signed-in poll succeeds (signed out, failing or polling disabled), then the last reading. A failed poll's note names the cause where grok's error is recognized: `timed out`, `needs sign-in`, `rate-limited`, `network error`, `not available for this plan` or `grok-termux wrapper failed`; otherwise `failed (exit N)`. The reported plan period is shown in short form, such as `1mo` or `7d`. | on a successful poll |

The daemon checks the agy status line on each local tick. Without a fresh
reading, the default waits between live agy polls are 3, 6, 12, 24 and then
30 minutes, including after failures. A configured base interval above 30
minutes is preserved. A fresh status line resets the wait and supplies the
reading. Without the status line installed, agy always follows the idle
schedule. Other providers keep their own schedules.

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

**Refresh** bypasses the wait when live reads are enabled. The next wait starts
from that attempt. Neither a manual nor a scheduled probe counts as session
activity. A failed poll keeps the last good reading and its age with an error
note, or shows `?` when no reading is available.

A tool whose CLI is missing still shows what it saved earlier (Claude's
statusLine record, Codex's session logs, agy's status line), without live
reads. If nothing at all is found, the notification says so.

These are not documented, stable interfaces: the `/usage` text of `claude` and
`agy`, the `codex app-server` JSON-RPC, `grok usage --json` and the statusLine
inputs can change with any CLI update. A changed format shows up as `?` or a
note such as `gave no usage`, never as a wrong 0%.
