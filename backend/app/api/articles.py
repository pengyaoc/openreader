import asyncio
import json
import logging
import re
import sqlite3
import threading
import time

from collections import OrderedDict
from collections.abc import Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from app import settings, store
from app.api._common import AnonymousUserError, current_user_id, require_user_id
from app.db import run_off_thread
from app.ingest.hydrate import hydrate_article, needs_full_text, retry_due
from app.ingest.textutil import reading_text
from app.chat import chat_turn
from app.claude_cli import CLAUDE_SLOT, DEADLINE_S, ClaudeError
from app.summarize import summarize_text, summarize_stream


async def llm_status(request: Request) -> JSONResponse:
    """Whether LLM features (Summarize and article chat) are usable, and
    whether Tavily web search is configured for chat."""
    return JSONResponse({
        "enabled": request.app.state.config.llm.enabled,
        "web_search": bool(settings.TAVILY_API_KEY),
    })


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


def _refresh_hydration_fields(conn: sqlite3.Connection, article: dict) -> None:
    """Read the persisted body and metadata together after hydration."""
    row = conn.execute(
        """SELECT content_html, excerpt, hydrated_at, hydrate_failed_at, hydrate_attempts, published_at
           FROM articles WHERE id = ?""",
        (article["id"],),
    ).fetchone()
    if row is not None:
        (
            article["content_html"],
            article["excerpt"],
            article["hydrated_at"],
            article["hydrate_failed_at"],
            article["hydrate_attempts"],
            article["published_at"],
        ) = row


def _needs_article_hydration(article: dict) -> bool:
    return (
        article["origin"] == "feed" and article["hydrated_at"] is None
        and retry_due(article["hydrate_failed_at"], article["hydrate_attempts"])
        and needs_full_text(article["content_html"])
    )


def _load_article(conn: sqlite3.Connection, user_id: int | None, article_id: int, config) -> dict | None:
    article = store.get_article(conn, user_id, article_id)
    if article is None:
        return None

    # An anonymous article open is read-only and must never trigger a
    # full-text network fetch or database write. Signed-in readers retain
    # the existing fallback for items missed by refresh-time hydration.
    # hydrate_article would return immediately for an article already
    # hydrated (or failed and not yet due a retry) — the usual case once refresh-time
    # hydration has run — so skip the worker thread and its fresh
    # connection rather than paying for a no-op.
    if user_id is not None and _needs_article_hydration(article):
        row = conn.execute(
            "SELECT key FROM sources WHERE id = ?", (article["source_id"],)
        ).fetchone()
        source_key = row[0] if row else None
        source_cfg = config.source(source_key)
        fetch_full_text = (
            source_cfg.fetch_full_text if source_cfg else config.defaults.fetch_full_text
        )
        hydrate_article(
            conn,
            article_id,
            fetch_full_text,
            content_selector=source_cfg.content_selector if source_cfg else None,
        )
        _refresh_hydration_fields(conn, article)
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
    text = reading_text(content_html)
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


class GenerationJob:
    def __init__(self) -> None:
        self.html = ""
        self.status: str | None = None
        self.result: dict | None = None
        self.error: str | None = None
        self.done = False
        self.task: asyncio.Task | None = None


def _run_summary_stream(conn: sqlite3.Connection, article_id: int, content_html: str,
                        publish: Callable[[str], None]) -> tuple[str, str]:
    text = reading_text(content_html)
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
        job = jobs[article_id] = GenerationJob()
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

    return _generation_response(job, "summary_html")


