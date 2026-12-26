"""Antigravity (agy) status line in the same format as the Claude Code one:

    ai-usages · 5h 34% · 7d 61% ↻3d · ctx 42%

Wired as `statusLine` in ~/.gemini/antigravity-cli/settings.json by
`ai-usages install-statuslines`, run as `python3 -I <this file>`. agy pipes a
JSON object on stdin whose `quota` maps bucket ids (e.g. "gemini-weekly") to
{remaining_fraction | remaining_amount, reset_time, reset_in_seconds, disabled}.
Only Gemini buckets are shown and saved.

Each redraw saves the remaining fraction and reset times (and nothing else) to
<state>/agy-statusline.json. Each window is merged with the saved one, as for
Claude, and the line shows the merged reading of every window that agy reported.

The format and the merge rules are in statusline_common.py. Whatever goes wrong,
the script prints a short marker and exits 0.
"""
import datetime
import importlib.util
import os
import time

if __package__:
    from . import statusline_common as common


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


def gemini(quota):
    """{label: (bucket id, bucket)} of the enabled Gemini buckets with a known remaining fraction."""
    found = {}
    for bucket_id, bucket in common.obj(quota).items():
        label = window_of(bucket_id) if 'gemini' in bucket_id.lower() else None
        bucket = common.obj(bucket)
        if label and bucket.get('disabled') is not True and common.known(bucket.get('remaining_fraction')):
            found[label] = bucket_id, bucket
    return found


def used(bucket):
    """Percent used, without float noise: 32.00000000000001 must not count as more than a polled 32."""
    return max(0.0, min(100.0, round((1 - bucket['remaining_fraction']) * 100, 6)))


def relative_reset(bucket, now):
    left = bucket.get('reset_in_seconds')
    return now + left if common.known(left) and left > 0 and common.known(now + left) else None


def kept_fields(bucket):
    """What is saved of a bucket as agy reported it. Version 0.4.0 can read these fields."""
    fields = {key: bucket[key] for key in ('remaining_fraction', 'reset_in_seconds') if common.known(bucket.get(key))}
    if absolute_reset(bucket.get('reset_time')) is not None:
        fields['reset_time'] = bucket['reset_time']
    return fields


def readings(record, now):
    """{label: reading} of a saved record, without readings from the future.

    Each also has the bucket's 'id' and the 'fields' it was read from. A bucket saved by
    0.4.0 has no time of its own, and its reset is only in those fields.
    """
    record, found = common.obj(record), {}
    for label, (bucket_id, bucket) in gemini(record.get('quota')).items():
        at = bucket.get('captured_at', record.get('captured_at'))
        if not common.known(at) or at < 0:
            continue
        reset = bucket.get('resets_at')
        if 'captured_at' not in bucket:
            reset = absolute_reset(bucket.get('reset_time')) or relative_reset(bucket, at)
        reading = common.reading(used(bucket), reset, at, bucket.get('reset_captured_at'), now)
        if reading:
            found[label] = dict(reading, id=bucket_id, fields=kept_fields(bucket))
    return found


def merge(old, bucket_id, bucket, now, length):
    """The reading to keep of the saved one (or None) and what agy just reported.

    Without an absolute reset the countdown may be an idle session's cached one, which
    must not look like a new window: with the same usage it can only supply a missing
    deadline, and with other usage it counts only once the saved deadline has passed.
    """
    reset, replaces = absolute_reset(bucket.get('reset_time')), False
    if reset is None:
        reset = relative_reset(bucket, now)
        if reset is not None and old:
            if old['used'] == used(bucket):
                return old if old['resets_at'] is not None else dict(old, resets_at=reset, reset_captured_at=now)
            if old['resets_at'] is not None:
                replaces = old['resets_at'] <= now  # a new window, however close the two deadlines are
                if not replaces:
                    reset = None  # merging keeps the saved deadline
    new = dict(common.reading(used(bucket), reset, now, now, now), id=bucket_id, fields=kept_fields(bucket))
    return new if replaces else common.merge_saved(old, new, length)


def save(data, now=None):
    """Merge the reported windows into the saved ones; returns the merged readings to show, or None."""
    if os.environ.get('AI_USAGES_AGY_PROBE') == '1':
        return None  # A /usage subprocess must not impersonate an interactive session.
    reported = gemini(data.get('quota'))
    if not reported:
        return None
    merged = {}

    def change(record):
        at = time.time() if now is None else now
        old = readings(record, at)
        merged.update(old)
        for label, (bucket_id, bucket) in reported.items():
            merged[label] = merge(old.get(label), bucket_id, bucket, at, common.LENGTHS[label])
        if merged == old:
            return None  # a redraw repeating (or lowering) known values
        return {'captured_at': max(kept['captured_at'] for kept in merged.values()),
                'quota': {kept['id']: dict(kept['fields'], **common.stored_times(kept)) for kept in merged.values()}}

    common.update('agy', 'agy-statusline.json', change)
    return {label: merged[label] for label in reported} if merged else None


def render(data, now, windows=None):
    """The line for the merged windows, or for what this session reports when they are not known."""
    if windows is None:
        windows = {label: merge(None, bucket_id, bucket, now, common.LENGTHS[label])
                   for label, (bucket_id, bucket) in gemini(data.get('quota')).items()}
    return common.line(data, windows, now)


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
