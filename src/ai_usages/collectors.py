"""Read each tool's plan usage into one shape.

A provider is a dict:
    {'id', 'name', 'captured_at': epoch|None, 'windows': [window], 'note': str|None}
and a window is
    {'label', 'used': percent|None, 'resets_at': epoch|None}.
Claude windows also carry their own `captured_at`.
`used` is the percent of the window already consumed, for every tool. A missing
value stays None, never 0. Nothing besides these numbers is kept: prompts,
history, paths and credentials are never read into the result.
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

from . import __version__, agy_statusline
from .claude_tee import SAME_WINDOW, WINDOWS, known as finite, merge_window, reading
from .notify import usage_text
from .state import child_env, read_json, write_json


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


# Claude Code ---------------------------------------------------------------

CLAUDE_WINDOWS = (('five_hour', '5h'), ('seven_day', '7d'))
RESET_PRECISION = 60  # /usage prints minutes at best


def claude(state, record=None):
    """Usage saved by claude_tee.py from Claude Code's statusLine input."""
    if record is None:
        record = read_json(os.path.join(state, 'claude.json'))
    provider = {'id': 'claude', 'name': 'CC', 'captured_at': None, 'windows': [], 'note': None}
    if not isinstance(record, dict):
        provider['note'] = 'no data yet: run a Claude Code turn'
        return provider
    provider['captured_at'] = record.get('captured_at') if known(record.get('captured_at')) else None
    for key, label in CLAUDE_WINDOWS:
        limit = record.get(key) if isinstance(record.get(key), dict) else {}
        provider['windows'].append({
            'label': label,
            'used': limit.get('used_percentage') if known(limit.get('used_percentage')) else None,
            'resets_at': limit.get('resets_at') if known(limit.get('resets_at')) else None,
        })
    return provider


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


LIVE_FIELDS = ('used', 'resets_at', 'reset_hour', 'captured_at', 'dropped_from')


class Claude:
    """Claude Code usage merged by window from two sources.

    Status line: claude.json, saved by claude_tee.py whenever a session redraws it.
    Live: `claude -p /usage --no-session-persistence` (no model turn, no transcript),
    at most every `live_every` seconds (always on a forced refresh); 0 turns it off.
    The last read is kept in claude-live.json, so that a drop survives a restart.
    Claude runs with TZ=UTC so its reset times can be read without a time zone
    database, and without this process's BUN_OPTIONS, whose relative --preload
    only resolves from the directory the parent session started in.
    """

    def __init__(self, state, live_every=180, command=None, timeout=60):
        self.state, self.live_every, self.timeout = state, live_every, timeout
        self.command = list(command) if command else None
        self.live_checked_at = None
        self.live_windows = {}
        self.live_path = os.path.join(state, 'claude-live.json')
        self.live_error = None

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
        try:
            # errors='replace': undecodable output becomes a "gave no usage" note, not an exception.
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    errors='replace', timeout=self.timeout, env=env, cwd=self.state)
        except (OSError, subprocess.TimeoutExpired) as error:
            return None, f'claude /usage failed: {type(error).__name__}'
        windows = claude_usage_windows(result.stdout, now)
        if result.returncode != 0 or not windows:
            return None, f'claude /usage gave no usage (exit {result.returncode})'
        return windows, None

    def saved_live(self, now):
        """The live windows in memory or claude-live.json, whichever is newer for each window."""
        windows, record = dict(self.live_windows), read_json(self.live_path)
        for _, label in CLAUDE_WINDOWS:
            window = record.get(label) if isinstance(record, dict) else None
            if not isinstance(window, dict) or not finite(window.get('used')) or not finite(window.get('captured_at')):
                continue
            window = dict({'resets_at': None}, **{key: window[key] for key in LIVE_FIELDS if finite(window.get(key))})
            if window['captured_at'] <= now and (label not in windows
                                                 or window['captured_at'] > windows[label]['captured_at']):
                windows[label] = window
        return windows

    def keep_live(self, windows, record, now):
        """Remember a successful poll, together with the high that a drop came from."""
        self.live_windows = self.saved_live(time.time())  # `ai-usages status` may have polled meanwhile
        for key, label in CLAUDE_WINDOWS:
            window = next((w for w in windows if w['label'] == label and known(w['used'])), None)
            if window is None or (self.live_windows.get(label) or {}).get('captured_at', now) > now:
                continue
            live = {name: window[name] for name in LIVE_FIELDS if known(window.get(name))}
            live.update(resets_at=window['resets_at'], captured_at=now)
            high = dropped_from(live, (self.live_windows.get(label), reading(record, key)), WINDOWS[key])
            if high is not None:
                live['dropped_from'] = high
            self.live_windows[label] = live
        try:
            write_json(self.live_path, self.live_windows)
        except OSError:
            pass  # memory still has it until a restart

    def collect(self, now, force=False):
        """Return the merged Claude readings and their individual capture times.

        None when Claude Code is not installed and nothing has been saved: the tool is not used.
        """
        command = self.command_line()
        if command is not None and self.live_every:
            self.live_windows = self.saved_live(now)
        if command is None:
            self.live_error = None  # no CLI to poll; the status line's saved values still show
        elif self.live_every and (force or self.live_checked_at is None
                                  or now - self.live_checked_at >= self.live_every):
            self.live_checked_at = now
            windows, self.live_error = self.run(command, now)
            if windows:
                self.keep_live(windows, read_json(os.path.join(self.state, 'claude.json')), now)
        record = read_json(os.path.join(self.state, 'claude.json'))
        kept = {label: merge_claude_usage(reading(record, key), self.live_windows.get(label), now, self.live_every,
                                          WINDOWS[key])
                for key, label in CLAUDE_WINDOWS}
        if not any(kept.values()):
            if command is None and not isinstance(record, dict):
                return None
            saved = claude(self.state, record)
            return dict(saved, note=self.live_error) if self.live_error else saved
        stamps = [r['captured_at'] for r in kept.values() if r and r['captured_at'] is not None]
        return {'id': 'claude', 'name': 'CC', 'captured_at': max(stamps, default=None),
                'windows': [{'label': label, 'used': r['used'] if r else None,
                             'resets_at': r['resets_at'] if r else None,
                             'captured_at': r['captured_at'] if r else None} for label, r in kept.items()],
                'note': self.live_error}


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


