"""What the Claude Code and agy status lines share: the format, saving, and the merge rules.

    my-project/src · 5h 34% · 7d 61% ↻3d · ctx 42%

The directory is the project name plus the path below it. Plan usage is percent
USED. A reset countdown shows only once its window reaches WARN: below that it
is noise on a narrow screen. Colours: yellow from WARN, red from ALERT. Before
any usage is known both windows read `usage ?`, never 0%.

A window's reading is {'used', 'resets_at', 'captured_at', 'reset_captured_at'}: usage
keeps the time it was first seen, so a later correction of the reset time carries its
own capture time.

`python3 -I` leaves this directory off sys.path, so the two scripts load this file by
its path. It therefore imports nothing from this package. It runs on every redraw and
may run under Python 3.9.
"""
import fcntl
import json
import math
import os
import sys
import time

LENGTHS = {'5h': 5 * 3600, '7d': 7 * 86400}  # label: length in seconds
SAME_WINDOW = 3600  # tolerate differences between reset times from /usage and the status line
RESET_PRECISION = 60  # /usage prints minutes at best
LOCK_TIMEOUT = 0.1
WARN, ALERT = 50, 80
CYAN, YELLOW, RED, RESET = '\033[36m', '\033[33m', '\033[31m', '\033[0m'


def obj(value):
    return value if isinstance(value, dict) else {}


def known(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # integer too large to convert to float
        return False


# Format --------------------------------------------------------------------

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


def where(data):
    """String ops, not pathlib: importing it would add to the startup of every redraw."""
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


def line(data, windows, now):
    """The status line for the session JSON and its {label: {'used', 'resets_at'}}."""
    directory = where(data)
    parts = [directory] if directory else []
    if any(known(window['used']) for window in windows.values()):
        for label in LENGTHS:
            window = windows.get(label) or {'used': None}
            reset = until(window['resets_at'], now) if level(window['used']) else ''
            parts.append(f'{label} {pct(window["used"])}{reset}')
    else:
        parts.append('usage ?')
    context = data.get('context_window')
    if isinstance(context, dict):
        parts.append(f'ctx {pct(context.get("used_percentage"))}')
    return ' · '.join(parts)


def run(render, save):
    """Print the line for the session JSON on stdin, after saving its usage.

    Saving never breaks the line, and bad input prints a short marker.
    """
    try:
        data = json.load(sys.stdin)
    except ValueError:  # includes undecodable bytes
        data = None
    if not isinstance(data, dict):
        print('status: bad input')
        return
    try:
        save(data)
    except Exception:
        pass
    print(render(data, time.time()))


# Readings and merge rules ---------------------------------------------------

def reading(used, resets_at, captured_at, reset_captured_at, now):
    """A saved window's reading, or None when it is from the future: the clock was set back since."""
    if captured_at is not None and captured_at > now:
        return None
    if not known(reset_captured_at) or reset_captured_at > now:
        reset_captured_at = captured_at
    return {'used': used, 'resets_at': resets_at if known(resets_at) else None,
            'captured_at': captured_at, 'reset_captured_at': reset_captured_at}


def stored_times(kept):
    """The JSON fields for the times of one reading."""
    fields = {'captured_at': kept['captured_at']}
    if kept['resets_at'] is not None:
        fields['resets_at'] = kept['resets_at']
        if kept['reset_captured_at'] not in (None, kept['captured_at']):
            fields['reset_captured_at'] = kept['reset_captured_at']
    return fields


def same_window(a, b):
    """True when two readings that both have a reset time belong to one window.

    Their resets may be SAME_WINDOW apart. But if the earlier reset had passed and the later
    one had not when the newer reading was taken, they are two windows, however close.
    """
    first, last = sorted((a['resets_at'], b['resets_at']))
    if first <= max(a['captured_at'] or 0, b['captured_at'] or 0) < last:
        return last - first <= RESET_PRECISION
    return last - first <= SAME_WINDOW


def merge_window(a, b):
    """The reading to keep of two readings of the same window (either may be None).

    The later of two windows (see same_window) wins. Within one window
    the higher percentage wins, because usage never decreases until the reset.
    A redraw without a reset time can still belong to an older reading's active window.
    """
    if a is None or b is None:
        return a if b is None else b
    older, newer = (a, b) if (b['captured_at'] or 0) >= (a['captured_at'] or 0) else (b, a)
    if a['resets_at'] is None or b['resets_at'] is None:
        reset = older['resets_at']
        if reset is not None and newer['captured_at'] is not None and newer['captured_at'] < reset:
            if older['used'] > newer['used']:
                return older
            return dict(newer, resets_at=reset)
        return newer
    if not same_window(a, b):
        return a if a['resets_at'] > b['resets_at'] else b
    if a['used'] != b['used']:
        return a if a['used'] > b['used'] else b
    return newer


def merge_saved(old, new, length):
    """merge_window for a status line reading, except that repeated usage keeps its first capture time.

    A repeat proves nothing about its age, even when the other window changed. It can still
    supply or correct the reset time.
    """
    if old is None or new is None:
        return merge_window(old, new)
    before, after, at = old['resets_at'], new['resets_at'], new['captured_at']
    if before is None and after is not None and after <= at:
        return old  # an idle session's numbers from a finished window
    if old['used'] != new['used']:
        return merge_window(old, new)
    if after is None:
        return old if before is None or at < before else new
    if before is None:
        same = (old['captured_at'] or 0) >= after - length  # seen since this window began
    else:
        same = abs(before - after) <= SAME_WINDOW
    if not same:
        return merge_window(old, new)
    if after != before and at > (old['reset_captured_at'] or 0):
        return dict(old, resets_at=after, reset_captured_at=at)
    return old


# Saving --------------------------------------------------------------------

def try_lock(handle):
    """Bound contention between concurrent sessions and live cache writers."""
    deadline = time.monotonic() + LOCK_TIMEOUT
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(0.01, left))


def update(ident, name, change):
    """Replace <state>/<name> with change(its record, or None), unless that returns None.

    Under <ident>.lock; a busy lock skips the update, since the next redraw comes soon.
    """
    directory = os.environ.get('AI_USAGES_STATE') or os.path.expanduser('~/.local/state/ai-usages')
    if not os.path.isabs(directory):  # a session's cwd may differ from the notifier's
        return
    os.makedirs(directory, mode=0o700, exist_ok=True)
    with open(os.path.join(directory, f'{ident}.lock'), 'a') as lock:
        if not try_lock(lock):
            return
        path = os.path.join(directory, name)
        try:
            with open(path, encoding='utf-8') as handle:
                old = json.load(handle)
        except (OSError, ValueError):
            old = None
        record = change(old)
        if record is not None:
            write(path, record)


def write(path, record):
    import tempfile  # most redraws change nothing, and this import is slow
    fd, tmp = tempfile.mkstemp(prefix='.tmp-', dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(record, handle, allow_nan=False)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
