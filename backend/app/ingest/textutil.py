"""HTML-to-plain-text (for list-view excerpts) and HTML sanitization (for
anything rendered via dangerouslySetInnerHTML in the reader). Feed and
newsletter content is untrusted input regardless of source.
"""
from __future__ import annotations

import html as htmllib
import json
import re
from urllib.parse import quote, urlsplit

import nh3
from selectolax.parser import HTMLParser

_ALLOWED_TAGS = {
    "p", "br", "b", "strong", "i", "em", "a", "img", "figure", "figcaption",
    "h1", "h2", "h3", "h4", "ul", "ol", "li", "blockquote", "pre", "code",
    "table", "caption", "thead", "tbody", "tfoot", "tr", "th", "td", "hr", "span",
    "sup", "sub",
}
# Data tables: spans keep the grid aligned, `align` keeps numeric columns
# right-aligned the way the source set them.
_CELL_ATTRIBUTES = {"colspan", "rowspan", "align", "scope"}
_ALLOWED_ATTRIBUTES = {
    "a": {"href", "title"},
    # width: the source's declared display width, normalized to plain px
    # by _apply_inline_presentation (the reader CSS caps it at 100%).
    "img": {"src", "alt", "title", "width"},
    "td": _CELL_ATTRIBUTES,
    "th": _CELL_ATTRIBUTES,
}

# Auto-generated feeds (hnrss.org and similar) often emit a "description"
# that's pure link/metadata echo rather than a summary — e.g. "Article URL:
# https://…", "Comments URL: https://…", "Points: 176". That's not useful as
# a subtitle for deciding whether to read something, so it's filtered out of
# excerpts entirely rather than truncated into. Deterministic, not an LLM
# call — matches this app's constraint that RSS mode never uses one.
_BOILERPLATE_LINE = re.compile(
    r"^(article url|comments url|points|#\s*comments)\s*:?", re.IGNORECASE
)

# List-view subtitle length. Long enough to convey whether an article is
# worth opening, without turning each feed row into the article itself.
EXCERPT_LIMIT = 900


def plain_text_excerpt(html: str | None, limit: int | None = 300) -> str:
    if not html:
        return ""
    tree = HTMLParser(html)
    blocks = tree.css("p, li") or [tree.body or tree.root]
    kept = []
    for block in blocks:
        text = " ".join(block.text(deep=True, separator=" ").split())
        if text and not _BOILERPLATE_LINE.match(text):
            kept.append(text)
    text = " ".join(kept).strip()
    return text if limit is None else text[:limit]


_READING_BLOCKS = frozenset({
    "article", "section", "div", "p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "blockquote", "figure", "figcaption", "pre", "table", "caption",
    "tr", "th", "td", "dl", "dt", "dd",
})


def reading_text(html: str | None) -> str:
    """Preserve the reader's textual content and order for summaries and chat."""
    if not html:
        return ""
    body = HTMLParser(html).body
    pending = [body] if body is not None else []
    lines: list[str] = []
    line: list[str] = []

    def finish_line() -> None:
        if line:
            text = " ".join("".join(line).split())
            if text:
                lines.append(text)
            line.clear()

    while pending:
        node = pending.pop()
        if node is None:
            finish_line()
        elif node.tag == "-text":
            line.append(node.text())
        elif node.tag == "pre":
            finish_line()
            if node.child is not None:
                preformatted = "".join(
                    "\n" if child.tag == "br" else child.text()
                    for child in node.child.traverse(include_text=True) if child.tag in {"-text", "br"}
                )
                if preformatted:
                    lines.append(preformatted.rstrip("\n"))
        elif node.tag not in {"script", "style", "template", "noscript"}:
            if node.tag in _READING_BLOCKS:
                finish_line()
                pending.append(None)  # Finish the block after its children.
            pending.extend(reversed(list(node.iter(include_text=True))))
    finish_line()
    return "\n".join(lines)


