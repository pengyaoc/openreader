"""Tests for readability extraction: picking the main content block out of
a full page and discarding nav/ad/footer chrome.
"""
from pathlib import Path

from selectolax.parser import HTMLParser

from app.ingest.extract import extract_readable

FIXTURES = Path(__file__).parent / "fixtures"


def test_extract_picks_the_article_body_not_nav():
    html = (FIXTURES / "article_page.html").read_text()
    result = extract_readable(html)
    assert "first real paragraph" in result
    assert "second paragraph" in result
    assert "third paragraph" in result


def test_extract_excludes_navigation_chrome():
    html = (FIXTURES / "article_page.html").read_text()
    result = extract_readable(html)
    assert "Home" not in result
    assert "About" not in result


def test_extract_excludes_footer_and_scripts():
    html = (FIXTURES / "article_page.html").read_text()
    result = extract_readable(html)
    assert "Copyright 2026" not in result
    assert "tracking pixel junk" not in result


def test_extract_keeps_images_in_the_main_content():
    html = (FIXTURES / "article_page.html").read_text()
    result = extract_readable(html)
    assert "photo.jpg" in result


def test_extract_returns_empty_string_for_no_body():
    assert extract_readable("<html></html>") == ""


def test_extract_removes_non_article_blocks_from_a_shared_page_wrapper():
    html = """<html><body><div class="page">
      <div class="social-share"><p>Copy link to share this page with coworkers and friends.</p></div>
      <article>
        <h1>Making an old telescope useful again</h1>
        <p>We restored an old telescope with a dented mirror and a mount that had spent years in an unheated shed.</p>
        <p>First we replaced the worn gears and aligned the mirror. The
          <a href="/field-notes">field notes</a> show how each adjustment changed the image.</p>
        <figure><img src="/images/telescope.jpg" alt="The telescope after restoration"></figure>
        <h2>The first night outside</h2>
        <p>After dark, we set up on a hillside beyond the streetlights where it was easier to distinguish the faint rings of Saturn.</p>
      </article>
      <div class="related-stories"><h2>Related stories</h2>
        <p>Explore more coverage and browse our most popular newsletters this week.</p>
      </div>
      <div class="newsletter"><p>Sign up for the publisher newsletter to have our favorite headlines delivered every morning.</p></div>
    </div></body></html>"""
    result = extract_readable(html, base_url="https://example.com/science/telescope")
    assert "Copy link" not in result
    assert "Related stories" not in result
    assert "Sign up for the publisher newsletter" not in result
    assert "<h2>The first night outside</h2>" in result
    assert "the faint rings of Saturn" in result
    assert 'href="https://example.com/field-notes"' in result
    assert 'src="https://example.com/images/telescope.jpg"' in result


def test_extract_resolves_relative_image_urls_against_base_url():
    html = """
    <html><body><article>
      <p>This paragraph is long enough to be picked up by the density scorer.</p>
      <img src="/images/photo.png" alt="A photo"/>
      <p>Another sufficiently long paragraph to keep this the winning block.</p>
    </article></body></html>
    """
    result = extract_readable(html, base_url="https://blog.example.com/posts/1")
    assert 'src="https://blog.example.com/images/photo.png"' in result


def test_extract_resolves_relative_link_urls_against_base_url():
    html = """
    <html><body><article>
      <p>This paragraph is long enough to be picked up by the density scorer,
         and contains a <a href="/other-post">relative link</a> to follow.</p>
      <p>Another sufficiently long paragraph to keep this the winning block.</p>
    </article></body></html>
    """
    result = extract_readable(html, base_url="https://blog.example.com/posts/1")
    assert 'href="https://blog.example.com/other-post"' in result


def test_extract_leaves_already_absolute_urls_untouched():
    html = """
    <html><body><article>
      <p>This paragraph is long enough to be picked up by the density scorer.</p>
      <img src="https://cdn.example.com/photo.png" alt="A photo"/>
      <p>Another sufficiently long paragraph to keep this the winning block.</p>
    </article></body></html>
    """
    result = extract_readable(html, base_url="https://blog.example.com/posts/1")
    assert 'src="https://cdn.example.com/photo.png"' in result


# Shaped like a page that wraps each paragraph in its own block (The
# Verge): the heuristic alone would pick the outer wrapper, "Top stories"
# included.
_BLOCK_PER_PARAGRAPH = """<html><body><div class="page">
  <div class="lede"><p>Follow this topic for posts in your daily email digest and feed.</p></div>
  <div class="body">
    <div class="body-block"><p>Opening paragraph of the story, long enough to count as prose.</p></div>
    <div class="ad"><p>Advertiser content that sits between the story's paragraphs.</p></div>
    <div class="body-block"><p>Closing paragraph of the story, also long enough to count.</p></div>
  </div>
  <div class="top-stories"><p>Another headline from the site that is not part of this story.</p></div>
</div></body></html>"""


