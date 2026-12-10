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


def test_malformed_bearer_header_is_401(api, monkeypatch):
    monkeypatch.setattr(appmod.CFG, "api_key", "secret")
    assert api.get("/v1/models", headers={"Authorization": "Bearer "}).status_code == 401


def test_responses_stream_reports_error(api, monkeypatch):
    fake_run(monkeypatch, error=RuntimeError("upstream exploded"))
    with api.stream("POST", "/v1/responses", json={"input": "hi", "stream": True}) as response:
        body = response.read().decode()
    failed = [line for line in body.splitlines() if line.startswith("data: ") and "response.failed" in line]
    event = json.loads(failed[0][6:])
    assert event["response"]["status"] == "failed"
    assert event["response"]["error"]["message"] == "upstream exploded"


def test_b64_of_removed_image_is_410(api, monkeypatch):
    attachments = _image_attachment()
    fake_run(monkeypatch, attachments=attachments)
    created = api.post("/v1/images/tasks", json={"prompt": "gone", "response_format": "b64_json"}).json()
    for _ in range(100):
        if appmod.tasks.get(created["task_id"])["status"] == "completed":
            break
        time.sleep(0.02)
    Path(attachments[0]["path"]).unlink()
    assert api.get(f"/v1/images/tasks/{created['task_id']}").status_code == 410


def test_admin_clear_tasks_keeps_active(api):
    active = appmod.tasks.create("image", "still running")["id"]
    done = appmod.tasks.create("image", "done")["id"]
    appmod.tasks.update(done, status="completed")
    removed = api.post("/admin/tasks/clear").json()["removed"]
    assert removed >= 1
    assert appmod.tasks.get(active) is not None
    assert appmod.tasks.get(done) is None
    appmod.tasks.remove(active)


PNG = b"\x89PNG\r\n\x1a\nfake"
DATA_URL = "data:image/png;base64," + __import__("base64").b64encode(PNG).decode()


def image_part(url=DATA_URL):
    return {"type": "image_url", "image_url": {"url": url}}


def test_chat_with_image(api, monkeypatch):
    seen = fake_run(monkeypatch, text="a cat")
    response = api.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": [
        {"type": "text", "text": "what is this?"}, image_part(),
    ]}]})
    assert response.status_code == 200
    assert seen["prompt"] == "what is this?"
    assert seen["input_attachments"] == [("image-1.png", "image/png", PNG)]


def test_chat_image_only_gets_default_prompt(api, monkeypatch):
    seen = fake_run(monkeypatch)
    api.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": [image_part()]}]})
    assert seen["prompt"] == appmod.IMAGE_ONLY_PROMPT
    assert len(seen["input_attachments"]) == 1


def test_chat_keeps_most_recent_images(api, monkeypatch):
    monkeypatch.setattr(appmod.CFG, "max_input_images", 2)
    seen = fake_run(monkeypatch)
    api.post("/v1/chat/completions", json={"messages": [
        {"role": "user", "content": [{"type": "text", "text": "first"}, image_part()]},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": [{"type": "text", "text": "compare"}, image_part(), image_part()]},
    ]})
    assert seen["prompt"] == (
        "USER:\nfirst\n[图片已省略]\n\nASSISTANT:\nok\n\nUSER:\ncompare\n[图片1]\n[图片2]\n\nASSISTANT:"
    )
    assert len(seen["input_attachments"]) == 2


def test_chat_can_reference_generated_media(api, monkeypatch):
    attachment = _image_attachment()[0]
    seen = fake_run(monkeypatch)
    api.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": [
        {"type": "text", "text": "edit"}, image_part(f"http://testserver/v1/media/{attachment['filename']}"),
    ]}]})
    assert seen["input_attachments"][0][2] == Path(attachment["path"]).read_bytes()


def test_chat_bad_image_is_rejected_before_upstream(api, monkeypatch):
    seen = fake_run(monkeypatch)
    response = api.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": [
        {"type": "text", "text": "hi"}, image_part("data:text/plain;base64,aGk="),
    ]}]})
    assert response.status_code == 422
    assert "image 1" in response.json()["error"]["message"]
    assert seen == {}


def test_chat_image_input_can_be_disabled(api, monkeypatch):
    monkeypatch.setattr(appmod.CFG, "max_input_images", 0)
    fake_run(monkeypatch)
    response = api.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": [image_part()]}]})
    assert response.status_code == 422


def test_responses_with_input_image(api, monkeypatch):
    seen = fake_run(monkeypatch, text="a cat")
    body = api.post("/v1/responses", json={"input": [{"role": "user", "content": [
        {"type": "input_text", "text": "describe"},
        {"type": "input_image", "image_url": DATA_URL},
    ]}]}).json()
    assert body["output_text"] == "a cat"
    assert seen["prompt"] == "describe"
    assert len(seen["input_attachments"]) == 1


def test_streaming_chat_passes_images(api, monkeypatch):
    seen = fake_run(monkeypatch, deltas=["ok"])
    with api.stream("POST", "/v1/chat/completions", json={"stream": True, "messages": [
        {"role": "user", "content": [{"type": "text", "text": "hi"}, image_part()]},
    ]}) as response:
        response.read()
    assert len(seen["input_attachments"]) == 1
