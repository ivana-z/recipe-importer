"""Recipe photo candidates, photo preparation, and Paprika photo upload."""

import asyncio
import hashlib
import io

import httpx
import pytest
from PIL import Image

from backend import paprika, photo, scraper, services

PAGE = """<html><head>
<meta property="og:image" content="https://cdn.example.test/og.jpg">
<meta property="og:image" content="/relative-og.jpg">
<script type="application/ld+json">
{"@context": "https://schema.org", "@type": "Recipe", "name": "Soup",
 "image": ["https://cdn.example.test/hero-16x9.jpg",
           {"@type": "ImageObject", "url": "https://cdn.example.test/hero-1x1.jpg"},
           "https://cdn.example.test/og.jpg"],
 "recipeIngredient": ["water"], "recipeInstructions": "Boil."}
</script></head>
<body><img src="https://ads.example.test/banner.jpg"><img src="/step1.jpg"></body></html>"""


def _jpeg(size=(10, 10), mode="RGB", fmt="JPEG") -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, (200, 100, 50) if mode == "RGB" else (200, 100, 50, 0)).save(out, format=fmt)
    return out.getvalue()


def test_image_candidates_are_structured_then_og_only_deduplicated():
    urls = scraper.extract_image_urls(PAGE, "https://recipes.example.test/soup")

    assert urls == [
        "https://cdn.example.test/hero-16x9.jpg",
        "https://cdn.example.test/hero-1x1.jpg",
        "https://cdn.example.test/og.jpg",
        "https://recipes.example.test/relative-og.jpg",
    ]


def test_image_candidates_fall_back_to_og_image_without_structured_data():
    html = '<html><head><meta property="og:image" content="https://cdn.example.test/og.jpg"></head></html>'

    assert scraper.extract_image_urls(html, "https://recipes.example.test/x") == [
        "https://cdn.example.test/og.jpg"
    ]


def test_image_candidates_are_empty_for_a_page_without_declared_images():
    html = '<html><body><img src="https://cdn.example.test/a.jpg"></body></html>'

    assert scraper.extract_image_urls(html, "https://recipes.example.test/x") == []


def test_prepare_photo_shrinks_converts_and_hashes_the_bytes():
    prepared = photo.prepare_photo(_jpeg(size=(4000, 1000), mode="RGBA", fmt="PNG"))

    with Image.open(io.BytesIO(prepared.data)) as image:
        assert image.format == "JPEG"
        assert image.size == (2048, 512)
    assert prepared.filename.endswith(".jpg")
    assert prepared.hash == hashlib.sha256(prepared.data).hexdigest().upper()


def test_prepare_photo_rejects_non_images():
    with pytest.raises(photo.PhotoError):
        photo.prepare_photo(b"<html>not an image</html>")


def test_photo_download_refuses_private_addresses(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "backend.url_safety.socket.getaddrinfo",
        lambda *_args, **_kwargs: [(None, None, None, None, ("127.0.0.1", 443))],
    )

    with pytest.raises(photo.PhotoError):
        photo.fetch_recipe_photo("https://cdn.example.test/hero.jpg")


def test_upload_sends_photo_part_named_like_the_recipe_photo(monkeypatch: pytest.MonkeyPatch):
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"result": True})

    real_client = httpx.Client
    monkeypatch.setattr(
        paprika.httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs)
    )
    prepared = photo.prepare_photo(_jpeg())
    data = paprika.build_paprika_json(
        {"name": "Soup", "ingredients": "water", "directions": "Boil."},
        photo_filename=prepared.filename,
        photo_hash=prepared.hash,
    )

    client = paprika.PaprikaClient.__new__(paprika.PaprikaClient)
    client._auth = ("me@example.test", "secret")
    client.upload_recipe(data, prepared.data)

    body = sent[0].read()
    assert f'name="photo_upload"; filename="{prepared.filename}"'.encode() in body
    assert prepared.data in body
    assert data["photo"] == prepared.filename
    assert data["photo_hash"] == prepared.hash


def _sync(monkeypatch, upload, image_url="https://cdn.example.test/hero.jpg"):
    class FakeClient:
        def __init__(self, *_args):
            pass

        upload_recipe = staticmethod(upload)

    monkeypatch.setattr(services, "PaprikaClient", FakeClient)
    monkeypatch.setattr(services, "fetch_recipe_photo", lambda _url: photo.prepare_photo(_jpeg()))
    return asyncio.run(
        services.sync_recipe(
            name="Soup", source="", source_url="", categories=[], ingredients="water",
            directions="Boil.", prep_time="", cook_time="", servings="", notes="",
            image_url=image_url,
        )
    )


def test_sync_attaches_photo(monkeypatch: pytest.MonkeyPatch):
    calls = []
    assert _sync(monkeypatch, lambda data, photo_data=None: calls.append((data, photo_data))) is True
    assert len(calls) == 1 and calls[0][1] is not None and calls[0][0]["photo"]


def test_sync_retries_without_photo_under_the_same_uid_when_paprika_rejects_it(
    monkeypatch: pytest.MonkeyPatch,
):
    calls = []

    def upload(data, photo_data=None):
        calls.append((data, photo_data))
        if photo_data is not None:
            raise RuntimeError("Upload failed: Invalid photo filename.")

    assert _sync(monkeypatch, upload) is False
    assert len(calls) == 2
    assert calls[1][1] is None and calls[1][0]["photo"] == ""
    assert calls[0][0]["uid"] == calls[1][0]["uid"]


def test_sync_without_image_url_uploads_recipe_only(monkeypatch: pytest.MonkeyPatch):
    calls = []
    assert _sync(monkeypatch, lambda data, photo_data=None: calls.append(photo_data), image_url="") is False
    assert calls == [None]
