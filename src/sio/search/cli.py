#!/usr/bin/env python3
"""
sio search — unified cross-harness coding-agent session search.

(Absorbed from the standalone ``session-search`` tool, which remains as a
deprecated alias with identical flags.)

Searches the on-disk session history of every coding-agent harness installed
on this box (claude, codex, goose, opencode, gemini, aider, promptchain, kimi, pi, omp)
using ONE pattern and ONE output schema. Defaults to every harness; with
--agent claude, text output uses the ripgrep short-circuit (~189ms).

Output schema (JSONL — one object per match):
    {
      "agent":        "claude|codex|goose|opencode|gemini|aider|promptchain|kimi|pi|omp",
      "session_id":   "<agent-native id>",
      "ts":           "<ISO-8601 UTC, best-effort>",
      "role":         "user|assistant|tool|system|info|unknown",
      "content":      "<text, capped 2000 chars>",
      "source_path":  "<absolute path>",
      "metadata":     { ... agent-specific ... }
    }

Usage:
    sio search "pattern"                      # claude only, fast path
    sio search "pattern" --all                # claude JSONL + SpecStory + backups
    sio search "pattern" --specstory          # SpecStory MD only
    sio search "pattern" --backups            # claude backups only
    sio search "pattern" --agent goose        # single non-Claude harness
    sio search "pattern" --agent all          # fan out across all harnesses
    sio search "pattern" --recent 7           # files modified within last N days
    sio search "pattern" --files              # emit unique source paths only
    sio search "pattern" --count              # per-file match counts
    sio search "pattern" --context 3          # 3 lines of context around match
    sio search "pattern" --clean              # un-escape JSON in text output
    sio search --list-agents                  # inventory of on-disk presence

Exit codes: 0 ok, 1 usage error, 2 no matches.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

HOME = Path.home()
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
CLAUDE_BACKUPS = HOME / ".claude" / "backups"


def claude_archive() -> Path:
    """SIO's own copy of ~/.claude/projects (``sio archive sync``). Call time, not import."""
    from sio.archive.sync import archive_root  # noqa: PLC0415

    return archive_root() / "claude" / "projects"


def archived_only(live_root: Path, rel: Path) -> bool:
    """True when an archived file is absent from the live tree, i.e. the harness deleted it."""
    return not (live_root / rel).exists()


def _store(live: Path, archive: bool) -> Path:
    """``live`` itself, or SIO's archived copy of it when ``archive`` is set."""
    if not archive:
        return live
    from sio.archive.sync import archive_path_for  # noqa: PLC0415

    archived = archive_path_for(live, home=HOME)
    if archived is None:
        raise ValueError(f"{live} is not an archived store (see sio.archive.sync.SOURCES)")
    return archived


def _live_copy_exists(archived: Path) -> bool:
    """True when an archived session file still exists live (so the live copy is read)."""
    from sio.archive.sync import live_path_for  # noqa: PLC0415

    live = live_path_for(archived, home=HOME)
    return live is not None and live.exists()


DEV_ROOT = HOME / "dev"

# Default per-agent match cap. Agents call `sio search` without --limit; an
# unbounded result floods their context, so the default sets a cap, and a capped
# result says so (see _report_truncation). --limit 0 restores unlimited output.
DEFAULT_LIMIT = 20


def _report_truncation(labels: list[str], limit: int) -> None:
    """Tell the caller on stderr that output stopped at the cap, not at the end."""
    if not labels:
        return
    print(
        f"# Truncated: {', '.join(labels)} hit --limit {limit}; there are more matches. "
        "Narrow the pattern, or pass --limit N / --limit 0 for all.",
        file=sys.stderr,
    )


# ------------------------- record + helpers ------------------------- #


@dataclass
class Record:
    agent: str
    session_id: str
    ts: str
    role: str
    content: str
    source_path: str
    metadata: dict = field(default_factory=dict)
    line: int = 0  # 1-based line number in source_path; 0 when N/A
    # Internal only — full untruncated turn text for --refine predicate.
    # NEVER serialised to JSONL/text output (popped in emit_jsonl).
    match_text: str = ""


@functools.lru_cache(maxsize=512)
def _compile_pattern(pattern: str, case_sensitive: bool) -> re.Pattern[str]:
    """Compile *pattern* as a REGEX, matching the ripgrep fast path's semantics.

    Both paths MUST read a pattern as a regex, which is the documented default
    (see the module docstring). Treat it as a literal substring on the python
    path and one query gives two answers: ``promptchain|graphiti`` returns 0
    through python/``--files`` and 785 through ``--fast``. Alternation is the
    natural way to EXPAND a search across synonyms, so that gap makes it
    return nothing at all.

    An invalid regex falls back to a literal (escaped) match so a stray
    metacharacter never raises — it just behaves like the old substring search.
    """
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        return re.compile(pattern, flags)
    except re.error:
        return re.compile(re.escape(pattern), flags)


def _matches(text: str, pattern: str, case_sensitive: bool) -> bool:
    """True when ``text`` is non-empty and ``pattern`` matches it.

    An EMPTY text never matches — not even the empty pattern — so every parser
    that gates on ``_matches`` drops empty-content events. That is deliberate:
    for search they are noise, and for bulk mining (``sio mine --agent``, which
    reads through these parsers) an event with no text carries nothing the
    error extractor can classify. Two parsers are exceptions, and they also keep
    an event the HARNESS flagged as a failure even when its content is empty,
    because the flag itself is the signal:

    * **pi** — ``isError`` tool result, non-zero ``!cmd`` exit; ``mine --session``
      (adapter path) files it too, so bulk and session agree (#45).
    * **claude** — ``is_error`` tool_result. Search read the output but discarded
      the verdict on it, so a failed tool call was indistinguishable from a
      successful one. Note Claude does NOT flow through the adapter/bulk paths
      (``_mine_agent_bulk`` is non-claude by construction): its mining reads
      ``mining/jsonl_parser.py``, which has always handled ``is_error``. So this
      is a SEARCH fix, and there is no bulk-vs-session parity to assert for it.
      ``ClaudeAdapter`` still leaves ``SessionEvent.error`` unset — harmless on
      today's paths, and deliberately left alone.

    If another parser starts carrying a harness failure flag, do the same
    there: gate on ``_matches(content) or (error and _matches(error))``, put the
    flag in ``metadata["error"]`` (capped like content), and — if that agent is
    mined through an adapter — make the adapter surface it on
    ``SessionEvent.error`` and extend
    ``test_bulk_and_session_paths_file_the_same_flagged_failures`` to it.
    """
    if not text:
        return False
    return _compile_pattern(pattern, case_sensitive).search(text) is not None


def _file_within(path: Path, cutoff_epoch: float | None) -> bool:
    if cutoff_epoch is None:
        return True
    try:
        return path.stat().st_mtime >= cutoff_epoch
    except OSError:
        return False


def _iso(epoch: float | int | None, fallback: str = "") -> str:
    if epoch is None:
        return fallback
    try:
        if epoch > 1e12:
            epoch = epoch / 1000.0
        return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError):
        return fallback


def _clean(text: str) -> str:
    """Un-escape common JSON escape sequences for readable text output."""
    return (
        text.replace("\\n", "\n")
        .replace("\\t", "\t")
        .replace('\\"', '"')
        .replace("\\\\", "\\")
    )


# --------------------- claude parsers (3 sources) --------------------- #


def _iter_claude_jsonl(
    root: Path,
    agent_label: str,
    source_kind: str,
    pattern: str,
    cs: bool,
    cutoff: float | None,
    live_root: Path | None = None,
) -> Iterator[Record]:
    """Shared parser for ~/.claude/projects, ~/.claude/backups and the SIO archive.

    With ``live_root`` set (archive mode), files that still exist live are skipped
    so a session is never reported twice.
    """
    if not root.exists():
        return
    for jsonl in root.rglob("*.jsonl"):
        if not _file_within(jsonl, cutoff):
            continue
        if live_root is not None and not archived_only(live_root, jsonl.relative_to(root)):
            continue
        session_id = jsonl.stem
        try:
            with jsonl.open(encoding="utf-8", errors="replace") as fh:
                for lineno, raw in enumerate(fh, start=1):
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        entry = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    msg = entry.get("message") or {}
                    role = entry.get("type") or msg.get("role") or "unknown"
                    parts, error = _claude_entry_parts(entry)
                    matched_in = sorted({k for k, t in parts if _matches(t, pattern, cs)})
                    # A harness-flagged failure (``is_error`` tool_result) survives
                    # even with empty content, as pi's does: the flag is the signal
                    # (see _matches). Normally the failure text is also in the
                    # tool_result part, so this only decides the empty case.
                    if error and _matches(error, pattern, cs):
                        matched_in = sorted({*matched_in, "error"})
                    if matched_in:
                        text = " ".join(t for _, t in parts if t)
                        if matched_in == ["error"]:
                            # Kept ONLY by the flag: the parts are just an empty
                            # "[tool_result] " marker, so show the flag instead.
                            text = error or ""
                        meta = {
                            "uuid": entry.get("uuid", ""),
                            "source_kind": source_kind,
                            "matched_in": matched_in,
                        }
                        if error is not None:
                            meta["error"] = error[:2000]
                        yield Record(
                            agent=agent_label,
                            session_id=session_id,
                            ts=entry.get("timestamp", ""),
                            role=role,
                            content=_snippet_around(text, pattern, cs),
                            source_path=str(jsonl),
                            metadata=meta,
                            line=lineno,
                            match_text=text,
                        )
        except OSError:
            continue


