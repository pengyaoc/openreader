"""Web-page connector: turns an ordinary HTML listing page — a blog index,
a news list, a memo archive — into feed entries, for sites that publish no
RSS/Atom. Pure: takes bytes, returns NormalizedEntry lists; no network.

Two modes:

- extract_candidates() auto-detects the page's repeating article links. It
  groups every same-site <a href> by a *structural signature* (its own tag
  and class plus a few ancestors', e.g. `ul.news-list > li.news-item > a`)
  and ranks the groups by size × title length. Nav, header, footer and
  sidebar chrome is stripped first, so the winning group is almost always
  the content list. When a repeating group spans multiple distinct titled
  sections on a multi-section homepage (e.g. separate news/column boxes
  sharing identical list markup), section-scoped candidates are also
  proposed with heading-anchored CSS selectors and labels. Each candidate's
  signature is itself a CSS selector, so the UI can show it, the user can
  tweak it, and it's what gets saved into feeds.yaml — later refreshes
  re-run that exact selector rather than re-guessing, which keeps a source's
  items stable as the page evolves.

- extract_with_selector() applies a (saved or user-typed) CSS selector.

Deliberately static-HTML-only (selectolax, no headless browser): pages that
render their list client-side from JSON won't yield entries. The builder
UI tells the user to try a listing sub-page instead.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urljoin, urlsplit

import msgspec
from selectolax.parser import HTMLParser, Node

from app.connectors.base import NormalizedEntry
from app.connectors.dates import parse_date
from app.connectors.encoding import decode_html
from app.ingest.dedup import canonicalize_url
from app.ingest.textutil import plain_text_excerpt

# Each scrape returns at most this many entries, newest first. Bounds the
# first refresh of a long archive page (e.g. decades of memos) to a normal
# feed's worth of items; and since the same cap applies on every refresh,
# older archive items never trickle in later — only genuinely new ones do.
MAX_ITEMS = 30

_NOISE_TAGS = ("script", "style", "noscript", "template", "nav", "header", "footer", "aside", "form")
_SELECTOR_MODE_NOISE_TAGS = ("script", "style", "noscript", "template")
_SIGNATURE_DEPTH = 3  # ancestors above the anchor included in a signature
_MIN_GROUP_SIZE = 3
_MIN_TITLE_LEN = 4
_TITLE_LEN_CAP = 60  # beyond this, longer link text stops adding to a group's score
_SUMMARY_MIN_LEN = 20
_GENERIC_LINK_TEXT = {
    "read more", "more", "continue reading", "read", "listen", "watch", "learn more",
    "next", "previous", "older posts", "newer posts", "see all", "view all", "home",
    "更多", "更 多", "查看更多", "阅读全文",
}
_CLASS_RE = re.compile(r"^[A-Za-z_][\w-]*$")
_GENERATED_CLASS_RE = re.compile(r"\d{3,}|^css-|^sc-|^jsx-")
_SASS_MODULE_RE = re.compile(r"^(?P<comp>[A-Za-z][A-Za-z0-9]*)-module-\w+-module__[\w-]+?__(?P<local>[A-Za-z][\w-]*)$")
_NEXT_MODULE_RE = re.compile(r"^(?P<comp>[A-Za-z][A-Za-z0-9]*)_(?P<local>[A-Za-z][A-Za-z0-9]*)__[\w-]{5}$")
_DISPLAY_NONE_RE = re.compile(r"(?:^|;)\s*display\s*:\s*none\b", re.IGNORECASE)
_HEADING_SELECTOR = "h1, h2, h3, h4, h5, h6"
_TITLE_CLASS_SELECTOR = '[class*="title"], [class*="Title"], [class*="headline"], [class*="Headline"]'
_SECTION_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_SECTION_HEADING_CLASS_RE = re.compile(r"(title|head|header|caption)", re.IGNORECASE)
_YEAR_LABEL_RE = re.compile(r"^(19|20)\d{2}$")
_FEED_TYPES = {"application/rss+xml", "application/atom+xml", "application/feed+json"}


class Candidate(msgspec.Struct, kw_only=True):
    selector: str
    score: float
    entries: list[NormalizedEntry]
    label: str | None = None


def _parse(html: bytes | str, content_type: str = "") -> HTMLParser:
    return HTMLParser(decode_html(html, content_type))


def _strip(tree: HTMLParser, tags: tuple[str, ...]) -> None:
    for tag in tags:
        for node in tree.css(tag):
            node.decompose()


def _text(node: Node) -> str:
    return re.sub(r"\s+", " ", node.text(deep=True, separator=" ")).strip()


def _is_hidden(node: Node) -> bool:
    if "hidden" in node.attributes:
        return True
    style = node.attributes.get("style") or ""
    return bool(style and _DISPLAY_NONE_RE.search(style))


def _visible_text(node: Node) -> str:
    """Text of `node` excluding elements hidden via `hidden` or `display:none`.
    Sites like dapenti.com place a `display:none` full-title sibling inside a
    truncated link; raw `.text(deep=True)` glues both copies together."""
    if not node.css_first("[hidden], [style]"):
        return _text(node)
    frag = HTMLParser(node.html or "")
    for el in frag.css("[hidden], [style]"):
        if _is_hidden(el):
            el.decompose()
    return _text(frag.root) if frag.root is not None else ""


def _site(host: str) -> str:
    return host.lower().removeprefix("www.")


def _same_site(a: str, b: str) -> bool:
    a, b = _site(a), _site(b)
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def _resolve_link(anchor: Node, page_url: str) -> str | None:
    """Absolute URL for an anchor if it's a plausible same-site article link,
    else None (javascript:, mailto:, off-site, or the page itself)."""
    href = (anchor.attributes.get("href") or "").strip()
    if not href or href.startswith("#"):
        return None
    url = urljoin(page_url, href)
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    page = urlsplit(page_url)
    if not _same_site(parts.hostname, page.hostname or ""):
        return None
    if canonicalize_url(url) == canonicalize_url(page_url):
        return None
    return url


def _usable_class(node: Node) -> str | None:
    for cls in (node.attributes.get("class") or "").split():
        if _CLASS_RE.match(cls) and not _GENERATED_CLASS_RE.search(cls) and "__" not in cls:
            return cls
    return None


def _css_module_filter(node: Node) -> str | None:
    """CSS-modules class names embed a build hash that changes on the site's
    next deploy (seen: `PublicationList-module-scss-module__KxYrHG__list`,
    and Next.js's `Card_title__x7Yz1`). Matching on the stable parts only
    — component and local name — keeps a saved selector working."""
    for cls in (node.attributes.get("class") or "").split():
        match = _SASS_MODULE_RE.match(cls)
        if match:
            return f'[class*="{match["comp"]}-module"][class*="__{match["local"]}"]'
        match = _NEXT_MODULE_RE.match(cls)
        if match:
            return f'[class*="{match["comp"]}_{match["local"]}__"]'
    return None


def _step(node: Node) -> str:
    cls = _usable_class(node)
    if cls:
        return f"{node.tag}.{cls}"
    return node.tag + (_css_module_filter(node) or "")


def _signature(anchor: Node) -> str:
    steps = [_step(anchor)]
    node = anchor.parent
    while node is not None and len(steps) <= _SIGNATURE_DEPTH and node.tag not in ("body", "html"):
        steps.append(_step(node))
        node = node.parent
    return " > ".join(reversed(steps))


def _expand_truncated_title(visible: str, title_attr: str) -> str:
    """When visible link text is ellipsized (`...` or `…`) and the anchor's
    `title` attribute carries the full matching title, prefer the full text."""
    title_attr = re.sub(r"\s+", " ", title_attr).strip()
    if not title_attr:
        return visible
    if not visible:
        return title_attr
    if visible.endswith("...") or visible.endswith("…"):
        prefix = visible.rstrip(".…").strip()
        if prefix and len(title_attr) > len(prefix) and title_attr.casefold().startswith(prefix.casefold()):
            return title_attr
    return visible


def _anchor_title(anchor: Node) -> str:
    """Card-style links often wrap date, category and title together; prefer
    an inner heading or title-classed element, else the visible link text with
    any <time> text removed. Ellipsized links expand from `title="..."` when
    it matches the visible prefix."""
    title_attr = anchor.attributes.get("title") or ""
    for selector in (_HEADING_SELECTOR, _TITLE_CLASS_SELECTOR):
        for inner in anchor.css(selector):
            if _is_hidden(inner):
                continue
            inner_text = _expand_truncated_title(_visible_text(inner), title_attr)
            if _is_title_like(inner_text):
                return inner_text
    text = _visible_text(anchor)
    for time_node in anchor.css("time"):
        text = text.replace(_text(time_node), "", 1)
    text = re.sub(r"\s+", " ", text).strip()
    return _expand_truncated_title(text, title_attr)


def _is_title_like(text: str) -> bool:
    return (
        len(text) >= _MIN_TITLE_LEN
        and text.lower() not in _GENERIC_LINK_TEXT
        and re.search(r"[^\W\d_]", text) is not None
    )


def _path_prefix_filter(urls: list[str]) -> str:
    """When a group mixes article links with a minority of other same-site
    links (e.g. a memo list that also holds PDF compilations under /docs/),
    returns an attribute filter like `[href*="/insights/memo/"]` narrowing
    the selector to the majority's path; '' when the group is already
    homogeneous. Numeric segments (years, months, ids) are never used —
    a `/news/2026/09/` filter would silently drop next month's items."""
    segments = [[s for s in urlsplit(u).path.split("/") if s][:-1] for u in urls]
    firsts = Counter(seg[0] for seg in segments if seg)
    if not firsts:
        return ""
    first, first_count = firsts.most_common(1)[0]
    if first_count == len(urls) or first_count / len(urls) < 0.6 or first.isdigit():
        return ""
    prefix = [first]
    seconds = Counter(seg[1] for seg in segments if seg and seg[0] == first and len(seg) > 1)
    if seconds:
        second, second_count = seconds.most_common(1)[0]
        if second_count == first_count and not second.isdigit():
            prefix.append(second)
    return f'[href*="/{"/".join(prefix)}/"]'


def _loose_date(raw: str | None) -> str | None:
    """parse_date plus tolerance for what real pages put in <time>: stray
    leading characters (seen: datetime=">2026-09-22T07:00:00Z") and
    human-formatted text like "Sep 25, 2026"."""
    if not raw:
        return None
    raw = raw.strip()
    match = re.search(r"\d", raw)
    if match and re.match(r"\d{4}-\d{2}-\d{2}", raw[match.start():]):
        return parse_date(raw[match.start():])
    parsed = parse_date(raw)
    if parsed:
        return parsed
    cleaned = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", raw).replace(",", "")
    for fmt in ("%b %d %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y", "%Y/%m/%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=UTC).isoformat()
        except ValueError:
            continue
    return None


def _entry_date(container: Node) -> str | None:
    for time_node in container.css("time"):
        parsed = _loose_date(time_node.attributes.get("datetime")) or _loose_date(_text(time_node))
        if parsed:
            return parsed
    return None


def _containers(anchors: list[Node]) -> list[Node]:
    """For each anchor, the highest ancestor that holds no other anchor of
    the group — i.e. its card / list item. That's where the item's date,
    heading and blurb live, whether they're inside the link or siblings."""
    counts: Counter[int] = Counter()
    for anchor in anchors:
        node = anchor.parent
        while node is not None:
            counts[node.mem_id] += 1
            node = node.parent
    result = []
    for anchor in anchors:
        container = anchor
        node = anchor.parent
        while node is not None and node.tag not in ("body", "html") and counts[node.mem_id] == 1:
            container = node
            node = node.parent
        result.append(container)
    return result


def _build_entries(
    pairs: list[tuple[Node, Node]],
    page_url: str,
    max_items: int | None = MAX_ITEMS,
) -> list[NormalizedEntry]:
    """pairs are (anchor, item-container). Dedups by canonical URL, then
    orders newest-first when the page provides dates, and caps."""
    entries: list[NormalizedEntry] = []
    seen: set[str] = set()
    for anchor, container in pairs:
        url = _resolve_link(anchor, page_url)
        if url is None:
            continue
        guid = canonicalize_url(url)
        if guid in seen:
            continue
        title = _anchor_title(anchor)
        if not _is_title_like(title):
            heading = container.css_first(_HEADING_SELECTOR)
            title = _visible_text(heading) if heading is not None else title
        if not _is_title_like(title):
            continue
        seen.add(guid)
        rest = _visible_text(container).replace(title, "", 1).strip()
        summary = plain_text_excerpt(rest) if len(rest) >= _SUMMARY_MIN_LEN else ""
        entries.append(
            NormalizedEntry(
                guid=guid,
                url=url,
                title=title,
                published_at=_entry_date(container),
                summary=summary,
            )
        )

    if entries and sum(1 for e in entries if e.published_at) * 2 >= len(entries):
        # Stable sort: undated items keep page order, after the dated ones.
        entries.sort(key=lambda e: e.published_at or "", reverse=True)
    return entries[:max_items] if max_items is not None else entries


def _selector_pairs(tree: HTMLParser, selector: str) -> list[tuple[Node, Node]]:
    try:
        matched = tree.css(selector)
    except Exception:  # noqa: BLE001 — selectolax raises on malformed selectors
        return []
    anchors: list[Node] = []
    explicit: dict[int, Node] = {}
    for node in matched:
        if node.tag == "a":
            anchors.append(node)
        else:
            inner = node.css_first("a[href]")
            if inner is not None:
                anchors.append(inner)
                explicit[inner.mem_id] = node
    containers = _containers(anchors)
    return [
        (a, explicit.get(a.mem_id, c)) for a, c in zip(anchors, containers)
    ]


def extract_with_selector(
    html: bytes | str,
    page_url: str,
    selector: str,
    *,
    content_type: str = "",
    max_items: int | None = MAX_ITEMS,
) -> list[NormalizedEntry]:
    """Entries for every element `selector` matches: anchors directly, or
    item containers (their first link is the entry's link). An invalid or
    non-matching selector yields []."""
    tree = _parse(html, content_type)
    _strip(tree, _SELECTOR_MODE_NOISE_TAGS)
    return _build_entries(_selector_pairs(tree, selector), page_url, max_items=max_items)


# --- section-scoped candidate discovery ------------------------------------

def _prev_element_sibling(node: Node) -> Node | None:
    sib = node.prev
    while sib is not None:
        if sib.tag and not sib.tag.startswith("-"):
            return sib
        sib = sib.prev
    return None


def _is_heading_element(node: Node) -> bool:
    if node.tag in _SECTION_HEADING_TAGS:
        return True
    cls = node.attributes.get("class") or ""
    return bool(cls and _SECTION_HEADING_CLASS_RE.search(cls))


def _section_label(heading: Node) -> str | None:
    text = _visible_text(heading)
    if not text or len(text) > 40 or _YEAR_LABEL_RE.match(text):
        return None
    if re.search(r"[^\W\d_]", text) is None:
        return None
    return text


def _safe_attr_token(value: str) -> bool:
    return bool(value) and not any(ch in value for ch in ('"', "'", "\\", "[", "]", "\n", "\r"))


def _href_matcher(href: str, peer_hrefs: list[str]) -> str | None:
    """Return a short, stable substring of `href` (like `subjectid=70` or
    `channel=tugua` or `/category/tech`) that matches `href` and none of
    `peer_hrefs`. Ignores scheme/host so http->https changes don't break it."""
    parts = urlsplit(href)
    candidates: list[str] = []
    for k, v in parse_qsl(parts.query, keep_blank_values=False):
        candidates.append(f"{k}={v}")
    if parts.path and parts.path != "/":
        if parts.query:
            candidates.append(f"{parts.path}?{parts.query}")
        candidates.append(parts.path)
    for token in candidates:
        if not _safe_attr_token(token):
            continue
        if token in href and all(token not in other for other in peer_hrefs):
            return token
    return None


def _nth_of_type_index(node: Node) -> int | None:
    parent = node.parent
    if parent is None:
        return None
    idx = 0
    for child in parent.iter(include_text=False):
        if child.tag == node.tag:
            idx += 1
        if child.mem_id == node.mem_id:
            return idx
    return None


def _stable_id(node: Node) -> str | None:
    nid = (node.attributes.get("id") or "").strip()
    if nid and _CLASS_RE.match(nid) and not _GENERATED_CLASS_RE.search(nid):
        return nid
    return None


def _section_candidates_for_selector(
    full_tree: HTMLParser,
    selector: str,
    page_url: str,
) -> list[tuple[float, str, str]]:
    """When `selector` matches links across multiple distinct titled sections
    (e.g. separate news/column boxes on a multi-section homepage), return
    (score, scoped_selector, label) for each distinct titled section."""
    anchors = [a for a, _ in _selector_pairs(full_tree, selector)]
    if len(anchors) < _MIN_GROUP_SIZE * 2:
        return []

    # Map each anchor to its enclosing titled section:
    # Pattern A: an ancestor (like <section class="side-card">) holding a heading
    #            element alongside the link list.
    # Pattern B: an ancestor (like <div class="title_down">) whose immediately
    #            preceding element sibling is a heading (<div class="title">).
    # Choose the *nearest* ancestor matching either pattern so sibling sections
    # don't collapse into a shared outer wrapper.
    sections: dict[int, tuple[str, Node, Node, str, list[Node]]] = {}
    for anchor in anchors:
        node = anchor.parent
        depth = 0
        found = None
        while node is not None and depth < 6 and node.tag not in ("body", "html"):
            prev = _prev_element_sibling(node)
            if prev is not None and _is_heading_element(prev):
                label = _section_label(prev)
                if label:
                    found = ("sibling", node, prev, label)
                    break
            heading = node.css_first("h1, h2, h3, h4, .section-title, .section-head")
            if heading is not None and heading.mem_id != node.mem_id:
                label = _section_label(heading)
                if label and node.css_first("a[href]") is not None:
                    # Only treat `node` as a wrapped section if it doesn't wrap
                    # multiple headings of the same kind (that would be the page wrapper).
                    if len(node.css(heading.tag)) == 1:
                        found = ("wrapped", node, heading, label)
                        break
            node = node.parent
            depth += 1
        if found is not None:
            kind, container, heading, label = found
            bucket = sections.get(container.mem_id)
            if bucket is None:
                sections[container.mem_id] = (kind, container, heading, label, [anchor])
            else:
                bucket[4].append(anchor)

    qualifying = [
        item for item in sections.values()
        if len({canonicalize_url(u) for a in item[4] if (u := _resolve_link(a, page_url))}) >= _MIN_GROUP_SIZE
    ]
    if len(qualifying) < 2:
        return []

    # Collect heading hrefs across sibling sections so we can pick unique tokens.
    heading_hrefs: dict[int, str] = {}
    for _kind, container, heading, _label, _members in qualifying:
        h_link = heading.css_first("a[href]")
        if h_link is not None:
            href = (h_link.attributes.get("href") or "").strip()
            if href:
                heading_hrefs[container.mem_id] = href

    # Tail of the original selector below the section container, or simply the
    # original selector's trailing steps. Using the full original `selector`
    # inside the scoped container works cleanly when the container is an
    # ancestor of the selector's root; when the container IS the selector's root
    # (e.g. `div.title_down > ul > li > a`), strip its leading step.
    parts = [p.strip() for p in selector.split(">")]

    results: list[tuple[float, str, str]] = []
    seen_labels: set[str] = set()
    for kind, container, heading, label, members in qualifying:
        if label in seen_labels:
            continue
        container_step = _step(container)
        if parts and parts[0] == container_step:
            tail = " > ".join(parts[1:])
        else:
            tail = selector

        href = heading_hrefs.get(container.mem_id)
        peer_hrefs = [h for cid, h in heading_hrefs.items() if cid != container.mem_id]
        token = _href_matcher(href, peer_hrefs) if href else None

        scoped: str | None = None
        if kind == "sibling":
            heading_step = _step(heading)
            if token:
                scoped = f'{heading_step}:has(a[href*="{token}"]) + {container_step}'
                scoped = f"{scoped} > {tail}" if parts and parts[0] == container_step else f"{scoped} {tail}"
            else:
                cid = _stable_id(container)
                if cid:
                    scoped = f"{container.tag}#{cid} > {tail}" if parts and parts[0] == container_step else f"{container.tag}#{cid} {tail}"
                else:
                    parent = container.parent
                    pid = _stable_id(parent) if parent is not None else None
                    nth = _nth_of_type_index(container)
                    if pid and nth:
                        scoped = f"{parent.tag}#{pid} > {container_step}:nth-of-type({nth})"
                        scoped = f"{scoped} > {tail}" if parts and parts[0] == container_step else f"{scoped} {tail}"
        else:  # wrapped
            cid = _stable_id(container)
            if cid:
                scoped = f"{container.tag}#{cid} > {tail}" if parts and parts[0] == container_step else f"{container.tag}#{cid} {tail}"
            elif token:
                scoped = f'{container_step}:has(a[href*="{token}"])'
                scoped = f"{scoped} > {tail}" if parts and parts[0] == container_step else f"{scoped} {tail}"
            else:
                parent = container.parent
                pid = _stable_id(parent) if parent is not None else None
                nth = _nth_of_type_index(container)
                if pid and nth:
                    scoped = f"{parent.tag}#{pid} > {container_step}:nth-of-type({nth})"
                    scoped = f"{scoped} > {tail}" if parts and parts[0] == container_step else f"{scoped} {tail}"

        if not scoped:
            continue

        unique_urls = {canonicalize_url(u) for a in members if (u := _resolve_link(a, page_url))}
        titles = [_anchor_title(a) for a in members]
        valid_titles = [t for t in titles if _is_title_like(t)]
        if not valid_titles:
            continue
        mean_len = sum(min(len(t), _TITLE_LEN_CAP) for t in valid_titles) / len(valid_titles)
        results.append((len(unique_urls) * mean_len, scoped, label))
        seen_labels.add(label)

    results.sort(key=lambda r: r[0], reverse=True)
    return results


def extract_candidates(
    html: bytes | str,
    page_url: str,
    limit: int = 3,
    *,
    content_type: str = "",
) -> list[Candidate]:
    """Best-guess repeating link groups on the page, best first. Each
    candidate's entries are produced by re-running its own selector, so
    what the preview shows is exactly what refresh will ingest."""
    tree = _parse(html, content_type)
    _strip(tree, _NOISE_TAGS)
    if tree.body is None:
        return []

    groups: dict[str, list[tuple[Node, str, str]]] = defaultdict(list)
    for anchor in tree.body.css("a[href]"):
        url = _resolve_link(anchor, page_url)
        if url is None:
            continue
        title = _anchor_title(anchor)
        if not _is_title_like(title):
            continue
        groups[_signature(anchor)].append((anchor, url, title))

    scored: list[tuple[float, str]] = []
    for signature, members in groups.items():
        unique_urls = list(dict.fromkeys(canonicalize_url(u) for _, u, _ in members))
        if len(unique_urls) < _MIN_GROUP_SIZE:
            continue
        mean_len = sum(min(len(t), _TITLE_LEN_CAP) for _, _, t in members) / len(members)
        selector = signature + _path_prefix_filter([u for _, u, _ in members])
        scored.append((len(unique_urls) * mean_len, selector))
    scored.sort(key=lambda s: s[0], reverse=True)

    candidates: list[Candidate] = []
    seen_selectors: set[str] = set()
    full_tree = _parse(html, content_type)
    _strip(full_tree, _SELECTOR_MODE_NOISE_TAGS)

    # First collect the top whole-page candidates (keeping index 0 identical to
    # classic single-list behavior), then include section-scoped candidates from
    # multi-section pages so the user can target a specific column/block.
    section_pool: list[tuple[float, str, str]] = []
    for score, selector in scored[:5]:
        entries = _build_entries(_selector_pairs(full_tree, selector), page_url)
        if len(entries) < _MIN_GROUP_SIZE:
            continue
        if selector not in seen_selectors and len(candidates) < limit:
            candidates.append(Candidate(selector=selector, score=score, entries=entries))
            seen_selectors.add(selector)
        if limit > 1:
            section_pool.extend(_section_candidates_for_selector(full_tree, selector, page_url))

    if limit > 1 and section_pool:
        section_pool.sort(key=lambda s: s[0], reverse=True)
        # Keep the top whole-page candidate at index 0, then fill remaining
        # slots with distinct section-scoped candidates (prioritizing named
        # sections over lower-ranked unlabelled whole-page groups).
        base = candidates[:1]
        extras = candidates[1:]
        final: list[Candidate] = list(base)
        used_selectors = {c.selector for c in final}
        used_labels: set[str] = set()
        for score, sec_selector, label in section_pool:
            if len(final) >= limit:
                break
            if sec_selector in used_selectors or label in used_labels:
                continue
            entries = _build_entries(_selector_pairs(full_tree, sec_selector), page_url)
            if len(entries) < _MIN_GROUP_SIZE:
                continue
            final.append(Candidate(selector=sec_selector, score=score, entries=entries, label=label))
            used_selectors.add(sec_selector)
            used_labels.add(label)
        for c in extras:
            if len(final) >= limit:
                break
            if c.selector not in used_selectors:
                final.append(c)
                used_selectors.add(c.selector)
        return final

    return candidates


def find_feed_links(html: bytes | str, page_url: str, *, content_type: str = "") -> list[str]:
    """RSS/Atom/JSON feeds the page advertises via <link rel="alternate">
    — if there is one, subscribing to it beats scraping."""
    tree = _parse(html, content_type)
    links: list[str] = []
    for link in tree.css("link[href]"):
        rel = (link.attributes.get("rel") or "").lower().split()
        kind = (link.attributes.get("type") or "").lower().strip()
        if "alternate" in rel and kind in _FEED_TYPES:
            url = urljoin(page_url, link.attributes["href"])
            if url not in links:
                links.append(url)
    return links


def page_title(html: bytes | str, *, content_type: str = "") -> str:
    tree = _parse(html, content_type)
    og = tree.css_first('meta[property="og:site_name"]')
    title = tree.css_first("title")
    if title is not None and _text(title):
        return _text(title)
    return (og.attributes.get("content") or "").strip() if og is not None else ""
