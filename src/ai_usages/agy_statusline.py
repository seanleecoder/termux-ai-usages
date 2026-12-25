"""Antigravity (agy) status line in the same format as the Claude Code one:

    ai-usages · 5h 34% · 7d 61% ↻3d · ctx 42%

Directory, Gemini plan usage as percent USED, then context used. A reset
countdown shows only once its window reaches WARN; before any quota is known
the usage reads `usage ?`, never 0%. Colours: yellow from WARN, red from ALERT.

Wired as `statusLine` in ~/.gemini/antigravity-cli/settings.json by
`ai-usages install-statuslines`, run as `python3 -I <this file>`. agy pipes a
JSON object on stdin whose `quota` maps bucket ids (e.g. "gemini-weekly") to
{remaining_fraction | remaining_amount, reset_time, reset_in_seconds, disabled}.
Only Gemini buckets are shown. Every bucket's numeric fields, `disabled` flag
and `reset_time` (and nothing else) are also saved to <state>/agy-statusline.json.
A status line must never break the session: bad input prints a short marker and
exits 0.

Standalone on purpose: `python3 -I` leaves this directory off sys.path.
"""
import datetime
import fcntl
import json
import math
import os
import sys
import tempfile
import time

WARN, ALERT = 50, 80
RESET_TOLERANCE = 60
LABELS = ('5h', '7d')
CYAN, YELLOW, RED, RESET = '\033[36m', '\033[33m', '\033[31m', '\033[0m'


def obj(value):
    return value if isinstance(value, dict) else {}


def known(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def level(value):
    if not known(value) or value < WARN:
        return ''
    return RED if value >= ALERT else YELLOW


def pct(value):
    if not known(value):
        return '?'
    colour = level(value)
    text = f'{value:.0f}%'
    return f'{colour}{text}{RESET}' if colour else text


def until(left):
    if not known(left):
        return ''
    left = int(left)
    if left <= 0:
        return ' ↻now'
    if left >= 86400:
        return f' ↻{left // 86400}d'
    hours, mins = divmod(left // 60, 60)
    return f' ↻{hours}h{mins:02d}m' if hours else f' ↻{mins}m'


def window_of(bucket_id):
    """'5h', '7d' or None, from a quota bucket id such as 'gemini-weekly'."""
    name = bucket_id.lower()
    if 'week' in name or '7d' in name:
        return '7d'
    if '5h' in name or 'five' in name or 'hour' in name:
        return '5h'
    return None


def absolute_reset(text):
    """A timezone-aware deadline, excluding agy's 1970 placeholder."""
    if not isinstance(text, str):
        return None
    try:
        reset = datetime.datetime.fromisoformat(text.replace('Z', '+00:00'))
        if reset.tzinfo is not None and reset.year > 1970:
            return reset.timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    return None


def buckets(data, now):
    """One Gemini window per label. Only absolute resets identify a new window on redraw."""
    quota = obj(data.get('quota'))
    windows = {}
    for bucket_id, bucket in quota.items():
        bucket = obj(bucket)
        if not isinstance(bucket_id, str) or 'gemini' not in bucket_id.lower() or bucket.get('disabled') is True:
            continue
        label = window_of(bucket_id)
        fraction = bucket.get('remaining_fraction')
        if label is None or not known(fraction):
            continue
        absolute = absolute_reset(bucket.get('reset_time'))
        left = bucket.get('reset_in_seconds')
        deadline = absolute
        if deadline is None and known(left) and left > 0 and known(now + left):
            deadline = now + left
        windows[label] = {'used': max(0.0, min(100.0, (1 - fraction) * 100)),
                          'resets_at': deadline, 'absolute': absolute}
    return windows


def redraw(old, new, now):
    """Compare against the first observation, not the previous countdown tick."""
    if old.keys() != new.keys():
        return False
    for label, previous in old.items():
        current = new[label]
        if previous['used'] != current['used']:
            return False
        before, after = previous['absolute'], current['absolute']
        if after is not None:
            if previous['resets_at'] is not None and previous['resets_at'] <= now < after:
                return False
            if before is not None and abs(before - after) > RESET_TOLERANCE:
                return False
    return True


def where(data):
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


def render(data, now, windows=None):
    directory = where(data)
    parts = [directory] if directory else []
    if windows is None:
        windows = buckets(data, now)
    if windows:
        for label in LABELS:
            window = windows.get(label, {})
            used = window.get('used')
            deadline = window.get('resets_at')
            reset = until(deadline - now) if level(used) and deadline is not None else ''
            parts.append(f'{label} {pct(used)}{reset}')
    else:
        parts.append('usage ?')
    context = data.get('context_window')
    if isinstance(context, dict):
        parts.append(f'ctx {pct(context.get("used_percentage"))}')
    return ' · '.join(parts)


def try_lock(handle):
    """Bound contention between concurrent sessions and live cache writers."""
    deadline = time.monotonic() + 0.1
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(0.01, left))


def save(data, now=None):
    """Keep the first capture of unchanged quota, including its original deadlines."""
    if os.environ.get('AI_USAGES_AGY_PROBE') == '1':
        return  # A /usage subprocess must not impersonate an interactive session.
    quota = obj(data.get('quota'))
    record = {}
    for bucket_id, bucket in quota.items():
        if isinstance(bucket_id, str) and isinstance(bucket, dict):
            record[bucket_id] = {key: bucket[key] for key in
                                 ('remaining_fraction', 'remaining_amount', 'reset_in_seconds', 'disabled')
                                 if known(bucket.get(key)) or isinstance(bucket.get(key), bool)}
            if isinstance(bucket.get('reset_time'), str):
                record[bucket_id]['reset_time'] = bucket['reset_time'][:40]
    if not record:
        return
    directory = os.environ.get('AI_USAGES_STATE') or os.path.expanduser('~/.local/state/ai-usages')
    if not os.path.isabs(directory):  # a session's cwd may differ from the notifier's
        return
    os.makedirs(directory, mode=0o700, exist_ok=True)
    path = os.path.join(directory, 'agy-statusline.json')
    with open(os.path.join(directory, 'agy.lock'), 'a') as lock:
        if not try_lock(lock):
            return
        now = time.time() if now is None else now
        current = {'captured_at': now, 'quota': record}
        windows = buckets(current, now)
        if not windows:
            return
        try:
            with open(path, encoding='utf-8') as handle:
                saved = obj(json.load(handle))
        except (OSError, ValueError):
            saved = {}
        stamp = saved.get('captured_at')
        if known(stamp) and 0 <= stamp <= now:
            previous = buckets(saved, stamp)
            if redraw(previous, windows, now):
                return previous
        write_record(path, current)
        return windows


def write_record(path, record):
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix='.tmp-agy-', dir=directory)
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


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        print('status: bad input')
        return
    windows = None
    try:
        windows = save(data)
    except Exception:
        pass
    try:
        print(render(data, time.time(), windows))
    except Exception:
        print('status: error')


if __name__ == '__main__':
    main()