def test_extract_content_selector_keeps_every_match_in_order():
    result = extract_readable(_BLOCK_PER_PARAGRAPH, content_selector="div.body-block")
    assert result.index("Opening paragraph") < result.index("Closing paragraph")
    assert "Advertiser content" not in result
    assert "Another headline" not in result
    assert "daily email digest" not in result


def test_extract_content_selector_resolves_relative_urls():
    html = '<html><body><div class="b"><p>Text with <a href="/x">a link</a> and <img src="/i.png"></p></div></body></html>'
    result = extract_readable(html, base_url="https://site.example/a/b", content_selector="div.b")
    assert 'href="https://site.example/x"' in result
    assert 'src="https://site.example/i.png"' in result


def test_extract_content_selector_without_a_match_falls_back_to_general_extraction():
    html = (FIXTURES / "article_page.html").read_text()
    result = extract_readable(html, content_selector="div.no-such-class")
    assert "first real paragraph" in result


# 少数派 派早报 pages show each item's top comments, reaction counts and
# per-item comment counts as Vue widgets. Sanitized as-is they became bare
# avatar links, run-on comment text, a giant thumbs-up image and stray
# numbers glued to the TOC titles (found live 2026-12-08).
def _sspai_result() -> str:
    html = (FIXTURES / "sspai_morning_paper.html").read_text()
    return extract_readable(html, base_url="https://sspai.com/post/119311")


def test_extract_sspai_comments_become_a_quote_of_author_and_text():
    tree = HTMLParser(_sspai_result())
    assert [node.text() for node in tree.css("blockquote p strong")] == ["苍颜半夏", "我不喜欢熬夜了"]
    assert [node.text() for node in tree.css("blockquote p")] == [
        "苍颜半夏：不玩游戏的话基础功能够用",
        "我不喜欢熬夜了：还是比todesk便宜不少的 我现在的全球+单通道也要750了, UU是多通道",
    ]


def test_extract_sspai_drops_avatars_reactions_and_comment_buttons():
    result = _sspai_result()
    assert "thumbnail/!32x32r" not in result  # avatars
    assert "community/c5d7069b" not in result  # 赞 reaction image
    assert "全部讨论" not in result
    assert "/u/xuewuchen" not in result


def test_extract_sspai_toc_titles_lose_their_comment_counts():
    tree = HTMLParser(_sspai_result())
    assert [node.text() for node in tree.css("ol li")] == [
        "Google 推出 Gemini 4 Neon 模型",
        "网易 UU 远程将于 12 月推出付费会员",
    ]


def test_extract_sspai_comment_list_without_comments_leaves_nothing():
    html = (
        "<article><p>" + "正文" * 40 + "</p>"
        '<div class="comment__list"><div class="comment__list__more"><span>全部讨论 0</span></div></div>'
        "</article>"
    )
    result = extract_readable(html)
    assert "blockquote" not in result
    assert "全部讨论" not in result


def _paper(body: str) -> str:
    """An article page with enough prose around `body` for Trafilatura to
    treat it as the main content."""
    prose = (
        "<p>We measured how much text each source produced over the years and compared "
        "the totals against one another with a consistent method across every year.</p>"
    )
    return f"""<html><body><nav><a href="/">Home</a></nav><article>
      <h1>Counting the words</h1>{prose}{body}{prose}
      <p>The rest of the paper explains the method in detail and discusses what the numbers imply.</p>
    </article><footer>Copyright 2026</footer></body></html>"""


_DATA_TABLE = (
    '<table><thead><tr><th>Metric</th><th align="right">2025</th></tr></thead>'
    '<tbody><tr><td>Tokens</td><td align="right">30.61</td></tr>'
    '<tr><td colspan="2">Total</td></tr></tbody></table>'
)


def test_extract_keeps_data_table_header_alignment_and_spans():
    result = extract_readable(_paper(_DATA_TABLE))
    assert '<thead><tr><th>Metric</th><th align="right">2025</th></tr></thead>' in result
    assert '<td align="right">30.61</td>' in result
    assert '<td colspan="2">Total</td>' in result
    assert "We measured how much text" in result
    assert "Home" not in result and "Copyright" not in result


