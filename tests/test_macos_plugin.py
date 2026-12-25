"""Tests for the macOS SwiftBar plugin and entry-point Python version guard."""
import fcntl
import importlib.util
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_PATH = os.path.join(ROOT, 'macos', 'ai-usages.15s.py')
ENTRY_PATH = os.path.join(ROOT, 'ai-usages')
RENDER_PATH = os.path.join(ROOT, 'macos', 'render-launchagent.py')
sys.path.insert(0, os.path.join(ROOT, 'src'))

from ai_usages import __main__ as cli  # noqa: E402
NOW = 1_776_000_000


def load_plugin():
    spec = importlib.util.spec_from_file_location('ai_usages_macos_plugin', PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MacosPluginTest(unittest.TestCase):
    def setUp(self):
        self.plugin = load_plugin()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = self.tmp.name

    def write_snapshot(self, data):
        with open(os.path.join(self.state, 'snapshot.json'), 'w', encoding='utf-8') as handle:
            json.dump(data, handle)

    def hold_lock(self):
        handle = open(os.path.join(self.state, 'run.lock'), 'a')
        self.addCleanup(handle.close)
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle

    def test_renders_live_snapshot_when_daemon_running(self):
        self.hold_lock()
        self.write_snapshot({
            'generated_at': NOW - 20,
            'providers': [
                {'id': 'claude', 'name': 'CC', 'captured_at': NOW - 20, 'note': None,
                 'windows': [{'label': '5h', 'used': 34, 'resets_at': NOW + 7800},
                             {'label': '7d', 'used': 61, 'resets_at': NOW + 3 * 86400}]},
                {'id': 'agy', 'name': 'AGY', 'captured_at': NOW - 20, 'note': None,
                 'windows': [{'label': '5h', 'used': 82, 'resets_at': NOW + 3600}]},
            ],
        })
        output = self.plugin.format_plugin(self.state, now=NOW)
        lines = output.splitlines()
        self.assertEqual(lines[0], 'CC 34/61 · AGY 82⚠')
        self.assertEqual(lines[1], '---')
        self.assertIn('CC: 5h 34% ↻2h10m · 7d 61% ↻3d | font=Menlo trim=false', lines)
        self.assertIn('AGY: 5h 82%⚠ ↻1h00m | font=Menlo trim=false', lines)
        self.assertTrue(any(line.startswith('Refresh | bash=/usr/bin/touch ') for line in lines))
        self.assertTrue(any(line.startswith('Open log | bash=/usr/bin/open ') for line in lines))
        self.assertFalse(any('refresh=true' in line for line in lines))

    def test_agy_shows_its_age_only_above_15_minutes(self):
        self.hold_lock()
        for minutes, age in ((9, ''), (16, ' (16m old)')):
            with self.subTest(minutes=minutes):
                self.write_snapshot({
                    'generated_at': NOW - 20,
                    'providers': [
                        {'id': 'agy', 'name': 'AGY', 'captured_at': NOW - minutes * 60, 'note': None,
                         'windows': [{'label': '5h', 'used': 12, 'resets_at': None}]},
                    ],
                })
                lines = self.plugin.format_plugin(self.state, now=NOW).splitlines()
                self.assertIn(f'AGY: 5h 12%{age} | font=Menlo trim=false', lines)

    def test_marks_wedged_daemon_when_snapshot_is_stale(self):
        self.hold_lock()
        self.write_snapshot({
            'generated_at': NOW - (self.plugin.STALE_DAEMON + 60),
            'providers': [
                {'id': 'claude', 'name': 'CC', 'captured_at': NOW - 300, 'note': None,
                 'windows': [{'label': '5h', 'used': 12, 'resets_at': None}]},
            ],
        })
        output = self.plugin.format_plugin(self.state, now=NOW)
        lines = output.splitlines()
        self.assertEqual(lines[0], 'CC 12 (stale)')
        self.assertTrue(any('daemon may be wedged' in line for line in lines))

    def test_waiting_state_when_running_without_snapshot_or_corrupt_snapshot(self):
        self.hold_lock()
        output = self.plugin.format_plugin(self.state, now=NOW)
        self.assertEqual(output.splitlines()[0], 'ai-usages (waiting)')
        with open(os.path.join(self.state, 'snapshot.json'), 'w', encoding='utf-8') as handle:
            handle.write('{not json')
        output = self.plugin.format_plugin(self.state, now=NOW)
        self.assertEqual(output.splitlines()[0], 'ai-usages (waiting)')

    def test_stopped_state_when_daemon_not_running(self):
        self.write_snapshot({
            'generated_at': NOW - 10,
            'providers': [
                {'id': 'codex', 'name': 'CX', 'captured_at': NOW - 10, 'note': None,
                 'windows': [{'label': '5h', 'used': 15, 'resets_at': None}]},
            ],
        })
        output = self.plugin.format_plugin(self.state, now=NOW)
        lines = output.splitlines()
        self.assertEqual(lines[0], 'ai-usages (stopped)')
        self.assertIn('Daemon is not running', lines)
        # One command for a job that is still loaded, one for after the documented `launchctl bootout`.
        self.assertEqual([line for line in lines if 'launchctl' in line], [
            'Restart: launchctl kickstart -k gui/$(id -u)/io.github.seanleecoder.ai-usages | font=Menlo',
            'After bootout: launchctl bootstrap gui/$(id -u) '
            '~/Library/LaunchAgents/io.github.seanleecoder.ai-usages.plist | font=Menlo',
        ])
        self.assertIn('Last snapshot:', lines)
        self.assertIn('CX: 5h 15% | font=Menlo trim=false', lines)

    def test_long_interval_from_tick_is_not_stale_until_interval_plus_poll_allowance(self):
        self.hold_lock()
        collector = mock.Mock()
        collector.collect.return_value = [
            {'id': 'claude', 'name': 'CC', 'captured_at': NOW, 'note': None,
             'windows': [{'label': '5h', 'used': 12, 'resets_at': None}]}]
        with mock.patch.dict(os.environ, {'AI_USAGES_NOTIFY': 'menubar'}), \
                mock.patch.object(cli.time, 'time', return_value=NOW):
            cli.tick(collector, self.state, None, True, 'touch refresh', 600)
        self.assertEqual(self.plugin.format_plugin(self.state, now=NOW + 300).splitlines()[0], 'CC 12')
        output = self.plugin.format_plugin(self.state, now=NOW + 900)
        self.assertEqual(output.splitlines()[0], 'CC 12 (stale)')
        self.assertIn('daemon may be wedged', output)

    def test_slow_polls_are_not_stale_because_the_snapshot_records_completion(self):
        self.hold_lock()
        clock = [NOW]

        def slow_collect(now, force=False):
            clock[0] += 180  # every CLI close to its timeout
            return [{'id': 'claude', 'name': 'CC', 'captured_at': now, 'note': None,
                     'windows': [{'label': '5h', 'used': 12, 'resets_at': None}]}]

        collector = mock.Mock()
        collector.collect.side_effect = slow_collect
        with mock.patch.dict(os.environ, {'AI_USAGES_NOTIFY': 'menubar'}), \
                mock.patch.object(cli.time, 'time', side_effect=lambda: clock[0]):
            cli.tick(collector, self.state, None, True, 'touch refresh', 30)
        with open(os.path.join(self.state, 'snapshot.json'), encoding='utf-8') as handle:
            self.assertEqual(json.load(handle)['generated_at'], NOW + 180)
        # Interval plus the next slow poll after this one started: still a healthy daemon.
        self.assertEqual(self.plugin.format_plugin(self.state, now=NOW + 350).splitlines()[0], 'CC 12')
        stale = NOW + 180 + self.plugin.STALE_DAEMON + 1
        self.assertEqual(self.plugin.format_plugin(self.state, now=stale).splitlines()[0], 'CC 12 (stale)')

    def test_malformed_provider_records_fall_back_to_waiting_or_stopped(self):
        malformed = {
            'empty provider': [{}],
            'missing name': [{'id': 'x', 'captured_at': None, 'note': None,
                              'windows': [{'label': '5h', 'used': 1, 'resets_at': None}]}],
            'malformed window': [{'id': 'x', 'name': 'X', 'captured_at': None, 'note': None, 'windows': [{}]}],
        }
        for case, reset in (('infinite reset', float('inf')), ('huge reset', 10**400)):
            malformed[case] = [{'id': 'x', 'name': 'X', 'captured_at': None, 'note': None,
                                'windows': [{'label': '5h', 'used': 1, 'resets_at': reset}]}]
        for running in (False, True):
            if running:
                self.hold_lock()
            for case, providers in malformed.items():
                with self.subTest(case=case, running=running):
                    self.write_snapshot({'generated_at': NOW, 'providers': providers})
                    lines = self.plugin.format_plugin(self.state, now=float(NOW)).splitlines()
                    self.assertEqual(lines[0], 'ai-usages (waiting)' if running else 'ai-usages (stopped)')
                    self.assertNotIn('Last snapshot:', lines)

    def test_launcher_skips_old_python_and_reports_when_none_qualifies(self):
        old_dir, good_dir = os.path.join(self.state, 'old'), os.path.join(self.state, 'good')
        os.makedirs(old_dir)
        os.makedirs(good_dir)
        old = os.path.join(old_dir, 'python3')
        with open(old, 'w') as handle:  # an interpreter that fails the 3.11 check, like Apple's 3.9
            handle.write('#!/bin/sh\nexit 1\n')
        os.chmod(old, 0o755)
        good = os.path.join(good_dir, 'python3')
        os.symlink(sys.executable, good)
        env = {'AI_USAGES_STATE': self.state, 'PATH': self.state,
               'PYTHONHOME': os.path.join(self.state, 'missing')}

        def launch(candidates):
            return subprocess.run(['/bin/sh', PLUGIN_PATH], capture_output=True, text=True,
                                  env=dict(env, AI_USAGES_PYTHON_CANDIDATES=candidates))

        found = launch(f'{old} {good}')
        self.assertEqual((found.returncode, found.stderr), (0, ''))
        self.assertEqual(found.stdout.splitlines()[0], 'ai-usages (stopped)')
        missing = launch(old)
        self.assertEqual((missing.returncode, missing.stderr), (0, ''))
        self.assertEqual(missing.stdout.splitlines()[:2], ['ai-usages (needs Python 3.11+)', '---'])

    def test_launcher_never_probes_apple_python(self):
        # Without the Command Line Tools, running Apple's stub opens their install dialog on every refresh.
        if not os.path.exists('/usr/bin/python3'):
            self.skipTest('no /usr/bin/python3')
        result = subprocess.run(['/bin/sh', '-x', PLUGIN_PATH], capture_output=True, text=True,
                                env={'AI_USAGES_STATE': self.state, 'PATH': '/usr/bin:/bin',
                                     'AI_USAGES_PYTHON_CANDIDATES': os.path.join(self.state, 'missing')})
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.splitlines()[0], 'ai-usages (needs Python 3.11+)')
        self.assertNotRegex(result.stderr, r'(?m)^\+ /usr/bin/python3(?:\s|$)')

    def test_rendered_launchagent_path_finds_clis_outside_default_dirs(self):
        home = os.path.join(self.state, 'home')
        bun = os.path.join(home, '.bun', 'bin')
        nvm = os.path.join(home, '.nvm', 'versions', 'node', 'v22.0.0', 'bin')
        for directory, name in ((bun, 'claude'), (nvm, 'codex')):
            os.makedirs(directory)
            stub = os.path.join(directory, name)
            with open(stub, 'w') as handle:
                handle.write('#!/bin/sh\n')
            os.chmod(stub, 0o755)
        result = subprocess.run([sys.executable, '-I', '-B', RENDER_PATH, '--python', sys.executable], capture_output=True,
                                env={'HOME': home, 'PATH': os.pathsep.join([bun, nvm, '/usr/bin', '/bin'])})
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = plistlib.loads(result.stdout)
        path = rendered['EnvironmentVariables']['PATH']
        self.assertEqual(shutil.which('claude', path=path), os.path.join(bun, 'claude'))
        self.assertEqual(shutil.which('codex', path=path), os.path.join(nvm, 'codex'))
        self.assertEqual(rendered['ProgramArguments'][:4],
                         [os.path.abspath(sys.executable), '-I', '-B', os.path.join(ROOT, 'ai-usages')])
        self.assertNotRegex(plistlib.dumps(rendered).decode(), '__[A-Z]+__')

    def test_launchagent_profiles(self):
        cwd = os.path.realpath(self.state)
        profiles = {'CODEX_HOME': 'work profile/../__HOME__', 'CLAUDE_CONFIG_DIR': os.path.join(cwd, 'Claude Work')}
        base_keys = {'PATH', 'AI_USAGES_STATE', 'AI_USAGES_NOTIFY'}
        for overrides in (profiles, {'CODEX_HOME': ''}, {'CLAUDE_CONFIG_DIR': ''}):
            with self.subTest(overrides=overrides):
                result = subprocess.run([sys.executable, '-I', '-B', RENDER_PATH, '--python', sys.executable],
                                        cwd=cwd, env=dict(overrides, HOME=cwd, PATH='/usr/bin', SECRET='hidden'),
                                        capture_output=True, check=True)
                env = plistlib.loads(result.stdout)['EnvironmentVariables']
                expected = {k: os.path.join(cwd, v) for k, v in overrides.items() if v}
                self.assertEqual(set(env), base_keys | set(expected))
                with mock.patch.dict(os.environ, dict(env, HOME=cwd), clear=True):
                    self.assertEqual(cli.Collector(cwd).codex.home, expected.get('CODEX_HOME', cwd + '/.codex'))
                    base = expected.get('CLAUDE_CONFIG_DIR', cwd + '/.claude')
                    self.assertEqual(cli.claude_settings(), os.path.join(base, 'settings.json'))

    def test_launchagent_state_is_shared_with_shell_and_plugin(self):
        cwd = os.path.realpath(self.state)
        home = os.path.join(cwd, 'home')
        default = os.path.join(home, '.local', 'state', 'ai-usages')
        spaced = os.path.join(cwd, 'Application Support', 'ai-usages')
        cases = {'absolute with spaces': (spaced, spaced),
                 'relative with a placeholder name': ('state/__HOME__', os.path.join(cwd, 'state', '__HOME__')),
                 'unset': (None, default), 'empty': ('', default)}
        plists = {}
        for name, (raw, expected) in cases.items():
            with self.subTest(name):
                env = {'HOME': home, 'PATH': '/usr/bin'}
                if raw is not None:
                    env['AI_USAGES_STATE'] = raw
                result = subprocess.run([sys.executable, '-I', '-B', RENDER_PATH, '--python', sys.executable],
                                        cwd=cwd, env=env, capture_output=True, check=True)
                job = plistlib.loads(result.stdout)
                self.assertEqual((job['EnvironmentVariables']['AI_USAGES_STATE'], job['WorkingDirectory'],
                                  job['StandardOutPath'], job['StandardErrorPath']),
                                 (expected, expected, expected + '/run.log', expected + '/run.log'))
                if '__' not in (raw or ''):
                    for placeholder in ('__STATE__', '__PYTHON__', '__CHECKOUT__', '__PATH__', '__HOME__'):
                        self.assertNotIn(placeholder, result.stdout.decode())
                plists[name] = result.stdout

        agents = os.path.join(home, 'Library', 'LaunchAgents')
        os.makedirs(agents)
        with open(os.path.join(agents, self.plugin.LAUNCHD_LABEL + '.plist'), 'wb') as handle:
            handle.write(plists['absolute with spaces'])
        with mock.patch.dict(os.environ, {'HOME': home}):
            os.environ.pop('AI_USAGES_STATE', None)
            self.assertEqual(self.plugin.state_path(), spaced)
            os.environ['AI_USAGES_STATE'] = cwd
            self.assertEqual(self.plugin.state_path(), cwd)

    def test_launchagent_python_selection(self):
        good = os.path.join(self.state, 'stable-python')
        os.symlink(sys.executable, good)
        old = os.path.join(self.state, 'old')
        with open(old, 'w') as handle:
            handle.write('#!/bin/sh\nexit 1\n')
        os.chmod(old, 0o755)
        for override in ('stable-python', old, 'missing', '', '/usr/bin/true'):
            with self.subTest(override=override):
                result = subprocess.run([sys.executable, '-I', '-B', RENDER_PATH, '--python', override],
                                        env={'HOME': self.state, 'PATH': self.state}, capture_output=True)
                if override == 'stable-python':
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(plistlib.loads(result.stdout)['ProgramArguments'][0], good)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, b'')
                    self.assertIn(b'3.11', result.stderr)

        spec = importlib.util.spec_from_file_location('renderer', RENDER_PATH)
        renderer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(renderer)
        for candidates, expected in (((old, good), good), ((old,), sys.executable)):
            with self.subTest(candidates=candidates), mock.patch.object(renderer, 'STABLE_PYTHONS', candidates), \
                    mock.patch.object(sys, 'stdout') as output:
                self.assertEqual(renderer.main([]), 0)
                data = output.buffer.write.call_args.args[0]
                self.assertEqual(plistlib.loads(data)['ProgramArguments'][0], expected)
        with mock.patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('python', 10)), \
                mock.patch.object(sys, 'stdout') as output, mock.patch.object(sys, 'stderr'):
            self.assertNotEqual(renderer.main([]), 0)
            output.buffer.write.assert_not_called()

    def test_entry_python_version_guard_rejects_below_3_11(self):
        code = (
            'import runpy, sys\n'
            'sys.version_info = (3, 9, 6, "final", 0)\n'
            f'runpy.run_path({ENTRY_PATH!r}, run_name="__main__")\n'
        )
        result = subprocess.run([sys.executable, '-I', '-B', '-c', code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Python 3.11 or newer', result.stderr)
        self.assertNotIn('Traceback', result.stderr)


if __name__ == '__main__':
    unittest.main()
