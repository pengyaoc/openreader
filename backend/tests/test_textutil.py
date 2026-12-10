"""Tests for HTML-to-plain-text excerpting and sanitization."""
from app.ingest.textutil import (
    plain_text_excerpt,
    reading_text,
    proxy_image_urls,
    sanitize_html,
    tighten_newsletter_whitespace,
)


def test_reading_text_keeps_headings_and_text_blocks_in_order_once():
    html = (
        "<h2>Points to consider</h2><p>Before the list.</p>"
        "<ol><li><p>A <b>single</b> item.</p><ul><li>Nested item.</li></ul></li></ol>"
        "<figure><img src='chart.png'><figcaption>Chart caption.</figcaption></figure>"
        "<table><tr><th>Year</th><td>2026</td></tr></table>"
        "<p>After the list.</p><pre>if ready:<br>    open()</pre><script>ignore()</script><p>End.</p>"
    )
    assert reading_text(html).splitlines() == [
        "Points to consider", "Before the list.", "A single item.", "Nested item.",
        "Chart caption.", "Year", "2026", "After the list.",
        "if ready:", "    open()", "End.",
    ]


def test_plain_text_excerpt_strips_tags():
    html = "<p>First paragraph with a <a href='x'>link</a> in it.</p><p>More text here.</p>"
    result = plain_text_excerpt(html, limit=300)
    assert "<" not in result
    assert "First paragraph" in result
    assert "More text here." in result


def test_plain_text_excerpt_truncates_to_limit():
    html = "<p>" + ("word " * 200) + "</p>"
    result = plain_text_excerpt(html, limit=50)
    assert len(result) <= 50


def test_plain_text_excerpt_handles_empty_input():
    assert plain_text_excerpt("", limit=300) == ""
    assert plain_text_excerpt(None, limit=300) == ""


def test_plain_text_excerpt_drops_hnrss_style_link_boilerplate():
    # hnrss.org (and similar auto-generated feeds) emit a description that's
    # pure link/metadata echo, not a real summary — that's not useful as a
    # subtitle telling the reader whether the article is worth opening.
    html = (
        "<p>Article URL: <a href='https://x.com/a'>https://x.com/a</a></p>"
        "<p>Comments URL: <a href='https://news.ycombinator.com/item?id=1'>"
        "https://news.ycombinator.com/item?id=1</a></p>"
        "<p>Points: 176</p><p># Comments: 19</p>"
    )
    result = plain_text_excerpt(html, limit=300)
    assert result == ""


def test_plain_text_excerpt_keeps_real_prose_and_drops_boilerplate_lines():
    html = (
        "<p>Article URL: <a href='https://x.com/a'>https://x.com/a</a></p>"
        "<p>Hey HN, we previously released Cactus Needle and have now added "
        "structured extraction for phones and robots.</p>"
        "<p>Comments URL: <a href='https://news.ycombinator.com/item?id=1'>"
        "https://news.ycombinator.com/item?id=1</a></p>"
        "<p>Points: 42</p>"
    )
    result = plain_text_excerpt(html, limit=300)
    assert "Article URL" not in result
    assert "Comments URL" not in result
    assert "Points:" not in result
    assert "structured extraction for phones and robots" in result


def test_sanitize_html_strips_script_tags():
    html = "<p>Safe text</p><script>alert('xss')</script>"
    result = sanitize_html(html)
    assert "<script>" not in result
    assert "Safe text" in result


def test_sanitize_html_strips_event_handlers():
    html = "<img src='x.png' onerror='alert(1)'>"
    result = sanitize_html(html)
    assert "onerror" not in result


def test_sanitize_html_keeps_safe_formatting_tags():
    html = "<p>Hello <b>world</b> and <a href='https://x.com'>a link</a></p>"
    result = sanitize_html(html)
    assert "<b>world</b>" in result
    assert 'href="https://x.com"' in result


def test_sanitize_html_forces_links_to_open_in_a_new_tab():
    # Every link inside article/newsletter/generated content is untrusted,
    # third-party content — it must never navigate the reader away from
    # the app in the same tab.
    html = "<p><a href='https://x.com'>a link</a></p>"
    result = sanitize_html(html)
    assert 'target="_blank"' in result
    assert "noopener" in result


