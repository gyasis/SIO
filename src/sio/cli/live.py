"""sio live — discover and read *in-progress* coding-agent sessions.

The gap this closes: ``sio search`` only sees INDEXED (finished) transcripts, so
a live, still-being-written session is invisible to it. ``sio live`` finds
sessions by real-time signal instead (recent file mtime) and reads their tail
directly, keyed by repo + branch so you can spot two sessions about to collide
on the same working tree.

Three commands:

    sio live ls              # list active sessions + flag collisions
    sio live show <id>       # print the tail of one session (locked to its id)
    sio live show <id> -f    # ...then follow it live (delegates to the tailer)
    sio live attach <id>     # context tail, then follow read-only

Claude Code is covered richly (its JSONL writes ``cwd`` + ``gitBranch`` on every
line, which nothing else in SIO reads); other harnesses are listed best-effort.

``show`` and ``attach`` share one composable filter set — ``--only`` (kinds
tool/text/user/system, with ``--tools-only``/``--text-only`` aliases),
``--since``/``--until``, ``--grep``, ``--include-blank``, ``--as-json`` — plus
``--digest`` on ``show``. That is deliberate: an observing agent should steer a
peer session (broad -> narrow -> target) rather than dump it. ``show`` prints a
trailing ``CURSOR=<ts>`` to feed back as ``--since``, so polling is lossless and
you never need to hold a stream open. Prefer polling: piping ``attach`` into a
conversation makes every event a turn that re-reads the whole context.
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import time
from collections import Counter, deque
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import click

from sio.core.paths import sio_home as _default_sio_home

logger = logging.getLogger(__name__)

HOME = Path.home()
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
GOOSE_DB = HOME / ".local" / "share" / "goose" / "sessions" / "sessions.db"
OPENCODE_DB = HOME / ".local" / "share" / "opencode" / "opencode.db"
CODEX_SESSIONS = HOME / ".codex" / "sessions"
GEMINI_TMP = HOME / ".gemini" / "tmp"
KIMI_SESSIONS = HOME / ".kimi-code" / "sessions"
KIMI_SESSION_INDEX = HOME / ".kimi-code" / "session_index.jsonl"
PI_SESSIONS = HOME / ".pi" / "agent" / "sessions"
OMP_SESSIONS = HOME / ".omp" / "agent" / "sessions"
DSH_SESSIONS = HOME / ".dsh" / "sessions"

# Env vars a harness might expose so a session can identify ITSELF as "you".
_SELF_ID_ENVS = ("SIO_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_SESSION")


# --------------------------- transcript reading --------------------------- #


def _tail_json_lines(path: Path, want: int = 8, chunk: int = 65536) -> list[dict]:
    """Parse up to ``want`` JSON objects from the END of a JSONL file.

    Reads only the trailing ``chunk`` bytes (grown if needed) instead of the
    whole file, so enumerating many live sessions stays cheap. Returns the
    parsed entries in file order (oldest first); unparseable lines are skipped.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return []
    read = min(size, chunk)
    entries: list[dict] = []
    while True:
        with open(path, "rb") as fh:
            fh.seek(size - read)
            raw = fh.read(read)
        # Drop a leading partial line unless we're at the true start of file.
        text = raw.decode("utf-8", "replace")
        lines = text.split("\n")
        if read < size:
            lines = lines[1:]
        parsed = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                parsed.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        if len(parsed) >= want or read >= size:
            entries = parsed[-want:]
            break
        read = min(size, read * 4)  # widen the window and retry
    return entries


def _count_lines(path: Path) -> int:
    """Fast newline count (best-effort message count)."""
    try:
        total = 0
        with open(path, "rb") as fh:
            while True:
                buf = fh.read(1 << 20)
                if not buf:
                    break
                total += buf.count(b"\n")
        return total
    except OSError:
        return 0


_SALIENT_ARGS = (
    "command", "file_path", "path", "pattern", "query", "description",
    "prompt", "url", "old_string",
)


def _content_snippet(entry: dict[str, Any]) -> str:
    """Human-readable one-liner for a JSONL entry — text, tool call, OR result.

    The shared adapter only joins ``text`` blocks, so tool_use / tool_result /
    user-tool-return turns render blank. For a "catch me up" tail we dig a bit:
    show tool names + their salient arg, and tool-result text.
    """
    msg = entry.get("message") or {}
    blocks = msg.get("content")
    parts: list[str] = []
    if isinstance(blocks, str):
        parts.append(blocks)
    elif isinstance(blocks, list):
        for b in blocks:
            if not isinstance(b, dict):
                parts.append(str(b))
                continue
            kind = b.get("type")
            if kind == "text":
                parts.append(b.get("text", ""))
            elif kind == "tool_use":
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                key = next((k for k in _SALIENT_ARGS if k in inp), None)
                arg = str(inp.get(key, "")).replace("\n", " ")[:90] if key else ""
                parts.append(f"{b.get('name', 'tool')}({arg})")
            elif kind == "tool_result":
                c = b.get("content")
                if isinstance(c, list):
                    parts.append(
                        " ".join(x.get("text", "") for x in c if isinstance(x, dict))
                    )
                elif isinstance(c, str):
                    parts.append(c)
    text = " ".join(p for p in parts if p).strip()
    if not text:  # fall back to the top-level tool result payload
        tur = entry.get("toolUseResult")
        if isinstance(tur, str):
            text = tur
        elif isinstance(tur, dict):
            text = str(tur.get("stdout") or tur.get("content") or "")
    return " ".join(text.split())


