"""Server-rendered review dashboard. All graphics and styles are local."""
from html import escape

from .face_gallery import AUTO_LEARN_CAP, AUTO_LEARN_MAX_REDUNDANCY
from .scorecard import FIELDS

ICONS = {
    "door": "M4 21V5l12-3v19M4 21h16V6h-4M12 12v2",
    "shield": "M12 2 3 6v5q0 7 9 11 9-4 9-11V6z M8 12l3 3 5-6",
    "review": "M8 3h8v4H8z M8 5H5v16h14V5h-3 M8 14l3 3 5-6",
    "gallery": "M3 9V4h5m8 0h5v5m0 6v5h-5m-8 0H3v-5 M8 17q4-5 8 0 M15 10a3 3 0 1 1-6 0 3 3 0 1 1 6 0",
    "pulse": "M2 12h5l3-9 4 18 3-9h5",
    "clock": "M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0 M12 6v6l4 2",
    "refresh": "M20 10a8 8 0 1 0-1 7 M20 4v6h-6",
    "check": "M4 12l5 5L20 6",
    "lan": "M2 8q10-9 20 0 M5 12q7-6 14 0 M8 16q4-4 8 0 M12 20h.01",
    "camera": "M3 7h4l2-3h6l2 3h4v13H3z M16 13a4 4 0 1 1-8 0 4 4 0 1 1 8 0",
    "primary": "M3 4h18v6H3z M3 14h18v6H3z M7 7h1m-1 10h1",
    "ble": "M5 6l14 11-7 5V2l7 5L5 18",
    "indoor": "M2 11 12 3l10 8M5 9v12h14V9 M10 21v-7h4v7",
    "key": "M14 14a6 6 0 1 0-4-4L2 18v4h5v-3h3v-2z M17 7h.01",
    "lock": "M5 10h14v11H5z M8 10V7a4 4 0 1 1 8 0v3 M12 14v3",
    "up": "M4 18 18 4M7 4h11v11",
    "flat": "M3 12h18",
    "down": "M4 6l14 14M7 20h11V9",
    "db": "M3 6a9 3 0 1 0 18 0 9 3 0 1 0-18 0 M3 6v12a9 3 0 0 0 18 0V6 M3 12a9 3 0 0 0 18 0",
}
SIGNALS = {"camera": "Camera", "lan": "LAN", "primary": "Primary Provider",
           "ble": "BLE", "indoor": "Indoor", "face": "Face"}


def _icon(name):
    path = ICONS["gallery" if name == "face" else name]
    return f'<svg class="icon" aria-hidden="true" viewBox="0 0 24 24"><path d="{path}"/></svg>'


def _posture(p):
    dry = p["actuator"] == "dry_run"
    mode = "Dry-Run Only" if dry else "Actuator: " + p["actuator"]
    visual = "Visual Unlock On" if p["visual_unlock"] else "Visual Unlock Off"
    items = [
        ("lock", mode, dry), ("gallery", visual, not p["visual_unlock"]),
        ("review", f'Allowlist: {p["allowlist"]}', True),
        ("db", p["permissions"], p["permissions"].startswith("0600")),
        ("key", "HMAC-SHA256 Ready" if p["hmac_ready"] else "Not Initialized", p["hmac_ready"]),
    ]
    badges = "".join(f'<span class="{"ok" if good else "warn"}">{_icon(icon)}{escape(label)}</span>'
                      for icon, label, good in items)
    return f"""<section class="posture"><div class="line"><h2>Security Posture</h2>
        <strong class="pill green">{_icon("shield")}Zero Lock Endpoints</strong></div>
        <div class="checks">{badges}</div></section>"""


