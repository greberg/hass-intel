"""Infers who caused state changes that arrive without an HA context.

Integrations that confirm state by polling (Modbus with `verify`, many cloud/MQTT/Zigbee
devices) report the new state in a fresh, context-less update. Without help such a change
looks like someone pressed a physical switch, even when an automation caused it.

For each context-less change of a controllable entity we look back a short window for:
  1. a recorded `call_service` event targeting the entity (carries the caller's context), or
  2. an automation run whose configured actions target the entity,
whose service is consistent with the new state (turn_on -> on, close_cover -> closed, ...).
The change then inherits that actor and context, so it's attributed to the automation.
"""

from __future__ import annotations

import bisect
import json
from collections import defaultdict
from typing import Iterable

ATTRIBUTION_WINDOW_S = 90

# Services whose resulting state we can predict; anything else (toggle, set_*) matches any state
_SERVICE_STATES = {
    "turn_on": lambda s: s != "off",
    "turn_off": lambda s: s == "off",
    "open_cover": lambda s: s in ("open", "opening"),
    "close_cover": lambda s: s in ("closed", "closing"),
    "open_valve": lambda s: s in ("open", "opening"),
    "close_valve": lambda s: s in ("closed", "closing"),
    "lock": lambda s: s in ("locked", "locking"),
    "unlock": lambda s: s in ("unlocked", "unlocking"),
    "media_play": lambda s: s == "playing",
    "media_pause": lambda s: s == "paused",
}


def service_matches(service: str | None, new_state: str) -> bool:
    check = _SERVICE_STATES.get((service or "").rsplit(".", 1)[-1])
    return check(new_state) if check else True


def _entity_list(value) -> list[str]:
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if "." in v]
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str) and "." in v]
    return []


def automation_targets(config: dict | None) -> list[tuple[str, str]]:
    """(entity_id, service) pairs an automation's actions act on, at any nesting depth.

    Handles current (`actions`/`action:`) and legacy (`action`/`service:`) syntax.
    """
    if not config:
        return []
    actions = config.get("actions") if "actions" in config else config.get("action")
    found: list[tuple[str, str]] = []

    def walk(node) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            service = node.get("action") if isinstance(node.get("action"), str) else node.get("service")
            if isinstance(service, str) and "." in service:
                entities = _entity_list(node.get("entity_id"))
                for key in ("target", "data"):
                    if isinstance(node.get(key), dict):
                        entities += _entity_list(node[key].get("entity_id"))
                found.extend((e, service) for e in entities)
            for value in node.values():
                if isinstance(value, (list, dict)):
                    walk(value)

    walk(actions)
    return found


def entity_automation_map(automations: Iterable[dict]) -> dict[str, list[str]]:
    """entity_id -> automations whose actions control it."""
    out: dict[str, list[str]] = defaultdict(list)
    for a in automations:
        for eid, _ in automation_targets(a.get("config")):
            if a["entity_id"] not in out[eid]:
                out[eid].append(a["entity_id"])
    return dict(out)


def call_service_candidates(rows: Iterable[dict]) -> list[dict]:
    """Recorded call_service events -> candidates {ts, entity_id, service, actor, context_id}."""
    out = []
    for r in rows:
        if not (r.get("parent_id") or r.get("user_id")):
            continue  # nothing to inherit
        data = json.loads(r["data"]) if r.get("data") else {}
        service = f"{data.get('domain')}.{data.get('service')}"
        for eid in data.get("entity_ids") or []:
            out.append({
                "ts": r["ts"], "entity_id": eid, "service": service, "context_id": r.get("context_id"),
                "actor": "automation" if r.get("parent_id") else "user", "source": "service_call",
            })
    return out


def automation_run_candidates(runs: Iterable[dict], automations: Iterable[dict]) -> list[dict]:
    targets = {a["entity_id"]: automation_targets(a.get("config")) for a in automations}
    out = []
    for run in runs:
        for eid, service in targets.get(run["entity_id"], []):
            out.append({
                "ts": run["ts"], "entity_id": eid, "service": service, "context_id": run["context_id"],
                "actor": "automation", "source": "automation_config",
            })
    return out


def attribute_changes(changes: list, candidates: list[dict], actionable: set[str],
                      ignored_states: set[str], window_s: int = ATTRIBUTION_WINDOW_S) -> int:
    """Re-attribute context-less ("device") changes in place. Returns how many were changed.

    A candidate only explains the first change of its entity after it, and service-call
    candidates win over automation-config ones when both fit.
    """
    by_entity: dict[str, list[dict]] = defaultdict(list)
    for c in candidates:
        by_entity[c["entity_id"]].append(c)
    for lst in by_entity.values():
        lst.sort(key=lambda c: c["ts"])
    times = {eid: [c["ts"] for c in lst] for eid, lst in by_entity.items()}

    last_change: dict[str, float] = {}
    attributed = 0
    for ch in changes:  # chronological
        prev = last_change.get(ch.entity_id, float("-inf"))
        last_change[ch.entity_id] = ch.ts
        if ch.actor != "device" or ch.domain not in actionable or ch.new in ignored_states:
            continue
        cands = by_entity.get(ch.entity_id)
        if not cands:
            continue
        lo = bisect.bisect_left(times[ch.entity_id], max(ch.ts - window_s, prev))
        hi = bisect.bisect_right(times[ch.entity_id], ch.ts)
        fitting = [c for c in cands[lo:hi] if service_matches(c["service"], ch.new)]
        if not fitting:
            continue
        best = max(fitting, key=lambda c: (c["source"] == "service_call", c["ts"]))
        ch.actor = best["actor"]
        ch.context_id = best["context_id"] or ch.context_id
        ch.inferred = True
        attributed += 1
    return attributed
