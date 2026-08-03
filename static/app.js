// ---- State ----
let allProjects = [];
let currentView = "home"; // home | sessions | conversation | search
let currentTurns = null;   // turns data for current conversation (for export)
let currentSessionMeta = null; // {dir, sessionId, base} for export filename
let lastSearchQuery = "";  // most recent search, for the "back to search results" link
let fromSearch = "";       // set when a conversation was opened from search results
const sessionCache = {};   // "base/dir" -> session list, shared by the list view and prev/next nav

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

  // Tables (before lists, so |---|---| separators aren't read as list items)
  html = renderTables(html);

  // Unordered lists
  html = html.replace(/^([ \t]*)[-*] (.+)$/gm, function(_, indent, item) {
    return '<li style="margin-left:' + (indent.length * 10) + 'px">' + item + '</li>';
  });
  // Wrap consecutive <li> in <ul>
  html = html.replace(/((?:<li[^>]*>.*<\/li>\n?)+)/g, '<ul>$1</ul>');

  // Paragraphs: wrap remaining text blocks (any line we already turned into markup
  // starts with a tag, so skip those)
  html = html.replace(/^(?![ \t]*<)(.+)$/gm, '<p>$1</p>');

  // Clean up extra newlines
  html = html.replace(/\n{2,}/g, '\n');

  return html;
}

// Convert GitHub-style pipe tables to <table>. Tolerates a blank line between
// rows, which is how tables often survive a copy/paste round-trip.
function renderTables(src) {
  const lines = src.split("\n");
  const isRow = l => l != null && /^\s*\|.*\|\s*$/.test(l);
  const isDivider = l => l != null && /^\s*\|[\s:|-]*-[\s:|-]*\|\s*$/.test(l);
  const cells = l => l.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(c => c.trim());
  // Index of the next row, allowing at most one blank line in between
  const nextRow = i => (lines[i] !== undefined && !lines[i].trim()) ? i + 1 : i;

  const out = [];
  let i = 0;
  while (i < lines.length) {
    const divIdx = nextRow(i + 1);
    if (isRow(lines[i]) && isDivider(lines[divIdx])) {
      const aligns = cells(lines[divIdx]).map(c =>
        c.startsWith(":") && c.endsWith(":") ? "center" : c.endsWith(":") ? "right" : "");
      const style = k => aligns[k] ? ` style="text-align:${aligns[k]}"` : "";
      const head = cells(lines[i]);

      let table = "<table><thead><tr>" +
        head.map((c, k) => `<th${style(k)}>${c}</th>`).join("") + "</tr></thead><tbody>";
      let j = nextRow(divIdx + 1);
      while (isRow(lines[j]) && !isDivider(lines[j])) {
        const row = cells(lines[j]);
        table += "<tr>" + head.map((_, k) => `<td${style(k)}>${row[k] || ""}</td>`).join("") + "</tr>";
        j = nextRow(j + 1);
      }
      table += "</tbody></table>";

      // Emitted as a single line so the paragraph pass leaves it alone.
      out.push(table);
      i = j;
      continue;
    }
    out.push(lines[i]);
    i++;
  }
  return out.join("\n");
}

// ---- Rendering ----

