# Tortoise Plugin for OpenCode V2

Per-turn volunteering-memory injection plugin for OpenCode V2 (`@opencode/plugin` v2.x).

## Install

```bash
tortoise install opencode --dir <project>
```

Installs this plugin to `<project>/.opencode/plugins/tortoise/`, where OpenCode V2 auto-discovers local plugins.

## Session Ingestion

Import OpenCode sessions from `$XDG_DATA_HOME/opencode/opencode.db` (default `~/.local/share/opencode/opencode.db`):

```bash
tortoise sessions import --harness opencode ~/.local/share/opencode/opencode.db
```

To select a specific session:

```bash
tortoise sessions import --harness opencode ~/.local/share/opencode/opencode.db::<session-id>
```

## Disable

Set `TORTOISE_INJECT=0` or uninstall with:

```bash
tortoise install opencode --dir <project> --uninstall
```
