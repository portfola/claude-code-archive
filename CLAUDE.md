# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Lightweight Python web app for browsing and searching Claude Code conversation history stored in `~/.claude/projects/` as JSONL files. The Python backend (`claude-history-web.py`) is stdlib-only; the frontend lives as plain assets in `static/`.

Scans `~/.claude/projects/` and optionally a second directory (e.g. Windows-side path in WSL), configured via `.env`.

## Running

```bash
# Auto-opens http://127.0.0.1:8420
./claude-history-web.py
```

No external dependencies — uses only Python stdlib. `static/` must sit next to the script (resolved relative to `__file__`).

## Layout

- `claude-history-web.py` — backend: data layer, JSON API, static-file server
- `static/index.html` — page shell (links `/app.css` and `/app.js`)
- `static/app.css` — all styling (dark theme)
- `static/app.js` — SPA: rendering, hash-based routing, search, export

## Architecture

- `ClaudeHistoryWeb` data class — scans project directories, lists projects/sessions, parses turns, searches
- `APIHandler(BaseHTTPRequestHandler)` — JSON API; serves `static/` files for non-`/api/` paths (`/` → `index.html`) via `_serve_static`, which rejects path traversal outside `STATIC_DIR`
- SPA frontend with dark theme, sidebar, hash-based routing
- Uses `sessions-index.json` when available for session metadata, falls back to JSONL scanning
- Project paths are *not* derived by un-mangling the dir name (lossy — a dash in a folder name is indistinguishable from a separator). `_dir_to_path` reads the path the session recorded (`originalPath`/`projectPath` in the index, else `cwd` off a message), falling back to a filesystem-probing guess. Results are cached in `_path_cache`
- `_path_to_title` turns that path into the sidebar name, prefixing the parent for generic segments (`staging`, `frontend`, …)
- Session titles come from the `{"type": "ai-title"}` lines Claude writes into the JSONL (last one wins); `summary`/first prompt are fallbacks
- Thinking blocks with empty text (encrypted/interleaved thinking, ~3/4 of them) are dropped server-side so the UI never offers an empty expander
- Turn reconstruction: groups messages into user turns + assistant responses, pairs tool_use/tool_result by ID
- Context usage (`_context_usage`) comes from the `usage` totals on the *last main-chain* assistant message — that request's token counts are the session's final context size, so a compaction shows up as a drop. Sidechain (sub-agent) messages have their own window and are excluded. Sessions with no assistant turns report `null`
- API endpoints: `/api/projects`, `/api/projects/<dir>/sessions`, `/api/session/<dir>/<id>` (returns `{turns, context}`), `/api/search`, `/api/oldest`
- Session export: client-side text file generation via browser download (Export button in conversation view)
- Session data lives in `~/.claude/projects/<project-dir>/*.jsonl` where project dir names are filesystem paths with `/` replaced by `-`
- Messages are JSONL with `type` field (`user`, `assistant`, `queue-operation`, etc.), `timestamp`, and nested `content` structures

## Key Behaviors

- Shows all projects from all configured base directories
- Results sorted newest-first, default search limit of 50
- Tool use shown as collapsible cards with input/output
- Thinking blocks collapsed by default
- Conversation view header carries `‹ n / total ›` arrows that step through the project's other sessions. The list is newest-first, so `‹` is the newer neighbour and `›` the older; end-of-list arrows are disabled, and the whole control hides for single-session projects. Session lists are memoised in `sessionCache` so the list view and the arrows share one fetch
- Conversation breadcrumb shows the truncated session id (hover for the full one), a **resume** button that copies `claude --resume <id>` to the clipboard, and a pie icon whose shaded slice is the context consumed by the end of the session (blue &lt;60%, amber &lt;85%, red above; hover for exact tokens, peak, and model)
