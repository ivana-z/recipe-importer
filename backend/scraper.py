"""URL fetching and recipe scraping with recipe-scrapers + trafilatura fallback."""

import logging
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx
from recipe_scrapers import scrape_html

import trafilatura

from .source_errors import SourceError
from .url_safety import ensure_public_destination, validate_source_url

logger = logging.getLogger(__name__)

_TIMEOUT = httpx.Timeout(30.0)
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
# Some bot protection rejects a browser User-Agent sent by a non-browser client
# but accepts an honest one, so a 403 is retried once with this.
_FALLBACK_USER_AGENT = "Mozilla/5.0 (compatible; recipe-importer/1.0)"

MAX_REDIRECTS = 5
MAX_IMAGE_CANDIDATES = 10


def scrape_url(url: str) -> dict:
    """Scrape a recipe from a URL.

    Tries recipe-scrapers first for structured data.
    Falls back to trafilatura for raw content extraction.

    Returns a dict with either structured recipe fields or {"raw_html": ...},
    plus "image_urls": the recipe's photo candidates, best first.
    """
    with httpx.Client(
        timeout=_TIMEOUT,
        follow_redirects=False,
        headers={"User-Agent": _USER_AGENT},
    ) as client:
        html = _fetch_html(client, url)

    image_urls = extract_image_urls(html, url)
    return {**_extract_content(html, url), "image_urls": image_urls}


def _extract_content(html: str, url: str) -> dict:
    # Try structured extraction first
    try:
        recipe_data = _extract_structured(html, url)
        logger.debug("Structured extraction succeeded for %s", url)
        return recipe_data
    except Exception as e:
        logger.debug("Structured extraction failed: %s", e)

    # Fallback: extract main content with trafilatura
    main_content = trafilatura.extract(html, include_comments=False, include_tables=True)
    if main_content:
        logger.debug("Trafilatura extraction succeeded for %s", url)
        return {"raw_html": main_content, "url": url}

    # Last resort: send the raw HTML
    logger.debug("All extraction methods limited, sending raw HTML")
    return {"raw_html": html, "url": url}


def extract_image_urls(html: str, url: str) -> list[str]:
    """Return the page's own recipe photos: schema.org Recipe images, then og:image.

    Only images the site declares as the recipe's or the page's picture are
    used, never images from the page body, so ads and unrelated pictures stay out.
    """
    candidates: list[str] = []
    try:
        scraper = scrape_html(html=html, org_url=url, wild_mode=True)
        candidates.extend(_schema_image_urls(scraper.schema.data.get("image")))
    except Exception as e:
        logger.debug("No structured recipe images: %s", e)

    parser = _OgImageParser()
    try:
        parser.feed(html)
    except Exception as e:
        logger.debug("og:image parsing failed: %s", e)
    candidates.extend(parser.images)

    result: list[str] = []
    for candidate in candidates:
        absolute = urljoin(url, candidate.strip())
        if urlsplit(absolute).scheme in ("http", "https") and absolute not in result:
            result.append(absolute)
    return result[:MAX_IMAGE_CANDIDATES]


def _schema_image_urls(image) -> list[str]:
    """Flatten a schema.org image value (string, ImageObject, or a list of them)."""
    if isinstance(image, str):
        return [image] if image.strip() else []
    if isinstance(image, dict):
        value = image.get("url") or image.get("contentUrl")
        return [value] if isinstance(value, str) and value.strip() else []
    if isinstance(image, list):
        return [url for item in image for url in _schema_image_urls(item)]
    return []


class _OgImageParser(HTMLParser):
    """Collect og:image meta tag values."""

    def __init__(self):
        super().__init__()
        self.images: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "meta":
            return
        attributes = dict(attrs)
        prop = (attributes.get("property") or attributes.get("name") or "").lower()
        content = attributes.get("content")
        if prop in ("og:image", "og:image:url", "og:image:secure_url") and content:
            self.images.append(content)


def _fetch_html(client: httpx.Client, url: str) -> str:
    """Fetch HTML after validating each resolved destination and redirect."""
    current_url = validate_source_url(url)
    visited_urls = {current_url.url}
    redirects = 0
    headers: dict[str, str] = {}

    while True:
        ensure_public_destination(current_url)
        try:
            response = client.get(current_url.url, headers=headers)
        except httpx.HTTPError as error:
            logger.warning("Recipe page fetch failed for %s", current_url.url, exc_info=True)
            raise SourceError(
                "source_fetch_failed",
                "The recipe page could not be fetched.",
                502,
            ) from error

        if response.status_code == 403 and not headers:
            logger.info("Retrying %s with fallback User-Agent after 403", current_url.url)
            headers = {"User-Agent": _FALLBACK_USER_AGENT}
            continue

        # Sites behind Cloudflare pay-per-crawl (e.g. Serious Eats, Allrecipes)
        # answer automated requests with 402.
        if response.status_code == 402:
            logger.info("Recipe page %s blocks automated access (402)", current_url.url)
            raise SourceError(
                "source_blocked",
                "This site blocks automated imports. Copy the recipe text "
                "or take a screenshot and import that instead.",
                502,
            )

        if not response.is_redirect:
            try:
                response.raise_for_status()
            except httpx.HTTPError as error:
                logger.warning("Recipe page fetch failed for %s", current_url.url, exc_info=True)
                raise SourceError(
                    "source_fetch_failed",
                    "The recipe page could not be fetched.",
                    502,
                ) from error
            return response.text

        location = response.headers.get("location")
        if not location:
            raise SourceError(
                "source_fetch_failed",
                "The recipe page could not be fetched.",
                502,
            )

        next_url = validate_source_url(urljoin(current_url.url, location))
        redirects += 1
        if redirects > MAX_REDIRECTS or next_url.url in visited_urls:
            raise SourceError(
                "source_fetch_failed",
                "The recipe page could not be fetched.",
                502,
            )

        visited_urls.add(next_url.url)
        current_url = next_url


def _extract_structured(html: str, url: str) -> dict:
    """Extract structured recipe data using recipe-scrapers."""
    scraper = scrape_html(html=html, org_url=url, wild_mode=True)
    data = {
        "title": scraper.title(),
        "ingredients": scraper.ingredients(),
        "directions": scraper.instructions_list(),
        "prep_time": _safe_call(scraper.prep_time),
        "cook_time": _safe_call(scraper.cook_time),
        "total_time": _safe_call(scraper.total_time),
        "servings": _safe_call(scraper.yields),
        "site_name": _safe_call(scraper.site_name),
    }
    # Require at least a title and some content
    if not data["title"] or (not data["ingredients"] and not data["directions"]):
        raise ValueError("Insufficient structured data extracted")
    return data


def _safe_call(func):
    """Call a scraper method, returning None on any error."""
    try:
        result = func()
        return result if result else None
    except Exception:
        return None
