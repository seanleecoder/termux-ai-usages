#!/bin/sh
''':'
# sh part: SwiftBar's PATH is minimal, so pick the first Python 3.11+ (Apple Silicon or
# Intel Homebrew, then PATH) and re-run this file with it. Python reads this as a string.
# Apple's /usr/bin/python3 is never 3.11+, and without the Command Line Tools running it
# opens their install dialog, so it is not probed.
for py in ${AI_USAGES_PYTHON_CANDIDATES:-/opt/homebrew/bin/python3 /usr/local/bin/python3} "$(command -v python3)"; do
    if [ "$py" != /usr/bin/python3 ] && [ -x "$py" ] && "$py" -I -B -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
        exec "$py" -I -B "$0" "$@"
    fi
done
echo 'ai-usages (needs Python 3.11+)'
echo '---'
echo 'Install it with: brew install python'
exit 0
':'''
# SwiftBar / xbar plugin showing live ai-usages data from snapshot.json.
#
# Symlink into SwiftBar's plugin directory. The daemon writes <state>/snapshot.json under
# AI_USAGES_NOTIFY=menubar; this plugin only reads it and renders with
# ai_usages.notify.render so countdowns stay current between daemon ticks.
import os
import plistlib
import sys
import time

if sys.version_info < (3, 11):  # run directly with an old interpreter: show a menu, not a traceback
    sys.stdout.write('ai-usages (needs Python 3.11+)\n---\n{0} is Python {1}\n'.format(
        sys.executable, sys.version.split()[0]))
    sys.exit(0)

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), 'src')
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from ai_usages import notify  # noqa: E402
from ai_usages.__main__ import lock_held  # noqa: E402
from ai_usages.state import read_json  # noqa: E402

LAUNCHD_LABEL = 'io.github.seanleecoder.ai-usages'
LAUNCHD_PLIST = f'~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist'
STALE_DAEMON = 240  # seconds: default interval (30s) + worst-case CLI poll timeouts (~210s)
POLL_ALLOWANCE = STALE_DAEMON - 30


def launchagent_state():
    """The absolute AI_USAGES_STATE the installed LaunchAgent runs with, or None."""
    path = os.path.expanduser(LAUNCHD_PLIST)
    try:
        with open(path, 'rb') as handle:
            state = plistlib.load(handle)['EnvironmentVariables']['AI_USAGES_STATE']
    except Exception:  # missing, unreadable or malformed: fall back to the default
        return None
    return state if isinstance(state, str) and os.path.isabs(state) else None


def state_path():
    """This plugin's own override, then the installed LaunchAgent's state, then the default."""
    return os.path.abspath(os.environ.get('AI_USAGES_STATE') or launchagent_state()
                           or os.path.expanduser('~/.local/state/ai-usages'))


def sanitize(text):
    return ' '.join(str(text).splitlines()).replace('|', '/')


def quote_param(value):
    text = str(value)
    if any(ch.isspace() or ch in '|"\'' for ch in text):
        return '"' + text.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return text


def number(value):
    """A finite int or float (not a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float('inf'), float('-inf')):
        return None
    return value


def valid_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        return None, None, None
    providers = snapshot.get('providers')
    if not isinstance(providers, list) or not all(isinstance(p, dict) for p in providers):
        return None, None, None
    interval = number(snapshot.get('interval'))
    return providers, number(snapshot.get('generated_at')), interval if interval and interval > 0 else None


def stale_after(interval):
    """Seconds without a new snapshot before the daemon looks wedged; a long --interval is not a wedge."""
    return STALE_DAEMON if interval is None else max(STALE_DAEMON, interval + POLL_ALLOWANCE)


def rendered(providers, now):
    """(title, content), or None when the snapshot's provider records do not have the expected shape."""
    if providers is None:
        return None
    try:
        return notify.render(providers, now)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None


def action_lines(state):
    refresh = os.path.join(state, 'refresh')
    log = os.path.join(state, 'run.log')
    return [
        f'Refresh | bash=/usr/bin/touch param1={quote_param(refresh)} terminal=false',
        f'Open log | bash=/usr/bin/open param1=-t param2={quote_param(log)} terminal=false',
    ]


def format_plugin(state, now=None):
    now = time.time() if now is None else now
    running = lock_held(state)
    providers, generated, interval = valid_snapshot(read_json(os.path.join(state, 'snapshot.json')))
    shown = rendered(providers, now)
    lines = []

    if not running:
        lines.append('ai-usages (stopped)')
        lines.append('---')
        lines.append('Daemon is not running')
        lines.append(f'Restart: launchctl kickstart -k gui/$(id -u)/{LAUNCHD_LABEL} | font=Menlo')
        # kickstart finds only a loaded job, and `launchctl bootout`, the documented stop, unloads it.
        lines.append(f'After bootout: launchctl bootstrap gui/$(id -u) {LAUNCHD_PLIST} | font=Menlo')
        if shown is not None:
            _, content = shown
            lines.append('---')
            lines.append('Last snapshot:')
            for item in content.splitlines():
                lines.append(f'{sanitize(item)} | font=Menlo trim=false')
        lines.append('---')
        lines.append(action_lines(state)[1])
        return '\n'.join(lines) + '\n'

    if shown is None:
        lines.append('ai-usages (waiting)')
        lines.append('---')
        lines.append('Waiting for first snapshot...')
        lines.append('---')
        lines.extend(action_lines(state))
        return '\n'.join(lines) + '\n'

    title, content = shown
    wedged = generated is not None and (now - generated) > stale_after(interval)
    menu_title = f'{sanitize(title)} (stale)' if wedged else sanitize(title)
    lines.append(menu_title)
    lines.append('---')
    for item in content.splitlines():
        lines.append(f'{sanitize(item)} | font=Menlo trim=false')
    if wedged:
        lines.append('---')
        lines.append(f'Snapshot last updated {notify.ago(now - generated)} ago (daemon may be wedged)')
    lines.append('---')
    lines.extend(action_lines(state))
    return '\n'.join(lines) + '\n'


def main():
    sys.stdout.write(format_plugin(state_path()))
    return 0


if __name__ == '__main__':
    sys.exit(main())
