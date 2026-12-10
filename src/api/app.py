"""OpenAI-compatible HTTP facade for Hark."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
import queue
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, model_validator

from config import CFG, PROJECT_DIR
from services.account_pool import HarkAccountPool
from services.hark import HarkAuthError, HarkBusyError, HarkError, HarkGenerationError, HarkNetworkError, HarkResult
from services.input_images import InputImage, InputImageError, load_image
from storage.media import cleanup_media, media_files, start_media_janitor
from storage.task_store import TaskStore


CFG.ensure_dirs()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    janitor = None
    if CFG.media_retention_days > 0:
        janitor = start_media_janitor(
            CFG.media_dir,
            CFG.media_retention_days * 86400,
            CFG.media_cleanup_interval,
        )
    try:
        yield
    finally:
        if janitor is not None:
            janitor.set()


app = FastAPI(title="hark2api", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["*"],
)
client = HarkAccountPool(CFG)
tasks = TaskStore(
    CFG.tasks_file,
    retention_seconds=CFG.task_retention_days * 86400,
    max_records=CFG.task_max_records,
)


def _error_type(status: int) -> str:
    if status == 401:
        return "authentication_error"
    if status == 404:
        return "not_found_error"
    if status == 504:
        return "timeout_error"
    if status == 501:
        return "not_implemented_error"
    if status == 503:
        return "overloaded_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


def _openai_error(message: str, status: int) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {
        "message": message,
        "type": _error_type(status),
        "param": None,
        "code": status,
    }})


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    if request.url.path.startswith("/v1/"):
        return _openai_error(str(exc.detail), exc.status_code)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/v1/"):
        return _openai_error("request validation failed", 422)
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


@app.exception_handler(HarkAuthError)
async def auth_error(request: Request, exc: HarkAuthError):
    return _openai_error(str(exc), 401) if request.url.path.startswith("/v1/") else JSONResponse(status_code=401, content={"detail": str(exc)})


@app.exception_handler(HarkGenerationError)
async def generation_error(request: Request, exc: HarkGenerationError):
    status = 504 if "timed out" in str(exc).lower() else 502
    return _openai_error(str(exc), status) if request.url.path.startswith("/v1/") else JSONResponse(status_code=status, content={"detail": str(exc)})


@app.exception_handler(HarkBusyError)
async def busy_error(request: Request, exc: HarkBusyError):
    headers = {"Retry-After": "5"}
    if request.url.path.startswith("/v1/"):
        response = _openai_error(str(exc), 503)
        response.headers.update(headers)
        return response
    return JSONResponse(status_code=503, content={"detail": str(exc)}, headers=headers)


@app.exception_handler(HarkNetworkError)
async def network_error(request: Request, exc: HarkNetworkError):
    return _openai_error(str(exc), 502) if request.url.path.startswith("/v1/") else JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(HarkError)
async def upstream_error(request: Request, exc: HarkError):
    return _openai_error(str(exc), 502) if request.url.path.startswith("/v1/") else JSONResponse(status_code=502, content={"detail": str(exc)})


def auth(authorization: str | None = Header(default=None)):
    if not CFG.api_key:
        return True
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing Authorization: Bearer <key>")
    supplied = authorization[len("bearer "):].strip()
    if not hmac.compare_digest(supplied.encode(), CFG.api_key.encode()):
        raise HTTPException(401, "invalid API key")
    return True


class ChatMessage(BaseModel):
    role: str
    content: Any = None


class ChatRequest(BaseModel):
    model: str = "hark"
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    timeout: int | None = Field(default=None, ge=1, le=900)


class ResponsesRequest(BaseModel):
    model: str = "hark"
    input: Any = ""
    instructions: str | None = None
    stream: bool = False
    timeout: int | None = Field(default=None, ge=1, le=900)


class ImageRequest(BaseModel):
    prompt: str = Field(min_length=1)
    model: str = "hark-image"
    n: int = Field(default=1, ge=1, le=10)
    response_format: str = "url"
    timeout: int | None = Field(default=None, ge=1, le=900)
    async_: bool = False

    @model_validator(mode="before")
    @classmethod
    def accept_async_alias(cls, value: Any):
        if isinstance(value, dict) and "async" in value and "async_" not in value:
            value = dict(value)
            value["async_"] = value.pop("async")
        return value


class AccountCreateRequest(BaseModel):
    label: str = ""
    cookie_header: str = Field(min_length=1)


class AccountPatchRequest(BaseModel):
    label: str | None = None
    cookie_header: str | None = None
    enabled: bool | None = None


class MediaCleanupRequest(BaseModel):
    max_age_seconds: int = Field(default=7 * 86400, ge=1)
    dry_run: bool = False


STYLE_EXTRACTION_PROMPT = """
你是资深视觉设计师和图像生成提示词工程师。请分析用户上传的参考图，只提取可复用的视觉风格，不要描述具体主体、人物身份、物体名称、文字内容、品牌或故事情节。

