"""Daily Markdown report and Home Assistant notifications."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from .config import Settings
from .ha_client import HAClient

log = logging.getLogger(__name__)

SEVERITY_ICON = {"info": "ℹ️", "warning": "⚠️", "alert": "🚨"}


def render_report(digest: dict, result: dict | None, error: str | None, proposals: list[dict]) -> str:
    when = digest.get("generated_at", datetime.now().isoformat(timespec="minutes"))
    ov = digest.get("overview", {})
    lines = [f"# Home intelligence report — {when[:10]}", ""]
    if result:
        lines += [f"**{result['headline']}**", "", "## What happened", "", result["activity_summary"], ""]
        if result.get("observations"):
            lines += ["## Observations", ""]
            for o in result["observations"]:
                lines.append(f"- {SEVERITY_ICON.get(o['severity'], '')} **{o['title']}** — {o['detail']}")
            lines.append("")
    else:
        lines += ["_AI analysis unavailable" + (f": {error}" if error else "") + " — statistics only._", ""]

    if proposals:
        lines += ["## Proposals", ""]
        for i, p in enumerate(proposals, 1):
            lines += [
                f"### {i}. {p['title']}",
                f"*{p['category']} · confidence {p['confidence']} · impact {p['impact']}*",
                "",
                p["rationale"],
                "",
                f"**Evidence:** {p['evidence']}",
                "",
            ]
            if p.get("automation_yaml"):
                lines += ["```yaml", p["automation_yaml"].strip(), "```", ""]

    lines += ["## Key statistics", ""]
    lines.append(
        f"- {ov.get('state_changes', 0)} state changes over {ov.get('period_days')} days, "
        f"{ov.get('automation_runs', 0)} automation runs, manual share of device actions "
        f"{int(100 * ov.get('manual_share', 0))}%"
    )
    act = digest.get("activity", {})
    first, last = act.get("typical_first_activity", {}), act.get("typical_last_activity", {})
    if first.get("weekday"):
        lines.append(f"- Typical day (weekdays): first activity {first['weekday']}, last {last.get('weekday')}")
    for r in digest.get("manual_routines", [])[:8]:
        lines.append(
            f"- Routine: {r['name']} → {r['state']} around {r['typical_time']} "
            f"({r['days_matched']}/{r['days_observed']} days)"
        )
    for r in digest.get("automation_overrides", [])[:5]:
        lines.append(
            f"- Override: {r['automation_name']} set {r['name']} {r['automation_set']}, "
            f"reversed {r['overrides']} times"
        )
    rel = digest.get("reliability", {})
    for b in rel.get("low_batteries", [])[:8]:
        lines.append(f"- Low battery: {b['name']} ({b['level']:.0f}%)")
    lines.append("")
    from .energy import render_energy

    lines.append(render_energy(digest.get("energy_model"), markdown=True))
    lines.append(render_automations(digest, markdown=True))
    lines.append(render_cleanup(digest.get("cleanup") or {}, markdown=True, limit=10))
    return "\n".join(lines)


def _when(iso: str | None) -> str:
    return (iso or "")[:16].replace("T", " ")


def _ref(item: dict) -> str:
    return f"{item.get('name') or item['entity_id']} ({item['entity_id']})"


AUTOMATION_DEFAULTS = {
    "name": None, "enabled": True, "runs_in_period": 0, "last_run": None, "targets": [],
    "changed_entities": [], "blocked_by_conditions": 0, "failed_runs": 0, "last_error": None,
    "last_error_at": None,
}


def automation_rows(digest: dict) -> list[dict]:
    """Automation entries with defaults filled in, so digests saved by older versions render."""
    return [{**AUTOMATION_DEFAULTS, **a} for a in (digest.get("automations") or {}).get("existing") or []]


def entities_by_automation(digest: dict) -> list[dict]:
    """Inverse view: entity -> automations that changed it in the period."""
    out: dict[str, dict] = {}
    for a in automation_rows(digest):
        for c in a["changed_entities"]:
            row = out.setdefault(c["entity_id"], {"entity_id": c["entity_id"], "name": c["name"], "automations": []})
            row["automations"].append({"entity_id": a["entity_id"], "name": a["name"], "times": c["times"]})
    rows = sorted(out.values(), key=lambda r: -sum(x["times"] for x in r["automations"]))
    for r in rows:
        r["automations"].sort(key=lambda x: -x["times"])
    return rows


def render_automations(digest: dict, markdown: bool = False) -> str:
    """Automations with their entities, failures and HA errors, as plain text or Markdown."""
    autos = automation_rows(digest)
    days = digest.get("overview", {}).get("period_days")
    h = (lambda t: f"## {t}") if markdown else (lambda t: f"{t}\n{'─' * len(t)}")
    b = (lambda t: f"**{t}**") if markdown else (lambda t: t)
    ind = "  - " if markdown else "    "
    lines = [h(f"Automations (last {days} days)"), ""]
    if not autos:
        lines.append("No automations found.")
    for a in autos:
        mark = "❌" if a["failed_runs"] else ("·" if not a["runs_in_period"] else "✓")
        if not a["enabled"]:
            mark = "⏸"
        stats = f"runs {a['runs_in_period']}"
        if a["blocked_by_conditions"]:
            stats += f", blocked by conditions {a['blocked_by_conditions']}"
        if a["failed_runs"]:
            stats += f", failed {a['failed_runs']}"
        if a.get("last_run"):
            stats += f", last run {_when(a['last_run'])}"
        lines.append(f"{'- ' if markdown else ''}{mark} {b(_ref(a))}: {stats}")
        if a.get("targets"):
            lines.append(f"{ind}controls: " + ", ".join(_ref(t) for t in a["targets"]))
        if a.get("changed_entities"):
            lines.append(f"{ind}changed: " + ", ".join(f"{_ref(c)} ×{c['times']}" for c in a["changed_entities"]))
        if a.get("last_error"):
            lines.append(f"{ind}last error {_when(a.get('last_error_at'))}: {a['last_error']}")
    lines.append("")

    inverse = entities_by_automation(digest)
    lines += [h("Entities changed by automations"), ""]
    if not inverse:
        lines.append("None in this period.")
    for r in inverse:
        lines.append(
            f"{'- ' if markdown else ''}{b(_ref(r))}: "
            + ", ".join(f"{x['name']} ({x['entity_id']}) ×{x['times']}" for x in r["automations"])
        )
    lines.append("")

    errors = digest.get("ha_errors", [])
    lines += [h("Errors and warnings from Home Assistant"), ""]
    if not errors:
        lines.append("None recorded (needs an admin token to read HA's log).")
    for e in errors:
        when = _when(e.get("last_seen"))
        first = (e.get("message") or "").splitlines()[0] if e.get("message") else ""
        lines.append(f"{'- ' if markdown else ''}{e.get('level')} ×{e.get('count', 1)}  {e.get('logger')}  {when}")
        lines.append(f"{ind}{'`' + first + '`' if markdown else first}")
        if e.get("related"):
            lines.append(f"{ind}related: " + ", ".join(_ref(r) for r in e.get("related", [])))
    lines.append("")
    return "\n".join(lines)


def render_cleanup(c: dict, markdown: bool = False, limit: int | None = None) -> str:
    """Cleanup candidates as plain text or Markdown. limit caps each list (None = everything)."""
    if not c or "summary" not in c:
        return ""
    s = c["summary"]
    h = (lambda t: f"### {t}") if markdown else (lambda t: f"{t}\n{'─' * len(t)}")
    bullet = "- " if markdown else "  "

    def name(i):
        parts = [p for p in (i.get("platform"), i.get("device")) if p]
        prefix = " · ".join(parts) + " · " if parts else ""
        return f"{prefix}{i['name']} ({i['entity_id']})"

    def capped(items):
        shown = items if limit is None else items[:limit]
        more = len(items) - len(shown)
        return shown, (f"{bullet}… and {more} more (python -m hass_intel cleanup, or /cleanup on the dashboard)" if more else None)

    lines = [
        ("## " if markdown else "") + "Cleanup candidates",
        "" if markdown else "═" * 18,
        f"Observed {s['observed_days']} days · {s['entities']} entities ({s['enabled']} enabled, "
        f"{s['disabled']} disabled, {s['hidden']} hidden)",
        f"Orphaned {s['orphaned']} · dead {s['dead']} · unused {s['unused']} · noisy {s['noisy']} · "
        f"devices to remove {s['dead_devices']}",
    ]
    if s.get("preliminary"):
        lines.append("⚠ Preliminary: fewer than 7 days observed, so 'unused' will shrink as more data comes in.")
    if s.get("unreadable_configs"):
        lines.append(f"⚠ {s['unreadable_configs']} YAML-only automations/scripts can't be read; "
                     "entities used only there may show up as unused.")
    lines.append("Template sensors and integrations can use entities invisibly: check before deleting.")
    lines.append("")

    sections = [
        ("orphaned", "Orphaned — no integration provides these anymore → delete in Settings › Entities",
         lambda i: name(i) + (f"  [still referenced by: {', '.join(i['referenced_by'])}]" if i.get("referenced_by") else "")),
        ("dead", "Dead — unavailable the whole period → fix or remove the device",
         lambda i: f"{name(i)} — unavailable {i.get('unavailable_days')} days"
         + (f"  [referenced by: {', '.join(i['referenced_by'])}]" if i.get("referenced_by") else "")),
        ("noisy", "Noisy and unused — exclude from the recorder or disable",
         lambda i: f"{name(i)} — {i.get('updates_per_day')} updates/day"),
    ]
    for key, title, fmt in sections:
        items = c.get(key) or []
        if not items:
            continue
        lines += [h(f"{title} ({len(items)})"), ""]
        shown, more = capped(items)
        lines += [bullet + fmt(i) for i in shown]
        if more:
            lines.append(more)
        lines.append("")

    if c.get("dead_devices"):
        lines += [h(f"Devices with only orphaned/dead entities → remove the device ({len(c['dead_devices'])})"), ""]
        lines += [f"{bullet}{d['device']} ({d.get('platform') or '?'}, {d['entities']} entities)" for d in c["dead_devices"]]
        lines.append("")

    if c.get("noisy"):
        lines += ["Recorder exclude for the noisy entities (configuration.yaml):", ""]
        lines += (["```yaml"] if markdown else []) + ["recorder:", "  exclude:", "    entities:"]
        lines += [f"      - {i['entity_id']}" for i in c["noisy"]]
        lines += (["```"] if markdown else []) + [""]

    unused = c.get("unused") or []
    if unused:
        lines += [h(f"Unused — never changed and not referenced → disable or delete ({len(unused)})"), ""]
        if c.get("unused_by_platform"):
            lines.append("By integration: " + ", ".join(f"{p['platform']} {p['unused']}" for p in c["unused_by_platform"]))
            lines.append("")
        shown, more = capped(unused)
        for i in shown:
            extra = f" [{i['category']}]" if i.get("category") else ""
            lines.append(f"{bullet}{name(i)}{extra} — unchanged {i.get('unchanged_days')} days")
        if more:
            lines.append(more)
        lines.append("")
    return "\n".join(lines)


def write_report(settings: Settings, text: str, analysis_id: int) -> str:
    out = Path(settings.report_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{datetime.now():%Y-%m-%d}-{analysis_id}.md"
    path.write_text(text, encoding="utf-8")
    return str(path)


async def notify(ha: HAClient | None, settings: Settings, result: dict | None, error: str | None,
                 new_proposals: list[dict]) -> None:
    if ha is None:
        return
    if result:
        title = "🏠 " + result["headline"][:120]
        bullets = [f"• {p['title']}" for p in new_proposals[:5]]
        alerts = [f"• {o['title']}" for o in result.get("observations", []) if o["severity"] != "info"][:3]
    else:
        title = "🏠 Home intelligence report"
        bullets, alerts = [], [f"• AI analysis failed: {error}"] if error else []
    body = []
    if new_proposals:
        body += [f"**{len(new_proposals)} new proposal(s):**", *bullets]
    if alerts:
        body += ["", "**Needs attention:**", *alerts]
    if not body:
        body = ["Nothing new today."]
    body += ["", f"[Open dashboard]({settings.public_url})"]
    message = "\n".join(body)
    try:
        await ha.call_service("persistent_notification", "create", {
            "title": title, "message": message, "notification_id": "hass_intel_daily",
        })
        if settings.notify_service and (new_proposals or alerts):
            domain, _, service = settings.notify_service.partition(".")
            plain = message.replace("**", "").replace(f"[Open dashboard]({settings.public_url})", "")
            await ha.call_service(domain or "notify", service, {
                "title": title, "message": plain.strip(),
                "data": {"url": settings.public_url, "clickAction": settings.public_url},
            })
    except Exception as exc:  # noqa: BLE001
        log.warning("Sending notification failed: %s", exc)