def _claude_entry_parts(entry: dict) -> tuple[list[tuple[str, str]], str | None]:
    """Every searchable piece of one Claude JSONL entry, tagged by where it came from.

    Conversation text alone is not the history: the work lives in tool calls
    (``tool_use`` name + input), their output (``tool_result``) and the top-level
    ``toolUseResult``. Per-match search therefore reads the tool blocks too:
    scan only ``text`` and a command or its output is unfindable, both in live
    sessions and in the archive.

    Returns the parts AND the harness's own failure flag: a ``tool_result`` block
    with ``is_error`` true. Reading the output but discarding the verdict on it
    left search unable to tell a failed tool call from a successful one — the
    whole point of ``metadata["error"]``, which ``search_pi`` has carried since
    #45. An entry with several flagged results joins them.
    """
    msg = entry.get("message") or {}
    blocks = msg.get("content")
    parts: list[tuple[str, str]] = []
    flagged: list[str] = []
    if isinstance(blocks, list):
        for b in blocks:
            if not isinstance(b, dict):
                parts.append(("text", str(b)))
                continue
            bt = b.get("type")
            if bt == "text":
                parts.append(("text", b.get("text", "")))
            elif bt == "tool_use":
                inp = json.dumps(b.get("input") or {}, ensure_ascii=False)
                parts.append(("tool_use", f"[tool_use {b.get('name', '')}] {inp}"))
            elif bt == "tool_result":
                rc = b.get("content")
                if isinstance(rc, list):
                    rc = " ".join(
                        x.get("text", "") if isinstance(x, dict) else str(x) for x in rc
                    )
                parts.append(("tool_result", f"[tool_result] {rc or ''}"))
                if b.get("is_error"):
                    # A flagged result with NO output still gets a non-empty
                    # error: the extractor reads an empty string as "not
                    # flagged", so the flag would be lost. Mirrors pi's
                    # "isError (empty tool result)".
                    flagged.append(str(rc or "").strip() or "is_error (empty tool result)")
    else:
        parts.append(("text", str(blocks or entry.get("text", ""))))
    tur = entry.get("toolUseResult")  # stdout/stderr kept outside message.content
    if tur is not None:
        raw = tur if isinstance(tur, str) else json.dumps(tur, ensure_ascii=False)
        parts.append(("tool_result", f"[tool_result] {raw}"))
    return parts, ("\n".join(flagged) if flagged else None)


def _snippet_around(text: str, pattern: str, cs: bool, width: int = 2000) -> str:
    """Up to ``width`` chars of ``text`` that contain the first match (tool output
    can be long; a fixed head would cut the match off)."""
    if len(text) <= width:
        return text
    m = _compile_pattern(pattern, cs).search(text)
    start = 0 if m is None else max(0, m.start() - width // 4)
    return text[start:start + width]


def search_claude(pattern: str, cs: bool, cutoff: float | None) -> Iterator[Record]:
    yield from _iter_claude_jsonl(
        CLAUDE_PROJECTS, "claude", "jsonl", pattern, cs, cutoff
    )
    # Sessions Claude Code has already deleted (cleanupPeriodDays) live on in the archive.
    yield from _iter_claude_jsonl(
        claude_archive(), "claude", "archive", pattern, cs, cutoff, CLAUDE_PROJECTS
    )


def search_claude_backups(
    pattern: str, cs: bool, cutoff: float | None
) -> Iterator[Record]:
    yield from _iter_claude_jsonl(
        CLAUDE_BACKUPS, "claude", "backup", pattern, cs, cutoff
    )


def search_claude_specstory(
    pattern: str, cs: bool, cutoff: float | None
) -> Iterator[Record]:
    """SpecStory MD files under any ~/dev/<repo>/.specstory/ directory.

    Matches the bash legacy: `find $DEV -path '*/.specstory/*.md'` — any .md
    under any .specstory dir (including history/ subdirs).
    """
    if not DEV_ROOT.exists():
        return
    for md in DEV_ROOT.rglob("*.md"):
        if "/.specstory/" not in str(md):
            continue
        if not _file_within(md, cutoff):
            continue
        try:
            text_all = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text_all.splitlines()
        session_id = md.stem
        for lineno, line in enumerate(lines, start=1):
            if _matches(line, pattern, cs):
                yield Record(
                    agent="claude",
                    session_id=session_id,
                    ts=_iso(md.stat().st_mtime),
                    role="specstory",
                    content=line[:2000],
                    source_path=str(md),
                    metadata={"source_kind": "specstory"},
                    line=lineno,
                    match_text=line,
                )


# --------------------- non-Claude parsers --------------------- #


def _codex_rollout_records(
    rollouts: list[Path], pattern: str, cs: bool, cutoff: float | None, archive: bool
) -> Iterator[Record]:
    """Records from Codex ``rollout-*.jsonl`` files, via the codex adapter's line parser."""
    from sio.adapters.codex.adapter import _event_from_line

    for fp in rollouts:
        if not _file_within(fp, cutoff):
            continue
        if archive and _live_copy_exists(fp):
            continue
        call_names: dict[str, str] = {}
        try:
            with fp.open(encoding="utf-8", errors="replace") as fh:
                for lineno, raw in enumerate(fh, start=1):
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ev = _event_from_line(obj, call_names)
                    if ev is None:
                        continue
                    error = getattr(ev, "error", None)
                    if not _matches(ev.content, pattern, cs) and not (
                        error and _matches(error, pattern, cs)
                    ):
                        continue
                    meta: dict = {"store": "rollout", "entry_type": obj.get("type")}
                    if ev.tool:
                        meta["tool"] = ev.tool
                    if error is not None:
                        meta["error"] = error[:2000]
                    yield Record(
                        agent="codex",
                        session_id=fp.stem,
                        ts=ev.ts,
                        role=ev.role,
                        content=ev.content[:2000],
                        source_path=str(fp),
                        metadata=meta,
                        line=lineno,
                        match_text=ev.content or error or "",
                    )
        except OSError:
            continue


def search_codex(
    pattern: str, cs: bool, cutoff: float | None, archive: bool = False
) -> Iterator[Record]:
    """Search Codex CLI transcripts.

    Rollouts live at ``~/.codex/sessions/YYYY/MM/DD/rollout-<ts>-<uuid>.jsonl``
    and are normalised by the EXTRACT adapter's line parser, so search and mine
    agree on every event. The session id is the file stem, the same id the
    adapter path stamps. ``history.jsonl`` holds only typed prompts keyed by the
    bare uuid; its lines are used only for sessions with no rollout file, so one
    session never gets two ids.
    """
    sessions_dir = _store(HOME / ".codex" / "sessions", archive)
    rollouts = sorted(sessions_dir.rglob("rollout-*.jsonl")) if sessions_dir.exists() else []
    rollout_uuids = {fp.stem[-36:] for fp in rollouts}
    yield from _codex_rollout_records(rollouts, pattern, cs, cutoff, archive)

    hist = _store(HOME / ".codex" / "history.jsonl", archive)
    if hist.exists() and _file_within(hist, cutoff):
        try:
            with hist.open(encoding="utf-8", errors="replace") as fh:
                for lineno, raw in enumerate(fh, start=1):
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        entry = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("session_id", "") in rollout_uuids:
                        continue
                    text = entry.get("text", "")
                    # drops empty content by design (see _matches); no harness flag here yet
                    if _matches(text, pattern, cs):
                        yield Record(
                            agent="codex",
                            session_id=entry.get("session_id", ""),
                            ts=_iso(entry.get("ts")),
                            role="user",
                            content=text[:2000],
                            source_path=str(hist),
                            metadata={"store": "history"},
                            line=lineno,
                            match_text=text,
                        )
        except OSError:
            pass

    if not sessions_dir.exists():
        return
    for fp in sessions_dir.glob("rollout-*.json"):
        if not _file_within(fp, cutoff):
            continue
        if archive and _live_copy_exists(fp):
            continue
        try:
            data = json.loads(fp.read_text(encoding="utf-8", errors="replace"))
        except (json.JSONDecodeError, OSError):
            continue
        ts = (data.get("session") or {}).get("timestamp", "")
        session_id = fp.stem
        text = json.dumps(data, ensure_ascii=False)
        # drops empty content by design (see _matches); no harness flag here yet
        if _matches(text, pattern, cs):
            yield Record(
                agent="codex",
                session_id=session_id,
                ts=ts,
                role="session",
                content=text[:2000],
                source_path=str(fp),
                metadata={"store": "rollout"},
                match_text=text,
            )


GOOSE_DB = HOME / ".local" / "share" / "goose" / "sessions" / "sessions.db"
OPENCODE_DB = HOME / ".local" / "share" / "opencode" / "opencode.db"


def _goose_content_text(content_json: str | None) -> str:
    """Join the ``text`` of a goose ``content_json`` block array into one string."""
    if not content_json:
        return ""
    try:
        blocks = json.loads(content_json)
    except json.JSONDecodeError:
        return str(content_json)
    if isinstance(blocks, list):
        return " ".join(
            b.get("text", "") if isinstance(b, dict) else str(b) for b in blocks
        )
    return str(blocks)


def search_goose(
    pattern: str, cs: bool, cutoff: float | None, archive: bool = False
) -> Iterator[Record]:
    """Search Goose CLI session transcripts (SQLite, WAL mode).

    Storage: ``~/.local/share/goose/sessions/sessions.db`` — ``messages`` holds
    one row per turn (session_id, role, content_json, created_timestamp epoch
    SECONDS); content_json is a JSON array of blocks (join the ``text`` of
    ``{"type":"text",...}`` blocks).
    """
    db = _store(GOOSE_DB, archive)
    if not db.exists():
        return
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro&immutable=0", uri=True)
    except (sqlite3.Error, OSError):
        return
    try:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            "SELECT session_id, role, content_json, created_timestamp, "
            "message_id FROM messages ORDER BY created_timestamp ASC"
        )
        for row in cursor:
            ts = row["created_timestamp"]
            if cutoff is not None and (ts or 0) < cutoff:
                continue
            text = _goose_content_text(row["content_json"])
            # drops empty content by design (see _matches); no harness flag here yet
            if not _matches(text, pattern, cs):
                continue
            yield Record(
                agent="goose",
                session_id=row["session_id"],
                ts=_iso(ts),
                role=row["role"] or "unknown",
                content=text[:2000],
                source_path=str(db),
                metadata={"source_kind": "sqlite", "message_id": row["message_id"]},
                match_text=text,
            )
    except sqlite3.Error:
        return
    finally:
        conn.close()


def _opencode_part_text(data_json: str | None) -> str:
    """Return the ``text`` of an opencode ``part.data`` block, else "".

    Only ``{"type":"text",...}`` parts carry searchable content — reasoning /
    step-start / step-finish / tool parts return "".
    """
    if not data_json:
        return ""
    try:
        obj = json.loads(data_json)
    except json.JSONDecodeError:
        return ""
    if isinstance(obj, dict) and obj.get("type") == "text":
        return str(obj.get("text", "") or "")
    return ""


def _opencode_role(data_json: str | None) -> str:
    """Return the ``role`` of an opencode ``message.data`` blob, else "unknown"."""
    if not data_json:
        return "unknown"
    try:
        obj = json.loads(data_json)
    except json.JSONDecodeError:
        return "unknown"
    if isinstance(obj, dict):
        return str(obj.get("role") or "unknown")
    return "unknown"


