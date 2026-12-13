"""Claude status line: directory, usage windows, context, the unknown-is-not-zero rule, and saving.

Every "renders ?" case has a sibling that must render a number, so a status line
that never shows usage cannot pass. Rendering is tested in-process against a
fixed clock; the stdin/exit-0 contract and saving through a real interpreter.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

from ai_usages import claude_statusline as sl  # noqa: E402

NOW = 1_800_000_000


def plain(text):
    for code in (sl.CYAN, sl.YELLOW, sl.RED, sl.RESET):
        text = text.replace(code, '')
    return text


def line(payload):
    return plain(sl.render(payload, NOW))


class Render(unittest.TestCase):
    def test_full_payload(self):
        self.assertEqual(line({
            'rate_limits': {
                'five_hour': {'used_percentage': 34.4, 'resets_at': NOW + 2 * 3600 + 10 * 60 + 30},
                'seven_day': {'used_percentage': 61, 'resets_at': NOW + 3 * 86400 + 60},
            },
            'context_window': {'used_percentage': 42},
            'workspace': {'current_dir': '/src/my-project/lib', 'project_dir': '/src/my-project'},
        }), 'my-project/lib · 5h 34% · 7d 61% ↻3d · ctx 42%')

    def test_countdown_shows_only_from_warn(self):
        reset = NOW + 25 * 60 + 30
        self.assertEqual(line({'rate_limits': {'five_hour': {'used_percentage': 49, 'resets_at': reset},
                                               'seven_day': {'used_percentage': 50, 'resets_at': reset}}}),
                         '5h 49% · 7d 50% ↻25m')

    def test_directory(self):
        home = os.path.expanduser('~')
        for workspace, expected in (
            ({'current_dir': '/src/my-project', 'project_dir': '/src/my-project'}, 'my-project'),
            ({'current_dir': '/src/my-project/a/b', 'project_dir': '/src/my-project'}, 'my-project/a/b'),
            ({'current_dir': '/src/my-project/a', 'project_dir': '/src/my-project/'}, 'my-project/a'),
            ({'current_dir': '/src/my-project-old', 'project_dir': '/src/my-project'}, 'my-project-old'),
            ({'current_dir': '/elsewhere/repo', 'project_dir': '/src/my-project'}, 'repo'),
            ({'current_dir': home}, '~'),
            ({'current_dir': '/'}, '/'),
        ):
            self.assertEqual(line({'workspace': workspace}), f'{expected} · usage ?', workspace)
        self.assertEqual(line({'cwd': '/src/x'}), 'x · usage ?')
        self.assertIn(f'{sl.CYAN}x{sl.RESET}', sl.render({'cwd': '/src/x'}, NOW))

    def test_missing_rate_limits_is_unknown_not_zero(self):
        self.assertEqual(line({'context_window': {'used_percentage': 5}}), 'usage ? · ctx 5%')

    def test_zero_usage_still_renders_as_a_number(self):
        self.assertEqual(line({'rate_limits': {'five_hour': {'used_percentage': 0}, 'seven_day': {'used_percentage': 0}}}),
                         '5h 0% · 7d 0%')

    def test_one_window_missing(self):
        self.assertEqual(line({'rate_limits': {'seven_day': {'used_percentage': 12}}}), '5h ? · 7d 12%')

    def test_windows_without_numbers_collapse_to_unknown(self):
        self.assertEqual(line({'rate_limits': {'five_hour': None, 'seven_day': {'resets_at': NOW + 60}}}), 'usage ?')

    def test_booleans_are_unknown_not_numbers(self):
        self.assertEqual(line({'rate_limits': {'five_hour': {'used_percentage': True},
                                               'seven_day': {'used_percentage': False}},
                               'context_window': {'used_percentage': True}}), 'usage ? · ctx ?')
        self.assertEqual(line({'rate_limits': {'five_hour': {'used_percentage': 90, 'resets_at': True},
                                               'seven_day': {'used_percentage': 1}}}), '5h 90% · 7d 1%')
        # The numeric siblings: the same fields as numbers do render.
        self.assertEqual(line({'rate_limits': {'five_hour': {'used_percentage': 1},
                                               'seven_day': {'used_percentage': 0}},
                               'context_window': {'used_percentage': 1}}), '5h 1% · 7d 0% · ctx 1%')
        self.assertEqual(line({'rate_limits': {'five_hour': {'used_percentage': 90, 'resets_at': NOW + 60},
                                               'seven_day': {'used_percentage': 1}}}), '5h 90% ↻1m · 7d 1%')

    def test_colour_thresholds(self):
        out = sl.render({'rate_limits': {'five_hour': {'used_percentage': 85}, 'seven_day': {'used_percentage': 55}}}, NOW)
        self.assertIn(f'{sl.RED}85%', out)
        self.assertIn(f'{sl.YELLOW}55%', out)
        self.assertNotIn('\033[', sl.render({'rate_limits': {'five_hour': {'used_percentage': 10}}}, NOW))

    def test_short_and_past_resets(self):
        self.assertEqual(line({'rate_limits': {
            'five_hour': {'used_percentage': 90, 'resets_at': NOW + 25 * 60 + 30},
            'seven_day': {'used_percentage': 90, 'resets_at': NOW - 5},
        }}), '5h 90% ↻25m · 7d 90% ↻now')


class Process(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, 'state')
        patcher = mock.patch.dict(os.environ, {'AI_USAGES_STATE': self.state})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_script(self, stdin, cwd=None):
        data = stdin.encode('utf-8') if isinstance(stdin, str) else stdin
        out = subprocess.run([sys.executable, '-I', '-B', sl.__file__], input=data, capture_output=True,
                             env=dict(os.environ), cwd=cwd, timeout=30)
        return out.returncode, out.stdout.decode('utf-8').strip()

    def saved(self):
        with open(os.path.join(self.state, 'claude.json'), encoding='utf-8') as handle:
            return json.load(handle)

    def test_stdin_payload_through_the_interpreter(self):
        code, out = self.run_script(json.dumps({
            'rate_limits': {'five_hour': {'used_percentage': 70, 'resets_at': time.time() + 90 * 60 + 30}},
            'workspace': {'current_dir': '/src/repo', 'project_dir': '/src/repo'}}))
        self.assertEqual(code, 0)
        self.assertEqual(plain(out), 'repo · 5h 70% ↻1h30m · 7d ?')

    def test_invalid_numbers_do_not_hide_usage_or_enter_the_cache(self):
        for number in ('1e309', '-1e309', 'NaN', '1' + '0' * 400):
            with self.subTest(number=number):
                payload = ('{"rate_limits":{"five_hour":{"used_percentage":70,"resets_at":%s},'
                           '"seven_day":{"used_percentage":%s}}}' % (number, number))
                code, out = self.run_script(payload)
                self.assertEqual((code, plain(out)), (0, '5h 70% · 7d ?'))
                saved = self.saved()
                self.assertEqual(saved['five_hour']['used_percentage'], 70)
                self.assertNotIn('resets_at', saved['five_hour'])
                self.assertNotIn('seven_day', saved)
                json.dumps(saved, allow_nan=False)

        reset = int(time.time()) + 3630
        code, out = self.run_script(json.dumps({
            'rate_limits': {'five_hour': {'used_percentage': 71, 'resets_at': reset}}}))
        self.assertEqual((code, plain(out)), (0, '5h 71% ↻1h00m · 7d ?'))
        self.run_script('{"rate_limits":{"five_hour":{"used_percentage":72,"resets_at":1e309}}}')
        self.assertEqual(self.saved()['five_hour']['resets_at'], reset)
        self.assertEqual(self.saved()['five_hour']['used_percentage'], 72)

    def test_bad_input_never_fails_the_session(self):
        for stdin in ('', 'not json', '[1, 2]', b'\xff\xfe not utf-8'):
            code, out = self.run_script(stdin)
            self.assertEqual(code, 0, stdin)
            self.assertEqual(out, 'status: bad input', stdin)
        self.assertFalse(os.path.exists(os.path.join(self.state, 'claude.json')))

    def test_saves_only_rate_limit_numbers(self):
        payload = {'rate_limits': {'five_hour': {'used_percentage': 34, 'resets_at': NOW + 600, 'note': 'drop me'},
                                   'seven_day': {'used_percentage': 61.5}},
                   'workspace': {'current_dir': '/secret/project'}, 'cwd': '/secret/project'}
        code, out = self.run_script(json.dumps(payload))
        self.assertEqual(code, 0)
        self.assertIn('5h', out)
        saved = self.saved()
        self.assertNotIn('secret', json.dumps(saved))
        self.assertNotIn('drop me', json.dumps(saved))
        self.assertEqual(saved['five_hour']['used_percentage'], 34)
        self.assertEqual(saved['five_hour']['resets_at'], NOW + 600)
        self.assertEqual(saved['seven_day']['used_percentage'], 61.5)

    def test_no_usage_yet_saves_nothing(self):
        code, out = self.run_script(json.dumps({'context_window': {'used_percentage': 5}}))
        self.assertEqual((code, out), (0, 'usage ? · ctx 5%'))
        self.assertFalse(os.path.exists(os.path.join(self.state, 'claude.json')))

    def test_relative_state_skips_saving_and_still_renders(self):
        workspace = os.path.join(self.tmp.name, 'workspace')
        os.mkdir(workspace)
        payload = json.dumps({'rate_limits': {'seven_day': {'used_percentage': 12}}})
        default = os.path.join(self.tmp.name, '.local', 'state', 'ai-usages', 'claude.json')
        for override in ('state', ''):
            with self.subTest(override=override), mock.patch.dict(
                    os.environ, {'HOME': self.tmp.name, 'AI_USAGES_STATE': override}):
                code, out = self.run_script(payload, cwd=workspace)
                self.assertEqual((code, out), (0, '5h ? · 7d 12%'))
                self.assertFalse(os.path.exists(os.path.join(workspace, 'state')))
                self.assertEqual(os.path.exists(default), override == '')

    def test_unwritable_state_still_renders(self):
        os.makedirs(self.state)
        os.chmod(self.state, 0o500)
        self.addCleanup(os.chmod, self.state, 0o700)
        code, out = self.run_script(json.dumps({'rate_limits': {'seven_day': {'used_percentage': 12}}}))
        self.assertEqual((code, out), (0, '5h ? · 7d 12%'))

    def test_undecodable_stdin_is_bad_input(self):
        # Under Python's UTF-8 mode stdin never raises; other locales can.
        with mock.patch.object(sl.sys, 'stdin') as stdin, mock.patch('builtins.print') as printed:
            stdin.read.side_effect = UnicodeDecodeError('ascii', b'\xff', 0, 1, 'bad byte')
            sl.main()
        self.assertEqual(printed.call_args.args[0], 'status: bad input')

    def test_missing_tee_still_renders(self):
        with mock.patch.object(sl, 'TEE', os.path.join(self.tmp.name, 'missing', 'claude_tee.py')), \
                mock.patch.object(sl.sys, 'stdin') as stdin, mock.patch('builtins.print') as printed:
            stdin.read.return_value = json.dumps({'rate_limits': {'seven_day': {'used_percentage': 12}}})
            sl.main()
        self.assertEqual(plain(printed.call_args.args[0]), '5h ? · 7d 12%')
        self.assertFalse(os.path.exists(os.path.join(self.state, 'claude.json')))


if __name__ == '__main__':
    unittest.main()
