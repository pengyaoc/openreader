"""Tests for HTML byte decoding (BOM, Content-Type charset, <meta charset>,
and WHATWG legacy charset aliases such as gb2312 -> gb18030)."""
from app.connectors.encoding import decode_html, detect_html_charset


def test_defaults_to_utf8_when_no_charset_declared():
    raw = "<html><body><p>Hello 世界</p></body></html>".encode("utf-8")
    assert detect_html_charset(raw) == "utf-8"
    assert "Hello 世界" in decode_html(raw)


def test_honors_http_content_type_charset_and_maps_gb2312_to_gb18030():
    # Smart quotes + em-dash + Chinese characters: gb18030 superset decodes cleanly.
    text = "<html><title>喷嚏图卦——“测试”</title></html>"
    raw = text.encode("gb18030")
    assert detect_html_charset(raw, "text/html; Charset=gb2312") == "gb18030"
    assert decode_html(raw, "text/html; Charset=gb2312") == text


def test_sniffs_meta_http_equiv_charset_when_header_omits_it():
    text = (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=gb2312">'
        "<title>喷嚏网</title></head><body>【喷嚏图卦20261212】内容</body></html>"
    )
    raw = text.encode("gb18030")
    assert detect_html_charset(raw, "text/html") == "gb18030"
    decoded = decode_html(raw, "text/html")
    assert "【喷嚏图卦20261212】内容" in decoded
    assert "\ufffd" not in decoded


def test_sniffs_html5_meta_charset():
    text = '<html><head><meta charset="gbk"></head><body>中文标题</body></html>'
    raw = text.encode("gb18030")
    assert detect_html_charset(raw) == "gb18030"
    assert "中文标题" in decode_html(raw)


def test_utf8_bom_takes_precedence():
    raw = b"\xef\xbb\xbf" + '<meta charset="gb2312"><p>UTF-8 文本</p>'.encode("utf-8")
    assert detect_html_charset(raw, "text/html; charset=gb2312") == "utf-8-sig"
    assert decode_html(raw).startswith("<meta")
    assert "UTF-8 文本" in decode_html(raw)


def test_unknown_charset_falls_back_to_utf8():
    raw = "<p>Fallback text</p>".encode("utf-8")
    assert detect_html_charset(raw, "text/html; charset=not-a-real-encoding") == "utf-8"
    assert decode_html(raw, "text/html; charset=not-a-real-encoding") == "<p>Fallback text</p>"