def search_opencode(
    pattern: str, cs: bool, cutoff: float | None, archive: bool = False
) -> Iterator[Record]:
    """Search OpenCode session transcripts (SQLite).

    Storage: ``~/.local/share/opencode/opencode.db`` — ``message`` holds one
    row per turn (id, session_id, data JSON w/ top-level ``role``, time_created
    epoch MILLISECONDS); ``part`` holds a message's sub-parts (data JSON; only
    ``type=="text"`` parts are searchable — reasoning/step-start/step-finish/
    tool parts are skipped).
    """
    db = _store(OPENCODE_DB, archive)
    if not db.exists():
        return
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro&immutable=0", uri=True)
    except (sqlite3.Error, OSError):
        return
    try:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            "SELECT p.id AS part_id, p.data AS part_data, p.time_created AS ts, "
            "p.session_id AS session_id, m.data AS message_data "
            "FROM part p JOIN message m ON m.id = p.message_id "
            "ORDER BY p.time_created ASC"
        )
        for row in cursor:
            ts_ms = row["ts"]
            if cutoff is not None and ((ts_ms or 0) / 1000.0) < cutoff:
                continue
            text = _opencode_part_text(row["part_data"])
            # drops empty content by design (see _matches); no harness flag here yet
            if not text or not _matches(text, pattern, cs):
                continue
            yield Record(
                agent="opencode",
                session_id=row["session_id"],
                ts=_iso(ts_ms),
                role=_opencode_role(row["message_data"]),
                content=text[:2000],
                source_path=str(db),
                metadata={"source_kind": "sqlite", "message_id": row["part_id"]},
                match_text=text,
            )
    except sqlite3.Error:
        return
    finally:
        conn.close()


def _gemini_text(content) -> str:
    """Text of a gemini message ``content``: a string or a list of ``{text}`` parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("text")
        )
    return json.dumps(content) if content else ""


def _gemini_tool_output(result) -> str:
    """Output text of a gemini tool call ``result`` (a list of functionResponse parts)."""
    parts = []
    for item in result or []:
        resp = (item or {}).get("functionResponse", {}).get("response", {})
        out = resp.get("output", resp.get("error", resp)) if isinstance(resp, dict) else resp
        parts.append(out if isinstance(out, str) else json.dumps(out))
    return "\n".join(p for p in parts if p)


def _gemini_jsonl_records(fp: Path, pattern: str, cs: bool) -> Iterator[Record]:
    """Records from one gemini ``session-*.jsonl`` transcript.

    Line 1 is a header (``sessionId``, ``projectHash``); later lines are
    messages (``type`` user | gemini | info) or ``$set`` updates. A ``$set``
    holding ``messages`` is a snapshot that replaces the list so far; other
    ``$set`` fields are metadata and are skipped. A gemini message's
    ``toolCalls`` become one assistant record per call (``metadata.tool``,
    JSON args) and one tool record with its output; a status other than
    ``success`` is the harness failure flag.
    The session id is the file stem, the id ``from_path`` and live discovery
    give the same file.
    """
    session_id = fp.stem
    proj = ""
    try:
        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    messages: list[tuple[int, dict]] = []
    for n, line in enumerate(lines, 1):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if "sessionId" in obj and "type" not in obj:
            proj = obj.get("projectHash", "")
        elif isinstance((obj.get("$set") or {}).get("messages"), list):
            messages = [(n, m) for m in obj["$set"]["messages"] if isinstance(m, dict)]
        elif obj.get("type"):
            messages.append((n, obj))
    for n, msg in messages:
        msg_type = msg["type"] if msg.get("type") else None
        if not msg_type:
            continue
        ts = msg.get("timestamp", "")
        role = {"gemini": "assistant", "user": "user", "info": "info"}.get(msg_type, msg_type)
        meta = {"project_hash": proj}
        text = _gemini_text(msg.get("content"))
        if _matches(text, pattern, cs):
            yield Record(
                agent="gemini", session_id=session_id, ts=ts, role=role,
                content=text[:2000], source_path=str(fp), metadata=dict(meta),
                line=n, match_text=text,
            )
        for call in msg.get("toolCalls") or []:
            if not isinstance(call, dict):
                continue
            name = call.get("name") or "tool"
            args = json.dumps(call.get("args") or {}, ensure_ascii=False)
            if _matches(args, pattern, cs):
                yield Record(
                    agent="gemini", session_id=session_id, ts=call.get("timestamp") or ts,
                    role="assistant", content=args[:2000], source_path=str(fp),
                    metadata={**meta, "tool": name}, line=n, match_text=args,
                )
            output = _gemini_tool_output(call.get("result"))
            status = call.get("status")
            failed = bool(status) and status != "success"
            if failed or _matches(output, pattern, cs):
                tool_meta = {**meta, "tool": name}
                if failed:
                    tool_meta["error"] = output or f"status: {status}"
                yield Record(
                    agent="gemini", session_id=session_id, ts=call.get("timestamp") or ts,
                    role="tool", content=output[:2000], source_path=str(fp),
                    metadata=tool_meta, line=n, match_text=output,
                )


def search_gemini(
    pattern: str, cs: bool, cutoff: float | None, archive: bool = False
) -> Iterator[Record]:
    root = _store(HOME / ".gemini" / "tmp", archive)
    if not root.exists():
        return
    for fp in root.rglob("session-*.jsonl"):
        if not _file_within(fp, cutoff):
            continue
        if archive and _live_copy_exists(fp):
            continue
        yield from _gemini_jsonl_records(fp, pattern, cs)
    for fp in root.rglob("session-*.json"):
        if not _file_within(fp, cutoff):
            continue
        if archive and _live_copy_exists(fp):
            continue
        try:
            data = json.loads(fp.read_text(encoding="utf-8", errors="replace"))
        except (json.JSONDecodeError, OSError):
            continue
        session_id = data.get("sessionId", fp.stem)
        proj = data.get("projectHash", "")
        for msg in data.get("messages", []) or []:
            text = msg.get("content", "")
            if not isinstance(text, str):
                text = json.dumps(text)
            # drops empty content by design (see _matches); no harness flag here yet
            if _matches(text, pattern, cs):
                msg_type = msg.get("type", "unknown")
                role = {"gemini": "assistant", "user": "user", "info": "info"}.get(
                    msg_type, msg_type
                )
                yield Record(
                    agent="gemini",
                    session_id=session_id,
                    ts=msg.get("timestamp", ""),
                    role=role,
                    content=text[:2000],
                    source_path=str(fp),
                    metadata={"project_hash": proj},
                    match_text=text,
                )


def search_aider(pattern: str, cs: bool, cutoff: float | None) -> Iterator[Record]:
    if not DEV_ROOT.exists():
        return
    for fp in DEV_ROOT.rglob(".aider.chat.history.md"):
        if "/node_modules/" in str(fp) or "/.git/" in str(fp):
            continue
        if not _file_within(fp, cutoff):
            continue
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        blocks = re.split(r"^#### ", text, flags=re.MULTILINE)
        repo = str(fp.parent)
        session_id = repo
        for block in blocks:
            if not block.strip():
                continue
            if _matches(block, pattern, cs):
                lines = block.splitlines()
                head = lines[0] if lines else ""
                role = "user" if head and not head.startswith("---") else "mixed"
                yield Record(
                    agent="aider",
                    session_id=session_id,
                    ts=_iso(fp.stat().st_mtime, fallback=""),
                    role=role,
                    content=block[:2000],
                    source_path=str(fp),
                    metadata={"repo": repo},
                    match_text=block,
                )


def _promptchain_session_names(root: Path | None = None) -> dict[str, str]:
    """Map session-uuid -> friendly name from the PromptChain sessions.db.

    Best-effort: the transcripts live under <uuid>/messages.jsonl but the DB
    holds the human name (default/dogfood/...). Returns {} if the DB is absent
    or unreadable so search still works off the dir names alone.
    """
    db = (root or HOME / ".promptchain" / "sessions") / "sessions.db"
    if not db.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT id, name FROM sessions").fetchall()
        finally:
            conn.close()
        return {str(sid): str(name) for sid, name in rows}
    except sqlite3.Error:
        return {}


def search_promptchain(
    pattern: str, cs: bool, cutoff: float | None, archive: bool = False
) -> Iterator[Record]:
    """Search the PromptChain TUI/CLI coding-agent transcripts.

    Layout: ~/.promptchain/sessions/<uuid>/messages.jsonl — one JSON object per
    turn ({role, content, timestamp, metadata}). ``timestamp`` is a stringified
    epoch and ``metadata`` is a Python-repr string (single quotes), so both are
    parsed defensively.
    """
    root = _store(HOME / ".promptchain" / "sessions", archive)
    if not root.exists():
        return
    names = _promptchain_session_names(root)
    for session_dir in sorted(root.iterdir()):
        if not session_dir.is_dir():
            continue
        fp = session_dir / "messages.jsonl"
        if not fp.exists() or not _file_within(fp, cutoff):
            continue
        if archive and _live_copy_exists(fp):
            continue
        # The directory uuid is the session id: display names repeat (most are
        # "default"), so a name would merge separate sessions into one.
        uuid = session_dir.name
        session_id = uuid
        try:
            with fp.open(encoding="utf-8", errors="replace") as fh:
                for lineno, raw in enumerate(fh, start=1):
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        entry = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    text = entry.get("content", "") or ""
                    # drops empty content by design (see _matches); no harness flag here yet
                    if not _matches(text, pattern, cs):
                        continue
                    ts_raw = entry.get("timestamp")
                    try:
                        ts = _iso(float(ts_raw)) if ts_raw is not None else ""
                    except (TypeError, ValueError):
                        ts = ""
                    meta = {"uuid": uuid, "session_name": names.get(uuid, "")}
                    # metadata is a repr-string; pull model_name if present.
                    raw_meta = entry.get("metadata")
                    if isinstance(raw_meta, str) and "model_name" in raw_meta:
                        m = re.search(r"model_name['\"]?\s*[:=]\s*['\"]([^'\"]+)", raw_meta)
                        if m:
                            meta["model_name"] = m.group(1)
                    yield Record(
                        agent="promptchain",
                        session_id=session_id,
                        ts=ts,
                        role=entry.get("role", "unknown"),
                        content=text[:2000],
                        source_path=str(fp),
                        metadata=meta,
                        line=lineno,
                        match_text=text,
                    )
        except OSError:
            continue


def _kimi_text_and_role(obj: dict) -> tuple[str, str] | None:
    """Extract (text, role) from a searchable kimi wire.jsonl record, else None.

    Only two record types carry human-readable content: ``context.append_message``
    (message.role + message.content, a list of {"type":"text","text":...} blocks,
    occasionally a plain string) and ``turn.prompt`` (obj.input, same block shape;
    role comes from ``obj.origin.kind``, default "user"). Everything else (loop
    events, llm.request, usage.record, permission/tool/plan_mode bookkeeping,
    turn.cancel/steer) is noise and returns None.
    """
    rtype = obj.get("type")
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
        return text, role
    if rtype == "turn.prompt":
        blocks = obj.get("input")
        if isinstance(blocks, list):
            text = " ".join(
                b.get("text", "") if isinstance(b, dict) else str(b) for b in blocks
            )
        else:
            text = str(blocks or "")
        role = (obj.get("origin") or {}).get("kind") or "user"
        return text, role
    return None


def _kimi_ts(obj: dict) -> str:
    """Convert kimi's epoch-milliseconds ``time`` field to ISO-8601 UTC."""
    ms = obj.get("time")
    if ms is None:
        return ""
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def search_kimi(
    pattern: str, cs: bool, cutoff: float | None, archive: bool = False
) -> Iterator[Record]:
    """Search Kimi Code CLI transcripts.

    Layout: ``~/.kimi-code/sessions/<workspace>/session_<uuid>/agents/<agent>/
    wire.jsonl`` — one JSON object per line, one or more agents per session
    (``main`` is primary). Only ``context.append_message`` / ``turn.prompt``
    lines are searchable content; the rest is skipped (see
    ``_kimi_text_and_role``).
    """
    root = _store(HOME / ".kimi-code" / "sessions", archive)
    if not root.exists():
        return
    for wire in root.rglob("wire.jsonl"):
        if not _file_within(wire, cutoff):
            continue
        if archive and _live_copy_exists(wire):
            continue
        # agents/<agent>/wire.jsonl -> parents[0]=<agent>, [1]=agents, [2]=session_<uuid>
        session_id = wire.parents[2].name if len(wire.parents) >= 3 else wire.parent.name
        agent_dir = wire.parent.name
        try:
            with wire.open(encoding="utf-8", errors="replace") as fh:
                for lineno, raw in enumerate(fh, start=1):
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    extracted = _kimi_text_and_role(obj)
                    if extracted is None:
                        continue
                    text, role = extracted
                    # drops empty content by design (see _matches); no harness flag here yet
                    if not _matches(text, pattern, cs):
                        continue
                    yield Record(
                        agent="kimi",
                        session_id=session_id,
                        ts=_kimi_ts(obj),
                        role=role,
                        content=text[:2000],
                        source_path=str(wire),
                        metadata={"agent_dir": agent_dir, "source_kind": "kimi"},
                        line=lineno,
                        match_text=text,
                    )
        except OSError:
            continue


