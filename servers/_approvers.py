"""Approver allowlist for chat-based HITL approvals (SK-212).

Without an allowlist, anyone who can react / click in the channel can open a gate.
Configure SLACK_APPROVERS / TELEGRAM_APPROVERS as comma- or space-separated user IDs
(Slack: U012ABC..., Telegram: numeric user id).
Unset keeps the legacy behaviour (any member) and prints a warning.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable

from servers._env import resolve


def load_approvers(env_key: str) -> frozenset[str]:
    raw = resolve(env_key, "")
    return frozenset(x for x in re.split(r"[,\s]+", raw) if x)


def warn_if_open(env_key: str, approvers: frozenset[str]) -> None:
    if not approvers:
        print(
            f"morai: {env_key} not set — any channel member can approve this gate",
            file=sys.stderr,
        )


def is_approver(user_id: object, approvers: frozenset[str]) -> bool:
    """True when the user may approve. Empty allowlist = legacy open mode."""
    return not approvers or str(user_id) in approvers


def any_approver(user_ids: Iterable[object], approvers: frozenset[str]) -> bool:
    return any(is_approver(u, approvers) for u in user_ids)