_CONVERSATION_ROLES = {"user", "assistant", "tool", "system"}


def _block_text(content: Any) -> str:
    """Full text of a tool_result ``content`` (str or list of blocks), newlines kept."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("text")
        )
    return ""


def _call_id(raw: dict[str, Any]) -> str | None:
    """Tool call id from a non-Claude record (dsh ``callId``, kimi/dsh ``toolCallId``)."""
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    message = data.get("message") if isinstance(data.get("message"), dict) else {}
    event = raw.get("event") if isinstance(raw.get("event"), dict) else {}
    return data.get("callId") or message.get("toolCallId") or event.get("toolCallId") or None


def _full_records(ev: Any, call_names: dict[str, str]) -> list[dict[str, Any]]:
    """Lossless JSON records for one event: whole bodies, newlines kept, call ids, errors.

    A Claude JSONL entry splits into one record per content block. A tool_result
    becomes a ``tool``/``tool`` record that carries its call's name from
    ``call_names``, not an unnamed user row. Other harnesses already give one
    record per event, so this keeps their content whole. A record with a role
    outside the conversation (an echo or bookkeeping row) gets kind ``system``.
    """
    raw = ev.raw if isinstance(ev.raw, dict) else {}
    base = {"ts": ev.ts, "role": ev.role, "tool": ev.tool, "call_id": None, "error": ev.error}
    if (ev.role or "") not in _CONVERSATION_ROLES:
        return [{**base, "kind": "system", "body": ev.content or _content_snippet(raw)}]

    msg = raw.get("message") if isinstance(raw.get("message"), dict) else {}
    blocks = msg.get("content")
    if not isinstance(blocks, list):
        return [{**base, "kind": _event_kind(ev), "body": ev.content or "", "call_id": _call_id(raw)}]

    out: list[dict[str, Any]] = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        kind = b.get("type")
        if kind == "text" and b.get("text"):
            out.append({**base, "tool": None, "body": b["text"],
                        "kind": "text" if ev.role == "assistant" else _event_kind(ev)})
        elif kind == "thinking" and b.get("thinking"):
            out.append({**base, "tool": None, "role": "system", "kind": "system", "body": b["thinking"]})
        elif kind == "tool_use":
            name = b.get("name") or "tool"
            if b.get("id"):
                call_names[b["id"]] = name
            out.append({**base, "kind": "tool", "role": "assistant", "tool": name, "call_id": b.get("id"),
                        "body": json.dumps(b.get("input") or {}, ensure_ascii=False)})
        elif kind == "tool_result":
            body = _block_text(b.get("content"))
            cid = b.get("tool_use_id")
            out.append({**base, "kind": "tool", "role": "tool", "tool": call_names.get(cid or ""),
                        "call_id": cid, "body": body,
                        "error": (body or "is_error (empty tool result)") if b.get("is_error") else ev.error})
    return out


def _last_event_label(entry: dict[str, Any]) -> str:
    """Short 'what happened last' label from a parsed JSONL entry."""
    msg = entry.get("message") or {}
    role = entry.get("type") or msg.get("role") or "?"
    blocks = msg.get("content")
    if isinstance(blocks, list):
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                return f"[{b.get('name', 'tool')}]"
    return str(role)


# ------------------------------ event filtering ----------------------------- #

# The four things an observing agent can ask for. ``tool`` = what the peer RAN,
# ``text`` = what it CONCLUDED, ``user`` = what it was told, ``system`` = the
# harness bookkeeping (mode/attachment/queue-operation/...), which is ~63% of a
# Claude transcript and renders blank, so it is excluded unless asked for.
_KINDS = ("tool", "text", "user", "system")


def _event_kind(ev: Any) -> str:
    """Classify one SessionEvent into exactly one of ``_KINDS``."""
    if ev.tool:
        return "tool"
    role = (ev.role or "").lower()
    if role == "assistant":
        return "text"
    if role == "user":
        return "user"
    return "system"


def _resolve_kinds(only: str | None, tools_only: bool, text_only: bool) -> set[str] | None:
    """Resolve ``--only`` plus its back-compat aliases into a kind set.

    Returns None for "no filtering". ``--only`` is comma-separated and composes
    with the aliases, so ``--tools-only --text-only`` == ``--only tool,text``.
    """
    kinds: set[str] = set()
    for part in (only or "").split(","):
        part = part.strip().lower()
        if not part:
            continue
        if part == "all":
            return None
        if part not in _KINDS:
            raise click.ClickException(
                f"unknown kind {part!r} — choose from {', '.join(_KINDS)} (or 'all')"
            )
        kinds.add(part)
    if tools_only:
        kinds.add("tool")
    if text_only:
        kinds.add("text")
    return kinds or None


@dataclass
class LiveFilter:
    """Composable predicate over a session's events (the narrow/target step)."""

    kinds: set[str] | None = None
    since: str | None = None
    until: str | None = None
    grep: re.Pattern[str] | None = None
    include_blank: bool = False

    def passes(self, ev: Any, body: str) -> bool:
        if self.kinds is not None and _event_kind(ev) not in self.kinds:
            return False
        # ISO-8601 with a fixed offset sorts lexicographically, so plain string
        # comparison is a correct time window here.
        if self.since and ev.ts <= self.since:
            return False
        if self.until and ev.ts > self.until:
            return False
        if not self.include_blank and not body and not ev.tool:
            return False
        if self.grep and not (self.grep.search(body) or self.grep.search(ev.tool or "")):
            return False
        return True


