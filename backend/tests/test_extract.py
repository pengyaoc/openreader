"""Tests for readability extraction: picking the main content block out of
a full page and discarding nav/ad/footer chrome.
"""
from pathlib import Path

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


def test_extract_content_selector_without_a_match_falls_back_to_the_heuristic():
    html = (FIXTURES / "article_page.html").read_text()
    result = extract_readable(html, content_selector="div.no-such-class")
    assert "first real paragraph" in result
