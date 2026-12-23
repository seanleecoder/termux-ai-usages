import argparse
import fcntl
import io
import json
import os
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr, redirect_stdout, suppress
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

from ai_usages import __main__ as cli, claude_tee, collectors, notify  # noqa: E402
from ai_usages.state import read_json  # noqa: E402

NOW = 1_796_540_000.0


def read(path):
    with open(path, encoding='utf-8') as handle:
        return handle.read()


def codex_line(stamp, primary=7.0, secondary=98.0, limit_id='codex', prompt=None):
    record = {
        'timestamp': stamp, 'type': 'event_msg',
        'payload': {
            'type': 'token_count',
            'info': {'total_token_usage': {'input_tokens': 1}},
            'rate_limits': {
                'limit_id': limit_id, 'limit_name': None,
                'primary': {'used_percent': primary, 'window_minutes': 300, 'resets_at': int(NOW) + 3600},
                'secondary': {'used_percent': secondary, 'window_minutes': 10080, 'resets_at': int(NOW) + 86400},
                'credits': {'has_credits': False, 'unlimited': False, 'balance': None},
            },
        },
    }
    if prompt:
        record['payload']['text'] = prompt
    return json.dumps(record) + '\n'


class TempState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, 'state')
        os.makedirs(self.state)
        patcher = mock.patch.dict(os.environ, {'AI_USAGES_STATE': self.state})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop('AI_USAGES_NOTIFY', None)


# A real statusline script to compare byte for byte with its wrapped output: the bundled one,
# unless AI_USAGES_CLAUDE_STATUSLINE names another.
STATUSLINE = os.environ.get('AI_USAGES_CLAUDE_STATUSLINE') or os.path.join(ROOT, 'src', 'ai_usages',
                                                                             'claude_statusline.py')


class ClaudeTeeTest(TempState):
    STATUSLINE = STATUSLINE

    def session(self, limits=True):
        data = {'workspace': {'current_dir': '/secret/project/path', 'project_dir': '/secret/project'},
                'cwd': '/secret/project/path', 'context_window': {'used_percentage': 42}}
        if limits:
            data['rate_limits'] = {'five_hour': {'used_percentage': 34, 'resets_at': NOW + 600},
                                   'seven_day': {'used_percentage': 61.5, 'resets_at': NOW + 3 * 86400}}
        return json.dumps(data)

    def run_tee(self, args, stdin, cwd=None):
        return subprocess.run([sys.executable, '-I', '-B', claude_tee.__file__] + args, input=stdin,
                              capture_output=True, text=True, env=dict(os.environ), cwd=cwd, timeout=30)

    def test_relative_hook_state_skips_saving_and_still_renders(self):
        workspace = os.path.join(self.tmp.name, 'workspace')
        os.mkdir(workspace)
        script = os.path.join(self.tmp.name, 'statusline.py')
        with open(script, 'w') as handle:
            handle.write('print("custom line")\n')
        default = os.path.join(self.tmp.name, '.local', 'state', 'ai-usages', 'claude.json')
        for override in ('state', ''):
            with self.subTest(override=override), mock.patch.dict(
                    os.environ, {'HOME': self.tmp.name, 'AI_USAGES_STATE': override}):
                result = self.run_tee(['--script', script], self.session(), cwd=workspace)
                self.assertEqual((result.returncode, result.stdout), (0, 'custom line\n'))
                self.assertFalse(os.path.exists(os.path.join(workspace, 'state')))
                self.assertEqual(os.path.exists(default), override == '')

    def test_saves_only_rate_limit_numbers(self):
        claude_tee.save(self.session(), NOW)
        with open(os.path.join(self.state, 'claude.json')) as handle:
            text = handle.read()
        self.assertNotIn('secret', text)
        self.assertEqual(json.loads(text), {
            'captured_at': NOW,
            'five_hour': {'used_percentage': 34, 'resets_at': NOW + 600, 'captured_at': NOW},
            'seven_day': {'used_percentage': 61.5, 'resets_at': NOW + 3 * 86400, 'captured_at': NOW}})

    def test_session_without_rate_limits_keeps_previous_values(self):
        claude_tee.save(self.session(), NOW)
        claude_tee.save(self.session(limits=False), NOW + 60)
        claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': None}}}), NOW + 90)
        self.assertEqual(read_json(os.path.join(self.state, 'claude.json'))['captured_at'], NOW)

    def limits(self, used, resets_at):
        return json.dumps({'rate_limits': {'five_hour': {'used_percentage': used, 'resets_at': resets_at}}})

    def test_redraw_with_same_or_older_values_does_not_rewrite(self):
        path = os.path.join(self.state, 'claude.json')
        claude_tee.save(self.limits(30, NOW + 600), NOW)
        claude_tee.save(self.limits(30, NOW + 600), NOW + 60)   # same values: first sighting kept
        claude_tee.save(self.limits(20, NOW + 600), NOW + 90)   # an idle session's older numbers
        self.assertEqual((read_json(path)['captured_at'], read_json(path)['five_hour']['used_percentage']), (NOW, 30))
        claude_tee.save(self.limits(35, NOW + 600), NOW + 120)  # usage grew
        self.assertEqual((read_json(path)['captured_at'], read_json(path)['five_hour']['used_percentage']), (NOW + 120, 35))
        claude_tee.save(self.limits(2, NOW + 600 + 5 * 3600), NOW + 700)  # the next window
        self.assertEqual(read_json(path)['five_hour']['used_percentage'], 2)

    def test_reset_becoming_known_keeps_the_age_within_its_window(self):
        window = 5 * 3600
        for name, seen, reset, expected in (
                ('same window', NOW + 7200, NOW + 9000, (NOW, NOW + 7200)),
                ('new window', NOW + 86400, NOW + 86400 + window, (NOW + 86400, None)),
                ('finished window', NOW + 7200, NOW + 3600, (NOW, None))):
            with self.subTest(name):
                claude_tee.save(self.limits(40, None), NOW)
                claude_tee.save(self.limits(40, reset), seen)
                saved = read_json(os.path.join(self.state, 'claude.json'))['five_hour']
                self.assertEqual((saved['captured_at'], saved.get('reset_captured_at')), expected)
                os.unlink(os.path.join(self.state, 'claude.json'))

    def test_growth_in_one_window_keeps_the_age_of_the_unchanged_one(self):
        def both(five_hour):
            return json.dumps({'rate_limits': {
                'five_hour': {'used_percentage': five_hour, 'resets_at': NOW + 9000},
                'seven_day': {'used_percentage': 61, 'resets_at': NOW + 86400}}})
        claude_tee.save(both(10), NOW)
        claude_tee.save(both(20), NOW + 7200)
        weekly = read_json(os.path.join(self.state, 'claude.json'))['seven_day']
        self.assertEqual((weekly['used_percentage'], weekly['captured_at']), (61, NOW))

    def test_equal_usage_keeps_its_age_but_corrects_the_reset(self):
        def shown(now):
            return notify.line(collectors.Claude(self.state, live_every=0, command=['unused']).collect(now), now)
        path = os.path.join(self.state, 'claude.json')
        for name, first, seen, second, expected in (
                ('expired', NOW + 600, NOW + 900, NOW + 2100, '5h 30% ↻19m'),
                ('future', NOW + 1200, NOW + 60, NOW + 3000, '5h 30% ↻48m'),
                ('one second', NOW + 1200, NOW + 60, NOW + 1201, '5h 30% ↻19m'),
                ('across now', NOW + 100, NOW + 110, NOW + 130, '5h 30% ↻0m'),
                ('earlier, now over', NOW + 130, NOW + 110, NOW + 100, '5h reset')):
            with self.subTest(name):
                if os.path.exists(path):
                    os.unlink(path)
                claude_tee.save(self.limits(30, first), NOW)
                claude_tee.save(self.limits(30, second), seen)
                claude_tee.save(self.limits(30, NOW + 1800), seen - 1)  # older than the correction
                self.assertIn(expected, shown(seen + 1))
                self.assertEqual(read_json(path)['five_hour']['captured_at'], NOW)
        os.unlink(path)
        claude_tee.save(self.limits(30, NOW + 600), NOW)
        claude_tee.save(self.limits(30, NOW + 660), NOW + 500)
        self.assertIn('5h 30% ↻0m', shown(NOW + 630))  # a small correction between the two resets

    def test_merge_window_rules(self):
        def r(used, resets_at, captured_at):
            return {'used': used, 'resets_at': resets_at, 'captured_at': captured_at}
        merge = claude_tee.merge_window
        self.assertEqual(merge(None, r(5, None, NOW))['used'], 5)
        self.assertEqual(merge(r(80, NOW + 600, NOW), r(0, None, NOW + 9))['used'], 80)
        self.assertEqual(merge(r(20, NOW + 600, NOW), r(30, None, NOW + 9)), r(30, NOW + 600, NOW + 9))
        self.assertEqual(merge(r(80, NOW + 600, NOW), r(0, None, NOW + 601))['used'], 0)
        self.assertEqual(merge(r(16, NOW + 600, NOW + 9), r(10, NOW + 1800, NOW + 60))['used'], 16)  # one window
        self.assertEqual(merge(r(90, NOW + 600, NOW + 60), r(1, NOW + 600 + 5 * 3600, NOW))['used'], 1)  # newer window

    def test_concurrent_saves_merge_both_windows(self):
        merging = threading.Event()
        contended = threading.Event()
        resume = threading.Event()
        real_merge, real_flock = claude_tee.merge, fcntl.flock

        def merge(old, new):
            if new['five_hour']:
                merging.set()
                if not resume.wait(2):
                    raise TimeoutError('first writer was not released')
            return real_merge(old, new)

        def flock(handle, operation):
            try:
                return real_flock(handle, operation)
            except BlockingIOError:
                contended.set()
                raise

        weekly = json.dumps({'rate_limits': {'seven_day': {'used_percentage': 40}}})
        with ThreadPoolExecutor(2) as pool, mock.patch.object(claude_tee, 'merge', side_effect=merge), \
                mock.patch.object(fcntl, 'flock', side_effect=flock), mock.patch.object(claude_tee, 'CACHE_LOCK_TIMEOUT', 2):
            first = pool.submit(claude_tee.save, self.limits(30, NOW + 600), NOW)
            try:
                self.assertTrue(merging.wait(2))
                second = pool.submit(claude_tee.save, weekly, NOW + 1)
                self.assertTrue(contended.wait(2))
            finally:
                resume.set()
            first.result(timeout=2)
            second.result(timeout=2)
        cache = read_json(os.path.join(self.state, 'claude.json'))
        self.assertEqual([cache[name]['used_percentage'] for name in claude_tee.WINDOWS], [30, 40])

    def test_output_identical_to_original_statusline(self):
        for stdin in (self.session(), self.session(limits=False), 'not json'):
            direct = subprocess.run([sys.executable, '-I', self.STATUSLINE], input=stdin,
                                    capture_output=True, text=True, timeout=30)
            teed = self.run_tee(['--script', self.STATUSLINE], stdin)
            self.assertEqual(teed.stdout, direct.stdout)
            self.assertEqual(teed.returncode, 0)

    def test_unwritable_state_still_renders(self):
        os.chmod(self.state, 0o500)
        self.addCleanup(os.chmod, self.state, 0o700)
        result = self.run_tee(['--command', 'echo shown'], self.session())
        self.assertEqual((result.returncode, result.stdout), (0, 'shown\n'))

    def test_none_mode_prints_nothing(self):
        result = self.run_tee(['--none'], self.session())
        self.assertEqual((result.returncode, result.stdout), (0, ''))

    def test_script_passes_stdin_and_output_through(self):
        script = os.path.join(self.tmp.name, 'echo.py')
        with open(script, 'w') as handle:
            handle.write('import sys\nsys.stdout.write("[" + sys.stdin.read() + "]")\n')
        for stdin in (self.session(), 'not json', ''):
            with self.subTest(stdin=stdin[:10]):
                result = self.run_tee(['--script', script], stdin)
                self.assertEqual((result.returncode, result.stdout), (0, f'[{stdin}]'))

    def test_script_can_read_stdin_buffer(self):
        script = os.path.join(self.tmp.name, 'sl.py')
        with open(script, 'w') as handle:
            handle.write('import json, sys\nprint(json.load(sys.stdin.buffer)["context_window"]["used_percentage"])\n')
        self.assertEqual(self.run_tee(['--script', script], self.session()).stdout, '42\n')

    def test_command_keeps_the_scripts_own_directory(self):
        folder = os.path.join(self.tmp.name, 'sl')
        os.makedirs(folder)
        with open(os.path.join(folder, 'helper.py'), 'w') as handle:
            handle.write('TEXT = "from helper"\n')
        with open(os.path.join(folder, 'sl.py'), 'w') as handle:
            handle.write('from helper import TEXT\nprint(TEXT)\n')
        command = f'{shlex.quote(sys.executable)} {shlex.quote(os.path.join(folder, "sl.py"))}'
        self.assertEqual(self.run_tee(['--command', command], self.session()).stdout, 'from helper\n')


USAGE_TEXT = """You are currently using your subscription to power your Claude Code usage

Current session: 16% used · resets Dec 6, 11:49am (UTC)
Current week (all models): 12% used · resets Dec 10, 12:59pm (UTC)

What's contributing to your usage?
  95%  Check which models your subagents use
"""

SESSION_PROGRESS = 'Current session: 11% used · 2h 53m of 5h · resets Dec 12, 7am (UTC)'
WEEK_PROGRESS = 'Current week (all models): 22% used · day 2 of 7 · resets Dec 17, 1pm (UTC)'


