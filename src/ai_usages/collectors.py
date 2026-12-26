"""Read each tool's plan usage into one shape.

A provider is a dict:
    {'id', 'name', 'captured_at': epoch|None, 'windows': [window], 'note': str|None}
and a window is
    {'label', 'used': percent|None, 'resets_at': epoch|None}.
Claude windows also carry their own `captured_at`.
`used` is the percent of the window already consumed, for every tool. A missing
value stays None, never 0. Nothing besides these numbers is kept: prompts,
history, paths and credentials are never read into the result.

Each tool has a local source that its own sessions write, and a live one that a
LivePoller asks for on a schedule. A collector's `collect` returns one provider,
or None when its CLI is not installed and no usage was saved.
"""
import datetime
import glob
import json
import os
import re
import select
import shutil
import signal
import subprocess
import time
from contextlib import ExitStack, contextmanager, suppress

from . import __version__, agy_statusline
from .claude_tee import SAME_WINDOW, WINDOWS, known as finite, merge_window, reading
from .notify import usage_text
from .state import child_env, read_json, write_json

POLL_INTERVAL = 10 * 60  # seconds between live reads of each tool


NAMES = {'claude': 'CC', 'codex': 'CX', 'agy': 'AGY'}
NO_DATA = {'claude': 'no data yet: run a Claude Code turn',
           'codex': 'no data yet: run a Codex turn',
           'agy': 'no data yet: run an Antigravity turn'}


def provider(ident, captured_at, windows, note=None):
    return {'id': ident, 'name': NAMES[ident], 'captured_at': captured_at, 'windows': windows, 'note': note}


def no_data(ident, error=None):
    return provider(ident, None, [], error or NO_DATA[ident])