def _suggestion(row, csrf, roles):
    hint = (f'<span class="pill amber">{_icon("clock")}{escape(row["schedule"])}</span>'
            if row["schedule"] else "")
    options = "".join(f"<option>{escape(role)}</option>" for role in roles)
    return f"""<article class="card">
      <div class="line">
        <div class="identity"><span class="avatar">{_icon("gallery")}</span>
          <div><h3>{escape(row["cluster"])}</h3>{escape(row["person"])}</div></div>{hint}
      </div>
      <div class="device">{_icon("lan")}{escape(row["label"] or "Unknown device")}
        <code>{escape(row["device"])}</code></div>
      <form method="post" action="./api/enroll/approve">
        <input type="hidden" name="csrf_token" value="{escape(csrf)}">
        <input type="hidden" name="suggestion_id" value="{escape(str(row["id"]))}">
        <label>Display Name<input name="name" required maxlength="100" placeholder="Enter a new name"
          autocomplete="off"></label>
        <label>Role<select name="role">{options}</select></label>
        <button class="approve">{_icon("check")}Approve as New Person</button>
        <button formaction="./api/enroll/dismiss" formnovalidate>Dismiss</button>
      </form>
      <small>{_icon("shield")}Links new identity only · Grants zero lock access</small>
    </article>"""


def _person(person):
    anchors, learned = person["anchors"], person["learned"]
    slots = '<i></i>' * min(anchors, 12)
    return f"""<div class="person">
        <b>{escape(person["name"])}</b><span class="pill blue">{escape(person["role"])}</span>
        <div class="slots"><div class="anchors">{slots}</div><code>{anchors}</code></div>
        <div class="slots"><div class="meter"><div style="width:{min(100.0, 100*learned/AUTO_LEARN_CAP):.1f}%"></div></div>
          <code>{learned}<em> / {AUTO_LEARN_CAP}</em></code></div>
      </div>"""


def _gallery(state):
    people = "".join(map(_person, state["people"])) or '<p>No enrolled people yet.</p>'
    waiting = "".join(f'<span class="pill">{escape(c)}</span>' for c in state["clusters"])
    return f"""<section class="panel gallery">
      <h2>{_icon("gallery")}Face Gallery Inspector</h2>
      <div class="legend"><span>Protected Anchor Slots</span><span>Diversity-Gated Auto-Learned Slots</span></div>
      {people}
      <div class="rules"><span>{_icon("lock")}Anchors never evict</span>
        <code>max_sim &lt; {AUTO_LEARN_MAX_REDUNDANCY}</code><span>{AUTO_LEARN_CAP} FIFO</span></div>
      <div class="clusters">Unnamed clusters {waiting or "· None"}</div>
    </section>"""


def _evidence(name, signal):
    parts = []
    for field in FIELDS[name]:
        value = signal.get(field)
        if value is None:
            continue
        if isinstance(value, bool):
            parts.append(field.replace("_", " ") + ("" if value else " off"))
        elif field in ("kind", "method", "provider"):
            parts.append(str(value))
        else:
            label = {"confidence": "conf", "frames_matched": "frames"}.get(field, field)
            parts.append(f"{label} {round(value, 2) if isinstance(value, float) else value}")
    return escape(" · ".join(parts[:2]) or "—")


def _scorecard(state):
    trip = state["trip"]
    if not trip:
        return "<p>No trips recorded yet.</p>"
    signals = trip["signals"]
    stamps = [s["t"] for s in signals.values() if s["t"] is not None]
    first = min(stamps, default=0)
    span = max(max(stamps, default=0)-first, 1)
    rows = []
    for name in sorted(FIELDS, key=lambda k: (signals[k]["t"] is None, signals[k]["t"] if signals[k]["t"] is not None else 0.0)):
        signal = signals[name]
        stamp = signal["t"]
        delay, bar = "miss", ""
        if stamp is not None:
            delay = "0.0s FIRST" if stamp == first else f"+{stamp-first:.1f}s"
            length = 2 + 96*(stamp-first)/span
            bar = f'<rect width="{length:.2f}%" height="6" rx="3"/><circle cx="{length:.2f}%" cy="3" r="4"/>'
        trend = state["trends"][name]
        mark, color = {"improving": ("up", "green"), "worse": ("down", "rose")}.get(trend, ("flat", ""))
        rows.append(f"""<div class="signal">
          <b>{_icon(name)}{escape(SIGNALS[name])}</b>
          <svg class="bar" height="6" width="100%" aria-hidden="true">{bar}</svg>
          <code>{escape(delay)}</code><span class="trend {color}">{_icon(mark)}{escape(trend)}</span>
          <span>{_evidence(name, signal)}</span></div>""")
    improving = sum(value == "improving" for value in state["trends"].values())
    return f"""<div class="trip">Latest trip <b>{escape(trip["person"])}</b>
      <code class="pill green">{escape(trip["unlock_result"])}</code>
      <span>{state["trip_count"]} recent trips · {improving} improving</span></div>
      <div class="signal columns"><span>Signal</span><span>Latency</span><span>Offset</span>
      <span>Trend</span><span>Evidence</span></div>{"".join(rows)}"""


