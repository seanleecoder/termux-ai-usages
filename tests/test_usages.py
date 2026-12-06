import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

from ai_usages import __main__ as cli, claude_tee, collectors, notify  # noqa: E402
from ai_usages.state import read_json  # noqa: E402

NOW = 1_796_540_000.0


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


class ClaudeTeeTest(TempState):
    STATUSLINE = os.path.expanduser('~/src/personal/agent-config/toolkit/statusline/claude-statusline.py')

    def session(self, limits=True):
        data = {'workspace': {'current_dir': '/secret/project/path', 'project_dir': '/secret/project'},
                'cwd': '/secret/project/path', 'context_window': {'used_percentage': 42}}
        if limits:
            data['rate_limits'] = {'five_hour': {'used_percentage': 34, 'resets_at': NOW + 600},
                                   'seven_day': {'used_percentage': 61.5, 'resets_at': NOW + 3 * 86400}}
        return json.dumps(data)

    def run_tee(self, args, stdin):
        return subprocess.run([sys.executable, '-I', '-B', claude_tee.__file__] + args, input=stdin,
                              capture_output=True, text=True, env=dict(os.environ), timeout=30)

    def test_saves_only_rate_limit_numbers(self):
        claude_tee.save(self.session(), NOW)
        with open(os.path.join(self.state, 'claude.json')) as handle:
            text = handle.read()
        self.assertNotIn('secret', text)
        self.assertEqual(json.loads(text), {
            'captured_at': NOW,
            'five_hour': {'used_percentage': 34, 'resets_at': NOW + 600},
            'seven_day': {'used_percentage': 61.5, 'resets_at': NOW + 3 * 86400}})

    def test_session_without_rate_limits_keeps_previous_values(self):
        claude_tee.save(self.session(), NOW)
        claude_tee.save(self.session(limits=False), NOW + 60)
        claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': None}}}), NOW + 90)
        self.assertEqual(read_json(os.path.join(self.state, 'claude.json'))['captured_at'], NOW)

    @unittest.skipUnless(os.path.exists(STATUSLINE), 'claude-statusline.py not present')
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


USAGE_TEXT = """You are currently using your subscription to power your Claude Code usage

Current session: 16% used · resets Dec 6, 11:49am (UTC)
Current week (all models): 12% used · resets Dec 10, 12:59pm (UTC)

What's contributing to your usage?
  95%  Check which models your subagents use
"""


class ClaudeLiveTest(TempState):
    def test_parse_usage_text(self):
        now = collectors.iso_epoch('2026-12-06T09:00:00Z')
        windows = collectors.claude_usage_windows(USAGE_TEXT, now)
        self.assertEqual(windows, [
            {'label': '5h', 'used': 16.0, 'resets_at': collectors.iso_epoch('2026-12-06T11:49:00Z')},
            {'label': '7d', 'used': 12.0, 'resets_at': collectors.iso_epoch('2026-12-10T12:59:00Z')}])

    def test_reset_variants(self):
        now = collectors.iso_epoch('2026-12-30T22:00:00Z')
        self.assertEqual(collectors.claude_reset('Jan 2, 4pm (UTC)', now), collectors.iso_epoch('2027-01-02T16:00:00Z'))
        self.assertEqual(collectors.claude_reset('1am (UTC)', now), collectors.iso_epoch('2026-12-31T01:00:00Z'))
        self.assertEqual(collectors.claude_reset('12:30pm', now), collectors.iso_epoch('2026-12-31T12:30:00Z'))
        self.assertIsNone(collectors.claude_reset('Dec 31, 4pm (Europe/Berlin)', now))
        self.assertIsNone(collectors.claude_reset('soon', now))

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

    def test_newer_statusline_wins_and_cache(self):
        live = collectors.Claude(self.state, command=self.fake_claude(USAGE_TEXT))
        live.collect(NOW)
        claude_tee.save(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 20}}}), NOW + 30)
        provider = live.collect(NOW + 60)  # cached live read is older than the status line
        self.assertEqual((provider['captured_at'], provider['windows'][0]['used']), (NOW + 30, 20))
        self.assertEqual(live.collect(NOW + 200)['captured_at'], NOW + 200)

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
        provider = self.codex.collect(NOW)
        self.assertEqual(provider['windows'], [])
        self.assertIn('no data', provider['note'])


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

    def test_rpc_against_fake_server(self):
        server = ("import json,sys\n"
                  "for line in sys.stdin:\n"
                  "    m=json.loads(line)\n"
                  "    if m.get('id')==1:\n"
                  "        print(json.dumps({'id':1,'result':%r}), flush=True)\n") % (LIVE_RESULT,)
        result, error = collectors.codex_rate_limits([sys.executable, '-c', server], timeout=10)
        self.assertIsNone(error)
        self.assertEqual(result['rateLimits']['secondary']['usedPercent'], 27)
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
        agy = collectors.Antigravity(every=0)
        with mock.patch.object(agy, 'run', return_value=(collectors.agy_windows(AGY_OUTPUT), None)):
            self.assertEqual(agy.collect(NOW)[0]['captured_at'], NOW)
        with mock.patch.object(agy, 'run', return_value=(None, 'agy failed: TimeoutExpired')):
            providers = agy.collect(NOW + 10)
        self.assertEqual(providers[0]['captured_at'], NOW)
        self.assertIn('TimeoutExpired', providers[0]['note'])

    def test_caches_between_calls(self):
        agy = collectors.Antigravity(every=180)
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
        agy = collectors.Antigravity(every=180, state=self.state)
        run = mock.patch.object(agy, 'run', return_value=(collectors.agy_windows(AGY_OUTPUT), None)).start()
        self.addCleanup(mock.patch.stopall)
        return agy, run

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

    def test_uninstall_without_statusline_removes_key(self):
        self.write_settings({'model': 'opus'})
        self.quiet(cli.cmd_install_hook)
        self.quiet(cli.cmd_uninstall_hook)
        self.assertEqual(read_json(self.settings), {'model': 'opus'})


if __name__ == '__main__':
    unittest.main()
