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

The notifier also writes the file, through `update`, when a live read shows that
usage dropped before its reset. Such a window carries a guard: `dropped_from`,
the highest percentage seen before the drop, `guard_until`, when the guard ends
at the latest, and possibly `pending`, an increase waiting for a second one.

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

WINDOWS = ('five_hour', 'seven_day')
SAME_WINDOW = 3600  # tolerate differences between reset times from /usage and the status line
RESET_JITTER = 60  # a reset time moving by more than this is a correction, not noise between sessions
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


def guard_of(record, name):
    """{'dropped_from', 'until', 'pending', 'pending_at'} of a window that dropped before its reset, or None."""
    window = record.get(name) if isinstance(record, dict) else None
    if not isinstance(window, dict) or not known(window.get('dropped_from')) or not known(window.get('guard_until')):
        return None
    pending = known(window.get('pending')) and known(window.get('pending_at'))
    return {'dropped_from': window['dropped_from'], 'until': window['guard_until'],
            'pending': window['pending'] if pending else None,
            'pending_at': window['pending_at'] if pending else None}


def stored(kept, guard=None):
    """The JSON fields of one window. Optional ones are left out when they say nothing."""
    fields = {'used_percentage': kept['used'], 'captured_at': kept['captured_at']}
    if kept['resets_at'] is not None:
        fields['resets_at'] = kept['resets_at']
        if kept.get('reset_captured_at') not in (None, kept['captured_at']):
            fields['reset_captured_at'] = kept['reset_captured_at']
    if guard:
        fields.update(dropped_from=guard['dropped_from'], guard_until=guard['until'])
        if guard['pending'] is not None:
            fields.update(pending=guard['pending'], pending_at=guard['pending_at'])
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


def reset_moved(old_reset, new_reset, at):
    """True when a reset time changed by more than jitter, or to the other side of `at`."""
    return abs(old_reset - new_reset) > RESET_JITTER or (old_reset <= at) != (new_reset <= at)


def merge_saved(old, new):
    """merge_window for a status line reading, except that repeated usage keeps its first capture time.

    A repeat proves nothing about its age, even when the other window changed. It can still
    correct the reset time.
    """
    if old is None or new is None or old['used'] != new['used']:
        return merge_window(old, new)
    before, after, at = old['resets_at'], new['resets_at'], new['captured_at']
    if after is None:
        return old if before is None or at < before else new
    if before is None or abs(before - after) > SAME_WINDOW:
        return merge_window(old, new)
    if at > (old['reset_captured_at'] or 0) and reset_moved(before, after, at):
        return dict(old, resets_at=after, reset_captured_at=at)
    return old


def merge_guarded(old, guard, new):
    """(reading, guard) after a status line reading of a window that dropped before its reset.

    Idle sessions still redraw numbers from before the drop. Only a value above that high, or
    two different increases in a row below it, is taken as growth.
    """
    at, used = new['captured_at'], new['used']
    reset = old['resets_at'] if old['resets_at'] is not None else guard['until']
    if at >= guard['until'] or (new['resets_at'] is not None and new['resets_at'] - reset > SAME_WINDOW):
        return merge_saved(old, new), None
    if at <= (old['captured_at'] or 0) or used < old['used'] or used == guard['dropped_from'] or (
            old['resets_at'] is not None and new['resets_at'] is not None
            and old['resets_at'] - new['resets_at'] > SAME_WINDOW):
        return old, guard
    if used == old['used']:
        kept = merge_saved(old, new)
        return kept, guard if kept['resets_at'] is None else dict(guard, until=kept['resets_at'])
    grown = dict(new, resets_at=new['resets_at'] if new['resets_at'] is not None else old['resets_at'])
    if used > guard['dropped_from']:
        return grown, None
    pending = guard['pending']
    if pending is not None and (at < guard['pending_at'] or used == pending):
        return old, guard
    if pending is None or used < pending:
        return old, dict(guard, pending=used, pending_at=at)
    return grown, None


def with_stamp(windows):
    """The record of these stored windows, stamped with the newest capture time."""
    stamps = [w['captured_at'] for w in windows.values() if w['captured_at'] is not None]
    return dict(windows, captured_at=max(stamps, default=None))


def clean(record):
    """A saved record reduced to the fields this version knows."""
    return with_stamp({name: stored(reading(record, name), guard_of(record, name))
                       for name in WINDOWS if reading(record, name)})


def merge(old, new):
    """The record to save: each window merged on its own."""
    windows = {}
    for name in WINDOWS:
        before, after, guard = reading(old, name), reading(new, name), guard_of(old, name)
        if before is not None and after is not None and guard is not None:
            kept, guard = merge_guarded(before, guard, after)
        else:
            kept = merge_saved(before, after)
        if kept is not None:
            windows[name] = stored(kept, guard)
    return with_stamp(windows)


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
    update(directory, lambda old: merge(old, record))


def update(directory, change):
    """Replace claude.json with `change(saved record)` under its lock.

    Nothing is written when `change` returns None or the same fields, or when the lock stays busy.
    """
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
        update_locked(os.path.join(directory, 'claude.json'), change)


def update_locked(path, change):
    try:
        with open(path, encoding='utf-8') as handle:
            old = json.load(handle)
    except (OSError, ValueError):
        old = None
    record = change(old)
    if record is None or (isinstance(old, dict) and record == clean(old)):
        return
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
