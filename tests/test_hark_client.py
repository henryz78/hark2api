"""HarkClient request handling and reply polling, with the network stubbed out."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.hark import (
    HarkAuthError,
    HarkClient,
    HarkError,
    HarkGenerationError,
    HarkNetworkError,
    parse_billing_summary,
)


MESSAGE_ID = "user-msg"


def reply(content="", streaming=False, attachments=None, message_id="a1"):
    return {"messages": [{
        "id": message_id,
        "role": "assistant",
        "triggeredByMessageId": MESSAGE_ID,
        "content": content,
        "isStreaming": streaming,
        "attachments": attachments or [],
    }], "log": [{"id": message_id}]}


@pytest.fixture
def client(cfg, monkeypatch):
    client = HarkClient(cfg)
    monkeypatch.setattr(client, "get_user_id", lambda: "user")
    monkeypatch.setattr(client, "create_conversation", lambda: "conv")
    monkeypatch.setattr(client, "send_message", lambda *args, **kwargs: MESSAGE_ID)
    return client


def script_history(monkeypatch, client, *steps):
    """Each poll consumes one step; the last one repeats. Exceptions are raised."""
    remaining = list(steps)

    def history(conversation_id):
        step = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(step, BaseException):
            raise step
        return step

    monkeypatch.setattr(client, "get_history", history)


def test_streams_text_deltas_until_settled(monkeypatch, client):
    script_history(
        monkeypatch, client,
        reply(),
        reply("Hel", streaming=True),
        reply("Hello", streaming=True),
        reply("Hello world"),
    )
    deltas, stages = [], []

    result = client.run("hi", on_text=deltas.append, on_status=stages.append)

    assert result.text == "Hello world"
    assert "".join(deltas) == "Hello world"
    assert list(dict.fromkeys(stages)) == ["waiting", "generating", "finalizing"]


def test_transient_poll_errors_are_tolerated(monkeypatch, client):
    script_history(
        monkeypatch, client,
        HarkNetworkError("blip"),
        HarkError("Hark API HTTP 502", status=502, retryable=True),
        reply("done"),
    )
    assert client.run("hi").text == "done"


def test_persistent_poll_errors_give_up_and_mark_sent(monkeypatch, client):
    script_history(monkeypatch, client, HarkNetworkError("down"))
    with pytest.raises(HarkNetworkError) as caught:
        client.run("hi")
    assert caught.value.sent is True


def test_auth_error_while_polling_is_not_retried(monkeypatch, client):
    script_history(monkeypatch, client, HarkAuthError("expired"), reply("never"))
    with pytest.raises(HarkAuthError) as caught:
        client.run("hi")
    assert caught.value.sent is True


def test_error_before_send_is_not_marked_sent(monkeypatch, client):
    def fail():
        raise HarkError("Hark API HTTP 429", status=429, retryable=True)

    monkeypatch.setattr(client, "create_conversation", fail)
    with pytest.raises(HarkError) as caught:
        client.run("hi")
    assert caught.value.sent is False
    assert caught.value.retryable is True


def test_times_out_without_a_reply(monkeypatch, client):
    script_history(monkeypatch, client, reply(streaming=True))
    with pytest.raises(HarkGenerationError, match="timed out"):
        client.run("hi", timeout=1)


def test_require_attachment_rejects_text_only_reply(monkeypatch, client):
    script_history(monkeypatch, client, reply("no picture, sorry"))
    with pytest.raises(HarkGenerationError, match="image"):
        client.run("draw", require_attachment=True)


class FakeResponse:
    def __init__(self, status, text="", body=None):
        self.status_code = status
        self.text = text
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


@pytest.mark.parametrize("status,retryable", [(429, True), (402, True), (503, True), (400, False), (404, False)])
def test_http_errors_carry_status_and_retryable(cfg, monkeypatch, status, retryable):
    client = HarkClient(cfg)
    monkeypatch.setattr(client.session, "request", lambda *a, **k: FakeResponse(status, "nope"))
    with pytest.raises(HarkError) as caught:
        client._request_json("GET", "/profile")
    assert caught.value.status == status
    assert caught.value.retryable is retryable


@pytest.mark.parametrize("status", [401, 403, 302])
def test_auth_statuses_raise_auth_error(cfg, monkeypatch, status):
    client = HarkClient(cfg)
    monkeypatch.setattr(client.session, "request", lambda *a, **k: FakeResponse(status))
    with pytest.raises(HarkAuthError):
        client._request_json("GET", "/profile")


def test_rejected_message_is_retryable(cfg, monkeypatch):
    client = HarkClient(cfg)
    monkeypatch.setattr(client, "_request_json", lambda *a, **k: {"success": False})
    with pytest.raises(HarkGenerationError) as caught:
        client.send_message("conv", "hi", "user")
    assert caught.value.retryable is True


def test_parse_billing_summary():
    summary = {
        "plan": {"name": "Pro"},
        "meters": {"harkTokens": {
            "dailyLimit": 100, "dailyUsed": 100, "dailyResetsAt": "2026-12-11T00:00:00Z",
            "poolLimit": 1000, "poolUsed": 250, "poolResetsAt": "2027-01-01T00:00:00Z",
        }},
    }
    usage = parse_billing_summary(summary, now=datetime(2026, 12, 10, 12, tzinfo=timezone.utc))
    assert usage["plan"] == "Pro"
    assert usage["daily"]["remaining"] == 0
    assert usage["daily"]["left"] == "0%"
    assert usage["monthly"]["remaining"] == 750
    assert usage["monthly"]["left"] == "75%"


def test_uploads_every_input_attachment(monkeypatch, client):
    uploaded, sent = [], {}
    monkeypatch.setattr(client, "upload_attachment",
                        lambda conv, content, name, media_type: uploaded.append(name) or {"name": name})
    monkeypatch.setattr(client, "send_message",
                        lambda conv, prompt, user, attachments=None: sent.update(attachments=attachments) or MESSAGE_ID)
    script_history(monkeypatch, client, reply("ok"))

    client.run("hi", input_attachment=("a.png", "image/png", b"a"),
               input_attachments=[("b.png", "image/png", b"b")])

    assert uploaded == ["a.png", "b.png"]
    assert [item["name"] for item in sent["attachments"]] == ["a.png", "b.png"]
