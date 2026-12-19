"""Tests for the macOS SwiftBar plugin and entry-point Python version guard."""
import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_PATH = os.path.join(ROOT, 'macos', 'ai-usages.15s.py')
ENTRY_PATH = os.path.join(ROOT, 'ai-usages')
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
        self.assertIn('Last snapshot:', lines)
        self.assertIn('CX: 5h 15% | font=Menlo trim=false', lines)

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