def render(state, csrf, roles, query=""):
    badge = '<span class="pill amber demo">DEMO</span>' if state["demo"] else ""
    message = {"approved": "New identity linked. No lock access granted.",
               "dismissed": "Suggestion dismissed."}.get(query, "")
    cards = "".join(_suggestion(row, csrf, roles) for row in state["pending"])
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Local Review Dashboard · Local Front Door AI</title><style>{CSS}</style></head>
<body><main>
<header class="line"><div class="brand"><span class="logo">{_icon("door")}</span>
<h1>Local Front Door AI</h1><span class="subtitle">Local Review Dashboard</span>{badge}</div>
<a class="refresh" href="./" aria-label="Refresh dashboard">{_icon("refresh")}Refresh</a></header>
{_posture(state["posture"])}
<div id="notice" role="status">{escape(message)}</div>
<h2 class="review">{_icon("review")}Pending Review <span class="pill amber">{len(state["pending"])}</span>
<span class="source">Wi-Fi + face matches</span></h2>
<div class="cards">{cards or '<p class="empty">All caught up. No pending suggestions.</p>'}</div>
<div class="panels">{_gallery(state)}
<section class="panel score"><h2>{_icon("pulse")}6-Signal Arrival Scorecard</h2>{_scorecard(state)}</section>
</div></main><script>{SCRIPT}</script></body></html>"""


SCRIPT = """
const notice = document.getElementById('notice');
if (notice.textContent) setTimeout(() => notice.textContent = '', 5000);
document.addEventListener('submit', async event => {
  const button = event.submitter;
  if (!button) return;
  event.preventDefault();
  const form = event.target;
  button.disabled = true;
  try {
    const response = await fetch(button.getAttribute('formaction') || form.getAttribute('action'), {
      method: 'POST', body: new URLSearchParams(new FormData(form))
    });
    const result = await response.json();
    if (response.ok) location.replace('./?' + result.status);
    else notice.textContent = result.error;
  } catch {
    notice.textContent = 'Could not confirm the update. Refresh before retrying.';
  } finally {
    button.disabled = false;
  }
});
"""

CSS = """
:root {
  color-scheme:dark; --bg:#0b1017; --surface:#121a25; --line:#293443; --muted:#a1afc1;
  --ink:#f1f6fc; --mint:#54e3b2; --sky:#73c5ff; --amber:#ffca70; --rose:#ff91a1;
}
* {box-sizing:border-box}
body {margin:0; background:var(--bg); color:var(--ink); font:14px/1.45 system-ui,sans-serif}
main {width:min(1344px,94%); margin:auto; padding:26px 0 32px}
h1,h2,h3,p {margin:0}
h1 {font-size:23px; letter-spacing:-.8px}
h2,h3 {font-size:18px; letter-spacing:-.4px; font-weight:640}
h2,.line,.brand,.identity,.pill,.checks,.checks span,.device,small,.rules,.rules span,.trip,
.clusters,.signal b,.trend,button,.refresh,.slots,.legend {display:flex; align-items:center; gap:9px}
.line,.checks,.legend,.slots {justify-content:space-between}
.icon {width:17px; height:17px; flex:none; fill:none; stroke:currentColor; stroke-width:1.8;
       stroke-linecap:round; stroke-linejoin:round}
