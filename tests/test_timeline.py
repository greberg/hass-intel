from datetime import datetime
from zoneinfo import ZoneInfo

from hass_intel.db import Database
from hass_intel.energy import discovery_configs
from hass_intel.nilm import Appliance, Signatures, Detection
from hass_intel.timeline import day_timeline, guess_icon

TZ = ZoneInfo("Europe/Stockholm")


def sig():
    return Signatures(phases={"L1": "sensor.l1"}, measured={}, detection=Detection(),
                      appliances=[Appliance(id="diskmaskin", name="Diskmaskin", phases={"L2": 2100}),
                                  Appliance(id="spa", name="Spa", phases={"L1": 3000}, icon="mdi:hot-tub")],
                      alarm_entity=None, baseline_only=[], groups={})


def row(start, end, best="diskmaskin", power=2100, kwh=None):
    return {"start": start, "end": end, "phases": ["L2"], "deltas": {"L2": power}, "power": power,
            "best": best, "best_prob": 0.9, "probs": {best: 0.9}, "reason": "off_step", "kwh": kwh}


def test_runs_are_clipped_to_the_day_and_old_rows_get_energy():
    db = Database(":memory:")
    midnight = datetime(2026, 11, 29, tzinfo=TZ).timestamp()
    db.insert_energy_events([
        row(midnight - 1800, midnight + 1800),           # dishwasher across midnight
        row(midnight + 3600 * 20, midnight + 3600 * 20 + 600, kwh=0.33),
        row(midnight - 7200, midnight - 3600),           # yesterday only
    ])
    db.add_energy_daily({("2026-11-29", "appliance:diskmaskin"): 1.2})
    tl = day_timeline(db, sig(), TZ, midnight + 3600 * 22, pending={("2026-11-29", "appliance:diskmaskin"): 0.1})
    dw = next(a for a in tl["appliances"] if a["id"] == "diskmaskin")
    assert [r["s"] for r in dw["runs"]] == [0.0, 1200.0] and dw["runs"][0]["e"] == 30.0
    assert abs(dw["runs"][0]["kwh"] - 2.1) < 0.01         # no stored kWh: power x full duration
    assert dw["runs"][1]["kwh"] == 0.33 and dw["kwh"] == 1.3
    spa = next(a for a in tl["appliances"] if a["id"] == "spa")
    assert spa["icon"] == "mdi:hot-tub" and spa["runs"] == []
    assert tl["runs"] == 2


def test_icons_and_discovery():
    assert guess_icon("handdukstork_master") == "mdi:heating-coil"
    assert guess_icon("mikro_ugn") == "mdi:microwave"
    assert guess_icon("okand_pryl") == "mdi:power-plug"
    cfgs = dict(discovery_configs(sig()))
    tl = cfgs["homeassistant/sensor/hass_intel_energy_timeline/config"]
    assert tl["default_entity_id"] == "sensor.hass_intel_energy_timeline" and "json_attributes_topic" in tl
    assert cfgs["homeassistant/sensor/hass_intel_spa_power/config"]["icon"] == "mdi:hot-tub"
