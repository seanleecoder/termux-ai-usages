"""ai-usages: live Claude Code, Codex, Antigravity and Grok Build usage in an Android notification.

    ai-usages status                 print the current usage once
    ai-usages run                    keep the notification updated (foreground)
    ai-usages start | stop           run it in the background | stop it
    ai-usages install-claude-hook    save Claude usage from its statusLine (reversible)
    ai-usages uninstall-claude-hook  restore the original statusLine
    ai-usages install-statuslines    Claude: bundled status line; agy: same format; Codex: same item order
    ai-usages uninstall-statuslines  restore all three
"""
import argparse
import copy
import errno
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
from contextlib import contextmanager, suppress

from . import __version__, notify
from .collectors import CODEX_EXIT_TIMEOUT, Collector
from .state import child_env, read_json, state_dir, write_json

HERE = os.path.dirname(os.path.abspath(__file__))
TEE = os.path.join(HERE, 'claude_tee.py')
AGY_STATUSLINE = os.path.join(HERE, 'agy_statusline.py')
CLAUDE_STATUSLINE = os.path.join(HERE, 'claude_statusline.py')
ENTRY = os.path.join(os.path.dirname(os.path.dirname(HERE)), 'ai-usages')


def cmd_status(args):
    providers = Collector(state_dir()).collect(force=True)
    title, content = notify.render(providers)
    print(title)
    print(content)
    return 0


def tick(collector, state, last, force, refresh_command, interval=None):
    """One update: collect, save the snapshot, post if the text changed. Returns what is shown."""
    providers = collector.collect(time.time(), force=force)
    # Stamp completion: the next wait starts now, so the plugin's staleness budget covers one poll.
    # interval lets the menu bar plugin tell a long --interval from a wedged daemon.
    now = time.time()
    write_json(os.path.join(state, 'snapshot.json'),
               {'generated_at': now, 'interval': DEFAULT_INTERVAL if interval is None else interval,
                'providers': providers})
    shown = notify.render(providers, now)
    if shown != last and notify.post(*shown, refresh_command=refresh_command):
        return shown
    return last  # unchanged, or the post failed: the next tick retries


@contextmanager
def publish_pid(state):
    """Publish a PID file whose inode is locked until the daemon finishes cleanup."""
    path = os.path.join(state, 'run.pid')
    with tempfile.NamedTemporaryFile(mode='w', dir=state, prefix='.tmp-pid-', delete=False) as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            handle.write(f'{os.getpid()}\n')
            handle.flush()
            os.replace(handle.name, path)
            yield
        finally:
            with suppress(OSError):
                os.unlink(handle.name)
            with suppress(OSError):
                os.unlink(path)


def clock():
    """Seconds that keep counting while the device sleeps and never jump back.

    CLOCK_BOOTTIME (Linux, Android) and CLOCK_MONOTONIC on Darwin do both. Elsewhere
    the wall clock is the fallback: time.monotonic() stops during suspend on both
    Linux and Darwin, which would delay the update after a wake.
    """
    candidates = ('CLOCK_BOOTTIME', 'CLOCK_MONOTONIC') if sys.platform == 'darwin' else ('CLOCK_BOOTTIME',)
    for name in candidates:
        clock_id = getattr(time, name, None)
        if clock_id is None:
            continue
        try:
            return time.clock_gettime(clock_id)
        except OSError:
            pass
    return time.time()


DEFAULT_INTERVAL = 30
DEFAULT_POLL_INTERVAL = 180
NO_NOTIFICATION = 'termux-notification not found: pkg install termux-api (and the Termux:API app)'
MACOS_NO_NOTIFICATION = 'termux-notification not found: on macOS, set AI_USAGES_NOTIFY=menubar'


def no_notification_message():
    return MACOS_NO_NOTIFICATION if sys.platform == 'darwin' else NO_NOTIFICATION


RUN_LOCK_FD = '_AI_USAGES_RUN_LOCK_FD'
LOG_LIMIT = 1024 * 1024


def open_run_lock(path, inherited):
    if inherited is None:
        return open(path, 'a')
    fd = int(inherited)
    if fd < 3 or not os.path.samestat(os.fstat(fd), os.stat(path)):
        raise ValueError('inherited descriptor does not refer to run.lock')
    os.set_inheritable(fd, False)
    return os.fdopen(fd, 'a')


