"""Article chat: multi-turn questions about one article, answered by the
`claude` CLI on the owner's subscription. Design:
docs/superpowers/specs/2026-11-07-article-chat-design.md.

The CLI keeps the conversation. The first turn starts a session with
--session-id <uuid> and sends the article plus the question; later turns
--resume <uuid> and send only the question. SQLite (store.chat_*) keeps a
display copy and is the source of truth: when the CLI's session file is
gone, or a turn failed after the CLI may already have recorded it, the
next turn starts a fresh session seeded from that copy ("reseed").

Unlike Summarize, chat must NOT pass --no-session-persistence. The
subprocess always runs in one fixed cwd, because the CLI files sessions
under ~/.claude/projects/<encoded cwd>/ and --resume only looks there.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time
import uuid
from collections.abc import Callable

import nh3

from app import store
from app.claude_cli import (
    BASE_FLAGS,
    STREAM_FLAGS,
    ClaudeError,
    Runner,
    SessionMissingError,
    default_runner,
    run_structured,
    stream_html,
)
from app.ingest.textutil import reading_text
from app.tavily_mcp import MCP_TOOL_NAME, tavily_mcp_config

CHAT_SYSTEM_PROMPT = """You are answering questions about one article for a personal RSS reader.
The article text is given in the first message. Answer from the article
first. For material drawn from general knowledge, finish the article-based
part, then write one separate section starting with
<section class="beyond"><h4>Beyond the article</h4>. Put the outside context
in paragraphs or lists inside that section and close it with </section>.
If only outside context can answer the question, start with that section.
Use the section only for material the article doesn't contain. If general
knowledge contradicts the article, say so explicitly. Never invent quotes
or figures and attribute them to the article. Keep answers short and
conversational unless the question asks for depth. Write HTML using only:
p, br, b, strong, i, em, ul, ol, li, blockquote, section and h4."""

CHAT_WEB_SEARCH_ADDENDUM = """You also have the `web_search` tool to search the open internet. Use it when
the user asks you to look something up, or when answering well requires
up-to-date facts, verification, or external details not in the article. Do not
search when the article itself already answers the question. If you decide to
search, call `web_search` before writing any HTML response (no filler text
before tool calls). Put anything learned from web search inside the
<section class="beyond"><h4>Beyond the article</h4>...</section> block
(never mix web facts into the article-based part), and cite web sources inline
with <a href="https://...">Source name</a> links using only URLs returned by
`web_search`. Never invent URLs. You may also use the `a` tag with `href` for
those source links."""

CHAT_JSON_SCHEMA = {
    "type": "object",
    "properties": {"answer_html": {"type": "string"}},
    "required": ["answer_html"],
}

_CHAT_TAGS = {"p", "br", "b", "strong", "i", "em", "ul", "ol", "li", "blockquote", "section", "h4", "a"}


def build_chat_command(
    session_id: str,
    resume: bool,
    model: str = "sonnet",
    *,
    streaming: bool = False,
    mcp_config: str | None = None,
) -> list[str]:
    if streaming:
        format_instruction = "Output only HTML. Complete each paragraph or list item before starting the next."
        flags = STREAM_FLAGS
    else:
        format_instruction = "Output must match the provided JSON schema."
        flags = [*BASE_FLAGS, "--json-schema", json.dumps(CHAT_JSON_SCHEMA)]
    prompt_parts = [CHAT_SYSTEM_PROMPT]
    if mcp_config:
        prompt_parts.append(CHAT_WEB_SEARCH_ADDENDUM)
    prompt_parts.append(format_instruction)
    cmd = [
        "claude",
        "-p",
        "--resume" if resume else "--session-id",
        session_id,
        "--model",
        model,
        "--system-prompt",
        "\n".join(prompt_parts),
        *flags,
    ]
    if mcp_config:
        cmd.extend(["--mcp-config", mcp_config, "--allowedTools", MCP_TOOL_NAME])
    return cmd


def _article_block(article_text: str) -> str:
    return f"Article text ({len(article_text.split())} words):\n\n{article_text}"


def build_first_prompt(article_text: str, question: str) -> str:
    return f"{_article_block(article_text)}\n\nQuestion: {question}"


def build_reseed_prompt(article_text: str, history: list[dict], question: str) -> str:
    lines = []
    for message in history:
        if message["role"] == "user":
            lines.append(f"User: {message['body']}")
        else:
            lines.append(f"Assistant: {reading_text(message['body'])}")
    transcript = "\n".join(lines)
    return f"{_article_block(article_text)}\n\nEarlier conversation:\n{transcript}\n\nNew question: {question}"


def sanitize_chat_html(html: str) -> str:
    """Keep article context markup, safe http(s) citation links, and the older
    paragraph treatment."""
    return nh3.clean(
        html or "",
        tags=_CHAT_TAGS,
        attributes={"a": {"href"}},
        url_schemes={"http", "https"},
        url_relative="deny",
        set_tag_attribute_values={"a": {"target": "_blank"}},
        allowed_classes={"p": {"beyond"}, "section": {"beyond"}},
    )


def chat_turn(
    conn: sqlite3.Connection,
    user_id: int,
    article_id: int,
    content_html: str,
    question: str,
    cwd: str,
    timeout: float,
    runner: Runner = default_runner,
    new_id: Callable[[], str] = lambda: str(uuid.uuid4()),
    *,
    publish: Callable[[str], None] | None = None,
    tavily_api_key: str | None = None,
    on_status: Callable[[str | None], None] | None = None,
) -> list[dict]:
    """Asks one question and returns the two saved messages (user,
    assistant). Raises ClaudeError on failure; nothing is saved then."""
    session = store.get_chat_session(conn, user_id, article_id)
    history = store.get_chat_messages(conn, user_id, article_id)
    article_text = reading_text(content_html)
    deadline = time.monotonic() + timeout

    with contextlib.ExitStack() as stack:
        mcp_config = stack.enter_context(tavily_mcp_config(tavily_api_key)) if tavily_api_key else None

        def ask(session_id: str, resume: bool, stdin_text: str) -> str:
            cmd = build_chat_command(
                session_id, resume=resume, streaming=publish is not None, mcp_config=mcp_config
            )
            if publish is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ClaudeError(f"claude timed out after {timeout:.0f}s")
                if on_status is not None:
                    return stream_html(
                        cmd, stdin_text, remaining, cwd, sanitize_chat_html, publish, on_status=on_status
                    )
                return stream_html(cmd, stdin_text, remaining, cwd, sanitize_chat_html, publish)
            return run_structured(cmd, stdin_text, timeout, cwd, runner, key="answer_html")

        def start_new(prompt: str) -> tuple[str, str]:
            # A fresh UUID every time: a failed first turn may have left a
            # session file behind, and reusing its id would be refused.
            session_id = new_id()
            return session_id, ask(session_id, False, prompt)

        if session and not session["needs_reseed"]:
            try:
                session_id = session["session_id"]
                answer = ask(session_id, True, question)
            except SessionMissingError:
                if publish is not None:
                    publish("")
                if on_status is not None:
                    on_status(None)
                session_id, answer = start_new(build_reseed_prompt(article_text, history, question))
            except ClaudeError:
                store.mark_chat_needs_reseed(conn, user_id, article_id)
                raise
        elif history:
            session_id, answer = start_new(build_reseed_prompt(article_text, history, question))
        else:
            session_id, answer = start_new(build_first_prompt(article_text, question))

    try:
        return store.save_chat_turn(
            conn, user_id, article_id, session_id, question, sanitize_chat_html(answer)
        )
    except sqlite3.Error as exc:
        # The CLI has this turn but SQLite doesn't: never resume a session
        # holding a turn the user can't see. (A first turn has no row to
        # mark; its next attempt mints a new session anyway.)
        conn.rollback()
        store.mark_chat_needs_reseed(conn, user_id, article_id)
        raise ClaudeError(f"could not save the answer: {exc}") from exc