class ClaudeLiveTest(TempState):
    def test_parse_usage_text(self):
        now = collectors.iso_epoch('2026-12-06T09:00:00Z')
        windows = collectors.claude_usage_windows(USAGE_TEXT, now)
        self.assertEqual(windows, [
            {'label': '5h', 'used': 16.0, 'resets_at': collectors.iso_epoch('2026-12-06T11:49:00Z')},
            {'label': '7d', 'used': 12.0, 'resets_at': collectors.iso_epoch('2026-12-10T12:59:00Z')}])

    def test_parse_usage_with_progress(self):
        now = collectors.iso_epoch('2026-12-12T05:00:00Z')
        session = collectors.iso_epoch('2026-12-12T07:00:00Z')
        week = collectors.iso_epoch('2026-12-17T13:00:00Z')
        text = '\n'.join([SESSION_PROGRESS, WEEK_PROGRESS,
                          'Current week (Sonnet only): 33% used · day 2 of 7',
                          '  95%  Check which models your subagents use'])
        self.assertEqual(collectors.claude_usage_windows(text, now), [
            {'label': '5h', 'used': 11, 'resets_at': session, 'reset_hour': session},
            {'label': '7d', 'used': 22, 'resets_at': week, 'reset_hour': week}])

    def test_short_progress_and_legacy_lines_without_resets(self):
        for duration in ('3h', '14m'):
            with self.subTest(duration=duration):
                text = (f'Current session: 1.5% used · {duration} of 5h\n'
                        'Current week (all models): 22% used\n'
                        '  · resets 4pm (UTC)')
                self.assertEqual(collectors.claude_usage_windows(text, NOW), [
                    {'label': '5h', 'used': 1.5, 'resets_at': None},
                    {'label': '7d', 'used': 22, 'resets_at': None}])

    def test_unknown_progress_does_not_count_as_usage(self):
        text = 'Current session: 11% used · unknown · resets 7am (UTC)'
        provider = collectors.Claude(self.state, command=self.fake_claude(text)).collect(NOW)
        self.assertEqual(provider['windows'], [])
        self.assertEqual(provider['note'], 'claude /usage gave no usage (exit 0)')

    def test_reset_variants(self):
        now = collectors.iso_epoch('2026-12-30T22:00:00Z')
        self.assertEqual(collectors.claude_reset('Jan 2, 4pm (UTC)', now), collectors.iso_epoch('2027-01-02T16:00:00Z'))
        self.assertEqual(collectors.claude_reset('1am (UTC)', now), collectors.iso_epoch('2026-12-31T01:00:00Z'))
        self.assertEqual(collectors.claude_reset('12:30pm', now), collectors.iso_epoch('2026-12-31T12:30:00Z'))
        self.assertIsNone(collectors.claude_reset('Dec 31, 4pm (Europe/Berlin)', now))
        self.assertIsNone(collectors.claude_reset('soon', now))

    def test_hour_only_reset_keeps_precise_same_window_time(self):
        now = collectors.iso_epoch('2026-12-06T16:05:00Z')
        reset = collectors.iso_epoch('2026-12-06T16:45:00Z')
        for text in ('4pm (UTC)', 'Dec 6, 4pm (UTC)'):
            self.assertIsNone(collectors.claude_reset(text, now))
        live = collectors.Claude(self.state, command=self.fake_claude('Current session: 11% used · resets 4pm (UTC)'))
        window = live.collect(now)['windows'][0]
        self.assertEqual((window['used'], window['resets_at']), (11, None))
        claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 20, 'resets_at': reset}}}), now + 30)
        window = live.collect(now + 31)['windows'][0]
        self.assertEqual((window['used'], window['resets_at']), (20, reset))

    def fake_claude(self, text, code=0):
        script = os.path.join(self.tmp.name, 'fake_claude.py')
        with open(script, 'w') as handle:
            handle.write('import json, os, sys\n'
                         'json.dump({"argv": sys.argv[1:], "tz": os.environ.get("TZ"), '
                         '"bun": os.environ.get("BUN_OPTIONS"), "cwd": os.getcwd()}, open(%r, "w"))\n'
                         'sys.stdout.write(%r)\nsys.exit(%d)\n' % (os.path.join(self.tmp.name, 'seen.json'), text, code))
        return [sys.executable, script, '-p', '/usage', '--no-session-persistence']

    def test_live_run_environment(self):
        live = collectors.Claude(self.state, command=self.fake_claude(USAGE_TEXT))
        with mock.patch.dict(os.environ, {'BUN_OPTIONS': '--preload ../x.js'}):
            provider = live.collect(NOW)
        seen = read_json(os.path.join(self.tmp.name, 'seen.json'))
        self.assertEqual((seen['tz'], seen['bun']), ('UTC', None))
        self.assertEqual(os.path.realpath(seen['cwd']), os.path.realpath(self.state))
        self.assertEqual(provider['captured_at'], NOW)
        self.assertEqual([w['used'] for w in provider['windows']], [16.0, 12.0])

    def test_progress_polls_refresh_only_reported_windows(self):
        now = collectors.iso_epoch('2026-12-12T05:00:00Z')
        exact = collectors.iso_epoch('2026-12-12T07:15:00Z')
        week = collectors.iso_epoch('2026-12-17T13:00:00Z')
        claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 11, 'resets_at': exact}}}),
                        now - 3600)
        live = collectors.Claude(self.state, command=self.fake_claude(SESSION_PROGRESS + '\n' + WEEK_PROGRESS))
        provider = live.collect(now)
        self.assertIsNone(provider['note'])
        self.assertEqual(provider['windows'], [
            {'label': '5h', 'used': 11, 'resets_at': exact, 'captured_at': now},
            {'label': '7d', 'used': 22, 'resets_at': week, 'captured_at': now}])

        for text, stamp, expected in [(SESSION_PROGRESS, now + 60, [now + 60, now]),
                                      (WEEK_PROGRESS, now + 120, [now + 60, now + 120])]:
            live.command = self.fake_claude(text)
            provider = live.collect(stamp, force=True)
            self.assertIsNone(provider['note'])
            self.assertEqual([w['captured_at'] for w in provider['windows']], expected)

    def test_newer_statusline_wins_and_cache(self):
        live = collectors.Claude(self.state, command=self.fake_claude(USAGE_TEXT))
        live.collect(NOW)
        claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 20}}}), NOW + 30)
        provider = live.collect(NOW + 60)  # cached live read is older than the status line
        self.assertEqual((provider['captured_at'], provider['windows'][0]['used']), (NOW + 30, 20))
        self.assertEqual(live.collect(NOW + 200)['captured_at'], NOW + 200)

    def test_stale_redraw_does_not_beat_live_read(self):
        live = collectors.Claude(self.state, command=self.fake_claude(USAGE_TEXT))
        resets = live.collect(NOW)['windows'][0]['resets_at']  # live: 5h 16%
        claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 9}}}), NOW + 10)
        self.assertEqual(live.collect(NOW + 15)['windows'][0]['used'], 16)
        claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 10, 'resets_at': resets + 30}}}),
                        NOW + 30)
        provider = live.collect(NOW + 60)
        self.assertEqual((provider['windows'][0]['used'], provider['captured_at']), (16.0, NOW))
        claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 4, 'resets_at': resets + 5 * 3600}}}),
                        NOW + 90)
        self.assertEqual(live.collect(NOW + 120)['windows'][0]['used'], 4)  # a later window wins

    def test_no_reset_redraw_can_take_over_when_live_read_expires(self):
        live = collectors.Claude(self.state, command=['fake-claude'])
        with mock.patch.object(live, 'run', side_effect=[
                ([{'label': '5h', 'used': 45, 'resets_at': None}], None),
                (None, 'live read failed')]):
            self.assertEqual(live.collect(NOW)['windows'][0]['used'], 45)
            claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 20}}}), NOW + 5)
            self.assertEqual(live.collect(NOW + 10)['windows'][0]['used'], 45)
            self.assertEqual(live.collect(NOW + live.live_every)['windows'][0]['used'], 20)

    def test_partial_live_read_keeps_weekly_age_until_confirmed(self):
        reset = NOW + 86400
        claude_tee.save(json.dumps({'rate_limits': {'seven_day': {'used_percentage': 96.4, 'resets_at': reset}}}),
                        NOW - 2 * 86400)
        live = collectors.Claude(self.state, command=['fake-claude'])
        short = {'label': '5h', 'used': 11, 'resets_at': NOW + 1800}
        weekly = {'label': '7d', 'used': 96, 'resets_at': reset}
        with mock.patch.object(live, 'run', side_effect=[([short], None), ([short, weekly], None), ([short], None)]):
            provider = live.collect(NOW)
            self.assertEqual(notify.line(provider, NOW), 'CC: 5h 11% ↻30m · 7d 96%⚠ ↻1d (2d old)')
            provider = live.collect(NOW + 60, force=True)
            self.assertNotIn('old)', notify.line(provider, NOW + 60))
            self.assertEqual([w['captured_at'] for w in provider['windows']], [NOW + 60, NOW + 60])
            provider = live.collect(NOW + 120, force=True)
            self.assertEqual([w['captured_at'] for w in provider['windows']], [NOW + 120, NOW + 60])

    def save_weekly(self, used, resets_at, now):
        claude_tee.save(json.dumps({'rate_limits': {'seven_day': {'used_percentage': used, 'resets_at': resets_at}}}), now)

    def weekly(self, provider):
        window = next(w for w in provider['windows'] if w['label'] == '7d')
        return window['used'], window['resets_at'], window['captured_at']

    def polls(self, *answers):
        """A collector whose /usage answers are lists of (label, used, resets_at), or None for a failure."""
        live = collectors.Claude(self.state, command=['fake-claude'])
        results = [(None, 'live read failed') if answer is None else
                   ([dict(zip(('label', 'used', 'resets_at'), window)) for window in answer], None) for answer in answers]
        patcher = mock.patch.object(live, 'run', side_effect=results)
        patcher.start()
        self.addCleanup(patcher.stop)
        return live

    def stored(self, name):
        return read_json(os.path.join(self.state, name))

    def test_newer_live_drop_beats_older_statusline_and_is_kept_apart(self):
        now = collectors.iso_epoch('2026-12-22T19:52:00Z')
        reset = collectors.iso_epoch('2026-12-24T13:00:00Z')
        self.save_weekly(100, reset, now - 8000)
        before = self.stored('claude.json')
        live = collectors.Claude(self.state, command=self.fake_claude(
            'Current week (all models): 8% used · day 6 of 7 · resets Dec 24, 1pm (UTC)'))
        provider = live.collect(now)
        self.assertEqual(self.weekly(provider), (8, reset, now))
        self.assertEqual(notify.render([provider], now), ('CC ?/8', 'CC: 5h ? · 7d 8% ↻1d17h'))
        self.assertEqual(set(provider['windows'][1]), {'label', 'used', 'resets_at', 'captured_at'})
        self.assertEqual(self.stored('claude.json'), before)
        self.assertEqual(self.stored('claude-live.json'), {'7d': {
            'used': 8, 'resets_at': reset, 'reset_hour': reset, 'captured_at': now, 'dropped_from': 100}})
        self.assertEqual(os.stat(os.path.join(self.state, 'claude-live.json')).st_mode & 0o777, 0o600)

    def test_idle_redraws_and_failed_poll_keep_the_live_drop(self):
        reset = NOW + 86400
        self.save_weekly(100, reset, NOW - 8000)
        live = collectors.Claude(self.state, command=['fake-claude'])
        with mock.patch.object(live, 'run', side_effect=[
                ([{'label': '7d', 'used': 8, 'resets_at': reset}], None), (None, 'live read failed')]):
            live.collect(NOW)
            for used, resets_at in ((100, reset), (100, reset + 1), (50, reset)):
                with self.subTest(used=used, resets_at=resets_at):
                    self.save_weekly(used, resets_at, NOW + 30)
                    self.assertEqual(self.weekly(live.collect(NOW + 31)), (8, reset, NOW))
            provider = live.collect(NOW + live.live_every)
            self.assertEqual((self.weekly(provider), provider['note']), ((8, reset, NOW), 'live read failed'))

    def test_newer_live_read_decides_the_reset(self):
        reset = NOW + 86400
        for used, resets_at, expected in ((8, None, None), (45, None, reset), (8, reset - 7200, reset - 7200)):
            with self.subTest(used=used, resets_at=resets_at):
                self.save_raw({'used_percentage': 40, 'resets_at': reset, 'captured_at': NOW - 60})
                live = collectors.Claude(self.state, command=['fake-claude'])
                with mock.patch.object(live, 'run', return_value=(
                        [{'label': '7d', 'used': used, 'resets_at': resets_at}], None)):
                    self.assertEqual(self.weekly(live.collect(NOW)), (used, expected, NOW))

    def save_raw(self, seven_day):
        with open(os.path.join(self.state, 'claude.json'), 'w') as handle:
            json.dump({'seven_day': seven_day, 'captured_at': NOW - 60}, handle)

    def test_drop_survives_restart_and_redraws(self):
        reset = NOW + 86400
        cases = {  # high saved by the status line, live reads, redraws (used, reset), shown after a restart
            'idle': ((100, reset), [(8, reset)], [(100, reset), (100, reset + 1), (50, reset)], (8, reset)),
            'reset two hours earlier': ((100, reset), [(8, reset - 7200)], [(100, reset)], (8, reset - 7200)),
            'stale equal redraw': ((100, reset), [(8, None)], [(8, NOW - 7200), (100, reset)], (8, None)),
            'no reset known': ((100, None), [(8, None)], [(8, NOW - 7200), (50, None), (100, reset)], (8, None)),
            'high only seen live': ((90, reset), [(95, reset), (8, reset)], [(95, reset)], (8, reset)),
            'high only seen live, no reset text': ((5, reset), [(95, reset), (8, None)], [(95, reset)], (8, None)),
            'above the old high': ((90, reset), [(95, reset), (8, reset)], [(96, reset)], (96, reset)),
            'next window': ((100, reset), [(8, reset)], [(3, reset + 7 * 86400)], (3, reset + 7 * 86400))}
        for name, ((used, resets_at), reads, redraws, expected) in cases.items():
            with self.subTest(name):
                if os.path.exists(os.path.join(self.state, 'claude-live.json')):
                    os.unlink(os.path.join(self.state, 'claude-live.json'))
                self.save_raw({'used_percentage': used, 'resets_at': resets_at, 'captured_at': NOW - 8000})
                live = self.polls(*[[('7d', *read)] for read in reads], None)
                for step in range(len(reads)):
                    live.collect(NOW + step, force=True)
                restarted = self.polls(None)
                for step, (used, resets_at) in enumerate(redraws):
                    self.save_weekly(used, resets_at, NOW + 10 + step)
                for collector in (live, restarted):
                    provider = collector.collect(NOW + 60, force=True)
                    self.assertEqual((self.weekly(provider)[:2], provider['note']), (expected, 'live read failed'))

    def test_old_high_does_not_hold_back_the_next_window(self):
        noon = collectors.iso_epoch('2026-12-22T12:00:00Z')
        evening = noon + 6 * 3600
        for name, saved_reset, text in (('no reset', None, '8% used'),
                                        ('12:59:59', noon + 3599, '8% used · resets 1pm (UTC)')):
            with self.subTest(name):
                for file in ('claude.json', 'claude-live.json'):
                    if os.path.exists(os.path.join(self.state, file)):
                        os.unlink(os.path.join(self.state, file))

                def redraw(used, resets_at, now):
                    claude_tee.save(json.dumps({'rate_limits': {'five_hour': {
                        'used_percentage': used, 'resets_at': resets_at}}}), now)
                live = collectors.Claude(self.state, command=['fake-claude'])
                answers = [(collectors.claude_usage_windows('Current session: ' + line, at), None) for line, at in (
                    (text, noon), ('1% used · resets 6pm (UTC)', noon + 4000))] + [(None, 'failed')] * 2
                with mock.patch.object(live, 'run', side_effect=answers):
                    redraw(100, saved_reset, noon - 60)
                    self.assertEqual(live.collect(noon)['windows'][0]['used'], 8)
                    self.assertEqual(live.collect(noon + 4000)['windows'][0]['used'], 1)
                    for step, used in enumerate((20, 100), 1):
                        redraw(used, evening, noon + 4000 + 200 * step)
                        self.assertEqual(live.collect(noon + 4001 + 200 * step)['windows'][0]['used'], used)

    def test_partial_polls_keep_the_other_window_and_the_old_high(self):
        reset = NOW + 86400
        self.save_weekly(100, reset, NOW - 60)
        live = self.polls([('7d', 20, reset)], [('5h', 5, NOW + 9000)], [('7d', 30, reset)], [('7d', 100, reset)])
        for step, expected in enumerate(((20, 100), (20, 100), (30, 100), (100, None))):
            live.collect(NOW + step, force=True)
            window = self.stored('claude-live.json')['7d']
            self.assertEqual((window['used'], window.get('dropped_from')), expected)
        self.assertEqual(self.stored('claude-live.json')['5h']['used'], 5)

    def test_overlapping_polls_keep_the_newer_read(self):
        reset = NOW + 86400
        live, status = self.polls(), self.polls([('7d', 9, reset)])

        def slow(command, now):
            status.collect(now + 15)  # `ai-usages status` starts later and finishes first
            return [{'label': '7d', 'used': 30, 'resets_at': reset}, {'label': '5h', 'used': 5, 'resets_at': None}], None
        with mock.patch.object(live, 'run', side_effect=slow):
            provider = live.collect(NOW)
        self.assertEqual(self.weekly(provider), (9, reset, NOW + 15))
        self.assertEqual({label: w['used'] for label, w in self.stored('claude-live.json').items()}, {'7d': 9, '5h': 5})

    def test_live_file_is_ignored_when_invalid_or_not_refreshable(self):
        reset, path = NOW + 86400, os.path.join(self.state, 'claude-live.json')
        self.save_raw({'used_percentage': 40, 'resets_at': reset, 'captured_at': NOW - 60})
        good = {'used': 8, 'resets_at': reset, 'captured_at': NOW - 30}

        def shown(record, **options):
            with open(path, 'w') as handle:
                handle.write(record if isinstance(record, str) else json.dumps(record))
            live = collectors.Claude(self.state, **dict({'command': ['fake-claude']}, **options))
            with mock.patch.object(live, 'run', return_value=(None, 'failed')):
                return self.weekly(live.collect(NOW))[0]
        self.assertEqual(shown({'7d': good}), 8)
        for record in ('', '[]', {'7d': 8}, {'7d': dict(good, used='8')}, {'7d': dict(good, captured_at=None)},
                       {'7d': dict(good, captured_at=NOW + 60)}, '{"7d": {"used": NaN, "captured_at": 1}}'):
            with self.subTest(record=record):
                self.assertEqual(shown(record), 40)
        self.assertEqual(shown({'7d': dict(good, resets_at='x', dropped_from='y')}), 8)
        self.assertEqual(shown({'7d': good}, live_every=0), 40)
        with mock.patch.object(collectors, 'tool', return_value=None):
            self.assertEqual(shown({'7d': good}, command=None), 40)

    def test_unwritable_live_file_keeps_the_read_in_memory(self):
        reset = NOW + 86400
        self.save_weekly(100, reset, NOW - 60)
        live = self.polls([('7d', 8, reset)], None)
        with mock.patch.object(collectors, 'write_json', side_effect=PermissionError):
            live.collect(NOW)
        self.assertEqual(self.weekly(live.collect(NOW + 200)), (8, reset, NOW))

    def test_records_with_guard_fields_are_read_and_cleaned(self):
        self.save_raw({'used_percentage': 8, 'resets_at': NOW + 86400, 'captured_at': NOW, 'dropped_from': 100,
                       'guard_until': NOW + 86400, 'pending': 40, 'pending_at': NOW})
        self.save_weekly(50, NOW + 86400, NOW + 1)
        self.assertEqual(self.stored('claude.json')['seven_day'],
                         {'used_percentage': 50, 'captured_at': NOW + 1, 'resets_at': NOW + 86400})

    def merged(self, saved, live, later=0):
        """Merge (used, reset, captured) of the status line with a parsed /usage line read at NOON."""
        noon = collectors.iso_epoch('2026-12-24T12:00:20Z')
        used, reset, captured = saved
        saved = {'used': used, 'resets_at': None if reset is None else noon + reset, 'captured_at': noon + captured,
                 'reset_captured_at': noon + captured}
        live = dict(collectors.claude_usage_windows('Current session: ' + live, noon)[0], captured_at=noon)
        kept = collectors.merge_claude_usage(saved, live, noon + later, 180, 5 * 3600)
        return kept['used'], None if kept['resets_at'] is None else kept['resets_at'] - noon

    def test_decimals_missing_from_live_usage_are_not_a_drop(self):
        for saved, live, expected in (
                ((96.4, 86400, -10), '96% used', (96.4, 86400)),
                ((79.6, 3700, -10), '79% used · resets 1:02pm (UTC)', (79.6, 3700)),
                ((79.6, 3700, 10), '79% used · resets 1:02pm (UTC)', (79.6, 3700)),
                ((79.6, None, -10), '79% used', (79.6, None)),
                ((80, 86400, -10), '79% used', (79, None)),
                ((79.6, 86400, -10), '79.1% used', (79.1, None)),
                ((100, 86400, -10), '8% used', (8, None))):
            with self.subTest(saved=saved, live=live):
                self.assertEqual(self.merged(saved, live), expected)

    def test_live_reset_is_judged_at_the_poll(self):
        for name, saved, live, later, expected in (
                ('finished window', (2, 18000, -10), '95% used · resets 12:00pm (UTC)', 0, (2, 18000)),
                ('active earlier reset', (90, 18000, -10), '8% used · resets 2:00pm (UTC)', 0, (8, 7180)),
                ('expired since the poll', (90, 18000, -10), '8% used · resets 12:30pm (UTC)', 3600, (8, 1780)),
                ('hour alone proves nothing', (2, 18000, -10), '95% used · resets 12pm (UTC)', 0, (95, None)),
                ('the late hour is over', (2, 18000, -10), '95% used · resets 12pm (UTC)', 3640, (2, 18000)),
                ('12:59:59 before', (40, 3579, -10), '45% used · resets 1pm (UTC)', 0, (45, 3579)),
                ('12:59:59 after', (40, 3579, -10), '45% used · resets 1pm (UTC)', 3640, (45, 3579)),
                ('12:58 is another time', (40, 3460, -10), '45% used · resets 1pm (UTC)', 3640, (45, None)),
                ('12:59:59 with a drop', (40, 3579, -10), '8% used · resets 1pm (UTC)', 3640, (8, 3579)),
                ('corrected', (40, 7180, -10), '40% used · resets 2:20pm (UTC)', 0, (40, 8380))):
            with self.subTest(name):
                self.assertEqual(self.merged(saved, live, later), expected)

    def test_live_failure_keeps_statusline_with_note(self):
        claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 20}}}), NOW)
        provider = collectors.Claude(self.state, command=self.fake_claude('error', code=1)).collect(NOW + 5)
        self.assertEqual(provider['windows'][0]['used'], 20)
        self.assertIn('exit 1', provider['note'])
        empty = collectors.Claude(os.path.join(self.tmp.name, 'none'), command=self.fake_claude('', code=1))
        os.makedirs(empty.state)
        self.assertIn('exit 1', empty.collect(NOW)['note'])