def cmd_run(args):
    inherited = os.environ.pop(RUN_LOCK_FD, None)
    launchd = getattr(args, 'launchd', False)
    state = state_dir()
    try:
        lock = open_run_lock(os.path.join(state, 'run.lock'), inherited)
    except (OSError, ValueError, OverflowError) as error:
        print(f'cannot open run.lock: {error}', file=sys.stderr)
        return 1
    with lock:
        outcome = acquire_run_lock(state, lock)
        if outcome != 'acquired':
            if launchd:
                # SuccessfulExit=false retries an unfinished handoff, but leaves a confirmed owner alone.
                if outcome == 'running':
                    print('ai-usages is already running', file=sys.stderr)
                    return 0
                print('ai-usages is busy starting or stopping', file=sys.stderr)
                return 1
            print('ai-usages is already running or busy starting or stopping', file=sys.stderr)
            return 1
        # Under launchd a configuration error exits 0: SuccessfulExit=false would retry it every 30 s forever.
        try:
            ready = notify.available()
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 0 if launchd else 1
        if not ready:
            print(no_notification_message(), file=sys.stderr)
            return 0 if launchd else 1
        if launchd:
            rotate_daemon_log(state)  # launchd appends to run.log forever: cap it before starting
        return run_locked(args, state, daemon=inherited is not None or launchd)


def rotate_daemon_log(state):
    """Move the active daemon log aside and rebind its redirected streams."""
    path = os.path.join(state, 'run.log')
    archive = path + '.1'
    try:
        stderr_fd = sys.stderr.fileno()
        old = os.fstat(stderr_fd)
        if old.st_size <= LOG_LIMIT or not os.path.samestat(old, os.stat(path)):
            return
        sys.stderr.flush()
        stdout_fd = None
        with suppress(OSError, ValueError):
            fd = sys.stdout.fileno()
            if os.path.samestat(old, os.fstat(fd)):
                sys.stdout.flush()
                stdout_fd = fd

        with tempfile.NamedTemporaryFile(mode='a', dir=state, prefix='.tmp-log-', delete=False) as log:
            try:
                os.fchmod(log.fileno(), old.st_mode & 0o777)
                os.replace(path, archive)
                try:
                    os.replace(log.name, path)
                except OSError:
                    with suppress(OSError):
                        os.replace(archive, path)
                    raise
                os.dup2(log.fileno(), stderr_fd)
                if stdout_fd is not None:
                    os.dup2(log.fileno(), stdout_fd)
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(log.name)
    except (OSError, ValueError):
        pass  # a failed rotation must not interrupt the notifier


def run_locked(args, state, *, daemon=False):
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    refresh = os.path.join(state, 'refresh')
    refresh_command = f"{shutil.which('touch') or 'touch'} {shlex.quote(refresh)}"
    interval = DEFAULT_INTERVAL if args.interval is None else args.interval
    poll_interval = DEFAULT_POLL_INTERVAL if args.poll_interval is None else args.poll_interval
    collector = Collector(state)
    collector.agy.every = collector.codex.live_every = collector.claude.live_every = poll_interval
    collector.grok.every = poll_interval
    last, force, last_error = None, True, None
    # No wake lock: the loop pauses while the device sleeps, and the boot-clock
    # deadline below (it counts sleep) makes it update as soon as the device wakes.
    with publish_pid(state):
        try:
            while True:
                try:
                    last = tick(collector, state, last, force, refresh_command, interval)
                    last_error = None
                except Exception:
                    error = traceback.format_exc()
                    if error != last_error:  # the same failure every tick would fill run.log: print it once
                        if daemon:
                            rotate_daemon_log(state)
                        print(error, end='', file=sys.stderr, flush=True)
                    last_error = error
                force = False
                deadline = clock() + interval
                while clock() < deadline:
                    if os.path.exists(refresh):
                        with suppress(FileNotFoundError):
                            os.unlink(refresh)
                        force = True
                        break
                    time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            stopping = True
            notify.remove()
    return 0


def lock_held(state):
    """True while a `run` loop holds run.lock (the pid file alone can be stale)."""
    try:
        handle = open(os.path.join(state, 'run.lock'))
    except FileNotFoundError:
        return False
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def running_owner(state):
    """Return the PID and file identity of the published, locked daemon record."""
    if not lock_held(state):
        return None
    path = os.path.join(state, 'run.pid')
    try:
        with open(path, encoding='ascii') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pid = int(handle.read())
                info = os.fstat(handle.fileno())
                if 0 < pid <= 2**31 - 1 and os.path.samestat(info, os.stat(path)):
                    return pid, info.st_dev, info.st_ino
    except (OSError, ValueError):
        pass
    return None


