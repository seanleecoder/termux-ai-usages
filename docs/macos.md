# macOS

[Back to the README](../README.md)

On macOS, the status lines work the same way and a menu bar plugin (via
[SwiftBar](https://github.com/swiftbar/SwiftBar) or xbar) replaces Android's
ongoing notification.

## 1. Checkout and CLI wrapper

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

## 2. Matching status lines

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

## 3. Menu bar display and `launchd` supervision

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
