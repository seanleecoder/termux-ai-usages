# ai-usages

Live Claude Code, Codex and Antigravity plan usage in an ongoing Android
notification, from Termux. Python standard library only.

```
CC 34/61 · CX –/27 · AGY 2/0
CC: 5h 34% ↻2h10m · 7d 61% ↻3d
CX: 5h reset · 7d 27% ↻3d (2d old)
AGY: 5h 2% ↻3h11m · 7d 0% ↻6d
```

Every number is the percent **used**. `?` means unknown (never shown as 0%),
`reset` means the window has rolled over since the last reading, and
`(2d old)` shows how long ago usage was measured. Antigravity shows the age
from one minute onward. Other tools show it after 15 minutes, with Claude
showing it beside the affected window. In the title, `–` is a window
that has reset and `⚠` marks a window at 80% or more (also in the lines).

This is an unofficial tool, not affiliated with or endorsed by Anthropic,
OpenAI or Google. Claude Code, Codex, Antigravity and Gemini are
trademarks of their owners.

## Requirements

- Android with [Termux](https://termux.dev) and the **Termux:API** app. Install
  both from the same source (for example both from F-Droid): apps from
  different sources are signed differently and cannot talk to each other. Allow notifications for Termux:API (Android 13 and later ask).
- `pkg install python termux-api git`. Python 3.11 or later.
- Any of the CLIs you use, signed in: `claude`, `codex`, `agy`. Each
  one is optional: a tool that is not installed and has left no data is not
  shown. They are looked for on PATH, then in `~/.local/bin`.

## Setup

```sh
git clone https://github.com/seanleecoder/termux-ai-usages ~/termux-ai-usages
mkdir -p ~/.local/bin
ln -s ~/termux-ai-usages/ai-usages ~/.local/bin/ai-usages
# If ~/.local/bin is not on PATH yet (it is not on a fresh Termux):
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc && . ~/.bashrc

ai-usages status                # print once
ai-usages install-statuslines   # optional: matching status lines for Claude, agy and Codex
ai-usages run                   # keep the notification updated, until Ctrl-C
```

The loop takes no wake lock: it pauses while the phone sleeps and updates as
soon as it wakes, so the notification is current whenever you look at it. The
notification's **Refresh** button forces an immediate update of every tool.
Set Termux's battery usage to Unrestricted so Android does not stop it.

To keep it running in the background, also after a reboot, set it up as a
[supervised service](docs/services.md).

`run` takes:

| Option | Default | Meaning |
| --- | --- | --- |
| `--interval SECONDS` | 30 | how often local files are checked and the notification updated |
| `--poll-interval SECONDS` | 180 | base interval between live reads. Idle agy polls back off. Set 0 to disable live reads, including Refresh |

Before upgrading or moving a checkout with a running notifier, stop it with
Ctrl-C or, for a supervised notifier, `sv down ai-usages`.
If you move a supervised checkout, update the path in its `run` script before
starting it again. After moving any checkout, run `ai-usages install-statuslines`
from the new one.

## Documentation

- [Running in the background](docs/services.md): a supervised Termux service, a
  private D-Bus session, and starting at boot.
- [Status lines](docs/status-lines.md): what each one shows, and moving a checkout.
- [macOS](docs/macos.md): a menu bar display instead of the notification.
- [Where the numbers come from](docs/sources.md): the source of each reading, how
  often it is polled, and what stale or unknown values mean.
- [Privacy and security](docs/privacy.md): everything that is read, written, run
  or changed.

## Status lines

`ai-usages install-statuslines` gives Claude Code and agy the same line,
`dir · 5h 34% · 7d 61% ↻3d · ctx 42%`, and sets Codex's built-in items to the same
order. It leaves an existing custom status line alone, and
`ai-usages uninstall-statuslines` restores what it changed. See
[Status lines](docs/status-lines.md).

## Privacy and security

Nothing is sent anywhere by ai-usages itself, and credential files are never
opened. The CLIs it runs use your existing sign-ins and make their own network
requests. Codex's session logs contain your prompts: they are scanned locally for
usage lines only. The notification can be visible on the lock screen. See the
[full list](docs/privacy.md).

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `AI_USAGES_STATE` | `~/.local/state/ai-usages` | state directory |
| `AI_USAGES_NOTIFY` | `termux` | delivery backend: `termux` (Termux:API notification) or `menubar` (snapshot only, for macOS SwiftBar/xbar) |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Claude Code's settings, as Claude Code uses it |
| `CODEX_HOME` | `~/.codex` | Codex's sessions and config, as Codex uses it |

Set the same absolute `AI_USAGES_STATE` path in the environment of ai-usages,
Claude, and agy if you override the default and use the status lines. The CLI
resolves relative state paths from its invocation directory. With a relative
override the status lines still show, but save no usage.

## Troubleshooting

- `ai-usages status` requests fresh readings and prints each tool's note.
  The notifier picks up a successful agy poll on its next tick when live
  reads are enabled and both use the same state directory. Unchanged agy
  redraws now follow the [idle polling schedule](docs/sources.md#antigravity).
- A supervised notifier logs its errors to `$PREFIX/var/log/sv/ai-usages/current`,
  the macOS LaunchAgent to `~/.local/state/ai-usages/run.log`.
- No notification: check that `termux-notification --content test` shows one.
  If it hangs, Termux:API is missing, from another source than Termux, or not
  allowed to post notifications.
- A tool is missing: run `command -v claude codex agy` in the shell that
  starts ai-usages (for a supervised notifier, the PATH in its service `run`
  script).

## Tests

```sh
python3 -B -m unittest discover -s tests
```

One test checks that agy's line matches Claude's. It uses the bundled
`claude_statusline.py`, or the script that `AI_USAGES_CLAUDE_STATUSLINE` names.

## License

[MIT](LICENSE)
