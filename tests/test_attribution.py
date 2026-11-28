import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import yaml

from hass_intel.attribution import automation_targets, entity_automation_map, service_matches
from hass_intel.collector import EventNormalizer
from hass_intel.db import Database
from hass_intel.patterns import build_digest

TZ = ZoneInfo("Europe/Stockholm")

# The user's automations, legacy syntax, as returned by HA's config API
USER_AUTOMATIONS = yaml.safe_load("""
- alias: Set extra air during night
  trigger: {platform: time, at: "00:00:00"}
  condition:
    condition: or
    conditions:
    - {condition: state, entity_id: person.peter, state: home}
    - {condition: state, entity_id: person.weronica, state: home}
  action:
  - service: switch.turn_on
    entity_id: switch.modbus_extra_luft
  mode: single
- alias: Set normal air after night triggered by alarm
  trigger: {platform: state, entity_id: alarm_control_panel.ha_alarm, from: armed_home}
  condition:
  - {condition: state, entity_id: switch.modbus_extra_luft, state: 'on'}
  action:
  - service: switch.turn_off
    entity_id: switch.modbus_extra_luft
  mode: single
- alias: Set normal air after night
  trigger: {platform: time, at: "08:00:00"}
  condition:
  - {condition: state, entity_id: switch.modbus_extra_luft, state: 'on'}
  action:
  - service: switch.turn_off
    entity_id: switch.modbus_extra_luft
  mode: single
""")
AUTO_IDS = [
    "automation.set_extra_air_during_night",
    "automation.set_normal_air_after_night_triggered_by_alarm",
    "automation.set_normal_air_after_night",
]
FAN = "switch.modbus_extra_luft"


def test_targets_from_legacy_and_modern_syntax():
    assert automation_targets(USER_AUTOMATIONS[0]) == [(FAN, "switch.turn_on")]
    assert automation_targets(USER_AUTOMATIONS[1]) == [(FAN, "switch.turn_off")]
    modern = {"actions": [{"choose": [{"conditions": [], "sequence": [
        {"action": "light.turn_on", "target": {"entity_id": ["light.a", "light.b"]}},
    ]}]}, {"action": "cover.close_cover", "data": {"entity_id": "cover.c"}}]}
    assert automation_targets(modern) == [
        ("light.a", "light.turn_on"), ("light.b", "light.turn_on"), ("cover.c", "cover.close_cover"),
    ]
    # conditions referencing entities are not targets
    assert all(e != "person.peter" for e, _ in automation_targets(USER_AUTOMATIONS[0]))


def test_service_matches():
    assert service_matches("switch.turn_on", "on") and not service_matches("switch.turn_on", "off")
    assert service_matches("cover.close_cover", "closed") and not service_matches("cover.close_cover", "open")
    assert service_matches("light.toggle", "off")  # unpredictable -> accept


def _seed(db: Database, days: int, end: datetime):
    rows = []
    state = "off"

    def change(ts, new, **ctx):
        nonlocal state
        rows.append({"ts": ts, "event_type": "state_changed", "entity_id": FAN, "domain": "switch",
                     "old_state": state, "new_state": new, "context_id": f"poll-{ts}", **ctx})
        state = new

    def run(ts, auto):
        rows.append({"ts": ts, "event_type": "automation_triggered", "entity_id": auto, "domain": "automation",
                     "context_id": f"run-{auto}-{ts}", "parent_id": "trigger",
                     "data": json.dumps({"entity_id": auto})})

    for d in range(days):
        day = (end - timedelta(days=days - d)).replace(hour=0, minute=0, second=0, microsecond=0)
        midnight = day.timestamp()
        run(midnight, AUTO_IDS[0])
        change(midnight + 20, "on")            # Modbus poll confirms ~20 s later, no context
        disarm = midnight + 7 * 3600 + 600 + d * 30
        run(disarm, AUTO_IDS[1])
        change(disarm + 12, "off")
        if d % 2 == 0:                         # real manual use in the evening
            change(midnight + 18 * 3600 + d * 60, "on")
            change(midnight + 19 * 3600, "off")
    db.insert_events(rows)
    db.upsert_entities([{"entity_id": FAN, "name": "Extra luft", "area": "Hall", "state": state}])
    db.replace_automations([
        {"entity_id": eid, "name": cfg["alias"], "config_id": str(i), "state": "on", "config": cfg}
        for i, (eid, cfg) in enumerate(zip(AUTO_IDS, USER_AUTOMATIONS))
    ])