function renderProjectList(projects) {
  const el = document.getElementById("project-list");
  if (!projects.length) {
    el.innerHTML = '<div class="empty-state"><p>No projects found</p></div>';
    return;
  }
  el.innerHTML = projects.map(p => {
    return `<div class="project-item" data-dir="${esc(p.dir)}" data-base="${esc(p.base)}">
      <div class="project-row">
        <span class="project-title">${esc(p.title)}</span>
        <span class="base-badge ${esc(p.base)}">${p.base.toUpperCase()}</span>
        <span class="project-active" title="${esc(formatDate(p.modified))}">${esc(relativeTime(p.modified))}</span>
      </div>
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

// Session lists are fetched by the list view and again by the conversation view's
// prev/next arrows, so keep one copy per project.
async function getSessions(dir, base) {
  const key = `${base}/${dir}`;
  if (!sessionCache[key]) {
    sessionCache[key] = await api(`/api/projects/${encodeURIComponent(dir)}/sessions?base=${base}`);
  }
  return sessionCache[key];
}

async function showSessions(dir, base) {
  currentView = "sessions";
  fromSearch = "";
  const mc = document.getElementById("main-content");
  mc.innerHTML = '<div class="loading">Loading sessions</div>';
  updateBreadcrumb([{label: "Projects", hash: "#"}, {label: projectTitle(dir, base)}]);
  highlightProject(dir, base);

  const sessions = await getSessions(dir, base);
  if (!sessions.length) {
    mc.innerHTML = '<div class="empty-state"><h2>No sessions</h2><p>This project has no conversation history.</p></div>';
    return;
  }

  mc.innerHTML = sessions.map(s => {
    const title = truncate(sessionLabel(s), 80);
    const lastActive = s.modified || s.created;
    const date = formatDate(lastActive);
    const rel = relativeTime(lastActive);
    const msgs = s.messageCount ? `${s.messageCount} messages` : "";
    const branch = s.gitBranch ? `branch: ${s.gitBranch}` : "";
    return `<div class="session-item" data-id="${esc(s.id)}" data-dir="${esc(dir)}" data-base="${esc(base)}">
      <div class="session-summary">${esc(title)}</div>
      <div class="session-prompt">${esc(s.firstPrompt || "")}</div>
      <div class="session-meta">
        <span class="session-last-active" title="${esc(date)}">Last active: ${esc(rel)}</span>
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
  updateBreadcrumb([
    {label: "Projects", hash: "#"},
    {label: projectTitle(dir, base), hash: `#project/${base}/${dir}`},
    {label: sessionId.slice(0, 8) + "…", title: sessionId}
  ], resumeButton(sessionId) + '<span id="context-meter"></span>');
  document.getElementById("resume-btn").addEventListener("click", () => copyResumeCommand(sessionId));
  highlightProject(dir, base);

  const session = await api(`/api/session/${encodeURIComponent(dir)}/${encodeURIComponent(sessionId)}?base=${base}`);
  const turns = session.turns || [];
  currentTurns = turns;
  currentSessionMeta = {dir, sessionId, base};
  document.getElementById("export-btn").style.display = "inline-block";
  renderContextMeter(session.context);
  renderSessionNav(dir, sessionId, base);

  // When we arrived from a search, offer a way straight back to those results.
  const backLink = fromSearch
    ? `<a class="back-link" href="#search/${encodeURIComponent(fromSearch)}">&larr; Back to search results for &ldquo;${esc(fromSearch)}&rdquo;</a>`
    : "";

  if (!turns.length) {
    mc.innerHTML = backLink + '<div class="empty-state"><h2>Empty session</h2><p>No conversation turns found.</p></div>';
    return;
  }

  mc.innerHTML = backLink + turns.map((turn, idx) => renderTurn(turn, idx)).join("");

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

// ---- Session prev/next navigation ----
// The session list is newest-first, so the entry above the current one (index - 1)
// is the newer neighbour and the one below (index + 1) is the older.
async function renderSessionNav(dir, sessionId, base) {
  const nav = document.getElementById("session-nav");
  const sessions = await getSessions(dir, base);
  // Bail if the user navigated elsewhere while the list was loading.
  if (!currentSessionMeta || currentSessionMeta.sessionId !== sessionId) return;

  const idx = sessions.findIndex(s => s.id === sessionId);
  if (idx === -1 || sessions.length < 2) {
    nav.style.display = "none";
    document.getElementById("session-position").textContent = "";
    return;
  }
  nav.style.display = "flex";
  document.getElementById("session-position").textContent = `${idx + 1} / ${sessions.length}`;

  const wire = (id, target, direction) => {
    const btn = document.getElementById(id);
    btn.disabled = !target;
    btn.title = target
      // Untitled sessions fall back to the raw first prompt, which can be long and
      // multi-line — flatten it so the tooltip stays one readable line.
      ? `${direction} session: ${truncate(sessionLabel(target).replace(/\s+/g, " ").trim(), 70)}`
      : `No ${direction.toLowerCase()} session in this project`;
    btn.onclick = target
      ? () => { location.hash = `#session/${base}/${dir}/${target.id}`; }
      : null;
  };
  wire("prev-session", sessions[idx - 1], "Newer");
  wire("next-session", sessions[idx + 1], "Older");
}

// Claude names its own sessions now — prefer that over the opening prompt.
// Returned untruncated; callers clip it to fit wherever they're showing it.
function sessionLabel(s) {
  return s.aiTitle || s.summary || s.firstPrompt || s.id;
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
  lastSearchQuery = query;
  fromSearch = "";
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
        <span class="sr-project" title="${esc(r.projectPath)}">${esc(r.projectTitle || r.projectPath)}</span>
        <span class="sr-time">${formatDate(r.timestamp)}</span>
        <span class="sr-type ${r.msgType}">${r.msgType}</span>
        <div class="sr-snippet">${snippet}</div>
      </div>`;
    }).join("");

  mc.querySelectorAll(".search-result").forEach(item => {
    item.addEventListener("click", () => {
      fromSearch = lastSearchQuery;
      location.hash = `#session/${item.dataset.base}/${item.dataset.dir}/${item.dataset.session}`;
    });
  });
}

