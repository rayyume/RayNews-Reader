"""Public URLs for the current RayNews installation."""

import os
from urllib.parse import urlsplit


def safe_absolute_http_url(value: str) -> str | None:
    """Return a stripped absolute HTTP(S) URL, or None for unsafe input."""
    value = (value or "").strip()
    if not value or any(char in value for char in "\r\n\t"):
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port is not None and not 0 < port <= 65535
    ):
        return None
    return value


def public_site_origin() -> str | None:
    """Return a normalized public origin suitable for absolute proxy URLs."""
    value = safe_absolute_http_url(os.environ.get("RAYNEWS_PUBLIC_URL", ""))
    if not value:
        return None
    parsed = urlsplit(value)
    if parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc}"


def article_permalink(date: str, article_id: int, origin: str) -> str:
    if not date or not article_id:
        return ""
    return f"{origin}/#/article/{date[2:]}-{article_id}"
