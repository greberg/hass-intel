import asyncio
import json
import random

from hass_intel.config import Settings
from hass_intel.db import Database
from hass_intel.energy import (
    EnergyMonitor, EnergyService, check_entities, discovery_configs, energy_digest, published_objects,
    render_energy,
)
from hass_intel.nilm import load_signatures

from test_nilm import SIG_PATH, T0, TZ

HP = "sensor.sparsnas_energy_consumption_momentary"


def run_monitor(db, loads, seconds, seed=2):
    sig = load_signatures(SIG_PATH)
    m = EnergyMonitor(sig, db, TZ)
    rnd = random.Random(seed)
    base = {"L1": 420, "L2": 280, "L3": 140}
    for t in range(0, seconds, 10):
        hp_kw = 1.2 + rnd.uniform(-0.05, 0.05)
        m.on_state(HP, T0 + t, f"{hp_kw:.3f}", "kW")          # measured load reported in kW
        for i, phase in enumerate(("L1", "L2", "L3")):
            w = base[phase] + rnd.uniform(-25, 25) + sum(p.get(phase, 0) for s, e, p in loads if s <= t < e)
            if phase == "L2":
                w += hp_kw * 1000
            m.on_state(sig.phases[phase], T0 + t + i * 3, str(round(w)), "W")
        m.tick(T0 + t + 9)
    for extra in range(1, 20):
        m.tick(T0 + seconds + extra * 10)
    return m


def test_energy_integration_and_persistence():
    db = Database(":memory:")
    loads = [(600, 1200, {"L2": 500, "L3": 500}),        # garage heater, confident: 1000 W x 600 s
             (3600, 5100, {"L2": 2100})]                  # dishwasher heating phase, 25 min
    m = run_monitor(db, loads, 6000)
    garage = m.totals["appliance:oljeelement_garage"]
    assert abs(garage - 1000 * 600 / 3.6e6) < 0.02
    model_total = sum(v for k, v in m.totals.items() if k.startswith("appliance:") and k != "appliance:oljeelement_garage")
    assert abs(model_total - 2100 * 1500 / 3.6e6) / (2100 * 1500 / 3.6e6) < 0.12   # split across candidates
    assert m.totals["appliance:diskmaskin"] > m.totals.get("appliance:tvattmaskin", 0)
    # untracked on L2 excludes the heat pump (reported in kW)
    assert m.totals["untracked:L2"] < m.totals["phase:L2"] * 0.5
    m.flush()
    again = EnergyMonitor(load_signatures(SIG_PATH), db, TZ)
    assert again.totals["appliance:oljeelement_garage"] == garage
    events = db.energy_events(0, 2e10)
    assert {e["best"] for e in events} == {"oljeelement_garage", "diskmaskin"}


def test_energy_digest_and_render():
    db = Database(":memory:")
    loads = [(600, 1200, {"L2": 500, "L3": 500}), (3600, 5100, {"L2": 2100})]
    loads += [(6000 + i * 1800, 6000 + i * 1800 + 900, {"L3": 1150}) for i in range(3)]   # unknown x3
    m = run_monitor(db, loads, 12000)
    m.flush()
    sec = energy_digest(db, T0 - 3600, T0 + 20000, TZ, load_signatures(SIG_PATH))
    ids = [a["id"] for a in sec["appliances"]]
    assert "diskmaskin" in ids and "oljeelement_garage" in ids
    assert sec["phases"]["L2"]["untracked_share"] < 0.5
    assert sec["unknown_recurring_loads"][0]["phases"] == "L3"
    assert 1100 <= sec["unknown_recurring_loads"][0]["power_w"] <= 1200 and sec["unknown_recurring_loads"][0]["count"] == 3
    text = render_energy(sec)
    assert "Diskmaskin" in text and "can't identify" in text


def test_on_event_reads_raw_ha_events_and_prime():
    db = Database(":memory:")
    db.upsert_entities([{"entity_id": "sensor.ftx_power", "state": "125", "unit": "W"}])
    svc = EnergyService(Settings(energy_signatures=str(SIG_PATH)), db, None, TZ)
    assert svc.enabled
    svc.monitor.prime(db.entities())
    assert svc.monitor.values["sensor.ftx_power"] == 125
    svc.on_event({"event_type": "state_changed", "time_fired": "2026-11-20T17:00:00+00:00",
                  "data": {"entity_id": "sensor.l1_342d1a79cf58",
                           "new_state": {"state": "0.9", "attributes": {"unit_of_measurement": "kW"}}}})
    assert svc.monitor.values["sensor.l1_342d1a79cf58"] == 900
    svc.on_event({"event_type": "state_changed", "time_fired": "2026-11-20T17:00:10+00:00",
                  "data": {"entity_id": "sensor.l1_342d1a79cf58", "new_state": {"state": "unavailable"}}})
    assert svc.monitor.values["sensor.l1_342d1a79cf58"] == 900          # last good value kept
    svc.on_event({"event_type": "state_changed", "time_fired": "2026-11-20T17:00:10+00:00",
                  "data": {"entity_id": "light.unrelated", "new_state": {"state": "on"}}})
    assert "light.unrelated" not in svc.monitor.values
    assert not EnergyService(Settings(energy_signatures="/nope.yaml"), db, None, TZ).enabled


