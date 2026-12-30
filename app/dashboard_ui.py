"""HTML, CSS, and JS for the read-only WhatsApp-style dashboard."""
from __future__ import annotations

import html

from app.store import ConversationSummary, StoredMessage, format_ist_date, format_ist_datetime, format_ist_time


CSS = """
* { box-sizing: border-box; }
html, body { height: 100%; margin: 0; }
body {
  background: #d1d7db; color: #111b21;
  font-family: "Segoe UI", "Helvetica Neue", Helvetica, Arial, sans-serif; font-size: 14.2px;
}
button, input { font: inherit; }
.plain { max-width: 26rem; margin: 12vh auto 0; background: #fff; padding: 2rem; border-radius: 10px;
  box-shadow: 0 1px 3px rgba(11,20,26,.2); }
.plain h1 { font-size: 1.4rem; font-weight: 500; margin: 0 0 .6rem; }
.plain label { display: block; margin: 1.2rem 0 .4rem; color: #54656f; font-size: .85rem; }
.plain input { width: 100%; padding: .7rem .8rem; border: 1px solid #d1d7db; border-radius: 8px; }
.plain button { margin-top: 1rem; width: 100%; padding: .75rem; border: 0; border-radius: 24px;
  background: #00a884; color: #fff; font-weight: 600; cursor: pointer; }
.error { color: #b3261e; }
.app { display: flex; height: 100vh; max-width: 1600px; margin: 0 auto; background: #fff;
  box-shadow: 0 6px 18px rgba(11,20,26,.2); }
.side { width: 32%; min-width: 300px; max-width: 440px; display: flex; flex-direction: column;
  border-right: 1px solid #e9edef; }
.side-head { display: flex; align-items: center; justify-content: space-between; height: 59px;
  padding: 0 16px; background: #f0f2f5; }
.side-head h1 { margin: 0; font-size: 19px; }
.ghost { background: transparent; border: 1px solid #d1d7db; color: #54656f; border-radius: 18px;
  padding: 5px 14px; cursor: pointer; }
.search { padding: 8px 12px; }
.search input { width: 100%; padding: 8px 12px; border: 0; border-radius: 8px; background: #f0f2f5; }
.chats { overflow-y: auto; flex: 1; }
.row { display: flex; gap: 13px; align-items: center; padding: 10px 15px; text-decoration: none;
  color: inherit; border-bottom: 1px solid #f0f2f5; }
.row:hover, .row.on { background: #f0f2f5; }
.avatar { width: 49px; height: 49px; border-radius: 50%; background: #dfe5e7; color: #54656f;
  display: flex; align-items: center; justify-content: center; font-weight: 600; flex: none; }
.row .meta { min-width: 0; flex: 1; }
.row .top { display: flex; justify-content: space-between; gap: 8px; }
.row .name { font-weight: 500; }
.row .time, .row .preview { color: #667781; font-size: 12px; }
.row .preview { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 3px; }
.thread { flex: 1; display: flex; flex-direction: column; background: #efeae2; min-width: 0; }
.thread-head { height: 59px; background: #f0f2f5; display: flex; align-items: center; padding: 0 16px;
  border-bottom: 1px solid #e9edef; }
.thread-head h2 { margin: 0; font-size: 16px; font-weight: 500; }
.msgs { flex: 1; overflow-y: auto; padding: 18px 8%; }
.day { text-align: center; margin: 12px 0; }
.day span { background: #fff; color: #54656f; font-size: 12.5px; padding: 5px 12px; border-radius: 8px; }
.bubble { max-width: 75%; margin: 4px 0; padding: 6px 8px 4px; border-radius: 8px; position: relative;
  box-shadow: 0 1px 0.5px rgba(11,20,26,.13); }
.bubble.in { background: #fff; margin-right: auto; }
.bubble.out { background: #d9fdd3; margin-left: auto; }
.bubble .text { white-space: pre-wrap; word-break: break-word; }
.bubble img { max-width: 100%; border-radius: 6px; display: block; margin-bottom: 4px; }
.bubble audio { width: 240px; max-width: 100%; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.chip { background: #fff; border: 1px solid #d1d7db; border-radius: 16px; padding: 3px 10px; font-size: 12px; }
.carousel { display: flex; gap: 8px; overflow-x: auto; margin-top: 6px; padding-bottom: 6px;
  scroll-snap-type: x proximity; }
.carousel-card { flex: 0 0 170px; background: #fff; border-radius: 8px; overflow: hidden;
  scroll-snap-align: start; display: flex; flex-direction: column; }
.bubble .carousel-card img { width: 100%; height: 200px; object-fit: cover; border-radius: 0; margin: 0; }
.carousel-card .text { padding: 6px 8px; font-size: 13px; flex: 1; }
.carousel-card .chips { padding: 0 8px 8px; margin-top: 0; }
.stamp { display: block; text-align: right; color: #667781; font-size: 11px; margin-top: 2px; }
.empty { color: #667781; text-align: center; margin-top: 20vh; }
@media (max-width: 800px) {
  .app { flex-direction: column; }
  .side { width: 100%; max-width: none; height: 40vh; }
}
"""

