# Claude Code Archival Library

Search and browse your [Claude Code](https://claude.ai/code) conversation history — the JSONL session files stored in `~/.claude/projects/`.

![Python 3.8+](https://img.shields.io/badge/python-3.8+-blue) ![No dependencies](https://img.shields.io/badge/dependencies-none-green)

## Why?

Claude Code stores every conversation as JSONL files on your local machine, but provides only limited ways to search or browse past sessions. This tool lets you:

- **Browse** projects and sessions in a web UI with rendered markdown, collapsible tool calls, and thinking blocks
- **Search** across all your conversation history with full-text matching
- **Export** sessions to readable text files via browser download

> **Important:** Claude Code deletes local session files after 30 days by default. To preserve your history, add `"cleanupPeriodDays": 99999` to `~/.claude/settings.json`.

## Quick Start

```bash
git clone https://github.com/portfola/claude-code-archive.git
cd claude-code-archive
cp .env.example .env   # edit with your paths if needed
./claude-history-web.py
```

No `pip install` required — uses only the Python standard library.

## Features

Opens a browser at `http://127.0.0.1:8420` with:

- **Sidebar** listing all projects with session counts
- **Session list** showing summaries, first prompts, dates, and git branches
- **Conversation view** with user/assistant chat bubbles, markdown rendering, collapsible tool call cards (with input/output), and collapsed thinking blocks
- **Full-text search** across all sessions with highlighted match snippets
- **Export** — download any conversation as a text file
- **Keyboard shortcuts** — `Ctrl+K` to search, `Esc` to go back

## Configuration

Copy `.env.example` to `.env` and edit as needed:

```bash
# Additional Claude projects directory (e.g. Windows path when running in WSL)
CLAUDE_WIN_PROJECTS_DIR=/mnt/c/Users/yourname/.claude/projects

# Web UI port (defaults to 8420)
WEB_PORT=8420
```

### WSL + Windows

If you use Claude Code on both WSL and Windows, set `CLAUDE_WIN_PROJECTS_DIR` to scan both locations. Projects from each source are labeled with `WSL` or `WIN` badges in the web UI.

## How It Works

Claude Code stores conversations in `~/.claude/projects/<project-dir>/*.jsonl`, where project directory names are filesystem paths with `/` replaced by `-` (e.g. `-home-user-dev-myapp`).

Each JSONL file is a session containing message objects with types like `user`, `assistant`, and `queue-operation`. Assistant messages contain content blocks (`text`, `thinking`, `tool_use`) and user messages may contain `tool_result` blocks that pair with tool calls by ID.

When available, `sessions-index.json` provides metadata like summaries, message counts, and git branches without needing to parse the full JSONL.

## License

MIT