请输出一段可以直接放在图像生成提示词开头的中文风格提示词，严格包含以下 7 行，每行一个维度，不要添加开场白、结尾解释、Markdown 代码块或编号：
视觉方向：艺术媒介、设计流派、整体气质与时代感
色彩系统：主色、辅助色、明度、饱和度、冷暖关系与调色倾向
光线氛围：光源方向、光质、对比度、阴影层次与空气感
材质质感：表面材质、纹理颗粒、笔触或渲染质感、细节锐度
构图镜头：构图秩序、留白、视角、焦段感、景别与视觉重心
空间层次：前中后景关系、景深、透视、尺度感与背景处理
后期控制：色彩分级、胶片或数字质感、清晰度、噪点、边缘与整体完成度

每一行写成紧凑但专业的短语组合，总长度控制在 500 个汉字以内。只保留图片中确实能观察到的风格特征，不臆造不存在的风格；如果图像混合多种风格，请提炼它们的共同视觉语言。输出内容要能自然衔接用户后续输入的主体和场景描述。
""".strip()


IMAGE_ONLY_PROMPT = "请描述这张图片。"
OMITTED_IMAGE = "[图片已省略]"


def _part_text(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, dict) and isinstance(item.get("text"), str):
        return item["text"]
    return ""


def _content_text(content: Any) -> str:
    if isinstance(content, list):
        return "".join(_part_text(item) for item in content)
    if isinstance(content, str):
        return content
    return "" if content is None else str(content)


def _image_url(part: Any) -> str | None:
    """The URL of an image content part, or None when the part is not an image.

    Chat Completions sends {"type": "image_url", "image_url": {"url": ...}};
    the Responses API sends {"type": "input_image", "image_url": "..."}.
    """
    if not isinstance(part, dict) or part.get("type") not in {"image_url", "input_image"}:
        return None
    value = part.get("image_url")
    if isinstance(value, dict):
        value = value.get("url")
    if isinstance(value, str) and value.strip():
        return value.strip()
    if part.get("file_id"):
        raise HTTPException(422, "file_id images are not supported; send image_url")
    raise HTTPException(422, "image content part is missing image_url")


def flatten_messages(messages: list[ChatMessage], max_images: int) -> tuple[str, list[str]]:
    """Flatten a conversation into one Hark prompt plus the image URLs it uses.

    Only the most recent ``max_images`` images are kept, since clients resend
    the whole history every turn; older ones become a placeholder. When
    several images are kept, markers like [图片1] show where each one was.
    """
    rendered: list[tuple[str, list[str | int]]] = []
    urls: list[str] = []
    for message in messages:
        parts = message.content if isinstance(message.content, list) else [message.content]
        segments: list[str | int] = []
        for part in parts:
            url = _image_url(part)
            if url is None:
                segments.append(_part_text(part) if isinstance(part, (str, dict)) else _content_text(part))
            else:
                segments.append(len(urls))
                urls.append(url)
        rendered.append((message.role, segments))

    if urls and max_images <= 0:
        raise HTTPException(422, "image input is disabled")
    keep_from = max(0, len(urls) - max_images)
    kept = urls[keep_from:]

    def marker(index: int) -> str:
        if index < keep_from:
            return OMITTED_IMAGE
        return f"[图片{index - keep_from + 1}]" if len(kept) > 1 else ""

    blocks: list[tuple[str, str]] = []
    for role, segments in rendered:
        if any(isinstance(segment, int) for segment in segments):
            pieces = [marker(segment) if isinstance(segment, int) else segment.strip() for segment in segments]
            text = "\n".join(piece for piece in pieces if piece)
        else:
            text = "".join(segments)
        text = text.strip()
        if text:
            blocks.append((role, text))

    if not blocks:
        if kept:
            return IMAGE_ONLY_PROMPT, kept
        raise HTTPException(422, "messages must contain text")
    if len(blocks) == 1 and blocks[0][0] == "user":
        return blocks[0][1], kept
    prompt = "\n\n".join(f"{role.upper()}:\n{text}" for role, text in blocks) + "\n\nASSISTANT:"
    return prompt, kept


def _responses_messages(req: ResponsesRequest) -> list[ChatMessage]:
    messages: list[ChatMessage] = []
    if req.instructions:
        messages.append(ChatMessage(role="system", content=req.instructions))
    if isinstance(req.input, str):
        messages.append(ChatMessage(role="user", content=req.input))
    elif isinstance(req.input, list):
        for item in req.input:
            if isinstance(item, str):
                messages.append(ChatMessage(role="user", content=item))
            elif isinstance(item, dict) and item.get("role"):
                messages.append(ChatMessage(role=str(item["role"]), content=item.get("content")))
            elif isinstance(item, dict) and item.get("type") == "input_text":
                messages.append(ChatMessage(role="user", content=item.get("text")))
            elif isinstance(item, dict) and item.get("type") == "input_image":
                messages.append(ChatMessage(role="user", content=[item]))
            elif isinstance(item, dict) and item.get("type") == "function_call_output":
                messages.append(ChatMessage(role="user", content=str(item.get("output") or "")))
    return messages


def _own_bases(request: Request) -> list[str]:
    bases = [CFG.public_base.rstrip("/"), str(request.base_url).rstrip("/")]
    return [base for index, base in enumerate(bases) if base and base not in bases[:index]]


def chat_input(messages: list[ChatMessage], request: Request) -> tuple[str, list[InputImage]]:
    """Prompt text and downloaded images for a chat or responses request."""
    prompt, urls = flatten_messages(messages, CFG.max_input_images)
    images: list[InputImage] = []
    for index, url in enumerate(urls, 1):
        try:
            images.append(load_image(
                url,
                index,
                limit=CFG.max_media_bytes,
                timeout=max(CFG.request_timeout, 30),
                allow_remote=CFG.remote_images,
                own_bases=_own_bases(request),
                media_dir=CFG.media_dir,
            ))
        except InputImageError as exc:
            raise HTTPException(exc.status, f"image {index}: {exc}") from None
    return prompt, images


def _base_url(request: Request) -> str:
    return (CFG.public_base.rstrip("/") or str(request.base_url).rstrip("/"))


def _completion_content(result, base_url: str) -> str:
    parts = [result.text] if result.text else []
    attachments = client.attachment_markdown(result.attachments, base_url)
    if attachments:
        parts.append(attachments)
    return "\n\n".join(parts)


def _image_data(images: list[dict[str, Any]], prompt: str, response_format: str, request: Request) -> list[dict[str, Any]]:
    images = [a for a in images if str(a.get("mediaType", "")).startswith("image/")]
    if not images:
        raise HarkGenerationError("Hark did not return an image")
    data = []
    for image in images:
        filename = Path(str(image.get("filename") or "")).name
        if not filename or filename != str(image.get("filename") or ""):
            raise HarkGenerationError("Hark returned an invalid image filename")
        item = {"revised_prompt": prompt}
        if response_format == "b64_json":
            path = Path(str(image.get("path") or (Path(CFG.media_dir) / filename)))
            try:
                item["b64_json"] = base64.b64encode(path.read_bytes()).decode()
            except FileNotFoundError:
                raise HTTPException(410, "image file is no longer available (removed by media cleanup)") from None
        else:
            item["url"] = f"{_base_url(request)}/v1/media/{filename}"
        data.append(item)
    return data


def _check_n(n: int) -> None:
    if not 1 <= n <= CFG.max_images_per_request:
        raise HTTPException(422, f"n must be between 1 and {CFG.max_images_per_request}")


def run_images(
    n: int,
    prompt: str,
    timeout: int | None,
    input_attachment: InputImage | None = None,
    on_status=None,
    on_done=None,
) -> tuple[list[HarkResult], list[Exception]]:
    """Run ``n`` independent Hark generations, in parallel when n > 1.

    Each run takes its own slot in the account pool, so with several idle
    accounts the images are generated at the same time. Returns the
    successful results and the errors; raises the first error if none worked.
    """
    def one() -> HarkResult:
        result = client.run(
            prompt,
            timeout=timeout,
            on_status=on_status,
            require_attachment=True,
            input_attachment=input_attachment,
        )
        if on_done:
            on_done(result)
        return result

    if n == 1:
        return [one()], []
    results: list[HarkResult] = []
    errors: list[Exception] = []
    with ThreadPoolExecutor(max_workers=n, thread_name_prefix="hark-image") as executor:
        for future in [executor.submit(one) for _ in range(n)]:
            try:
                results.append(future.result())
            except Exception as exc:  # collected; raised below only if every run failed
                errors.append(exc)
    if not results:
        raise errors[0]
    return results, errors


def _attachments(results: list[HarkResult]) -> list[dict[str, Any]]:
    return [attachment for result in results for attachment in result.attachments]


def _image_response(results: list[HarkResult], prompt: str, response_format: str, request: Request) -> dict[str, Any]:
    return {"created": int(time.time()), "data": _image_data(_attachments(results), prompt, response_format, request)}


def _task_result_images(results: list[HarkResult]) -> list[dict[str, Any]]:
    images = []
    for attachment in _attachments(results):
        if not str(attachment.get("mediaType", "")).startswith("image/"):
            continue
        filename = Path(str(attachment.get("filename") or "")).name
        if not filename or filename != str(attachment.get("filename") or ""):
            continue
        images.append({
            "filename": filename,
            "mediaType": str(attachment.get("mediaType") or "image/png"),
            "size": int(attachment.get("size") or 0),
        })
    return images


def _refresh_usage_for(results: list[HarkResult], task_id: str | None = None) -> None:
    seen: set[str] = set()
    for result in results:
        if result.account_id and result.account_id not in seen:
            _schedule_usage_refresh(result, task_id if not seen else None)
            seen.add(result.account_id)


def _task_response(task: dict[str, Any], request: Request) -> dict[str, Any]:
    result = task.get("result") or {}
    output = _public_task(task)
    if task.get("status") == "completed":
        output["data"] = _image_data(
            result.get("images") or [],
            str(task.get("prompt") or ""),
            str(task.get("response_format") or "url"),
            request,
        )
    return output


def _queue_image(
    prompt: str,
    timeout: int | None,
    response_format: str,
    idempotency_key: str | None = None,
    input_attachment: tuple[str, str, bytes] | None = None,
    n: int = 1,
):
    _check_n(n)
    if response_format not in {"url", "b64_json"}:
        raise HTTPException(422, "response_format must be url or b64_json")
    if idempotency_key and len(idempotency_key) > 256:
        raise HTTPException(400, "Idempotency-Key too long")
    input_meta = None
    if input_attachment:
        filename, media_type, content = input_attachment
        input_meta = {
            "filename": filename,
            "media_type": media_type,
            "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    request_hash = hashlib.sha256(json.dumps({
        "prompt": prompt,
        "response_format": response_format,
        "input": input_meta,
        **({"n": n} if n != 1 else {}),
    }, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    # Look-up, queue check and creation happen under the store lock, so two
    # concurrent requests with the same key cannot both create a task.
    with tasks.lock:
        task = tasks.find(idempotency_key_hash=key_hash) if key_hash else None
        if task is not None:
            if task.get("request_hash") != request_hash:
                raise HTTPException(409, "Idempotency-Key reused with different request")
            return JSONResponse(status_code=202, content={
                "id": task["id"], "task_id": task["id"], "object": "image.task",
                "status": task["status"], "progress": task.get("progress"),
                "progress_known": bool(task.get("progress_known")),
                "phase": task.get("phase", "排队中"),
                "created_at": task["created_at"],
            })
        if tasks.count_active("image") >= CFG.task_queue_limit:
            raise HTTPException(429, "image task queue is full")
        task = tasks.create(
            "image",
            prompt,
            response_format=response_format,
            request_hash=request_hash,
            idempotency_key_hash=key_hash,
            n=n,
        )
    task_id = task["id"]

    def worker():
        started = time.time()
        tasks.update(
            task_id,
            status="processing",
            progress=None,
            progress_known=False,
            phase="等待 Hark 响应",
        )

        done = 0
        done_lock = threading.Lock()

        def on_status(stage: str):
            if n == 1:
                tasks.update(task_id, phase=_task_phase(stage), progress=None, progress_known=False)
            elif done == 0:
                tasks.update(task_id, phase=f"{_task_phase(stage)}（0/{n}）")

        def on_done(_result):
            nonlocal done
            if n == 1:
                return
            with done_lock:
                done += 1
                tasks.update(
                    task_id,
                    phase=f"已生成 {done}/{n}",
                    progress=round(done * 100 / n),
                    progress_known=True,
                )

        try:
            results, errors = run_images(
                n, prompt, timeout,
                input_attachment=input_attachment,
                on_status=on_status,
                on_done=on_done,
            )
            images = _task_result_images(results)
            if not images:
                raise HarkGenerationError("Hark did not return an image")
            tasks.update(
                task_id,
                status="completed",
                progress=100,
                progress_known=True,
                phase="已完成" if not errors else f"部分完成（{len(results)}/{n}）",
                elapsed=round(time.time() - started, 1),
                result={"images": images},
                account_id=results[0].account_id,
                partial_error=str(errors[0]) if errors else None,
                usage_status="idle",
            )
            _refresh_usage_for(results, task_id)
        except Exception as exc:
            tasks.update(
                task_id,
                status="failed",
                progress=None,
                progress_known=False,
                phase="失败",
                elapsed=round(time.time() - started, 1),
                error=str(exc),
            )

    threading.Thread(target=worker, daemon=True, name=f"hark-task-{task_id}").start()
    return JSONResponse(status_code=202, content={
        "id": task_id,
        "task_id": task_id,
        "object": "image.task",
        "status": "queued",
        "progress": None,
        "progress_known": False,
        "phase": "排队中",
        "created_at": task["created_at"],
    })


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
        kind, value = events.get()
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
        kind, value = events.get()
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


def _admin_html() -> str:
    try:
        return (PROJECT_DIR / "web" / "admin.html").read_text(encoding="utf-8")
    except OSError:
        return "<!doctype html><title>hark2api</title><p>admin.html is missing.</p>"


@app.get("/", response_class=HTMLResponse)
def root():
    return _admin_html()


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return _admin_html()


@app.get("/favicon.ico")
def favicon():
    return Response(content=b"", media_type="image/x-icon")


@app.get("/docs/images/qq-group.png")
def community_qr():
    path = PROJECT_DIR / "docs" / "images" / "qq-group.png"
    if not path.is_file():
        raise HTTPException(404, "community QR code not found")
    return FileResponse(path, media_type="image/png")


@app.get("/healthz")
def healthz():
    return {"ok": True, "service": "hark2api", "cookie_configured": client.cookie_count() > 0}


@app.get("/readyz")
def readyz():
    if not client.cookie_count():
        raise HTTPException(503, "HARK2API_COOKIE or HARK2API_COOKIE_FILE is not configured")
    return {"ok": True}


@app.get("/v1/models")
def models(_=Depends(auth)):
    now = int(time.time())
    return {"object": "list", "data": [
        {"id": "hark", "object": "model", "created": now, "owned_by": "hark"},
        {"id": "hark-image", "object": "model", "created": now, "owned_by": "hark"},
    ]}


@app.post("/v1/chat/completions")
def chat_completions(req: ChatRequest, request: Request, _=Depends(auth)):
    prompt, images = chat_input(req.messages, request)
    if req.stream:
        return StreamingResponse(
            _stream_completion(prompt, req.model, req.timeout, _base_url(request), images),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )
    result = client.run(prompt, timeout=req.timeout, input_attachments=images)
    content = _completion_content(result, _base_url(request))
    return {"id": "chatcmpl-" + uuid.uuid4().hex, "object": "chat.completion",
            "created": int(time.time()), "model": req.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}


@app.post("/v1/responses")
def responses(req: ResponsesRequest, request: Request, _=Depends(auth)):
    prompt, images = chat_input(_responses_messages(req), request)
    response_id = "resp_" + uuid.uuid4().hex
    message_id = "msg_" + uuid.uuid4().hex
    if req.stream:
        return StreamingResponse(
            _stream_response(prompt, req.model, req.timeout, _base_url(request), images),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )
    result = client.run(prompt, timeout=req.timeout, input_attachments=images)
    content = _completion_content(result, _base_url(request))
    return _response_envelope(response_id, message_id, req.model, "completed", content)


@app.post("/v1/images/generations")
def image_generations(req: ImageRequest, request: Request, _=Depends(auth)):
    if req.response_format not in {"url", "b64_json"}:
        raise HTTPException(422, "response_format must be url or b64_json")
    _check_n(req.n)
    if req.async_:
        return _queue_image(req.prompt, req.timeout, req.response_format, n=req.n)
    results, _errors = run_images(req.n, req.prompt, req.timeout)
    _refresh_usage_for(results)
    return _image_response(results, req.prompt, req.response_format, request)


@app.post("/v1/images/tasks")
def create_image_task(
    req: ImageRequest,
    idempotency_key: str | None = Header(default=None),
    _=Depends(auth),
):
    return _queue_image(req.prompt, req.timeout, req.response_format, idempotency_key, n=req.n)


@app.get("/v1/images/tasks/{task_id}")
def get_image_task(task_id: str, request: Request, _=Depends(auth)):
    task = tasks.get(task_id)
    if not task or task.get("kind") != "image":
        raise HTTPException(404, "image task not found")
    return _task_response(task, request)


@app.post("/v1/images/edits")
def image_edits(
    request: Request,
    prompt: str = Form(...),
    image: UploadFile = File(...),
    model: str = Form("hark-image"),
    response_format: str = Form("url"),
    n: int = Form(1),
    timeout: int | None = Form(default=None),
    size: str | None = Form(default=None),
    mask: UploadFile | None = File(default=None),
    async_mode: Annotated[bool, Form(alias="async")] = False,
    idempotency_key: str | None = Header(default=None),
    _=Depends(auth),
):
    prompt = prompt.strip()
    if not prompt:
        raise HTTPException(422, "prompt must not be empty")
    if response_format not in {"url", "b64_json"}:
        raise HTTPException(422, "response_format must be url or b64_json")
    _check_n(n)
    if timeout is not None and not 1 <= timeout <= 900:
        raise HTTPException(422, "timeout must be between 1 and 900 seconds")
    if mask is not None:
        raise HTTPException(422, "mask is not supported by Hark")
    if size:
        raise HTTPException(422, "size is not supported by Hark")

    filename = Path(image.filename or "reference.png").name or "reference.png"
    media_type = (image.content_type or mimetypes.guess_type(filename)[0] or "").split(";", 1)[0].lower()
    if not media_type.startswith("image/"):
        raise HTTPException(422, "image must be an image file")
    content = image.file.read(CFG.max_media_bytes + 1)
    if len(content) > CFG.max_media_bytes:
        raise HTTPException(413, "image exceeds the configured size limit")

    if async_mode:
        return _queue_image(
            prompt,
            timeout,
            response_format,
            idempotency_key,
            input_attachment=(filename, media_type, content),
            n=n,
        )

    results, _errors = run_images(n, prompt, timeout, input_attachment=(filename, media_type, content))
    _refresh_usage_for(results)
    return _image_response(results, prompt, response_format, request)


@app.get("/v1/media/{name}")
def media(name: str):
    if Path(name).name != name:
        raise HTTPException(404, "media not found")
    path = Path(CFG.media_dir) / name
    if not path.is_file():
        raise HTTPException(404, "media not found")
    return FileResponse(path)


def _media_items(request: Request) -> list[dict[str, Any]]:
    items = []
    for path in media_files(CFG.media_dir):
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        items.append({
            "name": path.name,
            "url": f"{_base_url(request)}/v1/media/{path.name}",
            "bytes": path.stat().st_size,
            "mtime": int(path.stat().st_mtime),
            "kind": "video" if media_type.startswith("video/") else "image",
            "media_type": media_type,
        })
    return sorted(items, key=lambda item: item["mtime"], reverse=True)


def _public_task(task: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in task.items()
        if key not in {"request_hash", "idempotency_key_hash", "account_id"}
    }


def _task_phase(stage: str) -> str:
    return {
        "queued": "排队等待空闲账号",
        "waiting": "等待 Hark 响应",
        "generating": "Hark 生成中",
        "finalizing": "整理结果",
    }.get(stage, "处理中")


def _schedule_usage_refresh(result, task_id: str | None = None) -> None:
    account_id = getattr(result, "account_id", None)
    if not account_id:
        return
    client.set_usage_pending(account_id)
    if task_id:
        tasks.update(task_id, usage_status="loading")

    def worker():
        account = client.refresh_usage(
            account_id,
            timeout=min(int(getattr(CFG, "chat_timeout", 120)), 180),
        )
        if task_id:
            usage = account.get("usage")
            tasks.update(
                task_id,
                usage=usage,
                usage_status=(usage or {}).get("status", "error"),
            )

    threading.Thread(
        target=worker,
        daemon=True,
        name=f"hark-usage-{account_id}",
    ).start()


@app.get("/admin/accounts")
def admin_accounts(_=Depends(auth)):
    return {"accounts": client.list_accounts(), "stats": client.stats()}


@app.get("/admin/accounts/export")
def admin_export_accounts(ids: str | None = None, _=Depends(auth)):
    selected = {item.strip() for item in (ids or "").split(",") if item.strip()}
    return JSONResponse(
        content=client.export_accounts(selected or None),
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": 'attachment; filename="hark2api-accounts.json"',
        },
    )


@app.post("/admin/accounts")
def admin_add_account(req: AccountCreateRequest, _=Depends(auth)):
    try:
        return client.add_account(req.label, req.cookie_header)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except HarkAuthError as exc:
        raise HTTPException(422, str(exc)) from None
    except HarkError as exc:
        raise HTTPException(502, f"无法验证 Hark 账号：{exc}") from None


@app.post("/admin/style-prompt")
def admin_style_prompt(
    image: UploadFile = File(...),
    _=Depends(auth),
):
    filename = Path(image.filename or "reference.png").name or "reference.png"
    media_type = (image.content_type or mimetypes.guess_type(filename)[0] or "").split(";", 1)[0].lower()
    if not media_type.startswith("image/"):
        raise HTTPException(422, "image must be an image file")
    content = image.file.read(CFG.max_media_bytes + 1)
    if len(content) > CFG.max_media_bytes:
        raise HTTPException(413, "image exceeds the configured size limit")
    result = client.run(
        STYLE_EXTRACTION_PROMPT,
        timeout=min(int(getattr(CFG, "chat_timeout", 300)), 300),
        input_attachment=(filename, media_type, content),
    )
    prompt = result.text.strip()
    if not prompt:
        raise HarkGenerationError("Hark did not return a style prompt")
    _schedule_usage_refresh(result)
    return {"prompt": prompt}


@app.patch("/admin/accounts/{account_id}")
def admin_update_account(account_id: str, req: AccountPatchRequest, _=Depends(auth)):
    try:
        account = client.update_account(account_id, **req.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except HarkAuthError as exc:
        raise HTTPException(422, str(exc)) from None
    except HarkError as exc:
        raise HTTPException(502, f"无法验证 Hark Cookie：{exc}") from None
    if account is None:
        raise HTTPException(404, "account not found")
    return account


@app.delete("/admin/accounts/{account_id}")
def admin_delete_account(account_id: str, _=Depends(auth)):
    if not client.delete_account(account_id):
        raise HTTPException(404, "account not found")
    return {"ok": True, "deleted": account_id}


@app.post("/admin/accounts/{account_id}/test")
def admin_test_account(account_id: str, _=Depends(auth)):
    try:
        result = client.test_account(account_id)
    except KeyError:
        raise HTTPException(404, "account not found") from None
    return result


@app.post("/admin/accounts/{account_id}/usage")
def admin_refresh_usage(account_id: str, _=Depends(auth)):
    try:
        return client.refresh_usage(
            account_id,
            timeout=min(int(getattr(CFG, "chat_timeout", 120)), 180),
        )
    except KeyError:
        raise HTTPException(404, "account not found") from None


@app.get("/admin/tasks")
def admin_tasks(limit: int = 50, _=Depends(auth)):
    return {"tasks": [_public_task(task) for task in tasks.list(max(1, min(limit, 200)))]}


@app.delete("/admin/tasks/{task_id}")
def admin_delete_task(task_id: str, _=Depends(auth)):
    task = tasks.get(task_id)
    if task is None:
        raise HTTPException(404, "task not found")
    if task.get("status") in {"queued", "processing"}:
        raise HTTPException(409, "cannot delete an active task")
    tasks.remove(task_id)
    return {"ok": True, "deleted": task_id}


@app.post("/admin/tasks/clear")
def admin_clear_tasks(_=Depends(auth)):
    return {"ok": True, "removed": tasks.clear_finished()}


@app.get("/admin/media")
def admin_media(request: Request, _=Depends(auth)):
    items = _media_items(request)
    return {"media": items, "count": len(items), "bytes": sum(item["bytes"] for item in items)}


@app.post("/admin/media/cleanup")
def admin_cleanup_media(req: MediaCleanupRequest, _=Depends(auth)):
    return cleanup_media(CFG.media_dir, req.max_age_seconds, dry_run=req.dry_run)


@app.delete("/admin/media/{name}")
def admin_delete_media(name: str, _=Depends(auth)):
    if Path(name).name != name or name == ".gitkeep":
        raise HTTPException(400, "invalid media filename")
    path = Path(CFG.media_dir) / name
    if not path.is_file():
        raise HTTPException(404, "media not found")
    try:
        path.unlink()
    except OSError as exc:
        raise HTTPException(500, f"media delete failed: {exc}") from None
    return {"ok": True, "deleted": name}


@app.get("/admin/status")
def admin_status(_=Depends(auth)):
    cookie_count = client.cookie_count()
    media = media_files(CFG.media_dir)
    return {
        "service": "hark2api",
        "upstream": CFG.upstream,
        "cookie_configured": cookie_count > 0,
        "api_key_enabled": bool(CFG.api_key),
        "accounts": client.stats(),
        "media": {"count": len(media), "bytes": sum(path.stat().st_size for path in media)},
    }
