import asyncio
import json
import logging
import re
import sqlite3
import threading

from collections.abc import Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from app import store
from app.api._common import AnonymousUserError, current_user_id, require_user_id
from app.db import run_off_thread
from app.ingest.hydrate import hydrate_article
from app.ingest.textutil import plain_text_excerpt
from app.chat import chat_turn
from app.claude_cli import CLAUDE_SLOT, DEADLINE_S, ClaudeError
from app.summarize import summarize_text, summarize_stream


async def llm_status(request: Request) -> JSONResponse:
    """Whether the reader's one LLM feature (Summarize) is usable —
    read by the frontend to hide the button entirely rather than showing
    one that would just 404 on click."""
    return JSONResponse({"enabled": request.app.state.config.llm.enabled})


def _parse_int(raw: str | None, default: int, *, minimum: int, maximum: int | None = None) -> int:
    """Defensive int() for query params — a bare int() cast 500s on
    ?limit=abc and happily honors ?limit=999999, letting a client force an
    unbounded scan. Falls back to `default` on anything unparseable rather
    than erroring, and clamps into [minimum, maximum]."""
    try:
        value = int(raw) if raw is not None else default
    except ValueError:
        value = default
    value = max(value, minimum)
    if maximum is not None:
        value = min(value, maximum)
    return value


async def list_articles(request: Request) -> JSONResponse:
    view = request.query_params.get("view", "all")
    source_id = request.query_params.get("source_id")
    folder = request.query_params.get("folder")
    limit = _parse_int(request.query_params.get("limit"), 50, minimum=1, maximum=200)
    offset = _parse_int(request.query_params.get("offset"), 0, minimum=0)

    # Off the event loop: this is one of the handlers the frontend fires in
    # parallel on every cold open (App.tsx), alongside /api/sources and
    # /api/me. Called inline (as it was before), sqlite3's blocking calls
    # serialize those four requests on uvicorn's single event loop even
    # though the browser fired them concurrently — see docs/WORKLOG.md.
    articles = await run_off_thread(
        request.app.state.db_path,
        store.list_articles,
        current_user_id(request),
        view=view,
        source_id=int(source_id) if source_id else None,
        folder=folder,
        limit=limit,
        offset=offset,
    )
    return JSONResponse(articles)


def _refresh_hydration_fields(conn: sqlite3.Connection, article: dict, result: dict) -> None:
    """Folds a hydrate_article result back into `article`. hydrate_article
    may have just updated the full-text-derived feed subtitle as well as
    hydration state, so those are re-read for DB truth."""
    if result["content_html"]:
        article["content_html"] = result["content_html"]
    row = conn.execute(
        "SELECT excerpt, hydrated_at, hydrate_failed_at FROM articles WHERE id = ?", (article["id"],)
    ).fetchone()
    article["excerpt"], article["hydrated_at"], article["hydrate_failed_at"] = row


def _load_article(conn: sqlite3.Connection, user_id: int | None, article_id: int, config) -> dict | None:
    article = store.get_article(conn, user_id, article_id)
    if article is None:
        return None

    # An anonymous article open is read-only and must never trigger a
    # full-text network fetch or database write. Signed-in readers retain
    # the existing fallback for items missed by refresh-time hydration.
    # hydrate_article would return immediately for an article already
    # hydrated (or already failed) — the usual case once refresh-time
    # hydration has run — so skip the worker thread and its fresh
    # connection rather than paying for a no-op.
    settled = article["hydrated_at"] is not None or article["hydrate_failed_at"] is not None
    if user_id is not None and article["origin"] == "feed" and not settled:
        row = conn.execute(
            "SELECT key FROM sources WHERE id = ?", (article["source_id"],)
        ).fetchone()
        source_key = row[0] if row else None
        source_cfg = config.source(source_key)
        fetch_full_text = (
            source_cfg.fetch_full_text if source_cfg else config.defaults.fetch_full_text
        )
        result = hydrate_article(
            conn,
            article_id,
            fetch_full_text,
            content_selector=source_cfg.content_selector if source_cfg else None,
        )
        _refresh_hydration_fields(conn, article, result)
    return article


async def get_article(request: Request) -> JSONResponse:
    # All of it on one worker thread, the possible hydration fetch included:
    # the article body is tens of KB, and reading it on the event loop held
    # up every other request (image loads, the list) for as long as it took.
    article = await run_off_thread(
        request.app.state.db_path,
        _load_article,
        current_user_id(request),
        int(request.path_params["article_id"]),
        request.app.state.config,
    )
    if article is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(article)


