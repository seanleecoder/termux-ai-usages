#!/usr/bin/env python3
"""Print the ai-usages LaunchAgent plist, rendered for this user and checkout.

Run it from the login shell where claude, codex, agy and grok work. launchd does not
inherit that shell's PATH, and a CLI whose directory is missing from the plist's PATH
silently disappears from the menu bar. Re-render and reload after changing PATH,
CODEX_HOME, CLAUDE_CONFIG_DIR or AI_USAGES_STATE. Relative paths use the current directory.

    python3 -I -B macos/render-launchagent.py | plutil -lint -

Only the plist goes to stdout; errors go to stderr.
"""
import argparse
import os
import plistlib
import re
import shutil
import subprocess
import sys

CHECKOUT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
TEMPLATE = os.path.join(CHECKOUT, 'macos', 'io.github.seanleecoder.ai-usages.plist.example')
FALLBACK_DIRS = ('~/.local/bin', '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin')
# Homebrew's unversioned links survive Python upgrades; sys.executable may name a versioned keg.
STABLE_PYTHONS = ('/opt/homebrew/bin/python3', '/usr/local/bin/python3')


def launchd_path(raw):
    """Absolute, de-duplicated PATH entries, then the usual install directories if missing."""
    entries = []
    for entry in (raw or '').split(os.pathsep) + [os.path.expanduser(d) for d in FALLBACK_DIRS]:
        if entry and os.path.isabs(entry) and entry not in entries:
            entries.append(entry)
    return os.pathsep.join(entries)


def substitute(value, values):
    """Replace placeholders in one pass, so a path containing a placeholder name stays literal."""
    if isinstance(value, str):
        return re.sub('|'.join(map(re.escape, values)), lambda match: values[match.group(0)], value)
    if isinstance(value, list):
        return [substitute(item, values) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, values) for key, item in value.items()}
    return value


def state_dir(raw, home):
    """The CLI's state directory: a nonempty override from the current directory, else the default."""
    return os.path.abspath(raw or os.path.join(home, '.local', 'state', 'ai-usages'))


def render(python, home, path, profiles, state=None):
    with open(TEMPLATE, 'rb') as handle:
        template = plistlib.load(handle)
    values = {'__PYTHON__': python, '__CHECKOUT__': CHECKOUT, '__HOME__': home, '__PATH__': launchd_path(path),
              '__STATE__': state_dir(state, home)}
    job = substitute(template, values)
    job['EnvironmentVariables'].update(profiles)
    return plistlib.dumps(job)


def qualifies(python):
    """Check the interpreter launchd will execute, keeping its stable symlink."""
    probe = 'import sys; print("supported" if sys.version_info >= (3, 11) else "old")'
    try:
        result = subprocess.run([python, '-I', '-B', '-c', probe], stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip() == b'supported'


def select_python(override):
    if override is not None:
        path = override if os.sep in override else shutil.which(override)
        if path:
            path = os.path.join(os.getcwd(), path)
            if qualifies(path):
                return path
        return None
    return next((p for p in (*STABLE_PYTHONS, sys.executable) if p and qualifies(p)), None)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--python',
                        help='require this Python 3.11+ path or command on PATH, without fallback '
                             '(default: try Homebrew interpreters, then this interpreter)')
    args = parser.parse_args(argv)
    python = select_python(args.python)
    if python is None:
        if args.python is not None:
            sys.stderr.write(f'Cannot run {args.python!r} as Python 3.11+\n')
        else:
            sys.stderr.write('No working Python 3.11+ found. Specify one with --python.\n')
        return 1
    # launchd changes directory before starting the daemon. Keep the shell's profile paths.
    profiles = {key: os.path.join(os.getcwd(), os.environ[key])
                for key in ('CODEX_HOME', 'CLAUDE_CONFIG_DIR') if os.environ.get(key)}
    sys.stdout.buffer.write(render(python, os.path.expanduser('~'), os.environ.get('PATH', ''), profiles,
                                   os.environ.get('AI_USAGES_STATE')))
    return 0


if __name__ == '__main__':
    sys.exit(main())