# Inline-style declarations that mean "this element is not shown". Email
# templates rely on these heavily: the inbox preheader (a duplicate of the
# standfirst, padded with &nbsp;), dark-mode variants of logos/icons that a
# <style> media query swaps in, and Outlook-only (`mso-hide`) fallbacks.
# Sanitizing strips `style`, which would otherwise turn every one of them
# visible — found live on a WSJ newsletter, 2026-11-03 (duplicated
# standfirst, a second washed-out masthead, stray arrow icons).
# `font-size:0` is deliberately not here: email builders put it on layout
# cells purely to collapse inline whitespace, with visible content inside.
_HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:"
    r"display\s*:\s*none"
    r"|visibility\s*:\s*hidden"
    r"|mso-hide\s*:\s*all"
    r"|opacity\s*:\s*0(?:\.0*)?\s*(?:!important)?\s*(?:;|$)"
    r"|max-height\s*:\s*0(?:px)?\s*(?:!important)?\s*(?:;|$)"
    r")",
    re.IGNORECASE,
)
_STYLE_PX = re.compile(r"(?:^|;)\s*(max-width|width)\s*:\s*(\d+(?:\.\d+)?)px", re.IGNORECASE)
_STYLE_HEIGHT_PX = re.compile(r"(?:^|;)\s*(max-height|height)\s*:\s*(\d+(?:\.\d+)?)px", re.IGNORECASE)
_STYLE_EM = re.compile(
    r"(?:^|;)\s*(max-width|width|max-height|height)\s*:\s*(\d+(?:\.\d+)?)r?em", re.IGNORECASE
)
_RIGHT_GAP_STYLE = re.compile(
    r"(?:^|;)\s*(?:margin|padding)-right\s*:\s*(\d+(?:\.\d+)?)(?:px|r?em)", re.IGNORECASE
)

# WordPress (`wp_staticize_emoji_for_email`) and similar platforms replace
# native Unicode emoji with 72x72 PNGs styled `height: 1em` and carrying the
# character in `alt`. Once sanitizing strips `style`/`class`, those blow up
# into giant block figures (found live on 爱范儿 早报, 2026-12-05).
_EMOJI_CLASSES = frozenset({"wp-smiley", "emoji"})
_EMOJI_URL_RE = re.compile(
    r"(?:"
    r"s\.w\.org/images/core/emoji/"
    r"|twemoji\.maxcdn\.com/"
    r"|/twemoji(?:[@/]|$)"
    r"|abs\.twimg\.com/emoji/"
    r"|github\.githubassets\.com/images/icons/emoji/unicode/"
    r")",
    re.IGNORECASE,
)
_EMOJI_ALT_MAX_LEN = 16

# At or below this declared width, an image is an inline icon (a link arrow,
# a social glyph), not a figure — rendered inline rather than as a block.
ICON_MAX_WIDTH = 48
_EM_ICON_PX = 20


def _emoji_alt_text(img) -> str | None:
    """If `img` is a CMS-generated emoji image (WordPress wp-smiley, Twemoji,
    etc.) carrying its Unicode character in `alt`, return that text so it can
    be restored inline instead of rendered as a block image."""
    alt = (img.attributes.get("alt") or "").strip()
    if not alt or len(alt) > _EMOJI_ALT_MAX_LEN:
        return None
    # Custom Slack/Mastodon shortcodes like `:blobcat:` stay images rather
    # than degrading into raw shortcode text.
    if alt.startswith(":") and alt.endswith(":"):
        return None
    src = img.attributes.get("src") or ""
    if _EMOJI_URL_RE.search(src):
        return alt
    classes = set((img.attributes.get("class") or "").lower().split())
    if "wp-smiley" in classes:
        return alt
    if "emoji" in classes and not any("a" <= ch.lower() <= "z" for ch in alt):
        return alt
    return None


def _has_right_gap(style: str) -> bool:
    return any(float(val) > 0 for val in _RIGHT_GAP_STYLE.findall(style))


def _declared_img_width(img) -> int | None:
    """The display width the source asked for, in CSS px: the `width`
    attribute if it's a plain number, else a px `width`/`max-width` from
    inline style. Percent/auto widths say nothing about intended size."""
    attr = (img.attributes.get("width") or "").strip()
    if attr.isdigit():
        return int(attr)
    found = {k.lower(): float(v) for k, v in _STYLE_PX.findall(img.attributes.get("style") or "")}
    value = found.get("width", found.get("max-width"))
    return int(value) if value else None