def running_pid(state):
    owner = running_owner(state)
    return owner[0] if owner else None


STOP_TIMEOUT = notify.CLEANUP_TIMEOUT + CODEX_EXIT_TIMEOUT + 2
LOCK_RETRY = 0.1


def acquire_run_lock(state, handle):
    """Return 'acquired', 'running' for a published owner, or 'busy' on timeout."""
    # A lock_held probe from start or stop holds the lifetime lock shared for an instant.
    deadline = time.monotonic() + 1
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return 'acquired'
        except BlockingIOError:
            if running_pid(state) is not None:
                return 'running'
            if time.monotonic() >= deadline:
                return 'busy'
        time.sleep(LOCK_RETRY)


def pidfd_signaler():
    """Return a PID descriptor opener and SIGTERM sender, if the platform exposes them."""
    if hasattr(os, 'pidfd_open') and hasattr(signal, 'pidfd_send_signal'):
        return os.pidfd_open, lambda fd: signal.pidfd_send_signal(fd, signal.SIGTERM)
    if sys.platform != 'android':
        return None
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        open_pid = libc.pidfd_open
        send_signal = libc.pidfd_send_signal
    except (ImportError, OSError, AttributeError):
        return None
    open_pid.argtypes = (ctypes.c_int, ctypes.c_uint)
    open_pid.restype = ctypes.c_int
    send_signal.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint)
    send_signal.restype = ctypes.c_int

    def checked(function, *args):
        result = function(*args)
        if result < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        return result

    return (lambda pid: checked(open_pid, pid, 0),
            lambda fd: checked(send_signal, fd, signal.SIGTERM, None, 0))


def stop_owner(state, owner, signaler):
    """Signal a publication only while it still identifies the locked daemon."""
    pid = owner[0]
    fd = None
    try:
        if signaler is not None:
            open_pid, send_signal = signaler
            try:
                fd = open_pid(pid)
            except OSError as error:
                if error.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EINVAL):
                    raise
        if running_owner(state) != owner:
            return False
        if fd is not None:
            send_signal(fd)
        else:
            os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False
    finally:
        if fd is not None:
            os.close(fd)


def ignored_options(args):
    return [option for option, value in (('--interval', args.interval), ('--poll-interval', args.poll_interval))
            if value is not None]


def cmd_start(args):
    state = state_dir()
    # The child inherits this locked file description before the parent closes it.
    with open(os.path.join(state, 'run.lock'), 'a') as lock:
        deadline = time.monotonic() + 1
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if running_pid(state) is not None:
                    print('already running')
                    ignored = ignored_options(args)
                    if ignored:
                        print(f'{" and ".join(ignored)} ignored: run ai-usages stop, then start, to apply',
                              file=sys.stderr)
                    return 0
                if time.monotonic() >= deadline:
                    print('ai-usages is busy starting or stopping', file=sys.stderr)
                    return 1
            time.sleep(LOCK_RETRY)
        try:
            ready = notify.available()
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 1
        if not ready:
            print(no_notification_message(), file=sys.stderr)
            return 1
        path = os.path.join(state, 'run.log')
        with suppress(FileNotFoundError):
            if os.path.getsize(path) > LOG_LIMIT:
                os.replace(path, path + '.1')  # keep one previous log
        interval = DEFAULT_INTERVAL if args.interval is None else args.interval
        poll_interval = DEFAULT_POLL_INTERVAL if args.poll_interval is None else args.poll_interval
        command = [sys.executable, '-I', '-B', ENTRY, 'run',
                   '--interval', str(interval), '--poll-interval', str(poll_interval)]
        fd = lock.fileno()
        env = child_env(state=state)
        env[RUN_LOCK_FD] = str(fd)
        try:
            with open(path, 'a') as log:
                # The state directory as cwd: the daemon never holds the caller's directory open.
                subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 start_new_session=True, cwd=state, env=env, pass_fds=(fd,))
        except OSError as error:
            print(f'cannot start ai-usages: {error}', file=sys.stderr)
            return 1
    print(f'started; log: {path}')
    return 0


