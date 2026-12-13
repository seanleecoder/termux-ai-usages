"""Claude Code status line: directory, plan usage and context, so /usage need not be typed.

    my-project/src · 5h 34% · 7d 61% ↻3d · ctx 42%

The directory is the project name plus the path below it. Plan usage is percent
USED. A reset countdown shows only once its window reaches WARN: below that it
is noise on a narrow screen. Colours: yellow from WARN, red from ALERT. Before
the server has reported any usage both windows read `usage ?`, never 0%.

Wired as `statusLine` in Claude's settings.json by `ai-usages install-statuslines`,
run as `python3 -I <this file>`. Claude pipes the session's JSON on stdin;
`rate_limits` appears only once the server has reported usage. Each redraw also
saves the usage numbers the way claude_tee.py does (same file, lock and merge),
so this line needs no `install-claude-hook`. Saving never breaks the status
line, and bad input prints a short marker and exits 0.

Standalone on purpose: `python3 -I` leaves this directory off sys.path, so
claude_tee.py is loaded by its path.
"""
import importlib.util
import json
import math
import os
import sys
import time

WARN, ALERT = 50, 80
CYAN, YELLOW, RED, RESET = '\033[36m', '\033[33m', '\033[31m', '\033[0m'
TEE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'claude_tee.py')


def obj(value):
    return value if isinstance(value, dict) else {}


def known(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # integer too large to convert to float
        return False


def level(value):
    """The warning colour, or '' below WARN; the countdown shows exactly when this is set."""
    if not known(value) or value < WARN:
        return ''
    return RED if value >= ALERT else YELLOW


def pct(value):
    if not known(value):
        return '?'
    colour = level(value)
    text = f'{value:.0f}%'
    return f'{colour}{text}{RESET}' if colour else text


def until(resets_at, now):
    if not known(resets_at):
        return ''
    left = int(resets_at - now)
    if left <= 0:
        return ' ↻now'
    if left >= 86400:
        return f' ↻{left // 86400}d'
    hours, mins = divmod(left // 60, 60)
    return f' ↻{hours}h{mins:02d}m' if hours else f' ↻{mins}m'


def window(label, limit, now):
    limit = obj(limit)
    used = limit.get('used_percentage')
    reset = until(limit.get('resets_at'), now) if level(used) else ''
    return f'{label} {pct(used)}{reset}'


def where(data):
    """String ops, not pathlib: importing it would add to this per-redraw script's startup."""
    workspace = obj(data.get('workspace'))
    cwd = workspace.get('current_dir') or data.get('cwd')
    if not isinstance(cwd, str) or not cwd:
        return None
    project = workspace.get('project_dir')
    root = project.rstrip('/') if isinstance(project, str) else ''
    if root and (cwd == root or cwd.startswith(root + '/')):
        label = os.path.basename(root) + cwd[len(root):]
    elif cwd == os.path.expanduser('~'):
        label = '~'
    else:
        label = os.path.basename(cwd.rstrip('/')) or cwd
    return f'{CYAN}{label}{RESET}'


def render(data, now):
    limits = obj(data.get('rate_limits'))
    directory = where(data)
    parts = [directory] if directory else []
    windows = {'5h': obj(limits.get('five_hour')), '7d': obj(limits.get('seven_day'))}
    if any(known(limit.get('used_percentage')) for limit in windows.values()):
        parts += [window(label, limit, now) for label, limit in windows.items()]
    else:
        parts.append('usage ?')
    context = data.get('context_window')
    if isinstance(context, dict):
        parts.append(f'ctx {pct(context.get("used_percentage"))}')
    return ' · '.join(parts)


def save(text, now):
    """Save the usage numbers through claude_tee.save; any failure is ignored."""
    try:
        spec = importlib.util.spec_from_file_location('ai_usages_claude_tee', TEE)
        tee = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tee)
        tee.save(text, now)
    except Exception:
        pass


def main():
    try:
        text = sys.stdin.read()
    except ValueError:  # undecodable bytes: rendered as bad input below
        text = ''
    now = time.time()
    save(text, now)
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    print(render(data, now) if isinstance(data, dict) else 'status: bad input')


if __name__ == '__main__':
    main()
