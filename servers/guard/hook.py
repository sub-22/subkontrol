"""Hook entrypoint — `python -m servers.guard.hook` (wired by hooks/hooks.json).

PreToolUse: answers with a permissionDecision
  deny → tool call blocked, reason returned to the model
  ask  → Claude Code shows a permission prompt to the human
  silent exit 0 → normal permission flow continues.
PostToolUse: G11 — adds an "untrusted content" note (and injection warning) to results
  from external sources; see servers/guard/untrusted.py.

Kill switch: MORAI_GUARD=off in the environment Claude Code was launched with.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from servers.guard.bash_rules import Finding, check_bash
from servers.guard.egress import mcp_egress
from servers.guard.paths import (
    Context,
    harness_config_violation,
    read_violation,
    resolve,
    write_violation,
)
from servers.guard.policy import POLICY_FILE, Policy, load_policy
from servers.guard.sensitive import redact
from servers.guard.untrusted import evaluate_post, note

_RANK = {"allow": 0, "ask": 1, "deny": 2}
_FILE_WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_MCP_RE = re.compile(r"^mcp__.*morai-(git|file|slack|telegram)__(\w+)$")


def _file_tool_findings(
    tool: str, inp: Mapping[str, Any], ctx: Context, policy: Policy
) -> list[Finding]:
    raw = inp.get("file_path") or inp.get("notebook_path")
    if not isinstance(raw, str) or not raw:
        return []
    return _path_findings(resolve(raw, ctx), write=tool != "Read", ctx=ctx, policy=policy)


def _path_findings(path: Path, *, write: bool, ctx: Context, policy: Policy) -> list[Finding]:
    if not write:
        reason = read_violation(path, policy, ctx)
        return [("G5", reason)] if reason else []
    reason = write_violation(path, policy, ctx)
    if reason:
        return [("G5", reason)]
    harness = harness_config_violation(path)
    return [("G8", harness)] if harness else []


def _search_tool_findings(inp: Mapping[str, Any], ctx: Context, policy: Policy) -> list[Finding]:
    """Grep/Glob would print secrets-file contents or names: apply the G5 read rule."""
    found: list[Finding] = []
    raw = inp.get("path")
    if isinstance(raw, str) and raw:
        found += _path_findings(resolve(raw, ctx), write=False, ctx=ctx, policy=policy)
    glob = inp.get("glob")  # Grep --glob filter: `.env`, `*.pem`, `.env*`
    if isinstance(glob, str) and glob:
        for candidate in (glob, glob.replace("*", ".x")):  # `.env*` must hit `.env.*`
            found += _path_findings(resolve(candidate, ctx), write=False, ctx=ctx, policy=policy)
    return found


def _mcp_findings(
    server: str, op: str, inp: Mapping[str, Any], ctx: Context, policy: Policy
) -> list[Finding]:
    return mcp_egress(server, op, inp, policy) + _mcp_action_findings(server, op, inp, ctx, policy)


def _mcp_action_findings(
    server: str, op: str, inp: Mapping[str, Any], ctx: Context, policy: Policy
) -> list[Finding]:
    if server in ("slack", "telegram"):
        return []
    if server == "git":
        if op == "push":
            branch = str(inp.get("branch") or "")
            cmd = f"git push origin {branch}" if branch else "git push"
            # morai-git runs in WORKSPACE_ROOT and always uses --force-with-lease,
            # so only the target branch matters.
            in_workspace = replace(ctx, cwd=ctx.project_dir)
            return [f for f in check_bash(cmd, in_workspace, policy) if f[0] == "G1"]
        if op == "create_branch":
            return [("G3", "create branch (R-015: confirm name + base branch)")]
        return []
    # morai-file paths are workspace-relative
    wctx = replace(ctx, cwd=ctx.project_dir)
    if op == "move_file":
        found: list[Finding] = []
        for key, write in (("source", True), ("destination", True)):
            moved = inp.get(key)
            if isinstance(moved, str) and moved:
                found += _path_findings(resolve(moved, wctx), write=write, ctx=ctx, policy=policy)
        return found
    raw = inp.get("path")
    if not isinstance(raw, str) or not raw:
        return []
    path = resolve(raw, wctx)
    if op == "delete_file":
        found = _path_findings(path, write=True, ctx=ctx, policy=policy)
        return found or [("G4", f"delete file '{raw}'")]
    if op in ("write_file", "write_source_file", "append_file"):
        return _path_findings(path, write=True, ctx=ctx, policy=policy)
    if op == "read_file":
        return _path_findings(path, write=False, ctx=ctx, policy=policy)
    return []


def collect_findings(payload: Mapping[str, Any], ctx: Context, policy: Policy) -> list[Finding]:
    tool = str(payload.get("tool_name") or "")
    inp = payload.get("tool_input") or {}
    if not isinstance(inp, Mapping):
        return []
    if tool == "Bash":
        return check_bash(str(inp.get("command") or ""), ctx, policy)
    if tool in ("Grep", "Glob"):
        return _search_tool_findings(inp, ctx, policy)
    if tool == "Read" or tool in _FILE_WRITE_TOOLS:
        return _file_tool_findings(tool, inp, ctx, policy)
    m = _MCP_RE.match(tool)
    if m:
        return _mcp_findings(m.group(1), m.group(2), inp, ctx, policy)
    return []


def _is_push(payload: Mapping[str, Any]) -> bool:
    tool = str(payload.get("tool_name") or "")
    if tool.endswith("__push"):
        return True
    inp = payload.get("tool_input")
    command = str(inp.get("command") or "") if isinstance(inp, Mapping) else ""
    return tool == "Bash" and re.search(r"\bgit\b.*\bpush\b", command) is not None


def decide(findings: list[Finding], policy: Policy) -> tuple[str, list[Finding]]:
    """Map findings to the strictest configured level; rules set to 'off' are dropped."""
    active = [
        (rule, reason) for rule, reason in findings if policy.levels.get(rule, "off") != "off"
    ]
    decision = "allow"
    for rule, _ in active:
        level = policy.levels[rule]
        if _RANK[level] > _RANK[decision]:
            decision = level
    return decision, active


def build_context(payload: Mapping[str, Any], env: Mapping[str, str]) -> Context:
    cwd = Path(str(payload.get("cwd") or os.getcwd()))
    project = Path(env.get("CLAUDE_PROJECT_DIR") or cwd)
    root = env.get("CLAUDE_PLUGIN_ROOT")
    return Context(
        project_dir=Path(os.path.normpath(project)),
        cwd=Path(os.path.normpath(cwd)),
        plugin_root=Path(os.path.normpath(root)) if root else None,
    )


def _log(
    ctx: Context,
    payload: Mapping[str, Any],
    decision: str,
    findings: list[Finding],
    detail: str | None = None,
) -> None:
    morai_dir = ctx.project_dir / ".morai"
    if not morai_dir.is_dir():
        return
    inp = payload.get("tool_input") or {}
    if detail is None:
        detail = str(inp.get("command") or inp.get("file_path") or inp.get("path") or "")
    entry = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "decision": decision,
        "tool": payload.get("tool_name"),
        "rules": sorted({r for r, _ in findings}),
        "detail": redact(str(detail))[:200],
        "session_id": payload.get("session_id"),
    }
    try:
        with (morai_dir / "guardrails.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def format_reason(decision: str, findings: list[Finding]) -> str:
    lines = [f"[morai-guard {rule}] {reason}" for rule, reason in findings]
    if decision == "deny":
        lines.append(
            f"Blocked by Morai guardrails. A human can relax a rule in {POLICY_FILE} "
            "(rules.<ID>: ask|off) or launch with MORAI_GUARD=off. Do not try to work around it."
        )
    return "\n".join(lines)


def evaluate(
    payload: Mapping[str, Any], env: Mapping[str, str]
) -> tuple[str, list[Finding], Context]:
    ctx = build_context(payload, env)
    policy = load_policy(ctx.project_dir)
    for warning in policy.warnings:
        print(f"morai-guard: {warning}", file=sys.stderr)
    decision, active = decide(collect_findings(payload, ctx, policy), policy)
    if policy.degraded and decision == "allow" and _is_push(payload):
        reason = f"{POLICY_FILE} could not be loaded — protected branches may be incomplete"
        decision, active = "ask", [("G1", reason)]
    return decision, active, ctx


def _emit(decision: str, reason: str) -> None:
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
    }
    print(json.dumps(out, ensure_ascii=False))


def post_tool_output(payload: Mapping[str, Any], env: Mapping[str, str]) -> dict | None:
    """PostToolUse (G11): hook output for an external-content result, or None."""
    result = evaluate_post(payload)
    if result is None:
        return None
    source, labels = result
    ctx = build_context(payload, env)
    level = load_policy(ctx.project_dir).levels.get("G11", "off")
    if level == "off":
        return None
    text = note(source, labels)
    out: dict[str, Any] = {
        "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}
    }
    if labels:
        _log(ctx, payload, "warn", [("G11", ", ".join(labels))], detail=f"{source}: {labels}")
        if level == "deny":
            out["decision"] = "block"
            out["reason"] = text
    return out


def main() -> int:
    if os.environ.get("MORAI_GUARD", "").lower() == "off":
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        return 0
    if payload.get("hook_event_name") == "PostToolUse":
        try:
            out = post_tool_output(payload, os.environ)
        except Exception as exc:  # never break a tool result
            print(f"morai-guard: G11 error, skipping: {exc}", file=sys.stderr)
            return 0
        if out:
            print(json.dumps(out, ensure_ascii=False))
        return 0
    try:
        decision, findings, ctx = evaluate(payload, os.environ)
    except Exception as exc:  # fail-open, except for pushes (G1 must fail closed)
        command = str((payload.get("tool_input") or {}).get("command") or "")
        if "push" in command or str(payload.get("tool_name", "")).endswith("__push"):
            _emit("deny", f"[morai-guard G1] guard error ({exc}); cannot verify push target")
        else:
            print(f"morai-guard: internal error, allowing: {exc}", file=sys.stderr)
        return 0
    if decision != "allow":
        _log(ctx, payload, decision, findings)
        _emit(decision, format_reason(decision, findings))
    return 0


if __name__ == "__main__":
    sys.exit(main())