// ---- Breadcrumb ----
// `extraHtml` is appended after the trail — used by the conversation view for the
// resume-command button and the context meter.
function updateBreadcrumb(parts, extraHtml) {
  const bc = document.getElementById("breadcrumb");
  bc.innerHTML = parts.map((p, i) => {
    const title = p.title ? ` title="${esc(p.title)}"` : "";
    if (p.hash && i < parts.length - 1) {
      return `<span class="crumb-link"${title} onclick="location.hash='${p.hash}'">${esc(p.label)}</span>`;
    }
    return `<span class="crumb"${title}>${esc(p.label)}</span>`;
  }).join(" / ") + (extraHtml || "");
}

// ---- Resume command ----
function resumeCommand(sessionId) { return `claude --resume ${sessionId}`; }

function resumeButton(sessionId) {
  return `<button id="resume-btn" class="crumb-btn" title="Copy &ldquo;${esc(resumeCommand(sessionId))}&rdquo; to the clipboard">` +
    `<span class="crumb-btn-icon">&#10697;</span><span class="crumb-btn-label">resume</span></button>`;
}

async function copyResumeCommand(sessionId) {
  const ok = await copyText(resumeCommand(sessionId));
  const btn = document.getElementById("resume-btn");
  if (!btn) return;
  btn.querySelector(".crumb-btn-label").textContent = ok ? "copied" : "copy failed";
  btn.classList.add(ok ? "copied" : "failed");
  clearTimeout(btn._resetTimer);
  btn._resetTimer = setTimeout(() => {
    btn.querySelector(".crumb-btn-label").textContent = "resume";
    btn.classList.remove("copied", "failed");
  }, 1600);
}

async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch { /* fall through to the legacy path */ }
  }
  // execCommand fallback, for when the app is reached over a non-secure origin
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.cssText = "position:fixed;top:0;left:0;opacity:0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch { return false; }
}

// ---- Context meter ----
// Pie icon: shaded slice = context consumed by the end of the session, empty
// remainder = what was still available.
function renderContextMeter(ctx) {
  const el = document.getElementById("context-meter");
  if (!el || !ctx || !ctx.window) return;
  const frac = Math.min(ctx.used / ctx.window, 1);
  const pct = Math.round(frac * 100);
  const level = pct >= 85 ? "high" : pct >= 60 ? "mid" : "low";
  // Only worth mentioning when the session shed real context (i.e. was compacted),
  // not for the few-token wobble between consecutive requests.
  const peak = ctx.peak > ctx.used * 1.05
    ? `\nPeak during session: ${ctx.peak.toLocaleString()} (${Math.round(ctx.peak / ctx.window * 100)}%)` : "";
  el.className = "context-meter " + level;
  el.title = `Context at end of session: ${ctx.used.toLocaleString()} of ` +
    `${ctx.window.toLocaleString()} tokens (${pct}%)${peak}` +
    (ctx.model ? `\nModel: ${ctx.model}` : "");
  el.innerHTML = piePath(frac) + `<span class="context-pct">${pct}%</span>`;
}