def _declared_icon_size(img) -> int | None:
    """Fallback size for inline icons that omit `width` and size themselves
    only with `height`/`max-height` in em/rem (e.g. `height: 1em` custom
    emoji) or small px `height` (<= ICON_MAX_WIDTH)."""
    style = img.attributes.get("style") or ""
    em_sizes = [float(v) for _, v in _STYLE_EM.findall(style) if float(v) > 0]
    if em_sizes and min(em_sizes) <= 2.5:
        return min(ICON_MAX_WIDTH, max(12, round(min(em_sizes) * _EM_ICON_PX)))
    height_attr = (img.attributes.get("height") or "").strip()
    if height_attr.isdigit():
        h = int(height_attr)
        if 2 < h <= ICON_MAX_WIDTH:
            return h
    found = {k.lower(): float(v) for k, v in _STYLE_HEIGHT_PX.findall(style)}
    value = found.get("height", found.get("max-height"))
    if value and 2 < value <= ICON_MAX_WIDTH:
        return int(value)
    return None


def _apply_inline_presentation(tree: HTMLParser) -> None:
    """Carries over the parts of inline presentation that sanitizing would
    otherwise lose but that change what the reader should see: drops
    elements the source hid, restores WordPress/Twemoji emoji <img>s back to
    their native Unicode `alt` text, and pins each remaining <img> to the
    width the source declared (or inline icon size when only height/em was
    declared). Without the latter a 2x-retina 184px logo renders at its
    full natural width — the masthead blowup newsletters showed. Tracking
    pixels (≤2px) are dropped outright. Applies to every source: a feed
    that hides something inline meant it hidden too."""
    for node in reversed(tree.css("[style], [hidden]")):
        attrs = node.attributes
        if "hidden" in attrs or _HIDDEN_STYLE.search(attrs.get("style") or ""):
            node.decompose()
    for img in tree.css("img"):
        emoji_alt = _emoji_alt_text(img)
        if emoji_alt is not None:
            parent = img.parent
            # Feeds like 爱范儿 早报 wrap each emoji in a fixed-width/margin-right
            # <span> with no space before the following text; preserve that gap
            # when sanitizing strips the span's inline style.
            if (
                parent is not None
                and parent.tag == "span"
                and not parent.text(deep=True).strip()
                and len(list(parent.iter())) == 1
                and _has_right_gap(parent.attributes.get("style") or "")
            ):
                parent.replace_with(f"{emoji_alt} ")
            else:
                img.replace_with(emoji_alt)
            continue
        width = _declared_img_width(img)
        height = (img.attributes.get("height") or "").strip()
        if (width is not None and width <= 2) or (height.isdigit() and int(height) <= 2):
            img.decompose()
            continue
        if width is None:
            width = _declared_icon_size(img)
        for attr in ("width", "height"):
            if attr in img.attributes:
                del img.attrs[attr]
        if width:
            img.attrs["width"] = str(width)


def _esc(text: str | None) -> str:
    return htmllib.escape(text or "", quote=True)


def _embed_attrs(node) -> dict:
    try:
        data = json.loads(node.attributes.get("data-attrs") or "")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _tweet_html(node) -> str:
    """A Substack tweet embed is an empty <div> whose tweet lives in its
    data-attrs JSON (Substack renders it client-side) — sanitized as-is it
    shows nothing. Rebuilt as a quote with the author linking to the tweet."""
    data = _embed_attrs(node)
    text = data.get("full_text")
    if not isinstance(text, str) or not text.strip():
        return ""
    who = _esc(data.get("name") or data.get("username") or "Tweet")
    if data.get("username"):
        who += f" (@{_esc(data['username'])})"
    url = data.get("url")
    cite = f'<a href="{_esc(url)}">{who}</a>' if isinstance(url, str) and url else who
    body = "<br>".join(line for line in text.split("\n"))
    return f"<blockquote><p>{body}</p><p>— {cite}</p></blockquote>"


def _post_embed_html(node) -> str:
    """A Substack embedded-post card is one <a> around logo, publication,
    title, teaser, "Read more" and meta — with the card's CSS gone it reads
    as a single run-on underlined paragraph. Rebuilt as a quote: linked
    title, teaser, then publication and meta."""
    link = node.css_first("a.embedded-post") or node.css_first("a[href]")
    href = link.attributes.get("href") if link else None

    def text_of(selector: str) -> str:
        found = node.css_first(selector)
        return " ".join(found.text(deep=True).split()) if found else ""

    title = text_of(".embedded-post-title")
    if not title or not href:
        return ""
    parts = [f'<p><strong><a href="{_esc(href)}">{_esc(title)}</a></strong></p>']
    if body := text_of(".embedded-post-body"):
        parts.append(f"<p>{_esc(body)}</p>")
    byline = " · ".join(
        t for t in (text_of(".embedded-post-publication-name"), text_of(".embedded-post-meta")) if t
    )
    if byline:
        parts.append(f"<p><em>{_esc(byline)}</em></p>")
    return f"<blockquote>{''.join(parts)}</blockquote>"


