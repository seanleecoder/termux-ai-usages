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
import json
import os
import sys
import tempfile
import time

WARN, ALERT = 50, 80
CYAN, YELLOW, RED, RESET = '\033[36m', '\033[33m', '\033[31m', '\033[0m'


def obj(value):
    return value if isinstance(value, dict) else {}


def known(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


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


def buckets(data, now):
    """Gemini windows: {'5h'|'7d': {'used', 'resets_in'}}, from the quota object."""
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
        resets_in = bucket.get('reset_in_seconds')
        windows[label] = {'used': max(0.0, min(100.0, (1 - fraction) * 100)),
                          'resets_in': resets_in if known(resets_in) else None}
    return windows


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


def render(data, now):
    directory = where(data)
    parts = [directory] if directory else []
    windows = buckets(data, now)
    if windows:
        for label in ('5h', '7d'):
            window = windows.get(label, {})
            used = window.get('used')
            reset = until(window.get('resets_in')) if level(used) else ''
            parts.append(f'{label} {pct(used)}{reset}')
    else:
        parts.append('usage ?')
    context = data.get('context_window')
    if isinstance(context, dict):
        parts.append(f'ctx {pct(context.get("used_percentage"))}')
    return ' · '.join(parts)


def save(data, now):
    """Keep only the numeric fields of each quota bucket."""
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
    fd, tmp = tempfile.mkstemp(prefix='.tmp-agy-', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump({'captured_at': now, 'quota': record}, handle)
        os.replace(tmp, os.path.join(directory, 'agy-statusline.json'))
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
    now = time.time()
    try:
        save(data, now)
    except Exception:
        pass
    try:
        print(render(data, now))
    except Exception:
        print('status: error')


if __name__ == '__main__':
    main()
