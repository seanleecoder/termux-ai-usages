"""ai-usages: live Claude Code, Codex, Antigravity and Grok Build usage in an Android notification.

    ai-usages status                 print the current usage once
    ai-usages run                    keep the notification updated (foreground)
    ai-usages start | stop           run it in the background | stop it
    ai-usages install-claude-hook    save Claude usage from its statusLine (reversible)
    ai-usages uninstall-claude-hook  restore the original statusLine
    ai-usages install-statuslines    agy: same status line format as Claude; Codex: same item order
    ai-usages uninstall-statuslines  restore both
"""
import argparse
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
from .state import read_json, state_dir, write_json

HERE = os.path.dirname(os.path.abspath(__file__))
TEE = os.path.join(HERE, 'claude_tee.py')
AGY_STATUSLINE = os.path.join(HERE, 'agy_statusline.py')
ENTRY = os.path.join(os.path.dirname(os.path.dirname(HERE)), 'ai-usages')


def cmd_status(args):
    providers = Collector(state_dir()).collect(force=True)
    title, content = notify.render(providers)
    print(title)
    print(content)
    return 0


def tick(collector, state, last, force, refresh_command):
    """One update: collect, save the snapshot, post if the text changed. Returns what is shown."""
    now = time.time()
    providers = collector.collect(now, force=force)
    write_json(os.path.join(state, 'snapshot.json'), {'generated_at': now, 'providers': providers})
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

    CLOCK_BOOTTIME (Linux, Android) does both. Elsewhere the wall clock is the fallback:
    time.monotonic() stops during suspend, which would delay the update after a wake.
    """
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return time.time()


DEFAULT_INTERVAL = 30
DEFAULT_POLL_INTERVAL = 180
NO_NOTIFICATION = 'termux-notification not found: pkg install termux-api (and the Termux:API app)'


def cmd_run(args):
    state = state_dir()
    with open(os.path.join(state, 'run.lock'), 'a') as lock:
        if not acquire_run_lock(state, lock):
            print('ai-usages is already running or busy starting or stopping', file=sys.stderr)
            return 1
        if not notify.available():
            print(NO_NOTIFICATION, file=sys.stderr)
            return 1
        return run_locked(args, state)


def run_locked(args, state):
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
                    last = tick(collector, state, last, force, refresh_command)
                    last_error = None
                except Exception:
                    error = traceback.format_exc()
                    if error != last_error:  # the same failure every tick would fill run.log: print it once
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
    # A lock_held probe from start or stop holds the lifetime lock shared for an instant.
    deadline = time.monotonic() + 1
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if running_pid(state) is not None or time.monotonic() >= deadline:
                return False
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


LOG_LIMIT = 1024 * 1024


def daemon_env(state):
    """The daemon's environment: its cwd is the state directory, so nothing in it may be relative."""
    env = dict(os.environ, AI_USAGES_STATE=state)
    if env.get('PATH'):
        env['PATH'] = os.pathsep.join(entry if os.path.isabs(entry) else os.path.abspath(entry or '.')
                                      for entry in env['PATH'].split(os.pathsep))
    return env


def ignored_options(args):
    return [option for option, value in (('--interval', args.interval), ('--poll-interval', args.poll_interval))
            if value is not None]


def cmd_start(args):
    state = state_dir()
    # Held from the check until the daemon is spawned, so a second start can never rotate
    # the log a starting daemon has open. The daemon takes the lock over (acquire_run_lock retries).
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
        if not notify.available():
            print(NO_NOTIFICATION, file=sys.stderr)
            return 1
        path = os.path.join(state, 'run.log')
        with suppress(FileNotFoundError):
            if os.path.getsize(path) > LOG_LIMIT:
                os.replace(path, path + '.1')  # keep one previous log
        interval = DEFAULT_INTERVAL if args.interval is None else args.interval
        poll_interval = DEFAULT_POLL_INTERVAL if args.poll_interval is None else args.poll_interval
        command = [sys.executable, '-I', '-B', ENTRY, 'run',
                   '--interval', str(interval), '--poll-interval', str(poll_interval)]
        with open(path, 'a') as log:
            # The state directory as cwd: the daemon never holds the caller's directory open.
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             start_new_session=True, cwd=state, env=daemon_env(state))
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


