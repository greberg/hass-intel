"""Small local web dashboard (aiohttp)."""

from __future__ import annotations

import asyncio
import base64
import hmac
import html
import json
import logging
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from aiohttp import web

from .config import Settings
from .db import Database
from .engine import AnalysisEngine
from .ha_client import HAClient
from .llm import parse_automation_yaml
from .reporting import automation_rows, entities_by_automation
from .patterns import ACTIONABLE, IGNORED_TARGET_STATES, load_dataset, resolve_tz

log = logging.getLogger(__name__)

E = html.escape


def md(text: str) -> str:
    """Tiny Markdown renderer: headings, bullet lists, paragraphs, bold, italics, code."""
    def inline(s: str) -> str:
        s = E(s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<em>\1</em>", s)
        return s

    out, in_list, para = [], False, []

    def flush_para():
        if para:
            out.append("<p>" + inline(" ".join(para)) + "</p>")
            para.clear()

    for raw in (text or "").splitlines():
        line = raw.strip()
        if re.match(r"^[-*] ", line):
            flush_para()
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append("<li>" + inline(line[2:]) + "</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if not line:
            flush_para()
        elif line.startswith("#"):
            flush_para()
            level = min(len(line) - len(line.lstrip("#")) + 2, 6)
            out.append(f"<h{level}>{inline(line.lstrip('#').strip())}</h{level}>")
        else:
            para.append(line)
    flush_para()
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


CSS = """
:root{--bg:#f6f7f9;--card:#fff;--fg:#1c2330;--muted:#5d6878;--line:#e3e6eb;--accent:#2f6fde;
--accent-soft:#e7eefc;--ok:#1f8a4c;--warn:#b7791f;--bad:#c53030;--code:#f1f3f6}
@media (prefers-color-scheme:dark){:root{--bg:#12151a;--card:#1b1f26;--fg:#e6e9ee;--muted:#9aa4b2;
--line:#2a303a;--accent:#6c9cff;--accent-soft:#1f2a40;--ok:#4cc38a;--warn:#e0a84a;--bad:#f26b6b;--code:#232831}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:1100px;margin:0 auto;padding:24px 16px 64px}
header{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;margin-bottom:20px}
h1{font-size:22px;margin:0}h2{font-size:17px;margin:0 0 12px}h3{font-size:15px;margin:0}
.chips{display:flex;gap:8px;flex-wrap:wrap}.chip{font-size:12px;padding:3px 10px;border-radius:99px;
background:var(--card);border:1px solid var(--line);color:var(--muted)}.chip.ok{color:var(--ok)}.chip.bad{color:var(--bad)}
.grid{display:grid;grid-template-columns:2fr 1fr;gap:16px}@media(max-width:860px){.grid{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;margin-bottom:16px;min-width:0}
.headline{font-size:18px;font-weight:600;margin-bottom:8px}.muted{color:var(--muted)}
button,.btn{font:inherit;font-size:13px;padding:6px 12px;border-radius:8px;border:1px solid var(--line);
background:var(--card);color:var(--fg);cursor:pointer;text-decoration:none;display:inline-block}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button:hover,.btn:hover{border-color:var(--accent)}
.prop{border-top:1px solid var(--line);padding:14px 0}.prop:first-of-type{border-top:0;padding-top:0}
.tags{display:flex;gap:6px;flex-wrap:wrap;margin:6px 0}.tag{font-size:11px;padding:2px 8px;border-radius:6px;
background:var(--accent-soft);color:var(--accent)}.tag.st-dismissed{color:var(--muted);background:var(--code)}
.tag.st-installed,.tag.st-accepted{color:var(--ok)}
.actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}.actions form{margin:0}
pre{background:var(--code);padding:12px;border-radius:8px;overflow:auto;font-size:12.5px;max-width:100%}
code{background:var(--code);padding:1px 5px;border-radius:4px;font-size:13px}
details summary{cursor:pointer;color:var(--accent);font-size:13px;margin-top:8px}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}
th{color:var(--muted);font-weight:500}.table-wrap{overflow-x:auto}
.tabs{display:flex;gap:6px;margin-bottom:14px;flex-wrap:wrap}.tabs a{font-size:13px;padding:4px 10px;border-radius:8px;
color:var(--muted);text-decoration:none}.tabs a.on{background:var(--accent-soft);color:var(--accent)}
.obs{padding:8px 0;border-bottom:1px solid var(--line)}.obs:last-child{border:0}
.sev-warning{color:var(--warn)}.sev-alert{color:var(--bad)}
.bars{display:flex;align-items:flex-end;gap:3px;height:110px;margin-top:8px}
.bars div{flex:1;background:var(--accent);border-radius:3px 3px 0 0;min-height:2px;opacity:.85}
.bars-x{display:flex;justify-content:space-between;font-size:11px;color:var(--muted);margin-top:4px}
.flash{padding:10px 14px;border-radius:8px;background:var(--accent-soft);margin-bottom:16px}
"""

JS = """
function copyYaml(id){navigator.clipboard.writeText(document.getElementById(id).innerText);}
"""


def _ts(ts: float | None, tz) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M") if ts else "—"


def _table(rows: list[dict], cols: list[tuple[str, str]]) -> str:
    if not rows:
        return '<p class="muted">Nothing detected yet.</p>'
    head = "".join(f"<th>{E(label)}</th>" for _, label in cols)
    body = "".join(
        "<tr>" + "".join(f"<td>{E(str(r.get(k) if r.get(k) is not None else '—'))}</td>" for k, _ in cols) + "</tr>"
        for r in rows
    )
    return f'<div class="table-wrap"><table><tr>{head}</tr>{body}</table></div>'


CARD_PATH = "/card/hass-intel-timeline-card.js"
CARD_FILE = Path(__file__).resolve().parent / "static" / "hass-intel-timeline-card.js"


class Dashboard:
    def __init__(self, settings: Settings, db: Database, engine: AnalysisEngine,
                 ha: HAClient | None, collector=None, energy=None):
        self.settings = settings
        self.db = db
        self.engine = engine
        self.ha = ha
        self.collector = collector
        self.energy = energy

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._auth])
        app.add_routes([
            web.get("/healthz", self.healthz),
            web.get("/", self.index),
            web.post("/analyze", self.analyze),
            web.post("/proposals/{id}/status", self.set_status),
            web.post("/proposals/{id}/install", self.install),
            web.get("/api/digest", self.api_digest),
            web.get("/cleanup", self.cleanup_page),
            web.get("/reports/{name}", self.report),
            web.get("/card/hass-intel-timeline-card.js", self.card_js),
            web.get("/api/energy/timeline", self.api_timeline),
        ])
        return app

    @web.middleware
    async def _auth(self, request: web.Request, handler):
        """Optional HTTP basic auth (any username) when INTEL_WEB_PASSWORD is set."""
        password = self.settings.web_password
        if password and request.path not in ("/healthz", CARD_PATH):
            header = request.headers.get("Authorization", "")
            supplied = ""
            if header.startswith("Basic "):
                try:
                    supplied = base64.b64decode(header[6:]).decode().partition(":")[2]
                except ValueError:
                    pass
            if not hmac.compare_digest(supplied.encode(), password.encode()):
                raise web.HTTPUnauthorized(headers={"WWW-Authenticate": 'Basic realm="Home Intelligence"'})
        return await handler(request)

    async def card_js(self, request: web.Request) -> web.Response:
        """The Lovelace card, for HA to load as a dashboard resource (no auth: it's public code)."""
        return web.Response(text=CARD_FILE.read_text(encoding="utf-8"), content_type="application/javascript",
                            headers={"Cache-Control": "no-cache", "Access-Control-Allow-Origin": "*"})

    async def api_timeline(self, request: web.Request) -> web.Response:
        """Today's runs per appliance (what sensor.hass_intel_energy_timeline carries)."""
        if self.energy is None or not self.energy.enabled:
            raise web.HTTPNotFound(text="energy model is off")
        return web.json_response(self.energy.timeline())

    async def healthz(self, request: web.Request) -> web.Response:
        connected = self.collector.connected if self.collector is not None else None
        return web.json_response({"ok": True, "ha_connected": connected})

    async def index(self, request: web.Request) -> web.Response:
        tz = resolve_tz(self.db, self.settings.timezone)
        tab = request.query.get("tab", "new")
        flash = request.query.get("msg")
        latest = self.db.latest_analysis()
        result = (latest or {}).get("result")
        digest = (latest or {}).get("digest") or {}
        stats = self.db.event_stats(time.time() - 86400)
        events_24h = sum(r["n"] for r in stats["by_type"])

        chips = []
        if self.collector is not None:
            ok = self.collector.connected
            chips.append(f'<span class="chip {"ok" if ok else "bad"}">HA {"connected" if ok else "disconnected"}</span>')
        chips.append(f'<span class="chip">{events_24h:,} events / 24h</span>')
        chips.append(f'<span class="chip">{stats["total"]:,} stored since {_ts(stats["first_ts"], tz)[:10]}</span>')
        if latest:
            chips.append(f'<span class="chip">last analysis {_ts(latest["ts"], tz)}</span>')
        if self.engine.running:
            chips.append('<span class="chip ok">analysis running…</span>')

        parts = [f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Home Intelligence</title>
<style>{CSS}</style><script>{JS}</script></head><body><div class="wrap">
<header><div><h1>🏠 Home Intelligence</h1><div class="chips" style="margin-top:6px">{''.join(chips)}</div></div>
<form method="post" action="/analyze"><button class="primary" {"disabled" if self.engine.running else ""}>Run analysis now</button></form>
</header>"""]
        if flash:
            parts.append(f'<div class="flash">{E(flash)}</div>')

        parts.append('<div class="grid"><div>')
        # Summary
        parts.append('<div class="card">')
        if result:
            parts.append(f'<div class="headline">{E(result["headline"])}</div>{md(result["activity_summary"])}')
        elif latest and latest.get("error"):
            parts.append(f'<h2>Latest analysis</h2><p class="muted">AI analysis unavailable: {E(latest["error"])}</p>')
        else:
            parts.append('<h2>Welcome</h2><p class="muted">No analysis yet. Let the collector gather a few days '
                         'of events, then press <em>Run analysis now</em>.</p>')
        if latest and latest.get("report_path"):
            name = Path(latest["report_path"]).name
            parts.append(f'<p><a class="btn" href="/reports/{E(name)}">Full report (Markdown)</a></p>')
        parts.append("</div>")

        # Proposals
        parts.append(self._safe(self._proposals_card, tab))

        # Pattern tables
        parts.append('<div class="card"><h2>Detected routines</h2>' + _table(digest.get("manual_routines", [])[:12], [
            ("name", "Device"), ("state", "→"), ("typical_time", "Typical"), ("window", "Window"),
            ("days_matched", "Days"), ("weekday_share", "Weekday share"),
        ]) + "</div>")
        parts.append('<div class="card"><h2>What happens before manual actions</h2>' + _table(digest.get("precursors", [])[:12], [
            ("trigger_name", "Trigger"), ("trigger_state", "State"), ("action_name", "Then manually"),
            ("action_state", "→"), ("median_delay_s", "Delay (s)"), ("days", "Days"),
            ("share_of_actions_preceded", "Strength"),
        ]) + "</div>")
        parts.append('<div class="card"><h2>Automations being overridden</h2>' + _table(digest.get("automation_overrides", []), [
            ("automation_name", "Automation"), ("name", "Device"), ("automation_set", "Set to"),
            ("user_changed_to", "Changed back to"), ("overrides", "Times"),
            ("median_minutes_until_override", "After (min)"),
        ]) + "</div>")
        parts.append(self._safe(self._energy_card, digest, tz))
        parts.append(self._safe(self._automations_card, digest))
        parts.append(self._safe(self._recent_card, tz))
        parts.append("</div><div>")

        # Side column
        if result and result.get("observations"):
            obs = "".join(
                f'<div class="obs"><strong class="sev-{E(o["severity"])}">{E(o["title"])}</strong>'
                f'<div class="muted">{E(o["detail"])}</div></div>'
                for o in result["observations"]
            )
            parts.append(f'<div class="card"><h2>Observations</h2>{obs}</div>')
        act = digest.get("activity") or {}
        if act.get("avg_signals_per_hour"):
            hours = act["avg_signals_per_hour"]
            peak = max(hours) or 1
            bars = "".join(
                f'<div style="height:{max(2, 100 * h / peak):.0f}%" title="{i:02d}:00 — {h} per day"></div>'
                for i, h in enumerate(hours)
            )
            first, last = act.get("typical_first_activity", {}), act.get("typical_last_activity", {})
            parts.append(f"""<div class="card"><h2>Daily rhythm</h2>
<div class="muted">Human activity signals per hour (avg/day)</div>
<div class="bars">{bars}</div><div class="bars-x"><span>00</span><span>06</span><span>12</span><span>18</span><span>23</span></div>
<p class="muted" style="margin-bottom:0">Weekdays: up ~{E(str(first.get('weekday') or '—'))}, quiet ~{E(str(last.get('weekday') or '—'))}<br>
Weekends: up ~{E(str(first.get('weekend') or '—'))}, quiet ~{E(str(last.get('weekend') or '—'))}</p></div>""")
        if digest.get("presence"):
            parts.append('<div class="card"><h2>Presence</h2>' + _table(digest["presence"], [
                ("name", "Person"), ("typical_departure_weekday", "Leaves"), ("typical_arrival_weekday", "Returns"),
            ]) + "</div>")
        if digest.get("left_on"):
            parts.append('<div class="card"><h2>Left on</h2>' + _table(digest["left_on"][:8], [
                ("name", "Device"), ("hours_on_while_away", "h while away"), ("nights_on_at_3am", "Nights"),
            ]) + "</div>")
        rel = digest.get("reliability") or {}
        if rel.get("low_batteries") or rel.get("flaky_entities"):
            parts.append('<div class="card"><h2>Maintenance</h2>' + _table(rel.get("low_batteries", [])[:8], [
                ("name", "Low battery"), ("level", "%"),
            ]) + _table(rel.get("flaky_entities", [])[:8], [
                ("name", "Unreliable"), ("times_unavailable", "Drops"), ("hours_unavailable", "h down"),
            ]) + "</div>")
        parts.append(self._safe(self._errors_card, digest))
        parts.append(self._safe(self._cleanup_card, digest))
        power = (digest.get("energy") or {}).get("power_sensors") or []
        if power:
            parts.append('<div class="card"><h2>Power</h2>' + _table(power[:8], [
                ("name", "Sensor"), ("avg_w", "Avg W"), ("baseline_w_p10", "Base W"), ("est_kwh_per_day", "kWh/day"),
            ]) + "</div>")
        parts.append("</div></div></div></body></html>")
        return web.Response(text="".join(parts), content_type="text/html")

    def _proposals_card(self, tab: str) -> str:
        tabs = [("new", "New"), ("accepted", "Accepted"), ("installed", "Installed"), ("dismissed", "Dismissed")]
        statuses = {"new": ["new"], "accepted": ["accepted"], "installed": ["installed"], "dismissed": ["dismissed"]}
        rows = self.db.proposals(statuses.get(tab, ["new"]))
        nav = "".join(f'<a href="/?tab={k}" class="{"on" if k == tab else ""}">{v}</a>' for k, v in tabs)
        items = []
        for p in rows:
            yaml_block = ""
            if p["automation_yaml"]:
                yaml_block = (
                    f'<details><summary>Automation YAML</summary><pre id="y{p["id"]}">{E(p["automation_yaml"])}</pre>'
                    f'<button type="button" onclick="copyYaml(\'y{p["id"]}\')">Copy YAML</button></details>'
                )
            buttons = []
            if p["status"] != "accepted" and p["status"] != "installed":
                buttons.append(self._button(p["id"], "accepted", "Accept"))
            if p["status"] != "dismissed":
                buttons.append(self._button(p["id"], "dismissed", "Dismiss"))
            if p["status"] != "new":
                buttons.append(self._button(p["id"], "new", "Move to new"))
            if p["automation_yaml"] and self.ha and p["status"] != "installed":
                buttons.append(
                    f'<form method="post" action="/proposals/{p["id"]}/install" '
                    f'onsubmit="return confirm(\'Create this automation in Home Assistant? It will be added disabled so you can review it first.\')">'
                    f'<button class="primary">Install in HA</button></form>'
                )
            repeat = f' · suggested {p["times_proposed"]}×' if p["times_proposed"] > 1 else ""
            items.append(f"""<div class="prop"><h3>{E(p['title'])}</h3>
<div class="tags"><span class="tag">{E(p['category'] or '')}</span><span class="tag">confidence {E(p['confidence'] or '')}</span>
<span class="tag">impact {E(p['impact'] or '')}</span><span class="tag st-{E(p['status'])}">{E(p['status'])}{repeat}</span></div>
<div>{E(p['rationale'] or '')}</div><div class="muted" style="margin-top:6px"><strong>Evidence:</strong> {E(p['evidence'] or '')}</div>
{yaml_block}<div class="actions">{''.join(buttons)}</div></div>""")
        body = "".join(items) or '<p class="muted">No proposals here.</p>'
        return f'<div class="card"><h2>Proposals</h2><div class="tabs">{nav}</div>{body}</div>'

    @staticmethod
    def _safe(render, *args) -> str:
        """Render a card; on failure log it and show a small notice instead of a 500."""
        try:
            return render(*args)
        except Exception:  # noqa: BLE001
            log.exception("Rendering %s failed", getattr(render, "__name__", render))
            return ('<div class="card"><p class="muted">This section could not be shown '
                    "(see the service log). Running a new analysis usually fixes it.</p></div>")

    @staticmethod
    def _button(pid: int, status: str, label: str) -> str:
        return (
            f'<form method="post" action="/proposals/{pid}/status">'
            f'<input type="hidden" name="status" value="{status}"><button>{label}</button></form>'
        )

    @staticmethod
    def _automations_card(digest: dict) -> str:
        autos = automation_rows(digest)
        if not autos:
            return ""

        def ref(x):
            return f'{E(x.get("name") or x["entity_id"])} <span class="muted">{E(x["entity_id"])}</span>'

        rows = []
        for a in autos:
            status = "paused" if not a["enabled"] else ("failing" if a["failed_runs"] else "")
            changed = "<br>".join(f'{ref(c)} ×{c["times"]}' for c in a["changed_entities"]) or \
                "<br>".join(ref(t) for t in a["targets"]) or "—"
            runs = str(a["runs_in_period"])
            if a.get("blocked_by_conditions"):
                runs += f' <span class="muted">({a["blocked_by_conditions"]} blocked)</span>'
            err = ""
            if a.get("last_error"):
                err = f'<span class="sev-alert">{a["failed_runs"]}× {E(str(a["last_error"])[:160])}</span>'
            status_html = f' <span class="tag st-dismissed">{status}</span>' if status else ""
            rows.append(
                f"<tr><td>{ref(a)}{status_html}</td>"
                f'<td>{runs}</td><td>{changed}</td><td>{err or "—"}</td></tr>'
            )
        inverse = []
        for r in entities_by_automation(digest):
            autos_html = "<br>".join(f'{ref(x)} ×{x["times"]}' for x in r["automations"])
            inverse.append(f"<tr><td>{ref(r)}</td><td>{autos_html}</td></tr>")
        inverse_html = (
            '<h3 style="margin-top:18px">Entities changed by automations</h3><div class="table-wrap"><table>'
            "<tr><th>Entity</th><th>Changed by</th></tr>" + "".join(inverse) + "</table></div>"
        ) if inverse else ""
        return (
            '<div class="card"><h2>Automations</h2><div class="table-wrap"><table>'
            "<tr><th>Automation</th><th>Runs</th><th>Entities changed (or controlled)</th><th>Errors</th></tr>"
            + "".join(rows) + "</table></div>" + inverse_html + "</div>"
        )

    @staticmethod
    def _errors_card(digest: dict) -> str:
        errors = digest.get("ha_errors") or []
        if not errors:
            return ""
        items = []
        for e in errors[:12]:
            sev = "alert" if e.get("level") in ("ERROR", "CRITICAL") else "warning"
            first = (e.get("message") or "").splitlines()[0][:200] if e.get("message") else ""
            related = ", ".join(r.get("name") or r["entity_id"] for r in e.get("related", []))
            items.append(
                f'<div class="obs"><strong class="sev-{sev}">{E(str(e.get("level")))} ×{e.get("count", 1)}</strong> '
                f'<span class="muted">{E(e.get("logger") or "")}</span><div>{E(first)}</div>'
                + (f'<div class="muted">Related: {E(related)}</div>' if related else "")
                + f'<div class="muted">Last seen {E((e.get("last_seen") or "")[:16].replace("T", " "))}</div></div>'
            )
        return f'<div class="card"><h2>Errors &amp; warnings</h2>{"".join(items)}</div>'

    def _energy_card(self, digest: dict, tz) -> str:
        live = self.energy.monitor.snapshot() if self.energy is not None and self.energy.enabled else None
        period = digest.get("energy_model") or {}
        if not live and not period:
            return ""
        parts = ['<div class="card"><h2>Energy per appliance</h2>']
        kwh = {a["id"]: a for a in period.get("appliances", [])}
        rows = []
        for a in (live["appliances"] if live else period.get("appliances", [])):
            p = kwh.get(a["id"], {})
            now_w = f'{a["power"]} W' if live and a.get("power") else ("—" if live else "")
            prob = f'{int(a["probability"] * 100)}%' if live and a.get("probability") else ""
            rows.append(
                f'<tr><td>{E(a["name"])}</td><td>{now_w}</td><td>{prob}</td>'
                f'<td>{p.get("kwh", "—")}</td><td>{p.get("runs", "") or ""}</td>'
                f'<td>{a["energy"] if live else ""}</td></tr>'
            )
        parts.append(
            '<div class="table-wrap"><table><tr><th>Appliance</th><th>Now</th><th>Prob.</th>'
            '<th>kWh (period)</th><th>Runs</th><th>Counter kWh</th></tr>' + "".join(rows) + "</table></div>"
        )
        if live:
            ph = " · ".join(f'{p} {v["power"]} W (untracked {v["untracked"]} W)' for p, v in live["phases"].items())
            parts.append(f'<p class="muted">{E(ph)}</p>')
            if live["missing_inputs"]:
                parts.append(f'<p class="sev-warning">No data yet for: {E(", ".join(live["missing_inputs"]))}. '
                             "Check the entity ids with <code>python -m hass_intel energy check</code>.</p>")
        events = self.db.energy_events(time.time() - 86400, time.time() + 60, limit=10)
        if events:
            items = []
            for e in events:
                when = datetime.fromtimestamp(e["start"], tz).strftime("%H:%M")
                mins = round((e["end"] - e["start"]) / 60) if e.get("end") else "?"
                cands = ", ".join(f'{k} {int(v * 100)}%' for k, v in list((e["probs"] or {}).items())[:3])
                items.append(f'<tr><td>{when}</td><td>{E("+".join(e["phases"] or []))}</td>'
                             f'<td>{round(e["power"])} W</td><td>{mins} min</td><td>{E(cands)}</td></tr>')
            parts.append('<h3 style="margin-top:14px">Last 24 h events</h3><div class="table-wrap"><table>'
                         '<tr><th>Start</th><th>Phases</th><th>Step</th><th>Length</th><th>Candidates</th></tr>'
                         + "".join(items) + "</table></div>")
        unknown = period.get("unknown_recurring_loads") or []
        if unknown:
            txt = "; ".join(f'{u["power_w"]} W {u["phases"]} ×{u["count"]} (~{u["typical_hour"]:02d}:00)' for u in unknown[:5])
            parts.append(f'<p class="muted">Unidentified recurring loads: {E(txt)}</p>')
        parts.append("</div>")
        return "".join(parts)

    @staticmethod
    def _cleanup_card(digest: dict) -> str:
        c = digest.get("cleanup") or {}
        s = c.get("summary")
        if not s:
            return ""
        rows = [
            ("Orphaned", s["orphaned"], "no integration provides them"),
            ("Dead", s["dead"], "unavailable all period"),
            ("Unused", s["unused"], "never changed, not referenced"),
            ("Noisy", s["noisy"], "frequent updates, not used"),
            ("Devices to remove", s["dead_devices"], "all entities gone"),
        ]
        table = "".join(
            f'<tr><td>{E(label)}</td><td><strong>{n}</strong></td><td class="muted">{E(desc)}</td></tr>'
            for label, n, desc in rows
        )
        note = '<p class="muted">Preliminary: less than 7 days observed.</p>' if s.get("preliminary") else ""
        top = ", ".join(f'{E(p["platform"])} {p["unused"]}' for p in c.get("unused_by_platform", [])[:5])
        top_html = f'<p class="muted">Unused by integration: {top}</p>' if top else ""
        return (
            f'<div class="card"><h2>Cleanup</h2><p class="muted">{s["enabled"]} of {s["entities"]} entities enabled, '
            f'observed {s["observed_days"]} days</p><div class="table-wrap"><table>{table}</table></div>'
            f'{note}{top_html}<p><a class="btn" href="/cleanup">Full list</a></p></div>'
        )

    async def cleanup_page(self, request: web.Request) -> web.Response:
        from .cleanup import find_cleanup
        from .reporting import render_cleanup

        end = time.time()
        result = await asyncio.to_thread(
            find_cleanup, self.db, end - self.settings.lookback_days * 86400, end, self.settings.ignore
        )
        text = render_cleanup(result)
        body = (
            f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>Cleanup</title><style>{CSS}</style></head>'
            f'<body><div class="wrap"><p><a class="btn" href="/">← Dashboard</a></p>'
            f'<div class="card"><pre style="white-space:pre-wrap">{E(text)}</pre></div></div></body></html>'
        )
        return web.Response(text=body, content_type="text/html")

    def _recent_card(self, tz) -> str:
        now = time.time()
        ds = load_dataset(self.db, now - 2 * 86400, now + 60, tz)  # applies inferred attribution
        manual = [
            c for c in ds.changes
            if c.domain in ACTIONABLE and c.manual and c.new not in IGNORED_TARGET_STATES
        ][-25:][::-1]
        rows = [{
            "time": c.local.strftime("%m-%d %H:%M"), "device": ds.name(c.entity_id), "area": ds.area(c.entity_id),
            "change": f"{c.old} → {c.new}", "by": "app" if c.actor == "user" else "switch/device",
        } for c in manual]
        return '<div class="card"><h2>Recent manual actions</h2>' + _table(rows, [
            ("time", "When"), ("device", "Device"), ("area", "Area"), ("change", "Change"), ("by", "Via"),
        ]) + "</div>"

    async def analyze(self, request: web.Request) -> web.Response:
        if not self.engine.running:
            asyncio.create_task(self._run_analysis())
        raise web.HTTPSeeOther("/?" + urlencode({"msg": "Analysis started — refresh in a minute or two"}))

    async def _run_analysis(self) -> None:
        try:
            await self.engine.run(send_notifications=False)
        except Exception:  # noqa: BLE001
            log.exception("Manual analysis failed")

    async def set_status(self, request: web.Request) -> web.Response:
        pid = int(request.match_info["id"])
        form = await request.post()
        self.db.set_proposal_status(pid, str(form.get("status", "")))
        raise web.HTTPSeeOther(request.headers.get("Referer") or "/")

    async def install(self, request: web.Request) -> web.Response:
        pid = int(request.match_info["id"])
        p = self.db.proposal(pid)
        if not p or not p["automation_yaml"] or not self.ha:
            raise web.HTTPSeeOther("/?msg=Nothing+to+install")
        try:
            config = parse_automation_yaml(p["automation_yaml"])
            auto_id = f"hass_intel_{pid}_{uuid.uuid4().hex[:6]}"
            config["description"] = (config.get("description") or "") + " (Proposed by Home Intelligence)"
            await self.ha.post(f"/api/config/automation/config/{auto_id}", config)
            await asyncio.sleep(1.5)  # let HA reload automations
            states = await self.ha.get("/api/states")
            entity = next(
                (s["entity_id"] for s in states
                 if s["entity_id"].startswith("automation.") and s["attributes"].get("id") == auto_id),
                None,
            )
            if entity:
                await self.ha.call_service("automation", "turn_off", {"entity_id": entity})
            self.db.set_proposal_status(pid, "installed", auto_id)
            msg = f"Created '{config.get('alias', auto_id)}' in Home Assistant (disabled). Review and enable it there."
        except Exception as exc:  # noqa: BLE001
            log.exception("Install failed")
            msg = f"Install failed: {exc}"
        raise web.HTTPSeeOther("/?" + urlencode({"msg": msg}))

    async def api_digest(self, request: web.Request) -> web.Response:
        latest = self.db.latest_analysis()
        return web.json_response((latest or {}).get("digest") or {}, dumps=_json_dumps)

    async def report(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        path = Path(self.settings.report_dir) / Path(name).name
        if not path.is_file() or path.suffix != ".md":
            raise web.HTTPNotFound()
        return web.Response(text=path.read_text(encoding="utf-8"), content_type="text/markdown", charset="utf-8")


def _json_dumps(obj) -> str:
    return json.dumps(obj, default=str, indent=2)


async def start_web(dashboard: Dashboard, host: str, port: int) -> web.AppRunner:
    runner = web.AppRunner(dashboard.app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("Dashboard on http://%s:%d", host, port)
    return runner