def test_sanitize_html_forces_new_tab_even_if_source_html_set_a_different_target():
    html = "<a href='https://x.com' target='_self'>link</a>"
    result = sanitize_html(html)
    assert 'target="_blank"' in result
    assert "_self" not in result


def test_proxy_image_urls_rewrites_src_through_the_image_proxy():
    html = '<p>text</p><img src="https://cdn.example.com/a.jpg" alt="x">'
    result = proxy_image_urls(html)
    assert 'src="/api/img?url=https%3A%2F%2Fcdn.example.com%2Fa.jpg"' in result
    assert 'alt="x"' in result


def test_proxy_image_urls_leaves_non_image_content_untouched():
    html = "<p>Hello <b>world</b></p>"
    assert proxy_image_urls(html) == sanitize_html(html)


def test_proxy_image_urls_handles_multiple_images():
    html = '<img src="https://a.com/1.jpg"><img src="https://b.com/2.jpg">'
    result = proxy_image_urls(html)
    assert result.count("/api/img?url=") == 2


def test_proxy_image_urls_ignores_images_with_no_src():
    html = "<img>"
    result = proxy_image_urls(html)
    assert "/api/img" not in result


def test_tighten_newsletter_whitespace_handles_empty_input():
    assert tighten_newsletter_whitespace("") == ""
    assert tighten_newsletter_whitespace(None) == ""


def test_tighten_newsletter_whitespace_removes_empty_spacer_paragraphs():
    html = "<p>Real content.</p><p>&nbsp;</p><p> </p><p>More content.</p>"
    result = tighten_newsletter_whitespace(html)
    assert result.count("<p>") == 2
    assert "Real content." in result
    assert "More content." in result


def test_tighten_newsletter_whitespace_collapses_consecutive_br_tags():
    html = "<p>Line one.</p><br><br><br><br><p>Line two.</p>"
    result = tighten_newsletter_whitespace(html)
    assert result.count("<br") == 1


def test_tighten_newsletter_whitespace_collapses_nbsp_runs():
    html = "<p>Preview text" + "&nbsp;" * 20 + "hidden padding</p>"
    result = tighten_newsletter_whitespace(html)
    assert "&nbsp;&nbsp;&nbsp;" not in result


def test_tighten_newsletter_whitespace_removes_fully_empty_spacer_tables():
    # Email builders nest several table/tr/td levels deep around nothing
    # but a stray &nbsp; purely to control vertical spacing in old email
    # clients — each level becomes its own block box once the reader's
    # CSS makes tables scrollable.
    html = (
        "<p>Before.</p>"
        "<table><tbody><tr><td><table><tbody><tr><td>&nbsp;</td></tr>"
        "</tbody></table></td></tr></tbody></table>"
        "<p>After.</p>"
    )
    result = tighten_newsletter_whitespace(html)
    assert "<table" not in result
    assert "Before." in result
    assert "After." in result


def test_tighten_newsletter_whitespace_removes_empty_spacer_rows_within_a_real_table():
    # Found live, 2026-08-13, on a WSJ newsletter article: 81 of 179 <tr>
    # elements were pure `<tr><td> </td></tr>` spacer rows interleaved
    # with real content rows in the *same* table — the whole-table-empty
    # check alone never catches these, since the table has real content
    # elsewhere. Each spacer <tr> rendered as its own blank line.
    html = (
        "<table><tbody>"
        "<tr><td> </td></tr>"
        "<tr><td><h4>Headline one.</h4></td></tr>"
        "<tr><td> </td></tr>"
        "<tr><td><p>Body paragraph.</p></td></tr>"
        "<tr><td> </td></tr>"
        "</tbody></table>"
    )
    result = tighten_newsletter_whitespace(html)
    assert result.count("<tr>") == 2
    assert "Headline one." in result
    assert "Body paragraph." in result


def test_tighten_newsletter_whitespace_keeps_a_table_with_only_real_rows_intact():
    html = "<table><tbody><tr><td>A</td></tr><tr><td>B</td></tr></tbody></table>"
    result = tighten_newsletter_whitespace(html)
    assert result.count("<tr>") == 2
    assert "<table" in result