def cmd_stop(args):
    state = state_dir()
    if not lock_held(state):
        print('not running')
        return 0
    deadline = time.monotonic() + STOP_TIMEOUT
    signaled = None
    signaler = pidfd_signaler()
    while lock_held(state):
        owner = running_owner(state)
        if owner is not None:
            if signaled is not None and owner != signaled:
                break  # a replacement already holds the lifetime lock
            if signaled is None and stop_owner(state, owner, signaler):
                signaled = owner
                deadline = time.monotonic() + STOP_TIMEOUT  # give cleanup its full budget after publication
        if time.monotonic() >= deadline:
            if signaled is None:
                print('ai-usages did not publish a locked PID file', file=sys.stderr)
            else:
                print(f'pid {signaled[0]} did not stop within {STOP_TIMEOUT} s', file=sys.stderr)
            return 1
        time.sleep(LOCK_RETRY)
    print('stopped')
    return 0


# Claude statusLine hook ------------------------------------------------------

def claude_settings():
    base = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')
    return os.path.join(base, 'settings.json')


# Run in-process only what already runs isolated (`python3 -I`, optionally -B) from a plain path;
# anything else keeps its own interpreter, flags, sys.path and site-packages via --command.
SCRIPT = re.compile(r'^python3((?: -[IB]+)+) ([\w./+-]+\.py)$')


def wrapped_command(original):
    """The statusLine command that runs the tee in front of `original` (a statusLine dict or None)."""
    command = original.get('command') if isinstance(original, dict) else None
    tee = f'python3 -I {shlex.quote(TEE)}'
    if not isinstance(command, str) or not command.strip():
        return f'{tee} --none'
    match = SCRIPT.match(command.strip())
    if match and 'I' in match.group(1):
        flags = '-IB' if 'B' in match.group(1) else '-I'
        return f'python3 {flags} {shlex.quote(TEE)} --script {match.group(2)}'
    return f'{tee} --command {shlex.quote(command)}'


def write_settings(path, settings):
    """Write through a symlinked settings file, keeping the link and the target's mode."""
    target = os.path.realpath(path)
    mode = os.stat(target).st_mode & 0o777 if os.path.exists(target) else 0o600
    write_json(target, settings, mode=mode)


def arguments(command):
    """The shell words of `command`, or none when it cannot be split."""
    try:
        return shlex.split(command)
    except ValueError:
        return []


BACKUP_SUFFIX = '.bak-ai-usages'
REPOINT_BACKUP_SUFFIX = BACKUP_SUFFIX + '.repoint'


def backup_settings(path, suffix=BACKUP_SUFFIX):
    """Replace the backup only after the new copy is complete."""
    backup = path + suffix
    fd, tmp = tempfile.mkstemp(prefix='.tmp-backup-', dir=os.path.dirname(path) or '.')
    os.close(fd)
    try:
        shutil.copy2(path, tmp)
        os.replace(tmp, backup)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp)
    return backup


def read_restore_records(path):
    try:
        with open(path, encoding='utf-8') as handle:
            record = json.load(handle)
    except FileNotFoundError:
        if os.path.lexists(path):
            raise
        return {}
    except ValueError:
        raise ValueError(f'cannot read {path} as a JSON object') from None
    if not isinstance(record, dict):
        raise ValueError(f'cannot read {path} as a JSON object')
    return record