def test_extract_keeps_a_table_figure_caption_whole():
    figure = (
        f'<figure id="table-1">{_DATA_TABLE}<figcaption><strong>Table 1:</strong> Totals from '
        '<a href="/data">the dataset</a> and <a href="#notes">the notes</a>.</figcaption></figure>'
    )
    result = extract_readable(_paper(figure), base_url="https://site.example/paper")
    caption = HTMLParser(result).css_first("figure figcaption")
    assert caption is not None
    assert caption.text(deep=True) == "Table 1: Totals from the dataset and the notes."
    assert 'href="https://site.example/data"' in caption.html
    assert 'href="https://site.example/paper#notes"' in caption.html


def test_extract_script_drawn_figure_keeps_caption_and_links_to_the_original():
    figure = (
        '<figure id="figure-1"><div class="figure-plot" data-chart="totals"></div>'
        '<figcaption><strong>Figure 1:</strong> Totals by year (<a href="#table-1">Table 1</a>).</figcaption></figure>'
    )
    result = extract_readable(_paper(figure), base_url="https://site.example/paper")
    held = HTMLParser(result).css_first("figure")
    assert held is not None
    assert held.css_first("figcaption").text(deep=True) == "Figure 1: Totals by year (Table 1)."
    assert held.css_first("p a").attributes["href"] == "https://site.example/paper#figure-1"


def test_extract_leaves_nested_layout_tables_to_trafilatura():
    layout = (
        "<table><tr><td><table><tr><td>Inner layout cell with real words in it.</td></tr>"
        "<tr><td>Another inner layout cell.</td></tr></table></td></tr></table>"
    )
    result = extract_readable(_paper(layout))
    assert "openreaderblock" not in result
    assert "We measured how much text" in result


# React's streaming server render (Next.js, LessWrong): content that wasn't
# ready with the page shell arrives in a hidden <div id="S:n">, and an inline
# script swaps it in for a <template> placeholder.
_STREAMED_PAGE = """<html><body>
  <!--$--><div style="opacity:0.001;position:absolute;top:0;left:0">x</div><!--/$-->
  <div class="page"><!--$?--><template id="B:1"></template><div class="spinner"><p>Loading the post, please wait.</p></div><!--/$--></div>
  <div hidden id="S:1"><div class="post"><h1>Restoring a telescope</h1><template id="P:2"></template></div></div>
  <div hidden id="S:2"><div id="postContent">
    <p>We restored an old telescope with a dented mirror and a mount that had spent years in an unheated shed.</p>
    <p>First we replaced the worn gears and aligned the mirror, checking how each adjustment changed the image.</p>
    <!--$?--><template id="B:3"></template><!--/$-->
    <p>After dark, we set up on a hillside beyond the streetlights, where the faint rings of Saturn were easy to see.</p>
  </div></div>
  <script>$RS=function(a,b){};$RS("S:2","P:2")</script>
  <script>$RC=function(a,b){};$RC("B:1","S:1")</script>
  <div hidden id="S:3"><p>The mirror took three attempts to align, because the old screws had rusted into their mounts.</p></div>
  <script>$RC("B:3","S:3")</script>
  <div hidden><p>This paragraph was hidden by the publisher and is not part of the streamed article.</p></div>
</body></html>"""


def test_extract_puts_streamed_react_content_in_place():
    result = extract_readable(_STREAMED_PAGE)
    positions = [
        result.find(text)
        for text in ("dented mirror", "worn gears", "three attempts", "rings of Saturn")
    ]
    assert -1 not in positions
    assert positions == sorted(positions)
    assert "Loading the post" not in result
    assert "hidden by the publisher" not in result


def test_content_selector_sees_streamed_react_content_in_place():
    result = extract_readable(_STREAMED_PAGE, content_selector="#postContent")
    assert result.find("worn gears") < result.find("three attempts") < result.find("rings of Saturn")
    assert "three attempts" in result


def test_extract_keeps_an_article_inside_lesswrongs_select_to_comment_wrapper():
    html = """<html><body><div class="PostsPage-postContent"><div class="commentOnSelection"><div id="postContent">
      <p>We restored an old telescope with a dented mirror and a mount that had spent years in an unheated shed.</p>
      <p>First we replaced the worn gears and aligned the mirror, checking how each adjustment changed the image.</p>
      <p>After dark, we set up on a hillside beyond the streetlights, where the faint rings of Saturn were easy to see.</p>
    </div></div></div>
    <div class="comments-section"><div class="comment"><p>Great write-up, I have the same telescope sitting in my garage at home.</p></div></div>
    </body></html>"""
    result = extract_readable(html)
    assert "dented mirror" in result
    assert "rings of Saturn" in result
    assert "Great write-up" not in result
