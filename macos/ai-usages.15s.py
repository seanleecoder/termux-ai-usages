#!/opt/homebrew/bin/python3 -I
"""SwiftBar / xbar plugin showing live ai-usages data from snapshot.json.

Symlink into SwiftBar's plugin directory (on Intel Macs, adjust the shebang to
/usr/local/bin/python3 -I). The daemon writes <state>/snapshot.json under
AI_USAGES_NOTIFY=menubar; this plugin only reads it and renders with
ai_usages.notify.render so countdowns stay current between daemon ticks.
"""
import os
import sys
import time

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), 'src')
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from ai_usages import notify  # noqa: E402
from ai_usages.__main__ import lock_held  # noqa: E402
from ai_usages.state import read_json  # noqa: E402

LAUNCHD_LABEL = 'io.github.seanleecoder.ai-usages'
STALE_DAEMON = 240  # seconds: interval (30s) + worst-case CLI poll timeouts (~180s)


def state_path():
    return os.path.abspath(os.environ.get('AI_USAGES_STATE') or os.path.expanduser('~/.local/state/ai-usages'))


def sanitize(text):
    return ' '.join(str(text).splitlines()).replace('|', '/')


def quote_param(value):
    text = str(value)
    if any(ch.isspace() or ch in '|"\'' for ch in text):
        return '"' + text.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return text


def valid_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        return None, None
    providers = snapshot.get('providers')
    if not isinstance(providers, list) or not all(isinstance(p, dict) for p in providers):
        return None, None
    generated = snapshot.get('generated_at')
    if isinstance(generated, bool) or not isinstance(generated, (int, float)):
        generated = None
    return providers, generated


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
    providers, generated = valid_snapshot(read_json(os.path.join(state, 'snapshot.json')))
    lines = []

    if not running:
        lines.append('ai-usages (stopped)')
        lines.append('---')
        lines.append('Daemon is not running')
        lines.append(f'Restart: launchctl kickstart -k gui/$(id -u)/{LAUNCHD_LABEL} | font=Menlo')
        if providers is not None:
            _, content = notify.render(providers, now)
            lines.append('---')
            lines.append('Last snapshot:')
            for item in content.splitlines():
                lines.append(f'{sanitize(item)} | font=Menlo trim=false')
        lines.append('---')
        lines.append(action_lines(state)[1])
        return '\n'.join(lines) + '\n'

    if providers is None:
        lines.append('ai-usages (waiting)')
        lines.append('---')
        lines.append('Waiting for first snapshot...')
        lines.append('---')
        lines.extend(action_lines(state))
        return '\n'.join(lines) + '\n'

    title, content = notify.render(providers, now)
    wedged = generated is not None and (now - generated) > STALE_DAEMON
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