class ClaudeCollectorTest(TempState):
    def test_missing_file_is_unknown_not_zero(self):
        provider = collectors.claude(self.state)
        self.assertEqual(provider['windows'], [])
        self.assertIn('no data', provider['note'])

    def test_reads_saved_values(self):
        claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 34}}}), NOW)
        provider = collectors.claude(self.state)
        self.assertEqual(provider['captured_at'], NOW)
        self.assertEqual(provider['windows'][0], {'label': '5h', 'used': 34, 'resets_at': None})
        self.assertEqual(provider['windows'][1]['used'], None)


class CodexTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.codex = collectors.Codex(self.home, live_every=0)

    def day_dir(self, days_ago=0):
        day = time.localtime(NOW - days_ago * 86400)
        path = os.path.join(self.home, 'sessions', time.strftime('%Y/%m/%d', day))
        os.makedirs(path, exist_ok=True)
        return path

    def write(self, path, text, mode='w'):
        with open(path, mode) as handle:
            handle.write(text)

    def test_captured_at_is_event_time_and_noise_ignored(self):
        path = os.path.join(self.day_dir(), 'rollout-a.jsonl')
        filler = json.dumps({'timestamp': '2026-12-06T08:00:00Z', 'payload': {'type': 'message', 'text': 'x' * 200}}) + '\n'
        self.write(path, codex_line('2026-11-18T18:59:40.331Z', prompt='SECRET PROMPT') + filler * 2000)
        provider = self.codex.collect(NOW)
        self.assertEqual(provider['captured_at'], collectors.iso_epoch('2026-11-18T18:59:40.331Z'))
        self.assertEqual([(w['label'], w['used']) for w in provider['windows']], [('5h', 7.0), ('7d', 98.0)])
        self.assertNotIn('SECRET', json.dumps(provider))

    def test_appended_lines_and_partial_last_line(self):
        path = os.path.join(self.day_dir(), 'rollout-a.jsonl')
        self.write(path, codex_line('2026-12-06T08:00:00Z', primary=10))
        self.assertEqual(self.codex.collect(NOW)['windows'][0]['used'], 10)
        newer = codex_line('2026-12-06T08:05:00Z', primary=20)
        self.write(path, newer[:40], 'a')
        self.assertEqual(self.codex.collect(NOW)['windows'][0]['used'], 10)
        self.write(path, newer[40:], 'a')
        self.assertEqual(self.codex.collect(NOW)['windows'][0]['used'], 20)

    def test_new_session_without_usage_keeps_snapshot(self):
        self.write(os.path.join(self.day_dir(1), 'rollout-a.jsonl'), codex_line('2026-12-05T08:00:00Z', primary=33))
        self.codex.collect(NOW)
        self.write(os.path.join(self.day_dir(), 'rollout-b.jsonl'), json.dumps({'timestamp': '2026-12-06T09:00:00Z'}) + '\n')
        self.assertEqual(self.codex.collect(NOW)['windows'][0]['used'], 33)

    def test_concurrent_sessions_newest_event_wins(self):
        self.write(os.path.join(self.day_dir(), 'rollout-a.jsonl'), codex_line('2026-12-06T09:00:00Z', primary=50))
        self.write(os.path.join(self.day_dir(2), 'rollout-b.jsonl'), codex_line('2026-12-06T08:00:00Z', primary=40))
        self.assertEqual(self.codex.collect(NOW)['windows'][0]['used'], 50)

    def test_cold_start_falls_back_to_archived(self):
        archived = os.path.join(self.home, 'archived_sessions')
        os.makedirs(archived)
        self.write(os.path.join(archived, 'rollout-old.jsonl'), codex_line('2026-10-01T08:00:00Z', primary=5))
        provider = self.codex.collect(NOW)
        self.assertEqual(provider['windows'][0]['used'], 5)
        self.assertLess(provider['captured_at'], NOW - 60 * 86400)

    def test_prefers_codex_limit_id(self):
        path = os.path.join(self.day_dir(), 'rollout-a.jsonl')
        self.write(path, codex_line('2026-12-06T08:00:00Z', primary=11)
                   + codex_line('2026-12-06T09:00:00Z', primary=99, limit_id='other'))
        self.assertEqual(self.codex.collect(NOW)['windows'][0]['used'], 11)

    def test_no_logs_reports_no_data(self):
        with mock.patch.object(collectors, 'tool', return_value='/bin/codex'):
            provider = self.codex.collect(NOW)
        self.assertEqual(provider['windows'], [])
        self.assertIn('no data', provider['note'])

    def test_newest_main_bucket_event_wins(self):
        self.write(os.path.join(self.day_dir(), 'rollout-a.jsonl'), codex_line('2026-12-06T08:00:00Z', primary=11))
        self.write(os.path.join(self.day_dir(), 'rollout-b.jsonl'),
                   codex_line('2026-12-06T09:00:00Z', primary=22, limit_id=None))
        self.assertEqual(self.codex.collect(NOW)['windows'][0]['used'], 22)

    def test_main_bucket_without_id_beats_newer_other_bucket(self):
        self.write(os.path.join(self.day_dir(), 'rollout-a.jsonl'),
                   codex_line('2026-12-06T08:00:00Z', primary=11, limit_id=None)
                   + codex_line('2026-12-06T09:00:00Z', primary=99, limit_id='other'))
        self.assertEqual(self.codex.collect(NOW)['windows'][0]['used'], 11)


LIVE_RESULT = {
    'accountId': 'acct-secret',
    'rateLimits': {'limitId': 'codex', 'primary': {'usedPercent': 0, 'windowDurationMins': 300, 'resetsAt': int(NOW) + 7200},
                   'secondary': {'usedPercent': 27, 'windowDurationMins': 10080, 'resetsAt': int(NOW) + 3 * 86400}},
    'rateLimitsByLimitId': {'codex': {'limitId': 'codex',
                                      'primary': {'usedPercent': 0, 'windowDurationMins': 300, 'resetsAt': int(NOW) + 7200},
                                      'secondary': {'usedPercent': 27, 'windowDurationMins': 10080,
                                                    'resetsAt': int(NOW) + 3 * 86400}}},
}


class CodexLiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        day = os.path.join(self.tmp.name, 'sessions', time.strftime('%Y/%m/%d', time.localtime(NOW)))
        os.makedirs(day)
        with open(os.path.join(day, 'rollout-a.jsonl'), 'w') as handle:
            handle.write(codex_line('2026-12-04T08:00:00Z', primary=90, secondary=20))

    def test_live_read_beats_old_log(self):
        live = mock.Mock(return_value=(LIVE_RESULT, None))
        provider = collectors.Codex(self.tmp.name, live=live).collect(NOW)
        self.assertEqual(provider['captured_at'], NOW)
        self.assertEqual([(w['label'], w['used']) for w in provider['windows']], [('5h', 0), ('7d', 27)])
        self.assertNotIn('acct-secret', json.dumps(provider))

    def test_newer_log_beats_older_live_read_and_cache(self):
        live = mock.Mock(return_value=(LIVE_RESULT, None))
        codex = collectors.Codex(self.tmp.name, live=live, live_every=180)
        self.assertEqual(codex.collect(NOW - 120)['windows'][0]['used'], 0)  # live read at NOW - 120
        day = os.path.join(self.tmp.name, 'sessions', time.strftime('%Y/%m/%d', time.localtime(NOW)))
        stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(NOW - 60))
        with open(os.path.join(day, 'rollout-b.jsonl'), 'w') as handle:
            handle.write(codex_line(stamp, primary=55))
        provider = codex.collect(NOW)  # within the 180 s cache: no second live read
        self.assertEqual((provider['captured_at'], provider['windows'][0]['used']), (NOW - 60, 55))
        self.assertEqual(live.call_count, 1)
        codex.collect(NOW + 1, force=True)
        self.assertEqual(live.call_count, 2)

    def test_live_failure_falls_back_to_logs_with_note(self):
        live = mock.Mock(return_value=(None, 'codex app-server gave no rate limits'))
        provider = collectors.Codex(self.tmp.name, live=live).collect(NOW)
        self.assertEqual(provider['windows'][0]['used'], 90)
        self.assertIn('no rate limits', provider['note'])

    def test_live_failure_without_logs_shows_the_error(self):
        empty = os.path.join(self.tmp.name, 'empty')
        os.makedirs(empty)
        live = mock.Mock(return_value=(None, 'codex app-server gave no rate limits'))
        provider = collectors.Codex(empty, live=live).collect(NOW)
        self.assertEqual((provider['windows'], provider['note']), ([], 'codex app-server gave no rate limits'))

    def fake_server(self, replies):
        """A server that reads the three requests, then writes `replies` (bytes) in ONE write and stays up."""
        return [sys.executable, '-c', ("import sys, time\n"
                                       "for _ in range(3): sys.stdin.buffer.readline()\n"
                                       "sys.stdout.buffer.write(%r); sys.stdout.buffer.flush()\n"
                                       "time.sleep(30)\n") % (replies,)]

    def test_rpc_against_fake_server(self):
        # initialize's reply, a notification and the rate-limit reply arrive together
        replies = b''.join(json.dumps(m).encode() + b'\n' for m in (
            {'id': 0, 'result': {}}, {'method': 'remoteControl/status/changed', 'params': {}},
            {'id': 1, 'result': LIVE_RESULT}))
        start = time.monotonic()
        result, error = collectors.codex_rate_limits(self.fake_server(replies), timeout=10)
        self.assertIsNone(error)
        self.assertEqual(result['rateLimits']['secondary']['usedPercent'], 27)
        self.assertLess(time.monotonic() - start, 5)
        garbled = b'\xff\xfe\n' + json.dumps({'id': 1, 'result': LIVE_RESULT}).encode() + b'\n'
        self.assertIsNone(collectors.codex_rate_limits(self.fake_server(garbled), timeout=10)[1])
        start = time.monotonic()
        self.assertEqual(collectors.codex_rate_limits(self.fake_server(b'{"id": 1, "res'), timeout=1),
                         (None, 'codex app-server gave no rate limits'))
        self.assertLess(time.monotonic() - start, 5)
        silent = [sys.executable, '-c', 'import time; time.sleep(30)']
        start = time.monotonic()
        self.assertEqual(collectors.codex_rate_limits(silent, timeout=1),
                         (None, 'codex app-server gave no rate limits'))
        self.assertLess(time.monotonic() - start, 8)
        self.assertIn('failed', collectors.codex_rate_limits(['/nonexistent/codex'])[1])