def known(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def iso_epoch(text):
    """Epoch seconds for an ISO-8601 time, or None."""
    if not isinstance(text, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.timestamp()


def window_label(minutes):
    if minutes == 10080:
        return '7d'
    if known(minutes) and minutes % 60 == 0:
        return f'{int(minutes // 60)}h'
    return f'{minutes}m' if known(minutes) else '?'


def tool(name):
    """A CLI's absolute path: PATH first, then ~/.local/bin (absent from PATH under Termux:Boot).

    None when neither holds an executable file of that name: the tool is not installed.
    """
    found = shutil.which(name) or shutil.which(os.path.expanduser(f'~/.local/bin/{name}'))
    return os.path.abspath(found) if found else None


def run_usage(name, command, parse, timeout, cwd, env):
    """(windows, error) from one run of a CLI's /usage command."""
    try:
        # The state directory as cwd keeps the CLI out of the caller's project; errors='replace'
        # turns undecodable output into a "gave no usage" note instead of an exception.
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                errors='replace', timeout=timeout, env=env, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, f'{name} /usage failed: {type(error).__name__}'
    windows = parse(result.stdout)
    if result.returncode != 0 or not windows:
        return None, f'{name} /usage gave no usage (exit {result.returncode})'
    return windows, None


# Live readings ---------------------------------------------------------------

LIVE_LABEL = re.compile(r'\?|\d+(?:\.\d+)?[dhm]')
LIVE_WINDOW = {'label', 'used', 'resets_at', 'captured_at'}
LIVE_OPTIONAL = {'claude': {'reset_hour', 'dropped_from'}}
LIVE_RECORD = {'captured_at', 'windows'}


def live_window(ident, window, latest):
    """True for a window that this tool's collector could have saved, read no later than `latest`."""
    optional = LIVE_OPTIONAL.get(ident, set())
    if not isinstance(window, dict) or not LIVE_WINDOW <= set(window) <= LIVE_WINDOW | optional:
        return False
    label, used, reset, at = (window[key] for key in ('label', 'used', 'resets_at', 'captured_at'))
    if not finite(at) or not 0 <= at <= latest or not all(finite(window[key]) for key in optional & set(window)):
        return False
    if not isinstance(label, str) or (used is not None and not (finite(used) and used >= 0)) \
            or (reset is not None and not (finite(reset) and reset >= 0)):
        return False
    if ident == 'codex':  # reports any window length, and may leave out a percentage
        return LIVE_LABEL.fullmatch(label) is not None
    return label in agy_statusline.LABELS and used is not None and (ident != 'agy' or used <= 100 and reset != 0)


def live_reading(ident, record, now):
    """`record` when it is a complete live reading of this tool from no later than `now`, else None.

    An unknown key makes it invalid, so the file never holds more than usage numbers.
    """
    allowed = LIVE_RECORD | {'preferred'} if ident == 'codex' else LIVE_RECORD
    if not isinstance(record, dict) or not LIVE_RECORD <= set(record) <= allowed:
        return None
    at, windows = record['captured_at'], record['windows']
    if not finite(at) or not 0 <= at <= now or not isinstance(record.get('preferred', False), bool):
        return None
    if not isinstance(windows, list) or not all(live_window(ident, window, at) for window in windows):
        return None
    if ident != 'codex' and len({window['label'] for window in windows}) < len(windows):
        return None
    return record if any(window['used'] is not None for window in windows) else None


def newest(reading, earlier):
    """The later of two live readings as a whole."""
    return earlier if earlier and earlier['captured_at'] > reading['captured_at'] else reading


class LivePoller:
    """One tool's live readings: when to poll, the last success, and the error since then.

    A poll is due `every` seconds after the last attempt ended, here or in another process
    such as `ai-usages status`; 0 turns live readings off. A success is kept in
    <state>/<ident>-live.json as {'captured_at', 'windows', optional 'preferred'}, where
    `captured_at` is the time the last poll ended and each window has its own. Without a
    state directory it stays in memory. `merge(reading, earlier)` returns what to keep of
    two successful readings, and `combine`, by default the same, of a new poll and the last
    known reading. `earlier` can be None.
    """

    def __init__(self, ident, state=None, every=POLL_INTERVAL, clock=None, merge=newest, combine=None):
        self.ident, self.state, self.every, self.clock = ident, state, every, clock
        self.merge, self.combine = merge, combine or merge
        self.path = os.path.join(state, f'{ident}-live.json') if state else None
        self.reading = None
        self.checked_at = None
        self.error = None

    def time(self, now):
        """The current time; `now` is the start of the tick, before other tools were polled."""
        return self.clock() if self.clock else now

    def update(self, now, force, read):
        """The last successful reading, after a poll when one is due or forced.

        `read(now)` asks the CLI and returns (fields, error), where fields holds at least
        'windows', or is None after a failure. `read` is None when the CLI is not installed.
        """
        if read is None or not self.every:
            self.error = None
            return None
        at = self.time(now)
        self.rewind(at)
        self.adopt(self.load(at))
        if force or self.checked_at is None or at - self.checked_at >= self.every:
            self.checked_at = at
            fields, self.error = read(at)
            self.checked_at = done = self.time(now)
            self.rewind(done)
            if fields:
                windows = [dict(window, captured_at=done) for window in fields['windows']]
                self.publish(dict(fields, captured_at=done, windows=windows), now)
            else:
                self.adopt(self.load(self.time(now)))
        return self.reading

    def rewind(self, now):
        """A wall clock that was set back must not stop the polls or keep a reading from the future."""
        if self.checked_at is not None and self.checked_at > now:
            self.checked_at = self.error = None
        if self.reading and self.reading['captured_at'] > now:
            self.reading = None

    def load(self, now):
        return live_reading(self.ident, read_json(self.path), now) if self.path else None

    def adopt(self, reading):
        """Take over what another process saved. Only a later poll moves the next one."""
        if reading is None:
            return
        at, later = reading['captured_at'], self.reading is None or reading['captured_at'] > self.reading['captured_at']
        self.reading = self.merge(reading, self.reading)
        if later and (self.checked_at is None or at > self.checked_at):
            self.checked_at, self.error = at, None

    @contextmanager
    def locked(self):
        """True while holding the lock that the tool's status line also takes, False when that is not possible."""
        with ExitStack() as stack:
            held = False
            if self.state:
                with suppress(OSError):  # not every file system has locks
                    handle = stack.enter_context(open(os.path.join(self.state, f'{self.ident}.lock'), 'a'))
                    held = agy_statusline.try_lock(handle)
            yield held

    def publish(self, reading, now):
        """Keep and share a successful poll. Only this short step is locked, never a running CLI."""
        with self.locked() as locked:
            if locked:
                self.adopt(self.load(self.time(now)))  # another process may have finished meanwhile
            self.reading = self.combine(reading, self.reading)
            if locked:
                with suppress(OSError):  # memory still has it until a restart
                    write_json(self.path, self.reading)


# Claude Code ---------------------------------------------------------------

CLAUDE_WINDOWS = (('five_hour', '5h'), ('seven_day', '7d'))
CLAUDE_LENGTHS = {label: WINDOWS[key] for key, label in CLAUDE_WINDOWS}
RESET_PRECISION = 60  # /usage prints minutes at best


MONTHS = {name: number for number, name in enumerate(
    ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'), 1)}
# Claude Code 2.1.346 also prints progress between usage and the optional reset.
USAGE_LINE = re.compile(
    r'^[ \t]*Current (session|week \(all models\)):[ \t]*(\d+(?:\.\d+)?)% used'
    r'(?:[ \t]*·[ \t]*(?:(?:\d+h(?: \d+m)?|\d+m) of 5h|day \d+ of 7))?'
    r'(?:[ \t]*·[ \t]*resets[ \t]+(.+?))?[ \t]*\r?$',
    re.MULTILINE | re.IGNORECASE)
RESET = re.compile(r'^(?:(?P<mon>[A-Z][a-z]{2})\s+(?P<day>\d{1,2}),?\s+)?(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?\s*'
                   r'(?P<ampm>am|pm)\s*(?:\((?P<tz>[^)]*)\))?$', re.IGNORECASE)


def claude_reset_fields(text, now):
    """Keep the hour range when /usage reports an hour without minutes."""
    match = RESET.match(text.strip()) if isinstance(text, str) else None
    if not match or (match['tz'] or 'UTC').strip().upper() not in ('UTC', 'ETC/UTC', 'GMT'):
        return {'resets_at': None}
    hour = int(match['hour'])
    if not 1 <= hour <= 12:
        return {'resets_at': None}
    hour = hour % 12 + (12 if match['ampm'].lower() == 'pm' else 0)
    hour_only = match['min'] is None
    minute = int(match['min'] or 0)
    utc = datetime.timezone.utc
    today = datetime.datetime.fromtimestamp(now, utc)
    try:
        if match['mon']:
            month = MONTHS.get(match['mon'].title())
            when = datetime.datetime(today.year, month, int(match['day']), hour, minute, tzinfo=utc)
            if when.timestamp() < now - 86400:  # a December run showing a January reset
                when = when.replace(year=today.year + 1)
        else:
            when = today.replace(hour=hour, minute=minute, second=0, microsecond=0)
            stamp = when.timestamp()
            if (hour_only and stamp + 3600 <= now) or (not hour_only and stamp < now - 60):
                when += datetime.timedelta(days=1)
    except (TypeError, ValueError):
        return {'resets_at': None}
    stamp = when.timestamp()
    if hour_only:
        return {'resets_at': None if stamp <= now < stamp + 3600 else stamp, 'reset_hour': stamp}
    return {'resets_at': stamp}


def claude_reset(text, now):
    """Epoch for a /usage reset, or None when the time is unknown."""
    return claude_reset_fields(text, now)['resets_at']


def claude_usage_windows(text, now):
    """Windows from `claude -p /usage` output: session = 5h, week (all models) = 7d."""
    windows = {}
    for kind, used, reset in USAGE_LINE.findall(text):
        label = '5h' if kind.lower() == 'session' else '7d'
        windows[label] = {'label': label, 'used': float(used), **claude_reset_fields(reset, now)}
    return [windows[label] for label in ('5h', '7d') if label in windows]


def confirms(live, saved):
    """True when a live percentage can be the saved one: shown the same, or its decimals cut off."""
    return usage_text(live) == usage_text(saved) or (float(live).is_integer() and 0 < saved - live < 1)


def resolve_claude_reset(saved, live, now):
    """`live` with the reset time that its hour-only text allows, using the status line's when it fits."""
    hour = live.get('reset_hour')
    if hour is None:
        return live
    exact = saved['resets_at'] if saved else None
    if exact is not None and hour <= exact < hour + 3600:
        return dict(live, resets_at=exact)
    if exact is not None and hour - RESET_PRECISION <= exact < hour and live['captured_at'] < exact:
        return dict(live, resets_at=exact)  # 12:59:59 reported as 1pm
    return dict(live, resets_at=None if hour <= now < hour + 3600 else hour)


def dropped_from(live, earlier, length):
    """The highest usage that `earlier` readings of the live read's window showed, or None when it did not drop."""
    at, end = live['captured_at'], live['resets_at'] if live['resets_at'] is not None else live.get('reset_hour')
    began = (at if end is None else end) - length
    highs = [high for r in earlier if r and began <= (r['captured_at'] or 0) <= at
             and (r['resets_at'] is None or r['resets_at'] > at)
             for high in (r['used'], r.get('dropped_from')) if high is not None]
    high = max(highs, default=None)
    return high if high is not None and high > live['used'] and not confirms(live['used'], high) else None


def predates_drop(saved, live, length):
    """True when a newer status line reading may be an idle session's number from before the live drop."""
    if live.get('dropped_from') is None or saved['used'] > live['dropped_from']:
        return False
    at, end = live['captured_at'], live['resets_at']
    if saved['resets_at'] is None:
        if end is None:
            end = at + length if live.get('reset_hour') is None else live['reset_hour'] + 3600
        return saved['captured_at'] < end
    if end is None:
        return saved['resets_at'] - length <= at  # its window had begun by the live read
    return abs(saved['resets_at'] - end) <= SAME_WINDOW


def merge_claude_usage(saved, live, now, live_every, length):
    """Merge a window for display, using the status line's precise reset when it fits.

    A live read at least as new as the saved reading wins even when it is lower: the server
    can lower usage before the reset. A newer saved reading may be an idle session's redraw
    of old numbers, so after a drop it has to exceed the high from before, and otherwise it
    goes through merge_window.
    """
    if live is None:
        return saved
    live = resolve_claude_reset(saved, live, now)
    if saved is None:
        return live
    at, saved_reset, live_reset = live['captured_at'], saved['resets_at'], live['resets_at']
    if at < (saved['captured_at'] or 0):
        if saved_reset is not None and saved_reset <= saved['captured_at']:
            return live  # already over when it was drawn
        if predates_drop(saved, live, length):
            return live
        if (saved_reset is None and live_reset is None and saved['used'] < live['used']
                and now - at < live_every):
            return live
        return merge_window(saved, live)
    confirmed = confirms(live['used'], saved['used'])
    if saved_reset is None:
        return dict(live, used=max(saved['used'], live['used'])) if confirmed else live
    if live_reset is None:
        # Without any reset text the saved reset still applies, unless usage dropped.
        if live.get('reset_hour') is None and at < saved_reset and (confirmed or live['used'] >= saved['used']):
            return dict(live, used=max(saved['used'], live['used']), resets_at=saved_reset)
        return live
    if abs(saved_reset - live_reset) > SAME_WINDOW:
        return saved if live_reset <= at < saved_reset else live  # a late answer about the finished window
    if not confirmed:
        return live
    # The fresh poll confirmed the displayed usage, even if the cached reading has finer precision.
    keep = ((saved['reset_captured_at'] or 0) > at
            or abs(saved_reset - live_reset) <= RESET_PRECISION and (saved_reset <= at) == (live_reset <= at))
    return dict(live, used=max(saved['used'], live['used']), resets_at=saved_reset if keep else live_reset)


def merge_claude_live(reading, earlier):
    """The later reading of each window. Polls already recorded any drop, so nothing is inferred here."""
    if earlier is None:
        return reading
    windows = {window['label']: window for window in reading['windows']}
    for window in earlier['windows']:
        label = window['label']
        if label not in windows or window['captured_at'] >= windows[label]['captured_at']:
            windows[label] = window
    return {'captured_at': max(reading['captured_at'], earlier['captured_at']),
            'windows': [windows[label] for label in CLAUDE_LENGTHS if label in windows]}


class Claude:
    """Claude Code usage merged by window from two sources.

    Status line: claude.json, saved by claude_tee.py whenever a session redraws it.
    Live: `claude -p /usage --no-session-persistence` (no model turn, no transcript).
    It can leave out a window, which then keeps its earlier reading and age.
    Claude runs with TZ=UTC so its reset times can be read without a time zone
    database, and without this process's BUN_OPTIONS, whose relative --preload
    only resolves from the directory the parent session started in.
    """

    def __init__(self, state, every=POLL_INTERVAL, command=None, timeout=60, clock=None):
        self.state, self.timeout = state, timeout
        self.command = list(command) if command else None
        self.poller = LivePoller('claude', state, every, clock, merge_claude_live, self.combine)

    def command_line(self):
        """The /usage command, or None when Claude Code is not installed."""
        if self.command:
            return self.command
        path = tool('claude')
        return [path, '-p', '/usage', '--no-session-persistence'] if path else None

    def run(self, command, now):
        env = child_env(state=self.state)
        env.pop('BUN_OPTIONS', None)
        env['TZ'] = 'UTC'
        return run_usage('claude', command, lambda text: claude_usage_windows(text, now), self.timeout, self.state, env)

    def saved(self):
        """The status line's reading of each window, by label."""
        record = read_json(os.path.join(self.state, 'claude.json'))
        return {label: reading(record, key) for key, label in CLAUDE_WINDOWS}

    def combine(self, new, earlier):
        """A new poll merged with the earlier ones, noting the high that a drop came from."""
        saved = self.saved()
        before = {window['label']: window for window in earlier['windows']} if earlier else {}
        windows = []
        for window in new['windows']:
            label = window['label']
            high = dropped_from(window, (before.get(label), saved[label]), CLAUDE_LENGTHS[label])
            windows.append(window if high is None else dict(window, dropped_from=high))
        new = dict(new, windows=windows)
        return merge_claude_live(earlier, new) if earlier else new

    def collect(self, now, force=False):
        """The merged readings, each window with its own capture time."""
        command = self.command_line()

        def read(at):
            windows, error = self.run(command, at)
            return windows and {'windows': windows}, error

        polled = self.poller.update(now, force, read if command else None)
        live = {w['label']: w for w in polled['windows']} if polled else {}
        now = self.poller.time(now)
        kept = {label: merge_claude_usage(saved, live.get(label), now, self.poller.every, CLAUDE_LENGTHS[label])
                for label, saved in self.saved().items()}
        if not any(kept.values()):
            return no_data('claude', self.poller.error) if command else None
        empty = {'used': None, 'resets_at': None, 'captured_at': None}
        windows = [{'label': label, **{key: (window or empty)[key] for key in empty}} for label, window in kept.items()]
        captured = max((w['captured_at'] for w in windows if w['captured_at'] is not None), default=None)
        return provider('claude', captured, windows, self.poller.error)


# Codex ---------------------------------------------------------------------

BLOCK = 64 * 1024
MARK = b'"rate_limits"'
CODEX_EXIT_TIMEOUT = 5


def codex_event(line):
    """(timestamp, limit_id, windows) from one rollout JSONL line, or None."""
    if MARK not in line:
        return None
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    payload = record.get('payload')
    limits = payload.get('rate_limits') if isinstance(payload, dict) else None
    stamp = iso_epoch(record.get('timestamp'))
    if not isinstance(limits, dict) or stamp is None:
        return None
    windows = []
    for key in ('primary', 'secondary'):
        limit = limits.get(key)
        if not isinstance(limit, dict):
            continue
        windows.append({
            'label': window_label(limit.get('window_minutes')),
            'used': limit.get('used_percent') if known(limit.get('used_percent')) else None,
            'resets_at': limit.get('resets_at') if known(limit.get('resets_at')) else None,
        })
    if not any(known(window['used']) for window in windows):
        return None
    limit_id = limits.get('limit_id') if isinstance(limits.get('limit_id'), str) else None
    return stamp, limit_id, windows


def complete_end(handle, size):
    """Offset just past the file's last newline (0 if it has none)."""
    position = size
    while position > 0:
        start = max(0, position - BLOCK)
        handle.seek(start)
        chunk = handle.read(position - start)
        index = chunk.rfind(b'\n')
        if index >= 0:
            return start + index + 1
        position = start
    return 0


PREFERRED = (None, 'codex')
EXTRA_SCAN = 8 * 1024 * 1024


def last_events(handle, end):
    """The last rate-limit events before `end`, reading backwards in blocks.

    Stops at the first event of the preferred bucket (`limit_id` "codex" or none);
    other buckets found on the way are returned too. Past the first event found,
    at most EXTRA_SCAN more bytes are read looking for a preferred one.
    """
    position, carry, found, first_at = end, b'', [], None
    while position > 0:
        start = max(0, position - BLOCK)
        handle.seek(start)
        data = handle.read(position - start) + carry
        lines = data.split(b'\n')
        carry = lines[0] if start > 0 else b''
        for line in reversed(lines[1:] if start > 0 else lines):
            event = codex_event(line)
            if not event:
                continue
            found.append(event)
            if event[1] in PREFERRED:
                return found
            if first_at is None:
                first_at = start
        position = start
        if first_at is not None and first_at - position > EXTRA_SCAN:
            break
    return found


def codex_live_events(result):
    """[(limit_id, windows)] from an `account/rateLimits/read` result."""
    snapshots = result.get('rateLimitsByLimitId') if isinstance(result, dict) else None
    if not isinstance(snapshots, dict) or not snapshots:
        single = result.get('rateLimits') if isinstance(result, dict) else None
        snapshots = {None: single} if isinstance(single, dict) else {}
    events = []
    for key, snapshot in snapshots.items():
        if not isinstance(snapshot, dict):
            continue
        windows = []
        for name in ('primary', 'secondary'):
            limit = snapshot.get(name)
            if not isinstance(limit, dict):
                continue
            windows.append({
                'label': window_label(limit.get('windowDurationMins')),
                'used': limit.get('usedPercent') if known(limit.get('usedPercent')) else None,
                'resets_at': limit.get('resetsAt') if known(limit.get('resetsAt')) else None,
            })
        if any(known(window['used']) for window in windows):
            limit_id = snapshot.get('limitId') if isinstance(snapshot.get('limitId'), str) else key
            events.append((limit_id, windows))
    return events


def codex_live(result):
    """The live reading's fields: the main bucket, or another one when the account has no main bucket."""
    events = codex_live_events(result)
    preferred = [event for event in events if event[0] in PREFERRED]
    limit_id, windows = max(preferred or events, default=(None, None), key=lambda event: event[0] == 'codex')
    return {'windows': windows, 'preferred': limit_id in PREFERRED} if windows else None


def codex_read_at(reading):
    """When the windows were read; a later poll may have reported only another bucket."""
    return reading['windows'][0]['captured_at']


def merge_codex_live(reading, earlier):
    """The main bucket's latest windows, or another bucket's while there are none, and the last poll's time."""
    if earlier is None:
        return reading
    kept = max(reading, earlier, key=lambda each: (each.get('preferred', False), codex_read_at(each)))
    return dict(kept, captured_at=max(reading['captured_at'], earlier['captured_at']))


def rpc_reply(line):
    """(result, error) when `line` is the reply to request 1, else None (other or undecodable lines)."""
    try:
        reply = json.loads(line)
    except ValueError:  # includes UnicodeDecodeError
        return None
    if not isinstance(reply, dict) or reply.get('id') != 1:
        return None
    if 'error' in reply:
        return None, 'codex rate-limit read refused'
    return reply.get('result'), None


def codex_rate_limits(command=None, timeout=30, cwd=None, *, home=None):
    """(result, error): one `account/rateLimits/read` over the app server's stdio JSON-RPC.

    Reads the account's current limits without starting a thread or a model turn.
    `cwd` keeps the server out of the caller's directory and its project config.
    """
    command = list(command) if command else [tool('codex') or 'codex', 'app-server']
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, start_new_session=True, cwd=cwd,
                                   env=child_env(state=cwd, codex_home=home))
    except OSError as error:
        return None, f'codex app-server failed: {type(error).__name__}'
    try:
        for message in ({'id': 0, 'method': 'initialize',
                         'params': {'clientInfo': {'name': 'ai-usages', 'version': __version__}}},
                        {'method': 'initialized'},
                        {'id': 1, 'method': 'account/rateLimits/read', 'params': None}):
            process.stdin.write(json.dumps(message).encode() + b'\n')
        process.stdin.flush()
        # Raw reads into our own buffer: select() only sees the pipe, so a line already
        # pulled into a Python buffer would otherwise wait for the deadline.
        fd, buffer, eof = process.stdout.fileno(), b'', False
        deadline = time.monotonic() + timeout
        while True:
            while b'\n' in buffer:
                line, buffer = buffer.split(b'\n', 1)
                found = rpc_reply(line)
                if found is not None:
                    return found
            if eof:
                break
            left = deadline - time.monotonic()
            if left <= 0:
                break
            ready, _, _ = select.select([fd], [], [], min(1.0, left))
            if not ready and process.poll() is not None:
                ready, _, _ = select.select([fd], [], [], 0)  # bytes written just before exit
                if not ready:
                    break
            if ready:
                chunk = os.read(fd, 65536)
                if chunk:
                    buffer += chunk
                else:
                    eof = True
                    if buffer:
                        buffer += b'\n'  # a last reply without a newline
        return None, 'codex app-server gave no rate limits'
    except OSError as error:
        return None, f'codex app-server failed: {type(error).__name__}'
    finally:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            process.wait(CODEX_EXIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
            process.wait()
        for stream in (process.stdin, process.stdout):
            try:
                stream.close()
            except OSError:
                pass


class Codex:
    """Codex usage from the newest of two sources.

    Live: `account/rateLimits/read` through `codex app-server`. Logs: the rollout
    JSONL files, a backwards scan once per file, then only appended lines.
    Log events carry the server's time, so the newer source wins even when it is lower.
    The default live reader needs the codex CLI: without it only the logs are read.
    """

    RECENT_DAYS = 8

    def __init__(self, home=None, every=POLL_INTERVAL, live=None, state=None, clock=None):
        self.home = os.path.join(os.getcwd(), home or os.environ.get('CODEX_HOME')
                                 or os.path.expanduser('~/.codex'))
        self.needs_cli = live is None
        self.live = live or (lambda: codex_rate_limits(cwd=state, home=self.home))
        self.poller = LivePoller('codex', state, every, clock, merge_codex_live)
        self.files = {}   # path -> (inode, offset of the first unread complete line)
        self.events = {}  # limit_id -> newest logged (timestamp, limit_id, windows)
        self.cold_done = False

    def consider(self, event):
        if event is None:
            return
        current = self.events.get(event[1])
        if current is None or event[0] >= current[0]:
            self.events[event[1]] = event

    def recent_files(self, now):
        sessions = os.path.join(self.home, 'sessions')
        today = datetime.date.fromtimestamp(now)
        paths = []
        for days in range(self.RECENT_DAYS):
            day = today - datetime.timedelta(days=days)
            paths += glob.glob(os.path.join(sessions, f'{day:%Y}', f'{day:%m}', f'{day:%d}', 'rollout-*.jsonl'))
        return paths

    def follow(self, path):
        try:
            with open(path, 'rb') as handle:
                stat = os.fstat(handle.fileno())
                seen = self.files.get(path)
                if seen and seen[0] == stat.st_ino and stat.st_size >= seen[1]:
                    handle.seek(seen[1])
                    data = handle.read(stat.st_size - seen[1])
                    cut = data.rfind(b'\n') + 1
                    for line in data[:cut].split(b'\n'):
                        self.consider(codex_event(line))
                    self.files[path] = (stat.st_ino, seen[1] + cut)
                else:
                    end = complete_end(handle, stat.st_size)
                    for event in last_events(handle, end):
                        self.consider(event)
                    self.files[path] = (stat.st_ino, end)
        except OSError:
            self.files.pop(path, None)

    def cold_scan(self):
        """Newest-first over every rollout log, live then archived, until one has usage."""
        paths = glob.glob(os.path.join(self.home, 'sessions', '**', 'rollout-*.jsonl'), recursive=True)
        paths += glob.glob(os.path.join(self.home, 'archived_sessions', 'rollout-*.jsonl'))
        dated = []
        for path in paths:
            try:
                dated.append((os.stat(path).st_mtime, path))
            except OSError:
                pass
        for _, path in sorted(dated, reverse=True):
            try:
                with open(path, 'rb') as handle:
                    events = last_events(handle, complete_end(handle, os.fstat(handle.fileno()).st_size))
            except OSError:
                continue
            for event in events:
                self.consider(event)
            if events:
                return

    def installed(self):
        return not self.needs_cli or tool('codex') is not None

    def read(self, now):
        result, error = self.live()
        if error:
            return None, error
        fields = codex_live(result)
        return fields, None if fields else 'codex app-server gave no rate limits'

    def collect(self, now, force=False):
        installed = self.installed()
        live = self.poller.update(now, force, self.read if installed else None)
        recent = self.recent_files(now)
        for path in recent:
            self.follow(path)
        for path in set(self.files) - set(recent):
            del self.files[path]
        if not self.events and not live and not self.cold_done:
            self.cold_done = True
            self.cold_scan()
        events = list(self.events.values())
        if live:
            windows = [{key: w[key] for key in ('label', 'used', 'resets_at')} for w in live['windows']]
            events.append((codex_read_at(live), 'codex' if live.get('preferred') else 'other', windows))
        # The newest event of the main bucket (no limit_id, or 'codex'; a tie goes to 'codex'),
        # and another bucket only when there is none.
        preferred = [event for event in events if event[1] in PREFERRED]
        event = max(preferred or events, default=None, key=lambda e: (e[0], e[1] == 'codex'))
        if event is None:
            return no_data('codex', self.poller.error) if installed else None
        return provider('codex', event[0], event[2], self.poller.error)


# Antigravity ---------------------------------------------------------------

def agy_rows(windows):
    """Known Gemini windows in display order."""
    return [{'label': label, 'used': windows[label]['used'], 'resets_at': windows[label]['resets_at']}
            for label in agy_statusline.LABELS if label in windows]


def agy_windows(text):
    """Windows from `agy -p /usage` lines: group, window, percent REMAINING, reset time."""
    windows = {}
    for line in text.splitlines():
        fields = [field.strip() for field in line.split('\t')]
        if len(fields) != 4 or fields[0] != 'Gemini Models' or not fields[2].endswith('%'):
            continue
        _, label, remaining, reset = fields
        try:
            used = 100.0 - float(remaining[:-1])
        except ValueError:
            continue
        if not 0 <= used <= 100:
            continue
        if 'Five Hour' in label:
            short = '5h'
        elif 'Weekly' in label:
            short = '7d'
        else:
            continue
        windows[short] = {'used': used, 'resets_at': agy_statusline.absolute_reset(reset)}
    return agy_rows(windows)


def agy_statusline_provider(record):
    """The Gemini provider from <state>/agy-statusline.json (saved by agy_statusline.py), or None."""
    if not isinstance(record, dict) or not finite(record.get('captured_at')) or record['captured_at'] < 0:
        return None
    rows = agy_rows(agy_statusline.buckets(record, record['captured_at']))
    return provider('agy', record['captured_at'], rows) if rows else None


def agy_conflict(hook, live, now):
    """A redraw cannot confirm a same-window drop. One timestamp covers both windows."""
    confirmed = {w['label']: w for w in live['windows']}
    for window in hook['windows']:
        prior = confirmed.get(window['label'])
        reset = window['resets_at']
        if not prior or reset is None or prior['resets_at'] is None:
            continue
        if reset <= now and reset < prior['resets_at']:
            return True
        if (prior['resets_at'] > now and abs(reset - prior['resets_at']) <= agy_statusline.RESET_TOLERANCE
                and round(prior['used'] - window['used'], 10) > 1):
            return True
    return False


class Antigravity:
    """Combine the last successful Gemini poll and later, non-conflicting session changes.

    Status line: agy-statusline.json, saved by agy_statusline.py. Live: `agy -p /usage`.
    Session changes never postpone a poll: headless agy runs draw no status line.
    """

    def __init__(self, every=POLL_INTERVAL, command=None, timeout=60, state=None, clock=None):
        self.timeout, self.state = timeout, state
        self.command = list(command) if command else None
        self.poller = LivePoller('agy', state, every, clock)
        self.live = self.hook = None  # the last live reading seen, and a status line reading accepted after it

    def command_line(self):
        """The /usage command, or None when agy is not installed."""
        if self.command:
            return self.command
        path = tool('agy')
        return [path, '-p', '/usage'] if path else None

    def run(self, command, now):
        env = child_env(state=self.state)
        env['AGY_CLI_DISABLE_AUTO_UPDATE'] = 'true'
        env['AI_USAGES_AGY_PROBE'] = '1'
        return run_usage('agy', command, agy_windows, self.timeout, self.state, env)

    def from_statusline(self, now):
        if not self.state:
            return None
        hook = agy_statusline_provider(read_json(os.path.join(self.state, 'agy-statusline.json')))
        return hook if hook and hook['captured_at'] <= now else None

    def merge(self, live, now):
        """A live success wins through completion, including ties with a hook write."""
        if self.hook and self.hook['captured_at'] > now:
            self.hook = None
        if live != self.live:
            self.live = live
            if live and self.hook and (self.hook['captured_at'] <= live['captured_at']
                                       or agy_conflict(self.hook, live, now)):
                self.hook = None
        hook, current = self.from_statusline(now), self.hook or live
        if hook and not (current and hook['captured_at'] <= current['captured_at']) \
                and not (live and agy_conflict(hook, live, now)):
            self.hook = hook
        if self.hook or not live:
            return self.hook
        rows = [{key: w[key] for key in ('label', 'used', 'resets_at')} for w in live['windows']]
        return provider('agy', live['captured_at'], rows)

    def collect(self, now, force=False):
        command = self.command_line()

        def read(at):
            windows, error = self.run(command, at)
            return windows and {'windows': windows}, error

        live = self.poller.update(now, force, read if command else None)
        now = self.poller.time(now)
        polled = command and self.poller.every
        current = self.merge(live, now) if polled else self.from_statusline(now)
        if not current:
            return no_data('agy', self.poller.error) if command else None
        return dict(current, note=self.poller.error)


class Collector:
    def __init__(self, state, codex_home=None, poll_interval=POLL_INTERVAL):
        self.claude = Claude(state, poll_interval, clock=time.time)
        self.codex = Codex(codex_home, poll_interval, state=state, clock=time.time)
        self.agy = Antigravity(poll_interval, state=state, clock=time.time)

    def collect(self, now=None, force=False):
        """Every provider in display order, without the tools that are not installed and have no data."""
        now = time.time() if now is None else now
        providers = [each.collect(now, force) for each in (self.claude, self.codex, self.agy)]
        return [provider for provider in providers if provider is not None]
