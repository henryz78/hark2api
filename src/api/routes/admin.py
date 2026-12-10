"""Console API: accounts, tasks, media and service status."""
from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from api.deps import admin_auth, admin_keys, base_url, client, schedule_usage_refresh, tasks
from api.routes.images import public_task
from api.schemas import AccountCreateRequest, AccountPatchRequest, MediaCleanupRequest
from config import CFG
from services.hark import HarkAuthError, HarkError, HarkGenerationError
from storage.media import cleanup_media, media_files


router = APIRouter()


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


def _media_items(request: Request) -> list[dict[str, Any]]:
    items = []
    for path in media_files(CFG.media_dir):
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        items.append({
            "name": path.name,
            "url": f"{base_url(request)}/v1/media/{path.name}",
            "bytes": path.stat().st_size,
            "mtime": int(path.stat().st_mtime),
            "kind": "video" if media_type.startswith("video/") else "image",
            "media_type": media_type,
        })
    return sorted(items, key=lambda item: item["mtime"], reverse=True)


@router.get("/admin/accounts")
def admin_accounts(_=Depends(admin_auth)):
    return {"accounts": client.list_accounts(), "stats": client.stats()}


@router.get("/admin/accounts/export")
def admin_export_accounts(ids: str | None = None, _=Depends(admin_auth)):
    selected = {item.strip() for item in (ids or "").split(",") if item.strip()}
    return JSONResponse(
        content=client.export_accounts(selected or None),
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": 'attachment; filename="hark2api-accounts.json"',
        },
    )


@router.post("/admin/accounts")
def admin_add_account(req: AccountCreateRequest, _=Depends(admin_auth)):
    try:
        return client.add_account(req.label, req.cookie_header)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except HarkAuthError as exc:
        raise HTTPException(422, str(exc)) from None
    except HarkError as exc:
        raise HTTPException(502, f"无法验证 Hark 账号：{exc}") from None


@router.post("/admin/style-prompt")
def admin_style_prompt(
    image: UploadFile = File(...),
    _=Depends(admin_auth),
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
    schedule_usage_refresh(result)
    return {"prompt": prompt}


@router.patch("/admin/accounts/{account_id}")
def admin_update_account(account_id: str, req: AccountPatchRequest, _=Depends(admin_auth)):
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


@router.delete("/admin/accounts/{account_id}")
def admin_delete_account(account_id: str, _=Depends(admin_auth)):
    if not client.delete_account(account_id):
        raise HTTPException(404, "account not found")
    return {"ok": True, "deleted": account_id}


@router.post("/admin/accounts/{account_id}/test")
def admin_test_account(account_id: str, _=Depends(admin_auth)):
    try:
        result = client.test_account(account_id)
    except KeyError:
        raise HTTPException(404, "account not found") from None
    return result


@router.post("/admin/accounts/{account_id}/usage")
def admin_refresh_usage(account_id: str, _=Depends(admin_auth)):
    try:
        return client.refresh_usage(
            account_id,
            timeout=min(int(getattr(CFG, "chat_timeout", 120)), 180),
        )
    except KeyError:
        raise HTTPException(404, "account not found") from None


@router.get("/admin/tasks")
def admin_tasks(limit: int = 50, _=Depends(admin_auth)):
    return {"tasks": [public_task(task) for task in tasks.list(max(1, min(limit, 200)))]}


@router.delete("/admin/tasks/{task_id}")
def admin_delete_task(task_id: str, _=Depends(admin_auth)):
    task = tasks.get(task_id)
    if task is None:
        raise HTTPException(404, "task not found")
    if task.get("status") in {"queued", "processing"}:
        raise HTTPException(409, "cannot delete an active task")
    tasks.remove(task_id)
    return {"ok": True, "deleted": task_id}


@router.post("/admin/tasks/clear")
def admin_clear_tasks(_=Depends(admin_auth)):
    return {"ok": True, "removed": tasks.clear_finished()}


@router.get("/admin/media")
def admin_media(request: Request, _=Depends(admin_auth)):
    items = _media_items(request)
    return {"media": items, "count": len(items), "bytes": sum(item["bytes"] for item in items)}


@router.post("/admin/media/cleanup")
def admin_cleanup_media(req: MediaCleanupRequest, _=Depends(admin_auth)):
    return cleanup_media(CFG.media_dir, req.max_age_seconds, dry_run=req.dry_run)


@router.delete("/admin/media/{name}")
def admin_delete_media(name: str, _=Depends(admin_auth)):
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


@router.get("/admin/status")
def admin_status(_=Depends(admin_auth)):
    cookie_count = client.cookie_count()
    media = media_files(CFG.media_dir)
    return {
        "service": "hark2api",
        "upstream": CFG.upstream,
        "cookie_configured": cookie_count > 0,
        "api_key_enabled": bool(CFG.api_key),
        "admin_key_enabled": bool(admin_keys()),
        "admin_key_separate": bool(CFG.admin_key),
        "limits": {"max_images_per_request": CFG.max_images_per_request},
        "accounts": client.stats(),
        "media": {"count": len(media), "bytes": sum(path.stat().st_size for path in media)},
    }
