#!/usr/bin/env python3
"""
Claude Code Archival Library — browse and search Claude Code conversation history.
Self-contained Python web app using only stdlib. No external dependencies.
Serves on localhost:8420 (configurable via .env) and auto-opens the browser.

Scans ~/.claude/projects/ and optionally a second directory (e.g. Windows-side
path when running in WSL). Configure via .env file — see .env.example.
"""

import json
import mimetypes
import os
import re
import sys
import threading
import webbrowser
from datetime import datetime, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote


def _load_dotenv():
    """Load .env file from the script's directory into os.environ (no overwrite)."""
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        return
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if key and key not in os.environ:
                os.environ[key] = value


_load_dotenv()

PORT = int(os.environ.get("WEB_PORT", "8420"))

# Frontend assets (HTML/CSS/JS) live alongside this script in static/.
STATIC_DIR = Path(__file__).resolve().parent / "static"

# ---------------------------------------------------------------------------
# Data Layer
# ---------------------------------------------------------------------------

class ClaudeHistoryWeb:
    def __init__(self):
        self.BASES = {"wsl": Path.home() / ".claude" / "projects"}
        win_dir = os.environ.get("CLAUDE_WIN_PROJECTS_DIR", "")
        if win_dir:
            self.BASES["win"] = Path(win_dir)
        # (base, dirname) -> resolved project path; resolution touches disk, so cache it.
        self._path_cache = {}

    # Message types to skip entirely
    SKIP_TYPES = {"queue-operation", "summary", "progress", "file-history-snapshot"}

    # Context window sizes. Sessions don't record which window they ran under, so
    # assume the standard one and upgrade if a session clearly exceeded it.
    DEFAULT_CONTEXT_WINDOW = 200_000
    LARGE_CONTEXT_WINDOW = 1_000_000

    # Directory names too generic to identify a project on their own — for these we
    # prefix the parent directory so nested projects stay distinguishable.
    GENERIC_SEGMENTS = {
        "api", "app", "apps", "backend", "build", "client", "config", "core",
        "current", "dev", "development", "dist", "docs", "environment",
        "environments", "frontend", "html", "infra", "infrastructure", "lib",
        "main", "packages", "prod", "production", "public", "scripts", "server",
        "src", "staging", "test", "tests", "tmp", "ui", "web", "www",
    }

    def get_all_projects(self):
        """Return list of projects across both bases."""
        projects = []
        for base_name, base_path in self.BASES.items():
            if not base_path.exists():
                continue
            for item in base_path.iterdir():
                if item.is_dir() and not item.name.startswith("."):
                    jsonls = list(item.glob("*.jsonl"))
                    session_count = len(jsonls)
                    project_path = self._dir_to_path(item.name, base_name)
                    # Read sessions-index if available
                    index_file = item / "sessions-index.json"
                    has_index = index_file.exists()
                    # Most recent activity = newest JSONL mtime
                    last_mtime = max((j.stat().st_mtime for j in jsonls), default=0)
                    projects.append({
                        "dir": item.name,
                        "path": project_path,
                        "title": self._path_to_title(project_path),
                        "base": base_name,
                        "sessionCount": session_count,
                        "hasIndex": has_index,
                        "modified": self._iso(last_mtime),
                        "_mtime": last_mtime,
                    })
        # Sort newest-first so the most recently active projects are up top
        projects.sort(key=lambda p: p["_mtime"], reverse=True)
        for p in projects:
            del p["_mtime"]
        return projects

    def get_sessions(self, project_dir, base="wsl"):
        """Return sessions for a project, using sessions-index.json when available."""
        base_path = self.BASES.get(base)
        if not base_path:
            return []
        pdir = base_path / project_dir
        if not pdir.exists():
            return []

        index_file = pdir / "sessions-index.json"
        sessions = []

        if index_file.exists():
            try:
                with open(index_file, "r", encoding="utf-8") as f:
                    idx = json.load(f)
                entries = idx.get("entries", [])
                for entry in entries:
                    sid = entry.get("sessionId", "")
                    sessions.append({
                        "id": sid,
                        "aiTitle": self._get_ai_title(pdir / f"{sid}.jsonl"),
                        "summary": entry.get("summary", ""),
                        "firstPrompt": entry.get("firstPrompt", ""),
                        "messageCount": entry.get("messageCount", 0),
                        "created": entry.get("created", ""),
                        "modified": entry.get("modified", ""),
                        "gitBranch": entry.get("gitBranch", ""),
                        "projectPath": entry.get("projectPath", ""),
                    })
            except Exception:
                pass

        # Also pick up JSONL files not in the index
        indexed_ids = {s["id"] for s in sessions}
        for jsonl in pdir.glob("*.jsonl"):
            sid = jsonl.stem
            if sid in indexed_ids:
                continue
            # Fallback: scan first line
            first_prompt = ""
            created = ""
            try:
                with open(jsonl, "r", encoding="utf-8") as f:
                    for line in f:
                        msg = self._parse_line(line)
                        if not msg:
                            continue
                        if msg.get("type") == "user" and msg.get("userType") == "external":
                            content = msg.get("message", {}).get("content", "")
                            if isinstance(content, str) and content:
                                first_prompt = content[:200]
                            created = msg.get("timestamp", "")
                            break
            except Exception:
                pass
            sessions.append({
                "id": sid,
                "aiTitle": self._get_ai_title(jsonl),
                "summary": "",
                "firstPrompt": first_prompt,
                "messageCount": 0,
                "created": created,
                "modified": self._iso(jsonl.stat().st_mtime),
                "gitBranch": "",
                "projectPath": "",
            })

        # Sort newest first
        sessions.sort(key=lambda s: s.get("modified") or s.get("created") or "", reverse=True)
        return sessions

    def get_session_turns(self, project_dir, session_id, base="wsl"):
        """Parse a session JSONL into structured conversation turns plus context usage."""
        empty = {"turns": [], "context": None}
        base_path = self.BASES.get(base)
        if not base_path:
            return empty
        jsonl_path = base_path / project_dir / f"{session_id}.jsonl"
        if not jsonl_path.exists():
            return empty

        messages = []
        try:
            with open(jsonl_path, "r", encoding="utf-8") as f:
                for line in f:
                    msg = self._parse_line(line)
                    if msg and msg.get("type") not in self.SKIP_TYPES:
                        messages.append(msg)
        except Exception:
            return empty

        return {
            "turns": self._group_into_turns(messages),
            "context": self._context_usage(messages),
        }

    def search(self, query, limit=50):
        """Full-text search across all sessions in all bases."""
        results = []
        pattern = re.compile(re.escape(query), re.IGNORECASE)

        for base_name, base_path in self.BASES.items():
            if not base_path.exists():
                continue
            for pdir in sorted(base_path.iterdir()):
                if not pdir.is_dir() or pdir.name.startswith("."):
                    continue
                for jsonl in pdir.glob("*.jsonl"):
                    try:
                        with open(jsonl, "r", encoding="utf-8") as f:
                            for line_no, line in enumerate(f, 1):
                                msg = self._parse_line(line)
                                if not msg or msg.get("type") in self.SKIP_TYPES:
                                    continue
                                text = self._extract_searchable_text(msg)
                                if text and pattern.search(text):
                                    ts = msg.get("timestamp", "")
                                    # Build snippet with highlighted match
                                    match = pattern.search(text)
                                    start = max(0, match.start() - 80)
                                    end = min(len(text), match.end() + 80)
                                    snippet = text[start:end]
                                    if start > 0:
                                        snippet = "..." + snippet
                                    if end < len(text):
                                        snippet = snippet + "..."

                                    ppath = self._dir_to_path(pdir.name, base_name)
                                    results.append({
                                        "project": pdir.name,
                                        "projectPath": ppath,
                                        "projectTitle": self._path_to_title(ppath),
                                        "sessionId": jsonl.stem,
                                        "base": base_name,
                                        "lineNo": line_no,
                                        "timestamp": ts,
                                        "msgType": msg.get("type", ""),
                                        "snippet": snippet,
                                    })
                                    if len(results) >= limit:
                                        results.sort(key=lambda r: r["timestamp"], reverse=True)
                                        return results
                    except Exception:
                        continue

        results.sort(key=lambda r: r["timestamp"], reverse=True)
        return results

    def get_oldest(self):
        """Find the oldest session across all projects."""
        oldest_time = None
        oldest_info = None

        for base_name, base_path in self.BASES.items():
            if not base_path.exists():
                continue
            for pdir in base_path.iterdir():
                if not pdir.is_dir() or pdir.name.startswith("."):
                    continue
                for jsonl in pdir.glob("*.jsonl"):
                    try:
                        with open(jsonl, "r", encoding="utf-8") as f:
                            first_line = f.readline()
                        msg = self._parse_line(first_line)
                        if not msg:
                            continue
                        ts = msg.get("timestamp", "")
                        if not ts:
                            continue
                        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        if oldest_time is None or dt < oldest_time:
                            oldest_time = dt
                            first_prompt = self._get_first_prompt(jsonl)
                            oldest_info = {
                                "project": pdir.name,
                                "projectPath": self._dir_to_path(pdir.name, base_name),
                                "sessionId": jsonl.stem,
                                "base": base_name,
                                "timestamp": ts,
                                "firstPrompt": first_prompt,
                            }
                    except Exception:
                        continue

        return oldest_info

    # --- helpers ---

    def _context_usage(self, messages):
        """How much of the context window the session was using when it ended.

        Every assistant message reports the tokens that were in front of the model
        for that request, so the last main-chain message's totals *are* the session's
        final context size — a compaction shows up as a drop, as it should. Sidechain
        (sub-agent) messages have their own separate window, so they're excluded.
        """
        used = peak = 0
        model = ""
        for msg in messages:
            if msg.get("type") != "assistant" or msg.get("isSidechain"):
                continue
            message = msg.get("message") or {}
            usage = message.get("usage")
            if not isinstance(usage, dict):
                continue
            total = sum(int(usage.get(k) or 0) for k in (
                "input_tokens", "cache_creation_input_tokens",
                "cache_read_input_tokens", "output_tokens",
            ))
            if not total:
                continue
            used = total
            peak = max(peak, total)
            model = message.get("model") or model

        if not used:
            return None
        window = (self.LARGE_CONTEXT_WINDOW if peak > self.DEFAULT_CONTEXT_WINDOW
                  else self.DEFAULT_CONTEXT_WINDOW)
        return {"used": used, "peak": peak, "window": window, "model": model}

    def _iso(self, mtime):
        """Format an epoch mtime as a UTC ISO timestamp."""
        if not mtime:
            return ""
        return datetime.fromtimestamp(mtime, timezone.utc).isoformat()

    def _dir_to_path(self, dirname, base="wsl"):
        """Resolve a project dir name back to the real filesystem path.

        Dir names are paths with every `/` replaced by `-`, which is lossy: a
        directory whose own name contains a dash (tc-auto-post-update) is
        indistinguishable from nested directories. So rather than guessing, read
        the path the session itself recorded, and only fall back to guessing.
        """
        key = (base, dirname)
        if key in self._path_cache:
            return self._path_cache[key]

        base_path = self.BASES.get(base)
        pdir = base_path / dirname if base_path else None
        path = None
        if pdir and pdir.is_dir():
            path = self._recorded_path(pdir)
        if not path:
            path = self._guess_path(dirname)

        self._path_cache[key] = path
        return path

    def _recorded_path(self, pdir):
        """Read the project path recorded inside the session data, if present."""
        index_file = pdir / "sessions-index.json"
        if index_file.exists():
            try:
                with open(index_file, "r", encoding="utf-8") as f:
                    idx = json.load(f)
                recorded = idx.get("originalPath")
                if not recorded:
                    for entry in idx.get("entries", []):
                        recorded = entry.get("projectPath")
                        if recorded:
                            break
                if recorded:
                    return recorded
            except Exception:
                pass

        # Otherwise take `cwd` off the first message that carries one. Messages
        # are small at the head of the file, so this reads only a few lines.
        for jsonl in sorted(pdir.glob("*.jsonl"), key=lambda j: -j.stat().st_mtime):
            try:
                with open(jsonl, "r", encoding="utf-8") as f:
                    for _ in range(50):
                        line = f.readline()
                        if not line:
                            break
                        msg = self._parse_line(line)
                        if msg and msg.get("cwd"):
                            return msg["cwd"]
            except Exception:
                continue
        return None

    def _guess_path(self, dirname):
        """Best-effort path reconstruction when nothing recorded one.

        Walks the real filesystem, preferring the longest dash-joined segment
        that actually exists, so `-home-user-dev-my-app` resolves to
        `/home/user/dev/my-app` when that directory is present.
        """
        # Windows: C--Users-user-projects-myapp -> C:\Users\user\projects\myapp
        if re.match(r"^[A-Za-z]--", dirname):
            drive, rest = dirname[0], dirname[3:]
            return f"{drive}:\\" + rest.replace("-", "\\")

        tokens = [t for t in dirname.lstrip("-").split("-") if t]
        segments = []
        i = 0
        while i < len(tokens):
            probe = Path("/", *segments)
            # Longest match first, so multi-word directory names win over nesting.
            for j in range(len(tokens), i, -1):
                candidate = "-".join(tokens[i:j])
                if j == i + 1 or (probe / candidate).is_dir():
                    segments.append(candidate)
                    i = j
                    break
        return "/" + "/".join(segments)

    def _path_to_title(self, path):
        """Human-readable project name from a path (/home/me/tc-auto -> Tc Auto)."""
        parts = [p for p in re.split(r"[/\\]", path or "") if p and not p.endswith(":")]
        if not parts:
            return path or "(unknown)"
        title = self._prettify(parts[-1])
        # A trailing "staging" or "frontend" says nothing on its own — add its parent.
        if len(parts) > 1 and parts[-1].lower() in self.GENERIC_SEGMENTS:
            title = self._prettify(parts[-2]) + " / " + title
        return title

    def _prettify(self, segment):
        words = [w for w in re.split(r"[-_.\s]+", segment) if w]
        return " ".join(w if w[:1].isupper() else w.capitalize() for w in words) or segment

    def _get_ai_title(self, jsonl_path):
        """Return the Claude-generated session title, if the session has one.

        Sessions record `{"type": "ai-title", "aiTitle": ...}` lines, refining the
        title as the conversation grows — the last one wins. Only lines containing
        the marker are parsed, so this stays cheap on multi-megabyte transcripts.
        """
        title = ""
        try:
            with open(jsonl_path, "rb") as f:
                for line in f:
                    if b'"ai-title"' not in line:
                        continue
                    msg = self._parse_line(line.decode("utf-8", "replace"))
                    if msg and msg.get("type") == "ai-title" and msg.get("aiTitle"):
                        title = msg["aiTitle"]
        except Exception:
            pass
        return title

    def _parse_line(self, line):
        try:
            return json.loads(line.strip())
        except (json.JSONDecodeError, ValueError):
            return None

    def _get_first_prompt(self, jsonl_path):
        try:
            with open(jsonl_path, "r", encoding="utf-8") as f:
                for line in f:
                    msg = self._parse_line(line)
                    if not msg:
                        continue
                    if msg.get("type") == "user" and msg.get("userType") == "external":
                        content = msg.get("message", {}).get("content", "")
                        if isinstance(content, str):
                            return content[:200]
        except Exception:
            pass
        return ""

    def _extract_searchable_text(self, msg):
        """Extract plain text from a message for search matching."""
        mtype = msg.get("type")
        if mtype == "user":
            content = msg.get("message", {}).get("content", "")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = []
                for c in content:
                    if isinstance(c, dict):
                        if c.get("type") == "tool_result":
                            parts.append(str(c.get("content", ""))[:500])
                return " ".join(parts)
        elif mtype == "assistant":
            content = msg.get("message", {}).get("content", [])
            if isinstance(content, list):
                parts = []
                for c in content:
                    if isinstance(c, dict):
                        if c.get("type") == "text":
                            parts.append(c.get("text", ""))
                        elif c.get("type") == "thinking":
                            parts.append(c.get("thinking", ""))
                return " ".join(parts)
            elif isinstance(content, str):
                return content
        return ""

    def _group_into_turns(self, messages):
        """Group raw messages into conversation turns.

        A turn starts with a user message where userType=external and content is a string.
        Everything after that until the next such user message is the assistant response
        (which includes assistant text/tool_use blocks and internal tool_result user messages).
        """
        turns = []
        current_turn = None

        for msg in messages:
            mtype = msg.get("type")

            if mtype == "user":
                user_type = msg.get("userType", "")
                content = msg.get("message", {}).get("content", "")

                # Real user turn: external user with string content
                if user_type == "external" and isinstance(content, str) and content.strip():
                    # Save previous turn
                    if current_turn:
                        turns.append(current_turn)
                    current_turn = {
                        "userMessage": content,
                        "userTimestamp": msg.get("timestamp", ""),
                        "assistantBlocks": [],
                        "toolInteractions": [],  # paired tool_use + tool_result
                    }
                elif user_type == "external" and isinstance(content, list):
                    # Could be tool_result messages — attach to current turn
                    if current_turn:
                        for c in content:
                            if isinstance(c, dict) and c.get("type") == "tool_result":
                                self._attach_tool_result(current_turn, c)
                # Internal user messages (tool results from system)
                elif isinstance(content, list):
                    if current_turn:
                        for c in content:
                            if isinstance(c, dict) and c.get("type") == "tool_result":
                                self._attach_tool_result(current_turn, c)

            elif mtype == "assistant":
                if not current_turn:
                    # Orphan assistant message — create a placeholder turn
                    current_turn = {
                        "userMessage": "",
                        "userTimestamp": "",
                        "assistantBlocks": [],
                        "toolInteractions": [],
                    }

                content = msg.get("message", {}).get("content", [])
                if isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        if btype == "text":
                            current_turn["assistantBlocks"].append({
                                "type": "text",
                                "text": block.get("text", ""),
                            })
                        elif btype == "thinking":
                            # Encrypted/interleaved thinking is stored with a
                            # signature but no text — there is nothing to show,
                            # so don't emit an expandable block for it.
                            thinking = block.get("thinking", "")
                            if thinking.strip():
                                current_turn["assistantBlocks"].append({
                                    "type": "thinking",
                                    "thinking": thinking,
                                })
                        elif btype == "tool_use":
                            # Start a tool interaction, result will be attached later
                            current_turn["toolInteractions"].append({
                                "id": block.get("id", ""),
                                "name": block.get("name", ""),
                                "input": block.get("input", {}),
                                "result": None,
                                "isError": False,
                            })
                            current_turn["assistantBlocks"].append({
                                "type": "tool_use",
                                "toolId": block.get("id", ""),
                                "name": block.get("name", ""),
                                "input": block.get("input", {}),
                            })
                elif isinstance(content, str) and content.strip():
                    current_turn["assistantBlocks"].append({
                        "type": "text",
                        "text": content,
                    })

        if current_turn:
            turns.append(current_turn)

        return turns

    def _attach_tool_result(self, turn, result_block):
        """Match a tool_result to its tool_use by ID."""
        tool_use_id = result_block.get("tool_use_id", "")
        content = result_block.get("content", "")
        is_error = result_block.get("is_error", False)

        for interaction in turn["toolInteractions"]:
            if interaction["id"] == tool_use_id:
                # Truncate very long results for the API response
                if isinstance(content, str) and len(content) > 10000:
                    content = content[:10000] + "\n... (truncated)"
                interaction["result"] = content
                interaction["isError"] = is_error
                break