_YOUTUBE_EMBED = re.compile(r"/embed/([\w-]{6,})")


def _youtube_html(node) -> str:
    """An embedded YouTube player is an <iframe>, which sanitizing drops,
    leaving no trace of the video. Replaced with a linked thumbnail."""
    src = node.attributes.get("src") or ""
    host = (urlsplit(src).hostname or "").lower()
    if not (host == "youtu.be" or host.endswith("youtube.com") or host.endswith("youtube-nocookie.com")):
        return ""
    found = _YOUTUBE_EMBED.search(urlsplit(src).path)
    if not found:
        return ""
    vid = found.group(1)
    return (
        f'<p><a href="https://www.youtube.com/watch?v={vid}">'
        f'<img src="https://i.ytimg.com/vi/{vid}/hqdefault.jpg" alt="YouTube video"></a><br>'
        f'<a href="https://www.youtube.com/watch?v={vid}">Watch on YouTube</a></p>'
    )


def _sspai_comments_html(node) -> str:
    """少数派 (sspai) shows each 派早报 item's top comments as a Vue widget:
    avatar link, then the text. Sanitized as-is they ran together as bare
    avatars and text. Rebuilt as a quote of "author：text" lines."""
    lines = []
    for brief in node.css(".common__comment__brief"):
        avatar = brief.css_first(".common__comment__brief__author img")
        body = brief.css_first(".common__text__brief__text")
        text = " ".join(body.text(deep=True).split()) if body else ""
        if not text:
            continue
        author = (avatar.attributes.get("alt") or "").strip() if avatar else ""
        lines.append(f"<p><strong>{_esc(author)}</strong>：{_esc(text)}</p>" if author else f"<p>{_esc(text)}</p>")
    return f"<blockquote>{''.join(lines)}</blockquote>" if lines else ""


def _drop(_node) -> str:
    return ""


def _rewrite_embeds(tree: HTMLParser) -> None:
    """Turns embeds that only work with the publisher's own JS/CSS, or as
    an <iframe>, into plain HTML the sanitizer keeps and the reader can
    show: Substack tweet and post embeds, YouTube players, and sspai's
    comment widgets (comments kept as a quote; reaction counts, comment
    buttons and per-item comment counts dropped)."""
    rewrites = (
        ("div.twitter-embed", _tweet_html),
        ("div.embedded-post-wrap", _post_embed_html),
        ("iframe", _youtube_html),
        ("div.comment__list", _sspai_comments_html),
        ("div.comment__footer__wrapper", _drop),
        ("span.morning__paper__abstract__item__comment", _drop),
    )
    for selector, build in rewrites:
        for node in tree.css(selector):
            replacement = build(node)
            if replacement:
                node.replace_with(HTMLParser(replacement).body.child)
            else:
                node.decompose()


def prepare_reader_html(html: str, *, full_document: bool = False) -> str:
    """Make visible embeds and inline presentation available to the reader.

    Run before extracting article content so presentation cues survive HTML
    normalization by the extractor.
    """
    lower = html.lower()
    embeds = any(marker in lower for marker in ("twitter-embed", "embedded-post", "<iframe", "comment__"))
    inline = any(marker in lower for marker in ("style", "hidden", "<img"))
    if not embeds and not inline:
        return html

    tree = HTMLParser(html if full_document else f"<body>{html}</body>")
    if embeds:
        _rewrite_embeds(tree)
    _apply_inline_presentation(tree)
    return (tree.html or html) if full_document else _body_inner_html(tree, html)


def sanitize_html(html: str | None) -> str:
    if not html:
        return ""
    return nh3.clean(
        prepare_reader_html(html),
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRIBUTES,
        # Every link in article/newsletter/generated content is third-party,
        # untrusted content — force it to open in a new tab rather than
        # navigating the reader away, regardless of what the source HTML
        # requested. nh3 already defaults rel="noopener noreferrer".
        set_tag_attribute_values={"a": {"target": "_blank"}},
    )