def search_pi(
    pattern: str, cs: bool, cutoff: float | None, archive: bool = False
) -> Iterator[Record]:
    yield from _search_pi_format("pi", ".pi", pattern, cs, cutoff, archive)


def search_omp(
    pattern: str, cs: bool, cutoff: float | None, archive: bool = False
) -> Iterator[Record]:
    """Search omp (oh-my-pi, a pi fork) transcripts: pi's format v3 under
    ``~/.omp/agent/sessions/<cwd-encoded-dir>/<iso-ts>_<uuid>.jsonl``."""
    yield from _search_pi_format("omp", ".omp", pattern, cs, cutoff, archive)


def _search_pi_format(
    agent: str,
    home_dir: str,
    pattern: str,
    cs: bool,
    cutoff: float | None,
    archive: bool,
) -> Iterator[Record]:
    """Search pi coding-agent transcripts.

    Layout: ``~/.pi/agent/sessions/<cwd-encoded-dir>/<iso-ts>_<uuid>.jsonl``
    — one JSON object per line, one file per session. The session id is the
    file stem (``<iso-ts>_<uuid>``, the same convention codex uses), so a
    ``--files`` path round-trips through ``from_path`` / ``manifest_from_handle``
    without special-casing. Normalisation is shared with the EXTRACT adapter
    (:mod:`sio.adapters.pi.adapter`) so search and mine agree on every event:
    user/assistant text, tool calls (``metadata["tool"]``), tool results, and
    ``isError`` results (``metadata["error"]`` carries the failure text).
    """
    from sio.adapters.pi.adapter import events_from_entry

    root = _store(HOME / home_dir / "agent" / "sessions", archive)
    if not root.exists():
        return
    for fp in root.rglob("*.jsonl"):
        if not _file_within(fp, cutoff):
            continue
        if archive and _live_copy_exists(fp):
            continue
        session_id = fp.stem
        call_names: dict[str, str] = {}
        try:
            with fp.open(encoding="utf-8", errors="replace") as fh:
                for lineno, raw in enumerate(fh, start=1):
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    for ev in events_from_entry(obj, call_names):
                        # A harness-flagged failure (isError toolResult, a
                        # non-zero `!cmd` exit) survives even with empty
                        # content: the bulk miner reads through this parser,
                        # and the flag is the signal. An event that is neither
                        # flagged nor has content is still dropped.
                        if not _matches(ev.content, pattern, cs) and not (
                            ev.error and _matches(ev.error, pattern, cs)
                        ):
                            continue
                        meta: dict = {"source_kind": agent, "entry_type": obj.get("type")}
                        if ev.tool:
                            meta["tool"] = ev.tool
                        if ev.error is not None:
                            meta["error"] = ev.error[:2000]
                        yield Record(
                            agent=agent,
                            session_id=session_id,
                            ts=ev.ts,
                            role=ev.role,
                            content=ev.content[:2000],
                            source_path=str(fp),
                            metadata=meta,
                            line=lineno,
                            match_text=ev.content or ev.error or "",
                        )
        except OSError:
            continue


def search_dsh(
    pattern: str, cs: bool, cutoff: float | None, archive: bool = False
) -> Iterator[Record]:
    """Search dsh (DeepSeek Harness) transcripts.

    Layout: ``~/.dsh/sessions/<encoded-cwd>/<session-id>/session.v4.jsonl.zstd``.
    The session id is the directory name, the id ``from_path`` and the adapter
    give the same file. Normalisation is shared with the EXTRACT adapter
    (:mod:`sio.adapters.dsh.adapter`); a flagged tool result survives even with
    empty content, as in the pi parser. ``archive`` is accepted for a uniform
    signature; dsh stores are not archived.
    """
    from sio.adapters.dsh.adapter import events_from_entry, open_session_lines

    root = HOME / ".dsh" / "sessions"
    if archive or not root.exists():
        return
    for fp in root.rglob("session*.jsonl*"):
        if not _file_within(fp, cutoff):
            continue
        session_id = fp.parent.name
        call_names: dict[str, str] = {}
        try:
            with open_session_lines(str(fp)) as fh:
                for lineno, raw in enumerate(fh, start=1):
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    for ev in events_from_entry(obj, call_names):
                        if not _matches(ev.content, pattern, cs) and not (
                            ev.error and _matches(ev.error, pattern, cs)
                        ):
                            continue
                        meta: dict = {"source_kind": "dsh", "entry_type": obj.get("type")}
                        if ev.tool:
                            meta["tool"] = ev.tool
                        if ev.error is not None:
                            meta["error"] = ev.error[:2000]
                        yield Record(
                            agent="dsh",
                            session_id=session_id,
                            ts=ev.ts,
                            role=ev.role,
                            content=ev.content[:2000],
                            source_path=str(fp),
                            metadata=meta,
                            line=lineno,
                            match_text=ev.content or ev.error or "",
                        )
        except (OSError, RuntimeError) as exc:
            print(f"[sio search] dsh: cannot read {fp}: {exc}", file=sys.stderr)
            continue


PARSERS = {
    "claude": search_claude,
    "codex": search_codex,
    "goose": search_goose,
    "opencode": search_opencode,
    "gemini": search_gemini,
    "aider": search_aider,
    "promptchain": search_promptchain,
    "kimi": search_kimi,
    "pi": search_pi,
    "omp": search_omp,
    "dsh": search_dsh,
}

#: Agents whose stores ``sio archive sync`` keeps (claude handles its own, see search_claude).
ARCHIVED_AGENTS = {"codex", "goose", "opencode", "gemini", "promptchain", "kimi", "pi", "omp"}


def with_archive(parse):
    """Search ``parse``'s live store, then SIO's archived copy of it.

    Archived per-session files are skipped while their live copy exists (inside the
    parsers). Shared stores (codex history.jsonl, goose/opencode SQLite) exist in both
    places, so a message already seen live is dropped here. Archive-only hits carry
    ``metadata["archived"] = True``.
    """

    @functools.wraps(parse)
    def run(pattern: str, cs: bool, cutoff: float | None) -> Iterator[Record]:
        seen: set[tuple[str, str, str, str]] = set()
        for rec in parse(pattern, cs, cutoff):
            seen.add((rec.session_id, rec.ts, rec.role, rec.content[:200]))
            yield rec
        for rec in parse(pattern, cs, cutoff, archive=True):
            if (rec.session_id, rec.ts, rec.role, rec.content[:200]) in seen:
                continue
            rec.metadata = {**(rec.metadata or {}), "archived": True}
            yield rec

    return run


def search_parser(agent: str):
    """The parser ``sio search`` uses for ``agent``: live store plus SIO's archive."""
    parse = PARSERS[agent]
    return with_archive(parse) if agent in ARCHIVED_AGENTS else parse


# --------------------- fast path (ripgrep short-circuit) --------------------- #


def _rg_path() -> str | None:
    return shutil.which("rg")


def _find_recent(dirpath: Path, days: int, glob: str) -> list[str]:
    """Find files matching glob under dirpath, optionally filtered by mtime."""
    if not dirpath.exists():
        return []
    cutoff = time.time() - days * 86400 if days > 0 else None
    out = []
    for fp in dirpath.rglob(glob):
        if cutoff is not None and fp.stat().st_mtime < cutoff:
            continue
        out.append(str(fp))
    return out


def _find_specstory(days: int) -> list[str]:
    if not DEV_ROOT.exists():
        return []
    cutoff = time.time() - days * 86400 if days > 0 else None
    out = []
    for md in DEV_ROOT.rglob("*.md"):
        if "/.specstory/" not in str(md):
            continue
        if cutoff is not None and md.stat().st_mtime < cutoff:
            continue
        out.append(str(md))
    return out


