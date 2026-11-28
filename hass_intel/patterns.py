"""Local pattern mining over the event log.

Produces a compact "digest" of statistics (routines, repeated manual actions, sensor ->
action correlations, automations being overridden, waste, reliability, energy) which is
both shown on the dashboard and handed to Claude for interpretation.

Who caused a state change is derived from the HA event context:
  * parent_id set     -> "automation" (caused by an automation or script)
  * user_id set       -> "user" (app / dashboard / voice)
  * neither           -> "device" (physical switch, remote, or the device itself)
"user" and "device" together count as *manual* actions.
"""

from __future__ import annotations

import bisect
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from zoneinfo import ZoneInfo

from .attribution import (
    attribute_changes, automation_run_candidates, automation_targets, call_service_candidates,
    entity_automation_map,
)
from .cleanup import cleanup_for_digest, find_cleanup
from .db import Database
from .energy import energy_digest, load_signatures_safe

ACTIONABLE = {
    "light", "switch", "fan", "cover", "climate", "media_player", "lock", "input_boolean",
    "vacuum", "humidifier", "valve", "water_heater",
}
TRIGGER_DOMAINS = {
    "binary_sensor", "person", "device_tracker", "input_boolean", "input_select", "sun",
    "alarm_control_panel", "lock", "cover", "media_player", "light", "switch", "event", "climate",
}
IGNORED_TARGET_STATES = {
    "unavailable", "unknown", "", "opening", "closing", "buffering", "paused", "idle",
    "standby", "locking", "unlocking", "jammed",
}
ON_STATES = {"on", "playing", "open", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"}
ACTIVITY_SENSOR_CLASSES = {"motion", "occupancy", "presence", "door", "opening", "window"}
OPENING_CLASSES = {"window", "door", "opening", "garage_door"}
HEATING_STATES = {"heat", "heat_cool", "auto"}

DAY = 86400


@dataclass
class Change:
    ts: float
    entity_id: str
    domain: str
    old: str | None
    new: str
    actor: str
    context_id: str | None
    local: datetime
    inferred: bool = False  # actor inferred from a service call / automation run

    @property
    def manual(self) -> bool:
        return self.actor != "automation"


@dataclass
class Dataset:
    start: float
    end: float
    tz: tzinfo
    changes: list[Change]
    automation_runs: list[dict]
    entities: dict[str, dict]
    automations: list[dict]
    by_entity: dict[str, list[Change]] = field(default_factory=dict)
    controlled_by: dict[str, list[str]] = field(default_factory=dict)
    inferred_count: int = 0

    @property
    def days(self) -> float:
        return max((self.end - self.start) / DAY, 1.0)

    def name(self, entity_id: str) -> str:
        name = (self.entities.get(entity_id) or {}).get("name")
        if not name and entity_id.startswith("automation."):
            name = next((a["name"] for a in self.automations if a["entity_id"] == entity_id), None)
        return name or entity_id

    def area(self, entity_id: str) -> str | None:
        return (self.entities.get(entity_id) or {}).get("area")

    def device_class(self, entity_id: str) -> str | None:
        return (self.entities.get(entity_id) or {}).get("device_class")

    def unit(self, entity_id: str) -> str | None:
        return (self.entities.get(entity_id) or {}).get("unit")


def actor_of(row: dict) -> str:
    if row.get("parent_id"):
        return "automation"
    if row.get("user_id"):
        return "user"
    return "device"


def resolve_tz(db: Database, configured: str = "") -> tzinfo:
    name = configured or db.get_meta("time_zone")
    if name:
        try:
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001
            pass
    return datetime.now().astimezone().tzinfo


def load_dataset(db: Database, start: float, end: float, tz: tzinfo) -> Dataset:
    changes = []
    for r in db.state_changes(start, end):
        if not r["entity_id"] or r["new_state"] is None:
            continue
        changes.append(Change(
            ts=r["ts"], entity_id=r["entity_id"], domain=r["domain"] or r["entity_id"].split(".")[0],
            old=r["old_state"], new=r["new_state"], actor=actor_of(r), context_id=r["context_id"],
            local=datetime.fromtimestamp(r["ts"], tz),
        ))
    runs = []
    for r in db.events_of_type("automation_triggered", start, end):
        data = json.loads(r["data"]) if r["data"] else {}
        runs.append({
            "ts": r["ts"], "entity_id": r["entity_id"] or data.get("entity_id"),
            "name": data.get("name"), "context_id": r["context_id"],
        })
    automations = db.automations()
    # Context-less changes (polling integrations) may still have been caused by an automation
    candidates = call_service_candidates(db.events_of_type("call_service", start - 120, end))
    candidates += automation_run_candidates(runs, automations)
    inferred = attribute_changes(changes, candidates, ACTIONABLE, IGNORED_TARGET_STATES)
    ds = Dataset(start, end, tz, changes, runs, db.entities(), automations)
    ds.controlled_by = entity_automation_map(automations)
    ds.inferred_count = inferred
    by_entity: dict[str, list[Change]] = defaultdict(list)
    for c in changes:
        by_entity[c.entity_id].append(c)
    ds.by_entity = dict(by_entity)
    return ds


# -- helpers ------------------------------------------------------------------

def _mod(dt: datetime) -> int:
    return dt.hour * 60 + dt.minute


def _hhmm(minutes: float) -> str:
    m = int(round(minutes)) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _activity_day(dt: datetime):
    """Calendar day that starts at 04:00, so late nights belong to the previous day."""
    return datetime.fromtimestamp(dt.timestamp() - 4 * 3600, dt.tzinfo).date()


def _best_window(minutes: list[int], width: int = 60) -> tuple[int, list[int]]:
    """Densest circular time-of-day window. Returns (start_minute, indices inside)."""
    best_start, best_idx = 0, []
    for m in sorted(set(minutes)):
        idx = [i for i, x in enumerate(minutes) if (x - m) % 1440 < width]
        if len(idx) > len(best_idx):
            best_start, best_idx = m, idx
    return best_start, best_idx


def _intervals(ds: Dataset, entity_id: str) -> list[tuple[float, float, str]]:
    """State timeline of one entity clipped to the dataset window."""
    changes = ds.by_entity.get(entity_id, [])
    if not changes:
        return []
    out = []
    cur_state, cur_start = changes[0].old, ds.start
    for c in changes:
        if cur_state is not None and c.ts > cur_start:
            out.append((cur_start, c.ts, cur_state))
        cur_state, cur_start = c.new, c.ts
    if cur_state is not None:
        out.append((cur_start, ds.end, cur_state))
    return out


def _overlap(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> float:
    total = 0.0
    for s1, e1 in a:
        for s2, e2 in b:
            lo, hi = max(s1, s2), min(e1, e2)
            if hi > lo:
                total += hi - lo
    return total


def _manual_actions(ds: Dataset) -> list[Change]:
    return [
        c for c in ds.changes
        if c.domain in ACTIONABLE and c.manual and c.new not in IGNORED_TARGET_STATES
    ]


def _num(v) -> float | None:
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


# -- analyses -----------------------------------------------------------------

def overview(ds: Dataset) -> dict:
    domains = Counter(e["domain"] for e in ds.entities.values())
    areas = Counter(e["area"] for e in ds.entities.values() if e.get("area"))
    actionable = [c for c in ds.changes if c.domain in ACTIONABLE and c.new not in IGNORED_TARGET_STATES]
    actors = Counter(c.actor for c in actionable)
    return {
        "period_days": round(ds.days, 1),
        "first_event": datetime.fromtimestamp(ds.changes[0].ts, ds.tz).isoformat(timespec="minutes") if ds.changes else None,
        "state_changes": len(ds.changes),
        "automation_runs": len(ds.automation_runs),
        "entities_by_domain": dict(domains.most_common(20)),
        "areas": dict(areas.most_common()),
        "people": [e["entity_id"] for e in ds.entities.values() if e["domain"] == "person"],
        "device_actions_by_actor": dict(actors),
        "automation_actions_inferred": ds.inferred_count,
        "manual_share": round((actors["user"] + actors["device"]) / max(len(actionable), 1), 2),
    }


def manual_routines(ds: Dataset, min_days: int = 3) -> list[dict]:
    """Manual actions that happen at roughly the same time on many days."""
    groups: dict[tuple[str, str], list[Change]] = defaultdict(list)
    automated: Counter = Counter()
    for c in ds.changes:
        if c.domain in ACTIONABLE and c.new not in IGNORED_TARGET_STATES:
            if c.manual:
                groups[(c.entity_id, c.new)].append(c)
            else:
                automated[(c.entity_id, c.new)] += 1
    threshold = max(min_days, math.ceil(0.35 * ds.days))
    out = []
    for (eid, state), items in groups.items():
        if len(items) < min_days:
            continue
        minutes = [_mod(c.local) for c in items]
        start, idx = _best_window(minutes)
        inside = [items[i] for i in idx]
        days = {c.local.date() for c in inside}
        if len(days) < threshold:
            continue
        rel = sorted((minutes[i] - start) % 1440 for i in idx)
        weekday = sum(1 for c in inside if c.local.weekday() < 5)
        out.append({
            "entity_id": eid, "name": ds.name(eid), "area": ds.area(eid), "state": state,
            "typical_time": _hhmm(start + statistics.median(rel)),
            "window": f"{_hhmm(start + rel[0])}-{_hhmm(start + rel[-1])}",
            "days_matched": len(days), "days_observed": round(ds.days),
            "weekday_share": round(weekday / len(inside), 2),
            "manual_count": len(items), "automated_count": automated[(eid, state)],
            "automations_controlling": ds.controlled_by.get(eid, []),
        })
    out.sort(key=lambda r: (-r["days_matched"], r["typical_time"]))
    return out[:25]


def precursors(ds: Dataset, window_s: int = 180, min_days: int = 3) -> list[dict]:
    """Things that reliably happen just *before* a manual action (automation triggers)."""
    manual = _manual_actions(ds)
    triggers = [
        c for c in ds.changes
        if c.domain in TRIGGER_DOMAINS and c.new not in IGNORED_TARGET_STATES
    ]
    trig_ts = [t.ts for t in triggers]
    count_a = Counter((t.entity_id, t.new) for t in triggers)
    count_b = Counter((b.entity_id, b.new) for b in manual)
    pair_days: dict[tuple, set] = defaultdict(set)
    pair_delays: dict[tuple, list[float]] = defaultdict(list)
    for b in manual:
        lo = bisect.bisect_left(trig_ts, b.ts - window_s)
        hi = bisect.bisect_left(trig_ts, b.ts)
        seen = set()
        for a in triggers[lo:hi]:
            if a.entity_id == b.entity_id:
                continue
            key = (a.entity_id, a.new, b.entity_id, b.new)
            if key in seen:
                continue
            seen.add(key)
            pair_days[key].add(b.local.date())
            pair_delays[key].append(b.ts - a.ts)
    out = []
    for key, days in pair_days.items():
        a_eid, a_state, b_eid, b_state = key
        n = len(pair_delays[key])
        if len(days) < min_days:
            continue
        p_b = n / count_b[(b_eid, b_state)]   # share of the actions preceded by the trigger
        p_a = n / count_a[(a_eid, a_state)]   # share of triggers followed by the action
        delay = statistics.median(pair_delays[key])
        a_domain = a_eid.split(".")[0]
        if p_b < 0.4 or p_a < 0.2:
            continue
        if delay < 3 and a_domain in ACTIONABLE:
            continue  # same physical device / group reporting twice
        out.append({
            "trigger": a_eid, "trigger_name": ds.name(a_eid), "trigger_state": a_state,
            "trigger_class": ds.device_class(a_eid),
            "action": b_eid, "action_name": ds.name(b_eid), "action_state": b_state,
            "area": ds.area(b_eid), "occurrences": n, "days": len(days),
            "share_of_actions_preceded": round(p_b, 2), "share_of_triggers_followed": round(p_a, 2),
            "median_delay_s": round(delay),
            "automations_controlling": ds.controlled_by.get(b_eid, []),
        })
    # Keep the strongest few triggers per action
    out.sort(key=lambda r: -(r["share_of_actions_preceded"] * r["share_of_triggers_followed"] * r["days"]))
    per_action: Counter = Counter()
    result = []
    for r in out:
        k = (r["action"], r["action_state"])
        if per_action[k] < 2:
            per_action[k] += 1
            result.append(r)
    return result[:25]


def automation_overrides(ds: Dataset, window_s: int = 900) -> list[dict]:
    """Automations whose result someone manually reverses shortly after."""
    ctx_to_auto = {r["context_id"]: r["entity_id"] for r in ds.automation_runs if r["context_id"]}
    stats: dict[tuple, list[float]] = defaultdict(list)
    for eid, timeline in ds.by_entity.items():
        if eid.split(".")[0] not in ACTIONABLE:
            continue
        for i, c in enumerate(timeline[:-1]):
            if c.actor != "automation" or c.new in IGNORED_TARGET_STATES:
                continue
            nxt = timeline[i + 1]
            if (
                nxt.manual and nxt.ts - c.ts <= window_s and nxt.new != c.new
                and nxt.new not in IGNORED_TARGET_STATES
            ):
                auto = ctx_to_auto.get(c.context_id, "unknown")
                stats[(auto, eid, c.new, nxt.new)].append(nxt.ts - c.ts)
    out = []
    for (auto, eid, set_state, reverted_to), delays in stats.items():
        if len(delays) < 2:
            continue
        runs = sum(
            1 for c in ds.by_entity[eid]
            if c.actor == "automation" and c.new == set_state
            and ctx_to_auto.get(c.context_id, "unknown") == auto
        )
        out.append({
            "automation": auto, "automation_name": ds.name(auto) if auto != "unknown" else "unknown",
            "entity_id": eid, "name": ds.name(eid), "automation_set": set_state,
            "user_changed_to": reverted_to, "overrides": len(delays), "automation_actions": runs,
            "median_minutes_until_override": round(statistics.median(delays) / 60, 1),
        })
    out.sort(key=lambda r: -r["overrides"])
    return out[:15]


FAILED_EXECUTIONS = {"error", "aborted", "timeout"}


def automation_activity(ds: Dataset, traces: list[dict] | None = None) -> dict:
    """Every automation with what it controls, what it changed, how often it ran and failed."""
    runs = Counter(r["entity_id"] for r in ds.automation_runs if r["entity_id"])
    last_run = {r["entity_id"]: r["ts"] for r in ds.automation_runs if r["entity_id"]}
    ctx_to_auto = {r["context_id"]: r["entity_id"] for r in ds.automation_runs if r["context_id"]}
    changed: dict[str, Counter] = defaultdict(Counter)
    for c in ds.changes:
        if c.actor == "automation" and c.context_id in ctx_to_auto:
            changed[ctx_to_auto[c.context_id]][c.entity_id] += 1
    by_auto: dict[str, list[dict]] = defaultdict(list)
    for t in traces or []:
        by_auto[t["automation"]].append(t)

    def local(ts):
        return datetime.fromtimestamp(ts, ds.tz).isoformat(timespec="minutes") if ts else None

    existing = []
    known = {a["entity_id"]: a for a in ds.automations}
    for eid in list(known) + [e for e in runs if e not in known]:
        a = known.get(eid) or {"entity_id": eid, "name": ds.name(eid), "state": "on", "config": None}
        cfg = a.get("config") or {}
        tr = by_auto.get(eid, [])
        failed = [t for t in tr if t.get("error") or t.get("execution") in FAILED_EXECUTIONS]
        last = max([last_run.get(eid) or 0] + [t["ts"] for t in tr]) or None
        targets = sorted({e for e, _ in automation_targets(cfg)})
        existing.append({
            "entity_id": eid, "name": a["name"], "enabled": a["state"] == "on",
            "runs_in_period": runs.get(eid, 0),
            "last_run": local(last),
            "targets": [{"entity_id": e, "name": ds.name(e)} for e in targets],
            "changed_entities": [
                {"entity_id": e, "name": ds.name(e), "times": n} for e, n in changed[eid].most_common(10)
            ],
            "blocked_by_conditions": sum(1 for t in tr if t.get("execution") == "failed_conditions"),
            "failed_runs": len(failed),
            "last_error": failed[-1].get("error") or failed[-1].get("execution") if failed else None,
            "last_error_at": local(failed[-1]["ts"]) if failed else None,
            "triggers": _shorten(cfg.get("triggers") or cfg.get("trigger")),
            "conditions": _shorten(cfg.get("conditions") or cfg.get("condition")),
            "actions": _shorten(cfg.get("actions") or cfg.get("action")),
        })
    existing.sort(key=lambda e: (-e["failed_runs"], -e["runs_in_period"], e["name"] or ""))
    return {
        "existing": existing[:120],
        "never_ran_in_period": [e["entity_id"] for e in existing if e["enabled"] and not e["runs_in_period"]],
        "failing": [
            {"automation": e["entity_id"], "name": e["name"], "failed_runs": e["failed_runs"],
             "last_error": e["last_error"]}
            for e in existing if e["failed_runs"]
        ],
        "most_active": [{"automation": k, "runs": v} for k, v in runs.most_common(10)],
    }


_ENTITY_RE = re.compile(r"\b[a-z_]+\.[a-z0-9_]+\b")


def ha_errors(ds: Dataset, entries: list[dict], limit: int = 20) -> list[dict]:
    """HA error-log entries, linked to the entities and automations they mention."""
    names = {a["name"]: a["entity_id"] for a in ds.automations if a.get("name") and len(a["name"]) > 5}
    out = []
    for e in entries:
        if e.get("level") not in ("CRITICAL", "ERROR", "WARNING"):
            continue
        text = f"{e.get('message') or ''} {e.get('exception') or ''}"
        related = sorted({m for m in _ENTITY_RE.findall(text) if m in ds.entities})
        related += [eid for name, eid in names.items() if name in text and eid not in related]
        out.append({
            "level": e["level"], "logger": e.get("logger"),
            "message": (e.get("message") or "")[:300],
            "count": e.get("count") or 1,
            "last_seen": datetime.fromtimestamp(e["last_ts"], ds.tz).isoformat(timespec="minutes") if e.get("last_ts") else None,
            "source": e.get("source"),
            "related": [{"entity_id": r, "name": ds.name(r)} for r in related[:5]],
        })
    return out[:limit]


def _shorten(obj, limit: int = 300) -> str | None:
    if not obj:
        return None
    s = json.dumps(obj, separators=(",", ":"), default=str)
    return s if len(s) <= limit else s[: limit - 3] + "..."


def _away_periods(ds: Dataset) -> list[tuple[float, float]] | None:
    """Time ranges when every person entity was away from home."""
    people = [e for e in ds.entities if e.startswith("person.")]
    if not people:
        return None
    timelines = {p: _intervals(ds, p) for p in people}
    if not any(timelines.values()):
        return None
    points = sorted({ds.start, ds.end, *(s for t in timelines.values() for s, _, _ in t)})

    def state_at(p: str, ts: float) -> str | None:
        for s, e, st in timelines[p]:
            if s <= ts < e:
                return st
        return (ds.entities.get(p) or {}).get("state")

    out: list[tuple[float, float]] = []
    for s, e in zip(points, points[1:]):
        if all(state_at(p, s) not in (None, "home") for p in people):
            if out and out[-1][1] == s:
                out[-1] = (out[-1][0], e)
            else:
                out.append((s, e))
    return out


def left_on(ds: Dataset) -> list[dict]:
    """Lights/plugs/media running while nobody is home or through the night."""
    away = _away_periods(ds) or []
    out = []
    for eid in ds.by_entity:
        domain = eid.split(".")[0]
        if domain not in ("light", "switch", "media_player", "fan"):
            continue
        on = [(s, e) for s, e, st in _intervals(ds, eid) if st in ON_STATES]
        if not on:
            continue
        on_time = sum(e - s for s, e in on)
        if on_time > 0.9 * (ds.end - ds.start):
            continue  # always-on device (fridge plug, router...)
        away_s = _overlap(on, away) if away else 0.0
        nights = set()
        for s, e in on:
            d = datetime.fromtimestamp(s, ds.tz)
            night = d.replace(hour=3, minute=0, second=0, microsecond=0)
            if night.timestamp() < s:
                night = datetime.fromtimestamp(night.timestamp() + DAY, ds.tz)
            if night.timestamp() < e:
                nights.add(night.date())
        if away_s < 1800 and not nights:
            continue
        out.append({
            "entity_id": eid, "name": ds.name(eid), "area": ds.area(eid),
            "hours_on_while_away": round(away_s / 3600, 1),
            "nights_on_at_3am": len(nights),
            "longest_on_hours": round(max(e - s for s, e in on) / 3600, 1),
        })
    out.sort(key=lambda r: -(r["hours_on_while_away"] + r["nights_on_at_3am"] * 3))
    return out[:15]


def presence(ds: Dataset) -> list[dict]:
    out = []
    for eid, timeline in ds.by_entity.items():
        if not eid.startswith("person."):
            continue
        leaves = [c for c in timeline if c.old == "home" and c.new not in ("home",) + tuple(IGNORED_TARGET_STATES)]
        arrives = [c for c in timeline if c.new == "home" and c.old not in (None, "home")]

        def typical(items: list[Change], weekday: bool) -> str | None:
            mins = [_mod(c.local) for c in items if (c.local.weekday() < 5) == weekday]
            return _hhmm(statistics.median(mins)) if len(mins) >= 2 else None

        out.append({
            "person": eid, "name": ds.name(eid),
            "departures": len(leaves), "arrivals": len(arrives),
            "typical_departure_weekday": typical(leaves, True),
            "typical_arrival_weekday": typical(arrives, True),
            "typical_departure_weekend": typical(leaves, False),
            "typical_arrival_weekend": typical(arrives, False),
        })
    return out


def activity_profile(ds: Dataset) -> dict:
    """When the household is active: hourly profile, per-area activity, wake/sleep times."""
    signals = []
    for c in ds.changes:
        if c.domain in ACTIONABLE and c.manual and c.new not in IGNORED_TARGET_STATES:
            signals.append(c)
        elif c.domain == "binary_sensor" and c.new == "on" and ds.device_class(c.entity_id) in ACTIVITY_SENSOR_CLASSES:
            signals.append(c)
    hourly = [0] * 24
    areas: dict[str, list[int]] = defaultdict(lambda: [0] * 24)
    per_day: dict = defaultdict(list)
    for c in signals:
        hourly[c.local.hour] += 1
        area = ds.area(c.entity_id)
        if area:
            areas[area][c.local.hour] += 1
        per_day[_activity_day(c.local)].append(c.local)
    first_wd, first_we, last_wd, last_we = [], [], [], []
    for day, times in per_day.items():
        if len(times) < 5:
            continue
        first = min(times)
        last = max(times)
        last_m = _mod(last) + (1440 if last.date() > day else 0)
        (first_wd if day.weekday() < 5 else first_we).append(_mod(first))
        (last_wd if day.weekday() < 5 else last_we).append(last_m)

    def med(xs):
        return _hhmm(statistics.median(xs)) if xs else None

    return {
        "avg_signals_per_hour": [round(h / ds.days, 1) for h in hourly],
        "areas": sorted(
            (
                {"area": a, "signals": sum(h), "peak_hour": max(range(24), key=lambda i: h[i])}
                for a, h in areas.items()
            ),
            key=lambda r: -r["signals"],
        )[:20],
        "typical_first_activity": {"weekday": med(first_wd), "weekend": med(first_we)},
        "typical_last_activity": {"weekday": med(last_wd), "weekend": med(last_we)},
    }


def reliability(ds: Dataset) -> dict:
    flaky = []
    for eid, timeline in ds.by_entity.items():
        drops = sum(1 for c in timeline if c.new in ("unavailable", "unknown") and c.old not in ("unavailable", "unknown", None))
        if not drops:
            continue
        down = sum(e - s for s, e, st in _intervals(ds, eid) if st in ("unavailable", "unknown"))
        if drops >= 3 or down >= 3600:
            flaky.append({
                "entity_id": eid, "name": ds.name(eid), "area": ds.area(eid),
                "times_unavailable": drops, "hours_unavailable": round(down / 3600, 1),
            })
    flaky.sort(key=lambda r: -(r["times_unavailable"] + r["hours_unavailable"]))
    batteries = []
    for eid, e in ds.entities.items():
        if e.get("device_class") == "battery" and e["domain"] == "sensor":
            level = _num(e.get("state"))
            if level is not None and level <= 25:
                batteries.append({"entity_id": eid, "name": e["name"], "level": level})
    batteries.sort(key=lambda r: r["level"])
    unavailable_now = [
        eid for eid, e in ds.entities.items()
        if e.get("state") == "unavailable" and e["domain"] in ACTIONABLE | {"sensor", "binary_sensor"}
    ]
    return {
        "flaky_entities": flaky[:15],
        "low_batteries": batteries[:20],
        "currently_unavailable": unavailable_now[:30],
        "currently_unavailable_count": len(unavailable_now),
    }


def energy(ds: Dataset) -> dict:
    power, meters = [], []
    for eid, timeline in ds.by_entity.items():
        if not eid.startswith("sensor."):
            continue
        unit = (ds.unit(eid) or "").strip()
        if unit in ("W", "kW"):
            factor = 1000.0 if unit == "kW" else 1.0
            ivs = [(s, e, _num(st)) for s, e, st in _intervals(ds, eid)]
            ivs = [(s, e, v * factor) for s, e, v in ivs if v is not None]
            dur = sum(e - s for s, e, _ in ivs)
            if dur < 3600:
                continue
            avg = sum((e - s) * v for s, e, v in ivs) / dur
            values = sorted(v for _, _, v in ivs)
            power.append({
                "entity_id": eid, "name": ds.name(eid), "area": ds.area(eid),
                "avg_w": round(avg), "baseline_w_p10": round(values[len(values) // 10]),
                "max_w": round(values[-1]), "est_kwh_per_day": round(avg * 24 / 1000, 2),
            })
        elif unit in ("kWh", "Wh"):
            factor = 0.001 if unit == "Wh" else 1.0
            vals = [_num(c.new) for c in timeline]
            vals = [v for v in vals if v is not None]
            used = sum(b - a for a, b in zip(vals, vals[1:]) if b > a) * factor
            if used > 0:
                meters.append({
                    "entity_id": eid, "name": ds.name(eid),
                    "kwh_in_period": round(used, 1), "kwh_per_day": round(used / ds.days, 2),
                })
    power.sort(key=lambda r: -r["avg_w"])
    meters.sort(key=lambda r: -r["kwh_in_period"])
    return {"power_sensors": power[:15], "energy_meters": meters[:15]}


def comfort(ds: Dataset) -> list[dict]:
    """Windows/doors open while heating runs in the same area."""
    climates_by_area: dict[str, list[str]] = defaultdict(list)
    for eid, e in ds.entities.items():
        if e["domain"] == "climate" and e.get("area"):
            climates_by_area[e["area"]].append(eid)
    out = []
    for eid, e in ds.entities.items():
        if e["domain"] != "binary_sensor" or e.get("device_class") not in OPENING_CLASSES:
            continue
        area = e.get("area")
        if not area or area not in climates_by_area:
            continue
        open_ivs = [(s, en) for s, en, st in _intervals(ds, eid) if st == "on" and en - s >= 900]
        if not open_ivs:
            continue
        for clim in climates_by_area[area]:
            heat_ivs = [(s, en) for s, en, st in _intervals(ds, clim) if st in HEATING_STATES]
            if not heat_ivs and (ds.entities.get(clim) or {}).get("state") in HEATING_STATES:
                heat_ivs = [(ds.start, ds.end)]
            overlap = _overlap(open_ivs, heat_ivs)
            if overlap >= 900:
                out.append({
                    "opening": eid, "opening_name": e["name"], "climate": clim, "area": area,
                    "times_open_15min_plus": len(open_ivs), "hours_open_while_heating": round(overlap / 3600, 1),
                })
    return out


def build_digest(db: Database, start: float, end: float, tz: tzinfo, ignore: list[str] | None = None,
                 energy_signatures: str | None = None) -> dict:
    ds = load_dataset(db, start, end, tz)
    previous = db.proposals(since=end - 60 * DAY)
    routines, precs = manual_routines(ds), precursors(ds)
    automations = automation_activity(ds, db.traces(start, end))
    # Automations touching entities in the patterns are listed first and flagged, so trimming
    # for small context windows keeps them
    relevant = {a for r in routines + precs for a in r["automations_controlling"]}
    for a in automations["existing"]:
        a["relevant"] = a["entity_id"] in relevant
    automations["existing"].sort(key=lambda a: not a["relevant"])
    return {
        "generated_at": datetime.fromtimestamp(end, tz).isoformat(timespec="minutes"),
        "timezone": str(tz),
        "overview": overview(ds),
        "manual_routines": routines,
        "precursors": precs,
        "automation_overrides": automation_overrides(ds),
        "automations": automations,
        "left_on": left_on(ds),
        "presence": presence(ds),
        "activity": activity_profile(ds),
        "comfort": comfort(ds),
        "energy": energy(ds),
        "reliability": reliability(ds),
        "ha_errors": ha_errors(ds, db.log_entries(start)),
        "cleanup": cleanup_for_digest(find_cleanup(db, start, end, ignore)),
        "energy_model": energy_digest(db, start, end, tz, load_signatures_safe(energy_signatures or "")),
        "previous_proposals": [
            {"title": p["title"], "status": p["status"], "entities": p["entities"]} for p in previous[:60]
        ],
    }
