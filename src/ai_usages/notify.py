"""Turn providers into notification text and post it with Termux:API."""
import shutil
import subprocess
import time

STALE = 15 * 60
ALERT = 80  # a window at or above this percent gets a ⚠
NOTIFICATION_ID = 'ai-usages'


def ago(seconds):
    seconds = int(max(0, seconds))
    if seconds >= 86400:
        return f'{seconds // 86400}d'
    if seconds >= 3600:
        return f'{seconds // 3600}h'
    return f'{max(1, seconds // 60)}m'


def countdown(resets_at, now):
    left = int(resets_at - now)
    if left >= 86400:
        days, hours = divmod(left // 3600, 24)
        return f'{days}d{hours}h' if hours and days < 3 else f'{days}d'
    hours, mins = divmod(left // 60, 60)
    return f'{hours}h{mins:02d}m' if hours else f'{mins}m'


def has_reset(window, now):
    return window['resets_at'] is not None and window['resets_at'] <= now


def warn(used):
    return '⚠' if used is not None and used >= ALERT else ''


def usage_text(used):
    return f'{used:.0f}%{warn(used)}' if used is not None else '?'


def window_text(window, now):
    if has_reset(window, now):
        text = f"{window['label']} reset"
    else:
        text = f"{window['label']} {usage_text(window['used'])}"
        if window['resets_at'] is not None:
            text += f' ↻{countdown(window["resets_at"], now)}'
    captured = window.get('captured_at')
    if captured is not None and now - captured > STALE:
        text += f' ({ago(now - captured)} old)'
    return text


def headline(provider, now):
    """Every window's percent in order, as in 'CC 17/12' or 'GB 12'."""
    values = []
    for window in provider['windows']:
        if has_reset(window, now):
            values.append('–')
        elif window['used'] is None:
            values.append('?')
        else:
            values.append(f"{window['used']:.0f}{warn(window['used'])}")
    return f"{provider['name']} {'/'.join(values) or '?'}"


def line(provider, now):
    if not provider['windows']:
        return f"{provider['name']}: {provider['note'] or 'no data'}"
    text = f"{provider['name']}: " + ' · '.join(window_text(w, now) for w in provider['windows'])
    captured = provider['captured_at']
    if captured is not None and now - captured > STALE and not any('captured_at' in w for w in provider['windows']):
        text += f' ({ago(now - captured)} old)'
    if provider['note']:
        text += f" [{provider['note']}]"
    return text


NONE_FOUND = ('ai-usages', 'No supported CLI found: install claude, codex, agy or grok '
              '(looked on PATH and in ~/.local/bin)')


def render(providers, now=None):
    """Return a title with each tool's usage and content with one line per tool."""
    if not providers:
        return NONE_FOUND
    now = time.time() if now is None else now
    title = ' · '.join(headline(p, now) for p in providers)
    return title, '\n'.join(line(p, now) for p in providers)


def available():
    return shutil.which('termux-notification') is not None


TIMEOUT = 30  # Termux:API can hang while its app is paused or killed
CLEANUP_TIMEOUT = 4


def call(command, timeout=None):
    """Run a Termux:API command; True when it exits 0. Never raises on a hang or a missing tool."""
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=TIMEOUT if timeout is None else timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def post(title, content, refresh_command=None):
    """Show or update the notification; True when termux-notification succeeded."""
    command = ['termux-notification', '--id', NOTIFICATION_ID, '--ongoing', '--alert-once',
               '--priority', 'low', '--title', title, '--content', content]
    if refresh_command:
        command += ['--button1', 'Refresh', '--button1-action', refresh_command]
    return call(command)


def remove():
    if shutil.which('termux-notification-remove'):
        call(['termux-notification-remove', NOTIFICATION_ID], min(CLEANUP_TIMEOUT, TIMEOUT))

