"""State directory and atomic JSON files."""
import json
import os
import tempfile


def state_dir():
    # Absolute, so a daemon started with the state directory as its cwd resolves the same path.
    path = os.path.abspath(os.environ.get('AI_USAGES_STATE') or os.path.expanduser('~/.local/state/ai-usages'))
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def child_env(*, state=None, codex_home=None):
    """Keep path overrides anchored to the caller when a child changes directory."""
    env = dict(os.environ)
    cwd = os.getcwd()
    if env.get('PATH'):
        env['PATH'] = os.pathsep.join(os.path.join(cwd, entry) if entry else cwd
                                      for entry in env['PATH'].split(os.pathsep))
    home = codex_home or env.get('CODEX_HOME')
    if home:
        env['CODEX_HOME'] = os.path.join(cwd, home)
    if state is not None:
        env['AI_USAGES_STATE'] = os.path.join(cwd, state)
    return env


def write_json(path, data, *, mode=None):
    """Write JSON atomically with mode 0600 unless a mode is supplied."""
    directory = os.path.dirname(path) or '.'
    fd, tmp = tempfile.mkstemp(prefix='.tmp-', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path):
    """The parsed file, or None when it is missing or not valid JSON."""
    try:
        with open(path, encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None
