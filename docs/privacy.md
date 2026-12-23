# Privacy and security

[Back to the README](../README.md)

Nothing is sent anywhere by ai-usages itself. The CLIs it runs use your
existing sign-ins and make their own network requests, as they do when you use
them.

- **Reads:** the stdout of `claude -p /usage`, `codex app-server`,
  `agy -p /usage` and `grok usage --json`, and the stderr of a failed
  `grok usage` (up to 16 KiB, matched against known errors to pick a fixed
  note; none of its text is shown or kept); the JSON that Claude Code and agy
  pass to their status line; and Codex's session logs
  (`~/.codex/sessions/` and `~/.codex/archived_sessions/`). Those logs contain
  your prompts: they are scanned locally for `rate_limits` lines only, and
  nothing else from them is kept or shown. Credential files are never opened.
- **Writes**, in `~/.local/state/ai-usages/` (directory 0700, JSON files 0600):
  `claude.json`, `claude-live.json` and `agy-statusline.json` (usage numbers and
  reset times, for Claude also the high before a drop, for agy every quota
  bucket's numbers), `snapshot.json` (what the notification shows), `claude-hook.json` and `statuslines.json` (your original statusLine
  settings, to restore them), `run.log` (errors, which can include file
  paths). The daemon rotates `run.log` to `run.log.1` at startup or before
  writing the next distinct error if the current log exceeds 1 MiB. The
  directory also holds lock and PID files. A notifier supervised by Termux
  services writes no `run.log`: its errors go to
  `$PREFIX/var/log/sv/ai-usages/`, where the service logger rotates them.
- **Changes your configuration** through the hook and status line install and
  uninstall commands. Claude uses `~/.claude/settings.json`, agy uses
  `~/.gemini/antigravity-cli/settings.json`, and Codex uses
  `~/.codex/config.toml`. Install saves existing settings as `*.bak-ai-usages`.
  Repointing an installed Claude or agy hook saves the immediately preceding
  settings as `*.bak-ai-usages.repoint` and keeps the original install backup.
  Both backups can contain everything in the settings file, including an
  `env` block. Uninstall leaves the backups in place. If older code already
  replaced an install backup during a move, that copy cannot be reconstructed.
- **Runs:** the four CLIs (from the state directory, never your project
  directory), `termux-notification`, and, through the Claude hook, your
  original status line command, through the shell exactly as Claude Code would.
  The bundled status lines are run by Claude Code and agy themselves.
- The ongoing notification can be visible on the lock screen. Hide it in
  Android's notification settings for Termux:API if that matters to you.

To report a security problem, see [SECURITY.md](../SECURITY.md).