AGY_OUTPUT = (
    'Gemini Models\tWeekly Limit Remaining\t100%\t2026-12-13T07:03:50Z\n'
    'Gemini Models\tFive Hour Limit Remaining\t98%\t2026-12-06T12:03:50Z\n'
    'Claude and GPT models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z\n'
    'Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z\n')


class AntigravityTest(unittest.TestCase):
    def test_parses_remaining_into_used(self):
        (gemini,) = collectors.agy_windows(AGY_OUTPUT)
        self.assertEqual(gemini['name'], 'AGY')
        self.assertEqual([(w['label'], w['used']) for w in gemini['windows']], [('5h', 2.0), ('7d', 0.0)])
        self.assertEqual(gemini['windows'][0]['resets_at'], collectors.iso_epoch('2026-12-06T12:03:50Z'))
        no_reset = collectors.agy_windows('Gemini Models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z\n')
        self.assertEqual(no_reset[0]['windows'][0]['resets_at'], None)
        self.assertEqual(collectors.agy_windows('Claude and GPT models\tWeekly Limit Remaining\t90%\t2026-12-13T07:03:50Z\n'), [])

    def test_failure_keeps_last_good_and_notes_error(self):
        agy = collectors.Antigravity(every=1, command=['fake-agy'])
        with mock.patch.object(agy, 'run', return_value=(collectors.agy_windows(AGY_OUTPUT), None)):
            self.assertEqual(agy.collect(NOW)[0]['captured_at'], NOW)
        with mock.patch.object(agy, 'run', return_value=(None, 'agy failed: TimeoutExpired')):
            providers = agy.collect(NOW + 10)
        self.assertEqual(providers[0]['captured_at'], NOW)
        self.assertIn('TimeoutExpired', providers[0]['note'])

    def test_caches_between_calls(self):
        agy = collectors.Antigravity(every=180, command=['fake-agy'])
        with mock.patch.object(agy, 'run', return_value=(collectors.agy_windows(AGY_OUTPUT), None)) as run:
            agy.collect(NOW)
            agy.collect(NOW + 60)
            agy.collect(NOW + 200)
            agy.collect(NOW + 210, force=True)
        self.assertEqual(run.call_count, 3)

    def test_unusable_output(self):
        agy = collectors.Antigravity(command=[sys.executable, '-c', 'print("hello")'])
        providers = agy.collect(NOW)
        self.assertEqual(providers[0]['windows'], [])
        self.assertIn('no usage', providers[0]['note'])


class AntigravityStatuslineTest(TempState):
    def write_statusline(self, captured_at):
        with open(os.path.join(self.state, 'agy-statusline.json'), 'w') as handle:
            json.dump({'captured_at': captured_at, 'quota': {
                '3p-5h': {'remaining_fraction': 0.1, 'reset_in_seconds': 50},
                'gemini-weekly': {'remaining_fraction': 0.75, 'reset_in_seconds': 0},
                'gemini-5h': {'remaining_fraction': 0.9, 'reset_in_seconds': 600}}}, handle)

    def agy(self):
        agy = collectors.Antigravity(every=180, state=self.state, command=['fake-agy'])
        run = self.enterContext(mock.patch.object(agy, 'run', return_value=(collectors.agy_windows(AGY_OUTPUT), None)))
        return agy, run

    def test_idle_schedule_caps_and_force_preserves_backoff(self):
        agy, run = self.agy()
        calls = []
        for offset in range(0, 6301, 30):
            count = run.call_count
            agy.collect(NOW + offset, force=offset == 0)
            if run.call_count > count:
                calls.append(offset)
        self.assertEqual(calls, [0, 180, 540, 1260, 2700, 4500, 6300])
        agy.collect(NOW + 6310, force=True)
        agy.collect(NOW + 8109)
        self.assertEqual(run.call_count, 8)
        agy.collect(NOW + 8110)
        self.assertEqual(run.call_count, 9)

    def test_backoff_is_local_to_agy_and_respects_long_intervals(self):
        agy, run = self.agy()
        grok = collectors.Grok(self.state, every=180, command=['fake-grok'])
        with mock.patch.object(grok, 'run', return_value=(None, 'unavailable')) as other:
            for offset in range(0, 901, 180):
                agy.collect(NOW + offset)
                grok.collect(NOW + offset)
            self.assertEqual((run.call_count, other.call_count), (3, 6))

        slow, probes = self.agy()
        slow.every = 3600
        for offset in (0, 1800, 3600, 5400, 7200):
            slow.collect(NOW + offset)
        self.assertEqual(probes.call_count, 3)

    def test_active_statusline_cancels_idle_delay_then_polling_resumes(self):
        agy, run = self.agy()
        for offset in (0, 180, 540):
            agy.collect(NOW + offset)
        for offset in (570, 690, 810):
            self.write_statusline(NOW + offset)
            reading, = agy.collect(NOW + offset)
            self.assertEqual(reading['captured_at'], NOW + offset)
        agy.collect(NOW + 990)
        self.assertEqual(run.call_count, 3)
        agy.collect(NOW + 991)
        agy.collect(NOW + 1171)
        self.assertEqual(run.call_count, 5)

    def test_failures_back_off_and_keep_age_or_unknown(self):
        agy, run = self.agy()
        run.return_value = None, 'agy failed: TimeoutExpired'
        for offset in (0, 180, 360):
            provider, = agy.collect(NOW + offset)
            self.assertIn('AGY ?', notify.headline(provider, NOW + offset))
            self.assertIn('TimeoutExpired', provider['note'])
        self.assertEqual(run.call_count, 2)
        run.return_value = collectors.agy_windows(AGY_OUTPUT), None
        agy.collect(NOW + 400, force=True)
        run.return_value = None, 'agy failed: TimeoutExpired'
        provider, = agy.collect(NOW + 760)
        self.assertEqual(run.call_count, 4)
        self.assertEqual(provider['captured_at'], NOW + 400)
        self.assertIn('(6m old)', notify.line(provider, NOW + 760))
        self.assertIn('TimeoutExpired', provider['note'])

    def test_usage_probe_cannot_publish_its_own_statusline(self):
        hook = os.path.join(ROOT, 'src', 'ai_usages', 'agy_statusline.py')
        payload = json.dumps({'quota': {'gemini-weekly': {'remaining_fraction': 0.5}}})
        # Run the real hook as a child of a synthetic agy /usage process.
        script = (f'import subprocess, sys\n'
                  f'subprocess.run([sys.executable, "-I", "-B", {hook!r}], input={payload!r}, '
                  f'text=True, check=True, stdout=subprocess.DEVNULL)\nprint({AGY_OUTPUT!r})')
        agy = collectors.Antigravity(state=self.state, command=[sys.executable, '-B', '-c', script])
        path = os.path.join(self.state, 'agy-statusline.json')
        self.write_statusline(NOW - 600)
        before = read(path)
        reading, = agy.collect(NOW)
        self.assertEqual(reading['windows'][0]['used'], 2)
        self.assertEqual(read(path), before)
        subprocess.run([sys.executable, '-I', '-B', hook], input=payload, text=True, check=True,
                       stdout=subprocess.DEVNULL)
        self.assertNotEqual(read(path), before)

    def test_fresh_statusline_skips_agy(self):
        self.write_statusline(NOW - 30)
        agy, run = self.agy()
        (provider,) = agy.collect(NOW)
        run.assert_not_called()
        self.assertEqual(provider['captured_at'], NOW - 30)
        self.assertEqual([(w['label'], round(w['used']), w['resets_at']) for w in provider['windows']],
                         [('5h', 10, NOW - 30 + 600), ('7d', 25, None)])

    def test_stale_statusline_or_force_runs_agy(self):
        self.write_statusline(NOW - 600)
        agy, run = self.agy()
        self.assertEqual(agy.collect(NOW)[0]['captured_at'], NOW)
        self.write_statusline(NOW + 5)
        agy.collect(NOW + 10, force=True)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(agy.collect(NOW + 20)[0]['captured_at'], NOW + 10)  # the forced run is newer
        self.write_statusline(NOW + 30)
        self.assertEqual(agy.collect(NOW + 40)[0]['captured_at'], NOW + 30)
        self.assertEqual(run.call_count, 2)

    def test_no_statusline_file_runs_agy(self):
        agy, run = self.agy()
        agy.collect(NOW)
        run.assert_called_once()

    def test_statusline_written_during_the_poll_is_used(self):
        self.write_statusline(NOW + 5)  # saved while Claude and Codex were being read
        agy, run = self.agy()
        self.assertEqual(agy.collect(NOW)[0]['captured_at'], NOW + 5)
        run.assert_not_called()

    def test_poll_interval_zero_never_runs_agy(self):
        agy, run = self.agy()
        agy.every = 0
        self.assertIn('no data yet', agy.collect(NOW, force=True)[0]['note'])
        self.write_statusline(NOW - 600)
        self.assertEqual(agy.collect(NOW, force=True)[0]['captured_at'], NOW - 600)
        self.assertEqual(agy.collect(NOW + 30)[0]['captured_at'], NOW - 600)
        run.assert_not_called()


GROK_OUTPUT = {'status': 'ok', 'period': 'monthly', 'usedPercent': 12.25,
               'resetsAt': '2026-12-19T00:00:00Z', 'plan': 'acct-secret',
               'payAsYouGo': {'mode': 'billing-secret', 'usedCents': 125}, 'partialFailure': None}


class GrokTest(TempState):
    def test_normalizes_only_plan_usage(self):
        provider = collectors.grok_provider(GROK_OUTPUT, NOW)
        self.assertEqual(provider, {'id': 'grok', 'name': 'GB', 'captured_at': NOW, 'note': None,
                                    'windows': [{'label': '1mo', 'used': 12.25, 'resets_at': 1797638400}]})

    def test_optional_period_reset_and_partial_failure(self):
        data = dict(GROK_OUTPUT, period='private-period', usedPercent=0, resetsAt='invalid',
                    partialFailure={'error': 'private-detail'})
        provider = collectors.grok_provider(data, NOW)
        self.assertEqual(provider['windows'], [{'label': 'plan', 'used': 0, 'resets_at': None}])
        self.assertEqual(provider['note'], 'partial usage data')
        for period, label in (('weekly', '7d'), ('daily', '1d'), ([], 'plan'), ({}, 'plan')):
            with self.subTest(period=period):
                provider = collectors.grok_provider({'status': 'ok', 'period': period, 'usedPercent': 100}, NOW)
                self.assertEqual(provider['windows'], [{'label': label, 'used': 100, 'resets_at': None}])
        for value in (False, {}, [], ''):
            with self.subTest(partialFailure=value):
                self.assertIsNone(collectors.grok_provider(dict(GROK_OUTPUT, partialFailure=value), NOW)['note'])
        # A numeric reset is not guessed as seconds or milliseconds; the reading is kept.
        provider = collectors.grok_provider(dict(GROK_OUTPUT, resetsAt=1797638400), NOW)
        self.assertEqual(provider['windows'], [{'label': '1mo', 'used': 12.25, 'resets_at': None}])

    def test_keeps_usage_above_100_percent(self):
        for value in (100.5, 125):
            with self.subTest(value=value):
                provider = collectors.grok_provider(dict(GROK_OUTPUT, usedPercent=value, resetsAt=None), NOW)
                self.assertEqual(provider['windows'], [{'label': '1mo', 'used': value, 'resets_at': None}])
        self.assertEqual(notify.render([provider], NOW), ('GB 125⚠', 'GB: 1mo 125%⚠'))

    def test_rejects_unusable_usage(self):
        for value in (None, True, '12', -1, float('nan'), float('inf'), float('-inf')):
            with self.subTest(value=value):
                self.assertIsNone(collectors.grok_provider(dict(GROK_OUTPUT, usedPercent=value), NOW))
        for data in ([], {'status': 'ok'}, dict(GROK_OUTPUT, status='error')):
            with self.subTest(data=data):
                self.assertIsNone(collectors.grok_provider(data, NOW))

    def test_rejects_huge_integer_used_percent(self):
        huge = 10 ** 400  # passes known() but overflows a float
        self.assertIsNone(collectors.grok_provider(dict(GROK_OUTPUT, usedPercent=huge), NOW))
        stub = [sys.executable, '-I', '-B', '-c', f'print(\'{{"status": "ok", "usedPercent": {huge}}}\')']
        grok = collectors.Grok(self.state, command=stub)
        self.assertEqual(grok.run(stub, NOW), (None, 'grok usage gave no plan data'))

    def test_omits_missing_cli_and_uses_executable_local_fallback(self):
        executable = os.path.join(self.tmp.name, 'grok')
        with mock.patch.dict(os.environ, {'PATH': self.state}), \
                mock.patch.object(collectors.os.path, 'expanduser', return_value=executable):
            grok = collectors.Grok(self.state)
            self.assertIsNone(grok.collect(NOW, force=True))
            with open(executable, 'w') as script:
                script.write(f'#!{sys.executable}\nimport os, sys\n'
                             f'assert os.path.realpath(os.getcwd()) == {os.path.realpath(self.state)!r}\n'
                             'assert sys.argv[1:] == ["usage", "--json"]\n'
                             'assert sys.stdin.read() == ""\n'
                             f'print({json.dumps(GROK_OUTPUT)!r})\n')
            os.chmod(executable, 0o600)
            self.assertIsNone(grok.collect(NOW, force=True))
            os.chmod(executable, 0o700)
            self.assertEqual(grok.collect(NOW, force=True), collectors.grok_provider(GROK_OUTPUT, NOW))

    def test_poll_cadence_force_and_disabled_reads(self):
        grok = collectors.Grok(self.state, every=180, command=['fake-grok'])
        with mock.patch.object(grok, 'run', side_effect=lambda command, now:
                               (collectors.grok_provider(GROK_OUTPUT, now), None)) as run:
            self.assertEqual(grok.collect(NOW)['captured_at'], NOW)
            self.assertEqual(grok.collect(NOW + 179)['captured_at'], NOW)
            self.assertEqual(grok.collect(NOW + 180)['captured_at'], NOW + 180)
            self.assertEqual(grok.collect(NOW + 181, force=True)['captured_at'], NOW + 181)
            grok.every = 0
            self.assertEqual(grok.collect(NOW + 400, force=True)['captured_at'], NOW + 181)
        self.assertEqual(run.call_args_list, [mock.call(['fake-grok'], NOW), mock.call(['fake-grok'], NOW + 180),
                                             mock.call(['fake-grok'], NOW + 181)])

    def test_errors_show_unknown_until_success_and_keep_last_good(self):
        failure = (None, 'grok usage failed (exit 1)')
        reading = collectors.grok_provider(GROK_OUTPUT, NOW + 1)
        grok = collectors.Grok(self.state, every=1, command=['fake-grok'])
        with mock.patch.object(grok, 'run', side_effect=[failure, (reading, None), failure, (reading, None)]):
            title, line = notify.render([grok.collect(NOW)], NOW)
            self.assertEqual((title, line), ('GB ?', f'GB: {failure[1]}'))
            self.assertEqual(grok.collect(NOW + 1), reading)
            stale = grok.collect(NOW + 1000)
            self.assertEqual(stale, dict(reading, note=failure[1]))
            self.assertIn('(16m old)', notify.line(stale, NOW + 1000))
            self.assertEqual(grok.collect(NOW + 1001), reading)

    def test_cli_errors_have_generic_notes(self):
        for source, note, timeout in [('print("private-detail")', 'grok usage gave no plan data', 10),
                                      ('raise SystemExit("private-detail")', 'grok usage failed (exit 1)', 10),
                                      ('import time; time.sleep(10)', 'grok usage timed out', 1)]:
            with self.subTest(note=note):
                grok = collectors.Grok(self.state, command=[sys.executable, '-c', source], timeout=timeout)
                provider = grok.collect(NOW)
                self.assertEqual((provider['windows'], provider['note']), ([], note))

    def test_descendant_holding_stdout_does_not_delay_read(self):
        pid_path = os.path.join(self.state, 'stub-child.pid')
        stub = '''import subprocess, sys
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)'])
with open(sys.argv[1], 'w') as handle:
    handle.write(str(child.pid))
print(sys.argv[2])
'''
        grok = collectors.Grok(self.state, command=[sys.executable, '-c', stub, pid_path, json.dumps(GROK_OUTPUT)],
                               timeout=5)
        try:
            self.assertEqual(grok.collect(NOW), collectors.grok_provider(GROK_OUTPUT, NOW))
        finally:
            try:
                with open(pid_path) as handle:
                    os.kill(int(handle.read()), signal.SIGTERM)
            except (FileNotFoundError, ProcessLookupError):
                pass