@dataclass
class Digest:
    """Aggregate view — the answer without the transcript (~200 bytes)."""

    events: int = 0
    tools: Counter = dc_field(default_factory=Counter)
    files: Counter = dc_field(default_factory=Counter)
    errors: int = 0
    last_user: str = ""
    cursor: str = ""

    def add(self, ev: Any, body: str) -> None:
        self.events += 1
        if ev.ts > self.cursor:
            self.cursor = ev.ts
        if ev.tool:
            self.tools[ev.tool] += 1
        if _event_kind(ev) == "user":
            self.last_user = body[:120]
        # Adapters that flag failures on the event itself (pi's isError) --
        # Claude's is_error lives in its raw tool blocks, counted below.
        if getattr(ev, "error", None):
            self.errors += 1
        for block in _tool_blocks(ev.raw):
            path = (block.get("input") or {}).get("file_path")
            if path:
                self.files[os.path.basename(path)] += 1
            if block.get("is_error"):
                self.errors += 1

    def render(self) -> str:
        top_t = ", ".join(f"{k}:{v}" for k, v in self.tools.most_common(6)) or "—"
        top_f = ", ".join(f"{k}:{v}" for k, v in self.files.most_common(5)) or "—"
        lines = [
            f"events={self.events} errors={self.errors}",
            f"tools: {top_t}",
            f"files: {top_f}",
        ]
        if self.last_user:
            lines.append(f"user: {self.last_user}")
        lines.append(f"CURSOR={self.cursor}")
        return "\n".join(lines)


# ----------------------------- cursor persistence --------------------------- #

# Why persist: the resume point is otherwise only in the reading agent's
# conversation, so a /compact loses it. Stored per session handle so parallel
# observers of different peers never contend.
_CURSOR_FILE = "live-cursors.json"
_CURSOR_KEEP = 200  # bound the file — oldest entries are evicted (economy)


def _sio_home() -> Path:
    """SIO state dir — ``$SIO_HOME`` when set, else ``~/.sio`` (house default)."""
    env = os.environ.get("SIO_HOME")
    return Path(env).expanduser() if env else _default_sio_home()


def _cursor_path() -> Path:
    return _sio_home() / _CURSOR_FILE


