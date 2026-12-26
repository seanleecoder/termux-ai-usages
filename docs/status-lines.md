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
  reported usage yet, never 0%. Each redraw also saves the usage. An existing
  status line is left alone: to switch, remove or empty your `statusLine`, then
  run `install-statuslines`. Without the bundled line, Claude usage still comes
  from `claude -p /usage`. Each settings profile is recorded separately. If
  the settings file does not exist yet, it is created when Claude Code is
  installed.
- **agy:** sets `statusLine` in `~/.gemini/antigravity-cli/settings.json` to
  `agy_statusline.py`, which prints Claude's format from agy's `quota` input:
  `dir · 5h 34% · 7d 61% ↻3d · ctx 42%` (Gemini buckets only, percent used,
  countdown from 50%). An existing custom command is left alone. Redrawing
  the same usage keeps its original capture time and countdown. An absolute
  reset time with a time zone takes precedence over relative seconds; small
  changes (up to 60 seconds from the original deadline) don't refresh the
  reading. Without an absolute deadline, the same percentage in a new window
  can look like a redraw until usage changes or the notifier polls. See
  [how the notifier combines readings](sources.md#antigravity).
- **Codex** can only show built-in items, so its `[tui] status_line` is set to
  the same order: `project-name, five-hour-limit, weekly-limit, context-used`.
  Codex still uses its own labels. The line must already exist, on one line,
  in `~/.codex/config.toml`; add it first if it does not:

  ```toml
  [tui]
  status_line = ["project-name"]
  ```

Both scripts need `statusline_common.py` beside them. If it is missing, or
anything else goes wrong, they print `status: error` and never stop the session.

### Moving a checkout

After moving, run `install-statuslines` from the new checkout. It updates the
Claude and agy commands that it installed itself and leaves any other command
alone.

If you already moved and the old command is reported as not ours, restore the
`statusLine` field from a backup that you can verify belongs to that settings
file, or remove the field. Keep the rest of the current settings, then run the
installer from the new checkout.

### Upgrading from the Claude hook

`install-claude-hook`, which kept your own status line and saved its usage, was
removed after 0.4.0. Run `uninstall-claude-hook` with the old version before you
upgrade: with this version the wrapped status line stays empty.