@contextmanager
def settings_lock(state):
    """The hook and status line installers both edit Claude settings."""
    with open(os.path.join(state, 'claude-hook.lock'), 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def claude_records():
    """Serialize settings and ownership updates across Claude profiles."""
    state = state_dir()
    path = os.path.join(state, 'claude-hook.json')
    with settings_lock(state):
        records = read_restore_records(path)
        if 'original_statusLine' in records:
            records = {'legacy': records}
        profiles = records.setdefault('profiles', {})
        if not isinstance(profiles, dict):
            raise ValueError(f'invalid Claude profiles in {path}')
        yield path, records


def write_claude_records(path, records):
    if records['profiles'] or len(records) > 1:
        write_json(path, records)
    else:
        with suppress(FileNotFoundError):
            os.unlink(path)


def status_command(status_line):
    return status_line.get('command') if isinstance(status_line, dict) else None


def legacy_claude_backup(path, original):
    """Return whether the backup confirms ownership, or None if inconclusive."""
    backup = read_json(path + BACKUP_SUFFIX)
    if not isinstance(backup, dict):
        return None
    saved = backup.get('statusLine')
    if saved == original:
        return True
    command = status_command(saved)
    if isinstance(command, str) and 'claude_tee.py' in command:
        return None  # earlier repoints could replace the original backup with a wrapped one
    return False


def claude_profile(records, path, key, command, *, adopt=False):
    """Find this profile's entry, binding a verified legacy record in memory."""
    profiles = records['profiles']
    if key in profiles:
        if adopt:
            raise ValueError(f'{path} already has a Claude hook restore record')
        entry = profiles[key]
        if not isinstance(entry, dict) or 'original_statusLine' not in entry:
            raise ValueError(f'invalid Claude hook restore record for {path}')
        return entry, False

    legacy = records.get('legacy')
    if isinstance(legacy, dict) and 'original_statusLine' in legacy:
        original = legacy['original_statusLine']
        expected = legacy['installed_command'] if 'installed_command' in legacy else wrapped_command(original)
        if isinstance(expected, str) and command == expected:
            proof = legacy_claude_backup(path, original)
            if proof is False:
                raise ValueError(f'{path}{BACKUP_SUFFIX} conflicts with the legacy Claude hook record')
            if proof is None and not adopt:
                raise ValueError('legacy Claude hook owner is unverified. If this is the original profile, '
                                 'run install-claude-hook --adopt-legacy')
            entry = {'original_statusLine': original, 'installed_command': command}
            profiles[key] = entry
            del records['legacy']
            return entry, True
    if adopt:
        raise ValueError(f'no legacy Claude hook record matches the exact command in {path}')
    return None, False


def owned_claude_command(entry, command):
    return entry is not None and isinstance(command, str) and (
        command == entry.get('installed_command') or command == entry.get('pending_command')
    )


def cmd_install_hook(args):
    try:
        with claude_records() as (record_path, records):
            return install_claude_hook(record_path, records, adopt=getattr(args, 'adopt_legacy', False))
    except (OSError, ValueError) as error:
        print(f'Claude hook: {error}', file=sys.stderr)
        return 1


def install_claude_hook(record_path, records, *, adopt):
    path = claude_settings()
    key = os.path.realpath(path)
    fresh = not os.path.lexists(path)
    settings = {} if fresh else read_json(path)
    if not isinstance(settings, dict):
        raise ValueError(f'cannot read {path} as a JSON object')
    current = settings.get('statusLine')
    command = status_command(current)
    entry, bound = claude_profile(records, path, key, command, adopt=adopt)
    profiles = records['profiles']
    if adopt:
        write_claude_records(record_path, records)
        print(f'adopted legacy Claude hook record for {path}')
        return 0

    if owned_claude_command(entry, command):
        original = entry['original_statusLine']
        new_command = wrapped_command(original)
        if command == new_command:
            if bound or 'pending_command' in entry:
                profiles[key] = {'original_statusLine': original, 'installed_command': command}
                write_claude_records(record_path, records)
            print('already installed')
            return 0
        backup = backup_settings(path, REPOINT_BACKUP_SUFFIX)
        # Keep both exact commands until settings and ownership metadata agree.
        # Either write can fail, and the next invocation checks the actual command.
        profiles[key] = {'original_statusLine': original, 'installed_command': command,
                         'pending_command': new_command}
        write_claude_records(record_path, records)
        settings['statusLine'] = dict(current, command=new_command)
        write_settings(path, settings)
        profiles[key] = {'original_statusLine': original, 'installed_command': new_command}
        write_claude_records(record_path, records)
        print(f'updated to this checkout: {new_command}\nbackup: {backup}')
        return 0

    if command == claude_command():
        print('the bundled Claude status line already saves usage; nothing to wrap')
        return 0

    # A moved checkout still owns its old command. Leave it visible to install-statuslines.
    statuslines = read_json(os.path.join(os.path.dirname(record_path), 'statuslines.json'))
    if isinstance(statuslines, dict) and owned_claude_command(claude_entry(claude_entries(statuslines), key), command):
        print('the bundled Claude status line already saves usage; run install-statuslines to update its path')
        return 0

    if isinstance(command, str) and 'claude_tee.py' in command:
        if TEE in arguments(command):
            print('already installed')
            return 0
        raise ValueError('statusLine runs a claude_tee.py command this installer did not write; left unchanged')

    if fresh:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        backup = None
    else:
        backup = backup_settings(path)
    new = dict(current) if isinstance(current, dict) else {'type': 'command'}
    new['command'] = wrapped_command(current)
    profiles[key] = {'original_statusLine': current, 'installed_command': new['command']}
    write_claude_records(record_path, records)
    settings['statusLine'] = new
    try:
        write_settings(path, settings)
    except OSError:
        if entry is None:
            del profiles[key]
        else:
            profiles[key] = entry
        with suppress(OSError):
            write_claude_records(record_path, records)
        raise
    print(f'installed: {new["command"]}' + (f'\nbackup: {backup}' if backup else ''))
    return 0


def cmd_uninstall_hook(args):
    try:
        with claude_records() as (record_path, records):
            path = claude_settings()
            settings = read_json(path)
            if not isinstance(settings, dict):
                raise ValueError('nothing to restore')
            key = os.path.realpath(path)
            command = status_command(settings.get('statusLine'))
            entry, _ = claude_profile(records, path, key, command)
            if entry is None:
                raise ValueError('nothing to restore')
            if not owned_claude_command(entry, command):
                print('statusLine no longer uses the hook; leaving it unchanged')
                return 0
            original = entry['original_statusLine']
            if original is None:
                settings.pop('statusLine', None)
            else:
                settings['statusLine'] = original
            write_settings(path, settings)
            del records['profiles'][key]
            write_claude_records(record_path, records)
    except (OSError, ValueError) as error:
        print(f'Claude hook: {error}', file=sys.stderr)
        return 1
    print('restored original statusLine')
    return 0


# Claude, agy and Codex status lines -------------------------------------------

CODEX_ITEMS = ['project-name', 'five-hour-limit', 'weekly-limit', 'context-used']
CODEX_LINE = re.compile(r'(?m)^status_line[ \t]*=.*$')


def agy_settings():
    return os.path.expanduser('~/.gemini/antigravity-cli/settings.json')


def codex_config():
    base = os.environ.get('CODEX_HOME') or os.path.expanduser('~/.codex')
    return os.path.join(base, 'config.toml')


def agy_command():
    return f'python3 -I {shlex.quote(AGY_STATUSLINE)}'


def claude_command():
    return f'python3 -I {shlex.quote(CLAUDE_STATUSLINE)}'


def claude_entries(record):
    """Claude restore records by settings realpath, so CLAUDE_CONFIG_DIR profiles never collide."""
    entries = record.get('claude')
    return entries if isinstance(entries, dict) else {}


def claude_entry(entries, key):
    entry = entries.get(key)
    if isinstance(entry, dict) and 'original_statusLine' in entry and isinstance(entry.get('installed_command'), str):
        return entry
    return None


def write_statusline_records(path, record):
    if record:
        write_json(path, record)
    else:
        with suppress(FileNotFoundError):
            os.unlink(path)


def install_claude(record_path, record):
    path = claude_settings()
    key = os.path.realpath(path)
    fresh = not os.path.lexists(path)  # a dangling symlink is not fresh: read_json skips it below
    if fresh:
        if not (os.path.isdir(os.path.dirname(path)) or shutil.which('claude')):
            return 'claude: not installed; skipped'
        settings = {}
    else:
        settings = read_json(path)
        if not isinstance(settings, dict):
            return f'claude: cannot read {path}; skipped'
    current = settings.get('statusLine')
    command = status_command(current)
    entries = claude_entries(record)
    saved = claude_entry(entries, key)
    target = claude_command()
    owned = owned_claude_command(saved, command)
    original = saved['original_statusLine'] if owned else current
    final = {'original_statusLine': original, 'installed_command': target}

    def persist(entry):
        updated = dict(record, claude={**entries, key: entry})
        write_statusline_records(record_path, updated)
        return updated

    if command == target:
        if owned and 'pending_command' in saved:
            record.update(persist(final))
        return 'claude: already installed'
    if not owned and isinstance(command, str) and command.strip():
        if 'claude_tee.py' in command:
            return ('claude: statusLine runs the install-claude-hook wrapper; left alone '
                    '(run uninstall-claude-hook first to use the bundled line instead)')
        return f'claude: has its own statusLine command ({command}); left alone'

    try:
        if fresh:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        else:
            backup_settings(path, REPOINT_BACKUP_SUFFIX if owned else BACKUP_SUFFIX)
    except OSError as error:
        return f'claude: {error}; skipped'

    # Persist ownership first. During a repoint either exact command can be live
    # after an interruption, so retain both until the settings write succeeds.
    if owned:
        settings['statusLine'] = dict(current, command=target)
        staged = dict(final, installed_command=command, pending_command=target)
    else:
        new = dict(current) if isinstance(current, dict) else {}
        settings['statusLine'] = dict(new, type='command', command=target)
        staged = final
    updated = persist(staged)
    try:
        write_settings(path, settings)
    except OSError as error:
        write_statusline_records(record_path, record)
        return f'claude: {error}; skipped'
    if owned:
        record.update(persist(final))
        return f'claude: status line updated to this checkout (backup {REPOINT_BACKUP_SUFFIX})'
    record.update(updated)
    return f'claude: status line set in {path}' + ('' if fresh else f' (backup {BACKUP_SUFFIX})')


def uninstall_claude(record):
    path = claude_settings()
    key = os.path.realpath(path)
    entries = claude_entries(record)
    saved = claude_entry(entries, key)
    if saved is None:
        return 'claude: nothing to restore'
    settings = read_json(path)
    if not isinstance(settings, dict):
        return f'claude: cannot read {path}; left alone'
    if not owned_claude_command(saved, status_command(settings.get('statusLine'))):
        return 'claude: statusLine changed since install; left alone'
    original = saved['original_statusLine']
    if original is None:
        settings.pop('statusLine', None)
    else:
        settings['statusLine'] = original
    try:
        write_settings(path, settings)
    except OSError as error:
        return f'claude: {error}; left alone'
    del entries[key]
    if not entries:
        del record['claude']
    return 'claude: original statusLine restored'


def agy_record(record):
    """The agy restore record, or None when there is none or it is malformed."""
    agy = record.get('agy')
    return agy if isinstance(agy, dict) and 'original_statusLine' in agy else None


def install_agy(record):
    path = agy_settings()
    settings = read_json(path)
    if not isinstance(settings, dict):
        return f'agy: cannot read {path}; skipped'
    current = settings.get('statusLine')
    command = current.get('command') if isinstance(current, dict) else None
    saved = agy_record(record)
    if command == agy_command():
        if saved is not None and 'installed_command' not in saved:
            record['agy'] = dict(saved, installed_command=command)  # from an earlier version
        return 'agy: already installed'
    # Re-point only the exact command this installer wrote (from a moved or deleted checkout):
    # a copy of agy_statusline.py elsewhere runs the same way and is the user's.
    if saved is not None and isinstance(saved.get('installed_command'), str) and command == saved['installed_command']:
        settings['statusLine'] = dict(current, command=agy_command())
        try:
            backup_settings(path, REPOINT_BACKUP_SUFFIX)
            write_settings(path, settings)
        except OSError as error:
            return f'agy: {error}; skipped'
        record['agy'] = dict(saved, installed_command=agy_command())
        return f'agy: status line updated to this checkout (backup {REPOINT_BACKUP_SUFFIX})'
    if isinstance(command, str) and command.strip():
        return f'agy: has its own statusLine command ({command}); left alone'
    new = dict(current) if isinstance(current, dict) else {}
    new.update({'type': 'command', 'command': agy_command(), 'enabled': True})
    settings['statusLine'] = new
    try:
        backup_settings(path)
        write_settings(path, settings)
    except OSError as error:
        return f'agy: {error}; skipped'
    record['agy'] = {'original_statusLine': current, 'installed_command': agy_command()}
    return f'agy: status line set in {path} (backup .bak-ai-usages)'


def uninstall_agy(record):
    path = agy_settings()
    settings = read_json(path)
    saved = agy_record(record)
    if not isinstance(settings, dict) or saved is None:
        return 'agy: nothing to restore'
    current = settings.get('statusLine')
    # Records from earlier versions have no installed_command: they wrote this checkout's command.
    installed = saved['installed_command'] if isinstance(saved.get('installed_command'), str) else agy_command()
    if not (isinstance(current, dict) and current.get('command') == installed):
        return 'agy: statusLine changed since install; left alone'
    original = saved['original_statusLine']
    if original is None:
        settings.pop('statusLine', None)
    else:
        settings['statusLine'] = original
    write_settings(path, settings)
    del record['agy']  # a stale record must not mark a later command as this installer's
    return 'agy: original statusLine restored'


def codex_edit(text, items):
    """`text` with [tui] status_line set to `items`, or ValueError if it cannot be done exactly."""
    before = tomllib.loads(text)
    tui = before.get('tui')
    if not isinstance(tui, dict) or 'status_line' not in tui:
        raise ValueError('no [tui] status_line to change')
    matches = list(CODEX_LINE.finditer(text))
    if len(matches) != 1:
        raise ValueError('expected exactly one status_line line')
    new = text[:matches[0].start()] + 'status_line = ' + json.dumps(items) + text[matches[0].end():]
    expected = dict(before, tui=dict(tui, status_line=items))
    if tomllib.loads(new) != expected:
        raise ValueError('edit would change more than [tui] status_line')
    return new, tui['status_line']


def write_text(path, text):
    """Replace the file's text atomically, through a symlink, keeping its mode."""
    target = os.path.realpath(path)
    mode = os.stat(target).st_mode & 0o777
    fd, tmp = tempfile.mkstemp(prefix='.tmp-', dir=os.path.dirname(target))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def install_codex(record):
    path = codex_config()
    try:
        with open(path, encoding='utf-8') as handle:
            text = handle.read()
        new, original = codex_edit(text, CODEX_ITEMS)
    except (OSError, ValueError) as error:
        return f'codex: {error}; skipped'
    if original == CODEX_ITEMS:
        return 'codex: already in order'
    try:
        shutil.copy2(path, path + '.bak-ai-usages')
        write_text(path, new)
    except OSError as error:
        return f'codex: {error}; skipped'
    record['codex'] = {'original_status_line': original}
    return f'codex: [tui] status_line = {json.dumps(CODEX_ITEMS)} (backup .bak-ai-usages)'


def uninstall_codex(record):
    path = codex_config()
    saved = record.get('codex')
    if not isinstance(saved, dict) or 'original_status_line' not in saved:
        return 'codex: nothing to restore'
    try:
        with open(path, encoding='utf-8') as handle:
            text = handle.read()
        tui = tomllib.loads(text).get('tui')
        if not isinstance(tui, dict) or tui.get('status_line') != CODEX_ITEMS:
            return 'codex: status_line changed since install; left alone'
        new, _ = codex_edit(text, saved['original_status_line'])
    except (OSError, ValueError) as error:
        return f'codex: {error}; left alone'
    write_text(path, new)
    del record['codex']
    return 'codex: original status_line restored'


def update_statuslines(*, install):
    try:
        state = state_dir()
        path = os.path.join(state, 'statuslines.json')
        with settings_lock(state):
            if install:
                record = read_restore_records(path)
                print(install_claude(path, record))  # persists its own intermediate and final records
                steps = (install_agy, install_codex)
            else:
                record = read_json(path)
                record = record if isinstance(record, dict) else {}
                steps = (uninstall_claude, uninstall_agy, uninstall_codex)
            for step in steps:
                before = copy.deepcopy(record)
                try:
                    print(step(record))
                finally:  # persist each change even if a later provider fails
                    if record != before:
                        write_statusline_records(path, record)
    except (OSError, ValueError) as error:
        print(f'status lines: {error}', file=sys.stderr)
        return 1
    return 0


def cmd_install_statuslines(args):
    return update_statuslines(install=True)


def cmd_uninstall_statuslines(args):
    return update_statuslines(install=False)


def seconds(minimum):
    def parse(text):
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f'must be an integer (got {text!r})') from None
        if value < minimum:
            raise argparse.ArgumentTypeError(f'must be {minimum} or more')
        return value
    return parse


