"""Which appliances ran today, on a 00:00-24:00 axis: data for the Lovelace timeline card.

Published as the attributes of sensor.hass_intel_energy_timeline (state = number of runs), so
the card reads it straight from Home Assistant without talking to this service.
"""

from __future__ import annotations

from datetime import datetime, timedelta, tzinfo

from .db import Database
from .learning import NONE_LABEL
from .nilm import UNKNOWN, Appliance, Signatures, energy_between

TIMELINE_ENTITY = "sensor.hass_intel_energy_timeline"
UNKNOWN_ICON = "mdi:help-circle-outline"
# Keyword (Swedish and English) -> mdi icon, first match wins
ICON_GUESSES = [
    (("handduk", "towel"), "mdi:heating-coil"),
    (("tvatt", "washer", "washing"), "mdi:washing-machine"),
    (("torktumlare", "dryer"), "mdi:tumble-dryer"),
    (("disk", "dish"), "mdi:dishwasher"),
    (("mikro", "micro"), "mdi:microwave"),
    (("kaffe", "coffee", "espresso"), "mdi:coffee-maker"),
    (("brodrost", "toast"), "mdi:toaster"),
    (("vattenkokare", "kettle"), "mdi:kettle"),
    (("induktion", "induction", "hall", "hob", "spis", "stove"), "mdi:stove"),
    (("angugn", "steam"), "mdi:pot-steam"),
    (("ugn", "oven"), "mdi:toaster-oven"),
    (("olje", "element", "radiator", "heater", "varme"), "mdi:radiator"),
    (("bastu", "sauna"), "mdi:hot-tub"),
    (("pump",), "mdi:pump"),
    (("laddare", "charger", "ev_"), "mdi:ev-station"),
]


def guess_icon(*names: str) -> str:
    text = " ".join(n.lower() for n in names if n)
    text = text.replace("å", "a").replace("ä", "a").replace("ö", "o")
    for keys, icon in ICON_GUESSES:
        if any(k in text for k in keys):
            return icon
    return "mdi:power-plug"


def appliance_icon(a: Appliance) -> str:
    return a.icon or guess_icon(a.id, a.name)


def _minutes(ts: float, midnight: float) -> float:
    return round(min(max(ts - midnight, 0), 86400) / 60, 1)


def day_timeline(db: Database, sig: Signatures, tz: tzinfo | None, now: float,
                 active: list | None = None, pending: dict | None = None) -> dict:
    """Runs per appliance for the day containing `now`.

    active: the disaggregator's running loads, shown as ongoing runs.
    pending: energy booked but not yet flushed to the database, {(day, key): kWh}.
    """
    local = datetime.fromtimestamp(now, tz)
    day = local.strftime("%Y-%m-%d")
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    next_midnight = (local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()

    daily = db.energy_day(day)
    for (d, key), kwh in (pending or {}).items():
        if d == day:
            daily[key] = daily.get(key, 0.0) + kwh

    runs: dict[str, list[dict]] = {}

    real = {a.id for a in sig.appliances if not a.learned}

    def add(aid: str, start: float, end: float, watts: float, kwh: float, prob: float, ongoing: bool,
            extra: dict | None = None) -> None:
        if end <= midnight or start >= next_midnight:
            return
        run = {"s": _minutes(start, midnight), "e": _minutes(end, midnight), "w": round(watts),
               "kwh": round(kwh, 3), "p": round(prob, 2), **(extra or {})}
        if ongoing:
            run["on"] = True
        runs.setdefault(aid if aid in real else UNKNOWN, []).append(run)

    events = db.energy_events(midnight, next_midnight, overlapping=True)
    labels = db.energy_labels(e["id"] for e in events)
    for e in events:
        end = e["end"] or e["start"]
        kwh = e.get("kwh")
        if kwh is None:  # rows from before 0.4.0 have no energy: step size x duration
            kwh = (e["power"] or 0) * (end - e["start"]) / 3_600_000
        best = e["best"] if e["best"] in real else UNKNOWN   # hidden "other" loads show as unknown
        extra = {"id": e["id"]}
        label = labels.get(e["id"])
        if label is not None:
            # the user's label wins: shown under that appliance, "was" keeps the model's pick
            extra["lbl"] = label
            if label != best and not (label == NONE_LABEL and best == UNKNOWN):
                extra["was"] = best
            best, prob = (UNKNOWN if label == NONE_LABEL else label), 1.0
        else:
            prob = e["best_prob"] or 0
        add(best, e["start"], end, e["power"] or 0, kwh, prob, False, extra)
    for load in active or []:
        best, p = load.best
        start = load.event.ts
        add(best, start, now, load.level, energy_between(load.level_history, start, now), p, True)

    appliances = []
    for a in sig.appliances:
        if a.learned:
            continue
        appliances.append({
            "id": a.id, "name": a.name, "icon": appliance_icon(a), "group": a.group,
            "kwh": round(daily.get(f"appliance:{a.id}", 0.0), 3),
            "runs": sorted(runs.get(a.id, []), key=lambda r: r["s"]),
        })
    appliances.append({
        "id": UNKNOWN, "name": "Okänd last", "icon": UNKNOWN_ICON, "group": None,
        "kwh": round(daily.get(f"appliance:{UNKNOWN}", 0.0), 3),
        "runs": sorted(runs.get(UNKNOWN, []), key=lambda r: r["s"]),
    })
    groups = {}
    for gid, name in sig.groups.items():
        members = [a for a in sig.appliances if a.group == gid]
        groups[gid] = {"name": name, "icon": guess_icon(gid, name, *(m.id for m in members))}
    return {
        "date": day, "updated": local.strftime("%H:%M"),
        "runs": sum(len(r) for r in runs.values()),
        "labelled": len(labels),
        "appliances": appliances, "groups": groups,
    }
