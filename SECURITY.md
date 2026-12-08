# Security policy

Please report security problems privately through GitHub's
[private vulnerability reporting](https://github.com/seanleecoder/termux-ai-usages/security/advisories/new)
rather than in a public issue. Include the version (`ai-usages --version`),
what you ran and what happened.

## Trust model

ai-usages runs as your Termux user and trusts that user's files and the CLIs
it finds on PATH or in `~/.local/bin`. It does not defend against another
process running as the same user.

- It runs `claude`, `codex`, `agy` and `grok` with your sign-ins, from its
  state directory, and `termux-notification`.
- The Claude Code hook runs your original status line command through the
  shell, as Claude Code itself would.
- Its state directory (`~/.local/state/ai-usages`, mode 0700) holds usage
  numbers, your original status line settings and the loop's log. Backups of
  edited settings sit beside the originals with the same mode. The install
  backup is `*.bak-ai-usages`. A separate rolling `*.bak-ai-usages.repoint`
  backup captures settings immediately before a Claude or agy hook is repointed.
- Codex session logs, which contain prompts, are read locally for rate-limit
  lines only. Nothing from them besides usage numbers is kept.

See "Privacy and security" in the [README](README.md) for the full list of
what is read, written and run.
