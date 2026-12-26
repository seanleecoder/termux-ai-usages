import fcntl
import io
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout, suppress
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

from ai_usages import __main__ as cli, agy_statusline, claude_statusline  # noqa: E402
from ai_usages.state import read_json  # noqa: E402

def read(path):
    with open(path, encoding='utf-8') as handle:
        return handle.read()


# The Claude Code status line whose format agy_statusline.py must match: the bundled one,
# unless AI_USAGES_CLAUDE_STATUSLINE names another.
STATUSLINE = os.environ.get('AI_USAGES_CLAUDE_STATUSLINE') or claude_statusline.__file__


RESET = 1797145430  # 2026-12-13T07:03:50Z


def agy_payload(**quota):
    return {'cwd': '/p/ai-usages', 'workspace': {'current_dir': '/p/ai-usages', 'project_dir': '/p/ai-usages'},
            'email': 'someone@example.com', 'conversation_id': 'abc',
            'context_window': {'used_percentage': 42.4}, 'quota': quota}


class AgyStatuslineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {'AI_USAGES_STATE': self.tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_script(self, data, cwd=None):
        stdin = data if isinstance(data, str) else json.dumps(data)
        return subprocess.run([sys.executable, '-I', '-B', agy_statusline.__file__], input=stdin,
                              capture_output=True, text=True, env=dict(os.environ), cwd=cwd, timeout=30)

    def test_relative_hook_state_skips_saving_and_still_renders(self):
        workspace = os.path.join(self.tmp.name, 'workspace')
        os.mkdir(workspace)
        payload = agy_payload(**{'gemini-weekly': {'remaining_fraction': 0.5}})
        default = os.path.join(self.tmp.name, '.local', 'state', 'ai-usages', 'agy-statusline.json')
        for override in ('state', ''):
            with self.subTest(override=override), mock.patch.dict(
                    os.environ, {'HOME': self.tmp.name, 'AI_USAGES_STATE': override}):
                result = self.run_script(payload, cwd=workspace)
                self.assertEqual(result.returncode, 0)
                self.assertIn('7d \033[33m50%\033[0m', result.stdout)
                self.assertFalse(os.path.exists(os.path.join(workspace, 'state')))
                self.assertEqual(os.path.exists(default), override == '')

    def test_a_real_drop_shows_at_once(self):
        week = {'reset_time': '2099-01-01T00:00:00Z'}
        self.run_script(agy_payload(**{'gemini-weekly': dict(week, remaining_fraction=0.1)}))
        line = self.run_script(agy_payload(**{'gemini-weekly': dict(week, remaining_fraction=0.8)})).stdout
        self.assertIn('7d 20% ', line)
        self.assertEqual(round(self.saved(time.time(), '7d')[0]), 90)  # until a poll confirms the drop

    def test_same_format_as_claude(self):
        agy = agy_payload(**{'gemini-weekly': {'remaining_fraction': 0.39, 'reset_in_seconds': 3 * 86400 + 5},
                             'gemini-5h': {'remaining_fraction': 0.66, 'reset_in_seconds': 600},
                             'claude-weekly': {'remaining_fraction': 0.0}})
        claude = {'workspace': agy['workspace'], 'context_window': agy['context_window'],
                  'rate_limits': {'five_hour': {'used_percentage': 34, 'resets_at': 0},
                                  'seven_day': {'used_percentage': 61, 'resets_at': None}}}
        out = self.run_script(agy).stdout
        self.assertEqual(out, 'ai-usages · 5h 34% · 7d 61% ↻3d · ctx 42%\n'.replace('ai-usages', '\033[36mai-usages\033[0m')
                         .replace('61%', '\033[33m61%\033[0m'))
        direct = subprocess.run([sys.executable, '-I', '-B', STATUSLINE], input=json.dumps(claude),
                                capture_output=True, text=True, env=dict(os.environ), timeout=30).stdout
        # Claude's countdown comes from resets_at; strip it and compare the rest.
        self.assertEqual(out.replace(' ↻3d', ''), direct.replace(' ↻now', ''))

    def test_unknown_quota_and_bad_input(self):
        self.assertEqual(self.run_script(agy_payload()).stdout, '\033[36mai-usages\033[0m · usage ? · ctx 42%\n')
        weekly_only = agy_payload(**{'gemini-weekly': {'remaining_fraction': 1.0}})
        self.assertIn('5h ? · 7d 0%', self.run_script(weekly_only).stdout)
        result = self.run_script('not json')
        self.assertEqual((result.returncode, result.stdout), (0, 'status: bad input\n'))

    def test_saves_only_quota_numbers(self):
        self.run_script(agy_payload(**{'gemini-weekly': {'remaining_fraction': 0.5, 'reset_time': '2026-12-13T07:03:50Z',
                                                         'note': 'drop me'},
                                       'claude-5h': {'remaining_fraction': 0.1}}))
        text = read(os.path.join(self.tmp.name, 'agy-statusline.json'))
        self.assertNotIn('example.com', text)
        self.assertNotIn('drop me', text)
        saved = json.loads(text)
        self.assertEqual(saved, {'captured_at': saved['captured_at'], 'quota': {'gemini-weekly': {
            'remaining_fraction': 0.5, 'reset_time': '2026-12-13T07:03:50Z', 'captured_at': saved['captured_at'],
            'resets_at': RESET}}})

    def draw(self, now, used, reset=None, left=None, bucket='gemini-5h', **more):
        """Save one session's reading; returns its line."""
        payload = agy_payload(**{bucket: {'remaining_fraction': 1 - used / 100, 'reset_time': reset,
                                          'reset_in_seconds': left}}, **more)
        agy_statusline.save(payload, now)
        return agy_statusline.render(payload, now)

