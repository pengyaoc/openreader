"""Shared plumbing for every `claude` CLI call the reader makes (Summarize
and article chat).

Runs against the Claude subscription (OAuth keychain), not the API key —
two rules make that true and must never be relaxed:
  1. Never pass --bare (under --bare, auth is strictly ANTHROPIC_API_KEY or
     apiKeyHelper; OAuth and the keychain are never read — that would
     silently bill the API).
  2. Scrub ANTHROPIC_API_KEY from the child environment (default_runner).

BASE_FLAGS keep each call small and deterministic: no tools, no MCP
servers, no settings/CLAUDE.md/hooks, no slash commands.

CLAUDE_SLOT keeps at most one `claude` process alive at a time. One call
peaks around 300MB RSS and openreader.service runs under MemoryMax=700M on
a 1GB VM (docs/WORKLOG.md, 2026-08-14), so two at once risks the OOM
killer. At most two requests may wait for the slot; a third is told the
reader is busy rather than queueing indefinitely.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager


class ClaudeError(Exception):
    """Any failure of a `claude` call — non-zero exit, timeout, malformed
    output, or a reported model-side error."""


class ClaudeBusyError(ClaudeError):
    """Too many requests already waiting for the one-at-a-time slot."""


class SessionMissingError(ClaudeError):
    """`--resume` named a session the CLI no longer has on disk."""


Runner = Callable[[list[str], str, float, "str | None"], subprocess.CompletedProcess]

BASE_FLAGS: list[str] = [
    "--tools",
    "",
    "--strict-mcp-config",
    "--setting-sources",
    "",
    "--disable-slash-commands",
    "--output-format",
    "json",
]
STREAM_FLAGS = [*BASE_FLAGS[:-1], "stream-json", "--verbose", "--include-partial-messages"]

DEADLINE_S = 300.0

# Verified against CLI 2.1.303: exit 1, this text on stderr.
_SESSION_MISSING_MARKER = "No conversation found with session ID"
_HTML_BLOCK_END = re.compile(r"</(?:p|li|blockquote|h4)\s*>", re.I)


def default_runner(
    cmd: list[str], stdin_text: str, timeout: float, cwd: str | None = None
) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    return subprocess.run(
        cmd, input=stdin_text, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd
    )


def run_structured(
    cmd: list[str], stdin_text: str, timeout: float, cwd: str | None, runner: Runner, key: str
) -> str:
    """Runs one `claude -p --output-format json --json-schema ...` call and
    returns structured_output[key]. Every failure becomes a ClaudeError;
    a resume of a missing session becomes SessionMissingError."""
    try:
        result = runner(cmd, stdin_text, timeout, cwd)
    except subprocess.TimeoutExpired as exc:
        raise ClaudeError(f"claude timed out after {timeout:.0f}s") from exc

    if result.returncode != 0:
        if _SESSION_MISSING_MARKER in (result.stderr or ""):
            raise SessionMissingError(result.stderr.strip()[:500])
        raise ClaudeError(f"claude exited {result.returncode}: {(result.stderr or '')[:500]}")

    try:
        envelope = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ClaudeError(f"could not parse claude output as JSON: {exc}") from exc

    if envelope.get("is_error"):
        raise ClaudeError(f"claude reported an error: {envelope.get('result')}")

    structured = envelope.get("structured_output")
    if not isinstance(structured, dict) or not isinstance(structured.get(key), str):
        raise ClaudeError(f"claude output missing structured_output.{key}")
    return structured[key]


def stream_html(
    cmd: list[str], stdin_text: str, timeout: float, cwd: str | None,
    sanitize: Callable[[str], str], publish: Callable[[str], None],
) -> str:
    """Stream sanitized snapshots at completed HTML blocks and return the final HTML."""
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    raw = published = ""
    block_end = 0
    result = None
    expired = threading.Event()
    with (
        tempfile.TemporaryFile(mode="w+", encoding="utf-8") as source,
        tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as errors,
    ):
        try:
            source.write(stdin_text)
            source.seek(0)
            proc = subprocess.Popen(cmd, stdin=source, stdout=subprocess.PIPE, stderr=errors,
                                    encoding="utf-8", env=env, cwd=cwd, start_new_session=True)
        except (UnicodeError, OSError) as exc:
            raise ClaudeError(f"could not start claude: {exc}") from exc
        with proc:
            def kill():
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

            def expire():
                expired.set()
                kill()

            timer = threading.Timer(timeout, expire)
            timer.start()
            try:
                for line in proc.stdout:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise ClaudeError("Invalid Claude stream") from exc
                    if not isinstance(event, dict):
                        raise ClaudeError("Invalid Claude stream")
                    if event.get("type") == "result":
                        result = event
                    if event.get("type") != "stream_event":
                        continue
                    message = event.get("event")
                    delta = message.get("delta") if isinstance(message, dict) else None
                    if not isinstance(delta, dict):
                        continue
                    if delta.get("type") != "text_delta":
                        continue
                    chunk = delta.get("text")
                    if not isinstance(chunk, str):
                        raise ClaudeError("Invalid Claude text delta")
                    raw += chunk
                    if len(raw) > 1_000_000:
                        raise ClaudeError("Claude exceeded the output limit")
                    if ends := list(_HTML_BLOCK_END.finditer(raw, block_end)):
                        block_end = ends[-1].end()
                        safe = sanitize(raw[:block_end])
                        if safe and safe != published:
                            published = safe
                            publish(safe)
                proc.wait()
                timer.cancel()
                if expired.is_set():
                    raise ClaudeError(f"claude timed out after {timeout:.0f}s")
                output = result.get("result") if result else None
                if proc.returncode or (result and result.get("is_error")):
                    errors.seek(0)
                    stderr = errors.read(500)
                    detail = output if isinstance(output, str) else ""
                    tail = stderr
                    while True:
                        if _SESSION_MISSING_MARKER in tail or _SESSION_MISSING_MARKER in detail:
                            raise SessionMissingError(_SESSION_MISSING_MARKER)
                        chunk = errors.read(4096)
                        if not chunk:
                            break
                        tail = tail[-len(_SESSION_MISSING_MARKER):] + chunk
                    if proc.returncode:
                        raise ClaudeError(f"claude exited {proc.returncode}: {stderr or detail[:500]}")
                    raise ClaudeError(f"claude reported an error: {detail[:500]}" if detail else "Generation failed")
                if not result or (output is not None and not isinstance(output, str)):
                    raise ClaudeError("Invalid Claude stream result")
                final = sanitize(output or raw)
                if not re.sub(r"<[^>]*>", "", final).strip():
                    raise ClaudeError("Claude returned an empty answer")
                return final
            except (UnicodeError, OSError) as exc:
                if expired.is_set():
                    raise ClaudeError(f"claude timed out after {timeout:.0f}s") from exc
                raise ClaudeError(f"could not read Claude stream: {exc}") from exc
            finally:
                timer.cancel()
                if proc.poll() is None:
                    kill()
                    proc.wait()


class ClaudeSlot:
    """A lock with a bounded waiting line and a deadline that includes the
    time spent waiting."""

    def __init__(self, max_waiting: int = 2) -> None:
        self._lock = threading.Lock()
        self._count_lock = threading.Lock()
        self._max_waiting = max_waiting
        self.waiting = 0

    @contextmanager
    def acquire(self, deadline_s: float) -> Iterator[float]:
        start = time.monotonic()
        if not self._lock.acquire(blocking=False):
            with self._count_lock:
                if self.waiting >= self._max_waiting:
                    raise ClaudeBusyError("busy, try again")
                self.waiting += 1
            try:
                got = self._lock.acquire(timeout=deadline_s)
            finally:
                with self._count_lock:
                    self.waiting -= 1
            if not got:
                raise ClaudeError(f"timed out after {deadline_s:.0f}s waiting for another Claude request")
        try:
            yield deadline_s - (time.monotonic() - start)
        finally:
            self._lock.release()


CLAUDE_SLOT = ClaudeSlot()
