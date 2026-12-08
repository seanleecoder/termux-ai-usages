import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

from ai_usages import __main__ as cli, agy_statusline  # noqa: E402
from ai_usages.state import read_json  # noqa: E402

def read(path):
    with open(path, encoding='utf-8') as handle:
        return handle.read()


# Optional: a Claude Code statusline script whose format agy_statusline.py should match.
STATUSLINE = os.environ.get('AI_USAGES_CLAUDE_STATUSLINE', '')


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
        if os.path.isfile(STATUSLINE):
            direct = subprocess.run([sys.executable, '-I', STATUSLINE], input=json.dumps(claude),
                                    capture_output=True, text=True, timeout=30).stdout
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
                                                         'note': 'drop me'}}))
        text = read(os.path.join(self.tmp.name, 'agy-statusline.json'))
        self.assertNotIn('example.com', text)
        self.assertNotIn('drop me', text)
        self.assertEqual(json.loads(text)['quota'], {'gemini-weekly': {'remaining_fraction': 0.5,
                                                                       'reset_time': '2026-12-13T07:03:50Z'}})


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
                                               'CODEX_HOME': os.path.dirname(self.codex)})
        patcher.start()
        self.addCleanup(patcher.stop)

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


if __name__ == '__main__':
    unittest.main()