class GrokFailureNoteTest(TempState):
    """A failed `grok usage` gets a fixed note chosen by its stderr; the stderr itself is never shown."""

    TIMED_OUT = "Error: Couldn't load usage: the operation timed out"

    def failing(self, stderr, code=1):
        return collectors.Grok(self.state, command=[
            sys.executable, '-I', '-B', '-c',
            'import sys; sys.stderr.buffer.write(sys.argv[1].encode("utf-8", "surrogateescape")); '
            'sys.exit(int(sys.argv[2]))', stderr, str(code)])

    def note(self, stderr, code=1):
        provider = self.failing(stderr, code).collect(NOW)
        self.assertEqual(provider['windows'], [])
        return provider['note']

    def test_each_category(self):
        cases = [
            (self.TIMED_OUT, 'grok usage timed out (exit 1)'),
            ('Error: error sending request: ETIMEDOUT', 'grok usage timed out (exit 1)'),
            ("`grok usage` can\u2019t show your plan's usage here yet. Run /usage inside grok instead.",
             'grok usage is not available for this plan'),
            ("`grok usage` can't show your plan's usage here yet.", 'grok usage is not available for this plan'),
            ('Error: Not logged in', 'grok usage needs sign-in (exit 1): run grok login'),
            ('You are not signed in. Run `grok login`.', 'grok usage needs sign-in (exit 1): run grok login'),
            ('Error: HTTP 401 Unauthorized', 'grok usage needs sign-in (exit 1): run grok login'),
            ('Error: Rate limit exceeded', 'grok usage rate-limited (exit 1)'),
            ('Error: status 429', 'grok usage rate-limited (exit 1)'),
            ('Error: error sending request for url', 'grok usage network error (exit 1)'),
            ('Error: connection refused', 'grok usage network error (exit 1)'),
            ('Error: DNS lookup failed', 'grok usage network error (exit 1)'),
            ('Error: 502 Bad Gateway', 'grok usage network error (exit 1)'),
            ('[grok-termux] update recovery pending (try: grok --termux-rollback)\n',
             'grok-termux wrapper failed (exit 1): run grok --termux-status'),
            ('Error: build 4290 failed; padns', 'grok usage failed (exit 1)'),   # whole words only
            ('private-detail', 'grok usage failed (exit 1)'),
            ('', 'grok usage failed (exit 1)'),
        ]
        for stderr, note in cases:
            with self.subTest(stderr=stderr):
                self.assertEqual(self.note(stderr), note)
        self.assertEqual(self.note(self.TIMED_OUT, code=2), 'grok usage timed out (exit 2)')

    def test_case_and_terminal_escapes_do_not_hide_the_message(self):
        for stderr in ('\x1b[1;31mERROR\x1b[0m: THE OPERATION TIMED OUT\n',
                       '\x1b]0;title\x07Error: \x1b[33mtimed\x1b[0m out', 'Error: Timed Out\r\n'):
            with self.subTest(stderr=stderr):
                self.assertEqual(self.note(stderr), 'grok usage timed out (exit 1)')

    def test_wrapper_warning_before_a_grok_error_is_not_the_cause(self):
        stderr = '[grok-termux] warning: deno in /x not patched (workflows will not start)\n' + self.TIMED_OUT + '\n'
        self.assertEqual(self.note(stderr), 'grok usage timed out (exit 1)')

    def test_stderr_text_never_reaches_the_note(self):
        for stderr in ('Error: private-detail timed out', 'private-detail\n[grok-termux] private-detail'):
            with self.subTest(stderr=stderr):
                self.assertNotIn('private', self.note(stderr))

    def test_large_stderr_is_read_at_both_ends_only(self):
        dump = 'x' * 40000 + '\n'
        self.assertEqual(self.note(self.TIMED_OUT + '\n' + dump), 'grok usage timed out (exit 1)')
        self.assertEqual(self.note(dump + self.TIMED_OUT + '\n'), 'grok usage timed out (exit 1)')
        self.assertEqual(self.note(dump + self.TIMED_OUT + '\n' + dump), 'grok usage failed (exit 1)')

    def test_bounded_text(self):
        with tempfile.TemporaryFile() as handle:
            handle.write(b'abc\xff')
            self.assertEqual(collectors.bounded_text(handle), 'abc\ufffd')
            handle.seek(0)
            handle.truncate()
            handle.write(b'a' * 10 + b'b' * 10)
            self.assertEqual(collectors.bounded_text(handle, limit=8), 'aaaa\nbbbb')

    def test_notification_shows_the_note_with_and_without_a_reading(self):
        note = 'grok usage timed out (exit 1)'
        self.assertEqual(notify.render([self.failing(self.TIMED_OUT).collect(NOW)], NOW), ('GB ?', f'GB: {note}'))
        grok = collectors.Grok(self.state, every=1, command=['fake-grok'])
        with mock.patch.object(grok, 'run', side_effect=[(collectors.grok_provider(GROK_OUTPUT, NOW), None),
                                                         (None, note)]):
            grok.collect(NOW)
            self.assertTrue(notify.line(grok.collect(NOW + 1), NOW + 1).endswith(f'[{note}]'))

    def test_stderr_noise_on_success_is_ignored(self):
        grok = collectors.Grok(self.state, command=[
            sys.executable, '-I', '-B', '-c',
            'import sys; sys.stderr.write("Error: timed out\\n"); print(sys.argv[1])', json.dumps(GROK_OUTPUT)])
        self.assertEqual(grok.collect(NOW), collectors.grok_provider(GROK_OUTPUT, NOW))

    def test_descendant_holding_stderr_does_not_delay_a_failure(self):
        pid_path = os.path.join(self.state, 'stub-child.pid')
        stub = '''import subprocess, sys
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)'])
with open(sys.argv[1], 'w') as handle:
    handle.write(str(child.pid))
sys.stderr.write("Error: Couldn't load usage: the operation timed out\\n")
sys.exit(1)
'''
        grok = collectors.Grok(self.state, command=[sys.executable, '-c', stub, pid_path], timeout=5)
        try:
            start = time.monotonic()
            self.assertEqual(grok.collect(NOW)['note'], 'grok usage timed out (exit 1)')
            self.assertLess(time.monotonic() - start, 4)
        finally:
            try:
                with open(pid_path) as handle:
                    os.kill(int(handle.read()), signal.SIGTERM)
            except (FileNotFoundError, ProcessLookupError):
                pass


class MissingCliTest(TempState):
    """Tools that are not installed are hidden unless they left data; bad output never raises."""

    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tmp.name, 'home')
        self.bin = os.path.join(self.home, '.local', 'bin')
        os.makedirs(self.bin)
        self.codex_home = os.path.join(self.home, '.codex')
        self.enterContext(mock.patch.dict(os.environ, {'HOME': self.home, 'PATH': os.path.join(self.tmp.name, 'none')}))

    def collect(self):
        return collectors.Collector(self.state, codex_home=self.codex_home).collect(NOW, force=True)

    def test_nothing_installed_shows_one_hint(self):
        self.assertEqual(self.collect(), [])
        title, content = notify.render([], NOW)
        self.assertEqual(title, 'ai-usages')
        self.assertIn('No supported CLI found', content)

    def test_saved_data_keeps_a_tool_visible_without_its_cli(self):
        claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 20}}}), NOW - 60)
        day = os.path.join(self.codex_home, 'sessions', time.strftime('%Y/%m/%d', time.localtime(NOW)))
        os.makedirs(day)
        with open(os.path.join(day, 'rollout-a.jsonl'), 'w') as handle:
            handle.write(codex_line('2026-12-06T08:00:00Z', primary=30))
        with open(os.path.join(self.state, 'agy-statusline.json'), 'w') as handle:  # older than the poll interval
            json.dump({'captured_at': NOW - 3600, 'quota': {'gemini-5h': {'remaining_fraction': 0.5}}}, handle)
        providers = self.collect()
        self.assertEqual([(p['name'], p['windows'][0]['used'], p['note']) for p in providers],
                         [('CC', 20, None), ('CX', 30, None), ('AGY', 50.0, None)])

    def test_tool_needs_an_executable_file(self):
        local = os.path.join(self.bin, 'claude')
        self.assertIsNone(collectors.tool('claude'))
        os.makedirs(os.path.join(self.bin, 'agy'))
        self.assertIsNone(collectors.tool('agy'))
        with open(local, 'w') as handle:
            handle.write('#!/bin/sh\n')
        os.chmod(local, 0o600)
        self.assertIsNone(collectors.tool('claude'))
        os.chmod(local, 0o700)
        self.assertEqual(collectors.tool('claude'), local)

    def fake(self, source):
        script = os.path.join(self.tmp.name, 'fake.py')
        with open(script, 'w') as handle:
            handle.write(f'import json, os, sys\njson.dump(os.getcwd(), open({os.path.join(self.tmp.name, "cwd.json")!r}, "w"))\n'
                         + source)
        return [sys.executable, script]

    def test_undecodable_output_is_a_note_not_an_exception(self):
        command = self.fake('sys.stdout.buffer.write(b"\\xff\\xfe Current session: 5% used\\n")\n')
        provider = collectors.Claude(self.state, command=command).collect(NOW)
        self.assertEqual(provider['windows'], [])
        self.assertIn('no usage', provider['note'])
        (provider,) = collectors.Antigravity(command=command, state=self.state).collect(NOW)
        self.assertIn('no usage', provider['note'])

    def test_codex_and_agy_run_in_the_state_directory(self):
        self.assertNotEqual(os.path.realpath(os.getcwd()), os.path.realpath(self.state))
        cwd = os.path.join(self.tmp.name, 'cwd.json')
        collectors.Antigravity(command=self.fake(''), state=self.state).collect(NOW)
        self.assertEqual(os.path.realpath(read_json(cwd)), os.path.realpath(self.state))
        os.unlink(cwd)
        collectors.codex_rate_limits(self.fake(''), timeout=5, cwd=self.state)
        self.assertEqual(os.path.realpath(read_json(cwd)), os.path.realpath(self.state))
        with mock.patch.object(collectors, 'tool', return_value='/bin/codex'), \
                mock.patch.object(collectors, 'codex_rate_limits', return_value=(None, 'x')) as live:
            collectors.Codex(self.codex_home, state=self.state).collect(NOW)
        live.assert_called_once_with(cwd=self.state, home=self.codex_home)

    def test_foreground_providers_use_the_callers_profile_and_path(self):
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(os.path.realpath(self.tmp.name))
        for folder, percent in ((os.getcwd(), 17), (self.state, 73)):
            for child in ('bin', 'profile', 'other'):
                os.mkdir(os.path.join(folder, child))
            for profile, value in (('profile', percent), ('other', percent + 3)):
                with open(os.path.join(folder, profile, 'usage'), 'w') as handle:
                    handle.write(str(value))
            helper = os.path.join(folder, 'bin', 'usage-helper')
            with open(helper, 'w') as handle:
                handle.write(f'#!{sys.executable}\nprint({percent})\n')
            os.chmod(helper, 0o700)

        for name, program in {
            'codex': """import json, os, sys
with open(os.path.join(os.environ['CODEX_HOME'], 'usage')) as handle:
    usage = int(handle.read())
for line in sys.stdin:
    if json.loads(line).get('id') == 1:
        print(json.dumps({'id': 1, 'result': {'rateLimits': {
            'primary': {'usedPercent': usage, 'windowDurationMins': 300}}}}))
        break
""",
            'agy': """import os, subprocess
assert os.path.realpath(os.environ['AI_USAGES_STATE']) == os.path.realpath(os.getcwd())
used = int(subprocess.check_output(['usage-helper']))
print(f'Gemini Models\tFive Hour Limit Remaining\t{100-used}%\t1970-01-01T00:00:00Z')
""",
        }.items():
            path = os.path.join('bin', name)
            with open(path, 'w') as handle:
                handle.write(f'#!{sys.executable}\n' + program)
            os.chmod(path, 0o700)

        with mock.patch.dict(os.environ, {'PATH': 'bin' + os.pathsep + self.bin, 'CODEX_HOME': 'profile',
                                          'AI_USAGES_STATE': 'state'}):
            codex = collectors.Codex(state=self.state)
            self.assertEqual(codex.home, os.path.join(os.getcwd(), 'profile'))
            self.assertEqual(codex.collect(NOW)['windows'][0]['used'], 17)
            explicit = collectors.Codex(home='other', state=self.state)
            self.assertEqual(explicit.collect(NOW)['windows'][0]['used'], 20)
            (agy,) = collectors.Antigravity(state=self.state).collect(NOW)
            self.assertEqual(agy['windows'][0]['used'], 17)