def _load_cursors() -> dict[str, dict[str, str]]:
    """Read the cursor store. Never raises — a bad store must not break a read."""
    try:
        with open(_cursor_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _get_cursor(handle: str) -> str | None:
    entry = _load_cursors().get(handle)
    if isinstance(entry, dict):
        ts = entry.get("cursor")
        return ts if isinstance(ts, str) and ts else None
    return None


def _save_cursor(handle: str, cursor: str) -> None:
    """Record ``handle``'s resume point. Atomic, bounded, and never fatal.

    Written via a temp file + os.replace so two live observers writing at once
    can't leave a half-file behind (the whole point is parallel sessions).
    """
    if not handle or not cursor:
        return
    store = _load_cursors()
    store[handle] = {"cursor": cursor, "updated": datetime.now(timezone.utc).isoformat()}
    if len(store) > _CURSOR_KEEP:
        ordered = sorted(store.items(), key=lambda kv: kv[1].get("updated", ""), reverse=True)
        store = dict(ordered[:_CURSOR_KEEP])
    path = _cursor_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(store, fh, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        pass  # a read must still succeed even if state can't be written


def _tool_blocks(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """tool_use / tool_result blocks of a raw JSONL entry (for digest stats)."""
    blocks = ((raw or {}).get("message") or {}).get("content")
    if not isinstance(blocks, list):
        return []
    return [
        b for b in blocks
        if isinstance(b, dict) and b.get("type") in ("tool_use", "tool_result")
    ]


# ------------------------------ git awareness ------------------------------ #


def _git(cwd: str, *args: str) -> str | None:
    try:
        r = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


_REPO_CACHE: dict[str, dict[str, str | None]] = {}


def _repo_info(cwd: str | None) -> dict[str, str | None]:
    """Resolve a working directory to (toplevel, common_dir, branch).

    ``toplevel`` is the working tree root (same-toplevel sessions edit the same
    files → collision). ``common_dir`` identifies the underlying repository
    (shared even across worktrees). Cached per cwd to bound git calls.
    """
    if not cwd:
        return {"toplevel": None, "common_dir": None, "branch": None}
    if cwd in _REPO_CACHE:
        return _REPO_CACHE[cwd]
    toplevel = _git(cwd, "rev-parse", "--show-toplevel")
    common = _git(cwd, "rev-parse", "--git-common-dir")
    if common and not os.path.isabs(common):
        common = os.path.normpath(os.path.join(toplevel or cwd, common))
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    info = {"toplevel": toplevel, "common_dir": common, "branch": branch}
    _REPO_CACHE[cwd] = info
    return info


# ----------------------------- session probes ----------------------------- #


def _claude_session(path: Path) -> dict[str, Any]:
    """Rich probe of one Claude JSONL session (reads the unused cwd/gitBranch)."""
    entries = _tail_json_lines(path, want=8)
    cwd = branch = sid = None
    for e in reversed(entries):  # newest-first: take the first that carries it
        cwd = cwd or e.get("cwd")
        branch = branch or e.get("gitBranch")
        sid = sid or e.get("sessionId")
    last = _last_event_label(entries[-1]) if entries else "?"
    st = path.stat()
    return {
        "agent": "claude",
        "native_id": sid or path.stem,
        "path": str(path),
        "cwd": cwd,
        "jsonl_branch": branch,
        "mtime": st.st_mtime,
        "msgs": _count_lines(path),
        "last": last,
    }


def _epoch_from_any(value: Any) -> float | None:
    """Best-effort epoch-seconds from a goose ``sessions.updated_at`` value.

    SQLite has no native TIMESTAMP type, so this column can surface as a
    numeric epoch (seconds or milliseconds) or an ISO-8601 string depending on
    how it was written. Handles all three; returns None if unparseable.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v / 1000.0 if v > 1e12 else v
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            v = float(s)
            return v / 1000.0 if v > 1e12 else v
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _goose_sessions_from_db(cutoff: float) -> list[dict[str, Any]]:
    """Goose sessions (``sessions.db``) touched since ``cutoff`` (epoch secs)."""
    if not GOOSE_DB.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{GOOSE_DB}?mode=ro&immutable=0", uri=True)
    except (sqlite3.Error, OSError):
        return []
    rows: list[dict[str, Any]] = []
    try:
        conn.row_factory = sqlite3.Row
        for r in conn.execute("SELECT id, working_dir, updated_at, name FROM sessions"):
            mtime = _epoch_from_any(r["updated_at"])
            if mtime is None or mtime < cutoff:
                continue
            rows.append(
                {
                    "agent": "goose",
                    "native_id": r["id"],
                    "path": str(GOOSE_DB),
                    "cwd": r["working_dir"],
                    "jsonl_branch": None,
                    "mtime": mtime,
                    "msgs": 0,
                    "last": r["name"] or "—",
                }
            )
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return rows


def _opencode_sessions_from_db(cutoff: float) -> list[dict[str, Any]]:
    """OpenCode sessions (``opencode.db``) with a message since ``cutoff``."""
    if not OPENCODE_DB.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{OPENCODE_DB}?mode=ro&immutable=0", uri=True)
    except (sqlite3.Error, OSError):
        return []
    rows: list[dict[str, Any]] = []
    try:
        conn.row_factory = sqlite3.Row
        query = (
            "SELECT s.id AS id, s.directory AS directory, s.title AS title, "
            "MAX(m.time_created) AS last_ts "
            "FROM session s LEFT JOIN message m ON m.session_id = s.id "
            "GROUP BY s.id"
        )
        for r in conn.execute(query):
            last_ts = r["last_ts"]
            if last_ts is None:
                continue
            mtime = last_ts / 1000.0
            if mtime < cutoff:
                continue
            rows.append(
                {
                    "agent": "opencode",
                    "native_id": r["id"],
                    "path": str(OPENCODE_DB),
                    "cwd": r["directory"],
                    "jsonl_branch": None,
                    "mtime": mtime,
                    "msgs": 0,
                    "last": r["title"] or "—",
                }
            )
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return rows


def _simple_session(path: Path, agent: str, cwd: str | None) -> dict[str, Any]:
    st = path.stat()
    return {
        "agent": agent,
        "native_id": path.stem,
        "path": str(path),
        "cwd": cwd,
        "jsonl_branch": None,
        "mtime": st.st_mtime,
        "msgs": 0,
        "last": "—",
    }


def _dsh_session(path: Path) -> dict[str, Any]:
    """Probe of one dsh session: cwd from its ``session`` header, msgs = record count.

    The session id is the parent directory name; the file stem is always
    ``session.v4``. An unreadable file still yields a row, just without cwd.
    """
    from sio.adapters.dsh.adapter import complete_lines

    row = _simple_session(path, "dsh", None)
    row["native_id"] = path.parent.name
    try:
        lines = complete_lines(str(path))
    except Exception as exc:  # noqa: BLE001 — a bad file must not break `ls`
        logger.debug("dsh probe failed for %s: %s", path, exc)
        return row
    row["msgs"] = len(lines)
    if lines:
        try:
            head = json.loads(lines[0])
        except json.JSONDecodeError:
            head = {}
        if isinstance(head, dict) and head.get("type") == "session":
            row["cwd"] = head.get("cwd")
    return row


def _codex_session(path: Path) -> dict[str, Any]:
    """Probe of one Codex rollout-*.jsonl session (cwd from its session_meta).

    The ``session_meta`` record is always line 1 (``ordinal: 0``), so this is
    a single cheap line read rather than a full-file parse -- same spirit as
    ``_claude_session`` reading only the tail. ``msgs`` uses the same "total
    lines" proxy ``_claude_session`` uses, since Codex has no single message
    count field either.
    """
    cwd = None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            first = fh.readline()
        if first.strip():
            entry = json.loads(first)
            if entry.get("type") == "session_meta":
                cwd = (entry.get("payload") or {}).get("cwd")
    except (OSError, json.JSONDecodeError):
        pass
    st = path.stat()
    return {
        "agent": "codex",
        "native_id": path.stem,
        "path": str(path),
        "cwd": cwd,
        "jsonl_branch": None,
        "mtime": st.st_mtime,
        "msgs": _count_lines(path),
        "last": "—",
    }


def _pi_session(path: Path, agent: str = "pi") -> dict[str, Any]:
    """Probe of one pi ``<iso-ts>_<uuid>.jsonl`` session (cwd from its header).

    The ``{type:"session", cwd, ...}`` header is always line 1, so this is a
    single cheap line read, exactly like ``_codex_session``. The native_id is
    the file stem (the codex convention), which is what ``sio search --files``
    and ``manifest_from_handle`` agree on. omp (``agent="omp"``) shares the
    format but puts a ``title`` record on line 1, so the header is searched
    for within the first few lines.
    """
    cwd = None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for _ in range(3):
                line = fh.readline()
                if not line.strip():
                    break
                entry = json.loads(line)
                if entry.get("type") == "session":
                    cwd = entry.get("cwd")
                    break
    except (OSError, json.JSONDecodeError):
        pass
    st = path.stat()
    return {
        "agent": agent,
        "native_id": path.stem,
        "path": str(path),
        "cwd": cwd,
        "jsonl_branch": None,
        "mtime": st.st_mtime,
        "msgs": _count_lines(path),
        "last": "—",
    }


def _load_kimi_index() -> dict[str, str]:
    """Map sessionDir -> workDir from ~/.kimi-code/session_index.jsonl.

    Best-effort: returns {} if the index is absent or unreadable.
    """
    idx: dict[str, str] = {}
    if not KIMI_SESSION_INDEX.exists():
        return idx
    try:
        with open(KIMI_SESSION_INDEX, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sdir, wdir = entry.get("sessionDir"), entry.get("workDir")
                if sdir and wdir:
                    idx[sdir] = wdir
    except OSError:
        pass
    return idx


def _kimi_session(path: Path, index: dict[str, str]) -> dict[str, Any]:
    """Build a live-session row for one Kimi wire.jsonl.

    Kimi's ``wire.jsonl`` stem is always "wire" (every agent's transcript is
    named the same), so — unlike ``_simple_session`` — the native_id here is
    the ``session_<uuid>`` DIRECTORY name (agents/<agent>/wire.jsonl ->
    parents[2]), keeping it stable and unique per session across its agents
    (main/agent-0/agent-1/...). ``cwd`` comes from the top-level session index
    when available.
    """
    session_dir = path.parents[2] if len(path.parents) >= 3 else path.parent
    st = path.stat()
    return {
        "agent": "kimi",
        "native_id": session_dir.name,
        "path": str(path),
        "cwd": index.get(str(session_dir)),
        "jsonl_branch": None,
        "mtime": st.st_mtime,
        "msgs": 0,
        "last": "—",
    }


def _recent(dirpath: Path, glob: str, cutoff: float) -> list[Path]:
    if not dirpath.exists():
        return []
    out = []
    for fp in dirpath.rglob(glob):
        try:
            if fp.stat().st_mtime >= cutoff:
                out.append(fp)
        except OSError:
            continue
    return out


def discover_sessions(minutes: int) -> list[dict[str, Any]]:
    """Enumerate sessions whose transcript was written in the last ``minutes``.

    Claude sessions are probed richly; other harnesses are listed best-effort
    (cwd only where trivially available, no git/collision resolution).
    """
    cutoff = time.time() - minutes * 60
    rows: list[dict[str, Any]] = []
    for fp in _recent(CLAUDE_PROJECTS, "*.jsonl", cutoff):
        # Sub-agent transcripts (<sid>/subagents/agent-*.jsonl) carry the PARENT
        # session id — they are the same session, not a concurrent one. Skip.
        if f"{os.sep}subagents{os.sep}" in str(fp):
            continue
        rows.append(_claude_session(fp))
    rows.extend(_goose_sessions_from_db(cutoff))
    rows.extend(_opencode_sessions_from_db(cutoff))
    for fp in _recent(CODEX_SESSIONS, "rollout-*.jsonl", cutoff):
        rows.append(_codex_session(fp))
    for fp in _recent(GEMINI_TMP, "session-*.jsonl", cutoff):
        rows.append(_simple_session(fp, "gemini", None))
    kimi_index = _load_kimi_index()
    for fp in _recent(KIMI_SESSIONS, "wire.jsonl", cutoff):
        rows.append(_kimi_session(fp, kimi_index))
    for fp in _recent(PI_SESSIONS, "*.jsonl", cutoff):
        rows.append(_pi_session(fp))
    for fp in _recent(OMP_SESSIONS, "*.jsonl", cutoff):
        rows.append(_pi_session(fp, "omp"))
    for fp in _recent(DSH_SESSIONS, "session*.jsonl*", cutoff):
        rows.append(_dsh_session(fp))

    # Collapse resume/compact continuations that share a session id (newest wins),
    # so one logical session is one row and never collides with itself.
    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        key = (r["agent"], r["native_id"])
        cur = deduped.get(key)
        if cur is None or r["mtime"] > cur["mtime"]:
            deduped[key] = r
    rows = list(deduped.values())

    # Resolve repo/branch and attach collision keys.
    for r in rows:
        info = _repo_info(r["cwd"])
        r["toplevel"] = info["toplevel"]
        r["common_dir"] = info["common_dir"]
        # Live working-tree HEAD is authoritative for collision reasoning (all
        # sessions in one tree share its branch); the transcript value can be
        # stale, so it is only the fallback when the dir isn't a live git repo.
        r["branch"] = info["branch"] or r["jsonl_branch"]
    # A toplevel shared by >1 live session = collision.
    counts: dict[str, int] = {}
    for r in rows:
        if r["toplevel"]:
            counts[r["toplevel"]] = counts.get(r["toplevel"], 0) + 1
    for r in rows:
        r["collision"] = bool(r["toplevel"] and counts[r["toplevel"]] > 1)
    rows.sort(key=lambda r: r["mtime"], reverse=True)
    return rows


# -------------------------------- rendering -------------------------------- #


def _self_id() -> str | None:
    for env in _SELF_ID_ENVS:
        val = os.environ.get(env)
        if val:
            return val.split(":", 1)[-1]  # tolerate agent:native form
    return None


def _fmt_age(mtime: float) -> str:
    s = max(0, int(time.time() - mtime))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def _short_cwd(cwd: str | None) -> str:
    if not cwd:
        return "—"
    disp = cwd.replace(str(HOME), "~")
    if len(disp) > 34:
        disp = "…" + disp[-33:]
    return disp


def _render_table(rows: list[dict[str, Any]]) -> None:
    from rich.console import Console
    from rich.table import Table

    console = Console()
    self_id = _self_id()
    self_top = _repo_info(os.getcwd())["toplevel"]

    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    for col in ("", "agent", "id", "repo", "branch", "cwd", "age", "msgs", "last"):
        table.add_column(col)
    for r in rows:
        top = r["toplevel"]
        if self_id and (r["native_id"].endswith(self_id) or self_id in r["native_id"]):
            mark, style = "← you", "cyan"
        elif r["collision"]:
            mark, style = "⚠", "bold red"
        elif top and top == self_top:
            mark, style = "◆", "yellow"
        else:
            mark, style = "", None
        repo = Path(r["common_dir"]).parent.name if r["common_dir"] else "—"
        table.add_row(
            mark,
            r["agent"],
            r["native_id"][:7],
            repo,
            r["branch"] or "—",
            _short_cwd(r["cwd"]),
            _fmt_age(r["mtime"]),
            str(r["msgs"] or "—"),
            r["last"],
            style=style,
        )
    console.print(table)

    # Collision summary — group live sessions sharing a working tree.
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        if r["collision"]:
            groups.setdefault(r["toplevel"], []).append(r)
    if groups:
        console.print()
        console.print("[bold red]⚠ Collisions — same working tree, live:[/bold red]")
        for top, members in groups.items():
            branches = sorted({m["branch"] or "?" for m in members})
            ids = ", ".join(m["native_id"][:7] for m in members)
            console.print(
                f"  {_short_cwd(top)}  branch={'/'.join(branches)}  →  {ids}"
            )
        console.print(
            "  [dim]Two sessions in one checkout on the same branch WILL "
            "collide — split to a worktree or coordinate.[/dim]"
        )


# --------------------------------- commands -------------------------------- #


@click.group("live")
def live_cmd() -> None:
    """Discover and read in-progress (live) coding-agent sessions."""


@live_cmd.command("ls")
@click.option(
    "--minutes",
    "-m",
    default=60,
    show_default=True,
    help="Consider a session live if its transcript changed within N minutes.",
)
@click.option("--repo", help="Filter to sessions whose working tree is under PATH.")
@click.option("--as-json", "as_json", is_flag=True, help="Machine-readable output.")
def live_ls(minutes: int, repo: str | None, as_json: bool) -> None:
    """List currently-active sessions across harnesses and flag collisions."""
    rows = discover_sessions(minutes)
    if repo:
        want = os.path.realpath(repo)
        rows = [
            r
            for r in rows
            if r["toplevel"] and os.path.realpath(r["toplevel"]).startswith(want)
        ]
    if as_json:
        keep = (
            "agent", "native_id", "cwd", "branch", "toplevel",
            "common_dir", "collision", "mtime", "msgs", "last",
        )
        click.echo(json.dumps([{k: r[k] for k in keep} for r in rows], indent=2))
        return
    if not rows:
        click.echo(f"No sessions active in the last {minutes} min.")
        return
    _render_table(rows)


def _resolve_claude_partial(native: str) -> Path | None:
    """Locate a Claude session by exact or partial id (from `ls` short ids)."""
    exact = sorted(CLAUDE_PROJECTS.rglob(f"{native}.jsonl"))
    if exact:
        return exact[0]
    fuzzy = sorted(CLAUDE_PROJECTS.rglob(f"*{native}*.jsonl"))
    if len(fuzzy) == 1:
        return fuzzy[0]
    if len(fuzzy) > 1:
        raise click.ClickException(
            f"'{native}' matches {len(fuzzy)} sessions — use a longer id."
        )
    return None


def _locate(session: str):
    """Resolve a session arg (bare/partial/handle/path) → (agent, adapter, manifest)."""
    from sio.adapters.factory import adapter_for, manifest_from_handle
    from sio.core.session_handle import coerce_session_input, parse_handle

    handle = coerce_session_input(session)
    agent, native = parse_handle(handle)
    if agent == "claude":
        path = _resolve_claude_partial(native)
        if path is None:
            # A bare id parses as claude; fall through to the other file-backed
            # stores (omp/pi/codex/dsh/kimi) before giving up. An explicit "claude:" is final.
            if not session.startswith("claude:"):
                for other in ("omp", "pi", "codex", "dsh", "kimi"):
                    if manifest_from_handle(f"{other}:{native}") is not None:
                        agent, handle = other, f"{other}:{native}"
                        break
            if agent == "claude":
                raise click.ClickException(f"Session not found: {session}")
        else:
            handle = f"claude:{path.stem}"
    try:
        manifest = manifest_from_handle(handle)
    except NotImplementedError as exc:
        raise click.ClickException(str(exc)) from exc
    if manifest is None:
        raise click.ClickException(f"Session not found: {session}")
    return agent, adapter_for(agent), manifest


def _stream(
    adapter,
    manifest,
    tail: int,
    follow: bool,
    filt: LiveFilter,
    as_json: bool = False,
    digest: bool = False,
    handle: str | None = None,
    save: bool = True,
    full: bool = False,
) -> None:
    """Emit the last ``tail`` MATCHING events, then optionally follow new ones.

    The cursor persisted for ``handle`` is the newest **matched** event — i.e.
    "everything up to here has been shown to me under my current filter" — so a
    resume can never skip something this call actually displayed.

    ``full`` emits lossless records (see ``_full_records``) instead of the
    flattened, truncated catch-up snippets.
    """
    last_ts = ""
    call_names: dict[str, str] = {}

    def _body(ev) -> str:
        return _content_snippet(ev.raw) or ev.content or ""

    def _emit(ev) -> None:
        nonlocal last_ts
        body = _body(ev)
        if not filt.passes(ev, body):  # re-checked so `follow` filters too
            return
        if ev.ts > last_ts:
            last_ts = ev.ts
        if full:
            for rec in _full_records(ev, call_names):
                if as_json:
                    click.echo(json.dumps(rec, ensure_ascii=False))
                else:
                    tag = f"[{rec['tool']}]" if rec["tool"] else rec["role"]
                    click.echo(f"{(rec['ts'] or '')[:19]} {tag}: {rec['body']}")
            return
        if as_json:
            click.echo(
                json.dumps(
                    {
                        "ts": ev.ts,
                        "kind": _event_kind(ev),
                        "tool": ev.tool,
                        "role": ev.role,
                        "body": body[:400],
                    }
                )
            )
            return
        tag = f"[{ev.tool}]" if ev.tool else ev.role
        click.echo(f"{ev.ts[:19]} {tag}: {body[:180]}")

    # Filter BEFORE truncating: a session's trailing records are often
    # system/attachment/mode entries, so taking the last N *then* dropping
    # them yields an empty tail (silently, on a busy session).
    matched = (ev for ev in adapter.get_events(manifest) if filt.passes(ev, _body(ev)))

    if digest:
        summary = Digest()
        for ev in matched:
            summary.add(ev, _body(ev))
        click.echo(summary.render())
        if save and handle and summary.cursor:
            _save_cursor(handle, summary.cursor)
        return

    window = deque(matched, maxlen=tail)
    for ev in window:
        _emit(ev)
    # Trailing cursor so an agent can resume exactly here on the next call.
    if last_ts and not follow and not as_json:
        click.echo(f"CURSOR={last_ts}")
    if not follow:
        if save and handle and last_ts:
            _save_cursor(handle, last_ts)
        return
    try:
        for ev in adapter.get_live_stream(manifest, from_start=False):
            _emit(ev)
    except KeyboardInterrupt:
        click.echo("\nStopped.")
    except NotImplementedError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        # Detaching must leave a resume point — that is what makes attach/detach
        # cycles lossless instead of a reason to hold the stream open.
        if save and handle and last_ts:
            _save_cursor(handle, last_ts)
            click.echo(f"CURSOR={last_ts}", err=True)


def _filter_options(fn):
    """Shared narrowing options for ``show`` and ``attach`` (broad → narrow → target)."""
    opts = [
        click.option(
            "--only",
            help=f"Comma list of kinds to keep: {', '.join(_KINDS)} (or 'all'). Composable.",
        ),
        click.option("--tools-only", is_flag=True, help="Alias for --only tool."),
        click.option(
            "--text-only", is_flag=True, help="Alias for --only text (the agent's prose)."
        ),
        click.option("--since", help="Keep events with ts > SINCE (ISO-8601; resume a CURSOR)."),
        click.option("--until", help="Keep events with ts <= UNTIL (ISO-8601)."),
        click.option(
            "--grep", "grep_pat", help="Keep events whose body or tool name matches REGEX."
        ),
        click.option(
            "--include-blank", is_flag=True, help="Keep events that render empty (harness noise)."
        ),
        click.option("--as-json", "as_json", is_flag=True, help="Machine-readable JSON lines."),
    ]
    for opt in reversed(opts):
        fn = opt(fn)
    return fn


def _cursor_options(fn):
    """Shared resume/persist options — survive a /compact in the reading agent."""
    opts = [
        click.option(
            "--resume",
            is_flag=True,
            help="Start from this session's SAVED cursor (--since wins if both given).",
        ),
        click.option(
            "--no-save", "no_save", is_flag=True, help="Peek without advancing the saved cursor."
        ),
    ]
    for opt in reversed(opts):
        fn = opt(fn)
    return fn


def _resolve_since(handle: str, since: str | None, resume: bool) -> str | None:
    """Explicit --since always wins; --resume falls back to the stored cursor."""
    if since:
        return since
    if resume:
        stored = _get_cursor(handle)
        if stored is None:
            click.echo(f"(no saved cursor for {handle} — reading from the start)", err=True)
        return stored
    return None


def _build_filter(
    only, tools_only, text_only, since, until, grep_pat, include_blank
) -> LiveFilter:
    try:
        pattern = re.compile(grep_pat, re.IGNORECASE) if grep_pat else None
    except re.error as exc:
        raise click.ClickException(f"bad --grep regex: {exc}") from exc
    return LiveFilter(
        kinds=_resolve_kinds(only, tools_only, text_only),
        since=since,
        until=until,
        grep=pattern,
        include_blank=include_blank,
    )


@live_cmd.command("show")
@click.argument("session")
@click.option("--tail", "-n", default=40, show_default=True, help="Show last N events.")
@click.option("--follow", "-f", is_flag=True, help="Keep streaming new events.")
@click.option("--digest", is_flag=True, help="Aggregate instead of listing (~200 bytes).")
@click.option(
    "--full",
    is_flag=True,
    help="Lossless records: whole bodies with newlines, call_id and error fields, "
    "tool results named after their call. For replay/export consumers.",
)
@_filter_options
@_cursor_options
def live_show(
    session: str,
    tail: int,
    follow: bool,
    digest: bool,
    full: bool,
    only: str | None,
    tools_only: bool,
    text_only: bool,
    since: str | None,
    until: str | None,
    grep_pat: str | None,
    include_blank: bool,
    as_json: bool,
    resume: bool,
    no_save: bool,
) -> None:
    """Print the TAIL of one session, locked to its id (bare/partial/handle/path).

    The one-shot "catch me up" read — cheap, because it costs one tool result
    instead of a notification per event. Narrow with --only/--grep/--since,
    collapse to counts with --digest, then resume from the printed CURSOR.

    \b
    sio live show <id> --text-only -n 10        # what the peer CONCLUDED
    sio live show <id> --tools-only --since T   # what it RAN since T
    sio live show <id> --grep 'episode_audio'   # target one thing
    sio live show <id> --digest                 # counts + CURSOR only
    """
    _agent, adapter, manifest = _locate(session)
    since = _resolve_since(manifest.handle, since, resume)
    filt = _build_filter(only, tools_only, text_only, since, until, grep_pat, include_blank)
    if not as_json and not digest:
        header = f"── {manifest.handle}  (last {tail})"
        click.echo(header + ("  · following" if follow else ""))
    _stream(
        adapter,
        manifest,
        tail,
        follow,
        filt,
        as_json=as_json,
        digest=digest,
        handle=manifest.handle,
        save=not no_save,
        full=full,
    )


@live_cmd.command("attach")
@click.argument("session")
@click.option(
    "--context",
    "-c",
    "tail",
    default=15,
    show_default=True,
    help="Lines of prior context to print before following.",
)
@_filter_options
@_cursor_options
def live_attach(
    session: str,
    tail: int,
    only: str | None,
    tools_only: bool,
    text_only: bool,
    since: str | None,
    until: str | None,
    grep_pat: str | None,
    include_blank: bool,
    as_json: bool,
    resume: bool,
    no_save: bool,
) -> None:
    """ATTACH to a live session from another session and follow it read-only.

    The companion to ``sio live ls``: find the peer session, then attach to keep
    watching it as it works — a short context tail, then a live stream. This is
    a read-only observer (it never writes to the attached session); Ctrl-C to
    detach. Live follow supports claude, pi, omp, codex, kimi, goose, dsh and opencode sessions.

    COST NOTE: every streamed event becomes a turn in the observing session,
    which re-reads its whole context. Prefer ``sio live show`` polling; attach
    only when you need real time, and detach when done.
    """
    _agent, adapter, manifest = _locate(session)
    since = _resolve_since(manifest.handle, since, resume)
    filt = _build_filter(only, tools_only, text_only, since, until, grep_pat, include_blank)

    # A harness detach (`TaskStop`, `timeout`, `kill`) sends SIGTERM, which
    # Python does NOT raise as an exception — so the cursor save on the way out
    # would silently never run. Route it through KeyboardInterrupt like Ctrl-C.
    def _on_term(_signum, _frame):
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _on_term)
    except ValueError:  # not the main thread — Ctrl-C path still works
        pass

    if not as_json:
        click.echo(
            f"⇢ attached to {manifest.handle}  ({tail} lines context · Ctrl-C to detach)"
        )
    _stream(
        adapter,
        manifest,
        tail,
        follow=True,
        filt=filt,
        as_json=as_json,
        handle=manifest.handle,
        save=not no_save,
    )


@live_cmd.command("cursors")
@click.option("--clear", "clear", help="Forget one session's cursor, or 'all'.")
@click.option("--as-json", "as_json", is_flag=True, help="Machine-readable output.")
def live_cursors(clear: str | None, as_json: bool) -> None:
    """List (or clear) saved resume cursors.

    Cursors live in ``$SIO_HOME/live-cursors.json`` (default ``~/.sio``) so a
    reading agent can resume a peer session even after its own context was
    compacted away.
    """
    if clear:
        store = {} if clear == "all" else {
            k: v for k, v in _load_cursors().items() if k != clear and not k.endswith(clear)
        }
        path = _cursor_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".tmp.{os.getpid()}")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(store, fh, indent=2, sort_keys=True)
            os.replace(tmp, path)
        except OSError as exc:
            raise click.ClickException(f"could not write {path}: {exc}") from exc
        click.echo(f"cleared; {len(store)} cursor(s) remain")
        return

    store = _load_cursors()
    if as_json:
        click.echo(json.dumps(store, indent=2, sort_keys=True))
        return
    if not store:
        click.echo(f"No saved cursors ({_cursor_path()}).")
        return
    rows = sorted(store.items(), key=lambda kv: kv[1].get("updated", ""), reverse=True)
    for handle, entry in rows:
        cur, upd = entry.get("cursor", "?"), entry.get("updated", "?")
        click.echo(f"{handle}  cursor={cur}  saved={upd}")