def cmd_install_hook(args):
    path = claude_settings()
    fresh = not os.path.lexists(path)
    settings = {} if fresh else read_json(path)
    if not isinstance(settings, dict):
        print(f'cannot read {path} as a JSON object', file=sys.stderr)
        return 1
    current = settings.get('statusLine')
    record_path = os.path.join(state_dir(), 'claude-hook.json')
    command = current.get('command') if isinstance(current, dict) else None
    if isinstance(command, str) and 'claude_tee.py' in command:
        record = read_json(record_path)
        if not isinstance(record, dict) or 'original_statusLine' not in record:
            record = None
        if TEE in arguments(command):
            if record is not None and 'installed_command' not in record \
                    and command == wrapped_command(record['original_statusLine']):
                write_json(record_path, dict(record, installed_command=command))  # from an earlier version
            print('already installed')
            return 0
        # Re-point only the exact command this installer wrote (from a moved or deleted checkout):
        # a custom or edited claude_tee.py command is the user's.
        if record is None or not isinstance(record.get('installed_command'), str) \
                or command != record['installed_command']:
            print('statusLine runs a claude_tee.py command this installer did not write; left unchanged',
                  file=sys.stderr)
            return 1
        new_command = wrapped_command(record['original_statusLine'])
        shutil.copy2(path, path + '.bak-ai-usages')
        settings['statusLine'] = dict(current, command=new_command)
        write_settings(path, settings)
        write_json(record_path, dict(record, installed_command=new_command))
        print(f'updated to this checkout: {new_command}\nbackup: {path}.bak-ai-usages')
        return 0
    new = dict(current) if isinstance(current, dict) else {'type': 'command'}
    new['command'] = wrapped_command(current)
    write_json(record_path, {'original_statusLine': current, 'installed_command': new['command']})
    if fresh:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    else:
        shutil.copy2(path, path + '.bak-ai-usages')
    settings['statusLine'] = new
    write_settings(path, settings)
    print(f'installed: {new["command"]}' + ('' if fresh else f'\nbackup: {path}.bak-ai-usages'))
    return 0


def cmd_uninstall_hook(args):
    path = claude_settings()
    settings = read_json(path)
    record_path = os.path.join(state_dir(), 'claude-hook.json')
    record = read_json(record_path)
    if not isinstance(settings, dict) or not isinstance(record, dict):
        print('nothing to restore', file=sys.stderr)
        return 1
    current = settings.get('statusLine')
    if not (isinstance(current, dict) and 'claude_tee.py' in str(current.get('command', ''))):
        print('statusLine no longer uses the hook; leaving it unchanged')
        return 0
    original = record.get('original_statusLine')
    if original is None:
        settings.pop('statusLine', None)
    else:
        settings['statusLine'] = original
    write_settings(path, settings)
    with suppress(FileNotFoundError):
        os.unlink(record_path)  # a stale record must not mark a later command as this installer's
    print('restored original statusLine')
    return 0


# agy and Codex status lines --------------------------------------------------

CODEX_ITEMS = ['project-name', 'five-hour-limit', 'weekly-limit', 'context-used']
CODEX_LINE = re.compile(r'(?m)^status_line[ \t]*=.*$')


def agy_settings():
    return os.path.expanduser('~/.gemini/antigravity-cli/settings.json')


def codex_config():
    base = os.environ.get('CODEX_HOME') or os.path.expanduser('~/.codex')
    return os.path.join(base, 'config.toml')


def agy_command():
    return f'python3 -I {shlex.quote(AGY_STATUSLINE)}'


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
            shutil.copy2(path, path + '.bak-ai-usages')
            write_settings(path, settings)
        except OSError as error:
            return f'agy: {error}; skipped'
        record['agy'] = dict(saved, installed_command=agy_command())
        return 'agy: status line updated to this checkout (backup .bak-ai-usages)'
    if isinstance(command, str) and command.strip():
        return f'agy: has its own statusLine command ({command}); left alone'
    new = dict(current) if isinstance(current, dict) else {}
    new.update({'type': 'command', 'command': agy_command(), 'enabled': True})
    settings['statusLine'] = new
    try:
        shutil.copy2(path, path + '.bak-ai-usages')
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
    if 'codex' not in record:
        return 'codex: nothing to restore'
    try:
        with open(path, encoding='utf-8') as handle:
            text = handle.read()
        if tomllib.loads(text).get('tui', {}).get('status_line') != CODEX_ITEMS:
            return 'codex: status_line changed since install; left alone'
        new, _ = codex_edit(text, record['codex']['original_status_line'])
    except (OSError, ValueError) as error:
        return f'codex: {error}; left alone'
    write_text(path, new)
    return 'codex: original status_line restored'


def cmd_install_statuslines(args):
    path = os.path.join(state_dir(), 'statuslines.json')
    record = read_json(path) or {}
    for step in (install_agy, install_codex):
        try:
            print(step(record))
        finally:
            write_json(path, record)  # after each step, so a later failure keeps this one's restore record
    return 0


def cmd_uninstall_statuslines(args):
    path = os.path.join(state_dir(), 'statuslines.json')
    record = read_json(path)
    record = record if isinstance(record, dict) else {}
    for step in (uninstall_agy, uninstall_codex):
        before = dict(record)
        try:
            print(step(record))
        finally:  # after each step that changed it, so a later failure keeps this one's removal
            if record != before and record:
                write_json(path, record)
            elif record != before:
                with suppress(FileNotFoundError):
                    os.unlink(path)
    return 0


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
                          help=f'seconds between live usage reads of each CLI (default {DEFAULT_POLL_INTERVAL}; '
                               '0 turns live reads off)')
        loop.set_defaults(func=func)
    sub.add_parser('stop').set_defaults(func=cmd_stop)
    sub.add_parser('install-claude-hook').set_defaults(func=cmd_install_hook)
    sub.add_parser('uninstall-claude-hook').set_defaults(func=cmd_uninstall_hook)
    sub.add_parser('install-statuslines').set_defaults(func=cmd_install_statuslines)
    sub.add_parser('uninstall-statuslines').set_defaults(func=cmd_uninstall_statuslines)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
