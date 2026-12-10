"""Image generation, edits, async image tasks and media downloads."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import mimetypes
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from api.deps import auth, base_url, client, schedule_usage_refresh, tasks
from api.observability import in_context, spawn
from api.schemas import ImageRequest
from config import CFG
from services.hark import HarkGenerationError, HarkResult
from services.input_images import InputImage


router = APIRouter()
log = logging.getLogger("hark2api.images")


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
            item["url"] = f"{base_url(request)}/v1/media/{filename}"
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
        for future in [executor.submit(in_context(one)) for _ in range(n)]:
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
            schedule_usage_refresh(result, task_id if not seen else None)
            seen.add(result.account_id)


def _task_response(task: dict[str, Any], request: Request) -> dict[str, Any]:
    result = task.get("result") or {}
    output = public_task(task)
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
            log.info("image task %s completed: %s/%s runs in %.1fs", task_id, len(results), n, time.time() - started)
        except Exception as exc:
            log.warning("image task %s failed: %s", task_id, exc)
            tasks.update(
                task_id,
                status="failed",
                progress=None,
                progress_known=False,
                phase="失败",
                elapsed=round(time.time() - started, 1),
                error=str(exc),
            )

    log.info("image task %s queued (n=%s)", task_id, n)
    spawn(worker, name=f"hark-task-{task_id}")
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


@router.post("/v1/images/generations")
def image_generations(req: ImageRequest, request: Request, _=Depends(auth)):
    if req.response_format not in {"url", "b64_json"}:
        raise HTTPException(422, "response_format must be url or b64_json")
    _check_n(req.n)
    if req.async_:
        return _queue_image(req.prompt, req.timeout, req.response_format, n=req.n)
    results, _errors = run_images(req.n, req.prompt, req.timeout)
    _refresh_usage_for(results)
    return _image_response(results, req.prompt, req.response_format, request)


@router.post("/v1/images/tasks")
def create_image_task(
    req: ImageRequest,
    idempotency_key: str | None = Header(default=None),
    _=Depends(auth),
):
    return _queue_image(req.prompt, req.timeout, req.response_format, idempotency_key, n=req.n)


@router.get("/v1/images/tasks/{task_id}")
def get_image_task(task_id: str, request: Request, _=Depends(auth)):
    task = tasks.get(task_id)
    if not task or task.get("kind") != "image":
        raise HTTPException(404, "image task not found")
    return _task_response(task, request)


@router.post("/v1/images/edits")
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


@router.get("/v1/media/{name}")
def media(name: str):
    if Path(name).name != name:
        raise HTTPException(404, "media not found")
    path = Path(CFG.media_dir) / name
    if not path.is_file():
        raise HTTPException(404, "media not found")
    return FileResponse(path)


def public_task(task: dict[str, Any]) -> dict[str, Any]:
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