_RG_MATCH_LINE = re.compile(r"^[^:\n]+:\d+:")
_RG_LINE_PREFIX = re.compile(r"^[^:\n]+[:-]\d+[:-]")

# A transcript JSONL line can run to tens of thousands of characters. With a
# cap in force, a longer line is cut to a window around the match.
MAX_LINE_CHARS = 600
LINE_WINDOW = 250


def _window_line(line: str, needle: re.Pattern[str] | None) -> str:
    """Shorten one ripgrep line to its path:lineno prefix plus a window on the match."""
    body = line.rstrip("\n")
    if len(body) <= MAX_LINE_CHARS:
        return line
    m = _RG_LINE_PREFIX.match(body)
    prefix, text = (body[: m.end()], body[m.end():]) if m else ("", body)
    hit = needle.search(text) if needle else None
    centre = hit.start() if hit else 0
    start = max(0, centre - LINE_WINDOW)
    end = min(len(text), centre + LINE_WINDOW)
    head = f"[…{start} chars omitted…]" if start else ""
    tail = f"[…{len(text) - end} chars omitted…]" if end < len(text) else ""
    return f"{prefix}{head}{text[start:end]}{tail}\n"


def _cap_fast_output(
    out: str,
    limit: int,
    *,
    by_line: bool,
    pattern: str = "",
    case_sensitive: bool = False,
) -> tuple[str, bool]:
    """Cut ripgrep output to *limit* results; return (text, was_truncated).

    by_line: --files / --count output, one result per line.
    Otherwise: -n -C output, where a result is a match line (path:lineno:) and
    context lines (path-lineno-) and "--" separators belong to the match before.
    The cut falls on the separator ahead of the first match past the cap, so it
    also drops that match's leading context. Each kept line longer than
    MAX_LINE_CHARS is cut to a window on the match (see _window_line).
    limit 0 returns the output untouched.
    """
    if not limit or not out:
        return out, False
    lines = out.splitlines(keepends=True)
    if by_line:
        if len(lines) <= limit:
            return out, False
        return "".join(lines[:limit]), True
    try:
        needle = re.compile(pattern, 0 if case_sensitive else re.IGNORECASE)
    except re.error:
        needle = re.compile(re.escape(pattern), 0 if case_sensitive else re.IGNORECASE)
    kept: list[str] = []
    seen = 0
    last_sep = None
    for line in lines:
        if line.rstrip("\n") == "--":
            last_sep = len(kept)
        elif _RG_MATCH_LINE.match(line):
            seen += 1
            if seen > limit:
                cut = last_sep if last_sep is not None else len(kept)
                return "".join(kept[:cut]), True
            last_sep = None  # only a separator AFTER the last kept match may be the cut
        kept.append(_window_line(line, needle))
    return "".join(kept), False


