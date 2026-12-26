"""Claude Code status line: directory, plan usage and context, so /usage need not be typed.

    my-project/src · 5h 34% · 7d 61% ↻3d · ctx 42%

Wired as `statusLine` in Claude's settings.json by `ai-usages install-statuslines`,
run as `python3 -I <this file>`. Claude pipes the session's JSON on stdin;
`rate_limits` appears only once the server has reported usage.

Each redraw also saves the numeric `rate_limits` fields, and nothing else, to
<state>/claude.json, but only when at least one window has a numeric
`used_percentage`: a new session reports none until the server answers, and must not
erase the last known values. Each window is merged with the saved one, so an idle
session redrawing older cached numbers cannot replace newer ones, and the file is
rewritten only when a stored field changes.

The format and the merge rules are in statusline_common.py. Whatever goes wrong, the
script prints a short marker and exits 0.
"""
import importlib.util
import os
import time

if __package__:
    from . import statusline_common as common

WINDOWS = {'five_hour': '5h', 'seven_day': '7d'}


def limits_of(data):
    limits = common.obj(data.get('rate_limits'))
    return {name: common.obj(limits.get(name)) for name in WINDOWS}


def capture(data):
    """The numeric usage fields of the session JSON, or None when the server has reported none."""
    saved = {name: {key: limit[key] for key in ('used_percentage', 'resets_at') if common.known(limit.get(key))}
             for name, limit in limits_of(data).items()}
    if not any('used_percentage' in limit for limit in saved.values()):
        return None
    return saved


def readings(record, now):
    """{label: reading} of a saved record's windows with a used value, without readings from the future."""
    found = {}
    for name, label in WINDOWS.items():
        window = common.obj(common.obj(record).get(name))
        if common.known(window.get('used_percentage')):
            captured = window.get('captured_at', record.get('captured_at'))
            found[label] = common.reading(window['used_percentage'], window.get('resets_at'),
                                          captured if common.known(captured) else None,
                                          window.get('reset_captured_at'), now)
    return {label: reading for label, reading in found.items() if reading}


def merge(old, new, now):
    """The record to save after `new` was reported: each window merged on its own."""
    old, new = readings(old, now), readings(dict(new, captured_at=now), now)
    windows = {}
    for name, label in WINDOWS.items():
        kept = common.merge_saved(old.get(label), new.get(label), common.LENGTHS[label])
        if kept is not None:
            windows[name] = dict(common.stored_times(kept), used_percentage=kept['used'])
    stamps = [w['captured_at'] for w in windows.values() if w['captured_at'] is not None]
    return dict(windows, captured_at=max(stamps, default=None))


def save(data, now=None):
    new = capture(data)
    if new is None:
        return

    def change(old):
        at = time.time() if now is None else now  # under the lock, so no other save is later
        record = merge(old, new, at)
        # A redraw repeating (or lowering) known values changes nothing.
        return None if readings(record, at) == readings(old, at) else record

    common.update('claude', 'claude.json', change)


def render(data, now, windows=None):
    """The line for what this session reports."""
    return common.line(data, {WINDOWS[name]: {'used': limit.get('used_percentage'), 'resets_at': limit.get('resets_at')}
                              for name, limit in limits_of(data).items()}, now)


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
