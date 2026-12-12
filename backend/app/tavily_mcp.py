"""Minimal MCP stdio server exposing Tavily web search to article chat.

Spawned on demand by the `claude` CLI via `--mcp-config` when
`READER_TAVILY_API_KEY` (or `TAVILY_API_KEY`) is configured. Exposes a single
read-only `web_search` tool backed by Tavily's REST API (`POST /search`) using
`httpx` (already a core dependency — no extra packages or Node processes on the
1GB VM).

Protocol: MCP stdio transport (newline-delimited JSON-RPC 2.0 on stdin/stdout;
never writes diagnostics to stdout). Exits cleanly on stdin EOF.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TextIO

import httpx

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
TAVILY_TIMEOUT_S = 15.0
MAX_QUERY_CHARS = 400
MAX_RESULTS_LIMIT = 5
MAX_SNIPPET_CHARS = 1200

MCP_SERVER_NAME = "tavily"
MCP_TOOL_SHORT_NAME = "web_search"
MCP_TOOL_NAME = f"mcp__{MCP_SERVER_NAME}__{MCP_TOOL_SHORT_NAME}"

_DEFAULT_PROTOCOL_VERSION = "2024-11-05"
_ALLOWED_TOPICS = frozenset({"general", "news", "finance"})
_ALLOWED_TIME_RANGES = frozenset({"day", "week", "month", "year"})
_BACKEND_DIR = Path(__file__).resolve().parents[1]

WEB_SEARCH_TOOL: dict[str, Any] = {
    "name": MCP_TOOL_SHORT_NAME,
    "description": (
        "Search the open internet via Tavily for up-to-date facts, background, "
        "or external context not covered by the article. Returns titles, URLs, "
        "and text snippets."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Concise search query.",
            },
            "topic": {
                "type": "string",
                "enum": ["general", "news", "finance"],
                "description": "Search category (default: general).",
            },
            "time_range": {
                "type": "string",
                "enum": ["day", "week", "month", "year"],
                "description": "Optional recency filter.",
            },
            "max_results": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_RESULTS_LIMIT,
                "description": f"Number of results to return (1-{MAX_RESULTS_LIMIT}, default {MAX_RESULTS_LIMIT}).",
            },
        },
        "required": ["query"],
    },
}


class TavilyError(Exception):
    """Any failure querying the Tavily Search API."""


def _clean_text(value: Any, limit: int | None = None) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    if limit is not None and len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


def format_search_results(query: str, data: dict[str, Any]) -> str:
    results = data.get("results")
    if not isinstance(results, list) or not results:
        return f"No web results found for: {query}"

    blocks: list[str] = [f"Search results for: {query}"]
    index = 0
    for item in results[:MAX_RESULTS_LIMIT]:
        if not isinstance(item, dict):
            continue
        url = _clean_text(item.get("url"))
        title = _clean_text(item.get("title")) or url or "Untitled"
        snippet = _clean_text(item.get("content"), limit=MAX_SNIPPET_CHARS)
        published = _clean_text(item.get("published_date"))
        if not url and not snippet:
            continue
        index += 1
        lines = [f"{index}. {title}"]
        if url:
            lines.append(f"URL: {url}")
        if published:
            lines.append(f"Published: {published}")
        if snippet:
            lines.append(snippet)
        blocks.append("\n".join(lines))

    if index == 0:
        return f"No web results found for: {query}"
    return "\n\n".join(blocks)


def search_tavily(
    query: str,
    *,
    api_key: str,
    topic: str = "general",
    time_range: str | None = None,
    max_results: int = MAX_RESULTS_LIMIT,
    timeout: float = TAVILY_TIMEOUT_S,
    client: httpx.Client | None = None,
) -> str:
    """Query Tavily's Search REST API and return concise plain-text results."""
    cleaned_query = _clean_text(query, limit=MAX_QUERY_CHARS)
    if not cleaned_query:
        raise TavilyError("query must not be empty")

    chosen_topic = topic if topic in _ALLOWED_TOPICS else "general"
    try:
        clamped_max = max(1, min(int(max_results), MAX_RESULTS_LIMIT))
    except (TypeError, ValueError):
        clamped_max = MAX_RESULTS_LIMIT

    payload: dict[str, Any] = {
        "query": cleaned_query,
        "topic": chosen_topic,
        "search_depth": "basic",
        "max_results": clamped_max,
        "include_answer": False,
        "include_raw_content": False,
        "include_images": False,
    }
    if time_range in _ALLOWED_TIME_RANGES:
        payload["time_range"] = time_range

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    def _do_post(http: httpx.Client) -> httpx.Response:
        return http.post(TAVILY_SEARCH_URL, json=payload, headers=headers)

    try:
        if client is not None:
            response = _do_post(client)
        else:
            with httpx.Client(timeout=timeout) as http:
                response = _do_post(http)
    except httpx.TimeoutException as exc:
        raise TavilyError(f"Tavily search timed out after {timeout:.0f}s") from exc
    except httpx.HTTPError as exc:
        raise TavilyError(f"Tavily search network error: {exc.__class__.__name__}") from exc

    if response.status_code == 401:
        raise TavilyError("Tavily API key was rejected (401)")
    if response.status_code == 429:
        raise TavilyError("Tavily rate or credit limit reached (429)")
    if response.status_code >= 400:
        raise TavilyError(f"Tavily search failed with HTTP {response.status_code}")

    try:
        data = response.json()
    except ValueError as exc:
        raise TavilyError("Tavily returned invalid JSON") from exc

    if not isinstance(data, dict):
        raise TavilyError("Tavily returned an unexpected response")

    return format_search_results(cleaned_query, data)