def fast_path(args: argparse.Namespace) -> int:
    """Ripgrep short-circuit for claude-native search. Returns exit code.

    Preserves the ~189ms hot path the legacy bash tool delivered. Activates
    when --fast is set (implied by text output when --agent claude). Output mirrors the
    legacy ripgrep-style text format byte-for-byte enough that existing
    grep-the-output callers keep working.
    """
    rg = _rg_path()
    if rg is None:
        print(
            "# WARN: ripgrep not found; falling back to python parser",
            file=sys.stderr,
        )
        return 1  # signal to caller: fall back

    files_raw: list[str] = []
    if args.specstory:
        files_raw += _find_specstory(args.recent)
    else:
        if args.search_jsonl:
            files_raw += _find_recent(CLAUDE_PROJECTS, args.recent, "*.jsonl")
            arch = claude_archive()
            files_raw += [
                f for f in _find_recent(arch, args.recent, "*.jsonl")
                if archived_only(CLAUDE_PROJECTS, Path(f).relative_to(arch))
            ]
        if args.backups or args.all:
            files_raw += _find_recent(CLAUDE_BACKUPS, args.recent, "*.jsonl")
        if args.all:
            files_raw += _find_specstory(args.recent)

    if not files_raw:
        print("# Total matches: 0  (no files in scope)", file=sys.stderr)
        return 2

    # B3: emit newest-first, matching the python path's contract.
    #
    # `--sortr=modified` does NOT do this for us: rg's --sort/--sortr only apply
    # when ripgrep performs its OWN directory traversal. We hand it an explicit
    # file list, for which the flag is a silent no-op — verified on rg 13.0.0,
    # where `rg --sortr=modified NEEDLE -- old.txt new.txt` emits old first while
    # the same flag on a directory arg correctly emits new first.
    #
    # So sort the list ourselves, and pin -j1 so rg's OUTPUT order equals the
    # INPUT order (parallel workers otherwise emit in completion order — the
    # reason a bare pre-sort was insufficient before). -j1 costs nothing we were
    # not already paying: sorting makes rg single-threaded anyway.
    def _mtime(path: str) -> float:
        try:
            return os.stat(path).st_mtime
        except OSError:  # vanished mid-run — sort it last rather than crash
            return 0.0

    files: list[str] = sorted(files_raw, key=_mtime, reverse=True)

    # -H forces the path prefix even when exactly one file is in scope (rg omits
    # it otherwise), so the match-count regex below stays valid for single-file
    # scope (NEW-ISSUE #1: single-file --recent windows reported 0).
    rg_args = [rg, "--no-heading", "--with-filename", "-j1"]
    if not args.case_sensitive:
        rg_args.append("-i")
    if args.files:
        rg_args.append("--files-with-matches")
    elif args.count:
        rg_args.append("--count")
    else:
        rg_args += ["-n", "-C", str(args.context)]

    rg_args += [args.pattern, "--"]
    rg_args += files

    try:
        proc = subprocess.run(
            rg_args,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as e:
        print(f"# WARN: ripgrep failed: {e}", file=sys.stderr)
        return 1

    out = proc.stdout
    out, truncated = _cap_fast_output(
        out,
        args.limit,
        by_line=args.files or args.count,
        pattern=args.pattern,
        case_sensitive=args.case_sensitive,
    )
    if args.clean and not (args.files or args.count):
        out = _clean(out)

    if out:
        sys.stdout.write(out)
    rc = proc.returncode
    # rg: 0=match, 1=no match, 2=error
    if rc == 0:
        # B8 fix: count only real match lines (file:line:content pattern) rather
        # than all output lines (which include rg's "--" context separators and
        # blank context lines from -C).
        if args.files or args.count:
            # In --files mode rg emits one path per file; in --count, "path:N".
            n = out.count("\n") if out else 0
        else:
            # B8 fix: count only real match lines.
            # rg --no-heading -n emits:
            #   match line:   <path>:<lineno>:<content>  — colon separators
            #   context line: <path>-<lineno>-<content>  — dash separators
            #   separator:    --
            # We count lines where the path:lineno: prefix appears at the
            # START (anchored), using a colon immediately after the path and
            # a colon after the lineno digits.  We cannot simply search for
            # ":\d+:" anywhere in the line because JSON content (e.g. ISO
            # timestamps "12:00:00") also matches that pattern.
            # Heuristic: split on the first ":digit+:" occurrence that is
            # preceded by a non-dash character.  A match line's path never
            # contains a bare "-digit-" at the same position, so checking
            # that position 0 to the separator uses only ":" (not "-") works.
            _match_re = _RG_MATCH_LINE
            n = sum(1 for line in out.splitlines() if _match_re.match(line))
        print(
            f"# Total matches: {n}  (claude-fast, {len(files)} files)",
            file=sys.stderr,
        )
        if truncated:
            _report_truncation(["claude-fast"], args.limit)
        return 0
    if rc == 1:
        print(f"# Total matches: 0  (claude-fast, {len(files)} files)", file=sys.stderr)
        return 2
    print(f"# ripgrep exited {rc}: {proc.stderr.strip()}", file=sys.stderr)
    return rc


# --------------------- context window API (FR-003, FR-004) --------------------- #


def turns_from_jsonl(
    path: Path,
    *,
    return_line_map: bool = False,
) -> list[dict] | tuple[list[dict], dict[int, int]]:
    """Parse all turns from a Claude JSONL session file.

    Returns a list of dicts, each with at minimum:
        role    (str) — "user" | "assistant" | "tool" | "system" | "unknown"
        content (str) — full text of the turn (newlines preserved)
        ts      (str) — ISO-8601 timestamp (empty string if absent)
        _src_line (int) — 1-based file line number of this turn (B2 fix)

    Turn boundaries follow the on-disk Claude JSONL format:
    each line is one JSON object representing one message/event.  Blank lines
    and JSON-decode failures are skipped silently (same policy as the main
    parser).  This is role-aware: a multi-line assistant response is ONE turn
    regardless of how many newline characters it contains, unlike rg -C which
    counts raw lines.

    When *return_line_map* is True, also returns a dict mapping 1-based file
    line numbers to 0-based turn indices (B2 fix: allows callers to convert
    ``rec.line`` → correct turn index even when blank/malformed lines exist).
    """
    turns: list[dict] = []
    # B2 fix: map file-line-number (1-based) → turn index (0-based)
    line_to_turn_idx: dict[int, int] = {}
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for lineno, raw in enumerate(fh, start=1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                msg = entry.get("message") or {}
                role = entry.get("type") or msg.get("role") or "unknown"
                content_blocks = msg.get("content")
                if isinstance(content_blocks, list):
                    text = "\n".join(
                        b.get("text", "") if isinstance(b, dict) else str(b)
                        for b in content_blocks
                        if b
                    ).strip()
                else:
                    text = str(content_blocks or entry.get("text", "")).strip()
                turn_idx = len(turns)
                line_to_turn_idx[lineno] = turn_idx
                turns.append(
                    {
                        "role": role,
                        "content": text,
                        "ts": entry.get("timestamp", ""),
                        "uuid": entry.get("uuid", ""),
                        "session_id": entry.get("sessionId", ""),
                        "_src_line": lineno,
                    }
                )
    except OSError:
        pass
    if return_line_map:
        return turns, line_to_turn_idx
    return turns


def turns_around(turns: list[dict], offset: int, n: int) -> list[dict]:
    """Return the ±N turns around *offset* in *turns*, clamped at boundaries.

    Args:
        turns:  Ordered list of turn dicts as returned by ``turns_from_jsonl``.
        offset: Zero-based index of the hit turn within *turns*.
        n:      Number of turns to include on each side of the hit.

    Returns:
        A new list (subset of *turns* by value) spanning
        ``[max(0, offset-n) .. min(len(turns)-1, offset+n)]`` inclusive.
        When n=0, returns exactly ``[turns[offset]]``.
        Raises ``IndexError`` if *offset* is out of range.

    This is DISTINCT from:
    - rg ``-C N`` — which counts raw *lines*, not role-aware turns.
    - ``--session <uuid>`` — which dumps the FULL transcript with no offset.
    """
    if not turns:
        return []
    if offset < 0 or offset >= len(turns):
        raise IndexError(
            f"offset {offset} out of range for transcript of length {len(turns)}"
        )
    start = max(0, offset - n)
    end = min(len(turns) - 1, offset + n)
    return turns[start : end + 1]


def window_for_session(session_path: Path, hit_offset: int, n: int) -> list[dict]:
    """Convenience wrapper: parse *session_path* then return ``turns_around``.

    Args:
        session_path: Path to a Claude JSONL session file.
        hit_offset:   Zero-based turn index of the search hit.
        n:            Context window half-width in turns.

    Returns:
        List of turn dicts (role, content, ts) spanning ±N turns around the hit,
        clamped at transcript boundaries.
    """
    turns_result = turns_from_jsonl(session_path)
    # turns_from_jsonl returns list[dict] by default (return_line_map=False)
    turns: list[dict] = turns_result  # type: ignore[assignment]
    return turns_around(turns, hit_offset, n)


def _emit_window_as_jsonl(
    turns: list[dict],
    session_id: str,
    source_path: str,
    hit_offset: int,
) -> None:
    """Emit the context window as JSONL Records on stdout (FR-003)."""
    for i, turn in enumerate(turns):
        rec = Record(
            agent="claude",
            session_id=session_id,
            ts=turn.get("ts", ""),
            role=turn.get("role", "unknown"),
            content=turn.get("content", ""),
            source_path=source_path,
            metadata={"context_window": True, "hit_offset": hit_offset},
            line=0,
        )
        print(json.dumps(asdict(rec), ensure_ascii=False))


# --------------------- output emitters --------------------- #


def emit_jsonl(rec: Record) -> None:
    d = asdict(rec)
    d.pop("match_text", None)  # internal field — never in on-wire schema
    print(json.dumps(d, ensure_ascii=False))


def emit_text(rec: Record, clean: bool) -> None:
    content = rec.content[:200].replace("\n", " ")
    if clean:
        content = _clean(content)
    line_marker = f":{rec.line}" if rec.line else ""
    print(
        f"[{rec.agent}] {rec.ts}  {rec.role:>9}  {rec.session_id[:30]}\n"
        f"   {content}\n"
        f"   ↳ {rec.source_path}{line_marker}\n"
    )


# --------------------- inventory --------------------- #


def inventory() -> list[tuple[str, str, bool]]:
    checks = [
        ("claude", str(CLAUDE_PROJECTS)),
        ("codex", str(HOME / ".codex/sessions")),
        ("goose", str(GOOSE_DB)),
        ("opencode", str(OPENCODE_DB)),
        ("gemini", str(HOME / ".gemini/tmp")),
        ("aider", str(DEV_ROOT) + " (per-repo .aider.chat.history.md)"),
        ("promptchain", str(HOME / ".promptchain/sessions")),
        ("kimi", str(HOME / ".kimi-code" / "sessions")),
        ("pi", str(HOME / ".pi" / "agent" / "sessions")),
        ("omp", str(HOME / ".omp" / "agent" / "sessions")),
    ]
    rows = []
    for agent, path in checks:
        p = Path(path.split(" ")[0])
        exists = p.exists()
        if agent == "aider" and exists:
            exists = any(True for _ in DEV_ROOT.rglob(".aider.chat.history.md"))
        rows.append((agent, path, exists))
    return rows


# --------------------- session skeleton (discovery view) --------------------- #

# Match-location categories, in priority order (most → least meaningful).
CAT_DISCUSSED = "discussed"  # in a human prompt or assistant prose block
CAT_EDITED = "edited"        # pattern in a tool_use file_path (Write/Edit/Read target)
CAT_COMMAND = "command"      # pattern in a Bash command (non-search)
CAT_OUTPUT = "output"        # pattern in tool_result / toolUseResult text
# Sessions whose ONLY match is the agent searching FOR the pattern are noise,
# not real hits — e.g. a stored `session-search "redpen"` Bash invocation.
_SEARCH_NOISE = "__search_noise__"
_SEARCH_TOOLS_RE = re.compile(r"\b(session-search|sio\s+search|rg|ripgrep|grep|ag)\b")


@dataclass
class SessionHit:
    session_id: str  # = the session UUID (jsonl stem)
    project: str
    ts: str
    label: str
    n_hits: int
    snippet: str
    source_path: str


def _project_name(jsonl: Path) -> str:
    """Friendly project from the encoded project dir, e.g. PromptChain, dev-kid."""
    m = re.search(r"-code-(.+)$", jsonl.parent.name)
    return m.group(1) if m else jsonl.parent.name


def _claude_line_categories(
    entry: dict, pattern: str, cs: bool
) -> tuple[set[str], str]:
    """Return (categories, snippet) for where `pattern` appears in one JSONL entry.

    Unlike the per-match parser (which reads only ``message.content[].text``),
    this also inspects tool_use inputs, tool_result content, and the top-level
    ``toolUseResult`` — the fields that hold real work the agent did. A Bash
    command that is itself a search for the pattern is tagged search-noise.
    """
    cats: set[str] = set()
    snippet = ""

    def note(text: str, cat: str) -> None:
        nonlocal snippet
        if text and _matches(text, pattern, cs):
            cats.add(cat)
            if not snippet or cat == CAT_DISCUSSED:
                snippet = " ".join(text.split())[:160]

    msg = entry.get("message") or {}
    blocks = msg.get("content")
    if isinstance(blocks, list):
        for b in blocks:
            if not isinstance(b, dict):
                note(str(b), CAT_DISCUSSED)
                continue
            btype = b.get("type")
            if btype == "text":
                note(b.get("text", ""), CAT_DISCUSSED)
            elif btype == "tool_use":
                inp = b.get("input") or {}
                fp = (
                    inp.get("file_path")
                    or inp.get("path")
                    or inp.get("notebook_path")
                    or ""
                )
                note(str(fp), CAT_EDITED)
                cmd = str(inp.get("command", ""))
                if cmd and _matches(cmd, pattern, cs):
                    if _SEARCH_TOOLS_RE.search(cmd):
                        cats.add(_SEARCH_NOISE)
                    else:
                        note(cmd, CAT_COMMAND)
            elif btype == "tool_result":
                rc = b.get("content")
                if isinstance(rc, list):
                    rc = " ".join(
                        x.get("text", "") if isinstance(x, dict) else str(x)
                        for x in rc
                    )
                note(str(rc or ""), CAT_OUTPUT)
    elif blocks is not None:
        note(str(blocks), CAT_DISCUSSED)

    tur = entry.get("toolUseResult")  # stdout/stderr outside message.content
    if tur is not None:
        note(
            tur if isinstance(tur, str) else json.dumps(tur, ensure_ascii=False),
            CAT_OUTPUT,
        )

    return cats, snippet


def _label_for(cats: set[str]) -> str | None:
    """Strongest real category, or None if the session only has search-noise."""
    for c in (CAT_DISCUSSED, CAT_EDITED, CAT_COMMAND, CAT_OUTPUT):
        if c in cats:
            return c
    return None


def iter_claude_session_hits(
    pattern: str, cs: bool, cutoff: float | None
) -> Iterator[SessionHit]:
    """Skeleton discovery: one row per SESSION that genuinely touched `pattern`.

    Dedups by session UUID, classifies the strongest match, and drops sessions
    whose only match is the agent searching for the pattern. This is the
    human-facing default — a map of relevant sessions, not a raw match count.
    """
    if not CLAUDE_PROJECTS.exists():
        return
    for jsonl in CLAUDE_PROJECTS.rglob("*.jsonl"):
        if not _file_within(jsonl, cutoff):
            continue
        cats_all: set[str] = set()
        n_hits = 0
        snippet = ""
        latest_ts = ""
        try:
            with jsonl.open(encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        entry = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    cats, snip = _claude_line_categories(entry, pattern, cs)
                    real = cats - {_SEARCH_NOISE}
                    if not real:
                        continue
                    cats_all |= real
                    n_hits += 1
                    if snip and (not snippet or CAT_DISCUSSED in real):
                        snippet = snip
                    ts = entry.get("timestamp", "") or ""
                    if ts > latest_ts:
                        latest_ts = ts
        except OSError:
            continue
        label = _label_for(cats_all)
        if label is None:
            continue
        yield SessionHit(
            session_id=jsonl.stem,
            project=_project_name(jsonl),
            ts=latest_ts,
            label=label,
            n_hits=n_hits,
            snippet=snippet,
            source_path=str(jsonl),
        )


def emit_skeleton(hits: list[SessionHit]) -> int:
    """Print the session-level discovery table. Returns exit code."""
    if not hits:
        print("# no sessions matched", file=sys.stderr)
        return 2
    hits = sorted(hits, key=lambda h: h.ts, reverse=True)
    proj_w = min(max((len(h.project) for h in hits), default=7), 24)
    for h in hits:
        date = h.ts[:10] if h.ts else "—"
        print(
            f"{h.session_id}  {h.project[:proj_w].ljust(proj_w)}  {date}  "
            f"{h.label:<9} ×{h.n_hits}"
        )
        if h.snippet:
            print(f"    {h.snippet}")
    print(
        f"\n# {len(hits)} session(s). Full history: sio search --session <uuid>",
        file=sys.stderr,
    )
    return 0


def _print_transcript_line(entry: dict, clean: bool) -> None:
    msg = entry.get("message") or {}
    role = entry.get("type") or msg.get("role") or "?"
    ts = (entry.get("timestamp", "") or "")[:19]
    blocks = msg.get("content")
    parts: list[str] = []
    if isinstance(blocks, list):
        for b in blocks:
            if not isinstance(b, dict):
                parts.append(str(b))
                continue
            bt = b.get("type")
            if bt == "text":
                parts.append(b.get("text", ""))
            elif bt == "tool_use":
                inp = json.dumps(b.get("input") or {}, ensure_ascii=False)
                parts.append(f"[tool_use {b.get('name', '')}] {inp[:1000]}")
            elif bt == "tool_result":
                rc = b.get("content")
                if isinstance(rc, list):
                    rc = " ".join(
                        x.get("text", "") if isinstance(x, dict) else str(x)
                        for x in rc
                    )
                parts.append(f"[tool_result] {str(rc)[:2000]}")
    elif blocks is not None:
        parts.append(str(blocks))
    text = " ".join(p for p in parts if p).strip()
    if clean:
        text = _clean(text)
    if not text:
        return
    print(f"[{role} {ts}] {text}")


def expand_sessions(uuids: list[str], clean: bool) -> int:
    """Dump the full transcript of each session, looked up by UUID."""
    wanted = [u.strip() for part in uuids for u in part.split(",") if u.strip()]
    found = 0
    for uuid in wanted:
        matches = sorted(CLAUDE_PROJECTS.rglob(f"{uuid}.jsonl"))
        if not matches:
            print(f"# session not found: {uuid}", file=sys.stderr)
            continue
        for jsonl in matches:
            found += 1
            print(f"# ===== session {uuid} =====")
            print(f"# {jsonl}\n")
            try:
                with jsonl.open(encoding="utf-8", errors="replace") as fh:
                    for raw in fh:
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            entry = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        _print_transcript_line(entry, clean)
            except OSError as e:
                print(f"# read error: {e}", file=sys.stderr)
            print()
    return 0 if found else 2


# --------------------- main --------------------- #


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sio search",
        description="Unified cross-harness coding-agent session search.",
    )
    p.add_argument("pattern", nargs="?", help="Pattern to search for.")
    p.add_argument(
        "--agent",
        choices=list(PARSERS.keys()) + ["all"],
        default="all",
        help=(
            "Which agent's history to search (default: all). "
            "'all' fans out to every known harness."
        ),
    )
    # Claude-specific source toggles (apply to --agent claude and --agent all)
    p.add_argument("--specstory", action="store_true", help="Search SpecStory MD only.")
    p.add_argument("--backups", action="store_true", help="Include ~/.claude/backups.")
    p.add_argument(
        "--all",
        action="store_true",
        help="Claude: JSONL + SpecStory + backups. Equivalent to bash legacy --all.",
    )
    # Recency + limit
    p.add_argument(
        "--recent",
        type=int,
        default=None,
        help=(
            "Only files whose mtime is within N days (default: 7). "
            "Use 0 to search full history (overrides the default window). "
            "Sessions a harness already DELETED (kept by `sio archive`) are always "
            "older than its retention window, so the default never reaches them: "
            "use --all or --recent 0 to search the archive. "
            "With --all and no explicit --recent, defaults to full history; "
            "an explicit --recent N is still honored alongside --all. "
            "Aligns with the Cascade Memory Protocol recency-first gate."
        ),
    )
    p.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=(
            f"Cap matches per agent (default: {DEFAULT_LIMIT}; 0=unlimited). "
            "Also caps --files/--count lines on the fast path. A capped result "
            "prints '# Truncated:' on stderr."
        ),
    )
    # Output modes
    p.add_argument("--files", action="store_true", help="Emit unique source paths.")
    p.add_argument("--count", action="store_true", help="Emit per-file match counts.")
    p.add_argument(
        "--context", type=int, default=1, help="Lines of context (fast/legacy only)."
    )
    p.add_argument(
        "--around",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Context window: when a search hit is found in a session, return the "
            "±N TURNS around that hit (role-aware: user/assistant/tool), clamped at "
            "transcript boundaries.  Distinct from --context (raw rg lines) and from "
            "--session (full transcript dump).  When --around is set the output is the "
            "windowed turns around each hit in JSONL Record format. (FR-003 / FR-004)"
        ),
    )
    p.add_argument(
        "--clean",
        action="store_true",
        help="Un-escape JSON escapes in content (text/legacy modes).",
    )
    p.add_argument(
        "--format",
        choices=["jsonl", "text"],
        default=None,
        help=(
            "Output format for python parsers. When omitted, interactive "
            "(TTY) claude search shows the session skeleton; piped output "
            "defaults to jsonl."
        ),
    )
    # Session skeleton (discovery) + expand-by-UUID
    p.add_argument(
        "--skeleton",
        "--sessions",
        dest="skeleton",
        action="store_true",
        help=(
            "Session-level discovery view: one deduped row per session UUID "
            "(claude), classified discussed/edited/command/output, search-noise "
            "dropped. This is the default for interactive claude search."
        ),
    )
    p.add_argument(
        "--session",
        metavar="UUID",
        action="append",
        default=None,
        help=(
            "Expand: print the FULL transcript of one or more sessions by UUID "
            "(comma-separated, or repeat the flag). Pairs with --skeleton."
        ),
    )
    # Case
    p.add_argument("--case-sensitive", action="store_true", help="Case-sensitive match.")
    # Speed knobs
    p.add_argument(
        "--fast",
        action="store_true",
        help="Force ripgrep fast path (claude only).",
    )
    p.add_argument(
        "--no-fast",
        action="store_true",
        help="Disable ripgrep fast path even when claude-only.",
    )
    p.add_argument(
        "--list-agents",
        action="store_true",
        help="Print inventory of agents with on-disk history, then exit.",
    )
    # ---------------------------------------------------------------
    # US3 / FR-005: Two-hop cascade flags (T033).
    # Delegating to sio.clustering.hop2 (shared with sio suggest).
    # ---------------------------------------------------------------
    p.add_argument(
        "--refine",
        dest="refine",
        default=None,
        metavar="TERM",
        help=(
            "Hop-2 refinement: AND-narrow the search result set by a second "
            "filter term (comma-separated for OR within Hop-2). Applied after "
            "records are collected and sorted: only records whose content "
            "contains the refine term(s) are emitted. "
            "(FR-005 / US3)"
        ),
    )
    p.add_argument(
        "--strategy",
        dest="hop2_strategy",
        choices=["filter", "recluster", "hybrid"],
        default="filter",
        metavar="STRATEGY",
        help=(
            "Hop-2 narrowing strategy (used with --refine). "
            "'filter' (default): keep only records containing the refine term. "
            "Fast, no embeddings. "
            "'recluster' and 'hybrid' are not supported for sio search (session "
            "records do not map to the error-DB cluster schema); passing either "
            "raises an error. "
            "(FR-005 / US3)"
        ),
    )
    p.add_argument(
        "--noise-threshold",
        dest="noise_threshold",
        type=int,
        default=20,
        metavar="N",
        help=(
            "When the first-hop result count exceeds N, emit a Hop-2 refine "
            "suggestion to stderr (non-blocking). Default: 20. "
            "(FR-006 / US3)"
        ),
    )
    return p


