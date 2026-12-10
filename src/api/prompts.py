"""Turn chat-style messages into a single Hark prompt plus input images."""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request

from api.deps import own_bases
from api.schemas import ChatMessage, ResponsesRequest
from config import CFG
from services.input_images import InputImage, InputImageError, load_image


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
                own_bases=own_bases(request),
                media_dir=CFG.media_dir,
            ))
        except InputImageError as exc:
            raise HTTPException(exc.status, f"image {index}: {exc}") from None
    return prompt, images
