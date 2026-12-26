"""Antigravity (agy) status line in the same format as the Claude Code one:

    ai-usages · 5h 34% · 7d 61% ↻3d · ctx 42%

Wired as `statusLine` in ~/.gemini/antigravity-cli/settings.json by
`ai-usages install-statuslines`, run as `python3 -I <this file>`. agy pipes a
JSON object on stdin whose `quota` maps bucket ids (e.g. "gemini-weekly") to
{remaining_fraction | remaining_amount, reset_time, reset_in_seconds, disabled}.
Only Gemini buckets are shown. Every bucket's numeric fields, `disabled` flag
and `reset_time` (and nothing else) are also saved to <state>/agy-statusline.json.

The format is in statusline_common.py. Whatever goes wrong, the script prints a
short marker and exits 0.
"""
import datetime
import importlib.util
import os
import time

if __package__:
    from . import statusline_common as common

RESET_TOLERANCE = 60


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
    quota = common.obj(data.get('quota'))
    windows = {}
    for bucket_id, bucket in quota.items():
        bucket = common.obj(bucket)
        if not isinstance(bucket_id, str) or 'gemini' not in bucket_id.lower() or bucket.get('disabled') is True:
            continue
        label = window_of(bucket_id)
        fraction = bucket.get('remaining_fraction')
        if label is None or not common.known(fraction):
            continue
        absolute = absolute_reset(bucket.get('reset_time'))
        left = bucket.get('reset_in_seconds')
        deadline = absolute
        if deadline is None and common.known(left) and left > 0 and common.known(now + left):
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


def save(data, now=None):
    """Keep the first capture of unchanged quota, including its original deadlines."""
    if os.environ.get('AI_USAGES_AGY_PROBE') == '1':
        return None  # A /usage subprocess must not impersonate an interactive session.
    quota = common.obj(data.get('quota'))
    record = {}
    for bucket_id, bucket in quota.items():
        if isinstance(bucket_id, str) and isinstance(bucket, dict):
            record[bucket_id] = {key: bucket[key] for key in
                                 ('remaining_fraction', 'remaining_amount', 'reset_in_seconds', 'disabled')
                                 if common.known(bucket.get(key)) or isinstance(bucket.get(key), bool)}
            if isinstance(bucket.get('reset_time'), str):
                record[bucket_id]['reset_time'] = bucket['reset_time'][:40]
    if not record:
        return None
    shown = {}

    def change(old):
        at = time.time() if now is None else now
        current = {'captured_at': at, 'quota': record}
        shown.update(buckets(current, at))
        if not shown:
            return None
        old = common.obj(old)
        stamp = old.get('captured_at')
        if common.known(stamp) and 0 <= stamp <= at:
            previous = buckets(old, stamp)
            if redraw(previous, shown, at):
                shown.update(previous)
                return None
        return current

    common.update('agy', 'agy-statusline.json', change)
    return shown or None


def render(data, now, windows=None):
    return common.line(data, buckets(data, now) if windows is None else windows, now)


def load_common():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'statusline_common.py')
    spec = importlib.util.spec_from_file_location('ai_usages_statusline_common', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == '__main__':
    try:
        common = load_common()
        common.run(render, save)
    except Exception:
        print('status: error')
