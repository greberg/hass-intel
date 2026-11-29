import random
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hass_intel.nilm import (
    UNKNOWN, Disaggregator, Event, Grouper, PhaseDetector, Step, load_signatures, untracked_power,
)

TZ = ZoneInfo("Europe/Stockholm")
SIG_PATH = Path(__file__).resolve().parent.parent / "config" / "signatures.yaml"
T0 = datetime(2026, 11, 20, 18, 0, tzinfo=TZ).timestamp()   # 18:00 local
HP = "sensor.sparsnas_energy_consumption_momentary"


@pytest.fixture(scope="module")
def sig():
    return load_signatures(SIG_PATH)


def simulate(sig, loads, seconds, seed=1, heat_pump=True, hints=None):
    """loads: list of (start_s, end_s, {phase: W}). Returns closed loads and the disaggregator."""
    rnd = random.Random(seed)
    d = Disaggregator(sig, TZ)
    d.hints.update(hints or {"sensor.mr_tvattagi_driftstatus": "ready"})   # washer idle unless said
    base = {"L1": 420, "L2": 280, "L3": 140}
    values = {}
    for t in range(0, seconds, 10):
        hp = (1100 + 400 * ((t // 600) % 2) + rnd.uniform(-60, 60)) if heat_pump else 0.0
        values[HP] = hp
        for i, phase in enumerate(("L1", "L2", "L3")):
            ts = T0 + t + i * 3            # phases report a few seconds apart
            w = base[phase] + rnd.uniform(-30, 30)
            w += sum(p.get(phase, 0) for s, e, p in loads if s <= t < e)
            if phase == "L2":
                w += hp
            values[sig.phases[phase]] = w
            d.add_sample(phase, ts, untracked_power(phase, values, sig))
        d.tick(T0 + t + 9)
    for extra in range(1, 20):  # let pending steps flush
        d.tick(T0 + seconds + extra * 10)
    return d.drain_closed(), d


def best(closed_load):
    return closed_load.best


def test_signatures_load(sig):
    assert set(sig.phases) == {"L1", "L2", "L3"}
    garage = next(a for a in sig.appliances if a.id == "oljeelement_garage")
    assert garage.phases == {"L2": 500, "L3": 500}
    assert sig.group_members()["induktionshall"] == [
        "induktion_sektion_1", "induktion_sektion_2", "induktion_sektion_3"]
    assert {a.id: list(a.phases) for a in sig.appliances if a.group} == {
        "induktion_sektion_1": ["L1"], "induktion_sektion_2": ["L3"], "induktion_sektion_3": ["L2"]}
    assert next(a for a in sig.appliances if a.id == "handdukstork_2").phase_unknown
    assert HP in sig.measured["L2"]


def test_step_detector_finds_lasting_steps_only():
    from hass_intel.nilm import Detection
    det = PhaseDetector("L2", Detection())
    series = [300] * 10 + [2400] * 10 + [300] * 2 + [2400] * 10 + [300] * 10  # 20 s dip is a blip
    steps = []
    for i, w in enumerate(series):
        steps += det.add(i * 10, w)
    assert [(round(s.delta, -2), s.ts) for s in steps] == [(2100, 100), (-2100, 320)]


def test_grouper_merges_phases_within_window():
    g = Grouper(10)
    g.add([Step("L2", 100, 500, 0, 500), Step("L3", 106, 510, 0, 510), Step("L1", 140, -700, 700, 0)])
    events = g.flush(200)
    assert [e.deltas for e in events] == [{"L2": 500, "L3": 510}, {"L1": -700}]


def test_dishwasher_heating_phase(sig):
    closed, _ = simulate(sig, [(3600, 3600 + 1500, {"L2": 2100})], 7200)   # 19:00, 25 min
    assert len(closed) == 1
    name, p = best(closed[0])
    assert name == "diskmaskin" and p > 0.6
    assert closed[0].reason == "off_step"
    assert abs((closed[0].end - closed[0].start) - 1500) <= 20


def test_heat_pump_modulation_is_cancelled(sig):
    closed, d = simulate(sig, [], 7200)     # heat pump swings 400 W every 10 min on L2
    assert closed == [] and d.active == []


def test_two_phase_garage_heater(sig):
    closed, _ = simulate(sig, [(1000, 1600, {"L2": 500, "L3": 500})], 3000)
    assert len(closed) == 1 and best(closed[0])[0] == "oljeelement_garage"


def test_microwave_and_unknown_load(sig):
    closed, _ = simulate(sig, [(600, 780, {"L1": 1700}), (2000, 2600, {"L3": 650})], 4000)
    by_start = sorted(closed, key=lambda c: c.start)
    assert best(by_start[0])[0] == "mikro_ugn"
    assert best(by_start[1])[0] == UNKNOWN


def test_thermostat_cycling_keeps_identity(sig):
    cycles = [(600 + i * 900, 600 + i * 900 + 600, {"L1": 700}) for i in range(4)]
    closed, _ = simulate(sig, cycles, 5000)
    assert len(closed) == 4
    assert all(best(c)[0] == "oljeelement_poolhus" for c in closed)
    # later cycles are more certain thanks to the continuation prior
    assert closed[-1].probs["oljeelement_poolhus"] >= closed[0].probs["oljeelement_poolhus"]


def test_live_power_uses_step_size_when_confident(sig):
    _, d = simulate(sig, [(600, 10_000, {"L2": 500, "L3": 500})], 1500)
    state = d.appliance_state()
    assert d.active and state["oljeelement_garage"]["probability"] > 0.7
    assert 900 <= state["oljeelement_garage"]["power"] <= 1100


def test_level_drop_closes_load_without_clean_off_step(sig):
    d = Disaggregator(sig, TZ)
    d.active.append(__import__("hass_intel.nilm", fromlist=["ActiveLoad"]).ActiveLoad(
        1, Event(T0, {"L1": 700}), {"oljeelement_poolhus": 1.0}, {"oljeelement_poolhus": 1.0}))
    d.untracked["L1"] = 100
    d.tick(T0 + 100)
    d.tick(T0 + 130)
    assert not d.drain_closed()          # waits for a possible off step still being grouped
    d.tick(T0 + 220)
    closed = d.drain_closed()
    assert closed and closed[0].reason == "level_drop" and closed[0].end == T0 + 100


def test_example_signatures_load():
    example = load_signatures(SIG_PATH.parent / "signatures.example.yaml")
    assert {a.id for a in example.appliances} >= {"dishwasher", "garage_heater", "induction_section_1"}
    assert example.group_members() == {"induction_hob": ["induction_section_1", "induction_section_2"]}
    assert example.measured["three_phase"] == ["sensor.ev_charger_power"]


def _l2_event_probs(sig, hint_state):
    from hass_intel.nilm import Disaggregator, Event
    d = Disaggregator(sig, TZ)
    if hint_state is not None:
        d.hints["sensor.mr_tvattagi_driftstatus"] = hint_state
    d._switch_on(Event(T0 + 3600, {"L2": 1980}))       # 19:00, between washer and dishwasher
    return d.active[0].probs


def test_washer_hint_decides_between_washer_and_dishwasher(sig):
    neutral = _l2_event_probs(sig, None)
    running = _l2_event_probs(sig, "run")
    idle = _l2_event_probs(sig, "ready")
    paused = _l2_event_probs(sig, "pause")
    assert running["tvattmaskin"] > 0.75 > neutral["tvattmaskin"]   # above the 0.7 publish threshold
    assert idle["tvattmaskin"] < 0.05 and idle["diskmaskin"] > neutral["diskmaskin"]
    assert paused["tvattmaskin"] == pytest.approx(neutral["tvattmaskin"])


def test_hint_keys_survive_yaml_booleans(tmp_path):
    p = tmp_path / "s.yaml"
    p.write_text("phases: {L1: sensor.a}\nappliances:\n  - id: w\n    phases: {L1: 1000}\n"
                 "    hint:\n      entity: sensor.status\n      on: [run]\n      off: [ready]\n")
    a = load_signatures(p).appliances[0]
    assert a.hint == {"entity": "sensor.status", "on": ["run"], "off": ["ready"]}


def test_monitor_routes_hint_states(sig):
    from hass_intel.db import Database
    from hass_intel.energy import EnergyMonitor
    m = EnergyMonitor(sig, Database(":memory:"), TZ)
    m.prime({"sensor.mr_tvattagi_driftstatus": {"state": "ready"}})
    assert m.dis.hints["sensor.mr_tvattagi_driftstatus"] == "ready"
    m.on_state("sensor.mr_tvattagi_driftstatus", T0, "run")
    assert m.dis.hints["sensor.mr_tvattagi_driftstatus"] == "run"
    assert "sensor.mr_tvattagi_driftstatus" not in m.values      # not treated as power
    assert "hints sensor.mr_tvattagi_driftstatus=run" in m.status(T0)[0]
