"""HTML byte decoding: honors BOM, HTTP Content-Type charset, and HTML
<meta charset> / <meta http-equiv="Content-Type"> declarations instead of
assuming UTF-8. Legacy CJK/Western aliases are mapped per the WHATWG Encoding
Standard (e.g. gb2312/gbk -> gb18030) so pages like dapenti.com decode cleanly
without replacement characters.
"""
from __future__ import annotations

import codecs
import re

_HEADER_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([A-Za-z0-9_.:-]+)", re.IGNORECASE)
_META_CHARSET_RE = re.compile(
    rb"<meta\b[^>]{0,256}?\bcharset\s*=\s*[\"']?\s*([A-Za-z0-9_.:-]+)",
    re.IGNORECASE,
)
_SNIFF_BYTES = 4096

# WHATWG Encoding Standard legacy supersets: sites declaring gb2312 routinely
# emit GBK/GB18030 characters (smart quotes, newer CJK, punctuation) that strict
# gb2312 decoding turns into U+FFFD.
_ALIASES = {
    "gb2312": "gb18030",
    "gb_2312": "gb18030",
    "gb_2312-80": "gb18030",
    "csgb2312": "gb18030",
    "gbk": "gb18030",
    "x-gbk": "gb18030",
    "chinese": "gb18030",
    "iso-8859-1": "cp1252",
    "latin1": "cp1252",
    "latin-1": "cp1252",
    "big5": "big5hkscs",
    "csbig5": "big5hkscs",
}


def _normalize_charset(name: str | None) -> str | None:
    if not name:
        return None
    cleaned = name.strip().strip("\"'").lower()
    if not cleaned:
        return None
    cleaned = _ALIASES.get(cleaned, cleaned)
    try:
        codecs.lookup(cleaned)
    except LookupError:
        return None
    return cleaned


def detect_html_charset(raw: bytes, content_type: str = "") -> str:
    """Return a valid Python codec name for `raw` HTML bytes."""
    if raw.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"

    if content_type:
        match = _HEADER_CHARSET_RE.search(content_type)
        if match:
            codec = _normalize_charset(match.group(1))
            if codec:
                return codec

    meta_match = _META_CHARSET_RE.search(raw[:_SNIFF_BYTES])
    if meta_match:
        codec = _normalize_charset(meta_match.group(1).decode("ascii", errors="ignore"))
        if codec:
            return codec

    return "utf-8"


def decode_html(raw: bytes | str, content_type: str = "") -> str:
    """Decode HTML bytes using BOM, Content-Type charset, or <meta charset>."""
    if isinstance(raw, str):
        return raw
    return raw.decode(detect_html_charset(raw, content_type), errors="replace")