def _run_summarize(conn: sqlite3.Connection, article_id: int, content_html: str) -> tuple[str, str]:
    text = plain_text_excerpt(content_html, limit=None)
    with CLAUDE_SLOT.acquire(DEADLINE_S) as remaining:
        # One summary per article, ever: a click that waited in line behind
        # another click on the same article gets that summary instead of
        # running claude again.
        existing = store.get_summary(conn, article_id)
        if existing:
            return existing
        summary_html = summarize_text(text, len(text.split()), timeout=remaining)

        llm_summary_at = store.save_summary(conn, article_id, summary_html)
        return summary_html, llm_summary_at


class SummaryJob:
    def __init__(self) -> None:
        self.html = ""
        self.result: dict | None = None
        self.error: str | None = None
        self.done = False
        self.task: asyncio.Task | None = None


def _run_summary_stream(conn: sqlite3.Connection, article_id: int, content_html: str,
                        publish: Callable[[str], None]) -> tuple[str, str]:
    text = plain_text_excerpt(content_html, limit=None)
    with CLAUDE_SLOT.acquire(DEADLINE_S) as remaining:
        existing = store.get_summary(conn, article_id)
        if existing:
            return existing
        html = summarize_stream(text, len(text.split()), publish, timeout=remaining)
        return html, store.save_summary(conn, article_id, html)


async def _summary_response(request: Request, article: dict) -> StreamingResponse:
    # Process-local, like the shared Claude slot; completed results live in SQLite.
    jobs = getattr(request.app.state, "summary_jobs", None)
    if jobs is None:
        jobs = request.app.state.summary_jobs = {}
    article_id = article["id"]
    job = jobs.get(article_id)
    if job is None:
        job = jobs[article_id] = SummaryJob()
        loop = asyncio.get_running_loop()

        async def generate():
            try:
                html, at = await run_off_thread(
                    request.app.state.db_path, _run_summary_stream, article_id,
                    article["content_html"],
                    lambda html: loop.call_soon_threadsafe(setattr, job, "html", html),
                )
                job.result = {"summary_html": html, "llm_summary_at": at}
            except Exception as exc:
                logging.getLogger(__name__).exception("Summary generation failed")
                job.error = _claude_error_message(exc) if isinstance(exc, ClaudeError) else "Couldn't create the summary. Try again."
            finally:
                job.done = True
                jobs.pop(article_id, None)

        job.task = asyncio.create_task(generate())

    async def events():
        previous = None
        ticks = 0
        while True:
            if job.html != previous:
                previous = job.html
                yield "data: " + json.dumps({"type": "progress", "summary_html": job.html}) + "\n\n"
            if job.done:
                payload = ({"type": "error", "error": job.error} if job.error else
                           {"type": "done", **job.result})
                yield "data: " + json.dumps(payload) + "\n\n"
                return
            if ticks % 100 == 0:
                yield ": keepalive\n\n"
            ticks += 1
            await asyncio.sleep(0.1)

    return StreamingResponse(events(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no",
    })


async def summarize(request: Request) -> Response:
    """Adhoc, on-demand summary of one article's already-fetched text.
    Gated by the llm.enabled kill switch — the UI hides the button and
    this 404s while it's off, so `claude` is never invoked. Cached forever
    once generated: no regenerate path here, since nothing in the feature
    calls for one."""
    try:
        user_id = require_user_id(request)
    except AnonymousUserError:
        return JSONResponse({"error": "not authenticated"}, status_code=401)

    config = request.app.state.config
    if not config.llm.enabled:
        return JSONResponse({"error": "LLM generation is disabled"}, status_code=404)

    article_id = int(request.path_params["article_id"])
    article = await run_off_thread(request.app.state.db_path, store.get_article, user_id, article_id)
    if article is None:
        return JSONResponse({"error": "not found"}, status_code=404)

    if "text/event-stream" in request.headers.get("accept", "") and not article["llm_summary_html"]:
        return await _summary_response(request, article)

    if article["llm_summary_html"]:
        return JSONResponse(
            {
                "summary_html": article["llm_summary_html"],
                "llm_summary_at": article["llm_summary_at"],
            }
        )

    try:
        summary_html, llm_summary_at = await run_off_thread(
            request.app.state.db_path, _run_summarize, article_id, article["content_html"]
        )
    except ClaudeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)

    return JSONResponse({"summary_html": summary_html, "llm_summary_at": llm_summary_at})


_MAX_QUESTION_CHARS = 2000


