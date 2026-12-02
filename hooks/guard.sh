#!/bin/sh
# Morai guardrail hook entrypoint (SK-201).
# Prefers the plugin venv interpreter (has PyYAML for .morai/guardrails.yaml), falls back to python3.
# Runs from the plugin root so `servers` always resolves to the plugin's package, never the project's.
ROOT="${CLAUDE_PLUGIN_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"
PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || PY="${UV_PROJECT_ENVIRONMENT:+$UV_PROJECT_ENVIRONMENT/bin/python}"
cd "$ROOT" || exit 0
if [ -n "$PY" ] && [ -x "$PY" ]; then
  exec "$PY" -m servers.guard.hook
elif command -v uv >/dev/null 2>&1; then
  # No venv found: let uv provide the project environment (PyYAML) so guardrails.yaml still applies.
  exec uv run --quiet --project "$ROOT" python -m servers.guard.hook
fi
PY="$(command -v python3)"
[ -n "$PY" ] || exit 0
exec "$PY" -m servers.guard.hook