JS = """
const state = { phone: null, q: "" };
async function loadChats() {
  const res = await fetch("/dashboard/api/chats?q=" + encodeURIComponent(state.q));
  if (res.status === 401) { location.href = "/dashboard/login"; return; }
  const data = await res.json();
  const box = document.getElementById("chats");
  box.innerHTML = "";
  if (!data.chats.length) {
    box.innerHTML = '<p class="empty">No conversations yet.</p>';
    return;
  }
  for (const chat of data.chats) {
    const a = document.createElement("a");
    a.href = "#";
    a.className = "row" + (chat.phone === state.phone ? " on" : "");
    a.innerHTML = '<div class="avatar">' + chat.phone.slice(-2) + '</div>' +
      '<div class="meta"><div class="top"><span class="name">' + chat.phone +
      '</span><span class="time">' + (chat.time || "") + '</span></div>' +
      '<div class="preview">' + escapeHtml(chat.preview || "") + "</div></div>";
    a.onclick = (ev) => { ev.preventDefault(); openChat(chat.phone); };
    box.appendChild(a);
  }
}
async function openChat(phone) {
  const same = state.phone === phone;
  state.phone = phone;
  document.getElementById("threadTitle").textContent = phone;
  const res = await fetch("/dashboard/api/chats/" + encodeURIComponent(phone));
  if (res.status === 401) { location.href = "/dashboard/login"; return; }
  const box = document.getElementById("msgs");
  if (!res.ok) {
    box.innerHTML = '<p class="empty">Could not load this chat.</p>';
    return;
  }
  const data = await res.json();
  const offsets = same ? Array.from(box.querySelectorAll(".carousel"), (row) => row.scrollLeft) : [];
  box.innerHTML = data.html || '<p class="empty">No messages in this chat.</p>';
  box.querySelectorAll(".carousel").forEach((row, i) => { if (offsets[i]) row.scrollLeft = offsets[i]; });
  box.scrollTop = box.scrollHeight;
  loadChats();
}
function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[ch]));
}
document.getElementById("search").addEventListener("input", (ev) => {
  state.q = ev.target.value;
  loadChats();
});
loadChats();
setInterval(() => { loadChats(); if (state.phone) openChat(state.phone); }, 8000);
"""


def page(title: str, body: str, *, script: str = "") -> str:
    script_tag = f"<script>{script}</script>" if script else ""
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(title)}</title><style>{CSS}</style></head>"
        f"<body>{body}{script_tag}</body></html>"
    )


def login_page(error: str = "") -> str:
    err = f'<p class="error">{html.escape(error)}</p>' if error else ""
    body = (
        '<form class="plain" method="post" action="/dashboard/login">'
        "<h1>AB Lehenga House dashboard</h1>"
        "<p>Sign in to view stored WhatsApp conversations.</p>"
        f"{err}"
        '<label for="password">Password</label>'
        '<input id="password" name="password" type="password" autofocus>'
        "<button type='submit'>Sign in</button></form>"
    )
    return page("Dashboard login", body)


