"""Generates a realistic synthetic event history so the system can be tried without HA.

The simulated household has habits the analyser should discover: a morning kitchen
routine triggered by motion, a TV-then-lamp evening habit, an automation that is
regularly overridden, a heater left on while away, a window opened while heating, a
flaky sensor and a low battery.
"""

from __future__ import annotations

import json
import random
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .db import Database

TZ = "Europe/Stockholm"

ENTITIES = [
    # entity_id, name, area, device_class, unit
    ("light.kitchen", "Kitchen ceiling", "Kitchen", None, None),
    ("binary_sensor.kitchen_motion", "Kitchen motion", "Kitchen", "motion", None),
    ("switch.coffee_maker", "Coffee maker", "Kitchen", "outlet", None),
    ("light.hallway", "Hallway light", "Hallway", None, None),
    ("binary_sensor.hallway_motion", "Hallway motion", "Hallway", "motion", None),
    ("binary_sensor.front_door", "Front door", "Hallway", "door", None),
    ("lock.front_door", "Front door lock", "Hallway", None, None),
    ("light.living_room", "Living room ceiling", "Living Room", None, None),
    ("light.living_room_lamp", "Reading lamp", "Living Room", None, None),
    ("media_player.living_room_tv", "Living room TV", "Living Room", "tv", None),
    ("climate.living_room", "Living room thermostat", "Living Room", None, None),
    ("binary_sensor.living_room_window", "Living room window", "Living Room", "window", None),
    ("light.bedroom_lamp", "Bedside lamp", "Bedroom", None, None),
    ("switch.office_heater", "Office heater", "Office", "outlet", None),
    ("light.porch", "Porch light", "Outside", None, None),
    ("person.alex", "Alex", None, None, None),
    ("person.sam", "Sam", None, None, None),
    ("sensor.house_power", "House power", None, "power", "W"),
    ("sensor.house_energy", "House energy", None, "energy", "kWh"),
    ("sensor.garage_temperature", "Garage temperature", "Garage", "temperature", "°C"),
    ("sensor.hallway_motion_battery", "Hallway motion battery", "Hallway", "battery", "%"),
    ("automation.living_room_lights_off", "Living room lights off at 22:30", None, None, None),
    ("automation.porch_light_at_sunset", "Porch light at sunset", None, None, None),
]

AUTOMATIONS = [
    {
        "entity_id": "automation.living_room_lights_off", "name": "Living room lights off at 22:30",
        "config_id": "1001", "state": "on",
        "config": {
            "alias": "Living room lights off at 22:30",
            "triggers": [{"trigger": "time", "at": "22:30:00"}],
            "actions": [{"action": "light.turn_off", "target": {"entity_id": "light.living_room"}}],
        },
    },
    {
        "entity_id": "automation.porch_light_at_sunset", "name": "Porch light at sunset",
        "config_id": "1002", "state": "on",
        "config": {
            "alias": "Porch light at sunset",
            "triggers": [{"trigger": "sun", "event": "sunset"}, {"trigger": "time", "at": "23:59:00"}],
            "actions": [{"action": "light.toggle", "target": {"entity_id": "light.porch"}}],
        },
    },
]

INITIAL = {
    "light.kitchen": "off", "binary_sensor.kitchen_motion": "off", "switch.coffee_maker": "off",
    "light.hallway": "off", "binary_sensor.hallway_motion": "off", "binary_sensor.front_door": "off",
    "lock.front_door": "unlocked", "light.living_room": "off", "light.living_room_lamp": "off",
    "media_player.living_room_tv": "off", "climate.living_room": "off",
    "binary_sensor.living_room_window": "off", "light.bedroom_lamp": "off",
    "switch.office_heater": "off", "light.porch": "off", "person.alex": "home", "person.sam": "home",
}


