"""Extract readable article HTML from publisher pages."""
from __future__ import annotations

from urllib.parse import urljoin

from selectolax.parser import HTMLParser
from trafilatura import extract, extract_metadata

from app.connectors.dates import parse_date
from app.ingest.textutil import prepare_reader_html, sanitize_html

_NOISE_TAGS = ("nav", "header", "footer", "aside", "script", "style", "form", "iframe")


def _resolve_urls(node, base_url: str) -> None:
    """Rewrites relative src/href attributes to absolute URLs against the
    article's own page — otherwise they'd resolve against our app's origin
    once rendered in the reader, which is always wrong."""
    for img in node.css("img"):
        src = img.attributes.get("src")
        if src:
            img.attrs["src"] = urljoin(base_url, src)
    for a in node.css("a"):
        href = a.attributes.get("href")
        if href:
            a.attrs["href"] = urljoin(base_url, href)


def extract_readable(
    html: str, base_url: str | None = None, content_selector: str | None = None
) -> str:
    """Return sanitized main content, or an empty string when none is found.

    A configured selector takes precedence and keeps all nonempty matches in
    page order. Relative image and link URLs resolve against the page URL.
    """
    if content_selector:
        tree = HTMLParser(html)
        for tag in _NOISE_TAGS:
            for node in tree.css(tag):
                node.decompose()
        matches = [n for n in tree.css(content_selector) if n.text(deep=True).strip()]
        if matches:
            if base_url:
                for node in matches:
                    _resolve_urls(node, base_url)
            return sanitize_html("".join(node.html or "" for node in matches))

    # Precision mode skips Trafilatura's whole-page fallback, which can turn
    # a navigation-heavy page into text when it finds little article content.
    article = extract(
        prepare_reader_html(html, full_document=True),
        url=base_url,
        output_format="html",
        favor_precision=True,
        include_comments=False,
        include_links=True,
        include_images=True,
        include_formatting=True,
    )
    return sanitize_html(article).strip()


def extract_published_at(html: str, base_url: str | None = None) -> str | None:
    """Best-effort UTC ISO-8601 publication date from an article's HTML page
    via Trafilatura metadata. Returns None when no date is found."""
    try:
        meta = extract_metadata(html, default_url=base_url)
    except Exception:  # noqa: BLE001 — metadata parsing must never fail hydration
        return None
    if meta is None or not meta.date:
        return None
    return parse_date(meta.date)
