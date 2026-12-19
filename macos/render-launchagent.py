#!/usr/bin/env python3
"""Print the ai-usages LaunchAgent plist, rendered for this user and checkout.

Run it from the login shell where claude, codex, agy and grok work. launchd does not
inherit that shell's PATH, and a CLI whose directory is missing from the plist's PATH
silently disappears from the menu bar. Re-render after moving a CLI (a Node, nvm or
bun upgrade, say) and reload the agent.

    python3 -I -B macos/render-launchagent.py > ~/Library/LaunchAgents/io.github.seanleecoder.ai-usages.plist

Only the plist goes to stdout; errors go to stderr.
"""
import argparse
import os
import plistlib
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
    if isinstance(value, str):
        for key, replacement in values.items():
            value = value.replace(key, replacement)
        return value
    if isinstance(value, list):
        return [substitute(item, values) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, values) for key, item in value.items()}
    return value


def render(python, home, path):
    with open(TEMPLATE, 'rb') as handle:
        template = plistlib.load(handle)
    values = {'__PYTHON__': python, '__CHECKOUT__': CHECKOUT, '__HOME__': home, '__PATH__': launchd_path(path)}
    return plistlib.dumps(substitute(template, values))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--python',
                        help='Python 3.11+ interpreter that runs the daemon '
                             '(default: Homebrew python3 if installed, else this one)')
    args = parser.parse_args(argv)
    if args.python:
        python = os.path.abspath(args.python)
    else:
        python = next((p for p in STABLE_PYTHONS if os.access(p, os.X_OK)), None)
        if python is None:
            python = sys.executable
            if sys.version_info < (3, 11):
                sys.stderr.write(f'{python} is Python {sys.version.split()[0]}; ai-usages needs 3.11+. '
                                 'Pass --python with a newer interpreter\n')
                return 1
    sys.stdout.buffer.write(render(python, os.path.expanduser('~'), os.environ.get('PATH', '')))
    return 0


if __name__ == '__main__':
    sys.exit(main())
