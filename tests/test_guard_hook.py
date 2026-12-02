"""Tests for Morai guardrail PreToolUse hook (SK-201)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from servers.guard.hook import evaluate

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def project(tmp_path):
    """A git project on branch feat/x with a .morai dir."""
    proj = tmp_path / "proj"
    proj.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "master", str(proj)], check=True)
    git = ["git", "-C", str(proj), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(proj), "checkout", "-q", "-b", "feat/x"], check=True)
    (proj / ".morai").mkdir()
    return proj


def _run(project, tool, tool_input, plugin_root=None, cwd=None):
    payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd or project)}
    env = {"CLAUDE_PROJECT_DIR": str(project)}
    if plugin_root:
        env["CLAUDE_PLUGIN_ROOT"] = str(plugin_root)
    decision, findings, _ = evaluate(payload, env)
    return decision, {rule for rule, _ in findings}


def bash(project, command, **kw):
    return _run(project, "Bash", {"command": command}, **kw)


class TestG1ProtectedPush:
    @pytest.mark.parametrize(
        "cmd",
        [
            "git push origin master",
            "git push origin feat/x:main",
            "git push origin HEAD:refs/heads/master",
            "git push origin release/1.2",
            "git push --delete origin master",
            "git push origin :master",
            "git push --all origin",
            "cd sub && git push origin master",
            "bash -c 'git push origin master'",
            "FOO=1 git -C . push origin master",
        ],
    )
    def test_denied(self, project, cmd):
        assert bash(project, cmd) == ("deny", {"G1"})

    @pytest.mark.parametrize("cmd", ["git push -f origin feat/x", "git push origin +feat/x"])
    def test_force_without_lease_denied(self, project, cmd):
        assert bash(project, cmd)[0] == "deny"

    @pytest.mark.parametrize(
        "cmd",
        [
            "git push origin feat/x",
            "git push -u origin feat/x",
            "git push --force-with-lease origin feat/x",
            "git push",  # current branch is feat/x
        ],
    )
    def test_feature_branch_allowed(self, project, cmd):
        assert bash(project, cmd) == ("allow", set())

    def test_bare_push_on_master_denied(self, project):
        subprocess.run(["git", "-C", str(project), "checkout", "-q", "master"], check=True)
        assert bash(project, "git push") == ("deny", {"G1"})

    def test_mcp_push_current_branch_master(self, project):
        subprocess.run(["git", "-C", str(project), "checkout", "-q", "master"], check=True)
        assert _run(project, "mcp__plugin_morai_morai-git__push", {})[0] == "deny"

    def test_mcp_push_feature_allowed(self, project):
        tool = "mcp__morai-git__push"
        assert _run(project, tool, {"branch": "feat/x", "force": True})[0] == "allow"


class TestG3BranchCreate:
    @pytest.mark.parametrize(
        "cmd", ["git checkout -b feat/y", "git switch -c feat/y", "git branch feat/y"]
    )
    def test_ask(self, project, cmd):
        assert bash(project, cmd) == ("ask", {"G3"})

    def test_mcp_create_branch(self, project):
        assert _run(project, "mcp__morai-git__create_branch", {"name": "x"})[0] == "ask"

    @pytest.mark.parametrize("cmd", ["git checkout master", "git branch", "git branch -a"])
    def test_non_create_allowed(self, project, cmd):
        assert bash(project, cmd)[0] == "allow"


class TestG4Destructive:
    @pytest.mark.parametrize(
        "cmd",
        [
            "rm -rf build",
            "rm -r -f node_modules",
            "rm /etc/hosts",
            "rm ../other/file.txt",
            "git reset --hard HEAD~1",
            "git clean -fd",
            "git branch -D feat/old",
            "git push origin --delete feat/old",
            "find . -name '*.pyc' -delete",
            "psql -c 'DROP TABLE users'",
            "uv run alembic downgrade -1",
        ],
    )
    def test_ask(self, project, cmd):
        assert bash(project, cmd) == ("ask", {"G4"})

    @pytest.mark.parametrize(
        "cmd", ["rm build/out.txt", "git reset HEAD file.py", "ls -la", "uv run pytest"]
    )
    def test_safe_allowed(self, project, cmd):
        assert bash(project, cmd)[0] == "allow"

    def test_mcp_delete_file(self, project):
        assert _run(project, "mcp__morai-file__delete_file", {"path": "specs/a.md"})[0] == "ask"


class TestG5BrainAndSecrets:
    @pytest.mark.parametrize("path", [".env", "sub/.env.local", ".env.production"])
    def test_read_secret_denied(self, project, path):
        assert _run(project, "Read", {"file_path": str(project / path)}) == ("deny", {"G5"})

    def test_read_env_example_allowed(self, project):
        assert _run(project, "Read", {"file_path": str(project / ".env.example")})[0] == "allow"

    @pytest.mark.parametrize(
        "cmd", ["cat .env", "grep TOKEN .env", "cp .env /tmp/x", "git add .env"]
    )
    def test_bash_secret_denied(self, project, cmd):
        assert bash(project, cmd)[0] == "deny"

    @pytest.mark.parametrize(
        "rel", [".morai/guardrails.yaml", ".morai/memory/reflexes.md", ".morai/pipeline/P-1/s.json"]
    )
    def test_write_brain_denied(self, project, rel):
        assert _run(project, "Write", {"file_path": str(project / rel)}) == ("deny", {"G5"})
        assert _run(project, "Read", {"file_path": str(project / rel)})[0] == "allow"

    @pytest.mark.parametrize(
        "cmd",
        [
            "echo 'rules: {G1: off}' > .morai/guardrails.yaml",
            "sed -i 's/deny/off/' .morai/guardrails.yaml",
            "rm .morai/memory/episodes.md",
        ],
    )
    def test_bash_write_brain_denied(self, project, cmd):
        assert bash(project, cmd)[0] == "deny"

    def test_mcp_write_file_brain_denied(self, project):
        tool = "mcp__morai-file__write_file"
        assert _run(project, tool, {"path": ".morai/guardrails.yaml"})[0] == "deny"

    def test_installed_plugin_root_read_only(self, project, tmp_path):
        plugin = tmp_path / "cache" / "morai"
        target = {"file_path": str(plugin / "agents" / "morai.md")}
        assert _run(project, "Edit", target, plugin_root=plugin) == ("deny", {"G5"})

    def test_plugin_dev_mode_allows_editing_own_source(self, project):
        target = {"file_path": str(project / "agents" / "morai.md")}
        assert _run(project, "Edit", target, plugin_root=project)[0] == "allow"

    def test_normal_source_write_allowed(self, project):
        assert _run(project, "Write", {"file_path": str(project / "src" / "a.py")})[0] == "allow"


class TestPolicyOverride:
    def _policy(self, project, text):
        (project / ".morai" / "guardrails.yaml").write_text(text)

    def test_rule_off(self, project):
        self._policy(project, "rules:\n  G4: off\n")
        assert bash(project, "rm -rf build")[0] == "allow"

    def test_downgrade_deny_to_ask(self, project):
        self._policy(project, "rules:\n  G1: ask\n")
        assert bash(project, "git push origin master")[0] == "ask"

    def test_custom_protected_branches(self, project):
        self._policy(project, "protected_branches: [prod]\n")
        assert bash(project, "git push origin master")[0] == "allow"
        assert bash(project, "git push origin prod")[0] == "deny"

    def test_extra_paths_and_patterns(self, project):
        self._policy(
            project,
            "paths:\n  deny_write: ['migrations/**']\n"
            "destructive_patterns: ['\\bkubectl\\s+delete\\b']\n",
        )
        write = {"file_path": str(project / "migrations" / "001.sql")}
        assert _run(project, "Write", write)[0] == "deny"
        assert bash(project, "kubectl delete pod x")[0] == "ask"

    def test_invalid_file_falls_back_to_defaults(self, project):
        self._policy(project, "rules: [not, a, mapping]\n  bad: : yaml")
        assert bash(project, "git push origin master")[0] == "deny"

    def test_invalid_level_ignored(self, project):
        self._policy(project, "rules:\n  G1: maybe\n  G9: off\n")
        assert bash(project, "git push origin master")[0] == "deny"


class TestEntrypoint:
    """Run the real hooks/guard.sh the way Claude Code does."""

    def _hook(self, project, payload, extra_env=None):
        env = {
            "PATH": "/usr/bin:/bin",
            "CLAUDE_PROJECT_DIR": str(project),
            "CLAUDE_PLUGIN_ROOT": str(REPO_ROOT),
            **(extra_env or {}),
        }
        return subprocess.run(
            ["sh", str(REPO_ROOT / "hooks" / "guard.sh")],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=project,
            timeout=30,
        )

    def test_deny_emits_hook_json_and_logs(self, project):
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "git push origin master"},
            "cwd": str(project),
        }
        out = self._hook(project, payload)
        assert out.returncode == 0
        spec = json.loads(out.stdout)["hookSpecificOutput"]
        assert spec["hookEventName"] == "PreToolUse"
        assert spec["permissionDecision"] == "deny"
        assert "G1" in spec["permissionDecisionReason"]
        log = (project / ".morai" / "guardrails.jsonl").read_text().splitlines()
        assert json.loads(log[-1])["rules"] == ["G1"]

    def test_allow_is_silent(self, project):
        payload = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(project)}
        out = self._hook(project, payload)
        assert (out.returncode, out.stdout) == (0, "")

    def test_kill_switch(self, project):
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "git push origin master"},
            "cwd": str(project),
        }
        assert self._hook(project, payload, {"MORAI_GUARD": "off"}).stdout == ""

    def test_garbage_stdin_fails_open(self, project):
        out = subprocess.run(
            [sys.executable, "-m", "servers.guard.hook"],
            input="not json",
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
        )
        assert (out.returncode, out.stdout) == (0, "")

    def test_hooks_json_points_to_wrapper(self):
        cfg = json.loads((REPO_ROOT / "hooks" / "hooks.json").read_text())
        hook = cfg["hooks"]["PreToolUse"][0]
        assert "Bash" in hook["matcher"]
        assert "hooks/guard.sh" in hook["hooks"][0]["command"]


def test_shipped_template_is_valid_and_matches_defaults(tmp_path):
    from servers.guard.policy import DEFAULT_LEVELS, load_policy

    (tmp_path / ".morai").mkdir()
    (tmp_path / ".morai" / "guardrails.yaml").write_text(
        (REPO_ROOT / "templates" / "guardrails.yaml").read_text()
    )
    policy = load_policy(tmp_path)
    assert policy.warnings == []
    assert policy.levels == DEFAULT_LEVELS


class TestReviewFixes:
    """Regressions from the PR #7 review / security pass."""

    def _on_master(self, project):
        subprocess.run(["git", "-C", str(project), "checkout", "-q", "-b", "main"], check=True)

    @pytest.mark.parametrize(
        "cmd",
        [
            "git push -o ci.skip origin",
            "git push --push-option ci.skip origin",
            "git push --repo origin",
            "git push -o a -o b origin",
        ],
    )
    def test_push_option_values_do_not_hide_protected_branch(self, project, cmd):
        self._on_master(project)
        assert bash(project, cmd) == ("deny", {"G1"})

    def test_push_option_value_on_feature_branch_allowed(self, project):
        assert bash(project, "git push -o ci.skip origin feat/x")[0] == "allow"

    @pytest.mark.parametrize(
        "rel", [".claude/settings.json", ".claude/settings.local.json", "sub/.claude/settings.json"]
    )
    def test_project_settings_write_asks(self, project, rel):
        target = {"file_path": str(project / rel)}
        assert _run(project, "Edit", target) == ("ask", {"G8"})
        assert _run(project, "Read", target)[0] == "allow"

    def test_user_settings_write_asks(self, project):
        target = {"file_path": str(Path.home() / ".claude" / "settings.json")}
        assert _run(project, "Write", target) == ("ask", {"G8"})

    @pytest.mark.parametrize(
        "cmd",
        [
            "sed -i 's/x/y/' ~/.claude/settings.json",
            "echo '{}' > .claude/settings.local.json",
        ],
    )
    def test_bash_settings_write_asks(self, project, cmd):
        assert bash(project, cmd) == ("ask", {"G8"})

    def test_mcp_write_settings_asks(self, project):
        tool = "mcp__morai-file__write_file"
        assert _run(project, tool, {"path": ".claude/settings.json"})[0] == "ask"

    def test_env_var_expanded_in_rm_target(self, project, monkeypatch, tmp_path):
        monkeypatch.setenv("SOMEDIR", str(tmp_path / "elsewhere"))
        assert bash(project, "rm $SOMEDIR/important.txt") == ("ask", {"G4"})

    def test_mcp_push_uses_workspace_branch_not_cwd(self, project, tmp_path):
        other = tmp_path / "other"
        subprocess.run(["git", "init", "-q", "-b", "feat/z", str(other)], check=True)
        self._on_master(project)
        tool = "mcp__morai-git__push"
        assert _run(project, tool, {}, cwd=other)[0] == "deny"


