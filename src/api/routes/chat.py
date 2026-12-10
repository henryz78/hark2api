"""OpenAI-compatible text endpoints: models, chat completions, responses."""
from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from api.deps import auth, base_url, client
from api.prompts import _responses_messages, chat_input
from api.schemas import ChatRequest, ResponsesRequest
from config import CFG
from services.input_images import InputImage


router = APIRouter()


@router.get("/v1/models")
def models(_=Depends(auth)):
    now = int(time.time())
    return {"object": "list", "data": [
        {"id": "hark", "object": "model", "created": now, "owned_by": "hark"},
        {"id": "hark-image", "object": "model", "created": now, "owned_by": "hark"},
    ]}


def _completion_content(result, base_url: str) -> str:
    parts = [result.text] if result.text else []
    attachments = client.attachment_markdown(result.attachments, base_url)
    if attachments:
        parts.append(attachments)
    return "\n\n".join(parts)


KEEPALIVE = ": keep-alive\n\n"


def _next_event(events: queue.Queue):
    """Wait for the worker's next event, emitting SSE comments while idle.

    Reverse proxies (nginx, Cloudflare) drop connections that stay silent
    for about a minute, and Hark can take longer than that to start
    answering; comment lines keep the connection open and clients ignore them.
    """
    interval = CFG.sse_keepalive if CFG.sse_keepalive > 0 else None
    while True:
        try:
            return events.get(timeout=interval)
        except queue.Empty:
            yield KEEPALIVE


def _sse(data: dict[str, Any]) -> str:
    return "data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n\n"


def _response_event(event: str, data: dict[str, Any]) -> str:
    return "event: " + event + "\n" + _sse(data)


def _response_envelope(
    response_id: str,
    message_id: str,
    model: str,
    status: str,
    text: str = "",
    error: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "model": model,
        "output": [{
            "type": "message",
            "id": message_id,
            "role": "assistant",
            "status": "completed" if status == "completed" else "in_progress",
            "content": ([{"type": "output_text", "text": text, "annotations": []}] if text else []),
        }],
        "output_text": text,
        "error": error,
    }


def _stream_completion(
    prompt: str,
    model: str,
    timeout: int | None,
    base_url: str,
    images: list[InputImage] | None = None,
):
    completion_id = "chatcmpl-" + uuid.uuid4().hex
    created = int(time.time())
    events: queue.Queue[tuple[str, Any]] = queue.Queue()

    def worker():
        try:
            def on_text(delta: str):
                events.put(("delta", delta))

            result = client.run(prompt, timeout=timeout, on_text=on_text, input_attachments=images)
            attachment_text = client.attachment_markdown(result.attachments, base_url)
            if attachment_text:
                events.put(("delta", ("\n\n" if result.text else "") + attachment_text))
            events.put(("done", None))
        except Exception as exc:  # the generator must report errors after headers are sent
            events.put(("error", exc))

    threading.Thread(target=worker, daemon=True).start()
    yield _sse({"id": completion_id, "object": "chat.completion.chunk", "created": created,
                "model": model, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
    while True:
        kind, value = yield from _next_event(events)
        if kind == "delta":
            yield _sse({"id": completion_id, "object": "chat.completion.chunk", "created": created,
                        "model": model, "choices": [{"index": 0, "delta": {"content": value}, "finish_reason": None}]})
        elif kind == "error":
            yield _sse({"error": {"message": str(value), "type": "server_error"}})
            break
        else:
            yield _sse({"id": completion_id, "object": "chat.completion.chunk", "created": created,
                        "model": model, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            yield "data: [DONE]\n\n"
            break


def _stream_response(
    prompt: str,
    model: str,
    timeout: int | None,
    base_url: str,
    images: list[InputImage] | None = None,
):
    response_id = "resp_" + uuid.uuid4().hex
    message_id = "msg_" + uuid.uuid4().hex
    events: queue.Queue[tuple[str, Any]] = queue.Queue()

    def worker():
        try:
            def on_text(delta: str):
                events.put(("delta", delta))

            result = client.run(prompt, timeout=timeout, on_text=on_text, input_attachments=images)
            attachment_text = client.attachment_markdown(result.attachments, base_url)
            if attachment_text:
                events.put(("delta", ("\n\n" if result.text else "") + attachment_text))
            events.put(("done", None))
        except Exception as exc:  # the generator must report errors after headers are sent
            events.put(("error", exc))

    threading.Thread(target=worker, daemon=True).start()
    yield _response_event("response.created", {
        "type": "response.created",
        "response": _response_envelope(response_id, message_id, model, "in_progress"),
    })
    yield _response_event("response.output_item.added", {
        "type": "response.output_item.added",
        "output_index": 0,
        "item": {"id": message_id, "type": "message", "role": "assistant", "status": "in_progress", "content": []},
    })
    yield _response_event("response.content_part.added", {
        "type": "response.content_part.added",
        "item_id": message_id,
        "output_index": 0,
        "content_index": 0,
        "part": {"type": "output_text", "text": "", "annotations": []},
    })
    full = ""
    while True:
        kind, value = yield from _next_event(events)
        if kind == "delta":
            full += value
            yield _response_event("response.output_text.delta", {
                "type": "response.output_text.delta", "item_id": message_id,
                "output_index": 0, "content_index": 0, "delta": value,
            })
        elif kind == "error":
            yield _response_event("response.failed", {
                "type": "response.failed",
                "response": _response_envelope(
                    response_id, message_id, model, "failed", full,
                    error={"code": "server_error", "message": str(value)},
                ),
            })
            break
        else:
            yield _response_event("response.output_text.done", {
                "type": "response.output_text.done", "item_id": message_id,
                "output_index": 0, "content_index": 0, "text": full,
            })
            yield _response_event("response.output_item.done", {
                "type": "response.output_item.done", "output_index": 0,
                "item": {"id": message_id, "type": "message", "role": "assistant", "status": "completed",
                          "content": [{"type": "output_text", "text": full, "annotations": []}]},
            })
            yield _response_event("response.completed", {
                "type": "response.completed",
                "response": _response_envelope(response_id, message_id, model, "completed", full),
            })
            break


@router.post("/v1/chat/completions")
def chat_completions(req: ChatRequest, request: Request, _=Depends(auth)):
    prompt, images = chat_input(req.messages, request)
    if req.stream:
        return StreamingResponse(
            _stream_completion(prompt, req.model, req.timeout, base_url(request), images),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )
    result = client.run(prompt, timeout=req.timeout, input_attachments=images)
    content = _completion_content(result, base_url(request))
    return {"id": "chatcmpl-" + uuid.uuid4().hex, "object": "chat.completion",
            "created": int(time.time()), "model": req.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}


@router.post("/v1/responses")
def responses(req: ResponsesRequest, request: Request, _=Depends(auth)):
    prompt, images = chat_input(_responses_messages(req), request)
    response_id = "resp_" + uuid.uuid4().hex
    message_id = "msg_" + uuid.uuid4().hex
    if req.stream:
        return StreamingResponse(
            _stream_response(prompt, req.model, req.timeout, base_url(request), images),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )
    result = client.run(prompt, timeout=req.timeout, input_attachments=images)
    content = _completion_content(result, base_url(request))
    return _response_envelope(response_id, message_id, req.model, "completed", content)
