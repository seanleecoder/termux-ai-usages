# Status lines

[Back to the README](../README.md)

## Matching status lines

```sh
ai-usages install-statuslines     # backups: *.bak-ai-usages
ai-usages uninstall-statuslines
```

- **Claude Code:** sets `statusLine` in `~/.claude/settings.json` (or
  `$CLAUDE_CONFIG_DIR/settings.json`) to `claude_statusline.py`:
  `dir · 5h 34% · 7d 61% ↻3d · ctx 42%`. The directory is the project name and
  the path below it, usage is percent used, a window's reset countdown shows
  from 50% (yellow, red from 80%), and `usage ?` means the server has not
  reported usage yet, never 0%. Each redraw also saves the usage, as the hook
  does, so it needs no `install-claude-hook`. An existing status line,
  including one wrapped by the hook, is left alone: to switch from the hook,
  run `uninstall-claude-hook`, remove or empty your `statusLine`, then
  `install-statuslines`. Each settings profile is recorded separately. If
  the settings file does not exist yet, it is created when Claude Code is
  installed.
- **agy:** sets `statusLine` in `~/.gemini/antigravity-cli/settings.json` to
  `agy_statusline.py`, which prints Claude's format from agy's `quota` input:
  `dir · 5h 34% · 7d 61% ↻3d · ctx 42%` (Gemini buckets only, percent used,
  countdown from 50%). An existing custom command is left alone.
- **Codex** can only show built-in items, so its `[tui] status_line` is set to
  the same order: `project-name, five-hour-limit, weekly-limit, context-used`.
  Codex still uses its own labels. The line must already exist, on one line,
  in `~/.codex/config.toml`; add it first if it does not:

  ```toml
  [tui]
  status_line = ["project-name"]
  ```

### Moving an older checkout

For hooks installed by an earlier version, update ai-usages at the old
location and run `install-claude-hook` and `install-statuslines` there before
moving. The installers can then record the exact commands they own. If the
Claude installer cannot verify the old record from a backup and you know
which Claude profile it belongs to, select that profile with
`CLAUDE_CONFIG_DIR` as usual and run `ai-usages install-claude-hook --adopt-legacy`.
This binds the old restore record after checking the exact hook command.

After moving, run `install-statuslines` from the new checkout to update the
bundled Claude and agy status lines. If you use the Claude hook, run
`install-claude-hook` to update it. You can run these in either order. The
hook installer leaves a recorded bundled Claude line alone so
`install-statuslines` can update its path.

If you already moved and the old command cannot be verified, keep a
copy of the current settings file. Restore only its `statusLine` field from a
backup you can verify belongs to that file, or from the original status line
value in a restore record you can verify belongs to that profile. If the
verified original had no status line, remove that field. Keep the rest of the
current settings and run the installer from the new checkout.

## Claude Code statusLine hook

For a status line of your own: the bundled Claude status line (see
[Matching status lines](#matching-status-lines)) already saves the usage, and
the hook leaves it unwrapped. `install-claude-hook` wraps Claude Code's
`statusLine` command so each redraw also saves the plan usage it receives.
The status line output stays exactly the same. `uninstall-claude-hook`
restores the original setting only while the recorded command is still
installed in that settings file. If `~/.claude/settings.json` does not exist
yet, it is created. Any tool that later rewrites `statusLine` replaces the
wrapper; run `install-claude-hook` again. Without the hook or the bundled
status line, Claude usage still comes from `claude -p /usage`.
