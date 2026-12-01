"""Path classification shared by file-tool rules and Bash rules (G5)."""

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass
from pathlib import Path

from servers.guard.policy import Policy


@dataclass(frozen=True)
class Context:
    project_dir: Path
    cwd: Path
    plugin_root: Path | None


def resolve(raw: str, ctx: Context) -> Path:
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        p = ctx.cwd / p
    return Path(os.path.normpath(p))


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def is_outside_project(path: Path, ctx: Context) -> bool:
    return not _is_within(path, ctx.project_dir)


def _matches(path: Path, patterns: list[str], ctx: Context) -> bool:
    try:
        rel = path.relative_to(ctx.project_dir).as_posix()
    except ValueError:
        rel = None
    for pat in patterns:
        if "/" not in pat:
            # Bare names (".env") match the basename anywhere, inside or outside the project.
            if fnmatch.fnmatchcase(path.name, pat):
                return True
        elif rel is not None and (
            fnmatch.fnmatchcase(rel, pat) or (pat.endswith("/**") and rel == pat[:-3])
        ):
            return True
    return False


def read_violation(path: Path, policy: Policy, ctx: Context) -> str | None:
    if _matches(path, policy.allow_paths, ctx):
        return None
    if _matches(path, policy.deny_read, ctx):
        return f"'{path.name}' is a secrets file (paths.deny_read)"
    return None


def write_violation(path: Path, policy: Policy, ctx: Context) -> str | None:
    reason = read_violation(path, policy, ctx)
    if reason:
        return reason
    if _matches(path, policy.allow_paths, ctx):
        return None
    if _matches(path, policy.deny_write, ctx):
        return f"'{path}' is a protected Morai file (paths.deny_write) — use the morai-* MCP tools"
    root = ctx.plugin_root
    # Plugin brain files (agents/, rules/...) are read-only for the agent — except when the
    # project *is* the plugin source (developing subkontrol itself with --plugin-dir).
    if root and _is_within(path, root) and not _is_within(ctx.project_dir, root):
        return f"'{path}' is inside the installed Morai plugin (read-only brain files)"
    return None