def unavailable_page() -> str:
    return page(
        "Dashboard unavailable",
        '<div class="plain"><h1>Dashboard unavailable</h1>'
        "<p>The dashboard password is not configured.</p></div>",
    )


def app_page() -> str:
    body = """
    <div class="app">
      <aside class="side">
        <div class="side-head">
          <h1>Chats</h1>
          <form method="post" action="/dashboard/logout"><button class="ghost" type="submit">Log out</button></form>
        </div>
        <div class="search"><input id="search" placeholder="Search phone"></div>
        <div class="chats" id="chats"></div>
      </aside>
      <section class="thread">
        <div class="thread-head"><h2 id="threadTitle">Select a chat</h2></div>
        <div class="msgs" id="msgs"><p class="empty">Choose a conversation to read every stored message, photo, and voice note.</p></div>
      </section>
    </div>
    """
    return page("Dashboard", body, script=JS)


def chats_payload(rows: list[ConversationSummary]) -> dict:
    return {
        "chats": [
            {
                "phone": row.phone,
                "preview": row.last_preview,
                "time": format_ist_datetime(row.last_message_at),
                "count": row.message_count,
            }
            for row in rows
        ]
    }


def thread_html(messages: list[StoredMessage]) -> str:
    if not messages:
        return '<p class="empty">No messages in this chat.</p>'
    parts: list[str] = []
    last_day = ""
    for message in messages:
        day = format_ist_date(message.ts)
        if day != last_day:
            parts.append(f'<div class="day"><span>{html.escape(day)}</span></div>')
            last_day = day
        parts.append(_bubble(message))
    return "".join(parts)


def _carousel(cards: list) -> str:
    bits = ['<div class="carousel">']
    for card in cards:
        if not isinstance(card, dict):
            continue
        bits.append('<div class="carousel-card">')
        image_url = str(card.get("image_url") or "")
        if image_url:
            bits.append(f'<img src="{html.escape(image_url, quote=True)}" alt="" loading="lazy">')
        text = str(card.get("text") or "")
        if text:
            bits.append(f'<div class="text">{html.escape(text)}</div>')
        button = str(card.get("button") or "")
        if button:
            bits.append(f'<div class="chips"><span class="chip">{html.escape(button)}</span></div>')
        bits.append("</div>")
    bits.append("</div>")
    return "".join(bits)


def _bubble(message: StoredMessage) -> str:
    direction = "out" if message.direction == "out" else "in"
    bits: list[str] = [f'<div class="bubble {direction}">']
    media_src = ""
    if message.media_path:
        media_src = f"/dashboard/media/{html.escape(message.media_path)}"
    elif message.image_url:
        media_src = html.escape(message.image_url, quote=True)

    if message.kind in {"image", "interactive"} and media_src:
        bits.append(f'<img src="{media_src}" alt="">')
    if message.kind == "audio" and message.media_path:
        bits.append(f'<audio controls preload="none" src="{media_src}"></audio>')

    text = message.text or ""
    if message.kind == "audio":
        transcript = str((message.extra or {}).get("transcript") or "")
        if transcript:
            text = transcript
        elif text == "[voice note]":
            text = "Voice note"
    if text:
        bits.append(f'<div class="text">{html.escape(text)}</div>')

    carousel = (message.extra or {}).get("carousel")
    if isinstance(carousel, list) and carousel:
        bits.append(_carousel(carousel))

    buttons = (message.extra or {}).get("buttons") or []
    if message.kind == "button":
        buttons = [message.text or "Button"]
    if buttons:
        chips = "".join(f'<span class="chip">{html.escape(str(label))}</span>' for label in buttons)
        bits.append(f'<div class="chips">{chips}</div>')

    bits.append(f'<span class="stamp">{html.escape(format_ist_time(message.ts))}</span>')
    bits.append("</div>")
    return "".join(bits)
