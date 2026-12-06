"""Claude Code statusLine wrapper: save the plan usage, then render the real status line.

Wired by `ai-usages install-claude-hook` as

    python3 -I <this file> --script <original statusline.py>
    python3 -I <this file> --command '<original shell command>'
    python3 -I <this file> --none          (there was no status line)

Claude pipes the session JSON on stdin. Only the numeric `rate_limits` fields are
saved, to <state>/claude.json, and only when at least one window has a numeric
`used_percentage`: a new session reports no `rate_limits` until the server
answers, and must not erase the last known values. The original status line then
receives the same stdin, in this process for a Python script (no second
interpreter start). Saving never breaks the status line.

Standalone on purpose: `python3 -I` leaves this directory off sys.path.
"""
import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import time

WINDOWS = ('five_hour', 'seven_day')


def known(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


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


def save(text, now):
    try:
        record = capture(json.loads(text), now)
    except ValueError:
        return
    if record is None:
        return
    directory = os.environ.get('AI_USAGES_STATE') or os.path.expanduser('~/.local/state/ai-usages')
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.tmp-claude-', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(record, handle)
        os.replace(tmp, os.path.join(directory, 'claude.json'))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def render(argv, text):
    if len(argv) == 2 and argv[0] == '--script':
        sys.stdin = io.StringIO(text)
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