    def saved(self, now, label='5h'):
        """The saved (used, reset, capture) of a window."""
        record = read_json(os.path.join(self.tmp.name, 'agy-statusline.json'))
        kept = agy_statusline.readings(record, now)[label]
        return round(kept['used'], 6), kept['resets_at'], kept['captured_at']

    def test_a_countdown_alone_starts_a_new_window_only_after_the_saved_deadline(self):
        for name, first, second, expected in (
                ('cached, lower', (100, 30, 1000), (200, 20, 1000), (30, 1100, 100)),
                ('higher', (100, 30, 1000), (200, 40, 5000), (40, 1100, 200)),
                ('same', (100, 30, 1000), (200, 30, 5000), (30, 1100, 100)),
                ('same, saved one over', (100, 30, 1000), (1200, 30, 5000), (30, 1100, 100)),
                ('lower, saved one over', (100, 30, 1000), (1200, 20, 18000), (20, 19200, 1200)),
                ('lower, just before the deadline', (100, 90, 900), (999, 10, 1800), (90, 1000, 100)),
                ('lower, at the deadline', (100, 90, 900), (1000, 10, 1800), (10, 2800, 1000)),
                ('lower, just after the deadline', (100, 90, 900), (1010, 10, 1800), (10, 2810, 1010)),
                ('no saved deadline', (100, 30, None), (200, 40, 1000), (40, 1200, 200)),
                ('no reset', (100, 30, 1000), (200, 40, None), (40, 1100, 200))):
            with self.subTest(name):
                with suppress(FileNotFoundError):
                    os.unlink(os.path.join(self.tmp.name, 'agy-statusline.json'))
                for at, used, left in (first, second):
                    self.draw(at, used, left=left)
                self.assertEqual(self.saved(second[0]), expected)

    def test_a_short_countdown_replaces_a_passed_absolute_deadline(self):
        self.draw(RESET - 900, 90, '2026-12-13T07:03:50Z')
        self.assertIn('5h \033[33m55%\033[0m ↻30m', self.draw(RESET + 10, 55, left=1800))
        self.assertEqual(self.saved(RESET + 10), (55, RESET + 1810, RESET + 10))

    def test_the_first_countdown_of_unchanged_usage_adds_the_deadline_and_keeps_the_age(self):
        path = os.path.join(self.tmp.name, 'agy-statusline.json')
        for name, at in (('same time', 100), ('later', 200), ('long idle', 100 + 86400)):
            with self.subTest(name):
                with suppress(FileNotFoundError):
                    os.unlink(path)
                self.draw(100, 60)
                without = read(path)
                for bad in (0, -10, float('nan')):
                    self.draw(at, 60, left=bad)
                    self.assertEqual(read(path), without)
                self.assertIn('5h \033[33m60%\033[0m ↻30m', self.draw(at, 60, left=1800))
                self.assertEqual(self.saved(at), (60, at + 1800, 100))
                bucket = read_json(path)['quota']['gemini-5h']
                self.assertEqual(bucket.get('reset_captured_at'), None if at == 100 else at)
                original = read(path)
                for later, left in ((at + 50, 5000), (at + 60, 10), (at + 5000, 5000)):
                    self.draw(later, 60, left=left)
                    self.assertEqual(read(path), original)

    def test_a_merged_reading_survives_saving(self):
        self.draw(100, 30, left=5000)
        self.draw(200, 40, left=4000)  # keeps the deadline from the first reading
        self.draw(300, 40, left=9000)
        self.draw(400, 50)
        self.assertEqual(self.saved(400), (50, 5100, 400))
        self.draw(500, 50, '1970-01-01T01:30:00Z')
        self.assertEqual(self.saved(500), (50, 5100, 400))  # agy's placeholder is no reset
        self.draw(600, 20, left=4500)
        self.assertEqual(self.saved(600), (50, 5100, 400))

    def test_windows_are_saved_apart_and_the_line_shows_the_reported_ones(self):
        weekly = {'gemini-weekly': {'remaining_fraction': 0.4, 'reset_time': '2026-12-13T07:03:50Z'}}
        self.draw(RESET - 9000, 30, left=6000, **weekly)
        self.assertIn('5h 20% · 7d ?', self.draw(RESET - 8000, 20, left=6000))
        weekly['gemini-weekly']['remaining_fraction'] = 0.3
        self.draw(RESET - 7000, 10, left=6000, **weekly)
        self.assertEqual(self.saved(RESET, '5h'), (30, RESET - 3000, RESET - 9000))
        self.assertEqual(self.saved(RESET, '7d'), (70, RESET, RESET - 7000))
        self.draw(RESET - 6000, 35, bucket='gemini-pro-5h')
        quota = read_json(os.path.join(self.tmp.name, 'agy-statusline.json'))['quota']
        self.assertEqual(sorted(quota), ['gemini-pro-5h', 'gemini-weekly'])

    def test_reads_what_0_4_0_saved(self):
        path = os.path.join(self.tmp.name, 'agy-statusline.json')
        with open(path, 'w') as handle:
            json.dump({'captured_at': RESET - 9000, 'quota': {
                'gemini-5h': {'remaining_fraction': 0.7, 'reset_in_seconds': 6000},
                'gemini-weekly': {'remaining_fraction': 0.4, 'reset_in_seconds': 50, 'reset_time': '2026-12-13T07:03:50Z'},
                'claude-5h': {'remaining_fraction': 0.1}}}, handle)
        before = read(path)
        self.assertEqual(self.saved(RESET - 8000), (30, RESET - 3000, RESET - 9000))
        self.assertEqual(self.saved(RESET - 8000, '7d'), (60, RESET, RESET - 9000))
        self.draw(RESET - 8000, 20, left=6000)
        self.assertEqual(read(path), before)
        self.draw(RESET - 8000, 40, left=6000)
        self.assertEqual(self.saved(RESET - 8000), (40, RESET - 3000, RESET - 8000))
        self.assertEqual(self.saved(RESET - 8000, '7d'), (60, RESET, RESET - 9000))
        self.assertNotIn('claude', read(path))

