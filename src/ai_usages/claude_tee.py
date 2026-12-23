"""Claude Code statusLine wrapper: save the plan usage, then render the real status line.

Wired by `ai-usages install-claude-hook` as

    python3 -I <this file> --script <original statusline.py>
    python3 -I <this file> --command '<original shell command>'
    python3 -I <this file> --none          (there was no status line)

Claude pipes the session JSON on stdin. Only the numeric `rate_limits` fields are
saved, to <state>/claude.json, and only when at least one window has a numeric
`used_percentage`: a new session reports no `rate_limits` until the server
answers, and must not erase the last known values. Each window is merged with the
saved one (`merge_saved`), so an idle session redrawing older cached numbers
cannot replace newer ones, and the file is rewritten only when a stored field
changes. The original status line then receives the same stdin, in this process
for a Python script (no second interpreter start). Saving never breaks the
status line.

Standalone on purpose: `python3 -I` leaves this directory off sys.path.
"""
import fcntl
import io
import json
import math
import os
import runpy
import subprocess
import sys
import tempfile
import time

WINDOWS = {'five_hour': 5 * 3600, 'seven_day': 7 * 86400}  # name: length in seconds
SAME_WINDOW = 3600  # tolerate differences between reset times from /usage and the status line
CACHE_LOCK_TIMEOUT = 0.1


def known(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # integer too large to convert to float
        return False


def capture(data, now):
    """The numeric usage fields to save, or None when the server has reported none."""
    if not isinstance(data, dict) or not isinstance(data.get('rate_limits'), dict):
        return None
    limits = data['rate_limits']
    saved = {'captured_at': now}
    for name in WINDOWS:
        limit = limits.get(name) if isinstance(limits.get(name), dict) else {}
        saved[name] = {key: limit[key] for key in ('used_percentage', 'resets_at') if known(limit.get(key))}
    if not any(known(saved[name].get('used_percentage')) for name in WINDOWS):
        return None
    return saved


def reading(record, name):
    """One window of a saved record, or None without a used value.

    {'used', 'resets_at', 'captured_at', 'reset_captured_at'}: usage keeps the time it was
    first seen, so a later correction of the reset time carries its own capture time.
    """
    if not isinstance(record, dict) or not isinstance(record.get(name), dict):
        return None
    window = record[name]
    if not known(window.get('used_percentage')):
        return None
    captured = window.get('captured_at', record.get('captured_at'))
    captured = captured if known(captured) else None
    corrected = window.get('reset_captured_at')
    return {'used': window['used_percentage'],
            'resets_at': window.get('resets_at') if known(window.get('resets_at')) else None,
            'captured_at': captured,
            'reset_captured_at': corrected if known(corrected) else captured}


def stored(kept):
    """The JSON fields of one window."""
    fields = {'used_percentage': kept['used'], 'captured_at': kept['captured_at']}
    if kept['resets_at'] is not None:
        fields['resets_at'] = kept['resets_at']
        if kept.get('reset_captured_at') not in (None, kept['captured_at']):
            fields['reset_captured_at'] = kept['reset_captured_at']
    return fields


def merge_window(a, b):
    """The reading to keep of two readings of the same window (either may be None).

    A reset more than SAME_WINDOW later is a newer window and wins. Within one window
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
    if abs(a['resets_at'] - b['resets_at']) > SAME_WINDOW:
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


def merge(old, new):
    """The record to save: each window merged on its own."""
    windows = {}
    for name, length in WINDOWS.items():
        kept = merge_saved(reading(old, name), reading(new, name), length)
        if kept is not None:
            windows[name] = stored(kept)
    stamps = [w['captured_at'] for w in windows.values() if w['captured_at'] is not None]
    return dict(windows, captured_at=max(stamps, default=None))


def save(text, now):
    try:
        record = capture(json.loads(text), now)
    except ValueError:
        return
    if record is None:
        return
    directory = os.environ.get('AI_USAGES_STATE') or os.path.expanduser('~/.local/state/ai-usages')
    if not os.path.isabs(directory):  # a session's cwd may differ from the notifier's
        return
    os.makedirs(directory, mode=0o700, exist_ok=True)
    with open(os.path.join(directory, 'claude.lock'), 'a') as lock:
        deadline = time.monotonic() + CACHE_LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                left = deadline - time.monotonic()
                if left <= 0:
                    return
                time.sleep(min(0.01, left))
        save_locked(os.path.join(directory, 'claude.json'), record)


def save_locked(path, record):
    try:
        with open(path, encoding='utf-8') as handle:
            old = json.load(handle)
    except (OSError, ValueError):
        old = None
    record = merge(old, record)
    if isinstance(old, dict) and all(reading(record, name) == reading(old, name) for name in WINDOWS):
        return  # a redraw repeating (or lowering) known values
    fd, tmp = tempfile.mkstemp(prefix='.tmp-claude-', dir=os.path.dirname(path))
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


def render(argv, text):
    if len(argv) == 2 and argv[0] == '--script':
        sys.stdin = io.TextIOWrapper(io.BytesIO(text.encode('utf-8')), encoding='utf-8')
        sys.argv = [argv[1]]
        runpy.run_path(argv[1], run_name='__main__')
    elif len(argv) == 2 and argv[0] == '--command':
        result = subprocess.run(argv[1], shell=True, input=text, text=True, stdout=subprocess.PIPE)
        sys.stdout.write(result.stdout)
    elif argv == ['--none']:
        pass
    else:
        print('status: ai-usages hook misconfigured')


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    text = sys.stdin.read()
    try:
        save(text, time.time())
    except Exception:
        pass
    try:
        render(argv, text)
    except Exception:
        print('status: error')


if __name__ == '__main__':
    main()
