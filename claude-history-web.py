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
from datetime import datetime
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

    # Message types to skip entirely
    SKIP_TYPES = {"queue-operation", "summary", "progress", "file-history-snapshot"}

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
                    project_path = self._dir_to_path(item.name)
                    # Read sessions-index if available
                    index_file = item / "sessions-index.json"
                    has_index = index_file.exists()
                    # Most recent activity = newest JSONL mtime
                    last_mtime = max((j.stat().st_mtime for j in jsonls), default=0)
                    projects.append({
                        "dir": item.name,
                        "path": project_path,
                        "base": base_name,
                        "sessionCount": session_count,
                        "hasIndex": has_index,
                        "modified": datetime.fromtimestamp(last_mtime).isoformat() + "Z" if last_mtime else "",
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
                    sessions.append({
                        "id": entry.get("sessionId", ""),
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
            mtime = jsonl.stat().st_mtime
            sessions.append({
                "id": sid,
                "summary": "",
                "firstPrompt": first_prompt,
                "messageCount": 0,
                "created": created,
                "modified": datetime.fromtimestamp(mtime).isoformat() + "Z",
                "gitBranch": "",
                "projectPath": "",
            })

        # Sort newest first
        sessions.sort(key=lambda s: s.get("modified") or s.get("created") or "", reverse=True)
        return sessions

    def get_session_turns(self, project_dir, session_id, base="wsl"):
        """Parse a session JSONL into structured conversation turns."""
        base_path = self.BASES.get(base)
        if not base_path:
            return []
        jsonl_path = base_path / project_dir / f"{session_id}.jsonl"
        if not jsonl_path.exists():
            return []

        messages = []
        try:
            with open(jsonl_path, "r", encoding="utf-8") as f:
                for line in f:
                    msg = self._parse_line(line)
                    if msg and msg.get("type") not in self.SKIP_TYPES:
                        messages.append(msg)
        except Exception:
            return []

        return self._group_into_turns(messages)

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

                                    results.append({
                                        "project": pdir.name,
                                        "projectPath": self._dir_to_path(pdir.name),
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
                                "projectPath": self._dir_to_path(pdir.name),
                                "sessionId": jsonl.stem,
                                "base": base_name,
                                "timestamp": ts,
                                "firstPrompt": first_prompt,
                            }
                    except Exception:
                        continue

        return oldest_info

    # --- helpers ---

    def _dir_to_path(self, dirname):
        """Convert project dir name back to a readable path."""
        # e.g. -home-user-dev-poker -> /home/user/dev/poker
        # Windows: C--Users-user-projects-myapp -> C:\Users\user\projects\myapp
        if dirname.startswith("C-"):
            # Windows: first - after C is the : separator, second - is the root \
            rest = dirname[2:]  # strip "C-"
            return "C:\\" + rest.lstrip("-").replace("-", "\\")
        return "/" + dirname.lstrip("-").replace("-", "/")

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
                            current_turn["assistantBlocks"].append({
                                "type": "thinking",
                                "thinking": block.get("thinking", ""),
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
