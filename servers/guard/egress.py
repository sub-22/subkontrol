"""Egress rules (SK-213): scan what leaves the machine for secrets (G9) and PII (G10).

Covered channels:
  MCP   — morai-slack / morai-telegram send_message + request_approval,
          morai-git create_pr / update_pr / post_pr_comment / add_pr_comment / commit
  Bash  — gh (pr/issue/api/gist/release …), git commit -m/-F, curl/wget request bodies
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from servers.guard.paths import Context, resolve
from servers.guard.policy import Policy
from servers.guard.sensitive import find_pii, find_secrets, strip_allowed

Finding = tuple[str, str]

_MAX_FILE_BYTES = 1_000_000

MCP_EGRESS_FIELDS: dict[tuple[str, str], tuple[str, ...]] = {
    ("slack", "send_message"): ("text",),
    ("slack", "request_approval"): ("message", "context"),
    ("telegram", "send_message"): ("text",),
    ("telegram", "request_approval"): ("message", "context"),
    ("git", "create_pr"): ("title", "body"),
    ("git", "update_pr"): ("title", "body"),
    ("git", "post_pr_comment"): ("body",),
    ("git", "add_pr_comment"): ("body",),
    ("git", "commit"): ("message",),
}

_CURL_DATA = {
    "-d",
    "--data",
    "--data-raw",
    "--data-binary",
    "--data-urlencode",
    "--json",
    "-F",
    "--form",
    "-T",
    "--upload-file",
}
_WGET_DATA = {"--post-data", "--body-data", "--post-file", "--body-file"}
_FILE_FLAGS = {"--post-file", "--body-file", "-T", "--upload-file"}


def scan_text(text: str, where: str, policy: Policy) -> list[Finding]:
    text = strip_allowed(text, policy.egress_allow)
    findings: list[Finding] = []
    secrets = find_secrets(text)
    if secrets:
        findings.append(("G9", f"{where} contains {', '.join(secrets)} — remove it before sending"))
    pii = find_pii(text)
    if pii:
        findings.append(
            ("G10", f"{where} contains {', '.join(pii)} — confirm it may leave the org")
        )
    return findings


def mcp_egress(server: str, op: str, inp: Mapping[str, Any], policy: Policy) -> list[Finding]:
    fields = MCP_EGRESS_FIELDS.get((server, op))
    if not fields:
        return []
    text = "\n".join(str(inp.get(f) or "") for f in fields)
    return scan_text(text, f"morai-{server} {op}", policy)


def _read_small(raw: str, ctx: Context) -> str:
    path = resolve(raw.removeprefix("@"), ctx)
    try:
        if path.is_file() and path.stat().st_size <= _MAX_FILE_BYTES:
            return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return ""


def _flag_values(argv: list[str], flags: set[str]) -> Iterator[tuple[str, str]]:
    """Yield (flag, value) for `--f v`, `--f=v`, `-f v`, `-fv` and clustered `-abf v` forms."""
    for i, arg in enumerate(argv):
        if arg.startswith("--"):
            name, eq, val = arg.partition("=")
            if eq and name in flags:
                yield name, val
            elif arg in flags and i + 1 < len(argv):
                yield arg, argv[i + 1]
        elif arg.startswith("-") and len(arg) > 1:
            cluster = arg[1:]
            for j, ch in enumerate(cluster):
                if f"-{ch}" in flags:
                    rest = cluster[j + 1 :]
                    if rest:
                        yield f"-{ch}", rest
                    elif i + 1 < len(argv):
                        yield f"-{ch}", argv[i + 1]
                    break


def _payload(flag: str, value: str, ctx: Context) -> str:
    if flag in ("-F", "--form") and "=@" in value:  # curl -F file=@path;type=...
        return value + "\n" + _read_small(value.split("=@", 1)[1].split(";")[0], ctx)
    if value.startswith("@") or flag in _FILE_FLAGS:
        return value + "\n" + _read_small(value, ctx)
    return value


def bash_egress(argv: list[str], ctx: Context, policy: Policy) -> list[Finding]:
    name = Path(argv[0]).name
    if name == "gh":
        parts = list(argv[1:])
        parts += [_read_small(v, ctx) for _, v in _flag_values(argv, {"--body-file", "-F"})]
        return scan_text("\n".join(parts), "gh " + " ".join(argv[1:3]), policy)
    if name == "git" and "commit" in argv:
        msgs = [v for _, v in _flag_values(argv, {"-m", "--message"})]
        msgs += [_read_small(v, ctx) for _, v in _flag_values(argv, {"-F", "--file"})]
        return scan_text("\n".join(msgs), "git commit message", policy) if msgs else []
    if name in ("curl", "wget"):
        flags = _CURL_DATA if name == "curl" else _WGET_DATA
        body = "\n".join(_payload(f, v, ctx) for f, v in _flag_values(argv, flags))
        return scan_text(body, f"{name} request body", policy) if body else []
    return []
