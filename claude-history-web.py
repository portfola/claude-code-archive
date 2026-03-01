#!/usr/bin/env python3
"""
Claude History Web Browser — browse and search Claude Code conversation history.
Self-contained Python web app using only stdlib. No external dependencies.
Serves on localhost:8420 (configurable via .env) and auto-opens the browser.

Scans ~/.claude/projects/ and optionally a second directory (e.g. Windows-side
path when running in WSL). Configure via .env file — see .env.example.
"""

import json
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
            for item in sorted(base_path.iterdir()):
                if item.is_dir() and not item.name.startswith("."):
                    session_count = len(list(item.glob("*.jsonl")))
                    project_path = self._dir_to_path(item.name)
                    # Read sessions-index if available
                    index_file = item / "sessions-index.json"
                    has_index = index_file.exists()
                    projects.append({
                        "dir": item.name,
                        "path": project_path,
                        "base": base_name,
                        "sessionCount": session_count,
                        "hasIndex": has_index,
                    })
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

        elif path == "/" or path == "/index.html":
            self._serve_spa()

        else:
            self._json_response({"error": "Not found"}, 404)

    def _json_response(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_spa(self):
        body = SPA_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# ---------------------------------------------------------------------------
# Frontend SPA (embedded HTML/CSS/JS)
# ---------------------------------------------------------------------------

SPA_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Claude History Browser</title>
<style>
/* ---- Reset & base ---- */
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
html, body { height: 100%; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", sans-serif; background: #0d1117; color: #c9d1d9; }
a { color: #58a6ff; text-decoration: none; }
a:hover { text-decoration: underline; }
code, pre { font-family: "Fira Code", "Cascadia Code", "JetBrains Mono", monospace; }
::-webkit-scrollbar { width: 8px; }
::-webkit-scrollbar-track { background: #161b22; }
::-webkit-scrollbar-thumb { background: #30363d; border-radius: 4px; }
::-webkit-scrollbar-thumb:hover { background: #484f58; }

/* ---- Layout ---- */
#app { display: flex; height: 100vh; }
#sidebar { width: 300px; min-width: 300px; background: #161b22; border-right: 1px solid #30363d; display: flex; flex-direction: column; overflow: hidden; }
#main { flex: 1; display: flex; flex-direction: column; overflow: hidden; }

/* ---- Sidebar ---- */
#sidebar-header { padding: 16px; border-bottom: 1px solid #30363d; }
#sidebar-header h1 { font-size: 16px; color: #f0f6fc; margin-bottom: 8px; }
#search-bar { display: flex; gap: 6px; }
#search-bar input { flex: 1; background: #0d1117; border: 1px solid #30363d; border-radius: 6px; padding: 6px 10px; color: #c9d1d9; font-size: 13px; outline: none; }
#search-bar input:focus { border-color: #58a6ff; }
#search-bar input::placeholder { color: #484f58; }
#search-bar button { background: #21262d; border: 1px solid #30363d; border-radius: 6px; padding: 6px 10px; color: #c9d1d9; cursor: pointer; font-size: 13px; }
#search-bar button:hover { background: #30363d; }

#project-list { flex: 1; overflow-y: auto; }
.project-item { padding: 10px 16px; border-bottom: 1px solid #21262d; cursor: pointer; transition: background 0.15s; }
.project-item:hover { background: #1c2128; }
.project-item.active { background: #1f6feb22; border-left: 3px solid #58a6ff; }
.project-item .project-path { font-size: 13px; color: #f0f6fc; font-weight: 500; word-break: break-all; }
.project-item .project-meta { font-size: 11px; color: #484f58; margin-top: 2px; }
.base-badge { font-size: 10px; padding: 1px 5px; border-radius: 3px; font-weight: 600; margin-left: 4px; }
.base-badge.wsl { background: #1f6feb33; color: #58a6ff; }
.base-badge.win { background: #da363333; color: #f85149; }

/* ---- Main content ---- */
#main-header { padding: 12px 20px; border-bottom: 1px solid #30363d; background: #161b22; display: flex; align-items: center; gap: 10px; min-height: 48px; }
#main-header .breadcrumb { font-size: 13px; color: #8b949e; flex: 1; }
#main-header .breadcrumb span { cursor: pointer; color: #58a6ff; }
#main-header .breadcrumb span:hover { text-decoration: underline; }
#export-btn { background: #21262d; border: 1px solid #30363d; border-radius: 6px; padding: 5px 12px; color: #c9d1d9; cursor: pointer; font-size: 12px; white-space: nowrap; }
#export-btn:hover { background: #30363d; }
#main-content { flex: 1; overflow-y: auto; padding: 20px; }

/* ---- Session list ---- */
.session-item { background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 14px 18px; margin-bottom: 10px; cursor: pointer; transition: border-color 0.15s, background 0.15s; }
.session-item:hover { border-color: #58a6ff; background: #1c2128; }
.session-summary { font-size: 14px; color: #f0f6fc; font-weight: 500; margin-bottom: 4px; }
.session-prompt { font-size: 12px; color: #8b949e; margin-bottom: 6px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.session-meta { font-size: 11px; color: #484f58; display: flex; gap: 12px; }

/* ---- Conversation view ---- */
.turn { margin-bottom: 24px; }
.turn-user { display: flex; justify-content: flex-end; margin-bottom: 8px; }
.turn-user .bubble { background: #1f6feb; color: #f0f6fc; border-radius: 12px 12px 2px 12px; padding: 10px 14px; max-width: 75%; font-size: 14px; line-height: 1.5; white-space: pre-wrap; word-wrap: break-word; }
.turn-assistant { margin-left: 0; }
.assistant-block { margin-bottom: 8px; }
.assistant-block.text-block { background: #161b22; border: 1px solid #30363d; border-radius: 12px 12px 12px 2px; padding: 12px 16px; max-width: 85%; font-size: 14px; line-height: 1.6; word-wrap: break-word; }
.assistant-block.text-block p { margin-bottom: 8px; }
.assistant-block.text-block p:last-child { margin-bottom: 0; }
.thinking-block { background: #1c1c2e; border: 1px solid #2d2d44; border-radius: 8px; padding: 10px 14px; max-width: 85%; font-size: 12px; color: #8b8bae; font-style: italic; line-height: 1.5; cursor: pointer; white-space: pre-wrap; word-wrap: break-word; }
.thinking-block.collapsed { max-height: 40px; overflow: hidden; position: relative; }
.thinking-block.collapsed::after { content: "... click to expand"; position: absolute; bottom: 0; right: 10px; background: #1c1c2e; padding: 0 8px; color: #6e6e8a; font-size: 11px; }
.thinking-label { font-size: 10px; text-transform: uppercase; letter-spacing: 0.5px; color: #6e6e8a; margin-bottom: 4px; }

/* ---- Tool cards ---- */
.tool-card { background: #1c2128; border: 1px solid #30363d; border-radius: 8px; margin-bottom: 6px; max-width: 85%; overflow: hidden; }
.tool-card-header { display: flex; align-items: center; gap: 8px; padding: 8px 12px; cursor: pointer; font-size: 12px; transition: background 0.15s; }
.tool-card-header:hover { background: #21262d; }
.tool-card-header .tool-icon { color: #d29922; font-weight: 700; }
.tool-card-header .tool-name { color: #f0f6fc; font-weight: 600; }
.tool-card-header .tool-param { color: #8b949e; flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tool-card-header .tool-chevron { color: #484f58; transition: transform 0.2s; font-size: 10px; }
.tool-card-header .tool-chevron.open { transform: rotate(90deg); }
.tool-card-body { display: none; border-top: 1px solid #30363d; padding: 10px 12px; font-size: 12px; }
.tool-card-body.open { display: block; }
.tool-card-body pre { background: #0d1117; border-radius: 4px; padding: 8px; overflow-x: auto; font-size: 11px; line-height: 1.4; color: #c9d1d9; white-space: pre-wrap; word-wrap: break-word; }
.tool-card-body .tool-section-label { font-size: 10px; text-transform: uppercase; letter-spacing: 0.5px; color: #8b949e; margin: 6px 0 4px; }
.tool-card-body .tool-section-label:first-child { margin-top: 0; }
.tool-error { color: #f85149; }
.tool-result-content { max-height: 300px; overflow-y: auto; }

/* ---- Search results ---- */
.search-result { background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 12px 16px; margin-bottom: 8px; cursor: pointer; transition: border-color 0.15s; }
.search-result:hover { border-color: #58a6ff; }
.search-result .sr-project { font-size: 11px; color: #58a6ff; }
.search-result .sr-time { font-size: 11px; color: #484f58; margin-left: 8px; }
.search-result .sr-type { font-size: 10px; padding: 1px 5px; border-radius: 3px; margin-left: 6px; }
.search-result .sr-type.user { background: #1f6feb33; color: #58a6ff; }
.search-result .sr-type.assistant { background: #23863633; color: #3fb950; }
.search-result .sr-snippet { font-size: 13px; color: #c9d1d9; margin-top: 6px; line-height: 1.4; }
.search-result .sr-snippet mark { background: #d29922; color: #0d1117; border-radius: 2px; padding: 0 2px; }

/* ---- Markdown ---- */
.md h1, .md h2, .md h3, .md h4 { color: #f0f6fc; margin: 12px 0 6px; }
.md h1 { font-size: 20px; border-bottom: 1px solid #30363d; padding-bottom: 4px; }
.md h2 { font-size: 17px; }
.md h3 { font-size: 15px; }
.md code { background: #21262d; padding: 2px 5px; border-radius: 3px; font-size: 0.9em; }
.md pre { background: #0d1117; border: 1px solid #30363d; border-radius: 6px; padding: 12px; overflow-x: auto; margin: 8px 0; }
.md pre code { background: none; padding: 0; font-size: 12px; line-height: 1.5; }
.md ul, .md ol { margin: 6px 0 6px 20px; }
.md li { margin-bottom: 3px; }
.md blockquote { border-left: 3px solid #30363d; padding-left: 12px; color: #8b949e; margin: 6px 0; }
.md strong { color: #f0f6fc; }
.md hr { border: none; border-top: 1px solid #30363d; margin: 12px 0; }
.md table { border-collapse: collapse; margin: 8px 0; }
.md th, .md td { border: 1px solid #30363d; padding: 6px 10px; font-size: 13px; }
.md th { background: #161b22; }

/* ---- Loading & empty states ---- */
.loading { text-align: center; padding: 40px; color: #484f58; }
.loading::after { content: ""; display: inline-block; width: 16px; height: 16px; border: 2px solid #30363d; border-top-color: #58a6ff; border-radius: 50%; animation: spin 0.8s linear infinite; margin-left: 8px; vertical-align: middle; }
@keyframes spin { to { transform: rotate(360deg); } }
.empty-state { text-align: center; padding: 60px 20px; color: #484f58; }
.empty-state h2 { color: #8b949e; font-size: 18px; margin-bottom: 8px; }

/* ---- Keyboard shortcut hint ---- */
.kbd { font-size: 10px; background: #21262d; border: 1px solid #30363d; border-radius: 3px; padding: 1px 5px; color: #8b949e; }

/* ---- Turn timestamp ---- */
.turn-timestamp { font-size: 11px; color: #484f58; margin-bottom: 4px; text-align: right; }
</style>
</head>
<body>
<div id="app">
  <div id="sidebar">
    <div id="sidebar-header">
      <h1>Claude History</h1>
      <div id="search-bar">
        <input type="text" id="search-input" placeholder="Search all history... (Ctrl+K)" />
        <button id="search-btn">Go</button>
      </div>
    </div>
    <div id="project-list"></div>
  </div>
  <div id="main">
    <div id="main-header"><div class="breadcrumb" id="breadcrumb"></div><button id="export-btn" style="display:none">Export</button></div>
    <div id="main-content">
      <div class="empty-state">
        <h2>Welcome to Claude History Browser</h2>
        <p>Select a project from the sidebar to browse conversations.</p>
        <p style="margin-top:8px">Use <span class="kbd">Ctrl+K</span> to search across all history.</p>
      </div>
    </div>
  </div>
</div>

<script>
// ---- State ----
let allProjects = [];
let currentView = "home"; // home | sessions | conversation | search
let currentTurns = null;   // turns data for current conversation (for export)
let currentSessionMeta = null; // {dir, sessionId, base} for export filename

// ---- API helpers ----
async function api(path) {
  const res = await fetch(path);
  return res.json();
}

// ---- Markdown renderer (basic) ----
function renderMarkdown(text) {
  if (!text) return "";
  let html = text;

  // Escape HTML
  html = html.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

  // Code blocks (fenced)
  html = html.replace(/```(\w*)\n([\s\S]*?)```/g, function(_, lang, code) {
    return '<pre><code class="lang-' + lang + '">' + code.trim() + '</code></pre>';
  });

  // Inline code
  html = html.replace(/`([^`\n]+)`/g, '<code>$1</code>');

  // Headers
  html = html.replace(/^#### (.+)$/gm, '<h4>$1</h4>');
  html = html.replace(/^### (.+)$/gm, '<h3>$1</h3>');
  html = html.replace(/^## (.+)$/gm, '<h2>$1</h2>');
  html = html.replace(/^# (.+)$/gm, '<h1>$1</h1>');

  // Bold and italic
  html = html.replace(/\*\*\*(.+?)\*\*\*/g, '<strong><em>$1</em></strong>');
  html = html.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
  html = html.replace(/\*(.+?)\*/g, '<em>$1</em>');

  // Blockquotes
  html = html.replace(/^&gt; (.+)$/gm, '<blockquote>$1</blockquote>');

  // Horizontal rules
  html = html.replace(/^---$/gm, '<hr>');

  // Links
  html = html.replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<a href="$2" target="_blank">$1</a>');

  // Unordered lists
  html = html.replace(/^(\s*)[-*] (.+)$/gm, function(_, indent, item) {
    return '<li style="margin-left:' + (indent.length * 10) + 'px">' + item + '</li>';
  });
  // Wrap consecutive <li> in <ul>
  html = html.replace(/((?:<li[^>]*>.*<\/li>\n?)+)/g, '<ul>$1</ul>');

  // Paragraphs: wrap remaining text blocks
  html = html.replace(/^(?!<[hupbloat]|<\/[hupbloat]|<hr|<code|<pre|<ul|<li|<blockquote)(.+)$/gm, '<p>$1</p>');

  // Clean up extra newlines
  html = html.replace(/\n{2,}/g, '\n');

  return html;
}

// ---- Rendering ----

function renderProjectList(projects) {
  const el = document.getElementById("project-list");
  if (!projects.length) {
    el.innerHTML = '<div class="empty-state"><p>No projects found</p></div>';
    return;
  }
  el.innerHTML = projects.map(p => {
    const shortPath = p.path.split("/").slice(-2).join("/");
    return `<div class="project-item" data-dir="${esc(p.dir)}" data-base="${esc(p.base)}">
      <div class="project-path">${esc(shortPath)}<span class="base-badge ${esc(p.base)}">${p.base.toUpperCase()}</span></div>
      <div class="project-meta">${p.sessionCount} session${p.sessionCount !== 1 ? "s" : ""} &middot; ${esc(p.path)}</div>
    </div>`;
  }).join("");

  el.querySelectorAll(".project-item").forEach(item => {
    item.addEventListener("click", () => {
      const dir = item.dataset.dir;
      const base = item.dataset.base;
      location.hash = `#project/${base}/${dir}`;
    });
  });
}

async function showSessions(dir, base) {
  currentView = "sessions";
  const mc = document.getElementById("main-content");
  mc.innerHTML = '<div class="loading">Loading sessions</div>';
  updateBreadcrumb([{label: "Projects", hash: "#"}, {label: dirToShortPath(dir)}]);
  highlightProject(dir, base);

  const sessions = await api(`/api/projects/${encodeURIComponent(dir)}/sessions?base=${base}`);
  if (!sessions.length) {
    mc.innerHTML = '<div class="empty-state"><h2>No sessions</h2><p>This project has no conversation history.</p></div>';
    return;
  }

  mc.innerHTML = sessions.map(s => {
    const title = s.summary || truncate(s.firstPrompt, 80) || s.id;
    const date = formatDate(s.created || s.modified);
    const msgs = s.messageCount ? `${s.messageCount} messages` : "";
    const branch = s.gitBranch ? `branch: ${s.gitBranch}` : "";
    return `<div class="session-item" data-id="${esc(s.id)}" data-dir="${esc(dir)}" data-base="${esc(base)}">
      <div class="session-summary">${esc(title)}</div>
      <div class="session-prompt">${esc(s.firstPrompt || "")}</div>
      <div class="session-meta">
        <span>${date}</span>
        ${msgs ? `<span>${msgs}</span>` : ""}
        ${branch ? `<span>${esc(branch)}</span>` : ""}
      </div>
    </div>`;
  }).join("");

  mc.querySelectorAll(".session-item").forEach(item => {
    item.addEventListener("click", () => {
      location.hash = `#session/${item.dataset.base}/${item.dataset.dir}/${item.dataset.id}`;
    });
  });
}

async function showConversation(dir, sessionId, base) {
  currentView = "conversation";
  const mc = document.getElementById("main-content");
  mc.innerHTML = '<div class="loading">Loading conversation</div>';
  const shortPath = dirToShortPath(dir);
  updateBreadcrumb([
    {label: "Projects", hash: "#"},
    {label: shortPath, hash: `#project/${base}/${dir}`},
    {label: sessionId.slice(0, 8) + "..."}
  ]);
  highlightProject(dir, base);

  const turns = await api(`/api/session/${encodeURIComponent(dir)}/${encodeURIComponent(sessionId)}?base=${base}`);
  currentTurns = turns;
  currentSessionMeta = {dir, sessionId, base};
  document.getElementById("export-btn").style.display = "inline-block";

  if (!turns.length) {
    mc.innerHTML = '<div class="empty-state"><h2>Empty session</h2><p>No conversation turns found.</p></div>';
    return;
  }

  mc.innerHTML = turns.map((turn, idx) => renderTurn(turn, idx)).join("");

  // Attach toggle handlers
  mc.querySelectorAll(".tool-card-header").forEach(header => {
    header.addEventListener("click", () => {
      const body = header.nextElementSibling;
      const chevron = header.querySelector(".tool-chevron");
      body.classList.toggle("open");
      chevron.classList.toggle("open");
    });
  });

  mc.querySelectorAll(".thinking-block").forEach(block => {
    block.classList.add("collapsed");
    block.addEventListener("click", () => {
      block.classList.toggle("collapsed");
    });
  });
}

function renderTurn(turn, idx) {
  let html = '<div class="turn">';

  // User message
  if (turn.userMessage) {
    if (turn.userTimestamp) {
      html += `<div class="turn-timestamp">${formatDate(turn.userTimestamp)}</div>`;
    }
    html += `<div class="turn-user"><div class="bubble">${esc(turn.userMessage)}</div></div>`;
  }

  // Assistant blocks
  html += '<div class="turn-assistant">';
  const toolMap = {};
  (turn.toolInteractions || []).forEach(t => { toolMap[t.id] = t; });

  for (const block of (turn.assistantBlocks || [])) {
    if (block.type === "text") {
      html += `<div class="assistant-block text-block md">${renderMarkdown(block.text)}</div>`;
    } else if (block.type === "thinking") {
      html += `<div class="assistant-block"><div class="thinking-label">Thinking</div><div class="thinking-block">${esc(block.thinking)}</div></div>`;
    } else if (block.type === "tool_use") {
      const interaction = toolMap[block.toolId];
      html += renderToolCard(block, interaction);
    }
  }
  html += '</div></div>';
  return html;
}

function renderToolCard(block, interaction) {
  const name = block.name || "unknown";
  const input = block.input || {};
  // Pick the most useful param to show as summary
  const paramKey = input.file_path || input.command || input.pattern || input.query || input.url || input.content?.slice(0, 60) || "";
  const shortParam = typeof paramKey === "string" ? truncate(paramKey, 60) : "";

  let bodyHtml = '<div class="tool-section-label">Input</div><pre>' + esc(JSON.stringify(input, null, 2)) + '</pre>';

  if (interaction && interaction.result !== null) {
    const resultClass = interaction.isError ? " tool-error" : "";
    const resultText = typeof interaction.result === "string" ? interaction.result : JSON.stringify(interaction.result, null, 2);
    bodyHtml += `<div class="tool-section-label${resultClass}">Result${interaction.isError ? " (Error)" : ""}</div><div class="tool-result-content"><pre class="${resultClass}">${esc(resultText)}</pre></div>`;
  }

  return `<div class="tool-card">
    <div class="tool-card-header">
      <span class="tool-icon">&#9881;</span>
      <span class="tool-name">${esc(name)}</span>
      <span class="tool-param">${esc(shortParam)}</span>
      <span class="tool-chevron">&#9654;</span>
    </div>
    <div class="tool-card-body">${bodyHtml}</div>
  </div>`;
}

async function showSearch(query) {
  currentView = "search";
  const mc = document.getElementById("main-content");
  mc.innerHTML = '<div class="loading">Searching</div>';
  updateBreadcrumb([{label: "Projects", hash: "#"}, {label: `Search: "${query}"`}]);

  const results = await api(`/api/search?q=${encodeURIComponent(query)}&limit=50`);
  if (!results.length) {
    mc.innerHTML = `<div class="empty-state"><h2>No results</h2><p>No matches found for "${esc(query)}".</p></div>`;
    return;
  }

  const re = new RegExp("(" + escRegex(query) + ")", "gi");
  mc.innerHTML = `<p style="margin-bottom:12px;color:#8b949e">${results.length} result${results.length !== 1 ? "s" : ""} for "${esc(query)}"</p>` +
    results.map(r => {
      const snippet = esc(r.snippet).replace(re, '<mark>$1</mark>');
      return `<div class="search-result" data-dir="${esc(r.project)}" data-session="${esc(r.sessionId)}" data-base="${esc(r.base)}">
        <span class="sr-project">${esc(r.projectPath)}</span>
        <span class="sr-time">${formatDate(r.timestamp)}</span>
        <span class="sr-type ${r.msgType}">${r.msgType}</span>
        <div class="sr-snippet">${snippet}</div>
      </div>`;
    }).join("");

  mc.querySelectorAll(".search-result").forEach(item => {
    item.addEventListener("click", () => {
      location.hash = `#session/${item.dataset.base}/${item.dataset.dir}/${item.dataset.session}`;
    });
  });
}

// ---- Breadcrumb ----
function updateBreadcrumb(parts) {
  const bc = document.getElementById("breadcrumb");
  bc.innerHTML = parts.map((p, i) => {
    if (p.hash && i < parts.length - 1) {
      return `<span onclick="location.hash='${p.hash}'">${esc(p.label)}</span>`;
    }
    return esc(p.label);
  }).join(" / ");
}

// ---- Sidebar highlight ----
function highlightProject(dir, base) {
  document.querySelectorAll(".project-item").forEach(el => {
    el.classList.toggle("active", el.dataset.dir === dir && el.dataset.base === base);
  });
}

// ---- Utilities ----
function esc(s) {
  if (!s) return "";
  const d = document.createElement("div");
  d.textContent = String(s);
  return d.innerHTML;
}
function escRegex(s) { return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }
function truncate(s, n) { return s && s.length > n ? s.slice(0, n) + "..." : (s || ""); }
function formatDate(ts) {
  if (!ts) return "";
  try {
    const d = new Date(ts);
    if (isNaN(d)) return ts;
    return d.toLocaleString();
  } catch { return ts; }
}
function dirToShortPath(dir) {
  const p = dir.replace(/^-/, "/").replace(/-/g, "/");
  const parts = p.split("/").filter(Boolean);
  return parts.slice(-2).join("/");
}

// ---- Router ----
function route() {
  const hash = location.hash.slice(1) || "";
  const parts = hash.split("/");
  // Hide export button by default; showConversation will reveal it
  document.getElementById("export-btn").style.display = "none";
  currentTurns = null;
  currentSessionMeta = null;

  if (parts[0] === "project" && parts.length >= 3) {
    const base = parts[1];
    const dir = parts.slice(2).join("/");
    showSessions(dir, base);
  } else if (parts[0] === "session" && parts.length >= 4) {
    const base = parts[1];
    const dir = parts[2];
    const id = parts.slice(3).join("/");
    showConversation(dir, id, base);
  } else if (parts[0] === "search" && parts.length >= 2) {
    const q = decodeURIComponent(parts.slice(1).join("/"));
    document.getElementById("search-input").value = q;
    showSearch(q);
  } else {
    currentView = "home";
    document.getElementById("main-content").innerHTML = `
      <div class="empty-state">
        <h2>Welcome to Claude History Browser</h2>
        <p>Select a project from the sidebar to browse conversations.</p>
        <p style="margin-top:8px">Use <span class="kbd">Ctrl+K</span> to search across all history.</p>
      </div>`;
    updateBreadcrumb([{label: "Projects"}]);
    highlightProject("", "");
  }
}

// ---- Search ----
function doSearch() {
  const q = document.getElementById("search-input").value.trim();
  if (q) location.hash = `#search/${encodeURIComponent(q)}`;
}
document.getElementById("search-btn").addEventListener("click", doSearch);
document.getElementById("search-input").addEventListener("keydown", e => {
  if (e.key === "Enter") doSearch();
});

// ---- Export ----
function exportSession() {
  if (!currentTurns || !currentSessionMeta) return;
  const {dir, sessionId} = currentSessionMeta;
  const shortPath = dirToShortPath(dir);
  const lines = [];
  lines.push("Claude Code Conversation Export");
  lines.push("=".repeat(60));
  lines.push(`Session: ${sessionId}`);
  lines.push(`Project: ${shortPath}`);
  lines.push(`Exported: ${new Date().toLocaleString()}`);
  lines.push("=".repeat(60));
  lines.push("");

  for (const turn of currentTurns) {
    if (turn.userTimestamp) lines.push(`[${formatDate(turn.userTimestamp)}]`);
    if (turn.userMessage) {
      lines.push("USER:");
      lines.push(turn.userMessage);
      lines.push("");
    }
    for (const block of (turn.assistantBlocks || [])) {
      if (block.type === "text") {
        lines.push("ASSISTANT:");
        lines.push(block.text);
        lines.push("");
      } else if (block.type === "tool_use") {
        const param = block.input?.file_path || block.input?.command || block.input?.pattern || "";
        lines.push(`[Tool: ${block.name}${param ? " — " + param : ""}]`);
      }
    }
    lines.push("-".repeat(40));
    lines.push("");
  }

  const blob = new Blob([lines.join("\n")], {type: "text/plain"});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `claude-session-${sessionId.slice(0, 8)}.txt`;
  a.click();
  URL.revokeObjectURL(a.href);
}
document.getElementById("export-btn").addEventListener("click", exportSession);

// ---- Keyboard shortcuts ----
document.addEventListener("keydown", e => {
  if ((e.ctrlKey || e.metaKey) && e.key === "k") {
    e.preventDefault();
    document.getElementById("search-input").focus();
    document.getElementById("search-input").select();
  }
  if (e.key === "Escape") {
    if (currentView === "conversation") {
      history.back();
    } else if (currentView === "search") {
      location.hash = "#";
    }
  }
});

// ---- Init ----
window.addEventListener("hashchange", route);

(async function init() {
  allProjects = await api("/api/projects");
  renderProjectList(allProjects);
  route();
})();
</script>
</body>
</html>
"""

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

class ReusableHTTPServer(HTTPServer):
    allow_reuse_address = True


def main():
    server = ReusableHTTPServer(("127.0.0.1", PORT), APIHandler)
    print(f"Claude History Browser running at http://127.0.0.1:{PORT}")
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