def test_proxy_image_urls_lazy_loads_every_image_but_the_first():
    result = proxy_image_urls('<p><img src="https://x/a.jpg"><img src="https://x/b.jpg"></p>')
    first, second = result.split("<img")[1:]
    assert 'loading="lazy"' not in first
    assert 'loading="lazy"' in second
    assert result.count('decoding="async"') == 2


# --- Presentation that lived only in inline CSS (stripped by sanitizing) ---


def test_sanitize_html_drops_elements_hidden_by_inline_style():
    # Email preheaders and dark-mode image swaps are hidden with inline
    # CSS; once sanitizing strips `style`, they'd otherwise surface.
    html = (
        '<div style="display:none;max-height:0">Inbox preview text</div>'
        '<span style="DISPLAY: NONE !important">dark logo</span>'
        '<div style="visibility:hidden">ghost</div>'
        '<div style="mso-hide:all">outlook only</div>'
        '<div style="max-height:0;overflow:hidden">collapsed</div>'
        '<div style="opacity:0">invisible</div>'
        '<div hidden>hidden attr</div>'
        "<p>Real content</p>"
    )
    result = sanitize_html(html)
    assert "Real content" in result
    for gone in ("Inbox preview", "dark logo", "ghost", "outlook only", "collapsed", "invisible", "hidden attr"):
        assert gone not in result


def test_sanitize_html_keeps_layout_styles_that_do_not_hide_content():
    html = '<td style="font-size:0;line-height:0"><p>kept</p></td><div style="display:block">also kept</div>'
    result = sanitize_html(html)
    assert "kept" in result and "also kept" in result


def test_sanitize_html_keeps_the_email_declared_image_width():
    result = sanitize_html('<img src="https://x/logo.png" width="184" style="max-height:16px;height:auto">')
    assert 'width="184"' in result


def test_sanitize_html_takes_image_width_from_inline_style_px():
    result = sanitize_html('<img src="https://x/a.png" style="max-width:120px;max-height:24px">')
    assert 'width="120"' in result


def test_sanitize_html_ignores_percent_and_auto_widths():
    result = sanitize_html('<img src="https://x/a.png" width="100%" style="width:100%">')
    assert "width=" not in result


def test_sanitize_html_drops_tracking_pixels():
    html = '<p>hi</p><img src="https://trk.example.com/o.gif" width="1" height="1">'
    assert "<img" not in sanitize_html(html)


def test_proxy_image_urls_marks_small_images_as_inline_icons():
    result = proxy_image_urls(
        '<a href="https://x">View <img src="https://x/arrow.png" width="16"></a>'
        '<img src="https://x/photo.jpg" width="600">'
    )
    icon, photo = result.split("<img")[1:]
    assert 'class="icon"' in icon
    assert 'class="icon"' not in photo


def test_sanitize_html_on_a_full_email_document_leaks_no_body_attributes():
    html = (
        '<html><head><style>.x{}</style></head>'
        '<body style="background-color:#f4f4f4">Tom &amp; Jerry <p style="color:red">Hi</p></body></html>'
    )
    result = sanitize_html(html)
    assert "background-color" not in result
    assert "Tom &amp; Jerry" in result and "<p>Hi</p>" in result


_TWEET = (
    '<div class="twitter-embed" data-attrs="{&quot;url&quot;:&quot;https://x.com/a/status/1&quot;,'
    '&quot;full_text&quot;:&quot;<span class=\\&quot;tweet-fake-link\\&quot;>@b</span> hi there&quot;,'
    '&quot;username&quot;:&quot;a&quot;,&quot;name&quot;:&quot;Ann&quot;}" '
    'data-component-name="Twitter2ToDOM"></div><p>after</p>'
)


def test_substack_tweet_embed_becomes_quote():
    out = sanitize_html(_TWEET)
    assert "data-component-name" not in out and "&quot;" not in out
    assert "<blockquote><p><span>@b</span> hi there</p>" in out
    assert 'href="https://x.com/a/status/1"' in out and "Ann (@a)" in out
    assert out.endswith("<p>after</p>")


