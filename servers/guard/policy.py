"""Guardrail policy: built-in defaults merged with an optional project override.

Override file: <project>/.morai/guardrails.yaml (see templates/guardrails.yaml).
The override file itself is write-protected by G5 so the agent cannot relax its own policy.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

POLICY_FILE = ".morai/guardrails.yaml"
LEVELS = ("deny", "ask", "off")

# G1 protected-branch push · G3 branch create (R-015)
# G4 destructive ops (R-011) · G5 brain/secrets files · G8 Claude Code settings write
# G9 secrets leaving the machine · G10 PII leaving the machine (SK-213)
# G11 untrusted external content / prompt injection, PostToolUse (SK-214):
#     ask = note + warning in context, deny = also `decision: block` on detection
DEFAULT_LEVELS: dict[str, str] = {
    "G1": "deny",
    "G3": "ask",
    "G4": "ask",
    "G5": "deny",
    "G8": "ask",
    "G9": "deny",
    "G10": "ask",
    "G11": "ask",
}
DEFAULT_PROTECTED_BRANCHES = ["master", "main", "develop", "release/*"]
DEFAULT_DENY_WRITE = [POLICY_FILE, ".morai/memory/**", ".morai/pipeline/**"]
DEFAULT_DENY_READ = [
    ".env",
    ".env.*",
    "*.pem",
    "~/.aws/credentials",
    "~/.ssh/id_*",
    "~/.netrc",
    "~/.pgpass",
    "~/.kube/config",
    "~/.docker/config.json",
]
DEFAULT_ALLOW_PATHS = [".env.example", ".env.sample", ".env.template", "*.pub"]


@dataclass
class Policy:
    levels: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_LEVELS))
    protected_branches: list[str] = field(default_factory=lambda: list(DEFAULT_PROTECTED_BRANCHES))
    deny_write: list[str] = field(default_factory=lambda: list(DEFAULT_DENY_WRITE))
    deny_read: list[str] = field(default_factory=lambda: list(DEFAULT_DENY_READ))
    allow_paths: list[str] = field(default_factory=lambda: list(DEFAULT_ALLOW_PATHS))
    destructive_patterns: list[re.Pattern[str]] = field(default_factory=list)
    egress_allow: list[re.Pattern[str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    degraded: bool = False  # override file exists but could not be loaded

    def is_protected_branch(self, branch: str) -> bool:
        return any(fnmatch.fnmatchcase(branch, p) for p in self.protected_branches)


def _str_list(raw: Any, key: str, warnings: list[str]) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        return list(raw)
    warnings.append(f"{key}: expected list of strings, ignored")
    return None


def _apply_override(policy: Policy, data: dict[str, Any]) -> None:
    w = policy.warnings
    rules = data.get("rules") or {}
    if not isinstance(rules, dict):
        w.append("rules: expected mapping, ignored")
        rules = {}
    for rule_id, level in rules.items():
        if level is False:  # YAML 1.1 parses a bare `off` as boolean false
            level = "off"
        if rule_id not in DEFAULT_LEVELS:
            w.append(f"rules.{rule_id}: unknown rule, ignored")
        elif level not in LEVELS:
            w.append(f"rules.{rule_id}: level must be one of {LEVELS}, ignored")
        else:
            policy.levels[rule_id] = level

    branches = _str_list(data.get("protected_branches"), "protected_branches", w)
    if branches is not None:
        policy.protected_branches = branches

    paths = data.get("paths") or {}
    if isinstance(paths, dict):
        # Extra patterns are additive: a project can tighten, never drop the built-ins.
        for key, attr in (("deny_write", "deny_write"), ("deny_read", "deny_read")):
            extra = _str_list(paths.get(key), f"paths.{key}", w)
            if extra:
                getattr(policy, attr).extend(extra)
        allow = _str_list(paths.get("allow"), "paths.allow", w)
        if allow:
            policy.allow_paths.extend(allow)
    else:
        w.append("paths: expected mapping, ignored")

    for pattern in _str_list(data.get("destructive_patterns"), "destructive_patterns", w) or []:
        try:
            policy.destructive_patterns.append(re.compile(pattern, re.IGNORECASE))
        except re.error as exc:
            w.append(f"destructive_patterns: invalid regex {pattern!r} ({exc})")

    egress = data.get("egress") or {}
    if not isinstance(egress, dict):
        w.append("egress: expected mapping, ignored")
        egress = {}
    for pattern in _str_list(egress.get("allow"), "egress.allow", w) or []:
        try:
            policy.egress_allow.append(re.compile(pattern))
        except re.error as exc:
            w.append(f"egress.allow: invalid regex {pattern!r} ({exc})")


def load_policy(project_dir: Path) -> Policy:
    """Return defaults merged with <project>/.morai/guardrails.yaml when present.

    Any problem with the override file falls back to (safe) defaults plus a warning.
    """
    policy = Policy()
    path = project_dir / POLICY_FILE
    if not path.is_file():
        return policy
    try:
        import yaml  # PyYAML — available in the plugin venv
    except ImportError:
        policy.warnings.append(f"{POLICY_FILE} present but PyYAML missing — using defaults")
        policy.degraded = True
        return policy
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        policy.warnings.append(f"{POLICY_FILE} unreadable ({exc}) — using defaults")
        policy.degraded = True
        return policy
    if not isinstance(data, dict):
        policy.warnings.append(f"{POLICY_FILE}: top level must be a mapping — using defaults")
        return policy
    _apply_override(policy, data)
    return policy