# ---------------------------------------------------------------------------
# API Layer
# ---------------------------------------------------------------------------

data = ClaudeHistoryWeb()


class APIHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Suppress default access logs
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        params = parse_qs(parsed.query)

        # API routing
        if path == "/api/projects":
            self._json_response(data.get_all_projects())

        elif path.startswith("/api/projects/") and path.endswith("/sessions"):
            # /api/projects/<dir>/sessions?base=wsl
            parts = path.split("/")
            # parts = ['', 'api', 'projects', '<dir>', 'sessions']
            project_dir = parts[3]
            base = params.get("base", ["wsl"])[0]
            self._json_response(data.get_sessions(project_dir, base))

        elif path.startswith("/api/session/"):
            # /api/session/<dir>/<id>?base=wsl
            parts = path.split("/")
            # parts = ['', 'api', 'session', '<dir>', '<id>']
            if len(parts) >= 5:
                project_dir = parts[3]
                session_id = parts[4]
                base = params.get("base", ["wsl"])[0]
                self._json_response(data.get_session_turns(project_dir, session_id, base))
            else:
                self._json_response({"error": "Invalid session path"}, 400)

        elif path == "/api/search":
            q = params.get("q", [""])[0]
            limit = int(params.get("limit", ["50"])[0])
            if not q:
                self._json_response({"error": "Missing query parameter 'q'"}, 400)
            else:
                self._json_response(data.search(q, limit))

        elif path == "/api/oldest":
            result = data.get_oldest()
            if result:
                self._json_response(result)
            else:
                self._json_response({"error": "No sessions found"}, 404)

        elif path.startswith("/api/"):
            self._json_response({"error": "Not found"}, 404)

        else:
            # Anything else is a static frontend asset.
            self._serve_static("index.html" if path == "/" else path.lstrip("/"))

    def _json_response(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, relpath):
        # Resolve within STATIC_DIR and reject path traversal.
        target = (STATIC_DIR / relpath).resolve()
        if STATIC_DIR not in target.parents or not target.is_file():
            self._json_response({"error": "Not found"}, 404)
            return

        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"

        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        # Assets are read from disk per request; without this the browser keeps
        # serving a stale app.js/app.css after the files change.
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

class ReusableHTTPServer(HTTPServer):
    allow_reuse_address = True


def main():
    server = ReusableHTTPServer(("127.0.0.1", PORT), APIHandler)
    print(f"Claude Code Archival Library running at http://127.0.0.1:{PORT}")
    print("Press Ctrl+C to stop.\n")

    # Auto-open browser after a short delay
    threading.Timer(0.5, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}")).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.server_close()


if __name__ == "__main__":
    main()