code {font:500 12px/1.4 ui-monospace,"SFMono-Regular",Consolas,monospace; font-variant-numeric:tabular-nums}
.brand {gap:14px; flex-wrap:wrap}
.logo,.avatar {display:grid; place-items:center; border-radius:12px; width:44px; height:44px; flex:none}
.logo {background:var(--mint); color:#062921; box-shadow:0 0 26px #31e2a51c}
.logo svg,.avatar svg {width:27px; height:27px}
.subtitle {border-left:1px solid #364253; padding-left:16px; color:var(--muted); font-size:15px}
.pill {display:inline-flex; border-radius:7px; padding:4px 9px; line-height:1.35; font-size:12px;
       font-weight:550; gap:6px; background:#202b3a; color:#cad6e5; border:1px solid #344154}
.pill svg,.trend svg,small svg {width:14px; height:14px}
.demo {font:650 11px ui-monospace,monospace; letter-spacing:1px}
.green {color:var(--mint)}
.pill.green {background:#10342e; border-color:#205849}
.amber {color:var(--amber); background:#33291e; border-color:#594326}
.blue {color:var(--sky); background:#172f46; border-color:#244663}
.rose {color:var(--rose)}
section,article,.empty {background:var(--surface); border:1px solid var(--line);
                        border-radius:15px; min-width:0; box-shadow:0 5px 12px #0001}
.posture {margin-top:22px; padding:16px 22px 18px;
          background:linear-gradient(105deg,#121e28,#101e24); border-color:#254039}
.posture h2,.columns,.legend {text-transform:uppercase; font-size:11px; letter-spacing:1.2px; color:var(--muted)}
.checks {margin-top:11px; flex-wrap:wrap; gap:14px; color:#dae5ee; font-size:13px; font-weight:530}
.checks .icon,h2>.icon,small svg {color:var(--mint)}
.checks .warn,.warn svg,.review>.icon {color:var(--amber)}
h2>.icon {width:21px; height:21px}
.review {margin:23px 0 13px; font-size:20px}
.source {color:var(--muted); font-size:13px; font-weight:450; letter-spacing:0; margin-left:auto}
.cards,.panels {display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:18px}
.card,.panel {padding:20px 22px; overflow-wrap:anywhere}
.avatar {background:#1a354e; color:var(--sky); border:1px solid #274969}
.card:nth-child(even) .avatar {background:#2a2547; color:#b9a3ff; border-color:#433a65}
.identity {gap:12px; color:var(--muted); font-size:13px}
.identity h3 {color:var(--ink)}
.device {margin:14px 0; font-weight:550}
.device svg {color:var(--sky)}
.device code {color:var(--muted); border-left:1px solid #364253; padding-left:12px; margin-left:3px}
form {display:grid; grid-template-columns:1.65fr 1fr; gap:12px}
label {font-size:12px; font-weight:520; color:#c3cede; min-width:0}
input,select,button,.refresh {color:var(--ink); border:1px solid #364253; border-radius:8px;
                   padding:0 12px; font:inherit; font-size:13px; min-height:38px; min-width:0}
input,select {display:block; width:100%; margin-top:5px; background:#0c131d}
input::placeholder {color:#8493a8}
button,.refresh {text-decoration:none; background:#1c2735; justify-content:center; font-weight:600; cursor:pointer}
.refresh {background:transparent; color:#c8d4e2; min-height:34px; font-weight:500}
.approve {background:var(--mint); border-color:transparent; color:#06271f; font-weight:670}
button:hover,.refresh:hover {filter:brightness(1.16); border-color:#7392a8}
:focus-visible {outline:2px solid var(--sky); outline-offset:2px}
button:disabled {opacity:.6}
small {color:var(--muted); margin-top:12px; font-size:12px; gap:6px}
.empty {padding:24px; grid-column:1/-1}
.panels {margin-top:20px; grid-template-columns:minmax(0, .85fr) minmax(0,1.35fr)}
.gallery h2 svg {color:var(--sky)}
.legend,.person {display:grid; grid-template-columns:1fr 1.32fr; gap:8px 18px}
.legend {align-items:start; font-size:10px; margin:21px 0 8px; letter-spacing:.8px}
.legend span:first-child {color:var(--sky)}
.legend span+span {color:var(--mint)}
.person {border-top:1px solid var(--line); padding:12px 0; align-items:center}
.person b {font-size:15px}
.person .pill {justify-self:end; padding:2px 8px}
.anchors {display:flex; gap:4px; flex:1}
.anchors i {height:10px; border-radius:2px; background:var(--sky); width:min(16%,18px)}
.meter {flex:1; background:#2b3948; height:10px; mask:repeating-linear-gradient(90deg,black 0 3%,transparent 3% 4%)}
.meter div {background:var(--mint); height:100%}
em {color:var(--muted); font-style:normal}
.rules,.clusters {flex-wrap:wrap; color:var(--muted); font-size:12px; gap:10px}
.rules {padding:11px 0; border-block:1px solid var(--line)}
.rules code {color:var(--mint)}
.clusters {margin-top:14px}
.trip {margin:15px 0 14px; flex-wrap:wrap; font-size:12px; color:var(--muted)}
.trip b {font-size:14px; color:var(--ink)}
.trip span {margin-left:auto; font-size:12px; color:var(--muted)}
.signal {display:grid; grid-template-columns:1.28fr 1.5fr .8fr .93fr 1.22fr; align-items:center;
         gap:10px; color:#acbbcc; font-size:12px; min-height:37px; border-top:1px solid #25303d}
.signal b {font-size:13px; font-weight:540; color:#e1eaf4; gap:7px}
.signal b svg {color:var(--accent)}
.signal code {color:#e5edf7}
.bar {border-radius:4px; background:#273646; fill:var(--accent); overflow:visible}
.signal {--accent:var(--sky)}
.signal:nth-child(4) {--accent:var(--mint)}
.signal:nth-child(4) code {color:var(--mint)}
.signal:nth-child(6) {--accent:#b6a1ff}
.signal:nth-child(7) {--accent:#61d9e9}
.signal:nth-child(8) {--accent:var(--amber)}
.signal:nth-child(9) {--accent:#f69fb3}
.columns {font-size:10px; min-height:27px; border:0}
.trend {gap:4px}
.panel p {padding:25px 0; color:var(--muted)}
#notice:not(:empty) {position:fixed; z-index:1; top:18px; left:50%; transform:translateX(-50%);
  background:#203247; border:1px solid #497196; box-shadow:0 8px 20px #0006; padding:12px 20px; border-radius:9px}
@media(min-width:991px) and (max-height:940px) {
  main {padding:20px 0}
  .posture {margin-top:16px; padding-block:13px}
  .review {margin:18px 0 11px}
  .card,.panel {padding-block:17px}
  .panels {margin-top:17px}
}
@media(max-width:1150px) {
  .panels {grid-template-columns:1fr 1.45fr}
  .card,.panel {padding:16px}
  .signal {gap:6px; grid-template-columns:1.38fr 1fr .9fr 1fr 1.18fr}
  .signal b,.signal code {font-size:12px}
}
@media(max-width:990px) {
  .panels {grid-template-columns:1fr}
  .checks {justify-content:start; gap:12px 25px}
  .subtitle {display:none}
  form {grid-template-columns:1.4fr 1fr}
}
@media(max-width:760px) {
  main {padding-top:16px}
  .cards {grid-template-columns:1fr}
  .logo {width:35px; height:35px}
  h1 {font-size:18px}
  .brand {gap:8px}
  .refresh {font-size:0; gap:0; padding:8px}
  .source {display:none}
  .posture {padding:14px}
  .signal {grid-template-columns:1.4fr 1fr .85fr; padding:9px 0}
  .signal span:last-child {grid-column:2/-1}
  .columns span:nth-last-child(-n+2) {display:none}
  .signal b {font-size:12px}
  .columns {padding:0}
  .line {flex-wrap:wrap}
}
@media(max-width:440px) {
  .checks {font-size:12px; gap:10px}
  .line {gap:6px}
  .posture h2 {font-size:10px}
  .pill {font-size:11px; padding:4px 6px}
  form {grid-template-columns:1.5fr 1fr; gap:9px}
  button {padding:6px; font-size:12px}
  .identity {gap:7px}
  small {font-size:11px}
  .trip span {margin:0}
}
"""