def test_discovery_configs():
    sig = load_signatures(SIG_PATH)
    configs = dict(discovery_configs(sig))
    assert len(configs) == (len(sig.appliances) + len(sig.groups) + 1) * 3 + 3 + 1   # + timeline
    hob = configs["homeassistant/sensor/hass_intel_induktionshall_energy/config"]
    assert hob["default_entity_id"] == "sensor.induktionshall_energy" and hob["name"] == "Induktionshäll energi"
    energy = configs["homeassistant/sensor/hass_intel_diskmaskin_energy/config"]
    assert energy["default_entity_id"] == "sensor.diskmaskin_energy"
    assert energy["state_class"] == "total_increasing" and energy["unit_of_measurement"] == "kWh"
    assert energy["value_template"] == "{{ value_json.energy }}"
    assert energy["state_topic"] == "hass_intel/energy/diskmaskin/state"
    assert configs["homeassistant/sensor/hass_intel_untracked_l2/config"]["device_class"] == "power"
    assert all(c["availability_topic"] == "hass_intel/energy/status" for c in configs.values())


def test_publishes_only_changes():
    db = Database(":memory:")
    svc = EnergyService(Settings(energy_signatures=str(SIG_PATH)), db, None, TZ)

    class Fake:
        def __init__(self):
            self.sent = []
            self.timelines = []

        async def publish_timeline(self, payload):
            self.timelines.append(payload)
            return True

        async def publish(self, obj_id, values):
            self.sent.append((obj_id, json.dumps(values)))
            return True

    svc.publisher = Fake()
    asyncio.run(svc._publish(1000))
    first = len(svc.publisher.sent)
    assert first == len(published_objects(svc.monitor.snapshot()))
    asyncio.run(svc._publish(1005))
    assert len(svc.publisher.sent) == first                 # nothing changed
    asyncio.run(svc._publish(1000 + 400))
    assert len(svc.publisher.sent) == 2 * first             # periodic refresh after REPUBLISH_S
    assert len(svc.publisher.timelines) == 2 and svc.publisher.timelines[0]["runs"] == 0


def test_check_entities_suggests_close_matches():
    sig = load_signatures(SIG_PATH)
    entities = {
        "sensor.l1_342d1a79cf59": {"state": "900", "unit": "W"},
        "sensor.l2_342d1a79cf58": {"state": "700", "unit": "W"},
        "sensor.ftx_power": {"state": "125", "unit": "W"},
    }
    rows = {r["entity_id"]: r for r in check_entities(sig, entities)}
    assert rows["sensor.l2_342d1a79cf58"]["found"]
    assert not rows["sensor.l1_342d1a79cf58"]["found"]
    assert "sensor.l1_342d1a79cf59" in rows["sensor.l1_342d1a79cf58"]["suggestions"]


def test_dashboard_energy_card():
    from aiohttp.test_utils import TestClient, TestServer

    from hass_intel.engine import AnalysisEngine
    from hass_intel.web import Dashboard

    db = Database(":memory:")
    settings = Settings(energy_signatures=str(SIG_PATH))
    svc = EnergyService(settings, db, None, TZ)
    svc.monitor = run_monitor(db, [(600, 10_000, {"L2": 500, "L3": 500}), (100, 400, {"L1": 1800})], 1500)

    async def go():
        app = Dashboard(settings, db, AnalysisEngine(settings, db, None), None, None, svc).app()
        async with TestClient(TestServer(app)) as client:
            return await (await client.get("/")).text()

    page = asyncio.run(go())
    assert "Energy per appliance" in page and "Oljeelement garage" in page
    assert "Last 24 h events" in page or "Mikro/ugn" in page


def test_status_reports_missing_phase_data():
    db = Database(":memory:")
    m = EnergyMonitor(load_signatures(SIG_PATH), db, TZ)
    m.on_state("sensor.l1_342d1a79cf58", T0, "900", "W")
    line, problems = m.status(T0 + 30)
    assert "L1 1 samples (last 30s ago)" in line and "L2 0 samples (last never)" in line
    assert any("sensor.l2_342d1a79cf58" in p and "wrong entity id" in p for p in problems)
    assert any(p.startswith("no value yet for measured loads") for p in problems)
    _, later = m.status(T0 + 700)
    assert any("sensor.l1_342d1a79cf58 (L1) silent for 12 min" in p for p in later)
