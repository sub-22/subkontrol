# Morai Guardrails (SK-201)

Prompt rules (GATEs, reflexes) can be ignored by the model. Guardrails enforce the
irreversible subset at the **harness** level via a `PreToolUse` hook shipped with the plugin
(`hooks/hooks.json` → `hooks/guard.sh` → `servers/guard/`). They apply in every project that
installs Morai, independent of which skill is active.

## Rules

| ID | Maps to | Triggers | Default |
|----|---------|----------|---------|
| G1 | Protected branch | `git push` (Bash or `morai-git push`) to / delete of a protected branch; `push --all/--mirror`; force push without `--force-with-lease` (`-f`, `+ref`); bare `git push` when the current branch cannot be determined | **deny** |
| G3 | R-015 | `git checkout -b`, `git switch -c`, `git branch <name>`, `morai-git create_branch` | **ask** |
| G4 | R-011 / Tier 3 | `rm -r…`, `rm` outside the project, `find -delete`, `git reset --hard`, `git clean -f`, `git branch -d/-D`, remote branch delete, `DROP TABLE/DATABASE/SCHEMA`, `TRUNCATE`, `alembic downgrade`, `migrate reset`, `db:drop`, `morai-file delete_file`, custom `destructive_patterns` | **ask** |
| G5 | Brain + secrets | Write to `.morai/guardrails.yaml`, `.morai/memory/**`, `.morai/pipeline/**`, the installed plugin dir; read or write `.env`, `.env.*` (except `.env.example/.sample/.template`). Covers Read/Edit/Write/MultiEdit/NotebookEdit, `morai-file`, and Bash | **deny** |
| G8 | Self-disable | Write to Claude Code settings: `.claude/settings.json`, `.claude/settings.local.json` (any project) and `~/.claude/settings*.json` — these can set `MORAI_GUARD=off`, `disableAllHooks`, or disable the plugin | **ask** |

`deny` blocks the call and tells the model why. `ask` raises the normal Claude Code permission
prompt so a human decides. Every deny/ask is appended to `.morai/guardrails.jsonl`
(input for `/morai:kaizen` and `/morai:reflect`); credentials in the logged command
(bearer/basic tokens, `*_TOKEN=`/`password=`, `-pSECRET`, `sk-`/`ghp_`/`xox?-` keys,
`user:pass@` URLs) are masked as `***`.

Not covered yet (phase 2): commit/PR approval (G2, waits for G7 `UserPromptSubmit`
approval capture) and blocking push when the last test run failed (G6, R-004).

## Configure / bypass on purpose

Only a human can relax the policy; the agent cannot edit the policy file (G5).

1. **Per project, permanent** — copy `templates/guardrails.yaml` to `.morai/guardrails.yaml`
   and change a level (`deny` → `ask` → `"off"`), the protected branch list, or add patterns.
   Quote `"off"`: bare `off` is a YAML boolean (also accepted, but explicit is clearer).
2. **One session, everything off** — launch Claude Code with `MORAI_GUARD=off claude`.
   The hook reads the environment Claude Code was started with, so a Bash `export` inside
   the session has no effect.
3. **One call** — for `ask` rules, approve the permission prompt.

If the override file is invalid or PyYAML is unavailable, the hook falls back to the
built-in defaults (strict) and prints a warning.

## Limits (by design)

- Bash parsing is best-effort (`shlex` + `&&`/`;`/`|` split, `sh -c` unwrapped). It stops the
  commands an agent writes in practice, not deliberate obfuscation (`eval`, base64, scripts).
- `Grep`/`Glob` are not matched; a `.env` value can still surface through a recursive grep.
- Fail-open: an internal hook error allows the call (with a stderr warning), **except**
  anything that looks like a push, which is denied (G1 fails closed).
- Developing subkontrol itself with `--plugin-dir .`: the plugin-dir write protection is
  skipped when the project *is* the plugin root.