def main(argv: list[str] | None = None) -> int:
    # Entry-point dispatch: when invoked via the `session-search-x` shim, that
    # shim exports SESSION_SEARCH_LEGACY_X=1 so we know to behave like the
    # legacy cross-agent tool (default --agent all) AND emit a deprecation
    # notice. When invoked as `session-search`, claude-first defaults (already
    # the build_parser default). One binary serves both entry points during
    # the 30-day deprecation window. Env var (not argv[0]) because Python
    # overrides sys.argv[0] to the script path, ignoring `exec -a`.
    legacy_x = os.environ.get("SESSION_SEARCH_LEGACY_X") == "1"

    p = build_parser()
    if legacy_x:
        # Override the default before parsing so user flags still take precedence
        for action in p._actions:
            if action.dest == "agent":
                action.default = "all"
        print(
            "# DEPRECATION: 'session-search-x' is now an alias for 'session-search "
            "--agent all'. The -x name will be removed ~30 days after the unified "
            "tool ships (target: 2026-06-27). Update callers.",
            file=sys.stderr,
        )

    args = p.parse_args(argv)

    if args.list_agents:
        rows = inventory()
        width = max(len(a) for a, _, _ in rows)
        for agent, path, has in rows:
            mark = "✅" if has else "❌"
            print(f"  {mark}  {agent.ljust(width)}  {path}")
        return 0

    # Expand: full transcript of one or more sessions by UUID (no pattern needed).
    if args.session:
        return expand_sessions(args.session, args.clean)

    if not args.pattern:
        p.print_help(sys.stderr)
        return 1

    # B7 fix: reject negative --around values (silently-empty window).
    if getattr(args, "around", None) is not None and args.around < 0:
        print(
            f"# error: --around N must be ≥ 0, got {args.around}",
            file=sys.stderr,
        )
        return 1

    # B1 fix: reject recluster/hybrid for sio search (session records don't map
    # to the error-DB cluster schema; the hop2 module operates on error dicts).
    hop2_strategy = getattr(args, "hop2_strategy", "filter")
    if getattr(args, "refine", None) and hop2_strategy in ("recluster", "hybrid"):
        print(
            f"# error: --strategy {hop2_strategy} is not supported for sio search. "
            "Session transcript records do not have the error-DB schema required by "
            "cluster_errors(). Use --strategy filter (the default) for sio search, "
            "or use 'sio suggest --refine' for the full recluster/hybrid cascade.",
            file=sys.stderr,
        )
        return 1

    # FR-001: resolve the --recent sentinel. --all and --recent stay ORTHOGONAL
    # (--all = source expansion: JSONL + SpecStory + backups; --recent = time window).
    # When --recent is unset (None): default to 7 days, OR full history (0) if --all
    # is set (since --all alone means "find every time" historical research). An
    # EXPLICIT --recent N is always honored, including alongside --all
    # (e.g. `--all --recent 7` = all sources, last 7 days).
    if args.recent is None:
        args.recent = 0 if args.all else 7

    # Resolve output format. Explicit --format wins; otherwise interactive claude
    # search shows the skeleton, and piped output stays jsonl for machine callers.
    explicit_format = args.format is not None
    claude_only = args.agent == "claude"
    want_skeleton = args.skeleton or (
        not explicit_format
        and claude_only
        and not args.files
        and not args.count
        and not args.fast
        and not args.specstory
        and sys.stdout.isatty()
    )
    args.format = args.format or "jsonl"

    if want_skeleton:
        cs = args.case_sensitive
        cutoff = time.time() - args.recent * 86400 if args.recent > 0 else None
        hits = list(iter_claude_session_hits(args.pattern, cs, cutoff))
        return emit_skeleton(hits)

    # Determine claude source mix (needed for both fast and python paths)
    args.search_jsonl = not args.specstory  # default unless --specstory alone

    # B4 fix: --around requires the python parser (windowing only runs there).
    # Force the python path when --around is set so windowing always applies.
    around_set = getattr(args, "around", None) is not None

    # Decide: fast path or python parsers
    fast_eligible = (
        claude_only
        and not args.no_fast
        and not around_set  # B4: --around forces python path
        and not getattr(args, "refine", None)  # refine (Hop-2) forces python path
        and args.format != "jsonl"  # fast path emits ripgrep text, not JSONL
        # ↑ if user wants JSONL records, use the python parser even for claude
    )
    # Implicit-fast triggers when output mode is text-like
    want_fast = args.fast or (
        fast_eligible and (args.files or args.count or args.format == "text")
    )

    if want_fast:
        rc = fast_path(args)
        if rc != 1:  # 1 = fallback signal from fast_path
            return rc
        # else fall through to python path

    # Python parser path
    cs = args.case_sensitive
    cutoff = time.time() - args.recent * 86400 if args.recent > 0 else None

    # Build the parser list. For claude, may include multiple sources.
    if args.agent in ("claude", "all"):
        parsers = []
        if args.specstory and not args.all:
            parsers.append(("claude-specstory", search_claude_specstory))
        else:
            if args.search_jsonl:
                parsers.append(("claude", search_claude))
            if args.backups or args.all:
                parsers.append(("claude-backups", search_claude_backups))
            if args.all:
                parsers.append(("claude-specstory", search_claude_specstory))
        if args.agent == "all":
            parsers.extend((name, search_parser(name)) for name in PARSERS if name != "claude")
    else:
        parsers = [(args.agent, search_parser(args.agent))]

    total = 0
    per_label_counts: dict[str, int] = defaultdict(int)
    truncated_labels: list[str] = []
    files_seen: set[str] = set()
    per_file_counts: dict[str, int] = defaultdict(int)

    # Collect records so we can sort newest-first before emitting (FR-001).
    # --files and --count are aggregation modes that don't emit individual
    # records, so they bypass the sort buffer and stay O(1) memory.
    inline_records: list[Record] = []

    # BUGFIX (refine-in-files): apply the Hop-2 --refine predicate HERE, at the
    # single choke point before aggregation, so --files / --count / record output
    # all narrow identically. Apply it to the buffered ``inline_records`` after
    # the loop instead and --files slips past: it short-circuits into
    # ``files_seen`` and never buffers, so it would ignore --refine entirely —
    # ``promptchain --files`` and ``promptchain --refine graphiti --files``
    # would both return 144. --refine also forces the python path (see
    # fast_eligible), which denies the fast/ripgrep path the same bypass.
    refine_term = getattr(args, "refine", None)
    refine_terms = (
        [t.strip().lower() for t in refine_term.split(",") if t.strip()]
        if refine_term
        else []
    )
    if refine_terms:
        from sio.clustering.hop2 import _hop2_matches  # noqa: PLC0415

    def _rec_as_error_dict(r: Record) -> dict:
        # Use the full untruncated turn text so --refine sees the whole turn,
        # not just the 2000-char preview stored in r.content.
        return {
            "error_text": r.match_text or r.content,
            "user_message": "",
            "context_before": "",
            "context_after": "",
            "source_file": r.source_path,
        }

    for label, parser in parsers:
        try:
            for rec in parser(args.pattern, cs, cutoff):
                if args.limit and per_label_counts[label] >= args.limit:
                    truncated_labels.append(label)
                    break
                # Hop-2 CONTRACT: drop records failing the refine predicate before
                # any aggregation, so files/count/records narrow the same way.
                if refine_terms and not _hop2_matches(
                    _rec_as_error_dict(rec), refine_terms
                ):
                    continue
                per_label_counts[label] += 1
                total += 1

                if args.files:
                    files_seen.add(rec.source_path)
                    continue
                if args.count:
                    per_file_counts[rec.source_path] += 1
                    continue
                # Buffer for newest-first sort.
                inline_records.append(rec)
        except Exception as e:  # noqa: BLE001
            print(
                f"# WARN: {label} parser failed: {type(e).__name__}: {e}",
                file=sys.stderr,
            )

    # Emit buffered records newest-first (FR-001).
    # --skeleton already sorts by ts; skip double-sort there.
    if inline_records:
        inline_records.sort(key=lambda r: r.ts or "", reverse=True)

        # NOTE: Hop-2 --refine narrowing is now applied inline in the collection
        # loop above (BUGFIX refine-in-files), so it covers --files/--count too;
        # inline_records here are already filtered.

        # FR-003 / FR-004: --around N replaces the normal per-record emitter with a
        # role-aware ±N turn context window around each hit.  This is DISTINCT from:
        #   rg -C  (raw lines, not role-aware)
        #   --session (full transcript, no offset)
        #
        # B2: use the line→turn-index map so the window stays correct even when
        # the JSONL holds blank or malformed lines. Deriving the offset from
        # rec.line - 1 miscounts them, because turns_from_jsonl skips them.
        #
        # B5 fix: window ALL hits per session (up to MAX_WINDOWS_PER_SESSION) rather
        # than only the first/newest. Emit a note to stderr if hits are capped.
        MAX_WINDOWS_PER_SESSION = 5
        if around_set:
            # Cache parsed turns + line maps per session path to avoid re-parsing
            # on each hit.
            _session_cache: dict[str, tuple[list[dict], dict[int, int]]] = {}
            # Track how many windows have been emitted per session.
            _session_window_counts: dict[str, int] = defaultdict(int)
            _session_hit_counts: dict[str, int] = defaultdict(int)

            for rec in inline_records:
                _session_hit_counts[rec.source_path] += 1

            for rec in inline_records:
                sp = rec.source_path
                cap = _session_window_counts[sp]
                if cap >= MAX_WINDOWS_PER_SESSION:
                    continue
                _session_window_counts[sp] += 1

                # Load + cache turns and line map for this session.
                if sp not in _session_cache:
                    result = turns_from_jsonl(Path(sp), return_line_map=True)
                    # turns_from_jsonl with return_line_map=True returns a tuple
                    _session_cache[sp] = result  # type: ignore[assignment]
                turns, line_map = _session_cache[sp]

                # B2 fix: resolve file line number → turn index via the line map
                # instead of using (rec.line - 1) which is wrong when blank/
                # malformed lines precede the hit.
                if rec.line and rec.line in line_map:
                    hit_offset = line_map[rec.line]
                else:
                    # Fallback for records without a line number (non-JSONL sources).
                    hit_offset = max(0, rec.line - 1) if rec.line else 0

                try:
                    window = turns_around(turns, hit_offset, args.around)
                    _emit_window_as_jsonl(window, rec.session_id, sp, hit_offset)
                except (IndexError, OSError) as exc:
                    print(
                        f"# WARN: --around failed for {sp}: {exc}",
                        file=sys.stderr,
                    )

            # B5: note any sessions where hits were capped.
            for sp, total_hits in _session_hit_counts.items():
                emitted = _session_window_counts.get(sp, 0)
                if total_hits > emitted:
                    print(
                        f"# NOTE: {sp}: {total_hits} hits, showed windows for "
                        f"{emitted} (cap={MAX_WINDOWS_PER_SESSION}). "
                        "Re-run with a narrower pattern to see all hits.",
                        file=sys.stderr,
                    )
        else:
            for rec in inline_records:
                if args.format == "jsonl":
                    emit_jsonl(rec)
                else:
                    emit_text(rec, args.clean)

    # Aggregate emitters
    if args.files:
        for fp in sorted(files_seen):
            print(fp)
    elif args.count:
        for fp, n in sorted(per_file_counts.items(), key=lambda kv: -kv[1]):
            print(f"{n}\t{fp}")

    summary = ", ".join(f"{a}={c}" for a, c in per_label_counts.items()) or "none"
    print(f"# Total matches: {total}  ({summary})", file=sys.stderr)
    _report_truncation(truncated_labels, args.limit)

    # FR-002: On zero results within the default window, emit a widen hint.
    # The hint fires only when a non-zero default window was active (i.e. the
    # caller did NOT explicitly pass --recent 0 / --all).  We detect the
    # default by checking that args.recent > 0 and args.all is False.
    if total == 0 and args.recent > 0 and not args.all:
        print(
            f"# 0 results in last {args.recent} days — widen with `--recent 0` "
            "to search full history.",
            file=sys.stderr,
        )

    # Multi-word literal-phrase trap: a pattern is matched as a REGEX, so a
    # multi-word natural-language phrase (e.g. "salary Europe pay comparison")
    # only matches when those words appear ADJACENT — almost always 0 hits.
    # When we got nothing and the pattern looks like a plain multi-word phrase
    # (whitespace-separated, no regex operators), suggest OR-alternation to
    # EXPAND across any of the terms. Non-blocking hint on stderr.
    if total == 0 and args.pattern:
        _words = args.pattern.split()
        _has_regex_ops = any(ch in args.pattern for ch in "|()[]{}*+?^$\\")
        if len(_words) >= 2 and not _has_regex_ops:
            _alt = "|".join(_words)
            print(
                f"# hint: '{args.pattern}' matched as a literal PHRASE (adjacent "
                f"words). To match ANY term, EXPAND with alternation: "
                f"`sio search \"{_alt}\"` — then --refine to narrow.",
                file=sys.stderr,
            )

    # FR-006 / T034: When Hop-1 is noisy, suggest a concrete Hop-2 refine
    # command (non-blocking: emitted to stderr, never an error or hard stop).
    # Only fires when no --refine was already active (the operator already knows
    # about multi-hop if they typed --refine).
    if (
        total > 0
        and not getattr(args, "refine", None)
        and args.pattern
    ):
        noise_threshold = getattr(args, "noise_threshold", 20)
        from sio.clustering.hop2 import build_noise_hint  # noqa: PLC0415

        hint = build_noise_hint(
            hop1_count=total,
            noise_threshold=noise_threshold,
            pattern=args.pattern,
        )
        if hint:
            print(hint, file=sys.stderr)

    return 0 if total > 0 else 2


def main_session_search_shim(argv: list[str] | None = None) -> int:
    """Deprecation entry point for the legacy ``session-search`` command.

    ``session-search`` has been absorbed into SIO as ``sio search`` (Phase 0 of
    the session-search -> SIO merge). This shim keeps the old command working —
    a single packaged entry point that survives ``pip install`` on any machine —
    while emitting a one-line deprecation notice. Invocations via ``sio search``
    go straight to ``main()`` and never see this notice. Remove this entry point
    after the deprecation window.
    """
    print(
        "# DEPRECATION: `session-search` is now `sio search` (identical flags). "
        "The standalone command will be removed after the merge deprecation "
        "window — update callers to `sio search`.",
        file=sys.stderr,
    )
    return main(argv)


if __name__ == "__main__":
    sys.exit(main())
