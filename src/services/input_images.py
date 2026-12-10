"""Turn OpenAI-style image references into bytes that can be uploaded to Hark.

Accepted references:

* ``data:image/...;base64,...`` URLs (what most clients send for local files);
* links to this server's own ``/v1/media/<name>`` files, read from disk, so a
  generated image can be fed back in without a network round trip;
* other ``http(s)`` URLs, downloaded with a size cap, only when
  ``HARK2API_REMOTE_IMAGES`` allows it, and never from private, loopback or
  otherwise non-public addresses (checked again on every redirect).

The download never uses the Hark session, so account cookies cannot leak.
"""
from __future__ import annotations

import base64
import binascii
import ipaddress
import mimetypes
import socket
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import requests


MAX_REDIRECTS = 3


class InputImageError(ValueError):
    """The image reference is unusable; ``status`` is the HTTP status to answer."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


InputImage = tuple[str, str, bytes]  # filename, media type, content


def _filename(index: int, media_type: str) -> str:
    extension = mimetypes.guess_extension(media_type) or ".png"
    if extension == ".jpe":
        extension = ".jpg"
    return f"image-{index}{extension}"


def _check_size(content: bytes, limit: int) -> None:
    if len(content) > limit:
        raise InputImageError("image exceeds the configured size limit", 413)
    if not content:
        raise InputImageError("image is empty")


def decode_data_url(url: str, limit: int) -> tuple[str, bytes]:
    header, separator, payload = url.partition(",")
    if not separator or not header.startswith("data:"):
        raise InputImageError("invalid data URL")
    meta = header[5:].split(";")
    media_type = (meta[0] or "").strip().lower()
    if not media_type.startswith("image/"):
        raise InputImageError("data URL must contain an image")
    if "base64" not in [item.strip().lower() for item in meta[1:]]:
        raise InputImageError("data URL images must be base64 encoded")
    # Reject before decoding: base64 is 4/3 the size of its content.
    if len(payload) > limit * 4 // 3 + 8:
        raise InputImageError("image exceeds the configured size limit", 413)
    try:
        content = base64.b64decode("".join(payload.split()), validate=True)
    except (binascii.Error, ValueError):
        raise InputImageError("data URL is not valid base64") from None
    _check_size(content, limit)
    return media_type, content


def _ensure_public_host(host: str) -> None:
    if not host:
        raise InputImageError("image URL has no host")
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError):
        raise InputImageError(f"cannot resolve image host {host}") from None
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        mapped = getattr(address, "ipv4_mapped", None)
        if not (mapped or address).is_global:
            raise InputImageError("image URL points to a private or local address")


def download_image(url: str, limit: int, timeout: float) -> tuple[str, bytes]:
    for _ in range(MAX_REDIRECTS + 1):
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"}:
            raise InputImageError("image URL must use http or https")
        _ensure_public_host(parts.hostname or "")
        try:
            response = requests.get(
                url,
                stream=True,
                timeout=timeout,
                allow_redirects=False,
                headers={"User-Agent": "hark2api-image-fetch", "Accept": "image/*"},
            )
        except requests.RequestException as exc:
            raise InputImageError(f"could not download image: {type(exc).__name__}") from None
        try:
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                if not location:
                    raise InputImageError("image URL redirected without a location")
                url = urljoin(url, location)
                continue
            if response.status_code >= 400:
                raise InputImageError(f"could not download image: HTTP {response.status_code}")
            media_type = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if not media_type.startswith("image/"):
                guessed = mimetypes.guess_type(parts.path)[0] or ""
                if not guessed.startswith("image/"):
                    raise InputImageError("image URL did not return an image")
                media_type = guessed
            chunks, total = [], 0
            for chunk in response.iter_content(256 * 1024):
                total += len(chunk)
                if total > limit:
                    raise InputImageError("image exceeds the configured size limit", 413)
                chunks.append(chunk)
            content = b"".join(chunks)
            _check_size(content, limit)
            return media_type, content
        finally:
            response.close()
    raise InputImageError("image URL redirected too many times")


def local_media(url: str, own_bases: list[str], media_dir: str) -> Path | None:
    """Return the file behind one of this server's /v1/media URLs, if it is one."""
    for base in own_bases:
        prefix = base.rstrip("/") + "/v1/media/"
        if base and url.startswith(prefix):
            name = unquote(url[len(prefix):].split("?", 1)[0].split("#", 1)[0])
            if not name or Path(name).name != name:
                raise InputImageError("invalid media URL")
            path = Path(media_dir) / name
            if not path.is_file():
                raise InputImageError("media file not found", 404)
            return path
    return None


def load_image(
    url: str,
    index: int,
    *,
    limit: int,
    timeout: float,
    allow_remote: bool,
    own_bases: list[str],
    media_dir: str,
) -> InputImage:
    url = url.strip()
    if url.startswith("data:"):
        media_type, content = decode_data_url(url, limit)
    else:
        path = local_media(url, own_bases, media_dir)
        if path is not None:
            media_type = mimetypes.guess_type(path.name)[0] or ""
            if not media_type.startswith("image/"):
                raise InputImageError("media file is not an image")
            if path.stat().st_size > limit:
                raise InputImageError("image exceeds the configured size limit", 413)
            content = path.read_bytes()
        elif not allow_remote:
            raise InputImageError("remote image URLs are disabled; send a base64 data URL")
        else:
            media_type, content = download_image(url, limit, timeout)
    return _filename(index, media_type), media_type, content