def _body_inner_html(tree: HTMLParser, fallback: str) -> str:
    """The <body>'s contents, without the <body> tag itself. Slicing a fixed
    "<body>" prefix off body.html broke on full email documents: their own
    <body style=...> merges its attributes into the wrapper, leaving a
    `style="..."` fragment as visible text at the top of the article."""
    if not tree.body:
        return fallback
    return "".join(child.html or "" for child in tree.body.iter(include_text=True))


def _is_visually_empty(node) -> bool:
    text = node.text(deep=True, separator="").replace("\xa0", "").strip()
    return not text and node.css_first("img") is None


def tighten_newsletter_whitespace(html: str | None) -> str:
    """Collapses the excessive blank space common in HTML newsletter markup:
    empty <p> spacer paragraphs (e.g. `<p>&nbsp;</p>`, used by email builders
    for vertical padding that CSS would normally handle), runs of consecutive
    <br> tags, runs of consecutive &nbsp; (email builders pad inbox
    preview-snippet length with dozens of them, usually inside a hidden
    element — the hiding mechanism is CSS we strip, so left uncollapsed it
    surfaces as a wall of visible spaces mid-paragraph), empty spacer <tr>
    rows, and empty spacer <table> chains.

    Email builders lay out a newsletter as one (or a few) layout tables
    with real content rows and empty `<tr><td> </td></tr>` spacer rows
    interleaved in the *same* table — found live, 2026-08-13, on a WSJ
    newsletter article: 81 of 179 <tr> elements were pure spacers, none of
    which the table-level check below ever caught, since the enclosing
    table wasn't empty overall (it had real content in its other rows).
    Each <tr> renders as its own block box once the reader's CSS makes
    tables scrollable, so left in place those spacer rows alone produced
    a wall of blank lines — the dominant cause, not the fully-empty nested
    spacer tables (5-10 levels deep, around nothing but a stray &nbsp;)
    the table sweep below still also removes. Applied only to
    email-sourced content — RSS feeds don't share this markup pattern."""
    if not html:
        return html or ""
    tree = HTMLParser(f"<body>{html}</body>")
    for p in tree.css("p"):
        if _is_visually_empty(p):
            p.decompose()
    # Bottom-up, to a fixed point: removing an innermost empty spacer row
    # can leave its enclosing table empty too, and removing a table can
    # leave an outer row (in a parent layout table) empty in turn — sweep
    # both together until a pass removes nothing.
    removed = True
    while removed:
        removed = False
        for tr in tree.css("tr"):
            if _is_visually_empty(tr):
                tr.decompose()
                removed = True
        for table in tree.css("table"):
            if _is_visually_empty(table):
                table.decompose()
                removed = True
    result = _body_inner_html(tree, html)
    result = re.sub(r"(?:\s*<br\s*/?>\s*){2,}", "<br>", result)
    result = re.sub(r"(?:&nbsp;\s*){3,}", " ", result)
    return result


def proxy_image_urls(html: str | None) -> str:
    """Sanitizes and rewrites every <img src> to go through /api/img — many
    sites (dapenti.com's image CDN among them) hotlink-protect on Referer,
    which breaks direct <img src> loads from our own origin. Routing through
    our server sidesteps that and avoids leaking the reader's IP/referrer to
    third-party image hosts on every article view.

    Every image after the first is also marked loading="lazy" (2026-10-27):
    opening an article otherwise fetched all of its images through the
    proxy at once, including ones far below the fold. The first is usually
    in view on open, where lazy loading would only delay it. Added after
    sanitizing, since nh3's allowlist would strip them."""
    clean = sanitize_html(html)
    if not clean:
        return clean
    tree = HTMLParser(clean)
    for i, img in enumerate(tree.css("img")):
        src = img.attributes.get("src")
        if src:
            img.attrs["src"] = f"/api/img?url={quote(src, safe='')}"
        if i > 0:
            img.attrs["loading"] = "lazy"
        width = img.attributes.get("width")
        if width and width.isdigit() and int(width) <= ICON_MAX_WIDTH:
            img.attrs["class"] = "icon"
        img.attrs["decoding"] = "async"
    return _body_inner_html(tree, clean)
