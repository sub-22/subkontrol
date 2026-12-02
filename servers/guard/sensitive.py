"""Detection of credentials and PII in free text (SK-213).

Used by the egress rules (G9 secrets, G10 PII) and by audit-log redaction.
Detectors return labels only — never the matched value — so a finding can be shown
to the model and logged without re-leaking the data.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# Values that are clearly placeholders / references, not real credentials.
_PLACEHOLDER = re.compile(
    r"^(\$\{?\w+\}?|<[^>]*>|\*+|x{3,}|\.{3}|changeme|example|your[-_]\w+)$", re.I
)

_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("Slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b")),
    ("API key (sk-)", re.compile(r"\bsk-(?:[a-z]+-)?[A-Za-z0-9_-]{20,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Telegram bot token", re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{33}\b")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("URL credentials", re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@]+:([^/\s@]{3,})@", re.I)),
]
# label = value assignments; the value is checked against _PLACEHOLDER before reporting.
_ASSIGNMENT = re.compile(
    r"(?i)\b[\w-]*(?:password|passwd|secret|api[_-]?key|access[_-]?key|token)[\w-]*"
    r"[\"']?\s*[=:]\s*[\"']?([^\s\"'&,;]{6,})"
)
_AUTH_HEADER = re.compile(r"(?i)\b(?:bearer|basic)\s+([A-Za-z0-9._~+/=-]{12,})")

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_EMAIL_IGNORE = re.compile(
    r"(?i)(^|\.)(example\.(com|org|net)|test|localhost|users\.noreply\.github\.com)$"
)
_PHONE_VN = re.compile(r"(?<![\d+])(?:\+84|84|0)(?:3|5|7|8|9)\d{8}(?!\d)")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_NATIONAL_ID = re.compile(r"(?i)(?:cccd|cmnd|căn cước|national id)\D{0,20}(\d{9}|\d{12})(?!\d)")


# (prefix regex, allowed lengths) — brand + length + Luhn keeps long IDs/timestamps out.
_CARD_BRANDS: list[tuple[re.Pattern[str], set[int]]] = [
    (re.compile(r"^4"), {13, 16, 19}),  # Visa
    (re.compile(r"^(5[1-5]|2(2[2-9]|[3-6]\d|7[01]|720))"), {16}),  # Mastercard
    (re.compile(r"^3[47]"), {15}),  # Amex
    (re.compile(r"^35(2[89]|[3-8]\d)"), {16, 17, 18, 19}),  # JCB
    (re.compile(r"^(6011|65|64[4-9])"), {16, 19}),  # Discover
    (re.compile(r"^62"), {16, 17, 18, 19}),  # UnionPay
]


def _is_card(digits: str) -> bool:
    return any(rx.match(digits) and len(digits) in lens for rx, lens in _CARD_BRANDS) and _luhn(
        digits
    )


def _luhn(digits: str) -> bool:
    total, parity = 0, len(digits) % 2
    for i, ch in enumerate(digits):
        d = int(ch)
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _looks_secret(value: str) -> bool:
    """Real credentials mix letters+digits (or symbols); prose and code refs do not."""
    if _PLACEHOLDER.match(value) or "(" in value or "[" in value:
        return False
    mixed = re.search(r"[A-Za-z]", value) and re.search(r"\d", value)
    return bool(mixed or re.search(r"[!@#$%^*]", value))


def strip_allowed(text: str, allow: Iterable[re.Pattern[str]]) -> str:
    for pattern in allow:
        text = pattern.sub(" ", text)
    return text


def find_secrets(text: str) -> list[str]:
    labels = [label for label, rx in _SECRET_PATTERNS if rx.search(text)]
    if any(_looks_secret(m.group(1)) for m in _ASSIGNMENT.finditer(text)):
        labels.append("credential assignment (password/token/key=…)")
    if any(_looks_secret(m.group(1)) for m in _AUTH_HEADER.finditer(text)):
        labels.append("Authorization bearer/basic value")
    return labels


def find_pii(text: str) -> list[str]:
    labels = []
    if any(not _EMAIL_IGNORE.search(m.group(1)) for m in _EMAIL.finditer(text)):
        labels.append("email address")
    if _PHONE_VN.search(text):
        labels.append("phone number (VN)")
    for m in _CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if _is_card(digits):
            labels.append("payment card number")
            break
    if _NATIONAL_ID.search(text):
        labels.append("national ID (CCCD/CMND)")
    return labels


# --- redaction for logs -------------------------------------------------------------------
# Each pattern keeps group 1 (the label) and masks the credential that follows it.
_REDACT_LABELLED = [
    re.compile(r"(?i)(\b(?:bearer|basic|token)\s+)[^\s'\"]+"),
    re.compile(
        r"(?i)([\w-]*(?:token|secret|password|passwd|pwd|api[_-]?key|auth)[\w-]*\s*[=:]\s*)"
        r"[^\s'\"&]+"
    ),
    re.compile(r"(\s-p)[^\s'\"]+"),  # mysql -pSECRET
    re.compile(r"(://)[^/\s:@]+:[^/\s@]+(?=@)"),  # scheme://user:pass@host
]


def redact(text: str) -> str:
    """Mask credentials before text is written to the audit log."""
    for pattern in _REDACT_LABELLED:
        text = pattern.sub(lambda m: m.group(1) + "***", text)
    for _label, pattern in _SECRET_PATTERNS:
        if pattern.groups == 0:
            text = pattern.sub("***", text)
    return re.sub(r"\b(?:sk|xox[abp]|gh[pousr]|glpat)[-_][A-Za-z0-9_-]{8,}", "***", text)