def test_substack_post_embed_becomes_quote_with_linked_title():
    html = (
        '<div class="embedded-post-wrap" data-attrs="{}"><a class="embedded-post" href="https://p.test/x">'
        '<div class="embedded-post-header"><img src="https://p.test/logo.png">'
        '<span class="embedded-post-publication-name">Pub</span></div>'
        '<div class="embedded-post-title-wrapper"><div class="embedded-post-title">Title</div></div>'
        '<div class="embedded-post-body">Teaser…</div>'
        '<div class="embedded-post-cta-wrapper"><span class="embedded-post-cta">Read more</span></div>'
        '<div class="embedded-post-meta">3 days ago · 87 likes</div></a></div>'
    )
    out = sanitize_html(html)
    assert "Read more" not in out and "<img" not in out
    assert '<strong><a href="https://p.test/x"' in out and ">Title</a></strong>" in out
    assert "<p>Teaser…</p>" in out and "<em>Pub · 3 days ago · 87 likes</em>" in out


def test_youtube_iframe_becomes_thumbnail_link():
    out = sanitize_html('<iframe src="https://www.youtube-nocookie.com/embed/DEy6EuZp9IY?rel=0"></iframe>')
    assert 'href="https://www.youtube.com/watch?v=DEy6EuZp9IY"' in out
    assert "i.ytimg.com/vi/DEy6EuZp9IY/hqdefault.jpg" in out


def test_wordpress_emoji_image_becomes_inline_unicode_text():
    # WordPress replaces Unicode emoji in RSS feeds with 72x72 wp-smiley PNGs
    # styled `height: 1em` — once style/class are stripped they blew up into
    # block figures (found live on 爱范儿 早报, 2026-12-05).
    html = (
        '<p><img src="https://s.w.org/images/core/emoji/17.0.2/72x72/1f517.png" '
        'alt="🔗" class="wp-smiley" style="height: 1em; max-height: 1em;" /> '
        '相关阅读：<a href="https://example.com">link</a></p>'
    )
    out = proxy_image_urls(html)
    assert "<img" not in out
    assert "/api/img" not in out
    assert "<p>🔗 相关阅读：" in out


def test_wordpress_emoji_in_spaced_span_preserves_gap():
    html = (
        '<p><span style="display: inline-block; width: 30px; margin-right: 6px;">'
        '<img src="https://s.w.org/images/core/emoji/17.0.2/72x72/1f510.png" '
        'alt="🔐" class="wp-smiley" style="height: 1em; max-height: 1em;" />'
        '</span>苹果、OpenAI 等八家科技巨头</p>'
    )
    out = proxy_image_urls(html)
    assert out == "<p>🔐 苹果、OpenAI 等八家科技巨头</p>"


def test_twemoji_cdn_image_becomes_inline_text():
    html = '<p>Launch <img src="https://cdn.jsdelivr.net/gh/twitter/twemoji@14/assets/svg/1f680.svg" alt="🚀">!</p>'
    assert sanitize_html(html) == "<p>Launch 🚀!</p>"


def test_custom_shortcode_emoji_stays_an_inline_icon():
    # Custom Slack/Mastodon emoji (`:blobcat:`) should not degrade to literal
    # shortcode text; its `height: 1em` keeps it inline as `.icon` instead.
    html = (
        '<p>Nice <img class="emoji" src="https://mastodon.example/custom/blob.png" '
        'alt=":blobcat:" style="height: 1em; max-height: 1em;"></p>'
    )
    out = proxy_image_urls(html)
    assert "<img" in out
    assert 'class="icon"' in out
    assert 'width="20"' in out


def test_height_only_small_icon_becomes_inline_icon():
    html = '<p>Note <img src="https://x/badge.png" height="16"> here</p>'
    out = proxy_image_urls(html)
    assert 'class="icon"' in out
    assert 'width="16"' in out


def test_emoji_class_with_prose_alt_is_not_turned_into_text():
    html = '<p><img class="emoji" src="https://x/photo.jpg" alt="happy dog"></p>'
    out = sanitize_html(html)
    assert "<img" in out
