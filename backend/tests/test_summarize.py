"""Tests for the summarization CLI wrapper — the subprocess call is
injected, no real `claude` process spawned here.
"""
import json
import subprocess

import pytest

from app.summarize import ClaudeError, build_summarize_command, build_user_prompt, summarize_text


def test_build_summarize_command_never_passes_bare():
    cmd = build_summarize_command(model="sonnet")
    assert "--bare" not in cmd


def test_build_summarize_command_uses_strict_mcp_config_and_empty_setting_sources():
    cmd = build_summarize_command(model="sonnet")
    assert "--strict-mcp-config" in cmd
    idx = cmd.index("--setting-sources")
    assert cmd[idx + 1] == ""


def test_build_summarize_command_disables_all_tools():
    cmd = build_summarize_command(model="sonnet")
    idx = cmd.index("--tools")
    assert cmd[idx + 1] == ""


def test_build_summarize_command_uses_requested_model():
    cmd = build_summarize_command(model="sonnet")
    idx = cmd.index("--model")
    assert cmd[idx + 1] == "sonnet"


@pytest.mark.parametrize(
    "word_count,expected_target",
    [
        (200, 100),  # max(100, 40) = 100
        (1000, 200),  # max(100, 200) = 200
        (50, 100),  # max(100, 10) = 100
    ],
)
def test_build_user_prompt_states_proportional_minimum_word_target(word_count, expected_target):
    prompt = build_user_prompt("some article text", word_count)
    assert f"at least {expected_target} words" in prompt
    assert f"{word_count} words" in prompt


def make_completed(stdout: str, returncode: int = 0, stderr: str = ""):
    return subprocess.CompletedProcess(args=["claude"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_summarize_text_returns_sanitized_summary_html():
    envelope = json.dumps(
        {
            "is_error": False,
            "structured_output": {"summary_html": "<ul><li>Point one</li></ul>"},
        }
    )
    runner = lambda cmd, stdin, timeout: make_completed(envelope)

    summary = summarize_text("article text", word_count=500, runner=runner)

    assert summary == "<ul><li>Point one</li></ul>"


def test_summarize_text_strips_disallowed_tags_from_model_output():
    envelope = json.dumps(
        {
            "is_error": False,
            "structured_output": {
                "summary_html": "<p>Safe</p><script>alert(1)</script>"
            },
        }
    )
    runner = lambda cmd, stdin, timeout: make_completed(envelope)

    summary = summarize_text("article text", word_count=500, runner=runner)

    assert "<script>" not in summary
    assert "<p>Safe</p>" in summary


def test_summarize_text_raises_on_nonzero_exit():
    runner = lambda cmd, stdin, timeout: make_completed("", returncode=1, stderr="boom")
    with pytest.raises(ClaudeError, match="boom"):
        summarize_text("article text", word_count=500, runner=runner)


def test_summarize_text_raises_when_is_error_true():
    envelope = json.dumps({"is_error": True, "result": "something went wrong"})
    runner = lambda cmd, stdin, timeout: make_completed(envelope)
    with pytest.raises(ClaudeError, match="something went wrong"):
        summarize_text("article text", word_count=500, runner=runner)


def test_summarize_text_raises_on_malformed_json():
    runner = lambda cmd, stdin, timeout: make_completed("not json at all")
    with pytest.raises(ClaudeError):
        summarize_text("article text", word_count=500, runner=runner)


def test_summarize_text_raises_when_structured_output_missing():
    envelope = json.dumps({"is_error": False})
    runner = lambda cmd, stdin, timeout: make_completed(envelope)
    with pytest.raises(ClaudeError, match="summary_html"):
        summarize_text("article text", word_count=500, runner=runner)


def test_summarize_text_raises_on_timeout():
    def runner(cmd, stdin, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)

    with pytest.raises(ClaudeError, match="timed out"):
        summarize_text("article text", word_count=500, runner=runner, timeout=1.0)


# Exercise the actual pipe reader and process cleanup with a tiny Python child,
# never a live Claude call. Fragmentation deliberately splits an HTML element.
def _stream_child(monkeypatch, chunks, *, success=True, hang=False):
    import sys
    import app.summarize as module
    events = [{"type": "stream_event", "event": {"type": "content_block_delta",
               "delta": {"type": "text_delta", "text": chunk}}} for chunk in chunks]
    if not hang:
        events.append({"type": "result", "is_error": not success,
                       "result": "".join(chunks) if success else "usage limit reached"})
    script = "import time; pass; " + "; ".join(f"print({json.dumps(e)!r}, flush=True)" for e in events)
    if hang:
        script += "time.sleep(60)" if not events else "; time.sleep(60)"
    popen = subprocess.Popen
    seen = {}

    def spawn(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["env"] = kwargs["env"]
        proc = popen([sys.executable, "-c", script], **kwargs)
        seen["process"] = proc
        return proc

    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-be-inherited")
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    return module, seen


def test_summary_stream_reveals_completed_sanitized_blocks(monkeypatch):
    module, seen = _stream_child(monkeypatch, [
        "<p>First <str", "ong>point</strong></p><ul><li>Sec", "ond</li></ul>",
        "<script>bad()</script><p>Third</p>",
    ])
    updates = []
    final = module.summarize_stream("article", 1, updates.append)
    assert updates[0] == "<p>First <strong>point</strong></p>"
    assert "Second" in updates[1]
    assert all("<script>" not in html and "bad()" not in html for html in updates)
    assert "Third" in final
    assert "--bare" not in seen["cmd"]
    assert "--json-schema" not in seen["cmd"]
    assert "--include-partial-messages" in seen["cmd"]
    assert "ANTHROPIC_API_KEY" not in seen["env"]


def test_summary_stream_keeps_partial_content_on_model_failure(monkeypatch):
    module, _ = _stream_child(monkeypatch, ["<p>Readable part</p>"], success=False)
    updates = []
    with pytest.raises(ClaudeError, match="usage limit"):
        module.summarize_stream("article", 1, updates.append)
    assert updates == ["<p>Readable part</p>"]


def test_summary_stream_timeout_kills_and_reaps_child(monkeypatch):
    module, seen = _stream_child(monkeypatch, [], hang=True)
    with pytest.raises(ClaudeError, match="timed out"):
        module.summarize_stream("article", 1, lambda html: None, timeout=0.1)
    assert seen["process"].poll() is not None