function piePath(frac) {
  const size = 15, c = size / 2, r = c - 0.75;
  let wedge = "";
  if (frac >= 0.999) {
    wedge = `<circle cx="${c}" cy="${c}" r="${r}" fill="currentColor"/>`;
  } else if (frac > 0) {
    // Sweep clockwise from 12 o'clock.
    const angle = frac * 2 * Math.PI - Math.PI / 2;
    const x = (c + r * Math.cos(angle)).toFixed(2);
    const y = (c + r * Math.sin(angle)).toFixed(2);
    wedge = `<path d="M ${c} ${c} L ${c} ${c - r} A ${r} ${r} 0 ${frac > 0.5 ? 1 : 0} 1 ${x} ${y} Z" fill="currentColor"/>`;
  }
  return `<svg class="context-pie" width="${size}" height="${size}" viewBox="0 0 ${size} ${size}" aria-hidden="true">` +
    `<circle cx="${c}" cy="${c}" r="${r}" fill="none" stroke="currentColor" stroke-width="1.25" opacity="0.5"/>${wedge}</svg>`;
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
// "an hour ago" / "yesterday 6:53pm" / "3 days ago" / "last week", and a plain
// calendar date once something is more than 10 days old.
function relativeTime(ts) {
  if (!ts) return "unknown";
  const d = new Date(ts);
  if (isNaN(d)) return ts;
  const now = new Date();

  const secs = Math.round((now.getTime() - d.getTime()) / 1000);
  if (secs < 60) return "just now";
  const mins = Math.floor(secs / 60);
  if (mins < 60) return mins === 1 ? "a minute ago" : `${mins} minutes ago`;

  // Past the hour mark, count calendar days rather than 24-hour blocks so
  // "yesterday" means yesterday.
  const days = Math.round((startOfDay(now) - startOfDay(d)) / 86400000);
  if (days <= 0) {
    const hours = Math.floor(mins / 60);
    return hours === 1 ? "an hour ago" : `${hours} hours ago`;
  }
  if (days === 1) return `yesterday ${clockTime(d)}`;
  if (days <= 6) return `${days} days ago`;
  if (days <= 10) return "last week";
  return calendarDate(d, now);
}
function startOfDay(d) { return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime(); }
function clockTime(d) {
  const h = d.getHours();
  const h12 = h % 12 === 0 ? 12 : h % 12;
  return `${h12}:${String(d.getMinutes()).padStart(2, "0")}${h < 12 ? "am" : "pm"}`;
}
function calendarDate(d, now) {
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const day = d.getDate();
  const tens = day % 100;
  const suffix = (tens >= 11 && tens <= 13) ? "th" : ({1: "st", 2: "nd", 3: "rd"}[day % 10] || "th");
  const year = d.getFullYear() !== now.getFullYear() ? `, ${d.getFullYear()}` : "";
  return `${months[d.getMonth()]} ${day}${suffix}${year}`;
}
// Display name for a project, from the server-resolved title where we have it.
function projectTitle(dir, base) {
  const p = allProjects.find(x => x.dir === dir && x.base === base);
  if (p) return p.title;
  const parts = dir.replace(/^-/, "").split("-").filter(Boolean);
  return parts.slice(-2).join(" ");
}

// ---- Router ----
function route() {
  const hash = location.hash.slice(1) || "";
  const parts = hash.split("/");
  // Hide the conversation-only header controls; showConversation reveals them
  document.getElementById("export-btn").style.display = "none";
  document.getElementById("session-nav").style.display = "none";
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
    fromSearch = "";
    document.getElementById("main-content").innerHTML = `
      <div class="empty-state">
        <h2>Claude Code Archival Library</h2>
        <p>Welcome to your visual, searchable history with Claude Code. Select a project from the sidebar to browse conversations.</p>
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
  const {dir, sessionId, base} = currentSessionMeta;
  const lines = [];
  lines.push("Claude Code Conversation Export");
  lines.push("=".repeat(60));
  lines.push(`Session: ${sessionId}`);
  lines.push(`Project: ${projectTitle(dir, base)}`);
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