def codex_live_events(result, now):
    """Events from an `account/rateLimits/read` result: [(now, limit_id, windows)]."""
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
            events.append((now, limit_id, windows))
    return events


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

    Live: `account/rateLimits/read` through `codex app-server`, at most every
    `live_every` seconds (always on a forced refresh); 0 turns it off. Logs: the
    rollout JSONL files, a backwards scan once per file, then only appended lines.
    The default live reader needs the codex CLI: without it only the logs are read,
    and the provider is omitted while they hold no usage.
    """

    RECENT_DAYS = 8

    def __init__(self, home=None, live_every=180, live=None, state=None):
        self.home = os.path.join(os.getcwd(), home or os.environ.get('CODEX_HOME')
                                 or os.path.expanduser('~/.codex'))
        self.live_every = live_every
        self.needs_cli = live is None
        self.live = live or (lambda: codex_rate_limits(cwd=state, home=self.home))
        self.live_checked_at = None
        self.live_error = None
        self.files = {}   # path -> (inode, offset of the first unread complete line)
        self.events = {}  # limit_id -> newest (timestamp, limit_id, windows)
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

    def read_live(self, now, force, installed):
        if not installed:
            self.live_error = None
            return
        if not self.live_every:
            return
        if not (force or self.live_checked_at is None or now - self.live_checked_at >= self.live_every):
            return
        self.live_checked_at = now
        result, self.live_error = self.live()
        for event in codex_live_events(result, now) if result is not None else []:
            self.consider(event)

    def collect(self, now, force=False):
        installed = self.installed()
        self.read_live(now, force, installed)
        recent = self.recent_files(now)
        for path in recent:
            self.follow(path)
        for path in set(self.files) - set(recent):
            del self.files[path]
        if not self.events and not self.cold_done:
            self.cold_done = True
            self.cold_scan()
        provider = {'id': 'codex', 'name': 'CX', 'captured_at': None, 'windows': [], 'note': None}
        # The newest event of the main bucket (no limit_id, or 'codex'; a tie goes to 'codex'),
        # and another bucket only when there is none.
        preferred = [self.events[key] for key in PREFERRED if key in self.events]
        event = max(preferred or self.events.values(), default=None, key=lambda e: (e[0], e[1] == 'codex'))
        if event is None:
            if not installed:
                return None
            provider['note'] = self.live_error or 'no data yet: run a Codex turn'
            return provider
        provider['captured_at'], _, provider['windows'] = event
        provider['note'] = self.live_error
        return provider


# Antigravity ---------------------------------------------------------------

AGY_IDLE_CAP = 30 * 60


def agy_unknown(note='no data yet'):
    return {'id': 'agy', 'name': 'AGY', 'captured_at': None, 'windows': [], 'note': note}


def agy_provider(windows, captured):
    """Reconstruct display data from known Gemini windows only."""
    rows = [{'label': label, 'used': windows[label]['used'], 'resets_at': windows[label]['resets_at']}
            for label in agy_statusline.LABELS if label in windows]
    if rows:
        return {'id': 'agy', 'name': 'AGY', 'captured_at': captured, 'windows': rows, 'note': None}
    return None


def agy_windows(text):
    """Providers from `agy -p /usage` lines: group, window, percent REMAINING, reset time."""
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
    return [agy_provider(windows, None)] if windows else []


def agy_statusline_provider(record):
    """The Gemini provider from <state>/agy-statusline.json (saved by agy_statusline.py), or None."""
    if not isinstance(record, dict) or not finite(record.get('captured_at')) or record['captured_at'] < 0:
        return None
    captured = record['captured_at']
    return agy_provider(agy_statusline.buckets(record, captured), captured)


def agy_live_provider(record, now):
    """Only a complete, validated live record may displace an in-memory success."""
    if not isinstance(record, dict) or not finite(record.get('captured_at')) or not 0 <= record['captured_at'] <= now:
        return None
    for label, window in record.items():
        if label == 'captured_at':
            continue
        if label not in agy_statusline.LABELS or not isinstance(window, dict) or set(window) != {'used', 'resets_at'}:
            return None
        if not finite(window['used']) or not 0 <= window['used'] <= 100:
            return None
        reset = window['resets_at']
        if reset is not None and (not finite(reset) or reset <= 0):
            return None
    return agy_provider(record, record['captured_at'])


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
    """Combine the last successful Gemini poll and later, non-conflicting session changes."""

    def __init__(self, every=180, command=None, timeout=60, state=None, clock=None):
        self.every, self.timeout, self.state = every, timeout, state
        self.command = list(command) if command else None
        self.clock = clock
        self.live_path = os.path.join(state, 'agy-live.json') if state else None
        self.live = self.hook = None
        self.checked_at = None
        self.started_at = None
        self.idle_delay = 0
        self.error = None

    def command_line(self):
        """The /usage command, or None when agy is not installed."""
        if self.command:
            return self.command
        path = tool('agy')
        return [path, '-p', '/usage'] if path else None

    def run(self, command):
        env = child_env(state=self.state)
        env['AGY_CLI_DISABLE_AUTO_UPDATE'] = 'true'
        env['AI_USAGES_AGY_PROBE'] = '1'
        try:
            # The state directory as cwd keeps agy out of the caller's project; errors='replace'
            # turns undecodable output into a "gave no usage" note instead of an exception.
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    errors='replace', timeout=self.timeout, env=env, cwd=self.state)
        except (OSError, subprocess.TimeoutExpired) as error:
            return None, f'agy failed: {type(error).__name__}'
        providers = agy_windows(result.stdout)
        if result.returncode != 0 or not providers:
            return None, f'agy /usage gave no usage (exit {result.returncode})'
        return providers, None

    def from_statusline(self, now):
        if not self.state:
            return None
        provider = agy_statusline_provider(read_json(os.path.join(self.state, 'agy-statusline.json')))
        if provider and provider['captured_at'] > now:
            return None
        return provider

    def saved_live(self, now):
        return agy_live_provider(read_json(self.live_path), now) if self.live_path else None

    def publish(self, provider, clock):
        """Compare under the lock, never holding it while agy runs."""
        if not self.live_path:
            return provider
        try:
            with open(os.path.join(self.state, 'agy.lock'), 'a') as lock:
                if not agy_statusline.try_lock(lock):
                    return provider
                saved = self.saved_live(clock())
                if saved and saved['captured_at'] >= provider['captured_at']:
                    return saved
                record = {'captured_at': provider['captured_at']}
                for window in provider['windows']:
                    if window['label'] in agy_statusline.LABELS:
                        record[window['label']] = {k: window[k] for k in ('used', 'resets_at')}
                write_json(self.live_path, record)
        except OSError:
            pass  # the session still has the live result
        return provider

    def update(self, now, live):
        """A live success wins through completion, including ties with a hook write."""
        if live and (not self.live or live['captured_at'] > self.live['captured_at']):
            self.live = live
            if self.checked_at is None or live['captured_at'] > self.checked_at:
                # A poll by another process moves the wait just like Refresh.
                self.checked_at, self.error = live['captured_at'], None
                self.idle_delay = max(self.every, self.idle_delay)
            if self.hook and (self.hook['captured_at'] <= live['captured_at'] or agy_conflict(self.hook, live, now)):
                self.hook = None

        hook = self.from_statusline(now)
        current = self.hook or self.live
        if not hook or (current and hook['captured_at'] <= current['captured_at']):
            return
        if self.live and agy_conflict(hook, self.live, now):
            return
        self.hook = hook
        if self.checked_at is None or hook['captured_at'] > self.checked_at:
            self.error = None
        if now - hook['captured_at'] <= self.every:
            self.idle_delay = 0

    def discard_future(self, now):
        """A wall-clock rollback must not freeze the schedule or the selected reading."""
        if self.started_at is None or self.started_at > now:
            self.started_at = now
        if self.checked_at is not None and self.checked_at > now:
            self.checked_at = self.error = None
            self.idle_delay = 0
        if self.live and self.live['captured_at'] > now:
            self.live = None
        if self.hook and self.hook['captured_at'] > now:
            self.hook = None

    def due(self, now):
        """Even continuously changing sessions get one validation per idle cap."""
        anchor = self.checked_at if self.checked_at is not None else self.started_at
        if now - anchor >= max(self.every, AGY_IDLE_CAP):
            return True
        if self.hook and now - self.hook['captured_at'] <= self.every:
            return False
        return self.checked_at is None or now - self.checked_at >= max(self.every, self.idle_delay)

    def collect(self, now, force=False):
        """`now` is the tick start; the daemon clock also accounts for time spent in CLIs."""
        clock = self.clock or (lambda: now)
        at = clock()
        command = self.command_line()
        if not self.every or command is None:
            hook = self.from_statusline(at)
            if hook:
                return [hook]
            return [] if command is None else [agy_unknown()]

        self.discard_future(at)
        self.update(at, self.saved_live(at))
        if force or self.due(at):
            # Startup and manual Refresh move the next wait without escalating it.
            delay = self.idle_delay if force else min(2 * self.idle_delay, AGY_IDLE_CAP)
            self.idle_delay = max(self.every, delay)
            providers, error = self.run(command)
            self.checked_at = clock()
            if self.checked_at < at:
                self.discard_future(self.checked_at)
            self.error = error
            if providers:
                saved = self.publish(dict(providers[0], captured_at=self.checked_at), clock)
            else:
                saved = self.saved_live(clock())
            self.update(clock(), saved)

        current = self.hook or self.live
        if not current:
            return [agy_unknown(self.error or 'no data yet')]
        return [dict(current, note=self.error)]


class Collector:
    def __init__(self, state, codex_home=None, agy=None):
        self.state = state
        self.claude = Claude(state)
        self.codex = Codex(codex_home, state=state)
        self.agy = agy or Antigravity(state=state, clock=time.time)

    def collect(self, now=None, force=False):
        """Every provider in display order, without the tools that are not installed and have no data."""
        now = time.time() if now is None else now
        providers = [self.claude.collect(now, force), self.codex.collect(now, force),
                     *self.agy.collect(now, force)]
        return [provider for provider in providers if provider is not None]