    def test_redraws_keep_original_stamp_and_reset(self):
        path = os.path.join(self.tmp.name, 'agy-statusline.json')
        bucket = {'remaining_fraction': 0.25, 'reset_time': '2030-01-01T00:00:00Z', 'reset_in_seconds': 100}
        payload = agy_payload(**{'gemini-5h': bucket})
        agy_statusline.save(payload, 100)
        original = read(path)
        for reset in ('2030-01-01T00:00:00Z', None):
            bucket.update(reset_time=reset, reset_in_seconds=50)
            payload['quota']['other'] = {'remaining_fraction': 0.3}
            agy_statusline.save(payload, 150)
            self.assertEqual(read(path), original)
        bucket['reset_time'] = '2030-01-01T00:59:00Z'  # a correction, not a new reading
        agy_statusline.save(payload, 155)
        self.assertEqual(self.saved(155), (75, 1893459540, 100))
        bucket['reset_time'] = '2030-01-01T02:00:00Z'  # a new window
        agy_statusline.save(payload, 160)
        self.assertEqual(read_json(path)['captured_at'], 160)
        for bad in ({'other': {}}, {'gemini-5h': {'remaining_fraction': float('nan')}}):
            agy_statusline.save(agy_payload(**bad), 170)
            self.assertEqual(read_json(path)['captured_at'], 160)
        bucket['remaining_fraction'] = 0.1
        agy_statusline.save(payload, 180)
        self.assertEqual(read_json(path)['captured_at'], 180)
        agy_statusline.save(payload, 100)  # repair a now-future capture
        self.assertEqual(read_json(path)['captured_at'], 100)

    def test_relative_redraw_cannot_extend_window_but_absolute_rollover_can(self):
        path = os.path.join(self.tmp.name, 'agy-statusline.json')
        bucket = {'remaining_fraction': 0.25, 'reset_in_seconds': 30}
        payload = agy_payload(**{'gemini-5h': bucket})
        agy_statusline.save(payload, 100)
        agy_statusline.save(payload, 200)
        self.assertEqual(read_json(path)['captured_at'], 100)
        bucket['reset_time'] = '2030-01-01T00:00:00Z'
        agy_statusline.save(payload, 210)
        self.assertEqual(read_json(path)['captured_at'], 210)
        self.assertIn('↻1h00m', agy_statusline.render(payload, 1893452400))

    def test_busy_lock_still_renders(self):
        with open(os.path.join(self.tmp.name, 'agy.lock'), 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.run_script(agy_payload(**{'gemini-5h': {'remaining_fraction': 0.9}}))
        self.assertIn('5h 10%', result.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, 'agy-statusline.json')))


