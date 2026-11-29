"""Download a recipe photo and prepare it for Paprika."""

from __future__ import annotations

import hashlib
import io
import logging
import uuid
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx
from PIL import Image, ImageOps

from .url_safety import ensure_public_destination, validate_source_url

logger = logging.getLogger(__name__)

MAX_PHOTO_BYTES = 15 * 1024 * 1024
MAX_PHOTO_PIXELS = 50_000_000
MAX_PHOTO_SIDE = 2048  # Paprika's own limit for synced photos
MAX_REDIRECTS = 5
_ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP", "GIF"}
_TIMEOUT = httpx.Timeout(30.0)
_USER_AGENT = "Mozilla/5.0 (compatible; recipe-importer/1.0)"


class PhotoError(Exception):
    """The photo could not be downloaded or decoded."""


@dataclass(frozen=True)
class RecipePhoto:
    filename: str
    data: bytes
    hash: str


def fetch_recipe_photo(url: str) -> RecipePhoto:
    """Download an image from a public URL and convert it to a Paprika-ready JPEG."""
    return prepare_photo(_download(url))


def prepare_photo(raw: bytes) -> RecipePhoto:
    """Decode an image, fix its rotation, fit it in 2048 px and re-encode as JPEG."""
    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.format not in _ALLOWED_FORMATS:
                raise PhotoError(f"Unsupported image format: {image.format}")
            width, height = image.size
            if width * height > MAX_PHOTO_PIXELS:
                raise PhotoError("Image has too many pixels")
            image = ImageOps.exif_transpose(image)
            image = _to_rgb(image)
            image.thumbnail((MAX_PHOTO_SIDE, MAX_PHOTO_SIDE))
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=85, optimize=True)
    except PhotoError:
        raise
    except Exception as error:
        raise PhotoError("Image could not be decoded") from error

    data = out.getvalue()
    return RecipePhoto(
        filename=f"{str(uuid.uuid4()).upper()}.jpg",
        data=data,
        hash=hashlib.sha256(data).hexdigest().upper(),
    )


def _to_rgb(image: Image.Image) -> Image.Image:
    if image.mode == "RGB":
        return image
    rgba = image.convert("RGBA")
    background = Image.new("RGB", rgba.size, (255, 255, 255))
    background.paste(rgba, mask=rgba.getchannel("A"))
    return background


def _download(url: str) -> bytes:
    """Fetch image bytes, validating every destination and redirect."""
    try:
        current = validate_source_url(url)
    except Exception as error:
        raise PhotoError("Invalid photo URL") from error

    with httpx.Client(
        timeout=_TIMEOUT,
        follow_redirects=False,
        headers={"User-Agent": _USER_AGENT, "Accept": "image/*"},
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            try:
                ensure_public_destination(current)
            except Exception as error:
                raise PhotoError("Photo URL is not a public address") from error

            try:
                with client.stream("GET", current.url) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise PhotoError("Redirect without a location")
                        try:
                            current = validate_source_url(urljoin(current.url, location))
                        except Exception as error:
                            raise PhotoError("Invalid photo redirect") from error
                        continue

                    response.raise_for_status()
                    chunks = []
                    size = 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > MAX_PHOTO_BYTES:
                            raise PhotoError("Photo is too large")
                        chunks.append(chunk)
                    return b"".join(chunks)
            except httpx.HTTPError as error:
                raise PhotoError("Photo could not be downloaded") from error

    raise PhotoError("Too many redirects")