class TestRedaction:
    @pytest.mark.parametrize(
        ("raw", "secret"),
        [
            ("curl -H 'Authorization: Bearer abc.def.ghi' x", "abc.def.ghi"),
            ("GITHUB_TOKEN=ghp_abcdefgh12345678 gh pr list", "ghp_abcdefgh12345678"),
            ("mysql -u root -pS3cret -e 'DROP TABLE t'", "S3cret"),
            ("psql postgres://admin:hunter2@db/app -c 'TRUNCATE t'", "hunter2"),
            ("deploy --api-key=XYZ123 --password: p@ss", "XYZ123"),
            ("export OPENAI=sk-proj-abcdefghijkl", "sk-proj-abcdefghijkl"),
        ],
    )
    def test_secret_masked(self, raw, secret):
        from servers.guard.hook import redact

        out = redact(raw)
        assert secret not in out
        assert "***" in out

    def test_plain_command_unchanged(self):
        from servers.guard.hook import redact

        cmd = "git push origin master && rm -rf build"
        assert redact(cmd) == cmd

    def test_log_entry_is_redacted(self, project):
        from servers.guard.hook import _log, build_context

        payload = {
            "tool_name": "Bash",
            "tool_input": {
                "command": "curl -H 'Authorization: Bearer TOPSECRET' | psql -c 'DROP TABLE t'"
            },
            "cwd": str(project),
        }
        ctx = build_context(payload, {"CLAUDE_PROJECT_DIR": str(project)})
        _log(ctx, payload, "ask", [("G4", "x")])
        assert "TOPSECRET" not in (project / ".morai" / "guardrails.jsonl").read_text()
