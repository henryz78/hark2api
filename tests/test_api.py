"""OpenAI-compatible endpoints, with the account pool replaced by a fake."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import app as appmod
from services.hark import HarkBusyError, HarkResult


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(appmod.CFG, "api_key", "")
    monkeypatch.setattr(appmod, "_schedule_usage_refresh", lambda *a, **k: None)
    return TestClient(appmod.app)


def fake_run(monkeypatch, text="hello", attachments=None, deltas=None, error=None):
    seen = {}

    def run(prompt, timeout=None, on_text=None, on_status=None, **kwargs):
        seen["prompt"] = prompt
        seen.update(kwargs)
        if error:
            raise error
        for delta in deltas or []:
            on_text and on_text(delta)
        return HarkResult("conv", "msg", text, attachments or [], account_id="acc_test")

    monkeypatch.setattr(appmod.client, "run", run)
    return seen


def test_models(api):
    ids = [model["id"] for model in api.get("/v1/models").json()["data"]]
    assert ids == ["hark", "hark-image"]


def test_api_key_required_when_configured(api, monkeypatch):
    monkeypatch.setattr(appmod.CFG, "api_key", "secret")
    assert api.get("/v1/models").status_code == 401
    assert api.get("/v1/models", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert api.get("/v1/models", headers={"Authorization": "Bearer secret"}).status_code == 200


def test_chat_completion(api, monkeypatch):
    seen = fake_run(monkeypatch, text="hi there")
    body = api.post("/v1/chat/completions", json={
        "model": "hark", "messages": [{"role": "user", "content": "hello"}],
    }).json()
    assert body["choices"][0]["message"]["content"] == "hi there"
    assert seen["prompt"] == "hello"


def test_chat_prompt_flattens_conversation(api, monkeypatch):
    seen = fake_run(monkeypatch)
    api.post("/v1/chat/completions", json={"messages": [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
    ]})
    assert seen["prompt"] == "SYSTEM:\nbe brief\n\nUSER:\nhi\n\nASSISTANT:"


def test_chat_stream(api, monkeypatch):
    fake_run(monkeypatch, text="Hello world", deltas=["Hello", " world"])
    with api.stream("POST", "/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "hi"}], "stream": True,
    }) as response:
        lines = [line for line in response.iter_lines() if line.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    chunks = [json.loads(line[6:]) for line in lines[:-1]]
    text = "".join(chunk["choices"][0]["delta"].get("content", "") for chunk in chunks)
    assert text == "Hello world"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


def test_busy_pool_returns_503(api, monkeypatch):
    fake_run(monkeypatch, error=HarkBusyError("all Hark accounts are busy; try again later"))
    response = api.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]})
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert response.json()["error"]["type"] == "overloaded_error"


def test_validation_error_is_openai_shaped(api):
    response = api.post("/v1/chat/completions", json={"messages": []})
    assert response.status_code == 422
    assert response.json()["error"]["type"] == "invalid_request_error"


def _image_attachment():
    name = "test-image.png"
    path = Path(appmod.CFG.media_dir) / name
    path.write_bytes(b"\x89PNG fake")
    return [{"filename": name, "path": str(path), "mediaType": "image/png", "size": path.stat().st_size}]


def test_image_generation_url_and_b64(api, monkeypatch):
    fake_run(monkeypatch, attachments=_image_attachment())
    url = api.post("/v1/images/generations", json={"prompt": "a cat"}).json()
    assert url["data"][0]["url"].endswith("/v1/media/test-image.png")
    b64 = api.post("/v1/images/generations", json={"prompt": "a cat", "response_format": "b64_json"}).json()
    assert b64["data"][0]["b64_json"]


def test_async_image_task(api, monkeypatch):
    seen = fake_run(monkeypatch, attachments=_image_attachment())
    created = api.post("/v1/images/generations", json={"prompt": "a dog", "async": True})
    assert created.status_code == 202
    task_id = created.json()["task_id"]

    for _ in range(100):
        task = api.get(f"/v1/images/tasks/{task_id}").json()
        if task["status"] in {"completed", "failed"}:
            break
        time.sleep(0.02)
    assert task["status"] == "completed", task
    assert task["data"][0]["url"].endswith("/v1/media/test-image.png")
    assert seen["require_attachment"] is True
    assert "account_id" not in task


def test_image_task_idempotency(api, monkeypatch):
    fake_run(monkeypatch, attachments=_image_attachment())
    headers = {"Idempotency-Key": "same-key"}
    first = api.post("/v1/images/tasks", json={"prompt": "a fox"}, headers=headers).json()
    again = api.post("/v1/images/tasks", json={"prompt": "a fox"}, headers=headers).json()
    assert first["task_id"] == again["task_id"]
    clash = api.post("/v1/images/tasks", json={"prompt": "a wolf"}, headers=headers)
    assert clash.status_code == 409


def test_media_rejects_path_traversal(api):
    assert api.get("/v1/media/..%2F.env").status_code == 404