def test_polled_changes_attributed_to_automations():
    db = Database(":memory:")
    end = datetime(2026, 10, 2, 12, 0, tzinfo=TZ)
    _seed(db, 14, end)
    digest = build_digest(db, end.timestamp() - 14 * 86400, end.timestamp(), TZ)

    # 2 automated changes/day; the first seeded day starts before the 14-day window -> 13 days
    assert digest["overview"]["automation_actions_inferred"] == 26
    routines = {(r["entity_id"], r["state"], r["typical_time"][:2]) for r in digest["manual_routines"]}
    assert (FAN, "on", "00") not in routines        # the midnight automation is no longer "manual"
    assert (FAN, "off", "07") not in routines
    evening = [r for r in digest["manual_routines"] if r["entity_id"] == FAN and r["typical_time"].startswith("18")]
    assert evening and set(evening[0]["automations_controlling"]) == set(AUTO_IDS)
    relevant = [a for a in digest["automations"]["existing"] if a["relevant"]]
    assert {a["entity_id"] for a in relevant} == set(AUTO_IDS)
    assert set(entity_automation_map(db.automations())[FAN]) == set(AUTO_IDS)


def test_call_service_attribution_and_mismatch():
    db = Database(":memory:")
    t = datetime(2026, 10, 1, 12, 0, tzinfo=TZ).timestamp()
    db.insert_events([
        # automation-originated service call, state confirmed 10 s later without context
        {"ts": t, "event_type": "call_service", "domain": "switch", "context_id": "auto-ctx", "parent_id": "p",
         "data": json.dumps({"domain": "switch", "service": "turn_on", "entity_ids": [FAN]})},
        {"ts": t + 10, "event_type": "state_changed", "entity_id": FAN, "domain": "switch",
         "old_state": "off", "new_state": "on"},
        # user taps the app
        {"ts": t + 100, "event_type": "call_service", "domain": "switch", "context_id": "u", "user_id": "peter",
         "data": json.dumps({"domain": "switch", "service": "turn_off", "entity_ids": [FAN]})},
        {"ts": t + 105, "event_type": "state_changed", "entity_id": FAN, "domain": "switch",
         "old_state": "on", "new_state": "off"},
        # a turn_off call can't explain a change to "on" -> stays a physical/device action
        {"ts": t + 200, "event_type": "call_service", "domain": "switch", "context_id": "a2", "parent_id": "p",
         "data": json.dumps({"domain": "switch", "service": "turn_off", "entity_ids": [FAN]})},
        {"ts": t + 205, "event_type": "state_changed", "entity_id": FAN, "domain": "switch",
         "old_state": "off", "new_state": "on"},
    ])
    from hass_intel.patterns import load_dataset
    ds = load_dataset(db, t - 10, t + 1000, TZ)
    actors = [(c.actor, c.inferred) for c in ds.changes]
    assert actors == [("automation", True), ("user", True), ("device", False)]


def test_collector_keeps_compact_call_service():
    n = EventNormalizer([], 300)
    ev = {"event_type": "call_service", "time_fired": "2026-10-01T00:00:00+00:00",
          "context": {"id": "c", "parent_id": "p"},
          "data": {"domain": "switch", "service": "turn_on",
                   "service_data": {"entity_id": [FAN, "switch.other"], "big": "x" * 5000}}}
    row = n(ev)
    assert json.loads(row["data"]) == {"domain": "switch", "service": "turn_on", "entity_ids": [FAN, "switch.other"]}
    assert row["parent_id"] == "p"
    assert n({**ev, "data": {"domain": "notify", "service": "x", "service_data": {"entity_id": "a.b"}}}) is None
    assert n({**ev, "data": {"domain": "light", "service": "turn_on", "service_data": {}}}) is None