class RenderTest(unittest.TestCase):
    def provider(self, ident, name, windows, captured_at=NOW, note=None):
        return {'id': ident, 'name': name, 'captured_at': captured_at, 'windows': windows, 'note': note}

    def test_title_and_lines(self):
        providers = [
            self.provider('claude', 'CC', [{'label': '5h', 'used': 34, 'resets_at': NOW + 7800},
                                               {'label': '7d', 'used': None, 'resets_at': None}]),
            self.provider('codex', 'CX', [{'label': '5h', 'used': 90, 'resets_at': NOW - 1},
                                             {'label': '7d', 'used': 27, 'resets_at': NOW + 3 * 86400}],
                          captured_at=NOW - 2 * 86400),
            self.provider('agy', 'AGY', [{'label': '5h', 'used': 2.0, 'resets_at': None}]),
        ]
        title, content = notify.render(providers, NOW)
        self.assertEqual(title, 'CC 34/? · CX –/27 · AGY 2')
        self.assertEqual(content.splitlines(), [
            'CC: 5h 34% ↻2h10m · 7d ?',
            'CX: 5h reset · 7d 27% ↻3d (2d old)',
            'AGY: 5h 2%',
        ])

    def test_unknown_title(self):
        title, _ = notify.render([self.provider('claude', 'CC', [], None, 'no data')], NOW)
        self.assertEqual(title, 'CC ?')

    def test_warning_at_alert_level(self):
        windows = [{'label': '5h', 'used': 80, 'resets_at': NOW + 600}, {'label': '7d', 'used': 79.4, 'resets_at': None}]
        title, content = notify.render([self.provider('codex', 'CX', windows)], NOW)
        self.assertEqual(title, 'CX 80⚠/79')
        self.assertEqual(content, 'CX: 5h 80%⚠ ↻10m · 7d 79%')


class NotifyTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop('AI_USAGES_NOTIFY', None)

    def test_post_reports_failure_without_raising(self):
        for outcome in (subprocess.TimeoutExpired('termux-notification', 30), OSError('gone')):
            with mock.patch('subprocess.run', side_effect=outcome):
                self.assertFalse(notify.post('t', 'c'))
        with mock.patch('subprocess.run', return_value=mock.Mock(returncode=1)):
            self.assertFalse(notify.post('t', 'c'))
        with mock.patch('subprocess.run', return_value=mock.Mock(returncode=0)):
            self.assertTrue(notify.post('t', 'c'))

    def test_hung_termux_api_times_out(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        fake = os.path.join(tmp, 'termux-notification')
        with open(fake, 'w') as handle:
            handle.write(f'#!{sys.executable}\nimport time\ntime.sleep(30)\n')
        os.chmod(fake, 0o700)
        with mock.patch.object(notify, 'TIMEOUT', 0.5), \
                mock.patch.dict(os.environ, {'PATH': os.path.dirname(fake) + os.pathsep + os.environ['PATH']}):
            self.assertFalse(notify.post('t', 'c'))

    def test_remove_never_raises(self):
        with mock.patch('shutil.which', return_value='/bin/x'), \
                mock.patch('subprocess.run', side_effect=subprocess.TimeoutExpired('x', 30)) as run:
            notify.remove()
        run.assert_called_once()

    def test_backend_selection_and_menubar_mode(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('AI_USAGES_NOTIFY', None)
            self.assertEqual(notify.backend(), 'termux')
        with mock.patch.dict(os.environ, {'AI_USAGES_NOTIFY': 'menubar'}):
            self.assertEqual(notify.backend(), 'menubar')
            with mock.patch('shutil.which', return_value=None), \
                    mock.patch('subprocess.run') as run:
                self.assertTrue(notify.available())
                self.assertTrue(notify.post('t', 'c'))
                notify.remove()
            run.assert_not_called()
        with mock.patch.dict(os.environ, {'AI_USAGES_NOTIFY': 'bogus'}):
            with self.assertRaisesRegex(ValueError, 'unknown AI_USAGES_NOTIFY'):
                notify.available()
            # remove() stays non-raising even with an invalid backend setting
            notify.remove()


class RunLoopTest(TempState):
    PROVIDERS = [{'id': 'claude', 'name': 'CC', 'captured_at': NOW, 'note': None,
                  'windows': [{'label': '5h', 'used': 10, 'resets_at': None}]}]

    def run_loop(self, ticks, post=None, collect=None, remove=None, available=True, collector=None, poll_interval=180):
        """cmd_run with a fake clock, stopped by Ctrl-C after `ticks` updates. Returns (code, mocks, stderr)."""
        clock = [NOW]
        real_tick, count = cli.tick, [0]

        def tick(*args):
            count[0] += 1
            if count[0] > ticks:
                raise KeyboardInterrupt
            return real_tick(*args)

        if collector is None:
            collector = mock.Mock()
            collector.collect.side_effect = collect or (lambda *a, **k: self.PROVIDERS)
        with ExitStack() as patches, redirect_stderr(io.StringIO()) as err:
            mocks = {
                'post': patches.enter_context(mock.patch.object(notify, 'post', side_effect=post or (lambda *a, **k: True))),
                'remove': patches.enter_context(mock.patch.object(notify, 'remove', side_effect=remove)),
            }
            patches.enter_context(mock.patch.object(notify, 'available', return_value=available))
            patches.enter_context(mock.patch.object(cli, 'Collector', return_value=collector))
            patches.enter_context(mock.patch.object(cli, 'tick', side_effect=tick))
            patches.enter_context(mock.patch.object(cli.time, 'time', side_effect=lambda: clock[0]))
            patches.enter_context(mock.patch.object(cli, 'clock', side_effect=lambda: clock[0]))
            patches.enter_context(mock.patch.object(cli.time, 'sleep', side_effect=lambda s: clock.__setitem__(0, clock[0] + s)))
            patches.enter_context(mock.patch.object(cli.signal, 'signal'))
            code = cli.cmd_run(argparse.Namespace(interval=30, poll_interval=poll_interval))
        return code, mocks, err.getvalue()

    def test_grok_uses_poll_interval_and_is_posted_and_saved(self):
        grok = collectors.Grok(self.state, command=[sys.executable, '-c', f'print({json.dumps(GROK_OUTPUT)!r})'])
        agy = {'id': 'agy', 'name': 'AGY', 'captured_at': None, 'windows': [], 'note': None}
        codex = dict(agy, id='codex', name='CX')
        collector = collectors.Collector(self.state, grok=grok)
        self.enterContext(mock.patch.object(collector.claude, 'collect', return_value=self.PROVIDERS[0]))
        self.enterContext(mock.patch.object(collector.codex, 'collect', return_value=codex))
        self.enterContext(mock.patch.object(collector.agy, 'collect', return_value=[agy]))
        code, mocks, _ = self.run_loop(1, collector=collector, poll_interval=73)
        self.assertEqual((code, grok.every), (0, 73))
        mocks['post'].assert_called_once()
        title, content = mocks['post'].call_args.args
        self.assertEqual(title, 'CC 10 · CX ? · AGY ? · GB 12')
        self.assertRegex(content.splitlines()[-1], r'^GB: 1mo 12% ↻\d+d$')
        snapshot = read_json(os.path.join(self.state, 'snapshot.json'))
        self.assertEqual(snapshot['providers'], [self.PROVIDERS[0], codex, agy,
                                                 collectors.grok_provider(GROK_OUTPUT, NOW)])
        self.assertNotIn('secret', json.dumps(snapshot))

    def test_failed_post_is_retried(self):
        code, mocks, _ = self.run_loop(3, post=[False, True, True])
        self.assertEqual(code, 0)
        self.assertEqual(mocks['post'].call_count, 2)  # retried once, then the text is unchanged

    def test_collector_error_does_not_end_the_loop(self):
        results = [RuntimeError('boom'), self.PROVIDERS]
        def collect(*args, **kwargs):
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        code, mocks, err = self.run_loop(2, collect=collect)
        self.assertIn('boom', err)
        mocks['post'].assert_called_once()

    def test_repeated_error_is_logged_once(self):
        results = [RuntimeError('boom'), RuntimeError('boom'), RuntimeError('other'), self.PROVIDERS]
        def collect(*args, **kwargs):
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        with mock.patch.object(cli, 'rotate_daemon_log') as rotate:
            _, mocks, err = self.run_loop(4, collect=collect)
        rotate.assert_not_called()  # a foreground run never rotates redirected stderr
        self.assertEqual((err.count('RuntimeError: boom'), err.count('RuntimeError: other')), (1, 1))
        mocks['post'].assert_called_once()

    def test_boot_clock_counts_forward(self):
        first = cli.clock()
        self.assertGreaterEqual(cli.clock(), first)

    def test_darwin_clock_uses_monotonic_when_boottime_absent(self):
        fake_time = mock.Mock(spec=['CLOCK_MONOTONIC', 'clock_gettime', 'time'])
        fake_time.CLOCK_MONOTONIC = 6
        fake_time.clock_gettime.return_value = 1234.5
        fake_time.time.return_value = 9999.0
        with mock.patch.object(cli.sys, 'platform', 'darwin'), \
                mock.patch.object(cli, 'time', fake_time):
            self.assertEqual(cli.clock(), 1234.5)
        fake_time.clock_gettime.assert_called_once_with(6)

    def test_non_darwin_clock_falls_back_to_wall_time_without_boottime(self):
        fake_time = mock.Mock(spec=['CLOCK_MONOTONIC', 'clock_gettime', 'time'])
        fake_time.CLOCK_MONOTONIC = 1
        fake_time.clock_gettime.return_value = 1234.5
        fake_time.time.return_value = 9999.0
        with mock.patch.object(cli.sys, 'platform', 'linux'), \
                mock.patch.object(cli, 'time', fake_time):
            self.assertEqual(cli.clock(), 9999.0)
        fake_time.clock_gettime.assert_not_called()

    def test_invalid_notify_backend_fails_cleanly_in_run(self):
        # launchd restarts a job that exits 1 every 30 s; a configuration error cannot heal, so exit 0 there.
        cases = {'unknown backend': ('bogus', 'unknown AI_USAGES_NOTIFY'),
                 'termux-notification missing': ('termux', 'termux-notification not found')}
        for name, (backend, message) in cases.items():
            for launchd, expected in ((False, 1), (True, 0)):
                with self.subTest(name, launchd=launchd), \
                        mock.patch.dict(os.environ, {'AI_USAGES_NOTIFY': backend}), \
                        mock.patch.object(notify.shutil, 'which', return_value=None), \
                        mock.patch.object(cli, 'run_locked') as loop, redirect_stderr(io.StringIO()) as err:
                    code = cli.cmd_run(argparse.Namespace(interval=30, poll_interval=0, launchd=launchd))
                    self.assertEqual(code, expected)
                    self.assertIn(message, err.getvalue())
                    loop.assert_not_called()

    def test_launchd_lock_contention(self):
        with open(os.path.join(self.state, 'run.lock'), 'a') as lock, \
                mock.patch.object(cli, 'run_locked') as loop, redirect_stderr(io.StringIO()) as err:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.subTest(owner='unpublished'):
                self.assertEqual(cli.main(['run', '--launchd']), 1)
                self.assertEqual(err.getvalue().strip(), 'ai-usages is busy starting or stopping')
                self.assertEqual(cli.main(['run']), 1)
            with self.subTest(owner='published'), cli.publish_pid(self.state), redirect_stderr(io.StringIO()) as log:
                self.assertEqual(cli.main(['run', '--launchd']), 0)
                self.assertEqual(log.getvalue().strip(), 'ai-usages is already running')
                self.assertEqual(cli.main(['run']), 1)
        loop.assert_not_called()

    def test_cleanup_runs_when_remove_fails(self):
        with self.assertRaises(RuntimeError):
            self.run_loop(1, remove=RuntimeError('remove hung'))
        self.assertFalse(os.path.exists(os.path.join(self.state, 'run.pid')))

    def test_missing_notification_tool_exits_before_the_loop(self):
        with tempfile.TemporaryDirectory() as fallback, open(os.path.join(fallback, 'run.lock'), 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.dict(os.environ, {'AI_USAGES_STATE': fallback}):
                patcher = mock.patch.dict(os.environ, {'AI_USAGES_STATE': self.state})
                patcher.start()
                try:
                    _, mocks, _ = self.run_loop(1)
                    mocks['remove'].assert_called_once_with()
                    self.assertEqual(os.environ['AI_USAGES_STATE'], self.state)
                    code, mocks, err = self.run_loop(1, available=False)
                finally:
                    patcher.stop()
        self.assertEqual(code, 1)
        self.assertIn('termux-notification not found', err)
        mocks['post'].assert_not_called()
        mocks['remove'].assert_not_called()


DAEMON = """import fcntl, os, signal, sys, time
sys.path.insert(0, sys.argv[1])
from ai_usages import __main__ as cli
state, delay, wait_to_publish = sys.argv[2], float(sys.argv[3]), sys.argv[4] == 'True'
with open(os.path.join(state, 'run.lock'), 'a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    if delay < 0:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        signal.signal(signal.SIGTERM, lambda *a: (time.sleep(delay), sys.exit(0)))
    if wait_to_publish:
        print('starting', flush=True)
        sys.stdin.readline()
    with cli.publish_pid(state):
        print('ready', flush=True)
        time.sleep(60)
"""

RUN_DAEMON = """import sys
sys.path.insert(0, sys.argv[1])
from ai_usages import __main__ as cli
cli.notify.CLEANUP_TIMEOUT = 0.2
tick = cli.tick
def ready(*args):
    try:
        return tick(*args)
    finally:
        print('ready', flush=True)
cli.tick = ready
sys.exit(cli.main(['run', '--poll-interval', '0']))
"""


class StartStopTest(TempState):
    def spawn(self, script, args, ready='ready', env=None):
        child = subprocess.Popen([sys.executable, '-I', '-B', '-c', script, os.path.join(ROOT, 'src'), *args],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)

        def cleanup():
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            child.stdin.close()
            child.stdout.close()

        self.addCleanup(cleanup)
        self.assertTrue(select.select([child.stdout], [], [], 5)[0], 'daemon did not start')
        self.assertEqual(child.stdout.readline().strip(), ready)
        return child

    def daemon(self, delay, wait_to_publish=False):
        return self.spawn(DAEMON, [self.state, str(delay), str(wait_to_publish)],
                          'starting' if wait_to_publish else 'ready')

    def quiet(self, func):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = func(None)
        return code, out.getvalue()

    def test_stale_pid_without_lock_is_not_running(self):
        with open(os.path.join(self.state, 'run.pid'), 'w') as handle:
            handle.write(f'{os.getpid()}\n')  # alive, same uid, but not the loop
        self.assertIsNone(cli.running_pid(self.state))
        with mock.patch.object(cli.os, 'kill') as kill:
            self.assertEqual(self.quiet(cli.cmd_stop), (0, 'not running\n'))
        kill.assert_not_called()

    def test_stop_waits_until_the_loop_has_exited(self):
        child = self.daemon(0.3)
        self.assertEqual(cli.running_pid(self.state), child.pid)
        self.assertEqual(self.quiet(cli.cmd_stop), (0, 'stopped\n'))
        self.assertFalse(cli.lock_held(self.state))
        self.assertEqual(child.wait(5), 0)

    def test_stop_reports_a_loop_that_does_not_exit(self):
        self.daemon(-1)
        with mock.patch.object(cli, 'STOP_TIMEOUT', 0.5):
            self.assertEqual(self.quiet(cli.cmd_stop)[0], 1)

    def test_stop_waits_for_locked_pid_instead_of_signaling_stale_pid(self):
        with open(os.path.join(self.state, 'run.pid'), 'w') as handle:
            handle.write(f'{os.getpid()}\n')
        child = self.daemon(0, wait_to_publish=True)
        self.assertIsNone(cli.running_pid(self.state))
        find_owner, send_signal = cli.running_owner, os.kill
        released = False

        def owner(state):
            nonlocal released
            found = find_owner(state)
            if not released:
                self.assertIsNone(found)
                child.stdin.write('\n')
                child.stdin.flush()
                released = True
            return found

        def kill(pid, signum):
            self.assertEqual(pid, child.pid)
            send_signal(pid, signum)

        with mock.patch.object(cli, 'running_owner', side_effect=owner), \
                mock.patch.object(cli, 'pidfd_signaler', return_value=None), \
                mock.patch.object(cli.os, 'kill', side_effect=kill) as signal_call:
            self.assertEqual(self.quiet(cli.cmd_stop), (0, 'stopped\n'))
        signal_call.assert_called_once_with(child.pid, signal.SIGTERM)
        self.assertEqual(child.wait(5), 0)

    def test_stop_does_not_unlock_or_signal_the_replacement(self):
        original = self.daemon(0)
        signal_owner = cli.stop_owner
        replacement = None

        def replace_daemon(state, owner, signaler):
            nonlocal replacement
            self.assertEqual(owner[0], original.pid)
            self.assertTrue(signal_owner(state, owner, signaler))
            self.assertEqual(original.wait(5), 0)
            replacement = self.daemon(-1)
            return True

        with mock.patch.object(cli, 'stop_owner', side_effect=replace_daemon) as stop:
            self.assertEqual(self.quiet(cli.cmd_stop), (0, 'stopped\n'))
        self.assertEqual(stop.call_count, 1)
        self.assertEqual(cli.running_pid(self.state), replacement.pid)

    def test_start_while_running_warns_about_ignored_intervals(self):
        self.daemon(60)
        for argv, warned in (([], None), (['--interval', '30'], '--interval'),
                             (['--poll-interval', '0'], '--poll-interval')):
            with self.subTest(argv=argv), mock.patch.object(cli.subprocess, 'Popen') as popen, \
                    redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli.main(['start', *argv]), 0)
            popen.assert_not_called()
            self.assertEqual(out.getvalue(), 'already running\n')
            if warned:
                self.assertIn(f'{warned} ignored', err.getvalue())
            else:
                self.assertEqual(err.getvalue(), '')

    def test_stop_allows_hung_cleanup_to_finish(self):
        markers = os.path.join(self.tmp.name, 'cleanup')
        sh = shutil.which('sh')
        sleep = shutil.which('sleep')
        # The wake-lock tools exist only to show that the loop never calls them.
        for name in ('termux-notification', 'termux-notification-remove', 'termux-wake-lock', 'termux-wake-unlock'):
            path = os.path.join(self.tmp.name, name)
            with open(path, 'w') as handle:
                if sh and sleep:
                    handle.write(f'#!{sh}\n')
                    if name != 'termux-notification':
                        handle.write(f'printf "%s\\n" {shlex.quote(name)} >> {shlex.quote(markers)}\n')
                    if name == 'termux-notification-remove':
                        handle.write(f'exec {shlex.quote(sleep)} 30\n')
                else:
                    handle.write(f'#!{sys.executable}\n')
                    if name != 'termux-notification':
                        handle.write(f'import time\nwith open({markers!r}, "a") as out:\n'
                                     f'    print({name!r}, file=out)\n')
                    if name == 'termux-notification-remove':
                        handle.write('time.sleep(30)\n')
            os.chmod(path, 0o700)

        self.assertGreater(cli.STOP_TIMEOUT, notify.CLEANUP_TIMEOUT + collectors.CODEX_EXIT_TIMEOUT)
        env = dict(os.environ, PATH=self.tmp.name, CODEX_HOME=self.tmp.name)
        daemon = self.spawn(RUN_DAEMON, [], env=env)
        with mock.patch.object(cli, 'STOP_TIMEOUT', 2):
            self.assertEqual(self.quiet(cli.cmd_stop), (0, 'stopped\n'))
        self.assertEqual(daemon.wait(5), 0)
        with open(markers) as handle:
            self.assertEqual(handle.read().splitlines(), ['termux-notification-remove'])
        self.assertFalse(cli.lock_held(self.state))
        self.assertFalse(os.path.exists(os.path.join(self.state, 'run.pid')))


class StartCommandTest(TempState):
    def start(self, *argv, available=True):
        with mock.patch.object(notify, 'available', return_value=available), \
                mock.patch.object(cli.subprocess, 'Popen') as popen, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(['start', *argv])
        return code, popen, err.getvalue()

    def test_missing_notification_tool_fails_before_spawning(self):
        code, popen, err = self.start(available=False)
        self.assertEqual(code, 1)
        self.assertIn('termux-notification not found', err)
        popen.assert_not_called()

    def test_invalid_notify_backend_fails_before_spawning(self):
        with mock.patch.dict(os.environ, {'AI_USAGES_NOTIFY': 'bogus'}), \
                mock.patch.object(cli.subprocess, 'Popen') as popen, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(['start'])
        self.assertEqual(code, 1)
        self.assertIn('unknown AI_USAGES_NOTIFY', err.getvalue())
        popen.assert_not_called()

    def test_darwin_missing_notification_hints_menubar(self):
        with mock.patch.object(cli.sys, 'platform', 'darwin'):
            code, popen, err = self.start(available=False)
        self.assertEqual(code, 1)
        self.assertIn('AI_USAGES_NOTIFY=menubar', err)
        popen.assert_not_called()

    def test_spawns_in_state_directory_with_intervals(self):
        code, popen, _ = self.start('--interval', '20', '--poll-interval', '0')
        self.assertEqual(code, 0)
        command = popen.call_args.args[0]
        self.assertEqual(command[-5:], ['run', '--interval', '20', '--poll-interval', '0'])
        self.assertEqual(popen.call_args.kwargs['cwd'], self.state)

    def test_large_log_is_rotated(self):
        log = os.path.join(self.state, 'run.log')
        with open(log, 'w') as handle:
            handle.write('x' * (cli.LOG_LIMIT + 1))
        self.start()
        self.assertEqual(os.path.getsize(log + '.1'), cli.LOG_LIMIT + 1)
        self.assertEqual(os.path.getsize(log), 0)

    def test_relative_state_and_path_are_resolved_for_daemon(self):
        home = os.path.realpath(self.tmp.name)  # what abspath() sees after the chdir
        state, bin_dir = os.path.join(home, 'state'), os.path.join(home, 'bin')
        os.makedirs(bin_dir)
        stub = os.path.join(bin_dir, 'termux-notification')
        with open(stub, 'w') as handle:
            handle.write('#!/bin/sh\n')
        os.chmod(stub, 0o755)
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(home)
        with mock.patch.dict(os.environ, {'AI_USAGES_STATE': 'state', 'CODEX_HOME': 'profile',
                                          'PATH': 'bin' + os.pathsep}), \
                mock.patch.object(cli.subprocess, 'Popen') as popen, redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['start']), 0)  # the real termux-notification lookup finds bin/
        kwargs = popen.call_args.kwargs
        self.assertEqual(kwargs['cwd'], state)
        self.assertEqual(kwargs['env']['AI_USAGES_STATE'], state)
        self.assertEqual(kwargs['env']['CODEX_HOME'], os.path.join(home, 'profile'))
        self.assertEqual(kwargs['env']['PATH'].split(os.pathsep), [bin_dir, home])
        self.assertEqual(kwargs['pass_fds'], (int(kwargs['env'][cli.RUN_LOCK_FD]),))
        os.chdir(state)  # where the daemon runs
        self.assertEqual(shutil.which('termux-notification', path=kwargs['env']['PATH']), stub)

    def test_delayed_daemon_handoff_blocks_start_and_rotates_live_log(self):
        log = os.path.join(self.state, 'run.log')
        gate = os.path.join(self.state, 'gate')
        with open(log, 'w') as handle:
            handle.write('x' * (cli.LOG_LIMIT + 1))
        entry = os.path.join(self.tmp.name, 'delayed.py')
        with open(entry, 'w') as handle:
            handle.write(f"""import os, sys, time
sys.path.insert(0, {os.path.join(ROOT, 'src')!r})
from ai_usages import __main__ as cli
lock = int(os.environ[cli.RUN_LOCK_FD])
until = time.monotonic() + 15
while not os.path.exists({gate!r}):
    if time.monotonic() > until:
        raise RuntimeError('test never opened the startup gate')
    time.sleep(0.01)
cli.notify.available = lambda: True
cli.notify.remove = lambda: None
rotate = cli.rotate_daemon_log
def marked_rotation(state):
    rotate(state)
    print('stdout after rotation', flush=True)
def tick(*args):
    assert not os.get_inheritable(lock)
    assert cli.RUN_LOCK_FD not in os.environ
    raise RuntimeError('next log entry')
cli.rotate_daemon_log = marked_rotation
cli.tick = tick
sys.exit(cli.main())
""")
        launched = []
        popen = subprocess.Popen

        def spawn(*args, **kwargs):
            child = popen(*args, **kwargs)
            launched.append(child)

            def cleanup():
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)

            self.addCleanup(cleanup)
            return child

        with mock.patch.object(cli, 'ENTRY', entry), mock.patch.object(notify, 'available', return_value=True), \
                mock.patch.object(cli.subprocess, 'Popen', side_effect=spawn), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(['start', '--poll-interval', '0']), 0)
            self.assertTrue(cli.lock_held(self.state))  # launcher exited, child is still waiting
            self.assertIsNone(cli.running_pid(self.state))
            with open(log, 'a') as handle:
                handle.write('y' * (cli.LOG_LIMIT + 1))
            self.assertEqual(cli.main(['start', '--poll-interval', '180']), 1)
        self.assertIn('busy starting or stopping', err.getvalue())
        self.assertEqual(len(launched), 1)
        self.assertEqual(read(log + '.1'), 'x' * (cli.LOG_LIMIT + 1))
        self.assertEqual(os.path.getsize(log), cli.LOG_LIMIT + 1)

        with open(gate, 'w'):
            pass
        until = time.monotonic() + 5
        while time.monotonic() < until:
            with suppress(FileNotFoundError):
                if 'RuntimeError: next log entry' in read(log):
                    break
            time.sleep(0.02)
        self.assertIn('RuntimeError: next log entry', read(log))
        self.assertIn('stdout after rotation', read(log))
        self.assertEqual(read(log + '.1'), 'y' * (cli.LOG_LIMIT + 1))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(['stop']), 0)
        self.assertEqual(out.getvalue(), 'stopped\n')
        self.assertEqual(launched[0].wait(timeout=5), 0)
        self.assertFalse(cli.lock_held(self.state))

    def test_launchd_run_rotates_log_at_startup_and_while_running(self):
        log = os.path.join(self.state, 'run.log')
        message = os.path.join(self.state, 'message')
        with open(log, 'w') as handle:
            handle.write('x' * (cli.LOG_LIMIT + 1))
        with open(message, 'w') as handle:
            handle.write('first error')
        script = f"""import sys
sys.path.insert(0, {os.path.join(ROOT, 'src')!r})
from ai_usages import __main__ as cli
cli.notify.available = lambda: True
cli.notify.remove = lambda: None
def tick(*args):
    with open({message!r}) as handle:
        raise RuntimeError(handle.read())
cli.tick = tick
sys.exit(cli.main(['run', '--launchd', '--interval', '1', '--poll-interval', '0']))
"""
        with open(log, 'a') as output:
            child = subprocess.Popen([sys.executable, '-I', '-B', '-c', script], stdin=subprocess.DEVNULL,
                                     stdout=output, stderr=output, env=dict(os.environ, AI_USAGES_STATE=self.state))
        self.addCleanup(lambda: child.poll() is None and child.kill())

        def wait_for(text):
            until = time.monotonic() + 10
            while time.monotonic() < until and text not in read(log):
                time.sleep(0.05)
            self.assertTrue(text in read(log), f'{text!r} not in run.log, which ends {read(log)[-300:]!r}')

        wait_for('RuntimeError: first error')
        self.assertEqual(read(log + '.1'), 'x' * (cli.LOG_LIMIT + 1))  # rotated at startup
        with open(log, 'a') as handle:
            handle.write('y' * (cli.LOG_LIMIT + 1))
        with open(message, 'w') as handle:
            handle.write('second error')
        wait_for('RuntimeError: second error')
        archive = read(log + '.1')
        self.assertIn('first error', archive)
        self.assertTrue(archive.endswith('y' * (cli.LOG_LIMIT + 1)))  # rotated again before the new error
        self.assertNotIn('second error', archive)
        child.send_signal(signal.SIGTERM)
        self.assertEqual(child.wait(timeout=10), 0)

    def test_start_releases_reservation_after_spawn_failure_or_early_child_exit(self):
        with mock.patch.object(notify, 'available', return_value=True), \
                mock.patch.object(cli.subprocess, 'Popen', side_effect=OSError('spawn failed')), \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(['start']), 1)
        self.assertIn('spawn failed', err.getvalue())
        self.assertFalse(cli.lock_held(self.state))

        entry = os.path.join(self.tmp.name, 'early-exit.py')
        with open(entry, 'w') as handle:
            handle.write('raise SystemExit(2)\n')
        children = []
        popen = subprocess.Popen

        def spawn(*args, **kwargs):
            child = popen(*args, **kwargs)
            children.append(child)
            return child

        with mock.patch.object(cli, 'ENTRY', entry), mock.patch.object(notify, 'available', return_value=True), \
                mock.patch.object(cli.subprocess, 'Popen', side_effect=spawn), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['start']), 0)
        child = children[0]
        try:
            self.assertEqual(child.wait(timeout=5), 2)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
        self.assertFalse(cli.lock_held(self.state))

    def test_non_integer_interval_message(self):
        for argv in (['start', '--interval', '1.5'], ['run', '--poll-interval', 'abc']):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as raised, \
                    redirect_stderr(io.StringIO()) as err:
                cli.main(argv)
            self.assertEqual(raised.exception.code, 2)
            self.assertIn('must be an integer', err.getvalue())
            self.assertNotIn('invalid parse value', err.getvalue())

    def test_rejects_bad_intervals_and_shows_version(self):
        for argv in (['--interval', '0'], ['--poll-interval', '-1']):
            with self.subTest(argv=argv), self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                cli.main(['start', *argv])
        with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()) as out:
            cli.main(['--version'])
        self.assertEqual(out.getvalue().strip(), f'ai-usages {collectors.__version__}')


