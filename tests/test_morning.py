"""Replays the morning of 2026-11-29 (user's log + phase graph) against the real signatures."""

import random
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hass_intel.db import Database
from hass_intel.energy import EnergyMonitor
from hass_intel.nilm import load_signatures

TZ = ZoneInfo("Europe/Stockholm")
T0 = datetime(2026, 11, 29, 8, 15, tzinfo=TZ).timestamp()
SIG_PATH = Path(__file__).resolve().parent.parent / "config" / "signatures.yaml"
HP = "sensor.sparsnas_energy_consumption_momentary"
FLOOR = "sensor.attefallshus_golvvarme_attefallshus_aktuell_forbrukning"


def s(hh, mm, ss=0):
    return (hh - 8) * 3600 + (mm - 15) * 60 + ss


# Extra power per appliance over time: list of (start, watts); 0 = off
L1_LOADS = {
    "kaffemaskin": [(s(8, 24, 30), 1030), (s(8, 24, 45), 1600), (s(8, 27, 20), 0)],
    "mikro": [(s(8, 27), 1700), (s(8, 29, 30), 0)],
    "induktion": [(s(8, 30, 10), 1300), (s(8, 34), 1550),
                  (s(8, 35, 20), 550), (s(8, 35, 40), 1550),      # low setting pulses ~1000 W
                  (s(8, 37, 20), 550), (s(8, 37, 40), 1550),
                  (s(8, 39, 20), 550), (s(8, 39, 40), 1550),
                  (s(8, 40, 30), 1100), (s(8, 41, 50), 0)],
    "brodrost": [(s(8, 31, 30), 1100), (s(8, 33, 40), 0)],
}
L2_WASHER = [(s(8, 25), 2050), (s(9, 4), 0), (s(9, 12), 1900), (s(9, 13, 40), 0)]


def level(profile, t):
    w = 0
    for start, value in profile:
        if t >= start:
            w = value
    return w


@pytest.fixture(scope="module")
def morning():
    sig = load_signatures(SIG_PATH)
    m = EnergyMonitor(sig, Database(":memory:"), TZ)
    rnd = random.Random(11)
    m.on_state("sensor.mr_tvattagi_driftstatus", T0, "ready")
    for t in range(0, s(9, 20), 10):
        if t == s(8, 22):
            m.on_state("sensor.mr_tvattagi_driftstatus", T0 + t, "run")
        if t == s(9, 15):
            m.on_state("sensor.mr_tvattagi_driftstatus", T0 + t, "finished")
        m.on_state(HP, T0 + t, str(round(1600 + rnd.uniform(-60, 60))), "W")
        m.on_state(FLOOR, T0 + t, "1861", "W")
        l1 = 670 + sum(level(p, t) for p in L1_LOADS.values())
        l2 = 250 + 1600 + level(L2_WASHER, t)
        l3 = 140 + 1861
        for i, (phase, w) in enumerate((("L1", l1), ("L2", l2), ("L3", l3))):
            m.on_state(sig.phases[phase], T0 + t + i * 2, str(round(w + rnd.uniform(-30, 30))), "W")
        m.tick(T0 + t + 9)
    for extra in range(1, 20):
        m.tick(T0 + s(9, 20) + extra * 10)
    events = sorted(m.db.energy_events(0, 2e10), key=lambda e: e["start"])
    return m, events


def at(events, hh, mm, phase, tolerance_s=60):
    target = T0 + s(hh, mm)
    return [e for e in events if abs(e["start"] - target) <= tolerance_s and e["phases"] == [phase]]


def test_washer_heating_with_hint(morning):
    _, events = morning
    washer = at(events, 8, 25, "L2")
    assert washer and washer[0]["phases"] == ["L2"] and washer[0]["best"] == "tvattmaskin"
    assert washer[0]["best_prob"] > 0.8
    reheat = at(events, 9, 12, "L2")
    assert reheat and reheat[0]["best"] == "tvattmaskin"


def test_coffee_machine_ramp(morning):
    _, events = morning
    coffee = at(events, 8, 24, "L1", 30)
    assert coffee and 1450 <= coffee[0]["power"] <= 1750          # two steps merged into one load
    # Known limitation: the microwave starts 20 s before the coffee machine stops heating, a
    # level that lasts only two samples, so both show up as one load (as in the phase graph).
    # It's attributed to one of the two, never to something else.
    assert coffee[0]["best"] in ("kaffemaskin", "mikro_ugn")
    assert coffee[0]["probs"].get("kaffemaskin", 0) + coffee[0]["probs"].get("mikro_ugn", 0) > 0.8


def test_toaster_on_top_of_the_hob(morning):
    _, events = morning
    toaster = at(events, 8, 31, "L1", 45)
    assert toaster and toaster[0]["best"] == "brodrost" and toaster[0]["best_prob"] > 0.6


def test_induction_section_1(morning):
    _, events = morning
    hob = at(events, 8, 30, "L1", 45)
    assert hob and hob[0]["best"] == "induktion_sektion_1"
    assert (hob[0]["end"] - hob[0]["start"]) / 60 > 10      # pulses don't split the session


def test_no_phantom_loads_left(morning):
    m, _ = morning
    assert m.dis.active == []          # every load that switched on also switched off


def test_timeline_of_the_morning(morning):
    from hass_intel.timeline import day_timeline

    m, _ = morning
    tl = day_timeline(m.db, m.sig, TZ, T0 + s(9, 30), m.dis.active, dict(m.pending_daily))
    assert tl["date"] == "2026-11-29" and tl["runs"] >= 5
    rows = {a["id"]: a for a in tl["appliances"]}
    washer = rows["tvattmaskin"]
    assert washer["icon"] == "mdi:washing-machine" and len(washer["runs"]) == 2
    first = washer["runs"][0]
    assert abs(first["s"] - (8 * 60 + 25)) < 2 and abs(first["e"] - (9 * 60 + 4)) < 2
    assert 1.1 < first["kwh"] < 1.5                       # ~2 050 W for 39 min
    assert washer["kwh"] > 1.0                            # booked energy for the day
    assert rows["brodrost"]["runs"] and rows["induktion_sektion_1"]["group"] == "induktionshall"
    assert tl["groups"]["induktionshall"]["icon"] == "mdi:stove"
    import json
    assert len(json.dumps(tl, separators=(",", ":"))) < 16384   # HA recorder attribute limit
