"""Unit tests for the Tavily REST client and MCP stdio server."""
from __future__ import annotations

import io
import json
import os
import stat
import sys

import httpx
import pytest

from app import tavily_mcp
from app.tavily_mcp import (
    MCP_SERVER_NAME,
    MCP_TOOL_SHORT_NAME,
    TavilyError,
    handle_message,
    search_tavily,
    serve_stdio,
    tavily_mcp_config,
)


def _mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_search_tavily_sends_auth_and_formats_results():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Fed Holds Rates",
                        "url": "https://example.com/fed",
                        "published_date": "2026-12-10",
                        "content": "  Rates remained steady in December.  ",
                    },
                    {
                        "title": "Market Reaction",
                        "url": "https://example.com/markets",
                        "content": "x" * 2000,
                    },
                ]
            },
        )

    with _mock_client(handler) as client:
        text = search_tavily(
            "  Fed decision 2026  ",
            api_key="tvly-secret-123",
            topic="news",
            time_range="week",
            max_results=99,
            client=client,
        )

    assert captured["url"] == tavily_mcp.TAVILY_SEARCH_URL
    assert captured["auth"] == "Bearer tvly-secret-123"
    assert captured["body"] == {
        "query": "Fed decision 2026",
        "topic": "news",
        "search_depth": "basic",
        "max_results": tavily_mcp.MAX_RESULTS_LIMIT,
        "include_answer": False,
        "include_raw_content": False,
        "include_images": False,
        "time_range": "week",
    }
    assert "Search results for: Fed decision 2026" in text
    assert "1. Fed Holds Rates\nURL: https://example.com/fed\nPublished: 2026-12-10\nRates remained steady in December." in text
    assert "2. Market Reaction\nURL: https://example.com/markets\n" in text
    assert "…" in text


def test_search_tavily_handles_empty_results_and_invalid_options():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"results": []})

    with _mock_client(handler) as client:
        text = search_tavily(
            "rare query",
            api_key="tvly-secret",
            topic="invalid-topic",
            time_range="century",
            max_results=0,
            client=client,
        )

    assert captured["body"]["topic"] == "general"
    assert "time_range" not in captured["body"]
    assert captured["body"]["max_results"] == 1
    assert text == "No web results found for: rare query"


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (401, {"detail": "unauthorized"}, "401"),
        (429, {"detail": "rate limited"}, "429"),
        (502, {"detail": "bad gateway"}, "HTTP 502"),
    ],
)
def test_search_tavily_http_errors_never_leak_key(status, body, expected):
    secret = "tvly-super-secret-value"
    with _mock_client(lambda _req: httpx.Response(status, json=body)) as client:
        with pytest.raises(TavilyError) as info:
            search_tavily("test", api_key=secret, client=client)
    assert expected in str(info.value)
    assert secret not in str(info.value)


def test_search_tavily_timeout_and_bad_json():
    def timeout(_req):
        raise httpx.ReadTimeout("slow")

    with _mock_client(timeout) as client:
        with pytest.raises(TavilyError, match="timed out"):
            search_tavily("test", api_key="tvly-k", client=client)

    with _mock_client(lambda _req: httpx.Response(200, text="not-json")) as client:
        with pytest.raises(TavilyError, match="invalid JSON"):
            search_tavily("test", api_key="tvly-k", client=client)

    with pytest.raises(TavilyError, match="empty"):
        search_tavily("   ", api_key="tvly-k")


def test_handle_message_mcp_lifecycle_and_tool_call():
    init = handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        api_key="tvly-k",
    )
    assert init["id"] == 1
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert "tools" in init["result"]["capabilities"]

    # Notification must not elicit a response.
    assert handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}, api_key="tvly-k") is None

    assert handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"}, api_key="tvly-k") == {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {},
    }

    listed = handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, api_key="tvly-k")
    tools = listed["result"]["tools"]
    assert [t["name"] for t in tools] == [MCP_TOOL_SHORT_NAME]

    calls = []

    def fake_search(query, **kwargs):
        calls.append((query, kwargs))
        return "Search results for: python"

    called = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": MCP_TOOL_SHORT_NAME, "arguments": {"query": "python", "topic": "news"}},
        },
        api_key="tvly-k",
        searcher=fake_search,
    )
    assert called["result"]["isError"] is False
    assert called["result"]["content"] == [{"type": "text", "text": "Search results for: python"}]
    assert calls[0][0] == "python"
    assert calls[0][1]["api_key"] == "tvly-k"
    assert calls[0][1]["topic"] == "news"


def test_handle_message_tool_errors_and_unknown_methods():
    def boom(*_args, **_kwargs):
        raise TavilyError("quota exceeded")

    failed = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": MCP_TOOL_SHORT_NAME, "arguments": {"query": "x"}},
        },
        api_key="tvly-k",
        searcher=boom,
    )
    assert failed["result"]["isError"] is True
    assert "quota exceeded" in failed["result"]["content"][0]["text"]

    no_key = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": MCP_TOOL_SHORT_NAME, "arguments": {"query": "x"}},
        },
        api_key=None,
    )
    assert no_key["result"]["isError"] is True

    unknown_tool = handle_message(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "bash", "arguments": {}}},
        api_key="tvly-k",
    )
    assert unknown_tool["error"]["code"] == -32602

    unknown_method = handle_message({"jsonrpc": "2.0", "id": 4, "method": "resources/list"}, api_key="tvly-k")
    assert unknown_method["error"]["code"] == -32601


def test_serve_stdio_roundtrip_and_parse_error():
    lines = "\n".join(
        [
            "",
            "not valid json",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]
    ) + "\n"
    out = io.StringIO()
    serve_stdio(io.StringIO(lines), out, api_key="tvly-k")
    responses = [json.loads(line) for line in out.getvalue().splitlines()]
    assert len(responses) == 3
    assert responses[0]["error"]["code"] == -32700
    assert responses[1]["id"] == 1
    assert responses[2]["id"] == 2
    assert responses[2]["result"]["tools"][0]["name"] == MCP_TOOL_SHORT_NAME


def test_tavily_mcp_config_writes_0600_file_and_cleans_up():
    with tavily_mcp_config("tvly-my-key") as path:
        assert os.path.exists(path)
        mode = stat.S_IMODE(os.stat(path).st_mode)
        assert mode == 0o600
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        server = cfg["mcpServers"][MCP_SERVER_NAME]
        assert server["command"] == sys.executable
        assert server["args"] == ["-m", "app.tavily_mcp"]
        assert server["env"]["READER_TAVILY_API_KEY"] == "tvly-my-key"
        assert server["env"]["PYTHONPATH"]
    assert not os.path.exists(path)

    leaked_path = None
    with pytest.raises(RuntimeError):
        with tavily_mcp_config("tvly-my-key") as path:
            leaked_path = path
            raise RuntimeError("boom")
    assert leaked_path and not os.path.exists(leaked_path)