class HookInstallTest(TempState):
    def setUp(self):
        super().setUp()
        self.config = os.path.join(self.tmp.name, 'claude')
        os.makedirs(self.config)
        self.settings = os.path.join(self.config, 'settings.json')
        patcher = mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': self.config})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_settings(self, data):
        with open(self.settings, 'w') as handle:
            json.dump(data, handle)
        os.chmod(self.settings, 0o600)

    def quiet(self, func):
        with redirect_stdout(io.StringIO()):
            return func(None)

    def test_install_wraps_script_and_uninstall_restores(self):
        original = {'type': 'command', 'command': 'python3 -I /x/claude-statusline.py', 'padding': 0}
        self.write_settings({'model': 'opus', 'statusLine': original})
        self.assertEqual(self.quiet(cli.cmd_install_hook), 0)
        installed = read_json(self.settings)
        self.assertEqual(installed['model'], 'opus')
        self.assertEqual(installed['statusLine']['padding'], 0)
        self.assertTrue(installed['statusLine']['command'].endswith('claude_tee.py --script /x/claude-statusline.py'))
        self.assertEqual(oct(os.stat(self.settings).st_mode & 0o777), '0o600')
        self.assertTrue(os.path.exists(self.settings + '.bak-ai-usages'))
        self.assertEqual(self.quiet(cli.cmd_install_hook), 0)  # idempotent
        self.assertEqual(self.quiet(cli.cmd_uninstall_hook), 0)
        self.assertEqual(read_json(self.settings), {'model': 'opus', 'statusLine': original})

    def test_wrapped_command_variants(self):
        self.assertTrue(cli.wrapped_command(None).endswith('--none'))
        self.assertIn("--command 'bash ~/sl.sh | cut -c1-80'",
                      cli.wrapped_command({'command': 'bash ~/sl.sh | cut -c1-80'}))
        for isolated in ('python3 -I /x/sl.py', 'python3 -IB /x/sl.py', 'python3 -B -I /x/sl.py'):
            self.assertTrue(cli.wrapped_command({'command': isolated}).endswith('--script /x/sl.py'), isolated)
        for other in ('python3 /x/sl.py', 'python3 -u /x/sl.py', 'python /x/sl.py', 'python3 -I ~/sl.py',
                      'python3 -B /x/sl.py'):
            self.assertIn(f'--command {shlex.quote(other)}', cli.wrapped_command({'command': other}), other)

    def test_wrapped_isolated_script_keeps_bytecode_flag(self):
        script = os.path.join(self.tmp.name, 'sl.py')
        with open(script, 'w') as handle:
            handle.write('import sys\nprint(sys.dont_write_bytecode)\n')
        for flags, result in (('-I', 'False\n'), ('-IB', 'True\n'), ('-B -I', 'True\n')):
            with self.subTest(flags=flags):
                original = f'python3 {flags} {shlex.quote(script)}'
                wrapped = cli.wrapped_command({'command': original})
                for command in (original, wrapped):
                    args = shlex.split(command)
                    run = subprocess.run([sys.executable, *args[1:]], input='{}', text=True,
                                         capture_output=True, check=True, timeout=5)
                    self.assertEqual(run.stdout, result)

    def test_symlinked_settings_stay_a_link(self):
        real = os.path.join(self.tmp.name, 'dotfiles', 'settings.json')
        os.makedirs(os.path.dirname(real))
        with open(real, 'w') as handle:
            json.dump({'model': 'opus'}, handle)
        os.symlink(real, self.settings)
        self.quiet(cli.cmd_install_hook)
        self.assertEqual(os.readlink(self.settings), real)
        self.assertIn('claude_tee.py', read_json(real)['statusLine']['command'])
        # Selecting the canonical file directly must find the symlink's restore record.
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': os.path.dirname(real)}):
            self.assertEqual(self.quiet(cli.cmd_uninstall_hook), 0)
        self.assertEqual((os.readlink(self.settings), read_json(real)), (real, {'model': 'opus'}))

    def test_install_creates_missing_settings(self):
        shutil.rmtree(self.config)
        self.assertEqual(self.quiet(cli.cmd_install_hook), 0)
        self.assertTrue(read_json(self.settings)['statusLine']['command'].endswith('--none'))
        self.assertEqual(oct(os.stat(self.settings).st_mode & 0o777), '0o600')
        self.assertEqual(oct(os.stat(self.config).st_mode & 0o777), '0o700')
        self.assertFalse(os.path.exists(self.settings + '.bak-ai-usages'))
        self.quiet(cli.cmd_uninstall_hook)
        self.assertEqual(read_json(self.settings), {})

    def test_corrupt_settings_are_never_overwritten(self):
        with open(self.settings, 'w') as handle:
            handle.write('{"model": ')
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.quiet(cli.cmd_install_hook), 1)
        self.assertEqual(read(self.settings), '{"model": ')

    def test_moved_checkout_is_repointed_from_the_original(self):
        original = {'type': 'command', 'command': 'bash ~/sl.sh'}
        self.write_settings({'statusLine': original})
        old = os.path.join(self.tmp.name, 'old', 'claude_tee.py')
        record = os.path.join(self.state, 'claude-hook.json')
        with mock.patch.object(cli, 'TEE', old):
            self.assertEqual(self.quiet(cli.cmd_install_hook), 0)
        old_settings = read(self.settings)
        self.assertIn(old, read_json(self.settings)['statusLine']['command'])
        # origin/main wrote a flat record without the installed command.
        legacy = {'original_statusLine': original}
        with open(record, 'w') as handle:
            json.dump(legacy, handle)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.quiet(cli.cmd_install_hook), 1)
        self.assertEqual(read(self.settings), old_settings)
        self.assertEqual(read_json(record), legacy)
        with mock.patch.object(cli, 'TEE', old):
            self.assertEqual(self.quiet(cli.cmd_install_hook), 0)
            profiles = read_json(record)['profiles']
            self.assertEqual(profiles[os.path.realpath(self.settings)]['installed_command'],
                             cli.wrapped_command(original))
        self.assertEqual(self.quiet(cli.cmd_install_hook), 0)
        command = read_json(self.settings)['statusLine']['command']
        self.assertEqual(command, cli.wrapped_command(original))
        self.assertEqual(command.count('claude_tee.py'), 1)
        self.quiet(cli.cmd_uninstall_hook)
        self.assertEqual(read_json(self.settings), {'statusLine': original})

    def test_unowned_or_edited_claude_tee_commands_are_left_unchanged(self):
        record = os.path.join(self.state, 'claude-hook.json')
        old = os.path.join(self.tmp.name, 'old', 'claude_tee.py')
        piped = 'bash -c "python3 -I /old/claude_tee.py --none | tr a-z A-Z"'
        cases = (  # (statusLine before the install at `old`, then the user's command)
            ({'type': 'command', 'command': 'bash ~/sl.sh'}, f"python3 -I {shlex.quote(old)} --command 'bash ~/sl2.sh'"),
            ({'type': 'command', 'command': 'bash ~/sl.sh'}, piped),
            (None, 'python3 -I /custom/claude_tee.py --none'),  # the same shape as the hook installed over nothing
            ('no record', piped),
        )
        for original, command in cases:
            with self.subTest(command=command, original=original):
                with suppress(FileNotFoundError):
                    os.unlink(record)
                self.write_settings({} if original in (None, 'no record') else {'statusLine': original})
                if original != 'no record':
                    with mock.patch.object(cli, 'TEE', old):
                        self.assertEqual(self.quiet(cli.cmd_install_hook), 0)
                self.write_settings({'statusLine': {'type': 'command', 'command': command}})
                before = read(self.settings)
                with redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(self.quiet(cli.cmd_install_hook), 1)
                self.assertIn('left unchanged', err.getvalue())
                self.assertEqual(read(self.settings), before)
        # A wrapper of this checkout's tee in another form is already installed.
        self.write_settings({'statusLine': {'type': 'command', 'command': f'env python3 -I {cli.TEE} --none'}})
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.cmd_install_hook(None), 0)
        self.assertEqual(out.getvalue(), 'already installed\n')

    def test_fresh_install_uninstall_preserves_working_replacement(self):
        shutil.rmtree(self.config)
        self.assertEqual(self.quiet(cli.cmd_install_hook), 0)
        record = os.path.join(self.state, 'claude-hook.json')
        before_record = read(record)
        custom = os.path.join(self.tmp.name, 'claude_tee.py')
        shutil.copyfile(cli.TEE, custom)
        script = os.path.join(self.tmp.name, 'custom.py')
        with open(script, 'w') as handle:
            handle.write('print("custom line")\n')
        args = [sys.executable, '-I', '-B', custom, '--script', script]
        result = subprocess.run(args, input='{}', text=True, capture_output=True, check=True, timeout=5)
        self.assertEqual(result.stdout, 'custom line\n')
        self.write_settings({'statusLine': {'type': 'command', 'command': shlex.join(args)}})
        current = read(self.settings)
        self.assertEqual(self.quiet(cli.cmd_uninstall_hook), 0)
        self.assertEqual(read(self.settings), current)
        self.assertEqual(read(record), before_record)
        self.assertFalse(os.path.exists(self.settings + cli.BACKUP_SUFFIX))

    def test_profiles_with_shared_state_restore_independently(self):
        for other_command in ('echo one', 'echo two'):
            with self.subTest(other_command=other_command):
                one = {'type': 'command', 'command': 'echo one', 'padding': 1}
                two = {'type': 'command', 'command': other_command, 'padding': 2}
                self.write_settings({'statusLine': one})
                self.assertEqual(self.quiet(cli.cmd_install_hook), 0)
                with tempfile.TemporaryDirectory(dir=self.tmp.name) as other:
                    settings = os.path.join(other, 'settings.json')
                    with open(settings, 'w') as handle:
                        json.dump({'statusLine': two}, handle)
                    with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': other}):
                        self.assertEqual(self.quiet(cli.cmd_install_hook), 0)
                    installed = read(settings)
                    self.assertEqual(self.quiet(cli.cmd_uninstall_hook), 0)
                    self.assertEqual(read_json(self.settings), {'statusLine': one})
                    self.assertEqual(read(settings), installed)
                    record = os.path.join(self.state, 'claude-hook.json')
                    self.assertEqual(set(read_json(record)['profiles']), {os.path.realpath(settings)})
                    with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': other}):
                        self.assertEqual(self.quiet(cli.cmd_uninstall_hook), 0)
                    self.assertEqual(read_json(settings), {'statusLine': two})
                    self.assertFalse(os.path.exists(record))

    def test_legacy_record_without_backup_requires_exact_explicit_adoption(self):
        record = os.path.join(self.state, 'claude-hook.json')
        command = cli.wrapped_command(None)
        legacy = {'original_statusLine': None, 'installed_command': command}
        with open(record, 'w') as handle:
            json.dump(legacy, handle)
        self.write_settings({'statusLine': {'type': 'command', 'command': command}})
        before = read(self.settings)
        backup = self.settings + cli.BACKUP_SUFFIX
        with open(backup, 'w') as handle:
            json.dump({'statusLine': {'command': 'echo conflicting'}}, handle)
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(['install-claude-hook', '--adopt-legacy']), 1)
        self.assertIn('conflicts', err.getvalue())
        self.assertEqual(read_json(record), legacy)
        os.unlink(backup)
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.quiet(cli.cmd_uninstall_hook), 1)
        self.assertIn('--adopt-legacy', err.getvalue())
        self.assertEqual(read(self.settings), before)
        self.assertEqual(read_json(record), legacy)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['install-claude-hook', '--adopt-legacy']), 0)
        self.assertEqual(read(self.settings), before)
        profiles = read_json(record)['profiles']
        self.assertEqual(profiles, {os.path.realpath(self.settings): legacy})
        self.assertEqual(self.quiet(cli.cmd_uninstall_hook), 0)
        self.assertEqual(read_json(self.settings), {})
        self.assertFalse(os.path.exists(record))

    def test_failed_claude_repoint_leaves_recoverable_ownership(self):
        original = {'statusLine': {'type': 'command', 'command': 'echo custom'}}
        self.write_settings(original)
        old = os.path.join(self.tmp.name, 'older-checkout', 'claude_tee.py')
        with mock.patch.object(cli, 'TEE', old):
            self.assertEqual(self.quiet(cli.cmd_install_hook), 0)
        old_settings = read_json(self.settings)
        record = os.path.join(self.state, 'claude-hook.json')
        with mock.patch.object(cli, 'write_settings', side_effect=OSError('settings write denied')), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(self.quiet(cli.cmd_install_hook), 1)
        self.assertEqual(read_json(self.settings), old_settings)
        self.assertEqual(read_json(self.settings + cli.REPOINT_BACKUP_SUFFIX), old_settings)
        write = cli.write_claude_records
        def fail_final_write(path, records):
            entry = records['profiles'][os.path.realpath(self.settings)]
            if 'pending_command' not in entry:
                raise OSError('record write denied')
            write(path, records)
        with mock.patch.object(cli, 'write_claude_records', side_effect=fail_final_write), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(self.quiet(cli.cmd_install_hook), 1)
        current = read_json(self.settings)['statusLine']['command']
        self.assertEqual(current, cli.wrapped_command(original['statusLine']))
        staged = read_json(record)['profiles'][os.path.realpath(self.settings)]
        self.assertEqual(staged['pending_command'], current)
        self.assertEqual(self.quiet(cli.cmd_uninstall_hook), 0)
        self.assertEqual(read_json(self.settings), original)
        self.assertFalse(os.path.exists(record))

    def test_repoint_saves_fresh_backup(self):
        home = os.path.join(self.tmp.name, 'home')
        agy = os.path.join(home, '.gemini/antigravity-cli/settings.json')
        os.makedirs(os.path.dirname(agy))
        cases = (('claude', self.settings, 'TEE', 'claude_tee.py', cli.cmd_install_hook),
                 ('agy', agy, 'AGY_STATUSLINE', 'agy_statusline.py', cli.cmd_install_statuslines))
        with mock.patch.dict(os.environ, {'HOME': home, 'CODEX_HOME': os.path.join(home, '.codex')}):
            for name, path, attribute, script, install in cases:
                with self.subTest(name):
                    with open(path, 'w') as handle:
                        json.dump({'model': 'x'}, handle)
                    with mock.patch.object(cli, attribute, os.path.join(self.tmp.name, 'old', script)):
                        self.quiet(install)
                    first_backup = read(path + cli.BACKUP_SUFFIX)
                    settings = dict(read_json(path), model='changed since install')
                    with open(path, 'w') as handle:
                        json.dump(settings, handle)
                    record = os.path.join(self.state, 'claude-hook.json' if name == 'claude' else 'statuslines.json')
                    before = read(record)
                    with mock.patch.object(cli.shutil, 'copy2', side_effect=OSError('backup denied')), \
                            redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        install(None)
                    self.assertEqual(read(record), before)
                    self.assertEqual(read_json(path), settings)
                    with redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(install(None), 0)
                    self.assertIn('updated to this checkout', out.getvalue())
                    self.assertEqual(read(path + cli.BACKUP_SUFFIX), first_backup)
                    self.assertEqual(read_json(path + cli.REPOINT_BACKUP_SUFFIX), settings)
                    self.assertNotIn('/old/', read_json(path)['statusLine']['command'])

    def test_uninstall_without_statusline_removes_key(self):
        self.write_settings({'model': 'opus'})
        self.quiet(cli.cmd_install_hook)
        self.quiet(cli.cmd_uninstall_hook)
        self.assertEqual(read_json(self.settings), {'model': 'opus'})


if __name__ == '__main__':
    unittest.main()
