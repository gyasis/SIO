"""Kimi Code CLI session adapter — reads ~/.kimi-code wire.jsonl transcripts.

Kimi Code CLI (``kimi``) writes each agent's turn-by-turn wire log at
``~/.kimi-code/sessions/<workspace>/session_<uuid>/agents/<agent>/wire.jsonl``.
This adapter EXTRACTs prompts (``turn.prompt``), messages
(``context.append_message``) and the agent's own replies, thinking and tool use
(``context.append_loop_event``) into normalised :class:`SessionEvent` objects,
and tails a live session the same way :class:`ClaudeAdapter` does (poll file size).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

from sio.adapters._tail import tail_lines
from sio.adapters.base import SessionEvent, SessionManifest


def _kimi_ts(obj: dict[str, Any]) -> str:
    """Convert kimi's epoch-milliseconds ``time`` field to ISO-8601 UTC."""
    ms = obj.get("time")
    if ms is None:
        return ""
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _output_text(output: Any) -> str:
    """Text of a tool result ``output``: a string or a list of text blocks."""
    if isinstance(output, list):
        return "\n".join(
            b.get("text", "") for b in output if isinstance(b, dict) and b.get("text")
        )
    return str(output or "")


def _loop_event(obj: dict[str, Any], call_names: dict[str, str]) -> SessionEvent | None:
    """Normalise a ``context.append_loop_event`` record; step markers give None.

    ``call_names`` maps tool call ids to tool names, because a result names only
    its call id. A result whose call was not seen (a tail that starts between the
    two) gets the generic name ``tool``.
    """
    event = obj.get("event") or {}
    etype = event.get("type")
    ts = _kimi_ts(obj)
    if etype == "content.part":
        part = event.get("part") or {}
        if part.get("type") == "text" and part.get("text"):
            return SessionEvent(ts=ts, role="assistant", content=part["text"], raw=obj)
        if part.get("type") == "think" and part.get("think"):
            return SessionEvent(ts=ts, role="system", content=part["think"], raw=obj)
        return None
    call_id = event.get("toolCallId") or ""
    if etype == "tool.call":
        name = event.get("name") or "tool"
        call_names[call_id] = name
        args = json.dumps(event.get("args") or {}, ensure_ascii=False)
        return SessionEvent(ts=ts, role="assistant", content=args, tool=name, raw=obj)
    if etype == "tool.result":
        result = event.get("result") or {}
        text = _output_text(result.get("output"))
        error = (text or "isError (empty tool result)") if result.get("isError") else None
        return SessionEvent(
            ts=ts,
            role="tool",
            content=text,
            tool=call_names.pop(call_id, "tool"),
            raw=obj,
            error=error,
        )
    return None


def _event_from_line(
    obj: dict[str, Any], call_names: dict[str, str] | None = None
) -> SessionEvent | None:
    """Normalise one parsed wire.jsonl record into a SessionEvent, or None.

    Records without conversation content (llm.request, usage.record,
    permission/tool/plan_mode bookkeeping, turn.cancel/steer) give None.
    """
    rtype = obj.get("type")
    if rtype == "context.append_loop_event":
        return _loop_event(obj, call_names if call_names is not None else {})
    if rtype == "context.append_message":
        message = obj.get("message") or {}
        role = message.get("role") or "unknown"
        content = message.get("content")
        if isinstance(content, list):
            text = " ".join(
                b.get("text", "") if isinstance(b, dict) else str(b) for b in content
            )
        else:
            text = str(content or "")
    elif rtype == "turn.prompt":
        blocks = obj.get("input")
        if isinstance(blocks, list):
            text = " ".join(
                b.get("text", "") if isinstance(b, dict) else str(b) for b in blocks
            )
        else:
            text = str(blocks or "")
        role = (obj.get("origin") or {}).get("kind") or "user"
    else:
        return None
    return SessionEvent(ts=_kimi_ts(obj), role=role, content=text, tool=None, raw=obj)


class KimiAdapter:
    """EXTRACT events from a Kimi Code CLI wire.jsonl session transcript."""

    agent = "kimi"

    def get_events(self, manifest: SessionManifest) -> Iterator[SessionEvent]:
        """Yield every conversation event in the session's main wire.jsonl."""
        call_names: dict[str, str] = {}
        with open(manifest.path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ev = _event_from_line(obj, call_names)
                if ev is not None:
                    yield ev

    def get_live_stream(
        self,
        manifest: SessionManifest,
        *,
        poll_interval: float = 1.0,
        from_start: bool = False,
    ) -> Iterator[SessionEvent]:
        """Tail the session's wire.jsonl, yielding new events as they're written.

        Polls file size (lowest-common-denominator across harnesses) and reads
        newly appended JSONL lines. Starts at end of file unless ``from_start``.
        Runs until the caller stops iterating (e.g. KeyboardInterrupt).
        """
        path = manifest.path
        call_names: dict[str, str] = {}
        for line in tail_lines(path, poll_interval=poll_interval, from_start=from_start):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            ev = _event_from_line(obj, call_names)
            if ev is not None:
                yield ev
