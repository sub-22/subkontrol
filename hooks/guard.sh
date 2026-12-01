#!/bin/sh
# Morai guardrail hook entrypoint (SK-201).
# Prefers the plugin venv interpreter (has PyYAML for .morai/guardrails.yaml), falls back to python3.
# Runs from the plugin root so `servers` always resolves to the plugin's package, never the project's.
ROOT="${CLAUDE_PLUGIN_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"
PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
[ -n "$PY" ] || exit 0
cd "$ROOT" || exit 0
exec "$PY" -m servers.guard.hook
