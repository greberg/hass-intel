"""Replays the induction hob test from 2026-11-28 (one section per phase, ramp up, modulation)."""

import random
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from hass_intel.db import Database
from hass_intel.energy import EnergyMonitor
from hass_intel.nilm import load_signatures

TZ = ZoneInfo("Europe/Stockholm")
T0 = datetime(2026, 11, 28, 19, 48, tzinfo=TZ).timestamp()

SIGNATURES = """
phases: {L1: sensor.l1, L2: sensor.l2, L3: sensor.l3}
measured: {}
groups: {induktionshall: Induktionshäll}
appliances:
  - {id: angugn, name: Ångugn, phases: {L2: 2800}, tolerance_pct: 10, kind: thermostat,
     duration_s: {min: 60, typical: 600, max: 7200}, priors: [{hours: [16, 20], weight: 2.0}]}
  - {id: mikro_ugn, name: Mikro, phases: {L1: 1800}, tolerance_pct: 10, kind: thermostat,
     duration_s: {min: 30, typical: 300, max: 5400}, priors: [{hours: [16, 20], weight: 1.5}]}
  - {id: diskmaskin, name: Disk, phases: {L2: 2100}, tolerance_pct: 10, kind: cycle,
     duration_s: {min: 900, typical: 1500, max: 2400}}
  - {id: induktion_sektion_1, name: Induktion sektion 1, group: induktionshall, phases: {L1: 2000},
     tolerance_pct: 25, kind: modulating, duration_s: {min: 30, typical: 300, max: 3600},
     priors: [{hours: [16, 20], weight: 2.0}]}
  - {id: induktion_sektion_2, name: Induktion sektion 2, group: induktionshall, phases: {L3: 2650},
     tolerance_pct: 25, kind: modulating, duration_s: {min: 30, typical: 300, max: 3600},
     priors: [{hours: [16, 20], weight: 2.0}]}
  - {id: induktion_sektion_3, name: Induktion sektion 3, group: induktionshall, phases: {L2: 2600},
     tolerance_pct: 25, kind: modulating, duration_s: {min: 30, typical: 300, max: 3600},
     priors: [{hours: [16, 20], weight: 2.0}]}
"""

# Extra power per phase over time (seconds after 19:48), shaped after the measured curves
PROFILE = {
    "L3": [(140, 2650), (200, 2550), (300, 2500), (340, 0)],                       # section 2, 19:50:20-19:53:40
    "L2": [(350, 1470), (375, 2620), (420, 2500), (470, 2380), (480, 1270),         # section 3, ramp + step down
           (500, 1490), (560, 1400), (600, 0)],                                    # off 19:58:00
    "L1": [(620, 2080), (645, 1750), (780, 0)],                                    # section 1, 19:58:20-20:01:00
}
BASE = {"L1": 1150, "L2": 2380, "L3": 350}


def extra(phase, t):
    w = 0
    for start, value in PROFILE[phase]:
        if t >= start:
            w = value
    return w


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    path = tmp_path_factory.mktemp("sig") / "signatures.yaml"
    path.write_text(SIGNATURES, encoding="utf-8")
    sig = load_signatures(path)
    db = Database(":memory:")
    m = EnergyMonitor(sig, db, TZ)
    rnd = random.Random(5)
    for t in range(0, 1200, 10):
        for i, phase in enumerate(("L1", "L2", "L3")):
            w = BASE[phase] + extra(phase, t) + rnd.uniform(-40, 40)
            m.on_state(sig.phases[phase], T0 + t + i * 3, str(round(w)), "W")
        m.tick(T0 + t + 9)
    return m, db, sig


def test_each_section_identified(run):
    m, db, _ = run
    events = sorted(db.energy_events(0, 2e10), key=lambda e: e["start"])
    assert [e["phases"] for e in events] == [["L3"], ["L2"], ["L1"]]
    assert [e["best"] for e in events] == ["induktion_sektion_2", "induktion_sektion_3", "induktion_sektion_1"]
    assert all(e["reason"] == "off_step" for e in events)
    # the ramp (1470 + 1150 W) is one load, not two
    assert 2450 <= events[1]["power"] <= 2800
    assert events[1]["best_prob"] > 0.7 and events[2]["best_prob"] > 0.7


def test_durations_match_the_log(run):
    _, db, _ = run
    events = sorted(db.energy_events(0, 2e10), key=lambda e: e["start"])
    minutes = [round((e["end"] - e["start"]) / 60, 1) for e in events]
    assert [round(x) for x in minutes] == [3, 4, 3]


def test_group_energy_follows_modulation(run):
    m, _, sig = run
    total = sum(m.totals.get(f"appliance:{a}", 0) for a in sig.group_members()["induktionshall"])
    expected = sum(extra(p, t) * 10 for p in PROFILE for t in range(0, 1200, 10)) / 3.6e6
    assert abs(total - expected) / expected < 0.15
    group = next(a for a in m.snapshot()["appliances"] if a["id"] == "induktionshall")
    assert group["group"] and abs(group["energy"] - total) < 0.002
    assert m.totals.get("appliance:angugn", 0) < 0.1 * total
