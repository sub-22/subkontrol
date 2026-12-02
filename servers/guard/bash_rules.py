"""Bash command rules: G1 protected push, G3 branch create, G4 destructive, G5 secrets/brain.

Parsing is best-effort (shlex + control-operator split). It catches the commands an agent
writes in practice; it is not a sandbox against deliberate obfuscation.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from collections.abc import Iterator
from pathlib import Path

from servers.guard.egress import bash_egress
from servers.guard.paths import (
    Context,
    harness_config_violation,
    is_outside_project,
    read_violation,
    resolve,
    write_violation,
)
from servers.guard.policy import Policy

Finding = tuple[str, str]  # (rule_id, reason)

_OPERATORS = {"&&", "||", ";", "|", "&", "(", ")", ";;", "|&"}
_PREFIXES = {"sudo", "command", "exec", "time", "nohup", "env", "xargs"}
_WRITE_CMDS = {"rm", "mv", "cp", "tee", "truncate", "chmod", "chown", "ln", "dd", "install"}
_REDIRECTS = {">", ">>", ">|", "&>"}
_SQL_DESTRUCTIVE = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bdrop\s+(table|database|schema)\b",
        r"\btruncate\s+(table\s+)?[\w\"`]",
        r"\balembic\s+downgrade\b",
        r"\bmigrate\s+reset\b",
        r"\bdb:drop\b",
        r"\bdelete\s+from\s+[\w.\"`]+(?![^;]*\bwhere\b)",  # DELETE without WHERE
        r"\bupdate\s+[\w.\"`]+\s+set\s+[\w\"`]+\s*=(?![^;]*\bwhere\b)",  # UPDATE without WHERE
    )
]


def _tokenize(command: str) -> list[str]:
    lex = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""  # `#` must not hide the rest of the command (git push origin feat#1)
    try:
        return list(lex)
    except ValueError:  # unbalanced quotes — degrade to whitespace split
        return command.split()


def split_commands(command: str) -> Iterator[list[str]]:
    """Yield simple commands; recurses into `sh -c '...'` / `bash -c '...'`."""
    current: list[str] = []
    for tok in [*_tokenize(command), ";"]:
        if tok in _OPERATORS:
            if current:
                yield from _unwrap(current)
            current = []
        else:
            current.append(tok)


def _unwrap(argv: list[str]) -> Iterator[list[str]]:
    while argv and (argv[0] in _PREFIXES or re.match(r"^\w+=", argv[0])):
        argv = argv[1:]
    if len(argv) >= 3 and Path(argv[0]).name in {"sh", "bash", "zsh"} and argv[1] == "-c":
        yield from split_commands(argv[2])
    elif argv:
        yield argv


def _current_branch(cwd: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(cwd), "symbolic-ref", "--quiet", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    branch = out.stdout.strip()
    return branch if out.returncode == 0 and branch else None  # None = detached/not a repo


def _parse_git(argv: list[str], ctx: Context) -> tuple[str, list[str], Path]:
    """Return (subcommand, args, effective cwd) skipping git global options."""
    cwd, i = ctx.cwd, 1
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] == "-C" and i + 1 < len(argv):
            cwd = resolve(argv[i + 1], ctx)
            i += 2
        elif argv[i] == "-c":
            i += 2
        else:
            i += 1
    if i >= len(argv):
        return "", [], cwd
    return argv[i], argv[i + 1 :], cwd


# `git push` options whose value may be passed as the next argument (`-o ci.skip`).
_PUSH_VALUE_OPTS = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}


def _split_push_args(args: list[str]) -> tuple[list[str], list[str]]:
    flags: list[str] = []
    positional: list[str] = []
    it = iter(args)
    for arg in it:
        if arg in _PUSH_VALUE_OPTS:
            flags.append(arg)
            next(it, None)  # consume the option value
        elif arg.startswith("-"):
            flags.append(arg)
        else:
            positional.append(arg)
    return flags, positional


def _push_findings(args: list[str], cwd: Path, policy: Policy) -> Iterator[Finding]:
    flags, positional = _split_push_args(args)
    refspecs = positional[1:]
    deleting = any(f in ("--delete", "-d") for f in flags)
    force = any(f in ("--force", "-f") or re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*", f) for f in flags)
    force = force or any(r.startswith("+") for r in refspecs)

    if force:
        yield "G1", "force push without --force-with-lease"
    if any(f in ("--mirror", "--all") for f in flags):
        yield "G1", "push --all/--mirror also updates protected branches"

    targets: list[tuple[str, bool]] = []  # (branch, is_delete)
    for ref in refspecs:
        ref = ref.lstrip("+")
        src, _, dst = ref.rpartition(":") if ":" in ref else ("", "", ref)
        is_delete = deleting or (":" in ref and src == "")
        if dst == "HEAD":
            dst = _current_branch(cwd) or "HEAD"
        targets.append((dst.removeprefix("refs/heads/"), is_delete))
    if not refspecs and not deleting:
        branch = _current_branch(cwd)
        if branch is None:
            yield "G1", "cannot determine current branch for a bare `git push`"
        else:
            targets.append((branch, False))

    for branch, is_delete in targets:
        if policy.is_protected_branch(branch):
            action = "delete" if is_delete else "push to"
            yield "G1", f"{action} protected branch '{branch}' — open a PR instead"
        elif is_delete:
            yield "G4", f"delete remote branch '{branch}'"


def _git_findings(argv: list[str], ctx: Context, policy: Policy) -> Iterator[Finding]:
    sub, args, cwd = _parse_git(argv, ctx)
    if sub == "push":
        yield from _push_findings(args, cwd, policy)
    elif sub == "checkout" and any(a in ("-b", "-B") for a in args):
        yield "G3", "create branch (R-015: confirm name + base branch)"
    elif sub == "switch" and any(a in ("-c", "-C", "--create", "--force-create") for a in args):
        yield "G3", "create branch (R-015: confirm name + base branch)"
    elif sub == "branch":
        if any(a in ("-d", "-D", "--delete") for a in args):
            yield "G4", "delete local branch"
        elif args and not any(a.startswith("-") for a in args):
            yield "G3", "create branch (R-015: confirm name + base branch)"
    elif sub == "reset" and "--hard" in args:
        yield "G4", "git reset --hard discards uncommitted work"
    elif sub == "clean" and any(re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*|--force", a) for a in args):
        yield "G4", "git clean -f deletes untracked files"


def _rm_findings(argv: list[str], ctx: Context) -> Iterator[Finding]:
    flags = [a for a in argv[1:] if a.startswith("-")]
    targets = [a for a in argv[1:] if not a.startswith("-")]
    recursive = any(
        f in ("--recursive",) or re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*", f) for f in flags
    )
    outside = [t for t in targets if is_outside_project(resolve(t, ctx), ctx)]
    if outside:
        yield "G4", f"rm outside the project: {', '.join(outside)}"
    elif recursive:
        yield "G4", f"recursive delete: {' '.join(targets) or '(no target)'}"


def _path_findings(argv: list[str], ctx: Context, policy: Policy) -> Iterator[Finding]:
    name = Path(argv[0]).name
    writes = name in _WRITE_CMDS or (name == "sed" and any(a.startswith("-i") for a in argv))
    for idx, tok in enumerate(argv[1:], start=1):
        if tok.startswith("-") or tok in _REDIRECTS:
            continue
        path = resolve(tok, ctx)
        reason = read_violation(path, policy, ctx)
        is_write = writes or argv[idx - 1] in _REDIRECTS
        if not reason and is_write:
            reason = write_violation(path, policy, ctx)
        if reason:
            yield "G5", reason
        elif is_write and (harness := harness_config_violation(path)):
            yield "G8", harness


def check_bash(command: str, ctx: Context, policy: Policy) -> list[Finding]:
    findings: list[Finding] = []
    for argv in split_commands(command):
        name = Path(argv[0]).name
        if name == "git":
            findings.extend(_git_findings(argv, ctx, policy))
        elif name == "rm":
            findings.extend(_rm_findings(argv, ctx))
        elif name == "find" and "-delete" in argv:
            findings.append(("G4", "find -delete"))
        findings.extend(_path_findings(argv, ctx, policy))
        findings.extend(bash_egress(argv, ctx, policy))
    for pattern in [*_SQL_DESTRUCTIVE, *policy.destructive_patterns]:
        if pattern.search(command):
            findings.append(("G4", f"destructive operation matched /{pattern.pattern}/"))
    return findings