class ChatInFlight:
    """Threads with a question being answered right now, keyed by (user,
    article), holding the question text. Lets the panel show "Thinking…"
    after a dropped connection or a remount, and refuses a second send (or
    a clear) of the same thread until the first finishes — otherwise a
    Retry while the first answer is still running would ask twice."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._questions: dict[tuple[int, int], str] = {}

    def start(self, user_id: int, article_id: int, question: str) -> bool:
        with self._lock:
            if (user_id, article_id) in self._questions:
                return False
            self._questions[(user_id, article_id)] = question
            return True

    def finish(self, user_id: int, article_id: int) -> None:
        with self._lock:
            self._questions.pop((user_id, article_id), None)

    def pending(self, user_id: int, article_id: int) -> str | None:
        with self._lock:
            return self._questions.get((user_id, article_id))


CHAT_IN_FLIGHT = ChatInFlight()


def _claude_error_message(exc: ClaudeError) -> str:
    text = str(exc)
    if re.search(r"usage limit|rate limit", text, re.IGNORECASE):
        return "Claude usage limit reached — try later"
    return text


def _run_chat_turn(conn: sqlite3.Connection, user_id: int, article_id: int, content_html: str,
                   question: str, cwd: str) -> list[dict]:
    with CLAUDE_SLOT.acquire(DEADLINE_S) as remaining:
        return chat_turn(conn, user_id, article_id, content_html, question, cwd=cwd, timeout=remaining)


async def chat(request: Request) -> Response:
    """Article chat (docs/superpowers/specs/2026-11-07-article-chat-design.md).
    GET the thread, POST {"question"} to ask, DELETE to start over. One
    thread per (user, article); same gating as summarize — signed in, and
    the llm.enabled kill switch on."""
    try:
        user_id = require_user_id(request)
    except AnonymousUserError:
        return JSONResponse({"error": "not authenticated"}, status_code=401)
    if not request.app.state.config.llm.enabled:
        return JSONResponse({"error": "LLM generation is disabled"}, status_code=404)

    db_path = request.app.state.db_path
    article_id = int(request.path_params["article_id"])
    article = await run_off_thread(db_path, store.get_article, user_id, article_id)
    if article is None:
        return JSONResponse({"error": "not found"}, status_code=404)

    if request.method == "GET":
        messages = await run_off_thread(db_path, store.get_chat_messages, user_id, article_id)
        return JSONResponse(
            {"messages": messages, "pending": CHAT_IN_FLIGHT.pending(user_id, article_id)}
        )

    if request.method == "DELETE":
        if CHAT_IN_FLIGHT.pending(user_id, article_id) is not None:
            return JSONResponse({"error": "still answering"}, status_code=409)
        await run_off_thread(db_path, store.clear_chat, user_id, article_id)
        return Response(status_code=204)

    try:
        body = await request.json()
    except ValueError:
        body = None
    question = body.get("question") if isinstance(body, dict) else None
    question = question.strip() if isinstance(question, str) else ""
    if not question or len(question) > _MAX_QUESTION_CHARS:
        return JSONResponse(
            {"error": f"question must be 1-{_MAX_QUESTION_CHARS} characters"}, status_code=400
        )

    if not CHAT_IN_FLIGHT.start(user_id, article_id, question):
        return JSONResponse({"error": "still answering"}, status_code=409)
    try:
        messages = await run_off_thread(
            db_path, _run_chat_turn, user_id, article_id, article["content_html"], question,
            str(request.app.state.chat_cwd),
        )
    except ClaudeError as exc:
        return JSONResponse({"error": _claude_error_message(exc)}, status_code=503)
    finally:
        CHAT_IN_FLIGHT.finish(user_id, article_id)
    return JSONResponse({"messages": messages})


async def mark_all_read(request: Request) -> JSONResponse:
    """Backs the "mark all read" action on the Unread saved view — every
    unread article across every source, not scoped to one like
    sources.mark_all_read. Registered ahead of /api/articles/{article_id}
    in main.py's route table so this literal path wins the match."""
    try:
        user_id = require_user_id(request)
    except AnonymousUserError:
        return JSONResponse({"error": "not authenticated"}, status_code=401)
    marked = await run_off_thread(request.app.state.db_path, store.mark_all_read_global, user_id)
    return JSONResponse({"ok": True, "marked": marked})


async def mark_read(request: Request) -> JSONResponse:
    try:
        user_id = require_user_id(request)
    except AnonymousUserError:
        return JSONResponse({"error": "not authenticated"}, status_code=401)
    ok = await run_off_thread(
        request.app.state.db_path, store.mark_read, user_id, int(request.path_params["article_id"])
    )
    if not ok:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"ok": True})


async def toggle_star(request: Request) -> JSONResponse:
    try:
        user_id = require_user_id(request)
    except AnonymousUserError:
        return JSONResponse({"error": "not authenticated"}, status_code=401)
    result = await run_off_thread(
        request.app.state.db_path, store.toggle_star, user_id, int(request.path_params["article_id"])
    )
    if result is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(result)


async def toggle_read(request: Request) -> JSONResponse:
    try:
        user_id = require_user_id(request)
    except AnonymousUserError:
        return JSONResponse({"error": "not authenticated"}, status_code=401)
    result = await run_off_thread(
        request.app.state.db_path, store.toggle_read, user_id, int(request.path_params["article_id"])
    )
    if result is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(result)