def _generation_response(
    job: GenerationJob, progress_key: str, cache_control: str = "no-cache, no-transform"
) -> StreamingResponse:
    async def events():
        previous = None
        previous_status = None
        ticks = 0
        while True:
            if job.html != previous or job.status != previous_status:
                status_changed = job.status != previous_status
                previous = job.html
                previous_status = job.status
                event: dict = {"type": "progress", progress_key: job.html}
                if status_changed or job.status is not None:
                    event["status"] = job.status
                yield "data: " + json.dumps(event) + "\n\n"
            if job.done:
                payload = ({"type": "error", "error": job.error} if job.error is not None else
                           {"type": "done", **job.result})
                yield "data: " + json.dumps(payload) + "\n\n"
                return
            if ticks % 100 == 0:
                yield ": keepalive\n\n"
            ticks += 1
            await asyncio.sleep(0.1)

    return StreamingResponse(events(), media_type="text/event-stream", headers={
        "Cache-Control": cache_control, "X-Accel-Buffering": "no",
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

    if article["llm_summary_html"]:
        return JSONResponse(
            {
                "summary_html": article["llm_summary_html"],
                "llm_summary_at": article["llm_summary_at"],
            }
        )

    if _needs_article_hydration(article):
        article = await run_off_thread(request.app.state.db_path, _load_article, user_id, article_id, config)
        if article is None:
            return JSONResponse({"error": "not found"}, status_code=404)
    if "text/event-stream" in request.headers.get("accept", ""):
        return await _summary_response(request, article)

    try:
        summary_html, llm_summary_at = await run_off_thread(
            request.app.state.db_path, _run_summarize, article_id, article["content_html"]
        )
    except ClaudeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)

    return JSONResponse({"summary_html": summary_html, "llm_summary_at": llm_summary_at})


async def question_history(request: Request) -> JSONResponse:
    try:
        user_id = require_user_id(request)
    except AnonymousUserError:
        return JSONResponse({"error": "not authenticated"}, status_code=401)

    db_path = request.app.state.db_path
    article_id = request.path_params.get("article_id")
    if article_id is not None:
        if article_id > 2**63 - 1:
            return JSONResponse({"error": "not found"}, status_code=404)
        data = await run_off_thread(db_path, store.get_article_questions, user_id, article_id)
    else:
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "invalid search request"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid search request"}, status_code=400)
        query = body.get("q")
        query = query.strip() if isinstance(query, str) else ""
        before = _parse_int(str(body.get("before")), 0, minimum=0, maximum=2**63 - 1)
        limit = _parse_int(str(body.get("limit")), 40, minimum=1, maximum=100)
        data = await run_off_thread(db_path, store.list_question_articles, user_id, query, before or None, limit)
    return JSONResponse(data, headers={"Cache-Control": "private, no-store"})


_MAX_QUESTION_CHARS = 2000


class ChatInFlight:
    """Threads with a question being answered right now, keyed by (user,
    article), holding the question text. Lets the panel show "Thinking…"
    after a dropped connection or a remount, and refuses a second send
    in the same thread until the first finishes — otherwise a
    Retry while the first answer is still running would ask twice."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._questions: dict[tuple[int, int], tuple[str, GenerationJob | None]] = {}
        self._failures: OrderedDict[tuple[int, int], tuple[float, dict]] = OrderedDict()

    def start(self, user_id: int, article_id: int, question: str, job: GenerationJob | None = None) -> bool:
        with self._lock:
            if (user_id, article_id) in self._questions:
                return False
            self._questions[(user_id, article_id)] = (question, job)
            self._failures.pop((user_id, article_id), None)
            return True

    def finish(self, user_id: int, article_id: int, failure: dict | None = None) -> None:
        with self._lock:
            self._questions.pop((user_id, article_id), None)
            if failure is not None:
                # Reopened panels can recover a failed turn while the recent
                # partial answer is still in memory. SQLite holds completed turns.
                self._failures[(user_id, article_id)] = (time.monotonic() + 600, failure)
                if len(self._failures) > 64:
                    self._failures.popitem(last=False)

    def snapshot(self, user_id: int, article_id: int) -> tuple[str | None, str, dict | None]:
        with self._lock:
            key = (user_id, article_id)
            while self._failures and next(iter(self._failures.values()))[0] <= time.monotonic():
                self._failures.popitem(last=False)
            question, job = self._questions.get(key, (None, None))
            failure = self._failures.get(key)
            return question, job.html if job else "", failure[1] if failure else None

    def status(self, user_id: int, article_id: int) -> str | None:
        with self._lock:
            _, job = self._questions.get((user_id, article_id), (None, None))
            return job.status if job else None


def _claude_error_message(exc: ClaudeError) -> str:
    text = str(exc)
    if re.search(r"usage limit|rate limit", text, re.IGNORECASE):
        return "Claude usage limit reached — try later"
    return text


def _run_chat_turn(
    conn: sqlite3.Connection,
    user_id: int,
    article_id: int,
    content_html: str,
    question: str,
    cwd: str,
    publish: Callable[[str], None] | None = None,
    tavily_api_key: str | None = None,
    on_status: Callable[[str | None], None] | None = None,
) -> list[dict]:
    with CLAUDE_SLOT.acquire(DEADLINE_S) as remaining:
        kwargs: dict = {"cwd": cwd, "timeout": remaining}
        if publish is not None:
            kwargs["publish"] = publish
        if tavily_api_key:
            kwargs["tavily_api_key"] = tavily_api_key
        if on_status is not None:
            kwargs["on_status"] = on_status
        return chat_turn(conn, user_id, article_id, content_html, question, **kwargs)


def _start_chat_task(
    request: Request, job: GenerationJob, user_id: int, article: dict,
    question: str, *, streaming: bool,
) -> asyncio.Task:
    loop = asyncio.get_running_loop()
    article_id = article["id"]

    def publish(html: str) -> None:
        loop.call_soon_threadsafe(setattr, job, "html", html)

    def on_status(status: str | None) -> None:
        loop.call_soon_threadsafe(setattr, job, "status", status)

    async def generate():
        try:
            loaded = article
            if _needs_article_hydration(article):
                loaded = await run_off_thread(
                    request.app.state.db_path, _load_article, user_id, article_id, request.app.state.config,
                )
                if loaded is None:
                    raise ClaudeError("This article is no longer available.")
            messages = await run_off_thread(
                request.app.state.db_path, _run_chat_turn, user_id, article_id, loaded["content_html"],
                question, str(request.app.state.chat_cwd),
                publish if streaming else None,
                settings.TAVILY_API_KEY,
                on_status if streaming else None,
            )
            job.result = {"messages": messages}
        except ClaudeError as exc:
            job.error = _claude_error_message(exc)
        except Exception:
            logging.getLogger(__name__).exception("Chat generation failed")
            job.error = "Couldn't answer this question. Try again."
        finally:
            job.done = True
            failure = None if job.error is None else {
                "question": question, "answer_html": job.html, "error": job.error,
            }
            request.app.state.chat_in_flight.finish(user_id, article_id, failure)

    job.task = asyncio.create_task(generate())
    return job.task


async def chat(request: Request) -> Response:
    """Article chat (docs/superpowers/specs/2026-11-07-article-chat-design.md).
    GET reads the signed-in user's thread and POST adds a turn when LLM
    generation is enabled. Each user has one thread per article."""
    try:
        user_id = require_user_id(request)
    except AnonymousUserError:
        return JSONResponse({"error": "not authenticated"}, status_code=401)
    reading = request.method in ("GET", "HEAD")
    if not reading and not request.app.state.config.llm.enabled:
        return JSONResponse({"error": "LLM generation is disabled"}, status_code=404)

    db_path = request.app.state.db_path
    in_flight = request.app.state.chat_in_flight
    article_id = int(request.path_params["article_id"])
    article = await run_off_thread(db_path, store.get_article, user_id, article_id)
    if article is None:
        return JSONResponse({"error": "not found"}, status_code=404)

    if reading:
        was_pending, _, _ = in_flight.snapshot(user_id, article_id)
        messages = await run_off_thread(db_path, store.get_chat_messages, user_id, article_id)
        pending, progress, failure = in_flight.snapshot(user_id, article_id)
        # A turn can finish between reading its old transcript and checking
        # the worker. Re-read so polling receives the saved turn before it stops.
        if was_pending is not None and pending is None and failure is None:
            messages = await run_off_thread(db_path, store.get_chat_messages, user_id, article_id)
            pending, progress, failure = in_flight.snapshot(user_id, article_id)
        pending_status = in_flight.status(user_id, article_id) if pending is not None else None
        return JSONResponse(
            {
                "messages": messages,
                "pending": pending,
                "pending_html": progress,
                "pending_status": pending_status,
                "failed": failure,
            },
            headers={"Cache-Control": "private, no-store"},
        )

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

    streaming = "text/event-stream" in request.headers.get("accept", "")
    job = GenerationJob()
    if not in_flight.start(user_id, article_id, question, job):
        return JSONResponse({"error": "still answering"}, status_code=409)
    task = _start_chat_task(request, job, user_id, article, question, streaming=streaming)
    if streaming:
        return _generation_response(job, "answer_html", cache_control="private, no-store, no-transform")
    await asyncio.shield(task)
    if job.error is not None:
        return JSONResponse({"error": job.error}, status_code=503)
    return JSONResponse(job.result)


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
