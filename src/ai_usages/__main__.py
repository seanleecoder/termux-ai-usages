"""ai-usages: live Claude Code, Codex and Antigravity usage in an Android notification.

    ai-usages status                 print the current usage once
    ai-usages run                    keep the notification updated (foreground)
    ai-usages start | stop           run it in the background (with a wake lock) | stop it
    ai-usages install-claude-hook    save Claude usage from its statusLine (reversible)
    ai-usages uninstall-claude-hook  restore the original statusLine
    ai-usages install-statuslines    agy: same status line format as Claude; Codex: same item order
    ai-usages uninstall-statuslines  restore both
"""
import argparse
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

from . import notify
from .collectors import Collector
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


def cmd_run(args):
    state = state_dir()
    lock = open(os.path.join(state, 'run.lock'), 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        print('ai-usages is already running', file=sys.stderr)
        return 1
    if not notify.available():
        lock.close()
        print('termux-notification not found: pkg install termux-api (and the Termux:API app)', file=sys.stderr)
        return 1
    with open(os.path.join(state, 'run.pid'), 'w') as handle:
        handle.write(f'{os.getpid()}\n')

    def stop(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    refresh = os.path.join(state, 'refresh')
    refresh_command = f"{shutil.which('touch') or 'touch'} {shlex.quote(refresh)}"
    collector = Collector(state)
    collector.agy.every = collector.codex.live_every = collector.claude.live_every = args.poll_interval
    last, force = None, True
    try:
        notify.wake(True)
        while True:
            try:
                last = tick(collector, state, last, force, refresh_command)
            except Exception:
                traceback.print_exc()
                sys.stderr.flush()
            force = False
            deadline = time.time() + args.interval
            while time.time() < deadline:
                if os.path.exists(refresh):
                    os.unlink(refresh)
                    force = True
                    break
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            notify.remove()
        finally:
            try:
                notify.wake(False)
            finally:
                try:
                    os.unlink(os.path.join(state, 'run.pid'))
                except OSError:
                    pass
                lock.close()
    return 0


def lock_held(state):
    """True while a `run` loop holds run.lock (the pid file alone can be stale)."""
    try:
        handle = open(os.path.join(state, 'run.lock'))
    except OSError:
        return False
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False


def running_pid(state):
    """The running loop's pid, or None when no loop holds run.lock."""
    if not lock_held(state):
        return None
    try:
        with open(os.path.join(state, 'run.pid')) as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


STOP_TIMEOUT = 10


def cmd_start(args):
    state = state_dir()
    if lock_held(state):
        print('already running')
        return 0
    with open(os.path.join(state, 'run.log'), 'a') as log:
        subprocess.Popen([sys.executable, '-I', '-B', ENTRY, 'run'], stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, start_new_session=True)
    print(f'started; log: {os.path.join(state, "run.log")}')
    return 0


def cmd_stop(args):
    state = state_dir()
    pid = running_pid(state)
    if not pid:
        notify.wake(False)  # releases a wake lock left by a loop that was killed outright
        print('not running')
        return 0
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + STOP_TIMEOUT
    while lock_held(state):
        if time.monotonic() >= deadline:
            print(f'pid {pid} did not stop within {STOP_TIMEOUT} s', file=sys.stderr)
            return 1
        time.sleep(0.1)
    notify.wake(False)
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
        return f'{tee} --script {match.group(2)}'
    return f'{tee} --command {shlex.quote(command)}'


def write_settings(path, settings):
    """Write through a symlinked settings file, keeping the link and the target's mode."""
    target = os.path.realpath(path)
    mode = os.stat(target).st_mode & 0o777 if os.path.exists(target) else 0o600
    write_json(target, settings)
    os.chmod(target, mode)


def cmd_install_hook(args):
    path = claude_settings()
    settings = read_json(path)
    if not isinstance(settings, dict):
        print(f'cannot read {path} as a JSON object', file=sys.stderr)
        return 1
    current = settings.get('statusLine')
    if isinstance(current, dict) and 'claude_tee.py' in str(current.get('command', '')):
        print('already installed')
        return 0
    record = os.path.join(state_dir(), 'claude-hook.json')
    write_json(record, {'original_statusLine': current})
    shutil.copy2(path, path + '.bak-ai-usages')
    new = dict(current) if isinstance(current, dict) else {'type': 'command'}
    new['command'] = wrapped_command(current)
    settings['statusLine'] = new
    write_settings(path, settings)
    print(f'installed: {new["command"]}\nbackup: {path}.bak-ai-usages')
    return 0


def cmd_uninstall_hook(args):
    path = claude_settings()
    settings = read_json(path)
    record = read_json(os.path.join(state_dir(), 'claude-hook.json'))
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


def install_agy(record):
    path = agy_settings()
    settings = read_json(path)
    if not isinstance(settings, dict):
        return f'agy: cannot read {path}; skipped'
    current = settings.get('statusLine')
    if isinstance(current, dict) and current.get('command') == agy_command():
        return 'agy: already installed'
    if isinstance(current, dict) and str(current.get('command') or '').strip():
        return f'agy: has its own statusLine command ({current["command"]}); left alone'
    shutil.copy2(path, path + '.bak-ai-usages')
    new = dict(current) if isinstance(current, dict) else {}
    new.update({'type': 'command', 'command': agy_command(), 'enabled': True})
    settings['statusLine'] = new
    write_settings(path, settings)
    record['agy'] = {'original_statusLine': current}
    return f'agy: status line set in {path} (backup .bak-ai-usages)'


def uninstall_agy(record):
    path = agy_settings()
    settings = read_json(path)
    if not isinstance(settings, dict) or 'agy' not in record:
        return 'agy: nothing to restore'
    current = settings.get('statusLine')
    if not (isinstance(current, dict) and current.get('command') == agy_command()):
        return 'agy: statusLine changed since install; left alone'
    original = record['agy'].get('original_statusLine')
    if original is None:
        settings.pop('statusLine', None)
    else:
        settings['statusLine'] = original
    write_settings(path, settings)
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
    record = read_json(path) or {}
    for step in (uninstall_agy, uninstall_codex):
        print(step(record))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog='ai-usages', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('status').set_defaults(func=cmd_status)
    run = sub.add_parser('run')
    run.add_argument('--interval', type=int, default=30, help='seconds between local checks (default 30)')
    run.add_argument('--poll-interval', type=int, default=180,
                     help='seconds between live usage reads of each CLI (default 180; 0 turns live reads off)')
    run.set_defaults(func=cmd_run)
    sub.add_parser('start').set_defaults(func=cmd_start)
    sub.add_parser('stop').set_defaults(func=cmd_stop)
    sub.add_parser('install-claude-hook').set_defaults(func=cmd_install_hook)
    sub.add_parser('uninstall-claude-hook').set_defaults(func=cmd_uninstall_hook)
    sub.add_parser('install-statuslines').set_defaults(func=cmd_install_statuslines)
    sub.add_parser('uninstall-statuslines').set_defaults(func=cmd_uninstall_statuslines)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
