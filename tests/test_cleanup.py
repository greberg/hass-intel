import asyncio
import sqlite3
import time

from hass_intel.cleanup import cleanup_for_digest, find_cleanup
from hass_intel.collector import EventNormalizer, collect_references, references_in
from hass_intel.db import Database
from hass_intel.reporting import render_cleanup

NOW = time.time()
DAY = 86400
TODAY = time.strftime("%Y-%m-%d", time.gmtime(NOW))


def _db():
    db = Database(":memory:")
    old = NOW - 20 * DAY
    db.upsert_entities([
        {"entity_id": "light.old_lamp", "name": "Old lamp", "state": "unavailable", "restored": 1, "platform": "hue"},
        {"entity_id": "sensor.plug_power", "name": "Plug power", "state": "unavailable", "platform": "tplink",
         "device": "Old plug", "last_changed": old},
        {"entity_id": "switch.plug", "name": "Plug", "state": "unavailable", "platform": "tplink", "device": "Old plug"},
        {"entity_id": "sensor.fw_version", "name": "Firmware", "state": "1.2.3", "platform": "zha",
         "device": "Hall sensor", "entity_category": "diagnostic", "last_changed": old},
        {"entity_id": "sensor.on_dashboard", "name": "Shown", "state": "5", "platform": "zha"},
        {"entity_id": "sensor.rssi_flood", "name": "RSSI", "state": "-60", "platform": "esphome"},
        {"entity_id": "sensor.power_used", "name": "Power", "state": "100", "platform": "esphome"},
        {"entity_id": "light.kitchen", "name": "Kitchen", "state": "on", "platform": "hue"},
        {"entity_id": "automation.night", "name": "Night", "state": "on"},
        {"entity_id": "switch.disabled_one", "name": "Disabled", "disabled_by": "user", "in_states": 0},
    ])
    db.insert_events([
        {"ts": NOW - 10 * DAY, "event_type": "state_changed", "entity_id": "light.kitchen", "domain": "light",
         "old_state": "off", "new_state": "on"},
        {"ts": NOW - 5 * DAY, "event_type": "state_changed", "entity_id": "sensor.plug_power", "domain": "sensor",
         "old_state": "unavailable", "new_state": "unknown"},
    ])
    db.replace_refs([
        ("light.old_lamp", "automation: Night"),
        ("sensor.on_dashboard", "dashboard: overview"),
        ("sensor.power_used", "energy dashboard"),
    ])
    db.add_update_counts({("sensor.rssi_flood", TODAY): 2000, ("sensor.power_used", TODAY): 2000,
                          ("light.kitchen", TODAY): 3})
    return db


def test_categories():
    c = find_cleanup(_db(), NOW - 14 * DAY, NOW)
    ids = {k: [i["entity_id"] for i in c[k]] for k in ("orphaned", "dead", "unused", "noisy")}
    assert ids["orphaned"] == ["light.old_lamp"]
    assert c["orphaned"][0]["referenced_by"] == ["automation: Night"]
    assert set(ids["dead"]) == {"sensor.plug_power", "switch.plug"}
    assert ids["noisy"] == ["sensor.rssi_flood"]            # the referenced noisy one is fine
    assert ids["unused"] == ["sensor.fw_version"]           # dashboard/energy refs and exempt domains excluded
    assert c["dead_devices"] == [{"device": "Old plug", "platform": "tplink", "entities": 2}]
    s = c["summary"]
    assert s["disabled"] == 1 and s["disabled_by"] == {"user": 1}
    assert s["observed_days"] == 10.0 and s["preliminary"] is False
    assert c["unused"][0]["unchanged_days"] >= 10


def test_render_and_digest_version():
    c = find_cleanup(_db(), NOW - 14 * DAY, NOW)
    text = render_cleanup(c)
    assert "Orphaned" in text and "still referenced by: automation: Night" in text
    assert "zha · Hall sensor · Firmware (sensor.fw_version) [diagnostic]" in text
    assert "recorder:\n  exclude:\n    entities:\n      - sensor.rssi_flood" in text
    assert "Old plug (tplink, 2 entities)" in text
    compact = cleanup_for_digest(c, per_list=1)
    assert set(compact) >= {"summary", "unused", "dead", "noisy"} and len(compact["dead"]) == 1
    assert "referenced_by" not in compact["dead"][0]


def test_update_counts_include_attribute_only_writes():
    n = EventNormalizer(["sensor.*_rssi"], 300)
    ev = {"event_type": "state_changed", "time_fired": "2026-10-01T10:00:00+00:00", "context": {},
          "data": {"entity_id": "sensor.x_rssi", "old_state": {"state": "1"}, "new_state": {"state": "1", "attributes": {}}}}
    assert n(ev) is None and n(ev) is None      # attribute-only + ignored: not stored...
    assert n.pop_update_counts()[("sensor.x_rssi", "2026-10-01")] == 2   # ...but counted
    assert not n.pop_update_counts()


def test_references_from_all_sources():
    known = {"light.a", "light.b", "sensor.t", "switch.s", "device_tracker.phone", "sensor.energy", "script.go"}
    assert references_in({"value_template": "{{ states('sensor.t') | float > 3 }}"}, known) == {"sensor.t"}

    class WS:
        async def command(self, type_, **kw):
            return {
                "lovelace/dashboards/list": [{"url_path": "energy-view"}],
                "lovelace/config": {"views": [{"cards": [{"entity": "light.b"}]}]},
                "energy/get_prefs": {"energy_sources": [{"stat_energy_from": "sensor.energy"}]},
            }[type_]

    class HA:
        async def get(self, path):
            return {"sequence": [{"action": "switch.turn_on", "target": {"entity_id": "switch.s"}}]}

    states = [
        {"entity_id": "group.lights", "attributes": {"friendly_name": "Lights", "entity_id": ["light.a"]}},
        {"entity_id": "person.p", "attributes": {"friendly_name": "P", "device_trackers": ["device_tracker.phone"]}},
        {"entity_id": "script.go", "attributes": {"friendly_name": "Go"}},
    ]
    autos = [{"entity_id": "automation.x", "name": "X", "config": {"triggers": [{"entity_id": "sensor.t"}]}},
             {"entity_id": "automation.yaml_only", "name": "Y", "config": None}]
    refs, unreadable = asyncio.run(collect_references(WS(), HA(), states, autos, known))
    by_entity = {}
    for eid, src in refs:
        by_entity.setdefault(eid, set()).add(src)
    assert by_entity["sensor.t"] == {"automation: X"}
    assert by_entity["light.a"] == {"group: Lights"}
    assert by_entity["device_tracker.phone"] == {"person: P"}
    assert by_entity["switch.s"] == {"script: Go"}
    assert by_entity["light.b"] == {"dashboard: overview", "dashboard: energy-view"}
    assert by_entity["sensor.energy"] == {"energy dashboard"}
    assert unreadable == 1


def test_migrates_old_entities_table(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE entities (entity_id TEXT PRIMARY KEY, name TEXT, domain TEXT, area TEXT, "
                 "device_class TEXT, unit TEXT, state TEXT, updated REAL)")
    conn.execute("INSERT INTO entities VALUES ('light.a','A','light',NULL,NULL,NULL,'on',0)")
    conn.commit()
    conn.close()
    db = Database(path)
    e = db.entities()["light.a"]
    assert e["name"] == "A" and "platform" in e and "restored" in e
    db.upsert_entities([{"entity_id": "light.a", "name": "A", "platform": "hue"}])
    assert db.entities()["light.a"]["platform"] == "hue"
