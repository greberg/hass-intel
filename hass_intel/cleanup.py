"""Finds entities and devices that can be removed, disabled or excluded from the recorder.

Categories (an entity gets the first one that applies):
  orphaned  HA restored the state from its registry but no integration provides it anymore
  dead      unavailable/unknown for the whole observation period
  unused    no state change during the observation period and not referenced anywhere
            (automations, scripts, scenes, groups, dashboards, energy dashboard)
  noisy     very frequent state writes and not referenced: bloats HA's recorder database
"""

from __future__ import annotations

import fnmatch
import time
from collections import Counter, defaultdict

from .db import Database

DAY = 86400
MIN_OBSERVATION_DAYS = 7
NOISY_UPDATES_PER_DAY = 500  # ~ every 3 minutes
BAD_STATES = {"unavailable", "unknown"}
# Domains whose entities legitimately sit still or are used outside HA's configs
UNUSED_EXEMPT_DOMAINS = {
    "automation", "script", "scene", "zone", "sun", "person", "update", "tts", "stt",
    "conversation", "wake_word", "camera", "image", "notify", "assist_satellite", "ai_task",
}


def _item(e: dict, **extra) -> dict:
    return {
        "entity_id": e["entity_id"], "name": e.get("name") or e["entity_id"],
        "platform": e.get("platform"), "device": e.get("device"), "area": e.get("area"),
        "category": e.get("entity_category"), "state": e.get("state"), **extra,
    }


def find_cleanup(db: Database, start: float, end: float, ignore: list[str] | None = None) -> dict:
    entities = db.entities()
    refs = db.refs()
    first = db.first_event_ts() or end
    obs_start = max(start, first)
    observed_days = max((end - obs_start) / DAY, 0.0)
    changed = db.changed_entities(obs_start, end)
    valid = db.entities_with_valid_state(obs_start, end)
    since_day = time.strftime("%Y-%m-%d", time.gmtime(obs_start))
    rates = db.update_rates(since_day)
    counted_days = db.counted_days(since_day)
    ignore = ignore or []

    orphaned, dead, unused, noisy = [], [], [], []
    disabled = Counter()
    for eid, e in sorted(entities.items()):
        if e.get("disabled_by"):
            disabled[e["disabled_by"]] += 1
            continue
        if not e.get("in_states", 1):
            continue
        state = e.get("state")
        rate = rates.get(eid)
        per_day = rate["updates"] / max(rate["days"], 1) if rate else 0.0
        if e.get("restored"):
            orphaned.append(_item(e, referenced_by=refs.get(eid, [])))
            continue
        if state in BAD_STATES and eid not in valid and observed_days >= 1:
            since = min(e.get("last_changed") or first, first)
            dead.append(_item(e, unavailable_days=round((end - since) / DAY, 1),
                               referenced_by=refs.get(eid, [])))
            continue
        if eid in refs:
            continue
        if per_day >= NOISY_UPDATES_PER_DAY:
            noisy.append(_item(e, updates_per_day=round(per_day)))
            continue
        domain = eid.split(".", 1)[0]
        if domain in UNUSED_EXEMPT_DOMAINS or eid in changed or per_day > 0:
            continue
        if not counted_days and any(fnmatch.fnmatch(eid, p) for p in ignore):
            continue  # ignored entities have no stored history to judge by
        since = min(e.get("last_changed") or first, first)
        unused.append(_item(e, unchanged_days=round((end - since) / DAY, 1)))

    # Devices whose every enabled entity is orphaned or dead
    gone = {i["entity_id"] for i in orphaned + dead}
    per_device: dict[tuple, list[str]] = defaultdict(list)
    for eid, e in entities.items():
        if e.get("device") and not e.get("disabled_by") and e.get("in_states", 1):
            per_device[(e["device"], e.get("platform"))].append(eid)
    dead_devices = [
        {"device": dev, "platform": platform, "entities": len(eids)}
        for (dev, platform), eids in sorted(per_device.items(), key=lambda kv: kv[0][0] or "")
        if eids and all(x in gone for x in eids)
    ]

    unused.sort(key=lambda i: (i["platform"] or "", i["device"] or "", i["entity_id"]))
    dead.sort(key=lambda i: -i["unavailable_days"])
    noisy.sort(key=lambda i: -i["updates_per_day"])
    enabled = sum(1 for e in entities.values() if not e.get("disabled_by"))
    return {
        "summary": {
            "entities": len(entities), "enabled": enabled, "disabled": sum(disabled.values()),
            "disabled_by": dict(disabled),
            "hidden": sum(1 for e in entities.values() if e.get("hidden_by")),
            "orphaned": len(orphaned), "dead": len(dead), "unused": len(unused), "noisy": len(noisy),
            "dead_devices": len(dead_devices),
            "observed_days": round(observed_days, 1),
            "update_counting_days": counted_days,
            "preliminary": observed_days < MIN_OBSERVATION_DAYS,
            "unreadable_configs": int(db.get_meta("refs_unreadable", "0") or 0),
        },
        "unused_by_platform": [
            {"platform": p or "unknown", "unused": n}
            for p, n in Counter(i["platform"] for i in unused).most_common(15)
        ],
        "orphaned": orphaned,
        "dead": dead,
        "dead_devices": dead_devices,
        "unused": unused,
        "noisy": noisy,
    }


def cleanup_for_digest(full: dict, per_list: int = 10) -> dict:
    """Compact version for the LLM: counts plus the first few of each list."""
    def slim(items, keys):
        return [{k: i.get(k) for k in keys if i.get(k) is not None} for i in items[:per_list]]

    base = ("entity_id", "name", "platform", "device")
    return {
        "summary": full["summary"],
        "unused_by_platform": full["unused_by_platform"][:8],
        "orphaned": slim(full["orphaned"], base),
        "dead": slim(full["dead"], base + ("unavailable_days",)),
        "dead_devices": full["dead_devices"][:per_list],
        "unused": slim(full["unused"], base + ("category", "unchanged_days")),
        "noisy": slim(full["noisy"], base + ("updates_per_day",)),
    }