def main(argv=None):
    parser = argparse.ArgumentParser(prog='ai-usages', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('status').set_defaults(func=cmd_status)
    for name, func in (('run', cmd_run), ('start', cmd_start)):
        loop = sub.add_parser(name)
        # default None: start can tell an option given while the daemon already runs (and ignores it).
        loop.add_argument('--interval', type=seconds(1),
                          help=f'seconds between local checks (default {DEFAULT_INTERVAL})')
        loop.add_argument('--poll-interval', type=seconds(0),
                          help=f'base seconds between live reads (default {DEFAULT_POLL_INTERVAL}, '
                               '0 turns live reads off). Idle agy polls back off up to 30 minutes')
        if name == 'run':
            loop.add_argument('--launchd', action='store_true',
                              help='supervised by launchd: exit 0 for a confirmed running daemon or a '
                                   'notification configuration error, exit 1 on lock timeout for retry, '
                                   'and rotate run.log')
        loop.set_defaults(func=func)
    sub.add_parser('stop').set_defaults(func=cmd_stop)
    install_hook = sub.add_parser('install-claude-hook')
    install_hook.add_argument('--adopt-legacy', action='store_true',
                              help='bind a verified legacy restore record to these Claude settings')
    install_hook.set_defaults(func=cmd_install_hook)
    sub.add_parser('uninstall-claude-hook').set_defaults(func=cmd_uninstall_hook)
    sub.add_parser('install-statuslines').set_defaults(func=cmd_install_statuslines)
    sub.add_parser('uninstall-statuslines').set_defaults(func=cmd_uninstall_statuslines)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