@contextmanager
def tavily_mcp_config(api_key: str) -> Iterator[str]:
    """Write a temporary mode-0600 MCP config file for `claude --mcp-config`
    and unlink it on exit. Keeps the Tavily key out of argv (`ps aux`) while
    passing it explicitly to the stdio MCP server regardless of parent env
    filtering in the CLI."""
    config = {
        "mcpServers": {
            MCP_SERVER_NAME: {
                "command": sys.executable,
                "args": ["-m", "app.tavily_mcp"],
                "env": {
                    "PYTHONPATH": str(_BACKEND_DIR),
                    "READER_TAVILY_API_KEY": api_key,
                },
            }
        }
    }
    fd, path = tempfile.mkstemp(prefix="openreader-mcp-", suffix=".json")
    try:
        os.chmod(path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(config, fh, separators=(",", ":"))
        yield path
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_message(
    msg: Any,
    *,
    api_key: str | None,
    searcher: Callable[..., str] = search_tavily,
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 message. Returns None for notifications."""
    if not isinstance(msg, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request")

    has_id = "id" in msg
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if not isinstance(method, str):
        return _jsonrpc_error(req_id, -32600, "Invalid Request") if has_id else None

    # Notifications carry no id and must not receive a response.
    if not has_id:
        return None

    if method == "initialize":
        requested_version = params.get("protocolVersion")
        version = requested_version if isinstance(requested_version, str) and requested_version else _DEFAULT_PROTOCOL_VERSION
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "openreader-tavily", "version": "1.0.0"},
            },
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": [WEB_SEARCH_TOOL]})

    if method == "tools/call":
        name = params.get("name")
        if name != MCP_TOOL_SHORT_NAME:
            return _jsonrpc_error(req_id, -32602, f"Unknown tool: {name}")
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            return _jsonrpc_result(
                req_id,
                {"content": [{"type": "text", "text": "Invalid tool arguments."}], "isError": True},
            )
        if not api_key:
            return _jsonrpc_result(
                req_id,
                {"content": [{"type": "text", "text": "Tavily API key is not configured."}], "isError": True},
            )
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            return _jsonrpc_result(
                req_id,
                {"content": [{"type": "text", "text": "Search query must be a non-empty string."}], "isError": True},
            )
        try:
            text = searcher(
                query,
                api_key=api_key,
                topic=arguments.get("topic", "general"),
                time_range=arguments.get("time_range"),
                max_results=arguments.get("max_results", MAX_RESULTS_LIMIT),
            )
        except Exception as exc:
            return _jsonrpc_result(
                req_id,
                {"content": [{"type": "text", "text": f"Web search failed: {exc}"}], "isError": True},
            )
        return _jsonrpc_result(
            req_id,
            {"content": [{"type": "text", "text": text}], "isError": False},
        )

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def serve_stdio(
    stdin: TextIO = sys.stdin,
    stdout: TextIO = sys.stdout,
    *,
    api_key: str | None = None,
    searcher: Callable[..., str] = search_tavily,
) -> None:
    resolved_key = (
        api_key
        if api_key is not None
        else (os.environ.get("READER_TAVILY_API_KEY") or os.environ.get("TAVILY_API_KEY") or "").strip() or None
    )
    for line in stdin:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            msg = json.loads(stripped)
        except json.JSONDecodeError:
            resp: dict[str, Any] | None = _jsonrpc_error(None, -32700, "Parse error")
        else:
            resp = handle_message(msg, api_key=resolved_key, searcher=searcher)
        if resp is not None:
            stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
            stdout.flush()


if __name__ == "__main__":
    serve_stdio()
