import argparse
import errno
import fcntl
import functools
import io
import json
import os
import re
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
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

from ai_usages import (__main__ as cli, agy_statusline, claude_statusline, collectors, notify,  # noqa: E402
                       statusline_common)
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


class ClaudeSaveTest(TempState):
    def session(self, limits=True):
        data = {'workspace': {'current_dir': '/secret/project/path', 'project_dir': '/secret/project'},
                'cwd': '/secret/project/path', 'context_window': {'used_percentage': 42}}
        if limits:
            data['rate_limits'] = {'five_hour': {'used_percentage': 34, 'resets_at': NOW + 600},
                                   'seven_day': {'used_percentage': 61.5, 'resets_at': NOW + 3 * 86400}}
        return data

    def test_saves_only_rate_limit_numbers(self):
        claude_statusline.save(self.session(), NOW)
        with open(os.path.join(self.state, 'claude.json')) as handle:
            text = handle.read()
        self.assertNotIn('secret', text)
        self.assertEqual(json.loads(text), {
            'captured_at': NOW,
            'five_hour': {'used_percentage': 34, 'resets_at': NOW + 600, 'captured_at': NOW},
            'seven_day': {'used_percentage': 61.5, 'resets_at': NOW + 3 * 86400, 'captured_at': NOW}})

    def test_session_without_rate_limits_keeps_previous_values(self):
        claude_statusline.save(self.session(), NOW)
        claude_statusline.save(self.session(limits=False), NOW + 60)
        claude_statusline.save({'rate_limits': {'five_hour': {'used_percentage': None}}}, NOW + 90)
        self.assertEqual(read_json(os.path.join(self.state, 'claude.json'))['captured_at'], NOW)

    def limits(self, used, resets_at):
        return {'rate_limits': {'five_hour': {'used_percentage': used, 'resets_at': resets_at}}}

    def test_redraw_with_same_or_older_values_does_not_rewrite(self):
        path = os.path.join(self.state, 'claude.json')
        claude_statusline.save(self.limits(30, NOW + 600), NOW)
        claude_statusline.save(self.limits(30, NOW + 600), NOW + 60)   # same values: first sighting kept
        claude_statusline.save(self.limits(20, NOW + 600), NOW + 90)   # an idle session's older numbers
        self.assertEqual((read_json(path)['captured_at'], read_json(path)['five_hour']['used_percentage']), (NOW, 30))
        claude_statusline.save(self.limits(35, NOW + 600), NOW + 120)  # usage grew
        self.assertEqual((read_json(path)['captured_at'], read_json(path)['five_hour']['used_percentage']), (NOW + 120, 35))
        claude_statusline.save(self.limits(2, NOW + 600 + 5 * 3600), NOW + 700)  # the next window
        self.assertEqual(read_json(path)['five_hour']['used_percentage'], 2)

    def test_reset_becoming_known_keeps_the_age_within_its_window(self):
        window = 5 * 3600
        for name, seen, reset, expected in (
                ('same window', NOW + 7200, NOW + 9000, (NOW, NOW + 7200)),
                ('new window', NOW + 86400, NOW + 86400 + window, (NOW + 86400, None)),
                ('finished window', NOW + 7200, NOW + 3600, (NOW, None))):
            with self.subTest(name):
                claude_statusline.save(self.limits(40, None), NOW)
                claude_statusline.save(self.limits(40, reset), seen)
                saved = read_json(os.path.join(self.state, 'claude.json'))['five_hour']
                self.assertEqual((saved['captured_at'], saved.get('reset_captured_at')), expected)
                os.unlink(os.path.join(self.state, 'claude.json'))

    def test_growth_in_one_window_keeps_the_age_of_the_unchanged_one(self):
        def both(five_hour):
            return {'rate_limits': {
                'five_hour': {'used_percentage': five_hour, 'resets_at': NOW + 9000},
                'seven_day': {'used_percentage': 61, 'resets_at': NOW + 86400}}}
        claude_statusline.save(both(10), NOW)
        claude_statusline.save(both(20), NOW + 7200)
        weekly = read_json(os.path.join(self.state, 'claude.json'))['seven_day']
        self.assertEqual((weekly['used_percentage'], weekly['captured_at']), (61, NOW))

    def test_equal_usage_keeps_its_age_but_corrects_the_reset(self):
        def shown(now):
            return notify.line(collectors.Claude(self.state, every=0, command=['unused']).collect(now), now)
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
                claude_statusline.save(self.limits(30, first), NOW)
                claude_statusline.save(self.limits(30, second), seen)
                self.assertIn(expected, shown(seen + 1))
                self.assertEqual(read_json(path)['five_hour']['captured_at'], NOW)
        os.unlink(path)
        claude_statusline.save(self.limits(30, NOW + 600), NOW)
        claude_statusline.save(self.limits(30, NOW + 660), NOW + 500)
        self.assertIn('5h 30% ↻0m', shown(NOW + 630))  # a small correction between the two resets

    def test_merge_window_rules(self):
        def r(used, resets_at, captured_at):
            return {'used': used, 'resets_at': resets_at, 'captured_at': captured_at}
        merge = statusline_common.merge_window
        self.assertEqual(merge(None, r(5, None, NOW))['used'], 5)
        self.assertEqual(merge(r(80, NOW + 600, NOW), r(0, None, NOW + 9))['used'], 80)
        self.assertEqual(merge(r(20, NOW + 600, NOW), r(30, None, NOW + 9)), r(30, NOW + 600, NOW + 9))
        self.assertEqual(merge(r(80, NOW + 600, NOW), r(0, None, NOW + 601))['used'], 0)
        self.assertEqual(merge(r(16, NOW + 600, NOW + 9), r(10, NOW + 1800, NOW + 60))['used'], 16)  # one window
        self.assertEqual(merge(r(90, NOW + 600, NOW + 60), r(1, NOW + 600 + 5 * 3600, NOW))['used'], 1)  # newer window

    def test_close_resets_are_two_windows_once_the_first_has_passed(self):
        def reading(used, reset, at, **more):
            return dict({'label': '5h', 'used': used, 'resets_at': reset, 'captured_at': at, 'reset_captured_at': at}, **more)

        old, new = reading(90, 1000, 500), reading(10, 2800, 1010)
        saved = statusline_common.merge_saved
        merged = functools.partial(collectors.merge_usage, now=1030, live_every=600, length=5 * 3600)
        for name, kept, expected in (
                ('new window', saved(old, new, 5 * 3600), 10),
                ('idle redraw of the finished one', saved(new, reading(90, 1000, 1020), 5 * 3600), 10),
                ('a corrected reset', saved(old, reading(10, 2800, 990), 5 * 3600), 90),
                ('a minute apart', saved(old, reading(10, 1060, 1010), 5 * 3600), 90),
                ('both over', saved(old, reading(10, 2800, 3000), 5 * 3600), 90),
                ('polled before', merged(new, old), 10),
                ('polled before, after a drop', merged(new, dict(old, used=8, dropped_from=60)), 10),
                ('late poll of the finished one', merged(new, reading(95, 1000, 1020)), 10),
                ('polled after', merged(old, new), 10)):
            with self.subTest(name):
                self.assertEqual(kept['used'], expected)

    def test_concurrent_saves_merge_both_windows(self):
        merging = threading.Event()
        contended = threading.Event()
        resume = threading.Event()
        real_merge, real_flock = claude_statusline.merge, fcntl.flock

        def merge(old, new, now):
            if new['five_hour']:
                merging.set()
                if not resume.wait(2):
                    raise TimeoutError('first writer was not released')
            return real_merge(old, new, now)

        def flock(handle, operation):
            try:
                return real_flock(handle, operation)
            except BlockingIOError:
                contended.set()
                raise

        weekly = {'rate_limits': {'seven_day': {'used_percentage': 40}}}
        with ThreadPoolExecutor(2) as pool, mock.patch.object(claude_statusline, 'merge', side_effect=merge), \
                mock.patch.object(fcntl, 'flock', side_effect=flock), mock.patch.object(statusline_common, 'LOCK_TIMEOUT', 2):
            first = pool.submit(claude_statusline.save, self.limits(30, NOW + 600), NOW)
            try:
                self.assertTrue(merging.wait(2))
                second = pool.submit(claude_statusline.save, weekly, NOW + 1)
                self.assertTrue(contended.wait(2))
            finally:
                resume.set()
            first.result(timeout=2)
            second.result(timeout=2)
        cache = read_json(os.path.join(self.state, 'claude.json'))
        self.assertEqual([cache[name]['used_percentage'] for name in claude_statusline.WINDOWS], [30, 40])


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

    def test_parse_usage_with_at_and_year(self):
        # Claude Code 2.1.358 prints the year only when it is not the current one.
        week = collectors.iso_epoch('2027-01-07T13:00:00Z')
        for at, used, progress, text, reset in (
                ('2026-12-31T18:42:00Z', (27, 5), '4h 52m', 'Dec 31 at 6:50pm', '2026-12-31T18:50:00Z'),
                ('2026-12-31T19:17:00Z', (0, 5), '7m', 'Jan 1, 2027 at 12:10am', '2027-01-01T00:10:00Z')):
            with self.subTest(text=text):
                lines = (f'Current session: {used[0]}% used · {progress} of 5h · resets {text} (UTC)\n'
                         f'Current week (all models): {used[1]}% used · day 1 of 7 · resets Jan 7, 2027 at 1pm (UTC)\n')
                self.assertEqual(collectors.claude_usage_windows(lines, collectors.iso_epoch(at)), [
                    {'label': '5h', 'used': used[0], 'resets_at': collectors.iso_epoch(reset)},
                    {'label': '7d', 'used': used[1], 'resets_at': week, 'reset_hour': week}])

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
        self.assertEqual(collectors.claude_reset('Jan 2 at 4pm (UTC)', now), collectors.iso_epoch('2027-01-02T16:00:00Z'))
        self.assertEqual(collectors.claude_reset('Dec 1, 2026 at 4pm (UTC)', now),
                         collectors.iso_epoch('2026-12-01T16:00:00Z'))  # a printed year is not moved forward
        self.assertIsNone(collectors.claude_reset('Dec 31, 4pm (Europe/Berlin)', now))
        self.assertIsNone(collectors.claude_reset('Dec 31 at 4pm (Europe/Berlin)', now))
        self.assertIsNone(collectors.claude_reset('soon', now))

    def test_hour_only_reset_keeps_precise_same_window_time(self):
        now = collectors.iso_epoch('2026-12-06T16:05:00Z')
        reset = collectors.iso_epoch('2026-12-06T16:45:00Z')
        for text in ('4pm (UTC)', 'Dec 6, 4pm (UTC)'):
            self.assertIsNone(collectors.claude_reset(text, now))
        live = collectors.Claude(self.state, command=self.fake_claude('Current session: 11% used · resets 4pm (UTC)'))
        window = live.collect(now)['windows'][0]
        self.assertEqual((window['used'], window['resets_at']), (11, None))
        claude_statusline.save({'rate_limits': {'five_hour': {'used_percentage': 20, 'resets_at': reset}}}, now + 30)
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
        claude_statusline.save({'rate_limits': {'five_hour': {'used_percentage': 11, 'resets_at': exact}}},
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
        live = collectors.Claude(self.state, every=180, command=self.fake_claude(USAGE_TEXT))
        live.collect(NOW)
        claude_statusline.save({'rate_limits': {'five_hour': {'used_percentage': 20}}}, NOW + 30)
        provider = live.collect(NOW + 60)  # cached live read is older than the status line
        self.assertEqual((provider['captured_at'], provider['windows'][0]['used']), (NOW + 30, 20))
        self.assertEqual(live.collect(NOW + 200)['captured_at'], NOW + 200)

    def test_stale_redraw_does_not_beat_live_read(self):
        live = collectors.Claude(self.state, command=self.fake_claude(USAGE_TEXT))
        resets = live.collect(NOW)['windows'][0]['resets_at']  # live: 5h 16%
        claude_statusline.save({'rate_limits': {'five_hour': {'used_percentage': 9}}}, NOW + 10)
        self.assertEqual(live.collect(NOW + 15)['windows'][0]['used'], 16)
        claude_statusline.save({'rate_limits': {'five_hour': {'used_percentage': 10, 'resets_at': resets + 30}}},
                        NOW + 30)
        provider = live.collect(NOW + 60)
        self.assertEqual((provider['windows'][0]['used'], provider['captured_at']), (16.0, NOW))
        claude_statusline.save({'rate_limits': {'five_hour': {'used_percentage': 4, 'resets_at': resets + 5 * 3600}}},
                        NOW + 90)
        self.assertEqual(live.collect(NOW + 120)['windows'][0]['used'], 4)  # a later window wins

    def test_no_reset_redraw_can_take_over_when_live_read_expires(self):
        live = collectors.Claude(self.state, command=['fake-claude'])
        with mock.patch.object(live, 'run', side_effect=[
                ([{'label': '5h', 'used': 45, 'resets_at': None}], None),
                (None, 'live read failed')]):
            self.assertEqual(live.collect(NOW)['windows'][0]['used'], 45)
            claude_statusline.save({'rate_limits': {'five_hour': {'used_percentage': 20}}}, NOW + 5)
            self.assertEqual(live.collect(NOW + 10)['windows'][0]['used'], 45)
            self.assertEqual(live.collect(NOW + live.poller.every)['windows'][0]['used'], 20)

    def test_partial_live_read_keeps_weekly_age_until_confirmed(self):
        reset = NOW + 86400
        claude_statusline.save({'rate_limits': {'seven_day': {'used_percentage': 96.4, 'resets_at': reset}}},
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
        claude_statusline.save({'rate_limits': {'seven_day': {'used_percentage': used, 'resets_at': resets_at}}}, now)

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

    def stored_live(self):
        return {window['label']: window for window in self.stored('claude-live.json')['windows']}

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
        self.assertEqual(self.stored('claude-live.json'), {'captured_at': now, 'windows': [{
            'label': '7d', 'used': 8, 'resets_at': reset, 'reset_hour': reset, 'captured_at': now,
            'dropped_from': 100}]})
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
            provider = live.collect(NOW + live.poller.every)
            self.assertEqual((self.weekly(provider), provider['note']), ((8, reset, NOW), 'live read failed'))

    def test_newer_live_read_decides_the_reset(self):
        reset = NOW + 86400
        for used, resets_at, expected in ((8, None, None), (45, None, reset), (8, reset - 7200, reset - 7200)):
            with self.subTest(used=used, resets_at=resets_at):
                self.save_raw({'used_percentage': 40, 'resets_at': reset, 'captured_at': NOW - 60})
                if os.path.exists(os.path.join(self.state, 'claude-live.json')):
                    os.unlink(os.path.join(self.state, 'claude-live.json'))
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
                    claude_statusline.save({'rate_limits': {'five_hour': {
                        'used_percentage': used, 'resets_at': resets_at}}}, now)
                live = collectors.Claude(self.state, command=['fake-claude'])
                answers = [(collectors.claude_usage_windows('Current session: ' + line, at), None) for line, at in (
                    (text, noon), ('1% used · resets 6pm (UTC)', noon + 4000))] + [(None, 'failed')] * 2
                with mock.patch.object(live, 'run', side_effect=answers):
                    redraw(100, saved_reset, noon - 60)
                    self.assertEqual(live.collect(noon)['windows'][0]['used'], 8)
                    self.assertEqual(live.collect(noon + 4000)['windows'][0]['used'], 1)
                    for step, used in enumerate((20, 100), 1):
                        redraw(used, evening, noon + 4000 + live.poller.every * step)
                        self.assertEqual(live.collect(noon + 4001 + live.poller.every * step)['windows'][0]['used'], used)

    def test_partial_polls_keep_the_other_window_and_the_old_high(self):
        reset = NOW + 86400
        self.save_weekly(100, reset, NOW - 60)
        live = self.polls([('7d', 20, reset)], [('5h', 5, NOW + 9000)], [('7d', 30, reset)], [('7d', 100, reset)])
        for step, expected in enumerate(((20, 100), (20, 100), (30, 100), (100, None))):
            live.collect(NOW + step, force=True)
            window = self.stored_live()['7d']
            self.assertEqual((window['used'], window.get('dropped_from')), expected)
        self.assertEqual(self.stored_live()['5h']['used'], 5)

    def test_overlapping_polls_keep_the_newer_read(self):
        reset = NOW + 86400
        clock = [NOW]
        live, status = self.polls([('7d', 30, reset), ('5h', 5, None)]), self.polls([('7d', 9, reset)])
        live.poller.clock = lambda: clock[0]
        publish = live.poller.publish

        def delayed(*args):
            status.collect(NOW + 15)  # `ai-usages status` ends later and saves first
            clock[0] = NOW + 20
            publish(*args)
        with mock.patch.object(live.poller, 'publish', delayed):
            provider = live.collect(NOW)
        self.assertEqual(self.weekly(provider), (9, reset, NOW + 15))
        self.assertEqual({label: w['used'] for label, w in self.stored_live().items()}, {'7d': 9, '5h': 5})

    def test_live_file_is_ignored_when_invalid_or_not_refreshable(self):
        reset, path = NOW + 86400, os.path.join(self.state, 'claude-live.json')
        self.save_raw({'used_percentage': 40, 'resets_at': reset, 'captured_at': NOW - 60})
        good = {'label': '7d', 'used': 8, 'resets_at': reset, 'captured_at': NOW - 30}

        def shown(window, at=NOW - 30, **options):
            with open(path, 'w') as handle:
                json.dump({'captured_at': at, 'windows': [window]}, handle)
            live = collectors.Claude(self.state, **dict({'command': ['fake-claude']}, **options))
            with mock.patch.object(live, 'run', return_value=(None, 'failed')):
                return self.weekly(live.collect(NOW))[0]
        self.assertEqual(shown(good), 8)
        self.assertEqual(shown(dict(good, reset_hour=reset, dropped_from=90)), 8)
        for change in ({'used': '8'}, {'used': float('nan')}, {'captured_at': None}, {'captured_at': NOW + 60},
                       {'resets_at': 'x'}, {'dropped_from': 'y'}, {'label': 'account'}, {'account': 1}):
            with self.subTest(change=change):
                self.assertEqual(shown(dict(good, **change)), 40)
        self.assertEqual(shown(good, at=NOW + 60), 40)
        self.assertEqual(shown(good, every=0), 40)
        with mock.patch.object(collectors, 'tool', return_value=None):
            self.assertEqual(shown(good, command=None), 40)

    def test_a_partial_poll_by_status_keeps_a_window_that_could_not_be_saved(self):
        reset = NOW + 86400
        self.save_weekly(100, reset, NOW - 60)
        live = self.polls([('5h', 21, None), ('7d', 62, reset)], None, [('5h', 40, None)])
        with mock.patch.object(collectors, 'write_json', side_effect=PermissionError):
            live.collect(NOW)
        self.polls([('5h', 39, None)]).collect(NOW + 60, force=True)
        self.assertNotIn('7d', self.stored_live())
        self.save_weekly(99, reset, NOW + 70)  # an idle session's number from before the drop
        for offset, note in ((90, None), (660, 'live read failed')):
            provider = live.collect(NOW + offset)
            self.assertEqual((provider['windows'][0]['used'], self.weekly(provider), provider['note']),
                             (39, (62, reset, NOW), note))
        live.collect(NOW + 1260)
        self.assertEqual({label: (w['used'], w.get('dropped_from')) for label, w in self.stored_live().items()},
                         {'5h': (40, None), '7d': (62, 100)})

    def test_unwritable_live_file_keeps_the_read_in_memory(self):
        reset = NOW + 86400
        self.save_weekly(100, reset, NOW - 60)
        live = self.polls([('7d', 8, reset)], None)
        with mock.patch.object(collectors, 'write_json', side_effect=PermissionError):
            live.collect(NOW)
        self.assertEqual(self.weekly(live.collect(NOW + live.poller.every)), (8, reset, NOW))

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
        kept = collectors.merge_usage(saved, live, noon + later, 180, 5 * 3600)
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

    def test_a_later_reading_from_after_the_live_reset_is_a_new_window(self):
        for name, saved, live, expected in (
                ('after the reset', (10, 3000, 130), '90% used · resets 12:02pm (UTC)', (10, 3000)),
                ('at the reset', (10, 3000, 100), '90% used · resets 12:02pm (UTC)', (10, 3000)),
                ('before the reset', (10, 3000, 90), '90% used · resets 12:02pm (UTC)', (90, 100)),
                ('minutes only', (10, 159, 130), '90% used · resets 12:02pm (UTC)', (90, 100)),
                ('hour only', (10, 3000, 130), '90% used · resets 12pm (UTC)', (90, 3000)),
                ('also over', (10, 120, 130), '90% used · resets 12:02pm (UTC)', (90, 100))):
            with self.subTest(name):
                self.assertEqual(self.merged(saved, live, 140), expected)

    def test_live_failure_keeps_statusline_with_note(self):
        claude_statusline.save({'rate_limits': {'five_hour': {'used_percentage': 20}}}, NOW)
        provider = collectors.Claude(self.state, command=self.fake_claude('error', code=1)).collect(NOW + 5)
        self.assertEqual(provider['windows'][0]['used'], 20)
        self.assertIn('exit 1', provider['note'])
        empty = collectors.Claude(os.path.join(self.tmp.name, 'none'), command=self.fake_claude('', code=1))
        os.makedirs(empty.state)
        self.assertIn('exit 1', empty.collect(NOW)['note'])


class ClaudeCollectorTest(TempState):
    def collect(self, **options):
        return collectors.Claude(self.state, **dict({'every': 0, 'command': ['unused']}, **options)).collect(NOW)

    def test_missing_file_is_unknown_not_zero(self):
        provider = self.collect()
        self.assertEqual(provider['windows'], [])
        self.assertIn('no data', provider['note'])

    def test_reads_saved_values(self):
        claude_statusline.save({'rate_limits': {'five_hour': {'used_percentage': 34}}}, NOW)
        provider = self.collect()
        self.assertEqual(provider['captured_at'], NOW)
        self.assertEqual(provider['windows'][0], {'label': '5h', 'used': 34, 'resets_at': None, 'captured_at': NOW})
        self.assertEqual(provider['windows'][1]['used'], None)


class CodexTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.codex = collectors.Codex(self.home, every=0)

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
        codex = collectors.Codex(self.tmp.name, live=live, every=180)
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

    def test_another_bucket_counts_only_without_the_main_one(self):
        limits = dict(LIVE_RESULT['rateLimits'], limitId='acct-secret')
        with tempfile.TemporaryDirectory() as state:
            for home, used in ((self.tmp.name, 90), (state, 0)):  # with and without a logged main bucket
                live = mock.Mock(return_value=({'rateLimits': limits}, None))
                codex = collectors.Codex(home, live=live, state=state)
                self.assertEqual(codex.collect(NOW, force=True)['windows'][0]['used'], used)
            saved = read(os.path.join(state, 'codex-live.json'))
        self.assertIs(json.loads(saved)['preferred'], False)
        self.assertNotIn('acct-secret', saved)

    def polls(self, state, *answers):
        """A collector without logs whose polls report (limit id, percent)."""
        live = mock.Mock(side_effect=[({'rateLimits': {'limitId': bucket, 'primary': {
            'usedPercent': used, 'windowDurationMins': 300}}}, None) for bucket, used in answers])
        return collectors.Codex(os.path.join(state, 'codex'), live=live, state=state), live

    def shown(self, codex, offset, **options):
        provider = codex.collect(NOW + offset, **options)
        return provider['windows'][0]['used'], provider['captured_at'] - NOW

    def test_a_poll_with_only_another_bucket_keeps_the_main_one(self):
        with tempfile.TemporaryDirectory() as state:
            codex, live = self.polls(state, ('codex', 23), ('other', 70), ('codex', 45))
            self.assertEqual(self.shown(codex, 0), (23, 0))
            self.assertEqual(self.shown(codex, 600), (23, 0))
            restarted, unused = self.polls(state)
            for each in (codex, restarted):  # the poll still counts for the schedule
                self.assertEqual(self.shown(each, 1199), (23, 0))
            self.assertEqual((live.call_count, unused.call_count), (2, 0))
            day = os.path.join(state, 'codex', 'sessions', time.strftime('%Y/%m/%d', time.localtime(NOW)))
            os.makedirs(day)
            with open(os.path.join(day, 'rollout-a.jsonl'), 'w') as handle:
                handle.write(codex_line(time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(NOW + 300)), primary=30))
            self.assertEqual(self.shown(codex, 1199), (30, 300))  # newer than the main reading
            self.assertEqual(self.shown(codex, 1200), (45, 1200))

    def test_another_bucket_polled_by_status_keeps_a_main_one_that_could_not_be_saved(self):
        with tempfile.TemporaryDirectory() as state:
            codex, live = self.polls(state, ('codex', 23), ('other', 71))
            with mock.patch.object(collectors, 'write_json', side_effect=OSError):
                self.assertEqual(self.shown(codex, 0), (23, 0))
            self.assertEqual(self.shown(self.polls(state, ('other', 70))[0], 60, force=True), (70, 60))
            self.assertEqual(self.shown(codex, 659), (23, 0))
            self.assertEqual(live.call_count, 1)
            self.assertEqual(self.shown(codex, 660), (23, 0))
            self.assertEqual(self.shown(self.polls(state)[0], 700), (23, 0))

    def test_an_answer_without_limits_is_an_error(self):
        live = mock.Mock(return_value=({'rateLimits': {'primary': {}}}, None))
        provider = collectors.Codex(self.tmp.name, live=live).collect(NOW)
        self.assertEqual((provider['windows'][0]['used'], provider['note']), (90, 'codex app-server gave no rate limits'))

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
        windows = collectors.agy_windows(AGY_OUTPUT)
        self.assertEqual([(w['label'], w['used']) for w in windows], [('5h', 2.0), ('7d', 0.0)])
        self.assertEqual(windows[0]['resets_at'], collectors.iso_epoch('2026-12-06T12:03:50Z'))
        no_reset = collectors.agy_windows('Gemini Models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z\n')
        self.assertEqual(no_reset[0]['resets_at'], None)
        self.assertEqual(collectors.agy_windows('Claude and GPT models\tWeekly Limit Remaining\t90%\t2026-12-13T07:03:50Z\n'), [])

    def test_failure_keeps_last_good_and_notes_error(self):
        agy = collectors.Antigravity(every=1, command=['fake-agy'])
        with mock.patch.object(agy, 'run', return_value=(collectors.agy_windows(AGY_OUTPUT), None)):
            self.assertEqual(agy.collect(NOW)['captured_at'], NOW)
        with mock.patch.object(agy, 'run', return_value=(None, 'agy failed: TimeoutExpired')):
            provider = agy.collect(NOW + 10)
        self.assertEqual(provider['captured_at'], NOW)
        self.assertIn('TimeoutExpired', provider['note'])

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
        provider = agy.collect(NOW)
        self.assertEqual(provider['windows'], [])
        self.assertIn('no usage', provider['note'])


class AntigravityStatuslineTest(TempState):
    def write_statusline(self, captured_at):
        with open(os.path.join(self.state, 'agy-statusline.json'), 'w') as handle:
            json.dump({'captured_at': captured_at, 'quota': {
                '3p-5h': {'remaining_fraction': 0.1, 'reset_in_seconds': 50},
                'gemini-weekly': {'remaining_fraction': 0.75, 'reset_in_seconds': 0},
                'gemini-5h': {'remaining_fraction': 0.9, 'reset_in_seconds': 18600}}}, handle)

    def agy(self):
        agy = collectors.Antigravity(every=180, state=self.state, command=['fake-agy'])
        run = self.enterContext(mock.patch.object(agy, 'run', return_value=(collectors.agy_windows(AGY_OUTPUT), None)))
        return agy, run

    def test_polls_at_a_fixed_interval_and_force_moves_the_next_one(self):
        agy, run = self.agy()
        calls = []
        for offset in range(0, 1801, 30):
            count = run.call_count
            agy.collect(NOW + offset, force=offset in (0, 600))
            if run.call_count > count:
                calls.append(offset)
        self.assertEqual(calls, [0, 180, 360, 540, 600, 780, 960, 1140, 1320, 1500, 1680])

    def test_every_tool_is_polled_every_ten_minutes_by_default(self):
        collector = collectors.Collector(self.state)
        self.assertEqual([tool.poller.every for tool in (collector.claude, collector.codex, collector.agy)], [600] * 3)
        with mock.patch.object(cli, 'cmd_run', return_value=0) as run:
            cli.main(['run'])
        self.assertEqual(run.call_args.args[0].poll_interval, 600)

    def test_active_statusline_does_not_postpone_the_poll(self):
        agy, run = self.agy()
        agy.collect(NOW)
        for offset in (60, 120, 170):
            self.write_statusline(NOW + offset)
            reading = agy.collect(NOW + offset)
            self.assertEqual(reading['captured_at'], NOW + offset)
        run.assert_called_once()
        self.assertEqual(agy.collect(NOW + 180)['captured_at'], NOW + 180)
        self.assertEqual(run.call_count, 2)

    def test_failures_keep_the_interval_and_age_or_unknown(self):
        agy, run = self.agy()
        run.return_value = None, 'agy failed: TimeoutExpired'
        for offset in (0, 180, 360):
            provider = agy.collect(NOW + offset)
            self.assertIn('AGY ?', notify.headline(provider, NOW + offset))
            self.assertIn('TimeoutExpired', provider['note'])
        self.assertEqual(run.call_count, 3)
        run.return_value = collectors.agy_windows(AGY_OUTPUT), None
        agy.collect(NOW + 400, force=True)
        run.return_value = None, 'agy failed: TimeoutExpired'
        provider = agy.collect(NOW + 760)
        self.assertEqual(run.call_count, 5)
        self.assertEqual(provider['captured_at'], NOW + 400)
        self.assertNotIn('old)', notify.line(provider, NOW + 760))
        self.assertIn('(16m old)', notify.line(provider, NOW + 400 + 16 * 60))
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
        reading = agy.collect(NOW)
        self.assertEqual(reading['windows'][0]['used'], 2)
        self.assertEqual(read(path), before)
        subprocess.run([sys.executable, '-I', '-B', hook], input=payload, text=True, check=True,
                       stdout=subprocess.DEVNULL)
        self.assertNotEqual(read(path), before)

    def test_newer_statusline_is_shown_until_the_next_poll(self):
        agy, run = self.agy()
        agy.collect(NOW - 60)
        self.write_statusline(NOW - 30)
        provider = agy.collect(NOW)
        run.assert_called_once()
        self.assertEqual(provider['captured_at'], NOW - 30)
        self.assertEqual([(w['label'], round(w['used']), w['resets_at']) for w in provider['windows']],
                         [('5h', 10, NOW - 30 + 18600), ('7d', 25, collectors.iso_epoch('2026-12-13T07:03:50Z'))])

    def test_stale_statusline_or_force_runs_agy(self):
        self.write_statusline(NOW - 600)
        agy, run = self.agy()
        self.assertEqual(agy.collect(NOW)['captured_at'], NOW)
        self.write_statusline(NOW + 5)
        agy.collect(NOW + 10, force=True)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(agy.collect(NOW + 20)['captured_at'], NOW + 10)  # the forced run is newer
        self.write_statusline(NOW + 30)
        self.assertEqual(agy.collect(NOW + 40)['captured_at'], NOW + 30)
        self.assertEqual(run.call_count, 2)

    def test_no_statusline_file_runs_agy(self):
        agy, run = self.agy()
        agy.collect(NOW)
        run.assert_called_once()

    def test_statusline_written_during_the_tick_is_used(self):
        agy, run = self.agy()
        agy.collect(NOW)
        self.write_statusline(NOW + 35)  # saved while Claude and Codex were being read
        agy.poller.clock = lambda: NOW + 36
        self.assertEqual(agy.collect(NOW + 30)['captured_at'], NOW + 35)
        run.assert_called_once()

    def test_poll_interval_zero_never_runs_agy(self):
        agy, run = self.agy()
        agy.poller.every = 0
        self.assertIn('no data yet', agy.collect(NOW, force=True)['note'])
        self.write_statusline(NOW - 600)
        self.assertEqual(agy.collect(NOW, force=True)['captured_at'], NOW - 600)
        self.assertEqual(agy.collect(NOW + 30)['captured_at'], NOW - 600)
        run.assert_not_called()


class AntigravitySyncTest(TempState):
    RESET = '2026-12-06T12:03:50Z'

    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.state, 'agy-live.json')
        self.agy, self.run = self.client()

    def client(self):
        agy = collectors.Antigravity(every=180, command=['fake-agy'], state=self.state)
        run = self.enterContext(mock.patch.object(agy, 'run', return_value=self.live(30)))
        return agy, run

    def live(self, used):
        return collectors.agy_windows(AGY_OUTPUT.replace('98%', f'{100-used}%')), None

    def draw(self, at, used, reset=RESET, weekly=None):
        quota = {'gemini-5h': {'remaining_fraction': 1 - used / 100, 'reset_time': reset,
                               'reset_in_seconds': 600}}
        if weekly is not None:
            quota['gemini-weekly'] = {'remaining_fraction': 1 - weekly / 100}
        agy_statusline.save({'quota': quota}, NOW + at)

    def check(self, offset, used, stamp, force=False, client=None):
        provider = (client or self.agy).collect(NOW + offset, force=force)
        self.assertAlmostEqual(provider['windows'][0]['used'], used)
        self.assertEqual(provider['captured_at'], NOW + stamp)
        return provider

    def test_overlapping_write_cannot_undo_refresh_even_after_redraw(self):
        clock = [NOW + 5]
        self.agy.poller.clock = lambda: clock[0]
        self.draw(3, 12)  # after tick start, during other providers

        def slow_poll(command, now):
            self.draw(10, 10)
            clock[0] = NOW + 40
            return self.live(30)

        self.run.side_effect = slow_poll
        self.check(0, 30, 40, force=True)
        clock[0] = NOW + 70
        self.check(70, 30, 40)
        self.draw(80, 10, '2026-12-06T12:03:51Z')
        clock[0] = NOW + 90
        self.check(90, 30, 40)
        self.assertEqual(self.run.call_count, 1)

    def test_steady_redraws_do_not_postpone_polls(self):
        self.draw(-1, 10)
        attempts = []
        for offset in range(0, 901, 30):
            calls = self.run.call_count
            self.draw(offset, 10, self.RESET if offset % 60 else None)
            p = self.agy.collect(NOW + offset, force=not offset)
            if calls != self.run.call_count:
                attempts.append(offset)
            self.assertEqual(p['windows'][0]['used'], 30)
            self.assertEqual(p['captured_at'], NOW + attempts[-1])
        self.assertEqual(attempts, [0, 180, 360, 540, 720, 900])

    def test_conflicting_sessions_wait_for_a_poll(self):
        start = 3600  # the window has begun: it resets in less than five hours
        self.draw(start - 5, 30)
        self.run.return_value = self.live(32)
        self.check(start, 32, start, force=True)
        for offset in range(start + 30, start + 540, 30):
            self.draw(offset, 30 if offset % 60 else 10)
            self.check(offset, 32, offset // 180 * 180)
        self.run.return_value = self.live(8)
        polled = start + 540
        self.check(polled, 8, polled)
        self.assertEqual(self.run.call_count, 4)
        for step, (used, reset, shown) in enumerate(((7, self.RESET, 8), (15, self.RESET, 8), (32, self.RESET, 8),
                                                     (33, self.RESET, 33), (1, '2026-12-06T17:03:50Z', 1))):
            at = polled + 10 + step
            self.draw(at, used, reset)
            self.check(at, shown, polled if shown == 8 else at)

    def test_idle_session_cannot_undo_a_drop_even_after_a_restart(self):
        start = 3600
        self.draw(start - 60, 60)
        self.run.return_value = self.live(8)
        self.check(start, 8, start, force=True)
        self.assertEqual(read_json(self.path)['windows'][0]['dropped_from'], 60)
        for step, (used, reset) in enumerate(((60, self.RESET), (60, '2026-12-06T12:04:00Z'), (59, None), (20, None))):
            self.draw(start + 10 + step, used, reset)
            self.check(start + 10 + step, 8, start)
        restarted, run = self.client()
        self.check(start + 60, 8, start, client=restarted)
        run.assert_not_called()
        self.draw(start + 70, 61)
        self.check(start + 70, 61, start + 70, client=restarted)

    def test_a_short_countdown_after_the_polled_reset_is_a_new_window(self):
        end = int(collectors.iso_epoch(self.RESET) - NOW)
        for name, high in (('poll', None), ('poll after a drop', 95)):
            with self.subTest(name):
                shutil.rmtree(self.state)
                os.mkdir(self.state)
                agy, run = self.client()
                if high:
                    self.draw(end - 90, high)
                run.return_value = self.live(90)
                self.check(end - 60, 90, end - 60, force=True, client=agy)
                self.draw(end - 10, 10, None)  # the polled window is still active
                self.check(end - 5, 90, end - 60, client=agy)
                os.unlink(os.path.join(self.state, 'agy-statusline.json'))
                self.draw(end + 10, 20, None)
                provider = self.check(end + 15, 20, end + 10, client=agy)
                self.assertIsNone(provider['windows'][0]['resets_at'])  # a countdown alone may be a cached one
                run.assert_called_once()

    def test_windows_are_merged_and_aged_apart(self):
        self.check(0, 30, 0, force=True)
        self.draw(30, 10, weekly=40)  # lower in one window, higher in the other
        provider = self.agy.collect(NOW + 40)
        self.assertEqual([(w['label'], round(w['used']), w['captured_at'] - NOW) for w in provider['windows']],
                         [('5h', 30, 0), ('7d', 40, 30)])
        self.run.return_value = None, 'timeout'
        self.assertEqual(notify.line(self.agy.collect(NOW + 910), NOW + 910),
                         'AGY: 5h 30% ↻4h55m (15m old) · 7d 40% ↻6d [timeout]')

    def test_a_finished_window_that_a_later_poll_leaves_out_is_unknown(self):
        end = int(collectors.iso_epoch(self.RESET) - NOW)
        self.draw(end - 120, 60)
        self.check(end - 100, 30, end - 100, force=True)
        windows, error = self.live(30)
        self.run.return_value = [window for window in windows if window['label'] == '7d'], error
        for at, expected in ((end - 50, '5h 30% ↻0m'), (end + 5, '5h ?')):
            text = notify.line(self.agy.collect(NOW + at, force=True), NOW + at)
            self.assertIn(expected + ' · 7d', text)
        self.draw(end + 20, 4, '2026-12-06T17:03:50Z')  # a new session reading counts again
        self.assertIn('5h 4% ', notify.line(self.agy.collect(NOW + end + 30), NOW + end + 30))

    def test_a_disabled_window_is_unknown_until_a_poll_or_a_later_window(self):
        end = int(collectors.iso_epoch(self.RESET) - NOW)
        used_up = AGY_OUTPUT.replace('\t100%\t', '\t0%\t')  # the weekly limit, with the 5h line that agy then prints
        disabled = re.sub(r'(Gemini Models\tFive Hour[^\t]*\t)[^\n]*', r'\1disabled\t', used_up)
        start = end - 4 * 3600
        self.draw(start, 68)
        self.check(start, 30, start, force=True)
        self.run.return_value = collectors.agy_windows(disabled), None

        def shown(at, client=self.agy, **options):
            return notify.headline(client.collect(NOW + at, **options), NOW + at)

        self.assertEqual(shown(start + 60, force=True), 'AGY ?/100⚠')
        self.run.return_value = None, 'timeout'
        for step, (used, reset) in enumerate(((68, self.RESET), (75, self.RESET), (20, None))):  # idle sessions
            self.draw(start + 70 + step, used, reset)
            self.assertEqual(shown(start + 70 + step), 'AGY ?/100⚠')
        self.assertIn('5h ? · 7d 100%⚠ ↻6d (16m old)', notify.line(self.agy.collect(NOW + start + 1020), NOW + start + 1020))
        restarted, run = self.client()
        run.return_value = None, 'timeout'
        self.assertEqual(shown(start + 400, restarted), 'AGY ?/100⚠')
        self.draw(end + 60, 3, '2026-12-06T17:04:50Z')  # a window that began after the poll
        self.assertEqual(shown(end + 70, restarted), 'AGY 3/100⚠')
        run.return_value = collectors.agy_windows(AGY_OUTPUT.replace('98%', '88%').replace('T12:03:50Z', 'T17:04:50Z')), None
        self.assertEqual(shown(end + 80, restarted, force=True), 'AGY 12/0')

        self.assertEqual([w['label'] for w in collectors.agy_windows(disabled.replace('disabled', 'unavailable'))], ['7d'])
        # Nor does an older reading of a window that, by a slow clock, begins after the poll, or a finished one.
        poll = {'label': '5h', 'used': None, 'resets_at': None, 'captured_at': NOW}
        for captured, reset in ((NOW - 60, NOW + 5 * 3600 + 30), (NOW + 6 * 3600, NOW + 5 * 3600 + 30)):
            saved = {'used': 68, 'resets_at': reset, 'captured_at': captured, 'reset_captured_at': captured}
            self.assertIs(collectors.merge_usage(saved, poll, NOW + 6 * 3600, 600, 5 * 3600), poll)
        everything = [{'label': label, 'used': None, 'resets_at': None} for label in ('5h', '7d')]
        run.return_value = everything, None
        self.assertEqual(shown(end + 90, restarted, force=True), 'AGY ?/?')
        self.assertEqual(shown(end + 95, self.client()[0]), 'AGY ?/?')
        record = read_json(self.path)
        self.assertEqual([collectors.live_reading(tool, record, NOW + end + 95) for tool in ('agy', 'claude')], [record, None])

    def test_a_window_without_a_value_is_unknown(self):
        self.agy.poller.every = 0
        self.draw(0, 10)
        self.assertEqual(notify.render([self.agy.collect(NOW)], NOW), ('AGY 10/?', 'AGY: 5h 10% ↻5h10m · 7d ?'))

    def test_changing_sessions_do_not_postpone_polls_even_after_failure(self):
        self.run.return_value = None, 'timeout'
        attempts = []
        for offset in range(0, 901, 30):
            before = self.run.call_count
            self.draw(offset, 30 + offset / 100)
            self.check(offset, 30 + offset / 100, offset, force=offset == 600)
            if before != self.run.call_count:
                attempts.append(offset)
        self.assertEqual(attempts, [0, 180, 360, 540, 600, 780])

    def test_failure_rechecks_hook_but_sessions_do_not_clear_the_error(self):
        def failed(command, now):
            self.draw(5, 10)
            return None, 'timeout'
        self.run.side_effect = failed
        self.agy.poller.clock = lambda: NOW + 10
        self.assertEqual(self.check(0, 10, 5, force=True)['note'], 'timeout')
        self.agy.poller.clock = None
        self.draw(20, 10)
        self.assertEqual(self.check(30, 10, 5)['note'], 'timeout')
        self.draw(40, 20)
        self.assertEqual(self.check(60, 20, 40)['note'], 'timeout')

    def test_status_poll_is_shared_once_and_moves_the_next_poll(self):
        for offset in (0, 180, 360):
            self.agy.collect(NOW + offset, force=not offset)
        status, poll = self.client()
        poll.return_value = self.live(20)
        self.check(400, 20, 400, force=True, client=status)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        self.assertEqual(set(read_json(self.path)), {'captured_at', 'windows'})
        self.assertEqual([set(w) for w in read_json(self.path)['windows']],
                         [{'label', 'used', 'resets_at', 'captured_at'}] * 2)
        self.check(430, 20, 400)
        self.check(579, 20, 400)
        self.assertEqual(self.run.call_count, 3)
        self.check(580, 30, 580)
        restarted, run = self.client()
        self.check(610, 30, 580, client=restarted)
        run.assert_not_called()

    def test_stale_fallback_and_shared_result_do_not_hide_later_failure(self):
        self.draw(-600, 10)
        self.run.return_value = None, 'timeout'
        self.assertEqual(self.check(0, 10, -600)['note'], 'timeout')
        self.run.assert_called_once()
        status, _ = self.client()
        self.check(5, 30, 5, force=True, client=status)
        self.assertIsNone(self.check(30, 30, 5)['note'])
        self.assertEqual(self.check(60, 30, 5, force=True)['note'], 'timeout')
        self.assertEqual(self.check(90, 30, 5)['note'], 'timeout')
        self.assertEqual(self.run.call_count, 2)

    def test_expired_redraw_rejected_and_rollover_accepted(self):
        self.check(0, 30, 0, force=True)
        self.draw(5, 92, '2026-12-06T06:53:20Z')
        self.check(10, 30, 0)
        self.draw(20, 90, '2026-12-06T12:03:50Z')
        self.check(30, 90, 20)
        self.draw(40, 10, '2026-12-06T12:03:51Z')
        self.check(50, 90, 20)  # keep the last accepted hook, not the live floor
        self.draw(60, 1, '2026-12-06T17:03:50Z')
        self.check(70, 1, 60)
        self.run.assert_called_once()

    def test_continuous_updates_respect_long_poll_interval(self):
        self.agy.poller.every = 3600
        self.check(0, 30, 0, force=True)
        for offset in (60, 1800, 3599):
            self.draw(offset, 30 + offset / 100)
            self.check(offset, 30 + offset / 100, offset)
        self.run.assert_called_once()
        self.draw(3600, 70)
        self.check(3600, 30, 3600)
        self.assertEqual(self.run.call_count, 2)

    def test_corrupt_and_future_cache_repaired_and_clock_rollback_repolls(self):
        for offset, stamp, value in [(0, NOW - 1, True), (1, NOW + 300, 40)]:
            with open(self.path, 'w') as handle:
                json.dump({'captured_at': stamp, 'windows': [
                    {'label': '5h', 'used': value, 'resets_at': None, 'captured_at': stamp}]}, handle)
            agy, run = self.client()
            self.check(offset, 30, offset, client=agy)
            run.assert_called_once()
            self.assertEqual(read_json(self.path)['captured_at'], NOW + offset)
        self.draw(300, 80)
        self.check(-60, 30, -60, client=agy)
        self.assertEqual(run.call_count, 2)

    def test_hook_only_does_not_use_live_cache_or_guard(self):
        self.check(0, 30, 0, force=True)
        self.draw(1, 10)
        self.agy.poller.every = 0
        self.check(30, 10, 1, force=True)
        self.draw(40, 15)
        self.agy.poller.every = 180
        with mock.patch.object(self.agy, 'command_line', return_value=None):
            self.check(60, 15, 40, force=True)
        self.run.assert_called_once()


def for_every_tool(test):
    """Run test(self, ident) for each tool, with its own state directory."""
    @functools.wraps(test)
    def run(self):
        for ident in ('claude', 'codex', 'agy'):
            with self.subTest(tool=ident), tempfile.TemporaryDirectory() as self.state, \
                    mock.patch.dict(os.environ, {'AI_USAGES_STATE': self.state}):
                test(self, ident)
    return run


class LivePollTest(unittest.TestCase):
    """The rules for live readings, which are the same for every tool."""

    RESET = int(NOW) + 3600  # as in codex_line

    def client(self, ident, used=30, **options):
        """A collector and its poll mock. Polls report `used` percent, or fail while it is None."""
        def windows(*args):
            if poll.used is None:
                return None, 'poll failed'
            return [{'label': '5h', 'used': float(poll.used), 'resets_at': self.RESET}], None

        def rate_limits():
            found, error = windows()
            return found and {'rateLimits': {'primary': {
                'usedPercent': poll.used, 'windowDurationMins': 300, 'resetsAt': self.RESET}}}, error

        poll = mock.Mock(side_effect=rate_limits if ident == 'codex' else windows, used=used)
        options['state'] = self.state
        if ident == 'codex':
            return collectors.Codex(os.path.join(self.state, 'codex'), live=poll, **options), poll
        tool = (collectors.Claude if ident == 'claude' else collectors.Antigravity)(command=['fake'], **options)
        tool.run = poll
        return tool, poll

    def session(self, ident, used, at):
        """What the tool's own session saves locally."""
        if ident == 'claude':
            claude_statusline.save({'rate_limits': {'five_hour': {
                'used_percentage': used, 'resets_at': self.RESET}}}, at)
        elif ident == 'agy':
            reset = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(self.RESET))
            agy_statusline.save({'quota': {'gemini-5h': {
                'remaining_fraction': 1 - used / 100, 'reset_time': reset}}}, at)
        else:
            day = os.path.join(self.state, 'codex', 'sessions', time.strftime('%Y/%m/%d', time.localtime(NOW)))
            os.makedirs(day, exist_ok=True)
            with open(os.path.join(day, 'rollout-a.jsonl'), 'a') as handle:
                handle.write(codex_line(time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(at)), primary=used))

    def without_cli(self, tool, ident):
        return mock.patch.object(tool, *(('installed', lambda: False) if ident == 'codex' else
                                         ('command_line', lambda: None)))

    def check(self, tool, offset, used, stamp, note=None, force=False):
        provider = tool.collect(NOW + offset, force=force)
        window = provider['windows'][0]
        self.assertEqual((window['label'], round(window['used'], 6), window['resets_at'], provider['captured_at'] - NOW,
                          provider['note']), ('5h', used, self.RESET, stamp, note))

    def path(self, ident):
        return os.path.join(self.state, f'{ident}-live.json')

    @for_every_tool
    def test_a_clock_set_back_polls_at_once(self, ident):
        tool, poll = self.client(ident)
        self.check(tool, 0, 30, 0)
        poll.used = 40
        self.check(tool, -3600, 40, -3600)
        self.check(tool, -3000, 40, -3000)
        self.assertEqual(poll.call_count, 3)

    @for_every_tool
    def test_a_clock_set_back_to_before_a_failed_poll_polls_at_once(self, ident):
        tool, poll = self.client(ident)
        self.check(tool, 0, 30, 0)
        poll.used = None
        self.check(tool, 600, 30, 0, 'poll failed')
        poll.used = 40
        self.check(tool, 300, 40, 300)

    @for_every_tool
    def test_a_poll_by_status_is_shared_and_moves_the_next_one(self, ident):
        tool, poll = self.client(ident)
        self.check(tool, 0, 30, 0)
        poll.used = None
        self.check(tool, 60, 30, 0, 'poll failed', force=True)
        status, _ = self.client(ident, 50)
        self.check(status, 300, 50, 300, force=True)
        self.check(tool, 330, 50, 300)
        self.check(tool, 899, 50, 300)
        self.assertEqual(poll.call_count, 2)
        poll.used = 60
        self.check(tool, 900, 60, 900)

    @for_every_tool
    def test_a_restart_with_a_failing_poll_keeps_the_last_reading(self, ident):
        self.check(self.client(ident)[0], 0, 30, 0)
        self.check(self.client(ident, None)[0], 60, 30, 0, 'poll failed', force=True)

    @for_every_tool
    def test_a_session_does_not_clear_the_error(self, ident):
        tool, poll = self.client(ident)
        self.check(tool, 0, 30, 0)
        poll.used = None
        self.check(tool, 600, 30, 0, 'poll failed')
        self.session(ident, 40, NOW + 610)
        self.check(tool, 630, 40, 610, 'poll failed')
        poll.used = 41
        self.check(tool, 1200, 41, 1200)

    @for_every_tool
    def test_a_reading_is_stamped_when_the_poll_ends(self, ident):
        clock = [NOW]
        tool, poll = self.client(ident, clock=lambda: clock[0])
        answer = poll.side_effect

        def slow(*args):
            self.session(ident, 10, NOW + 20)
            clock[0] = NOW + 40
            return answer(*args)

        poll.side_effect = slow
        self.check(tool, 0, 30, 40)
        clock[0] = NOW + 639
        self.check(tool, 639, 30, 40)
        self.assertEqual(poll.call_count, 1)
        clock[0] = NOW + 640
        tool.collect(NOW + 640)
        self.assertEqual(poll.call_count, 2)

    @for_every_tool
    def test_a_delayed_older_poll_does_not_replace_a_newer_one(self, ident):
        clock = [NOW]
        tool, _ = self.client(ident, clock=lambda: clock[0])
        status, _ = self.client(ident, 22)
        publish = tool.poller.publish

        def delayed(*args):
            self.check(status, 5, 22, 5)
            clock[0] = NOW + 10
            publish(*args)

        with mock.patch.object(tool.poller, 'publish', delayed):
            self.check(tool, 0, 22, 5)
        self.assertEqual([w['used'] for w in read_json(self.path(ident))['windows']], [22])

    @for_every_tool
    def test_an_unusable_live_file_is_replaced_by_the_next_poll(self, ident):
        window = {'label': '5h', 'used': 70, 'resets_at': None, 'captured_at': NOW - 60}
        good = {'captured_at': NOW - 60, 'windows': [window]}
        records = {'not JSON': '{', 'a list': [], 'before this version': {'captured_at': NOW - 60, '5h': {'used': 70}},
                   'from the future': dict(good, captured_at=NOW + 60), 'no value': dict(good, windows=[]),
                   'unknown key': dict(good, account='me'), 'text': dict(good, windows=[dict(window, label='me')]),
                   'bool': dict(good, windows=[dict(window, used=True)]), 'preferred': dict(good, preferred='me')}
        for name, record in records.items():
            with self.subTest(name):
                with open(self.path(ident), 'w') as handle:
                    handle.write(record if isinstance(record, str) else json.dumps(record))
                tool, poll = self.client(ident, None)
                self.assertEqual((tool.collect(NOW)['windows'], poll.call_count), ([], 1))
                self.check(self.client(ident)[0], 0, 30, 0)
                self.assertEqual(read_json(self.path(ident))['captured_at'], NOW)

    @for_every_tool
    def test_a_live_file_that_the_tool_cannot_have_saved_is_ignored(self, ident):
        short = {'label': '5h', 'used': 70, 'resets_at': self.RESET, 'captured_at': NOW - 60}
        week = dict(short, label='7d')
        both = {'windows': [short, week]}
        null = {'windows': [dict(short, used=None), week]}
        records = {'null usage': null, 'label': {'windows': [short, dict(week, label='9h')]},
                   'repeated label': {'windows': [short, short]}, 'preferred': dict(both, preferred=True)}
        if ident == 'agy':
            records.update({'above 100': {'windows': [dict(short, used=101)]},
                            'no time': {'windows': [dict(short, resets_at=0)]}})
        if ident == 'codex':
            records = {}
        if ident != 'claude':
            main = {'preferred': True} if ident == 'codex' else {}
            records.update({key: dict(main, windows=[dict(short, **{key: 1})])
                            for key in ('dropped_from', 'reset_hour') if (ident, key) != ('agy', 'dropped_from')})

        def save(record):
            with open(self.path(ident), 'w') as handle:
                json.dump(dict(record, captured_at=NOW - 60), handle)

        self.session(ident, 35, NOW - 90)
        for name, record in records.items():
            with self.subTest(name):
                save(record)
                self.check(self.client(ident, None)[0], 0, 35, -90, 'poll failed', force=True)
        save(both if ident != 'codex' else {'windows': [short, dict(week, used=None)], 'preferred': True})
        self.check(self.client(ident, None)[0], 0, 70, -60, 'poll failed', force=True)
        self.session(ident, 75, NOW - 30)  # merges with the live reading
        self.check(self.client(ident, None)[0], 0, 75, -30, 'poll failed', force=True)

    @for_every_tool
    def test_the_live_file_is_private_and_holds_only_usage_numbers(self, ident):
        self.client(ident)[0].collect(NOW)
        expected = {'captured_at': NOW, 'windows': [
            {'label': '5h', 'used': 30, 'resets_at': self.RESET, 'captured_at': NOW}]}
        if ident == 'codex':
            expected['preferred'] = True
        self.assertEqual(read_json(self.path(ident)), expected)
        self.assertEqual(os.stat(self.path(ident)).st_mode & 0o777, 0o600)

    @for_every_tool
    def test_a_reading_that_cannot_be_saved_stays_in_memory(self, ident):
        for name, problem in (('write', mock.patch.object(collectors, 'write_json', side_effect=OSError)),
                              ('busy lock', mock.patch.object(statusline_common, 'try_lock', return_value=False)),
                              ('no locks', mock.patch.object(fcntl, 'flock', side_effect=OSError(errno.EOPNOTSUPP, '')))):
            with self.subTest(name):
                tool, poll = self.client(ident)
                with problem:
                    self.check(tool, 0, 30, 0)
                    self.check(tool, 30, 30, 0)
                self.assertEqual((poll.call_count, os.path.exists(self.path(ident))), (1, False))

    @for_every_tool
    def test_local_data_only_without_live_reads_or_a_cli(self, ident):
        self.check(self.client(ident, 90)[0], 0, 90, 0)
        off, unused = self.client(ident, every=0)
        gone, poll = self.client(ident, None)
        gone.collect(NOW + 1, force=True)
        self.assertRegex(off.collect(NOW + 2, force=True)['note'], '^no data yet: run an? .* turn$')
        with self.without_cli(gone, ident):
            self.assertIsNone(gone.collect(NOW + 2, force=True))
            self.session(ident, 20, NOW - 60)
            for tool in (off, gone):
                self.check(tool, 3, 20, -60, force=True)
        self.assertEqual((unused.call_count, poll.call_count), (0, 1))

    def test_a_saved_reading_from_the_future_is_ignored_and_replaced(self):
        for ident, name in (('claude', 'claude.json'), ('agy', 'agy-statusline.json')):
            with self.subTest(tool=ident), tempfile.TemporaryDirectory() as self.state, \
                    mock.patch.dict(os.environ, {'AI_USAGES_STATE': self.state}):
                tool, _ = self.client(ident, every=0)
                self.session(ident, 80, NOW + 600)
                self.assertEqual(tool.collect(NOW)['windows'], [])  # the clock was set back
                self.session(ident, 20, NOW)
                self.check(tool, 1, 20, 0)
                self.assertNotIn(str(NOW + 600), read(os.path.join(self.state, name)))

    @for_every_tool
    def test_a_poll_that_raises_is_not_repeated_on_every_tick(self, ident):
        tool, poll = self.client(ident)
        answer, poll.side_effect = poll.side_effect, RuntimeError
        with self.assertRaises(RuntimeError):
            tool.collect(NOW)
        poll.side_effect = answer
        self.assertEqual((tool.collect(NOW + 30)['windows'], poll.call_count), ([], 1))
        self.check(tool, 600, 30, 600)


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
        with mock.patch.object(collectors.time, 'time', return_value=NOW):
            return collectors.Collector(self.state, codex_home=self.codex_home).collect(NOW, force=True)

    def test_nothing_installed_shows_one_hint(self):
        self.assertEqual(self.collect(), [])
        with open(os.path.join(self.state, 'claude.json'), 'w') as handle:
            handle.write('{}')  # no usable value
        self.assertEqual(self.collect(), [])
        title, content = notify.render([], NOW)
        self.assertEqual(title, 'ai-usages')
        self.assertIn('No supported CLI found', content)

    def test_saved_data_keeps_a_tool_visible_without_its_cli(self):
        claude_statusline.save({'rate_limits': {'five_hour': {'used_percentage': 20}}}, NOW - 60)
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
        provider = collectors.Antigravity(command=command, state=self.state).collect(NOW)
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
            self.assertEqual(explicit.collect(NOW, force=True)['windows'][0]['used'], 20)
            agy = collectors.Antigravity(state=self.state).collect(NOW)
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

    def test_every_tool_shows_an_age_only_above_15_minutes(self):
        for ident, name in (('claude', 'CC'), ('codex', 'CX'), ('agy', 'AGY')):
            for minutes, age in ((1, ''), (9, ''), (15, ''), (16, ' (16m old)')):
                with self.subTest(tool=name, minutes=minutes):
                    captured = NOW - minutes * 60
                    windows = [{'label': '5h', 'used': 34, 'resets_at': None},
                               {'label': '7d', 'used': 61, 'resets_at': None}]
                    if ident == 'claude':
                        windows = [dict(w, captured_at=captured) for w in windows]
                    provider = self.provider(ident, name, windows, captured)
                    self.assertEqual(notify.line(provider, NOW), f'{name}: 5h 34% · 7d 61%{age}')

    def test_ages_that_differ_stay_beside_their_window(self):
        def text(short, weekly, used=61):
            windows = [{'label': '5h', 'used': 34, 'resets_at': None, 'captured_at': NOW - short * 60},
                       {'label': '7d', 'used': used, 'resets_at': None,
                        'captured_at': None if weekly is None else NOW - weekly * 60}]
            return notify.line(self.provider('claude', 'CC', windows, NOW - short * 60, 'failed'), NOW)
        self.assertEqual(text(20, 120), 'CC: 5h 34% (20m old) · 7d 61% (2h old) [failed]')
        self.assertEqual(text(20, 9), 'CC: 5h 34% (20m old) · 7d 61% [failed]')
        self.assertEqual(text(20, 20), 'CC: 5h 34% · 7d 61% (20m old) [failed]')
        self.assertEqual(text(20, None, used=None), 'CC: 5h 34% (20m old) · 7d ? [failed]')

    def test_a_window_without_a_value_does_not_take_the_age_of_the_reading(self):
        windows = [{'label': '5h', 'used': 34, 'resets_at': None}, {'label': '7d', 'used': None, 'resets_at': None}]
        provider = self.provider('codex', 'CX', windows, NOW - 20 * 60)
        self.assertEqual(notify.line(provider, NOW), 'CX: 5h 34% (20m old) · 7d ?')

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
            mocks['collector'] = patches.enter_context(mock.patch.object(cli, 'Collector', return_value=collector))
            patches.enter_context(mock.patch.object(cli, 'tick', side_effect=tick))
            patches.enter_context(mock.patch.object(cli.time, 'time', side_effect=lambda: clock[0]))
            patches.enter_context(mock.patch.object(cli, 'clock', side_effect=lambda: clock[0]))
            patches.enter_context(mock.patch.object(cli.time, 'sleep', side_effect=lambda s: clock.__setitem__(0, clock[0] + s)))
            patches.enter_context(mock.patch.object(cli.signal, 'signal'))
            code = cli.cmd_run(argparse.Namespace(interval=30, poll_interval=poll_interval))
        return code, mocks, err.getvalue()

    def test_poll_interval_reaches_every_tool_and_usage_is_posted_and_saved(self):
        agy = {'id': 'agy', 'name': 'AGY', 'captured_at': NOW, 'note': None,
               'windows': [{'label': '7d', 'used': 12.25, 'resets_at': NOW + 5 * 86400}]}
        codex = {'id': 'codex', 'name': 'CX', 'captured_at': None, 'windows': [], 'note': None}
        collector = collectors.Collector(self.state, poll_interval=73)
        self.enterContext(mock.patch.object(collector.claude, 'collect', return_value=self.PROVIDERS[0]))
        self.enterContext(mock.patch.object(collector.codex, 'collect', return_value=codex))
        self.enterContext(mock.patch.object(collector.agy, 'collect', return_value=agy))
        code, mocks, _ = self.run_loop(1, collector=collector, poll_interval=73)
        self.assertEqual(code, 0)
        mocks['collector'].assert_called_once_with(self.state, poll_interval=73)
        self.assertEqual([tool.poller.every for tool in (collector.claude, collector.codex, collector.agy)], [73] * 3)
        mocks['post'].assert_called_once()
        title, content = mocks['post'].call_args.args
        self.assertEqual(title, 'CC 10 · CX ? · AGY 12')
        self.assertRegex(content.splitlines()[-1], r'^AGY: 7d 12% ↻\d+d$')
        snapshot = read_json(os.path.join(self.state, 'snapshot.json'))
        self.assertEqual(snapshot['providers'], [self.PROVIDERS[0], codex, agy])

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


