"""Loading chat image references: data URLs, own media, guarded remote URLs."""
from __future__ import annotations

import base64
import socket

import pytest

from services import input_images
from services.input_images import InputImageError, decode_data_url, load_image

PNG = b"\x89PNG\r\n\x1a\nfake"


def data_url(content=PNG, media_type="image/png"):
    return f"data:{media_type};base64,{base64.b64encode(content).decode()}"


def load(url, tmp_path, **overrides):
    options = dict(limit=1024, timeout=5, allow_remote=True,
                   own_bases=["http://testserver"], media_dir=str(tmp_path))
    options.update(overrides)
    return load_image(url, 1, **options)


def test_data_url_round_trip(tmp_path):
    assert load(data_url(), tmp_path) == ("image-1.png", "image/png", PNG)


def test_data_url_jpeg_gets_jpg_name(tmp_path):
    assert load(data_url(media_type="image/jpeg"), tmp_path)[0] == "image-1.jpg"


@pytest.mark.parametrize("url,message", [
    ("data:text/plain;base64,aGk=", "must contain an image"),
    ("data:image/png,rawdata", "base64"),
    ("data:image/png;base64,***", "not valid base64"),
    ("data:image/png;base64,", "empty"),
    ("data:image/png;base64", "invalid data URL"),
])
def test_bad_data_urls(url, message):
    with pytest.raises(InputImageError, match=message):
        decode_data_url(url, 1024)


def test_data_url_size_limit():
    with pytest.raises(InputImageError) as caught:
        decode_data_url(data_url(b"x" * 2000), 1024)
    assert caught.value.status == 413


def test_own_media_url_is_read_from_disk(tmp_path):
    (tmp_path / "abc.png").write_bytes(PNG)
    assert load("http://testserver/v1/media/abc.png", tmp_path)[2] == PNG


@pytest.mark.parametrize("name,status", [("missing.png", 404), ("..%2Fsecret.png", 422)])
def test_own_media_url_errors(tmp_path, name, status):
    with pytest.raises(InputImageError) as caught:
        load(f"http://testserver/v1/media/{name}", tmp_path)
    assert caught.value.status == status


def test_remote_urls_can_be_disabled(tmp_path):
    with pytest.raises(InputImageError, match="disabled"):
        load("https://example.com/cat.png", tmp_path, allow_remote=False)


def fake_dns(monkeypatch, mapping):
    def getaddrinfo(host, port, *args, **kwargs):
        if host not in mapping:
            raise socket.gaierror("unknown")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (mapping[host], 0))]
    monkeypatch.setattr(input_images.socket, "getaddrinfo", getaddrinfo)


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "192.168.0.5", "169.254.169.254", "::1", "::ffff:127.0.0.1"])
def test_private_addresses_are_refused(tmp_path, monkeypatch, address):
    fake_dns(monkeypatch, {"internal.test": address})
    monkeypatch.setattr(input_images.requests, "get", lambda *a, **k: pytest.fail("must not fetch"))
    with pytest.raises(InputImageError, match="private or local"):
        load("http://internal.test/x.png", tmp_path)


def test_non_http_scheme_refused(tmp_path):
    with pytest.raises(InputImageError, match="http or https"):
        load("file:///etc/passwd", tmp_path)


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._body = body

    def iter_content(self, size):
        for start in range(0, len(self._body), size):
            yield self._body[start:start + size]

    def close(self):
        pass


def fake_http(monkeypatch, routes):
    fetched = []

    def get(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        fetched.append(url)
        return routes[url]
    monkeypatch.setattr(input_images.requests, "get", get)
    return fetched


def test_remote_download(tmp_path, monkeypatch):
    fake_dns(monkeypatch, {"cdn.test": "93.184.216.34"})
    fake_http(monkeypatch, {"https://cdn.test/cat": FakeResponse(body=PNG, headers={"Content-Type": "image/png"})})
    assert load("https://cdn.test/cat", tmp_path) == ("image-1.png", "image/png", PNG)


def test_remote_octet_stream_falls_back_to_extension(tmp_path, monkeypatch):
    fake_dns(monkeypatch, {"cdn.test": "93.184.216.34"})
    fake_http(monkeypatch, {"https://cdn.test/a.webp": FakeResponse(body=PNG, headers={"Content-Type": "application/octet-stream"})})
    assert load("https://cdn.test/a.webp", tmp_path)[1] == "image/webp"


def test_remote_non_image_refused(tmp_path, monkeypatch):
    fake_dns(monkeypatch, {"cdn.test": "93.184.216.34"})
    fake_http(monkeypatch, {"https://cdn.test/page": FakeResponse(body=b"<html>", headers={"Content-Type": "text/html"})})
    with pytest.raises(InputImageError, match="did not return an image"):
        load("https://cdn.test/page", tmp_path)


def test_remote_size_limit(tmp_path, monkeypatch):
    fake_dns(monkeypatch, {"cdn.test": "93.184.216.34"})
    fake_http(monkeypatch, {"https://cdn.test/big.png": FakeResponse(body=b"x" * 5000, headers={"Content-Type": "image/png"})})
    with pytest.raises(InputImageError) as caught:
        load("https://cdn.test/big.png", tmp_path)
    assert caught.value.status == 413


def test_redirect_to_private_address_refused(tmp_path, monkeypatch):
    fake_dns(monkeypatch, {"cdn.test": "93.184.216.34", "metadata.test": "169.254.169.254"})
    fetched = fake_http(monkeypatch, {
        "https://cdn.test/r": FakeResponse(302, headers={"Location": "http://metadata.test/latest"}),
    })
    with pytest.raises(InputImageError, match="private or local"):
        load("https://cdn.test/r", tmp_path)
    assert fetched == ["https://cdn.test/r"]


def test_redirect_followed(tmp_path, monkeypatch):
    fake_dns(monkeypatch, {"cdn.test": "93.184.216.34"})
    fake_http(monkeypatch, {
        "https://cdn.test/r": FakeResponse(301, headers={"Location": "/real.png"}),
        "https://cdn.test/real.png": FakeResponse(body=PNG, headers={"Content-Type": "image/png"}),
    })
    assert load("https://cdn.test/r", tmp_path)[2] == PNG