def simulate(db: Database, days: int = 21, seed: int = 7, end: datetime | None = None) -> int:
    rnd = random.Random(seed)
    tz = ZoneInfo(TZ)
    end = end or datetime.now(tz)
    first_day = (end - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    raw: list[tuple[float, str, str, str, str | None]] = []  # ts, entity, state, actor, automation

    def at(day: datetime, h: int, m: float, jitter: float = 0) -> float:
        return (day + timedelta(hours=h, minutes=m + rnd.uniform(-jitter, jitter))).timestamp()

    def ev(ts: float, eid: str, state: str, actor: str = "device", auto: str | None = None) -> None:
        if ts < end.timestamp():
            raw.append((ts, eid, state, actor, auto))

    ev(first_day.timestamp() + 3600, "climate.living_room", "heat", "user")

    for d in range(days + 1):
        day = first_day + timedelta(days=d)
        weekday = day.weekday() < 5
        # Morning
        wake = at(day, 6 if weekday else 8, 40 if weekday else 10, 12)
        ev(wake - 60, "binary_sensor.hallway_motion", "on")
        ev(wake + 120, "binary_sensor.hallway_motion", "off")
        if rnd.random() < 0.6:
            ev(wake - 50, "light.hallway", "on")
            ev(wake + 360, "light.hallway", "off")
        ev(wake, "binary_sensor.kitchen_motion", "on")
        ev(wake + 300, "binary_sensor.kitchen_motion", "off")
        if rnd.random() < 0.92:
            ev(wake + rnd.uniform(20, 60), "light.kitchen", "on")
        if weekday:
            ev(wake + 120, "switch.coffee_maker", "on", "user")
            ev(wake + 2400, "switch.coffee_maker", "off", "user")

        if weekday:
            heater = d % 4 == 0
            if heater:
                ev(at(day, 7, 0, 5), "switch.office_heater", "on", "user")
            alex_leave = at(day, 7, 50, 8)
            forgot = d % 6 == 3
            if not forgot:
                ev(alex_leave - 180, "light.kitchen", "off")
            ev(alex_leave - 60, "binary_sensor.front_door", "on")
            ev(alex_leave - 30, "binary_sensor.front_door", "off")
            ev(alex_leave + 120, "person.alex", "not_home")
            sam_leave = at(day, 8, 10, 10)
            ev(sam_leave - 60, "binary_sensor.front_door", "on")
            ev(sam_leave - 30, "binary_sensor.front_door", "off")
            ev(sam_leave, "lock.front_door", "locked", "user")
            ev(sam_leave + 120, "person.sam", "not_home")
            alex_back = at(day, 17, 15, 15)
            ev(alex_back - 60, "lock.front_door", "unlocked")
            ev(alex_back - 30, "binary_sensor.front_door", "on")
            ev(alex_back, "binary_sensor.front_door", "off")
            ev(alex_back, "person.alex", "home")
            if forgot:
                ev(alex_back + 300, "light.kitchen", "off")
            if heater:
                ev(alex_back + 1500, "switch.office_heater", "off", "user")
            sam_back = at(day, 17, 50, 15)
            ev(sam_back - 30, "binary_sensor.front_door", "on")
            ev(sam_back, "binary_sensor.front_door", "off")
            ev(sam_back, "person.sam", "home")
        else:
            ev(at(day, 9, 30, 20), "light.kitchen", "off")
            out = at(day, 12, 0, 60)
            for p in ("person.alex", "person.sam"):
                ev(out, p, "not_home")
                ev(out + rnd.uniform(5400, 9000), p, "home")
            ev(at(day, 10, 0, 5), "binary_sensor.living_room_window", "on")
            ev(at(day, 10, 45, 5), "binary_sensor.living_room_window", "off")

        # Evening
        ev(at(day, 18, 30, 20), "light.living_room", "on")
        tv = at(day, 19, 30, 20)
        ev(tv, "media_player.living_room_tv", "playing")
        if rnd.random() < 0.85:
            ev(tv + rnd.uniform(25, 70), "light.living_room_lamp", "on", "user")
        ev(at(day, 19, 5, 10), "light.porch", "on", "automation", "automation.porch_light_at_sunset")
        off_auto = at(day, 22, 30)
        ev(off_auto, "light.living_room", "off", "automation", "automation.living_room_lights_off")
        if d % 7 in (0, 2, 4, 5):
            ev(off_auto + rnd.uniform(120, 300), "light.living_room", "on")
            ev(at(day, 23, 5, 10), "light.living_room", "off")
        tv_off = at(day, 23, 0, 15)
        ev(tv_off, "media_player.living_room_tv", "off")
        ev(tv_off + 60, "light.living_room_lamp", "off", "user")
        ev(at(day, 23, 12, 8), "light.bedroom_lamp", "on")
        ev(at(day, 23, 35, 8), "light.bedroom_lamp", "off")
        ev(at(day, 23, 59), "light.porch", "off", "automation", "automation.porch_light_at_sunset")

        # Flaky garage sensor
        if d % 2:
            ev(at(day, 3, 0), "sensor.garage_temperature", "unavailable")
            ev(at(day, 3, 40), "sensor.garage_temperature", "6.5")

    raw.sort(key=lambda r: r[0])
    rows, state = [], dict(INITIAL)
    for ts, eid, new, actor, auto in raw:
        if state.get(eid) == new:
            continue
        ctx = uuid.uuid4().hex
        if actor == "automation":
            rows.append({
                "ts": ts - 0.05, "event_type": "automation_triggered", "entity_id": auto,
                "domain": "automation", "context_id": ctx, "parent_id": uuid.uuid4().hex,
                "data": json.dumps({"entity_id": auto, "name": dict((e[0], e[1]) for e in ENTITIES)[auto]}),
            })
        rows.append({
            "ts": ts, "event_type": "state_changed", "entity_id": eid, "domain": eid.split(".")[0],
            "old_state": state.get(eid), "new_state": new, "context_id": ctx,
            "user_id": "sim-user" if actor == "user" else None,
            "parent_id": uuid.uuid4().hex if actor == "automation" else None, "origin": "LOCAL",
        })
        state[eid] = new

    rows += _sensor_series(rnd, raw, first_day.timestamp(), end.timestamp())
    rows.sort(key=lambda r: r["ts"])
    n = db.insert_events(rows)

    final = {**state, "sensor.hallway_motion_battery": "12", "sensor.garage_temperature": "6.5",
             "automation.living_room_lights_off": "on", "automation.porch_light_at_sunset": "on"}
    db.upsert_entities(
        {"entity_id": eid, "name": name, "area": area, "device_class": dc, "unit": unit, "state": final.get(eid)}
        for eid, name, area, dc, unit in ENTITIES
    )
    db.replace_automations(AUTOMATIONS)
    db.set_meta("time_zone", TZ)
    return n


def _sensor_series(rnd: random.Random, raw, start: float, end: float) -> list[dict]:
    """Power every 5 minutes and cumulative energy every hour, consistent with device usage."""
    loads = {"switch.coffee_maker": 1100, "switch.office_heater": 1500, "media_player.living_room_tv": 120}
    on_values = {"on", "playing"}
    timeline = [(ts, eid, new) for ts, eid, new, _, _ in raw if eid in loads]
    active: dict[str, bool] = {}
    rows, i, kwh, prev = [], 0, 1520.0, None
    t = start
    while t < end:
        while i < len(timeline) and timeline[i][0] <= t:
            active[timeline[i][1]] = timeline[i][2] in on_values
            i += 1
        watts = 210 + rnd.uniform(-25, 25) + sum(w for e, w in loads.items() if active.get(e))
        value = f"{watts:.0f}"
        rows.append({"ts": t, "event_type": "state_changed", "entity_id": "sensor.house_power",
                     "domain": "sensor", "old_state": prev, "new_state": value, "origin": "LOCAL"})
        prev = value
        kwh += watts * 300 / 3600 / 1000
        if int(t) % 3600 < 300:
            rows.append({"ts": t + 1, "event_type": "state_changed", "entity_id": "sensor.house_energy",
                         "domain": "sensor", "new_state": f"{kwh:.2f}", "origin": "LOCAL"})
        t += 300
    return rows