class RunProcessTest(TempState):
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

    def test_stale_pid_without_lock_is_not_running(self):
        with open(os.path.join(self.state, 'run.pid'), 'w') as handle:
            handle.write(f'{os.getpid()}\n')  # alive, same uid, but not the loop
        self.assertIsNone(cli.running_pid(self.state))

    def test_sigterm_ends_a_running_loop_despite_a_hung_cleanup(self):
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

        env = dict(os.environ, PATH=self.tmp.name, CODEX_HOME=self.tmp.name)
        daemon = self.spawn(RUN_DAEMON, [], env=env)
        self.assertEqual(cli.running_pid(self.state), daemon.pid)
        daemon.terminate()
        self.assertEqual(daemon.wait(5), 0)
        with open(markers) as handle:
            self.assertEqual(handle.read().splitlines(), ['termux-notification-remove'])
        self.assertFalse(cli.lock_held(self.state))
        self.assertFalse(os.path.exists(os.path.join(self.state, 'run.pid')))

    def test_darwin_missing_notification_hints_menubar(self):
        with mock.patch.object(cli.sys, 'platform', 'darwin'):
            self.assertIn('AI_USAGES_NOTIFY=menubar', cli.no_notification_message())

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

    def test_non_integer_interval_message(self):
        for argv in (['run', '--interval', '1.5'], ['run', '--poll-interval', 'abc']):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as raised, \
                    redirect_stderr(io.StringIO()) as err:
                cli.main(argv)
            self.assertEqual(raised.exception.code, 2)
            self.assertIn('must be an integer', err.getvalue())
            self.assertNotIn('invalid parse value', err.getvalue())

    def test_rejects_bad_intervals_and_shows_version(self):
        for argv in (['--interval', '0'], ['--poll-interval', '-1']):
            with self.subTest(argv=argv), self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                cli.main(['run', *argv])
        with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()) as out:
            cli.main(['--version'])
        self.assertEqual(out.getvalue().strip(), f'ai-usages {collectors.__version__}')


if __name__ == '__main__':
    unittest.main()
