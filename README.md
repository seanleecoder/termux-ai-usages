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
`(2d old)` shows how long ago usage was measured. Antigravity shows the age
from one minute onward. Other tools show it after 15 minutes, with Claude
showing it beside the affected window. In the title, `–` is a window
that has reset and `⚠` marks a window at 80% or more (also in the lines).

This is an unofficial tool, not affiliated with or endorsed by Anthropic,
OpenAI, Google or xAI. Claude Code, Codex, Antigravity, Gemini and Grok are
trademarks of their owners.

## Requirements

- Android with [Termux](https://termux.dev) and the **Termux:API** app. Install
  both from the same source (for example both from F-Droid): apps from
  different sources are signed differently and cannot talk to each other. Allow notifications for Termux:API (Android 13 and later ask).
- `pkg install python termux-api git`. Python 3.11 or later.
- Any of the CLIs you use, signed in: `claude`, `codex`, `agy`, `grok`. Each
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
ai-usages install-statuslines   # optional: matching status lines for Claude, agy and Codex (see below)
ai-usages install-claude-hook   # optional, instead for Claude: keep your own status line, save its usage
ai-usages start                 # background loop; the log is in ~/.local/state/ai-usages/run.log
ai-usages stop
```

The loop takes no wake lock: it pauses while the phone sleeps and updates as
soon as it wakes, so the notification is current whenever you look at it. The
notification's **Refresh** button forces an immediate update of every tool.
Set Termux's battery usage to Unrestricted so Android does not stop it.

`start` and `run` (the same loop in the foreground) take:

| Option | Default | Meaning |
| --- | --- | --- |
| `--interval SECONDS` | 30 | how often local files are checked and the notification updated |
| `--poll-interval SECONDS` | 180 | base interval between live reads. Idle agy polls back off. Set 0 to disable live reads, including Refresh |

Before upgrading or moving a checkout with a running notifier, stop it with
that checkout's `ai-usages stop` or, for a supervised notifier, `sv down ai-usages`.
If you move a supervised checkout, update the path in its `run` script before
starting it again. For hooks set up before this release, follow
[Moving an older checkout](#moving-an-older-checkout) before moving.

### Supervise with Termux services

If you already use `termux-services`, run the notifier under its supervisor so
it can restart after an exit. The service records its PID at startup, its exit
status, and foreground errors in `$PREFIX/var/log/sv/ai-usages/current`.

In a Termux shell with the service supervisor running, prepare a disabled
service. Adjust the checkout path, the absolute state path, and the CLI paths
in `run` to match your setup. Add any custom provider config paths and poll
options there too. The Claude and agy status lines and the Claude hook read
`AI_USAGES_STATE` from their own environment, so if you change the state path,
set the same absolute path there too (see [Configuration](#configuration)).

```sh
(
    set -eu
    umask 077
    service="$PREFIX/var/service/ai-usages"
    if [ -e "$service" ] || [ -L "$service" ]; then
        printf 'Service already exists at %s\n' "$service" >&2
        exit 1
    fi
    mkdir -p "$PREFIX/var/service"
    stage=$(mktemp -d "$PREFIX/var/ai-usages.XXXXXX")
    mkdir "$stage/log"
    touch "$stage/down"

    cat > "$stage/run" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
umask 077
export PATH="$HOME/.local/bin:$HOME/.npm-global/bin:$HOME/.bun/bin:/data/data/com.termux/files/usr/bin"
export AI_USAGES_STATE="$HOME/.local/state/ai-usages"
mkdir -p "$AI_USAGES_STATE" && cd "$AI_USAGES_STATE" || exit 1
printf 'started pid=%s\n' "$$"
exec "$HOME/termux-ai-usages/ai-usages" run
EOF

    cat > "$stage/finish" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
printf 'exited code=%s wait_status=%s\n' "$1" "$2"
EOF

    cat > "$stage/log/run" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
umask 077
export LOGDIR=/data/data/com.termux/files/usr/var/log
exec /data/data/com.termux/files/usr/share/termux-services/svlogger
EOF

    chmod 700 "$stage/run" "$stage/finish" "$stage/log/run"
    if ! mv -nT "$stage" "$service" || [ -d "$stage" ]; then
        printf 'Could not install the service at %s. The staged files are at %s\n' \
            "$service" "$stage" >&2
        exit 1
    fi
)
```

If the regular daemon is running, stop it with `ai-usages stop` using the same
state directory and wait for it to exit. Remove any Termux:Boot script that
runs `ai-usages start`: it and the service would compete for the same state
directory. Once `sv status ai-usages` reports that the service is down, use
`sv up ai-usages` to start it for a trial. Check that the snapshot and Android
notification update before using `sv-enable ai-usages` to start it
automatically whenever the Termux supervisor starts.

#### Optional dedicated D-Bus session

If live CLI polls leave a new `dbus-daemon` running each time, check whether
the service has a session bus. Interactive shell settings may never reach
the supervisor. With Termux's `dbus-daemon` and `dbus-send` installed, run
one private bus under its own supervisor. Keep the notifier as the direct
child of runit. In a Termux test, stopping a `dbus-run-session` wrapper left
both its child and its bus running.

Create a new service once, with the supervisor running:

```sh
(
    set -eu
    umask 077
    bus="$PREFIX/var/service/ai-usages-bus"
    stage=$(mktemp -d "$PREFIX/var/bus.XXXXXX")
    cat > "$stage/run" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
set -eu
umask 077
exec /data/data/com.termux/files/usr/bin/dbus-daemon --session --nofork --nopidfile --address="unix:path=$PWD/bus"
EOF
    chmod 700 "$stage/run"
    mv -nT "$stage" "$bus"
    test ! -d "$stage"
)
```

Wait for `sv status ai-usages-bus` to show a running service. Back up
`$PREFIX/var/service/ai-usages/run` outside the service tree. Insert these
lines before the startup message in that file:

```sh
export DBUS_SESSION_BUS_ADDRESS="unix:path=/data/data/com.termux/files/usr/var/service/ai-usages-bus/bus"
dbus-send --session --print-reply --reply-timeout=2000 --dest=org.freedesktop.DBus / org.freedesktop.DBus.GetId >/dev/null || exit 1
```

Run `sv restart ai-usages`. The probe lets runit retry if the bus is still
starting. Check fresh provider timestamps and watch for new private daemons
over several live polls and a restart. To undo, restore the original run
file, restart the notifier, then run `sv-disable ai-usages-bus`.

#### Managing the notifier

The supervisor itself starts when a Termux login shell opens, so after a
reboot the service stays down until you open Termux. To start it at boot
instead, see [Start at boot](#start-at-boot).

Use `sv down ai-usages` to stop it for the current supervisor session, or
`sv-disable ai-usages` to keep it down across supervisor restarts. While the
service is up, the supervisor always starts the notifier again after
`ai-usages stop`, even though `ai-usages stop` prints `stopped`.

To return to the regular daemon, run `sv-disable ai-usages`, wait until
`sv status ai-usages` reports it down, and remove `$PREFIX/var/service/ai-usages`.
For boot, put the regular `~/.termux/boot/ai-usages` script back, and remove
`~/.termux/boot/start-services` only if you added it just for ai-usages. Then
run `ai-usages start`.

`ai-usages run` exits with status 1 at once if another notifier holds the
state directory's lock (`ai-usages is already running or busy starting or
stopping`) or Termux:API is missing (`termux-notification not found`). The
supervisor then starts it again about once a second, so the service log fills
with `started` and `exited code=1` lines. Stop it with `sv down ai-usages`,
then fix the cause.

If the notification goes stale, compare `sv status ai-usages`, the timestamp
of `snapshot.json` in the state directory, and the service log. An `exited`
line records how the notifier process ended. A snapshot that advances while
the card stays stale points to the notification delivery path.

### Start at boot

Install the Termux:Boot app (from the same source as Termux) and open it once.
Termux:Boot runs every script in `~/.termux/boot/`, so install only one of the
two scripts below: a regular daemon and a supervised notifier would compete
for the same state directory.

For the regular daemon: under Termux:Boot, PATH lacks your shell's additions,
so the boot script sets it:

```sh
mkdir -p ~/.termux/boot
cat > ~/.termux/boot/ai-usages <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
# Add the folders your CLIs are installed in, e.g. ~/.npm-global/bin or ~/.bun/bin.
export PATH="$HOME/.local/bin:$HOME/.npm-global/bin:$HOME/.bun/bin:$PATH"
ai-usages start
EOF
chmod +x ~/.termux/boot/ai-usages
```

For a [supervised notifier](#supervise-with-termux-services), start the
Termux supervisor instead. The service's `run` script already sets PATH. This
also starts every other enabled Termux service. If you already start the
supervisor at boot, you need no new script.

```sh
(
    set -eu
    boot="$HOME/.termux/boot/start-services"
    if [ -e "$boot" ] || [ -L "$boot" ]; then
        printf 'Boot script already exists at %s\n' "$boot" >&2
        exit 1
    fi
    mkdir -p "$HOME/.termux/boot"
    cat > "$boot" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
export PREFIX="${PREFIX:-/data/data/com.termux/files/usr}"
. "$PREFIX/etc/profile.d/start-services.sh"
EOF
    chmod +x "$boot"
)
```

Neither boot script takes a wake lock, as the loop itself does not. Set
Termux's battery usage to Unrestricted so Android does not stop what they
start once the boot task returns.

## Sources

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

## Privacy and security

Nothing is sent anywhere by ai-usages itself. The CLIs it runs use your
existing sign-ins and make their own network requests, as they do when you use
them.

- **Reads:** the stdout of `claude -p /usage`, `codex app-server`,
  `agy -p /usage` and `grok usage --json`, and the stderr of a failed
  `grok usage` (up to 16 KiB, matched against known errors to pick a fixed
  note; none of its text is shown or kept); the JSON that Claude Code and agy
  pass to their status line; and Codex's session logs
  (`~/.codex/sessions/` and `~/.codex/archived_sessions/`). Those logs contain
  your prompts: they are scanned locally for `rate_limits` lines only, and
  nothing else from them is kept or shown. Credential files are never opened.
- **Writes**, in `~/.local/state/ai-usages/` (directory 0700, JSON files 0600):
  `claude.json`, `claude-live.json` and `agy-statusline.json` (usage numbers and
  reset times, for Claude also the high before a drop, for agy every quota
  bucket's numbers), `snapshot.json` (what the notification shows), `claude-hook.json` and `statuslines.json` (your original statusLine
  settings, to restore them), `run.log` (errors, which can include file
  paths). The daemon rotates `run.log` to `run.log.1` at startup or before
  writing the next distinct error if the current log exceeds 1 MiB. The
  directory also holds lock and PID files. A notifier supervised by Termux
  services writes no `run.log`: its errors go to
  `$PREFIX/var/log/sv/ai-usages/`, where the service logger rotates them.
- **Changes your configuration** through the hook and status line install and
  uninstall commands. Claude uses `~/.claude/settings.json`, agy uses
  `~/.gemini/antigravity-cli/settings.json`, and Codex uses
  `~/.codex/config.toml`. Install saves existing settings as `*.bak-ai-usages`.
  Repointing an installed Claude or agy hook saves the immediately preceding
  settings as `*.bak-ai-usages.repoint` and keeps the original install backup.
  Both backups can contain everything in the settings file, including an
  `env` block. Uninstall leaves the backups in place. If older code already
  replaced an install backup during a move, that copy cannot be reconstructed.
- **Runs:** the four CLIs (from the state directory, never your project
  directory), `termux-notification`, and, through the Claude hook, your
  original status line command, through the shell exactly as Claude Code would.
  The bundled status lines are run by Claude Code and agy themselves.
- The ongoing notification can be visible on the lock screen. Hide it in
  Android's notification settings for Termux:API if that matters to you.

To report a security problem, see [SECURITY.md](SECURITY.md).

## Claude Code statusLine hook

For a status line of your own: the bundled Claude status line (see
[Matching status lines](#matching-status-lines)) already saves the usage, and
the hook leaves it unwrapped. `install-claude-hook` wraps Claude Code's
`statusLine` command so each redraw also saves the plan usage it receives.
The status line output stays exactly the same. `uninstall-claude-hook`
restores the original setting only while the recorded command is still
installed in that settings file. If `~/.claude/settings.json` does not exist
yet, it is created. Any tool that later rewrites `statusLine` replaces the
wrapper; run `install-claude-hook` again. Without the hook or the bundled
status line, Claude usage still comes from `claude -p /usage`.

## Matching status lines

```sh
ai-usages install-statuslines     # backups: *.bak-ai-usages
ai-usages uninstall-statuslines
```

- **Claude Code:** sets `statusLine` in `~/.claude/settings.json` (or
  `$CLAUDE_CONFIG_DIR/settings.json`) to `claude_statusline.py`:
  `dir · 5h 34% · 7d 61% ↻3d · ctx 42%`. The directory is the project name and
  the path below it, usage is percent used, a window's reset countdown shows
  from 50% (yellow, red from 80%), and `usage ?` means the server has not
  reported usage yet, never 0%. Each redraw also saves the usage, as the hook
  does, so it needs no `install-claude-hook`. An existing status line,
  including one wrapped by the hook, is left alone: to switch from the hook,
  run `uninstall-claude-hook`, remove or empty your `statusLine`, then
  `install-statuslines`. Each settings profile is recorded separately. If
  the settings file does not exist yet, it is created when Claude Code is
  installed.
- **agy:** sets `statusLine` in `~/.gemini/antigravity-cli/settings.json` to
  `agy_statusline.py`, which prints Claude's format from agy's `quota` input:
  `dir · 5h 34% · 7d 61% ↻3d · ctx 42%` (Gemini buckets only, percent used,
  countdown from 50%). An existing custom command is left alone.
- **Codex** can only show built-in items, so its `[tui] status_line` is set to
  the same order: `project-name, five-hour-limit, weekly-limit, context-used`.
  Codex still uses its own labels. The line must already exist, on one line,
  in `~/.codex/config.toml`; add it first if it does not:

  ```toml
  [tui]
  status_line = ["project-name"]
  ```

### Moving an older checkout

For hooks installed by an earlier version, update ai-usages at the old
location and run `install-claude-hook` and `install-statuslines` there before
moving. The installers can then record the exact commands they own. If the
Claude installer cannot verify the old record from a backup and you know
which Claude profile it belongs to, select that profile with
`CLAUDE_CONFIG_DIR` as usual and run `ai-usages install-claude-hook --adopt-legacy`.
This binds the old restore record after checking the exact hook command.

After moving, run `install-statuslines` from the new checkout to update the
bundled Claude and agy status lines. If you use the Claude hook, run
`install-claude-hook` to update it. You can run these in either order. The
hook installer leaves a recorded bundled Claude line alone so
`install-statuslines` can update its path.

If you already moved and the old command cannot be verified, keep a
copy of the current settings file. Restore only its `statusLine` field from a
backup you can verify belongs to that file, or from the original status line
value in a restore record you can verify belongs to that profile. If the
verified original had no status line, remove that field. Keep the rest of the
current settings and run the installer from the new checkout.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `AI_USAGES_STATE` | `~/.local/state/ai-usages` | state directory |
| `AI_USAGES_NOTIFY` | `termux` | delivery backend: `termux` (Termux:API notification) or `menubar` (snapshot only, for macOS SwiftBar/xbar) |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Claude Code's settings, as Claude Code uses it |
| `CODEX_HOME` | `~/.codex` | Codex's sessions and config, as Codex uses it |

Set the same absolute `AI_USAGES_STATE` path in the environment of ai-usages,
Claude, and agy if you override the default and use the hooks. The CLI
resolves relative state paths from its invocation directory. A standalone
hook still displays its status line with a relative override and skips
saving usage data.

## macOS

On macOS, the status lines work the same way and a menu bar plugin (via
[SwiftBar](https://github.com/swiftbar/SwiftBar) or xbar) replaces Android's
ongoing notification.

### 1. Checkout and CLI wrapper

Clone into a permanent directory outside macOS TCC-protected folders (`~/Desktop`,
`~/Documents`, `~/Downloads`), because `install-statuslines` writes absolute script
paths into settings and `launchd` jobs are blocked in TCC folders:

```sh
git clone https://github.com/seanleecoder/termux-ai-usages ~/src/termux-ai-usages
mkdir -p ~/.local/bin
cat > ~/.local/bin/ai-usages <<'EOF'
#!/bin/sh
exec /opt/homebrew/bin/python3 -I -B "$HOME/src/termux-ai-usages/ai-usages" "$@"
EOF
chmod 755 ~/.local/bin/ai-usages
```

Use `/usr/local/bin/python3` on Intel Macs. The wrapper pins Homebrew Python
(3.11+, required for `tomllib`) instead of Apple's `/usr/bin/python3` (3.9.x)
while keeping `ai-usages`'s Termux shebang intact.

### 2. Matching status lines

Ensure `~/.codex/config.toml` has a single-line `status_line` entry under `[tui]`
if you use Codex, then run:

```sh
ai-usages install-statuslines
```

The three status-line scripts (`claude_statusline.py`, `agy_statusline.py`,
`claude_tee.py`) use only Python 3.9-compatible stdlib, so `python3 -I` works
even when a GUI-launched session resolves `/usr/bin/python3`. Do not alias
`/Applications/Grok Build.app/Contents/Resources/app/bin/grok-build` to `grok`:
that is the GUI launcher, not the `grok` CLI (`grok usage --json`).

### 3. Menu bar display and `launchd` supervision

Install SwiftBar and symlink `macos/ai-usages.15s.py` into SwiftBar's plugin
folder. The plugin finds a Python 3.11+ itself (Apple Silicon or Intel Homebrew,
then `python3` on PATH other than Apple's `/usr/bin/python3`); without one it shows
"needs Python 3.11+" in the menu bar:

```sh
brew install --cask swiftbar
# Point SwiftBar's plugin folder at e.g. ~/.config/swiftbar/plugins, then:
mkdir -p ~/.config/swiftbar/plugins
ln -s ~/src/termux-ai-usages/macos/ai-usages.15s.py ~/.config/swiftbar/plugins/ai-usages.15s.py
```

Run the renderer **from the login shell where your CLIs work**. The LaunchAgent
uses the absolute directories on your shell's `PATH` plus common install locations.
A CLI outside that search path may disappear from the menu. The renderer also
copies nonempty `CODEX_HOME` and `CLAUDE_CONFIG_DIR` settings so the daemon uses
the same accounts as your shell, and a nonempty `AI_USAGES_STATE` so it uses the
same state directory as your shell and the status-line hooks. Relative paths
start at the directory where you run the renderer.

The plugin uses its own `AI_USAGES_STATE` if SwiftBar sets one, then the state
directory of the installed LaunchAgent, then `~/.local/state/ai-usages`, so it
follows a custom state directory without any SwiftBar setup. Run `ai-usages stop`
with the same `AI_USAGES_STATE` as the agent. An installed plist keeps its state
directory until you re-render and reload it.

The renderer tries the Apple Silicon and Intel Homebrew Python paths in order,
then the interpreter running the renderer. It checks for Python 3.11+ before
writing the plist. To require a specific interpreter, pass `--python` followed
by its path or command name. If that check fails, the renderer exits with an
error and writes no plist.

Use this block to install or reload the agent. It checks the new plist before
replacing the existing file or unloading the running job.

```sh
(
  set -e
  mkdir -m 700 -p "${AI_USAGES_STATE:-$HOME/.local/state/ai-usages}"
  mkdir -p "$HOME/Library/LaunchAgents"
  label=io.github.seanleecoder.ai-usages
  domain="gui/$(id -u)"
  plist="$HOME/Library/LaunchAgents/$label.plist"
  tmp=$(mktemp "$plist.XXXXXX")
  trap 'rm -f "$tmp"' EXIT
  python3 -I -B "$HOME/src/termux-ai-usages/macos/render-launchagent.py" > "$tmp"
  plutil -lint "$tmp"
  mv "$tmp" "$plist"
  if launchctl print "$domain/$label" >/dev/null 2>&1; then
    launchctl bootout "$domain/$label"
  fi
  launchctl bootstrap "$domain" "$plist"
)
```

Run the block again after changing profiles, `AI_USAGES_STATE` or `PATH`, moving
a CLI, or switching Node versions. Existing plists keep the settings from the last render.

Manage the LaunchAgent with `launchctl`:

- Stop: `ai-usages stop` (exits 0; `KeepAlive.SuccessfulExit = false` keeps it
  stopped while still auto-restarting after crashes) or
  `launchctl bootout "gui/$(id -u)/io.github.seanleecoder.ai-usages"`.
- Restart under `launchd` after `ai-usages stop`:
  `launchctl kickstart -k "gui/$(id -u)/io.github.seanleecoder.ai-usages"`.
  Do not run `ai-usages start` while the LaunchAgent is loaded. If another
  daemon holds the lock and has published its PID, `run --launchd` exits 0
  and stays stopped. After `ai-usages stop`, use the `kickstart` command above
  to restore supervision. If the lock stays busy for one second without a
  confirmed owner, the agent exits 1 so `launchd` can retry after 30 seconds.
- A notification configuration error (an unknown `AI_USAGES_NOTIFY`, or
  `termux` without `termux-notification`) is logged once and leaves the agent
  stopped instead of retrying every 30 seconds. Fix it by re-rendering with the
  install block above. After editing the plist by hand, reload it with
  `launchctl bootout` followed by `launchctl bootstrap` (the install block would
  re-render over your edit); `kickstart` alone does not re-read the plist.

Notes for macOS:

- Clicking **Refresh** in the menu bar touches `<state>/refresh` to wake the
  daemon for a live poll. Live CLI polls take several seconds; the updated
  numbers appear on the next 15 s SwiftBar refresh.
- Under `launchd`, `ai-usages run --launchd` rotates `run.log` the way `start`
  does: past 1 MiB it moves the log to `run.log.1` (one archive is kept), at
  startup and before logging a new error.
- A long `--interval` is fine: the menu bar only marks a snapshot "(stale)" once
  it is older than the daemon's interval plus about 210 s for slow CLI polls.
- If the macOS Login Keychain locks during sleep or Wi-Fi takes a few seconds to
  reconnect on wake, a poll may show a brief error note and keep the last good
  reading until the next cycle succeeds. On notched MacBooks, long titles can be
  clipped if the menu bar is crowded.

## Troubleshooting

- `ai-usages status` prints what the notification would show, with each
  tool's note.
- `~/.local/state/ai-usages/run.log` has the background loop's errors, or
  `$PREFIX/var/log/sv/ai-usages/current` for a supervised notifier.
- No notification: check that `termux-notification --content test` shows one.
  If it hangs, Termux:API is missing, from another source than Termux, or not
  allowed to post notifications.
- A tool is missing: run `command -v claude codex agy grok` in the shell that
  starts ai-usages (for boot, that is the PATH in the boot script; for a
  supervised notifier, the PATH in its service `run` script).
- `grok usage timed out` or `network error`: run `grok usage --json` yourself
  to see grok's message. With grok-termux, its `~/.grok/termux/proxy.log`
  shows which addresses could not be reached.

## Tests

```sh
python3 -B -m unittest discover -s tests
```

One test compares the wrapped Claude statusLine byte for byte with a real
statusline script, and another checks that agy's line matches Claude's. Both
use the bundled `claude_statusline.py`, or the script that
`AI_USAGES_CLAUDE_STATUSLINE` names.

## License

[MIT](LICENSE)
