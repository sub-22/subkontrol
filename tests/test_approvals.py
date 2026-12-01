"""Approver allowlist for chat approvals (SK-212)."""

import pytest

import servers.morai.server as slack
import servers.telegram.server as telegram
from servers._approvers import is_approver, load_approvers


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch):
    """Approver lists come only from the test env, never from a real .env / config.json."""
    monkeypatch.setattr("servers._env._get_dotenv", lambda: {})
    monkeypatch.setattr("servers._env._get_config", lambda: {})


class TestAllowlist:
    def test_parse_comma_and_space(self, monkeypatch):
        monkeypatch.setenv("SLACK_APPROVERS", "U1, U2  U3,")
        assert load_approvers("SLACK_APPROVERS") == {"U1", "U2", "U3"}

    def test_unset_is_open(self, monkeypatch):
        monkeypatch.delenv("SLACK_APPROVERS", raising=False)
        assert load_approvers("SLACK_APPROVERS") == frozenset()
        assert is_approver("anyone", frozenset())

    def test_unexpanded_template_treated_as_unset(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_APPROVERS", "${user_config.TELEGRAM_APPROVERS}")
        assert load_approvers("TELEGRAM_APPROVERS") == frozenset()

    def test_numeric_ids_match_as_strings(self):
        assert is_approver(12345, frozenset({"12345"}))
        assert not is_approver(999, frozenset({"12345"}))


class FakeSlack:
    def __init__(self, polls):
        self.polls = list(polls)

    def chat_postMessage(self, channel, text):
        self.posted = text
        return {"ts": "1.0"}

    def reactions_get(self, channel, timestamp, full=False):
        assert full is True
        reactions = self.polls.pop(0) if self.polls else []
        return {"message": {"reactions": reactions}}


@pytest.fixture
def slack_env(monkeypatch):
    monkeypatch.setattr(slack, "SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setattr(slack.time, "sleep", lambda _s: None)

    def run(polls, approvers=""):
        monkeypatch.setenv("SLACK_APPROVERS", approvers)
        fake = FakeSlack(polls)
        monkeypatch.setattr(slack, "_client", lambda: fake)
        return slack.request_approval("C1", "deploy?", timeout_seconds=1)

    return run


class TestSlackApproval:
    def test_non_approver_reaction_ignored(self, slack_env):
        polls = [[{"name": "white_check_mark", "count": 1, "users": ["UOUTSIDER"]}]]
        assert slack_env(polls, approvers="UBOSS") == "timeout"

    def test_approver_reaction_counts(self, slack_env):
        polls = [
            [{"name": "white_check_mark", "count": 1, "users": ["UOUTSIDER"]}],
            [{"name": "white_check_mark", "count": 2, "users": ["UOUTSIDER", "UBOSS"]}],
        ]
        assert slack_env(polls, approvers="UBOSS") == "approved"

    def test_approver_reject(self, slack_env):
        polls = [[{"name": "x", "count": 1, "users": ["UBOSS"]}]]
        assert slack_env(polls, approvers="UBOSS") == "rejected"

    def test_legacy_open_mode(self, slack_env):
        polls = [[{"name": "white_check_mark", "count": 1, "users": ["UANY"]}]]
        assert slack_env(polls, approvers="") == "approved"

    def test_legacy_open_mode_without_user_list(self, slack_env):
        polls = [[{"name": "white_check_mark", "count": 1}]]
        assert slack_env(polls, approvers="") == "approved"

    def test_allowlist_without_user_list_does_not_approve(self, slack_env):
        polls = [[{"name": "white_check_mark", "count": 3}]]
        assert slack_env(polls, approvers="UBOSS") == "timeout"


@pytest.fixture
def telegram_env(monkeypatch):
    monkeypatch.setattr(telegram, "TELEGRAM_BOT_TOKEN", "123:abc")
    calls = []

    def run(callbacks, approvers=""):
        monkeypatch.setenv("TELEGRAM_APPROVERS", approvers)
        pending = list(callbacks)

        def fake_call(method, **params):
            calls.append((method, params))
            if method == "sendMessage":
                return {"message_id": 42}
            if method == "getUpdates":
                return [pending.pop(0)] if pending else []
            return {}

        monkeypatch.setattr(telegram, "_call", fake_call)
        return telegram.request_approval("-100", "deploy?", timeout_seconds=1)

    run.calls = calls
    return run


def _cb(update_id, user_id, data="approve"):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb{update_id}",
            "data": data,
            "from": {"id": user_id},
            "message": {"message_id": 42},
        },
    }


class TestTelegramApproval:
    def test_non_approver_click_rejected_with_alert(self, telegram_env):
        assert telegram_env([_cb(1, 999)], approvers="111") == "timeout"
        alerts = [p for m, p in telegram_env.calls if m == "answerCallbackQuery"]
        assert alerts and alerts[0]["show_alert"] is True

    def test_approver_after_outsider(self, telegram_env):
        result = telegram_env([_cb(1, 999), _cb(2, 111)], approvers="111")
        assert result == "approved"

    def test_approver_reject(self, telegram_env):
        assert telegram_env([_cb(1, 111, "reject")], approvers="111") == "rejected"

    def test_legacy_open_mode(self, telegram_env):
        assert telegram_env([_cb(1, 999)], approvers="") == "approved"