class ScriptTest(unittest.TestCase):
    """Both scripts as the tools run them: with `python3 -I`, from any directory, and never failing."""

    QUOTA = '{"quota": {"gemini-5h": {"remaining_fraction": 0.3}, "gemini-weekly": {"remaining_fraction": %s}}}'
    LIMITS = '{"rate_limits": {"five_hour": {"used_percentage": 70}, "seven_day": {"used_percentage": %s}}}'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, 'state')
        self.cwd = os.path.join(self.tmp.name, 'elsewhere')
        os.mkdir(self.cwd)

    def scripts(self):
        for ident, module, payload in (('claude', claude_statusline, self.LIMITS), ('agy', agy_statusline, self.QUOTA)):
            with self.subTest(tool=ident):
                yield ident, module.__file__, payload
            shutil.rmtree(self.state, ignore_errors=True)

    def run_script(self, script, stdin):
        result = subprocess.run([sys.executable, '-I', '-B', script], input=stdin, capture_output=True, text=True,
                                cwd=self.cwd, env=dict(os.environ, AI_USAGES_STATE=self.state), timeout=30)
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        return result.stdout.replace('\033[33m', '').replace('\033[0m', '')

    def test_runs_from_another_directory_and_saves(self):
        for ident, script, payload in self.scripts():
            self.assertEqual(self.run_script(script, payload % 0.9), '5h 70% · 7d 10%\n' if ident == 'agy'
                             else '5h 70% · 7d 1%\n')
            self.assertEqual(len([name for name in os.listdir(self.state) if name.endswith('.json')]), 1)

    def test_a_missing_or_broken_shared_file_prints_a_marker(self):
        for ident, script, payload in self.scripts():
            copy = shutil.copy(script, self.tmp.name)
            shared = os.path.join(self.tmp.name, 'statusline_common.py')
            for text in (None, 'def broken(:', 'raise RuntimeError', ''):
                with self.subTest(text=text):
                    if text is not None:
                        Path(shared).write_text(text, encoding='utf-8')
                    self.assertEqual(self.run_script(copy, payload % 0.9), 'status: error\n')
            os.unlink(shared)
            self.assertFalse(os.path.exists(self.state))

    def test_problems_with_the_state_or_the_input_never_break_the_line(self):
        for ident, script, payload in self.scripts():
            for number in ('NaN', '1e309', '1' + '0' * 400, 'true', '"1"'):
                with self.subTest(number=number):
                    self.assertEqual(self.run_script(script, payload % number), '5h 70% · 7d ?\n')
            for text in ('', 'not json', '[1]', '{"unfinished": '):
                self.assertEqual(self.run_script(script, text), 'status: bad input\n')
            shutil.rmtree(self.state)
            os.mkdir(self.state)
            with open(os.path.join(self.state, f'{ident}.lock'), 'a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertEqual(self.run_script(script, payload % 'null'), '5h 70% · 7d ?\n')
            self.assertEqual(os.listdir(self.state), [f'{ident}.lock'])
            os.chmod(self.state, 0o500)
            try:
                self.assertEqual(self.run_script(script, payload % 'null'), '5h 70% · 7d ?\n')
            finally:
                os.chmod(self.state, 0o700)
            self.assertEqual(os.listdir(self.state), [f'{ident}.lock'])


CODEX_TOML = '''model = "m"

[tui]
screen_reader_detection_done = true
status_line = ["five-hour-limit", "weekly-limit", "project-name"]  # mine
status_line_use_colors = true

[features]
daemon_auto_start = false
'''


class InstallStatuslinesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = self.tmp.name
        self.agy = os.path.join(home, '.gemini/antigravity-cli/settings.json')
        os.makedirs(os.path.dirname(self.agy))
        self.codex = os.path.join(home, '.codex/config.toml')
        os.makedirs(os.path.dirname(self.codex))
        patcher = mock.patch.dict(os.environ, {'HOME': home, 'AI_USAGES_STATE': os.path.join(home, 'state'),
                                               'CODEX_HOME': os.path.dirname(self.codex),
                                               'CLAUDE_CONFIG_DIR': os.path.join(home, 'no-claude')})
        patcher.start()
        self.addCleanup(patcher.stop)
        # These cases are agy's and Codex's: without a Claude install the Claude step skips.
        which = mock.patch.object(cli.shutil, 'which', return_value=None)
        which.start()
        self.addCleanup(which.stop)

    def quiet(self, func):
        with redirect_stdout(io.StringIO()) as out:
            func(None)
        return out.getvalue()

    def test_install_and_uninstall_round_trip(self):
        agy_original = {'model': 'x', 'statusLine': {'type': '', 'command': '', 'enabled': True}}
        with open(self.agy, 'w') as handle:
            json.dump(agy_original, handle)
        with open(self.codex, 'w') as handle:
            handle.write(CODEX_TOML)
        self.quiet(cli.cmd_install_statuslines)
        agy = read_json(self.agy)
        self.assertEqual(agy['model'], 'x')
        self.assertEqual(agy['statusLine']['type'], 'command')
        self.assertTrue(agy['statusLine']['command'].endswith('agy_statusline.py'))
        codex = read(self.codex)
        self.assertIn('status_line = ["project-name", "five-hour-limit", "weekly-limit", "context-used"]\n', codex)
        self.assertEqual(codex.replace(
            'status_line = ["project-name", "five-hour-limit", "weekly-limit", "context-used"]',
            'status_line = ["five-hour-limit", "weekly-limit", "project-name"]  # mine'), CODEX_TOML)
        self.assertIn('already', self.quiet(cli.cmd_install_statuslines))
        self.quiet(cli.cmd_uninstall_statuslines)
        self.assertEqual(read_json(self.agy), agy_original)
        self.assertIn('status_line = ["five-hour-limit", "weekly-limit", "project-name"]\n', read(self.codex))
        record = os.path.join(os.environ['AI_USAGES_STATE'], 'statuslines.json')
        self.assertFalse(os.path.exists(record))
        manual, _ = cli.codex_edit(CODEX_TOML, cli.CODEX_ITEMS)
        with open(self.codex, 'w') as handle:
            handle.write(manual)
        self.quiet(cli.cmd_uninstall_statuslines)
        self.assertEqual(read(self.codex), manual)

    def test_invalid_restore_state_stops_install_before_editing_settings(self):
        state = os.environ['AI_USAGES_STATE']
        os.makedirs(state)
        record = os.path.join(state, 'statuslines.json')
        with open(self.agy, 'w') as handle:
            handle.write('{"model": "x"}')
        with open(self.codex, 'w') as handle:
            handle.write(CODEX_TOML)
        for invalid in ('[1]', 'null', '{"unfinished": '):
            with self.subTest(invalid=invalid):
                with open(record, 'w') as handle:
                    handle.write(invalid)
                with redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(cli.cmd_install_statuslines(None), 1)
                self.assertIn(record, err.getvalue())
                self.assertEqual(read(record), invalid)
                self.assertEqual(read(self.agy), '{"model": "x"}')
                self.assertEqual(read(self.codex), CODEX_TOML)
                self.assertFalse(os.path.exists(self.agy + cli.BACKUP_SUFFIX))
                self.assertFalse(os.path.exists(self.codex + cli.BACKUP_SUFFIX))

    def test_moved_checkout_agy_command_is_updated_and_restorable(self):
        original = {'model': 'x'}
        with open(self.agy, 'w') as handle:
            json.dump(original, handle)
        old = os.path.join(self.tmp.name, 'old checkout', 'agy_statusline.py')
        with mock.patch.object(cli, 'AGY_STATUSLINE', old):
            self.quiet(cli.cmd_install_statuslines)
        self.assertIn('old checkout', read_json(self.agy)['statusLine']['command'])
        record = os.path.join(os.environ['AI_USAGES_STATE'], 'statuslines.json')
        legacy = {'agy': {'original_statusLine': None}}
        with open(record, 'w') as handle:
            json.dump(legacy, handle)
        before = read(self.agy)
        self.assertIn('left alone', self.quiet(cli.cmd_install_statuslines))
        self.assertEqual(read(self.agy), before)
        self.assertEqual(read_json(record), legacy)
        with mock.patch.object(cli, 'AGY_STATUSLINE', old):
            self.assertIn('already installed', self.quiet(cli.cmd_install_statuslines))
            self.assertEqual(read_json(record)['agy']['installed_command'], cli.agy_command())
        self.assertIn('updated to this checkout', self.quiet(cli.cmd_install_statuslines))
        self.assertEqual(read_json(self.agy)['statusLine']['command'], cli.agy_command())
        self.quiet(cli.cmd_uninstall_statuslines)
        self.assertEqual(read_json(self.agy), original)

    def test_leaves_other_agy_command_alone(self):
        with open(self.agy, 'w') as handle:
            json.dump({'statusLine': {'type': 'command', 'command': 'mine.sh'}}, handle)
        with open(self.codex, 'w') as handle:
            handle.write('model = "m"\n')
        out = self.quiet(cli.cmd_install_statuslines)
        self.assertIn('left alone', out)
        self.assertIn('skipped', out)
        self.assertEqual(read_json(self.agy)['statusLine']['command'], 'mine.sh')
        self.assertEqual(read(self.codex), 'model = "m"\n')

    def test_custom_agy_command_and_record_ownership(self):
        record = os.path.join(os.environ['AI_USAGES_STATE'], 'statuslines.json')
        old = os.path.join(self.tmp.name, 'old', 'agy_statusline.py')
        mine = {'type': 'command', 'command': f'python3 -I {self.tmp.name}/mine/agy_statusline.py'}
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                with open(self.agy, 'w') as handle:
                    json.dump({'model': 'x'}, handle)
                with mock.patch.object(cli, 'AGY_STATUSLINE', old):
                    self.quiet(cli.cmd_install_statuslines)
                if legacy:  # written by an earlier version, without installed_command
                    saved = read_json(record)
                    del saved['agy']['installed_command']
                    with open(record, 'w') as handle:
                        json.dump(saved, handle)
                with open(self.agy, 'w') as handle:
                    json.dump({'statusLine': mine}, handle)
                self.assertIn('left alone', self.quiet(cli.cmd_install_statuslines))
                self.assertIn('left alone', self.quiet(cli.cmd_uninstall_statuslines))
                self.assertEqual(read_json(self.agy), {'statusLine': mine})
        # A legacy record still uninstalls this checkout's command, and the record goes with it.
        with open(self.agy, 'w') as handle:
            json.dump({'statusLine': {'type': 'command', 'command': cli.agy_command()}}, handle)
        with open(record, 'w') as handle:
            json.dump({'agy': {'original_statusLine': None}}, handle)
        self.assertIn('restored', self.quiet(cli.cmd_uninstall_statuslines))
        self.assertEqual(read_json(self.agy), {})
        self.assertFalse(os.path.exists(record))
        # After an install and uninstall, a later custom command, even at the old path, is left alone.
        with mock.patch.object(cli, 'AGY_STATUSLINE', old):
            self.quiet(cli.cmd_install_statuslines)
            self.quiet(cli.cmd_uninstall_statuslines)
        self.assertNotIn('agy', read_json(record) or {})
        with mock.patch.object(cli, 'AGY_STATUSLINE', old):
            at_old = {'type': 'command', 'command': cli.agy_command()}
        with open(self.agy, 'w') as handle:
            json.dump({'statusLine': at_old}, handle)
        self.assertIn('left alone', self.quiet(cli.cmd_install_statuslines))
        self.assertEqual(read_json(self.agy), {'statusLine': at_old})

    def test_symlinked_configs_stay_links(self):
        dotfiles = os.path.join(self.tmp.name, 'dotfiles')
        os.makedirs(dotfiles)
        targets = {self.agy: os.path.join(dotfiles, 'agy.json'), self.codex: os.path.join(dotfiles, 'config.toml')}
        with open(targets[self.agy], 'w') as handle:
            json.dump({'model': 'x'}, handle)
        with open(targets[self.codex], 'w') as handle:
            handle.write(CODEX_TOML)
        for link, target in targets.items():
            os.symlink(target, link)
        self.quiet(cli.cmd_install_statuslines)
        self.assertTrue(read_json(targets[self.agy])['statusLine']['command'].endswith('agy_statusline.py'))
        self.assertIn('"context-used"', read(targets[self.codex]))
        self.quiet(cli.cmd_uninstall_statuslines)
        for link, target in targets.items():
            self.assertEqual(os.readlink(link), target)
        self.assertEqual(read_json(targets[self.agy]), {'model': 'x'})
        self.assertNotIn('"context-used"', read(targets[self.codex]))

    def test_codex_failure_keeps_the_agy_restore_record(self):
        with open(self.agy, 'w') as handle:
            json.dump({'model': 'x'}, handle)
        with open(self.codex, 'w') as handle:
            handle.write(CODEX_TOML)
        with mock.patch.object(cli, 'write_text', side_effect=PermissionError('read-only')):
            out = self.quiet(cli.cmd_install_statuslines)
        self.assertIn('codex: read-only; skipped', out)
        record = read_json(os.path.join(self.tmp.name, 'state', 'statuslines.json'))
        self.assertEqual(sorted(record), ['agy'])
        self.quiet(cli.cmd_uninstall_statuslines)
        self.assertEqual(read_json(self.agy), {'model': 'x'})
        self.assertEqual(read(self.codex), CODEX_TOML)

    def test_agy_failure_leaves_config_intact_and_codex_install_reversible(self):
        copy, chmod = cli.shutil.copy2, os.chmod

        def copy_without_agy(source, destination):
            if source == self.agy:
                raise PermissionError('backup denied')
            return copy(source, destination)

        def chmod_without_agy(path, mode, **kwargs):
            if mode == 0o640 and os.path.basename(path).startswith('.tmp-'):
                raise PermissionError('settings mode denied')
            return chmod(path, mode, **kwargs)

        for patcher, failure in (
                (mock.patch.object(cli.shutil, 'copy2', side_effect=copy_without_agy), 'backup denied'),
                (mock.patch.object(os, 'chmod', side_effect=chmod_without_agy), 'settings mode denied')):
            with self.subTest(failure=failure):
                with open(self.agy, 'w') as handle:
                    json.dump({'model': 'x'}, handle)
                os.chmod(self.agy, 0o640)
                with open(self.codex, 'w') as handle:
                    handle.write(CODEX_TOML)
                with patcher:
                    out = self.quiet(cli.cmd_install_statuslines)
                self.assertIn(f'agy: {failure}; skipped', out)
                self.assertEqual(read_json(self.agy), {'model': 'x'})
                self.assertEqual(os.stat(self.agy).st_mode & 0o777, 0o640)
                self.assertIn('"context-used"', read(self.codex))
                record = read_json(os.path.join(self.tmp.name, 'state', 'statuslines.json'))
                self.assertEqual(sorted(record), ['codex'])
                self.quiet(cli.cmd_uninstall_statuslines)
                self.assertNotIn('"context-used"', read(self.codex))


class ClaudeInstallStatuslinesTest(unittest.TestCase):
    """The Claude step of install-statuslines: ownership, repoint, profiles and restore."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = self.tmp.name
        self.config = os.path.join(home, 'claude')
        os.makedirs(self.config)
        self.settings = os.path.join(self.config, 'settings.json')
        self.record = os.path.join(home, 'state', 'statuslines.json')
        # No agy settings and no Codex config: their steps only report "skipped" here.
        patcher = mock.patch.dict(os.environ, {'HOME': home, 'AI_USAGES_STATE': os.path.join(home, 'state'),
                                               'CODEX_HOME': os.path.join(home, '.codex'),
                                               'CLAUDE_CONFIG_DIR': self.config})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, data, path=None):
        with open(path or self.settings, 'w') as handle:
            json.dump(data, handle)

    def quiet(self, func):
        with redirect_stdout(io.StringIO()) as out:
            func(None)
        return out.getvalue()

    def test_install_and_uninstall_round_trip(self):
        original = {'model': 'opus', 'statusLine': {'type': 'command', 'command': '', 'padding': 0}}
        self.write(original)
        os.chmod(self.settings, 0o640)
        self.assertIn('claude: status line set', self.quiet(cli.cmd_install_statuslines))
        settings = read_json(self.settings)
        self.assertEqual(settings['model'], 'opus')
        self.assertEqual(settings['statusLine'], {'type': 'command', 'command': cli.claude_command(), 'padding': 0})
        self.assertEqual(os.stat(self.settings).st_mode & 0o777, 0o640)
        self.assertEqual(read_json(self.settings + cli.BACKUP_SUFFIX), original)
        self.assertEqual(read_json(self.record)['claude'], {os.path.realpath(self.settings): {
            'original_statusLine': original['statusLine'], 'installed_command': cli.claude_command()}})
        self.assertIn('claude: already installed', self.quiet(cli.cmd_install_statuslines))
        self.assertIn('claude: original statusLine restored', self.quiet(cli.cmd_uninstall_statuslines))
        self.assertEqual(read_json(self.settings), original)
        self.assertFalse(os.path.exists(self.record))
        self.assertIn('claude: nothing to restore', self.quiet(cli.cmd_uninstall_statuslines))

    def test_installed_line_renders(self):
        self.write({})
        self.quiet(cli.cmd_install_statuslines)
        command = read_json(self.settings)['statusLine']['command']
        payload = json.dumps({'rate_limits': {'seven_day': {'used_percentage': 12}}})
        result = subprocess.run(command, shell=True, input=payload, capture_output=True, text=True,
                                env=dict(os.environ), timeout=30)
        self.assertEqual((result.returncode, result.stdout), (0, '5h ? · 7d 12%\n'))
        self.assertEqual(read_json(os.path.join(self.tmp.name, 'state', 'claude.json'))['seven_day']['used_percentage'], 12)

    def test_missing_settings_is_created_only_where_claude_is_installed(self):
        self.assertIn('claude: status line set', self.quiet(cli.cmd_install_statuslines))
        self.assertEqual(read_json(self.settings), {'statusLine': {'type': 'command', 'command': cli.claude_command()}})
        self.assertEqual(os.stat(self.settings).st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(self.settings + cli.BACKUP_SUFFIX))
        self.quiet(cli.cmd_uninstall_statuslines)
        self.assertEqual(read_json(self.settings), {})
        absent = os.path.join(self.tmp.name, 'no-claude')
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': absent}), \
                mock.patch.object(cli.shutil, 'which', return_value=None):
            self.assertIn('claude: not installed; skipped', self.quiet(cli.cmd_install_statuslines))
        self.assertFalse(os.path.exists(absent))
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': absent}), \
                mock.patch.object(cli.shutil, 'which', return_value='/usr/bin/claude'):
            self.assertIn('claude: status line set', self.quiet(cli.cmd_install_statuslines))
        self.assertEqual(os.stat(absent).st_mode & 0o777, 0o700)

    def test_unreadable_or_dangling_settings_are_skipped(self):
        for name, make in (('not an object', lambda: self.write([1])),
                           ('not json', lambda: Path(self.settings).write_text('{"unfinished": ', encoding='utf-8')),
                           ('dangling link', lambda: os.symlink(os.path.join(self.tmp.name, 'gone.json'),
                                                                self.settings))):
            with self.subTest(name):
                with suppress(FileNotFoundError):
                    os.unlink(self.settings)
                make()
                before = os.readlink(self.settings) if os.path.islink(self.settings) else read(self.settings)
                self.assertIn('claude: cannot read', self.quiet(cli.cmd_install_statuslines))
                after = os.readlink(self.settings) if os.path.islink(self.settings) else read(self.settings)
                self.assertEqual(after, before)
                self.assertFalse(os.path.exists(os.path.join(self.tmp.name, 'gone.json')))
                self.assertNotIn('claude', read_json(self.record) or {})

    def test_other_commands_are_left_alone(self):
        for command in ('bash ~/mine.sh', f'python3 -I {self.tmp.name}/mine/claude_statusline.py'):
            with self.subTest(command=command):
                self.write({'statusLine': {'type': 'command', 'command': command}})
                out = self.quiet(cli.cmd_install_statuslines)
                self.assertIn('left alone', out)
                self.assertEqual(read_json(self.settings)['statusLine']['command'], command)
                self.assertIn('claude: nothing to restore', self.quiet(cli.cmd_uninstall_statuslines))
                self.assertEqual(read_json(self.settings)['statusLine']['command'], command)
        self.assertFalse(os.path.exists(self.settings + cli.BACKUP_SUFFIX))

    def test_changed_since_install_is_left_alone(self):
        self.write({})
        self.quiet(cli.cmd_install_statuslines)
        mine = {'type': 'command', 'command': 'bash ~/mine.sh'}
        self.write({'statusLine': mine})
        self.assertIn('claude: statusLine changed since install; left alone',
                      self.quiet(cli.cmd_uninstall_statuslines))
        self.assertEqual(read_json(self.settings), {'statusLine': mine})
        self.assertIn('claude', read_json(self.record))

    def test_moved_checkout_is_repointed_and_persisted(self):
        original = {'model': 'x'}
        self.write(original)
        old = os.path.join(self.tmp.name, 'old checkout', 'claude_statusline.py')
        with mock.patch.object(cli, 'CLAUDE_STATUSLINE', old):
            self.quiet(cli.cmd_install_statuslines)
            old_command = cli.claude_command()
        self.assertEqual(read_json(self.settings)['statusLine']['command'], old_command)
        changed = dict(read_json(self.settings), model='changed since install')
        self.write(changed)
        self.assertIn('claude: status line updated to this checkout', self.quiet(cli.cmd_install_statuslines))
        self.assertEqual(read_json(self.settings)['statusLine']['command'], cli.claude_command())
        self.assertEqual(read_json(self.settings + cli.REPOINT_BACKUP_SUFFIX), changed)
        # The nested record must reach the disk, not only the in-memory copy.
        entry = read_json(self.record)['claude'][os.path.realpath(self.settings)]
        self.assertEqual(entry, {'original_statusLine': None, 'installed_command': cli.claude_command()})
        self.quiet(cli.cmd_uninstall_statuslines)
        self.assertEqual(read_json(self.settings), {'model': 'changed since install'})
        self.assertFalse(os.path.exists(self.record))

    def test_install_and_repoint_recover_from_write_failures(self):
        original = {'statusLine': {'type': 'command', 'command': '', 'padding': 2}}
        self.write(original)
        key = os.path.realpath(self.settings)
        write = cli.write_json

        def fail_record(path, data, **kwargs):
            if path == self.record and 'pending_command' not in data['claude'][key]:
                raise OSError('record write denied')
            write(path, data, **kwargs)

        def failed_install():
            with mock.patch.object(cli, 'write_json', side_effect=fail_record), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli.cmd_install_statuslines(None), 1)
            self.assertIn('record write denied', err.getvalue())

        failed_install()
        self.assertEqual(read_json(self.settings), original)
        self.assertFalse(os.path.exists(self.record))
        with mock.patch.object(cli, 'write_settings', side_effect=OSError('settings denied')):
            self.assertIn('settings denied', self.quiet(cli.cmd_install_statuslines))
        self.assertFalse(os.path.exists(self.record))

        other = {'claude': {'/other/settings.json': {'original_statusLine': None, 'installed_command': 'other'}}}
        self.write(other, self.record)
        for retry in (False, True):
            with self.subTest(retry=retry):
                with mock.patch.object(cli, 'CLAUDE_STATUSLINE', '/old/claude_statusline.py'):
                    self.quiet(cli.cmd_install_statuslines)
                    old = cli.claude_command()
                before = read_json(self.record)
                with mock.patch.object(cli, 'write_settings', side_effect=OSError('settings denied')):
                    self.assertIn('settings denied', self.quiet(cli.cmd_install_statuslines))
                self.assertEqual(read_json(self.record), before)
                self.assertEqual(read_json(self.settings)['statusLine']['command'], old)
                failed_install()
                self.assertEqual(read_json(self.settings)['statusLine']['command'], cli.claude_command())
                self.assertEqual(read_json(self.record)['claude'][key], {
                    'original_statusLine': original['statusLine'], 'installed_command': old,
                    'pending_command': cli.claude_command()})
                if retry:
                    self.quiet(cli.cmd_install_statuslines)
                    self.assertEqual(read_json(self.record)['claude'][key], {
                        'original_statusLine': original['statusLine'], 'installed_command': cli.claude_command()})
                self.quiet(cli.cmd_uninstall_statuslines)
                self.assertEqual(read_json(self.settings), original)
                self.assertEqual(read_json(self.record), other)

    def test_concurrent_profiles_serialize_settings_and_records(self):
        other = os.path.join(self.tmp.name, 'other')
        os.mkdir(other)
        other_settings = os.path.join(other, 'settings.json')
        self.write({'model': 'a'})
        self.write({'model': 'b'}, other_settings)
        # Stop one process inside the update. The other must encounter contention
        # before the parent lets the first one finish.
        worker = """
import fcntl, sys
sys.path.insert(0, sys.argv[1])
from ai_usages import __main__ as cli
if sys.argv[2] == 'first':
    write = cli.write_settings
    def pause(path, settings):
        print('writing', flush=True)
        input()
        write(path, settings)
    cli.write_settings = pause
else:
    flock = fcntl.flock
    def check(lock, operation):
        try:
            flock(lock, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            print('waiting', flush=True)
            flock(lock, operation)
    fcntl.flock = check
sys.exit(cli.main([sys.argv[3]]))
"""

        def start(profile, role, action, signal):
            proc = subprocess.Popen([sys.executable, '-IB', '-c', worker, os.path.join(ROOT, 'src'), role, action],
                                    env=dict(os.environ, CLAUDE_CONFIG_DIR=profile), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, text=True)
            self.addCleanup(proc.communicate, timeout=10)
            self.addCleanup(proc.kill)
            self.assertTrue(select.select([proc.stdout], [], [], 30)[0], role)
            self.assertEqual(proc.stdout.readline().strip(), signal)
            return proc

        for action in ('install-statuslines', 'uninstall-statuslines'):
            first = start(self.config, 'first', action, 'writing')
            second = start(other, 'second', action, 'waiting')
            first.communicate('\n', timeout=30)
            second.communicate(timeout=30)
            self.assertEqual((first.returncode, second.returncode), (0, 0))
            if action == 'install-statuslines':
                self.assertEqual(set(read_json(self.record)['claude']),
                                 {os.path.realpath(self.settings), os.path.realpath(other_settings)})
        self.assertEqual(read_json(self.settings), {'model': 'a'})
        self.assertEqual(read_json(other_settings), {'model': 'b'})
        self.assertFalse(os.path.exists(self.record))

    def test_profiles_keep_separate_records(self):
        other = os.path.join(self.tmp.name, 'claude-work')
        os.makedirs(other)
        other_settings = os.path.join(other, 'settings.json')
        self.write({'model': 'a'})
        self.write({'model': 'b'}, other_settings)
        self.quiet(cli.cmd_install_statuslines)
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': other}):
            self.quiet(cli.cmd_install_statuslines)
        self.assertEqual(sorted(read_json(self.record)['claude']),
                         sorted([os.path.realpath(self.settings), os.path.realpath(other_settings)]))
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': other}):
            self.assertIn('restored', self.quiet(cli.cmd_uninstall_statuslines))
        self.assertEqual(read_json(other_settings), {'model': 'b'})
        self.assertEqual(list(read_json(self.record)['claude']), [os.path.realpath(self.settings)])
        self.assertEqual(read_json(self.settings)['statusLine']['command'], cli.claude_command())
        self.quiet(cli.cmd_uninstall_statuslines)
        self.assertEqual(read_json(self.settings), {'model': 'a'})
        self.assertFalse(os.path.exists(self.record))

    def test_symlinked_settings_stay_a_link(self):
        target = os.path.join(self.tmp.name, 'dotfiles', 'claude.json')
        os.makedirs(os.path.dirname(target))
        self.write({'model': 'x'}, target)
        os.symlink(target, self.settings)
        self.quiet(cli.cmd_install_statuslines)
        self.assertEqual(os.readlink(self.settings), target)
        self.assertEqual(read_json(target)['statusLine']['command'], cli.claude_command())
        self.assertIn(os.path.realpath(target), read_json(self.record)['claude'])
        self.quiet(cli.cmd_uninstall_statuslines)
        self.assertEqual(os.readlink(self.settings), target)
        self.assertEqual(read_json(target), {'model': 'x'})

    def test_claude_failure_keeps_the_agy_and_codex_steps(self):
        agy = os.path.join(self.tmp.name, '.gemini/antigravity-cli/settings.json')
        os.makedirs(os.path.dirname(agy))
        self.write({'model': 'x'}, agy)
        codex = os.path.join(self.tmp.name, '.codex', 'config.toml')
        os.makedirs(os.path.dirname(codex))
        with open(codex, 'w') as handle:
            handle.write(CODEX_TOML)
        self.write({'model': 'c'})
        real = cli.write_settings

        def deny_claude(path, settings):
            if path == self.settings:
                raise PermissionError('read-only')
            return real(path, settings)

        with mock.patch.object(cli, 'write_settings', side_effect=deny_claude):
            out = self.quiet(cli.cmd_install_statuslines)
        self.assertIn('claude: read-only; skipped', out)
        self.assertEqual(read_json(self.settings), {'model': 'c'})
        self.assertEqual(sorted(read_json(self.record)), ['agy', 'codex'])
        self.quiet(cli.cmd_install_statuslines)
        with mock.patch.object(cli, 'write_settings', side_effect=deny_claude):
            out = self.quiet(cli.cmd_uninstall_statuslines)
        self.assertIn('claude: read-only; left alone', out)
        self.assertEqual(sorted(read_json(self.record)), ['claude'])
        self.assertEqual(read_json(agy), {'model': 'x'})
        self.assertNotIn('"context-used"', read(codex))
        self.quiet(cli.cmd_uninstall_statuslines)
        self.assertEqual(read_json(self.settings), {'model': 'c'})
        self.assertFalse(os.path.exists(self.record))


if __name__ == '__main__':
    unittest.main()
