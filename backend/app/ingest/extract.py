"""Extract readable article HTML from publisher pages."""
from __future__ import annotations

import html as htmllib
import re
import secrets
from urllib.parse import urljoin

from selectolax.parser import HTMLParser
from trafilatura import extract, extract_metadata

from app.connectors.dates import parse_date
from app.ingest.textutil import prepare_reader_html, sanitize_html

_NOISE_TAGS = ("nav", "header", "footer", "aside", "script", "style", "form", "iframe")


# The calls React's streaming server render emits to put late content in place:
# $RC/$RR("B:n", "S:n") fill a Suspense boundary, $RS("S:n", "P:n") a segment.
_STREAM_SWAP = re.compile(r'''\$R([CRS])\(\s*"([^"]+)"\s*,\s*"([^"]+)"''')


# LessWrong and its sister forums wrap the whole post in this select-to-comment
# <div>. Trafilatura discards any element whose class starts with "comment".
_SELECT_TO_COMMENT_CLASS = 'class="commentOnSelection"'


def _place_streamed_content(html: str) -> str:
    """Does what React's inline scripts would do in a browser: content that
    wasn't ready with the page shell arrives in a <div hidden id="S:n"> and is
    swapped in for a <template> placeholder. Left hidden, the whole article is
    dropped as not shown."""
    swaps = _STREAM_SWAP.findall(html)
    if not swaps:
        return html
    tree = HTMLParser(html)
    for kind, first, second in swaps:
        content_id, slot_id = (first, second) if kind == "S" else (second, first)
        content = tree.css_first(f'div[hidden][id="{content_id}"]')
        slot = tree.css_first(f'template[id="{slot_id}"]')
        if content is None or slot is None:
            continue
        if kind != "S":
            _drop_suspense_fallback(slot)
        del content.attrs["hidden"]
        slot.replace_with(content)  # inserts a copy
        content.decompose()
    return tree.html or html


def _drop_suspense_fallback(slot) -> None:
    """Removes the loading state after a boundary's <template>, up to the
    <!--/$--> closing the boundary. Boundaries nest, hence the depth."""
    fallback, depth, node = [], 0, slot.next
    while node is not None:
        if node.tag == "_comment":
            marker = (node.html or "")[4:-3]
            if marker == "/$":
                if depth == 0:
                    break
                depth -= 1
            elif marker in ("$", "$?", "$!", "$~"):
                depth += 1
        fallback.append(node)
        node = node.next
    else:
        return  # no closing marker: leave the page alone
    for node in fallback:
        node.decompose()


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


# A table cell holding more text than this is page layout, not data.
_DATA_CELL_MAX_CHARS = 400
_MEDIA = "img, picture, video, svg, canvas, iframe"


def _is_data_table(table) -> bool:
    """A real data table: no nested tables (email/old-site layout nests
    them), at least two rows, and short cells. Layout tables are left to
    Trafilatura, which reads their prose as paragraphs."""
    if len(table.css("table")) > 1:  # css() matches the table itself too
        return False
    rows = table.css("tr")
    if len(rows) < 2:
        return False
    return all(len(cell.text(deep=True).strip()) <= _DATA_CELL_MAX_CHARS for cell in table.css("td, th"))


def _figure_without_media(figure, base_url: str | None) -> str | None:
    """A figure whose visual is drawn client-side (a chart <div> a script
    fills in) has nothing the reader can show. Keep its caption, plus a link
    to the figure on the original page, instead of losing it entirely."""
    caption = figure.css_first("figcaption")
    if caption is None or not caption.text(deep=True).strip():
        return None
    anchor = figure.attributes.get("id")
    href = (base_url or "") + (f"#{anchor}" if anchor else "")
    note = (
        f'<p><a href="{htmllib.escape(href, quote=True)}">View this figure on the original page</a></p>'
        if href else ""
    )
    return f"<figure>{note}{caption.html}</figure>"


def _hold_out_blocks(tree: HTMLParser, base_url: str | None) -> dict[str, str]:
    """Swaps data tables, and figures built around one or around a
    client-drawn chart, for placeholder paragraphs before Trafilatura runs,
    returning the original HTML for each. Trafilatura flattens these: it
    drops <thead> and cell alignment, and splits a <figcaption> into a
    paragraph per inline link. Its boilerplate detection still decides
    whether each block belongs to the article — a placeholder that doesn't
    come back out was in page chrome."""
    held: dict[str, str] = {}
    salt = secrets.token_hex(4)
    if base_url and tree.body is not None:
        _resolve_urls(tree.body, base_url)

    def hold(node, markup: str | None) -> None:
        if markup:
            token = f"openreaderblock{salt}n{len(held)}"
            held[token] = markup
            node.replace_with(HTMLParser(f"<p>{token}</p>").body.child)

    for figure in tree.css("figure"):
        table = figure.css_first("table")
        if table is not None:
            if _is_data_table(table):
                hold(figure, figure.html)
        elif figure.css_first(_MEDIA) is None:
            hold(figure, _figure_without_media(figure, base_url))
    # Re-queried after the figures above were swapped out; tables nested in
    # another table are layout and stay with the outer one.
    for table in tree.css("table"):
        if not any(p.tag == "table" for p in _ancestors(table)) and _is_data_table(table):
            hold(table, table.html)
    return held


def _ancestors(node):
    parent = node.parent
    while parent is not None:
        yield parent
        parent = parent.parent


def _restore_blocks(article: str, held: dict[str, str]) -> str:
    for token, markup in held.items():
        article, count = re.subn(rf"<p>\s*{token}\s*</p>", lambda _m: markup, article)
        if not count:
            article = article.replace(token, markup)
    return article


def extract_readable(
    html: str, base_url: str | None = None, content_selector: str | None = None
) -> str:
    """Return sanitized main content, or an empty string when none is found.

    A configured selector takes precedence and keeps all nonempty matches in
    page order. Relative image and link URLs resolve against the page URL.
    """
    html = _place_streamed_content(html)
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

    prepared = prepare_reader_html(html, full_document=True).replace(_SELECT_TO_COMMENT_CLASS, "")
    tree = HTMLParser(prepared)
    held = _hold_out_blocks(tree, base_url)
    if held:
        article = _trafilatura(tree.html or prepared, base_url)
        if article:
            return sanitize_html(_restore_blocks(article, held)).strip()
    return sanitize_html(_trafilatura(prepared, base_url)).strip()


def _trafilatura(html: str, base_url: str | None) -> str | None:
    # Precision mode skips Trafilatura's whole-page fallback, which can turn
    # a navigation-heavy page into text when it finds little article content.
    return extract(
        html,
        url=base_url,
        output_format="html",
        favor_precision=True,
        include_comments=False,
        include_links=True,
        include_images=True,
        include_formatting=True,
    )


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
