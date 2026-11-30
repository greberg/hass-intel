from datetime import datetime
from zoneinfo import ZoneInfo

from hass_intel.config import Settings
from hass_intel.db import Database
from hass_intel.energy import EnergyService, discovery_configs, feedback_digest
from hass_intel.learning import accuracy, apply_learning, baseline, render_learning
from hass_intel.nilm import Event, Detection, load_signatures, normalize, score_event

TZ = ZoneInfo("Europe/Stockholm")
DAY0 = datetime(2026, 11, 1, tzinfo=TZ).timestamp()

SIGNATURES = """
phases: {L1: sensor.l1, L2: sensor.l2, L3: sensor.l3}
measured: {}
appliances:
  - {id: kaffemaskin, name: Kaffemaskin, phases: {L1: 1600}, tolerance_pct: 15, kind: cycle,
     duration_s: {min: 60, typical: 170, max: 600}}
  - {id: mikro_ugn, name: Mikro, phases: {L1: 1700}, tolerance_pct: 10, kind: thermostat,
     duration_s: {min: 30, typical: 300, max: 5400}}
  - {id: tvattmaskin, name: Tvättmaskin, phases: {L2: 2050}, tolerance_pct: 10, kind: cycle,
     duration_s: {min: 60, typical: 1800, max: 3600}}
"""


def setup(tmp_path):
    path = tmp_path / "signatures.yaml"
    path.write_text(SIGNATURES, encoding="utf-8")
    return path, load_signatures(path)


def ev(day, hour, minute, power, best, prob=0.6, phase="L1", minutes=3):
    start = DAY0 + day * 86400 + hour * 3600 + minute * 60
    return {"start": start, "end": start + minutes * 60, "phases": [phase], "deltas": {phase: power},
            "power": power, "best": best, "best_prob": prob, "probs": {best: prob}, "reason": "off_step",
            "kwh": power * minutes / 60000}


def insert(db, rows, labels):
    db.insert_energy_events(rows)
    ids = [e["id"] for e in sorted(db.energy_events(0, 2e10), key=lambda e: e["start"])]
    for event_id, label in zip(ids, labels):
        if label:
            db.set_energy_label(event_id, label)
    return ids


def microwave_evenings():
    """The microwave on a lower setting (~1 540 W) looks more like the coffee machine to the
    model; the user corrects it."""
    return [ev(d, 18, 10, 1530 + 5 * (d % 3), "kaffemaskin", minutes=3) for d in range(10)]


def winner(sig, power, hour=18):
    e = Event(ts=DAY0 + hour * 3600, deltas={"L1": power})
    return next(iter(normalize(score_event(e, sig.appliances, hour, None, {}, Detection()))))


def test_labels_move_power_tolerance_duration_and_hours(tmp_path):
    _, sig = setup(tmp_path)
    db = Database(":memory:")
    assert winner(sig, 1540) == "kaffemaskin"                     # before: the model's mistake
    insert(db, microwave_evenings(), ["mikro_ugn"] * 10)
    base = baseline(sig)
    summary = apply_learning(sig, base, db.labelled_energy_events(), TZ)
    coffee = next(a for a in sig.appliances if a.id == "mikro_ugn")
    assert 1570 < coffee.phases["L1"] < 1610                     # 2/3 of the way from 1 700 to ~1 535
    assert coffee.tolerance_pct < 10                              # labelled runs are tight
    assert 200 < coffee.duration[1] < 240                         # 300 s blended toward 180 s
    hourly = next(p["hourly"] for p in coffee.priors if p.get("learned"))
    assert hourly[18] > 1.5 and hourly[7] < 1
    assert summary["appliances"]["mikro_ugn"]["n"] == 10
    assert summary["appliances"]["mikro_ugn"]["power"][0] == 1700
    # the user's corrections flip the decision for the same kind of load
    assert winner(sig, 1540) == "mikro_ugn"
    # idempotent: learning again from the file's values gives the same result
    before = (dict(coffee.phases), coffee.tolerance_pct, coffee.duration)
    apply_learning(sig, base, db.labelled_energy_events(), TZ)
    assert (dict(coffee.phases), coffee.tolerance_pct, coffee.duration) == before
    # removing the labels restores the signature file
    for event_id in db.energy_labels():
        db.set_energy_label(event_id, None)
    apply_learning(sig, base, db.labelled_energy_events(), TZ)
    assert coffee.phases == {"L1": 1700} and coffee.tolerance_pct == 10 and coffee.priors == []


def test_not_an_appliance_becomes_a_hidden_signature(tmp_path):
    _, sig = setup(tmp_path)
    db = Database(":memory:")
    rows = [ev(d, 13, 0, 1150 + 10 * d, "kaffemaskin", minutes=20) for d in range(4)]
    insert(db, rows, ["none"] * 4)
    summary = apply_learning(sig, baseline(sig), db.labelled_energy_events(), TZ)
    other = [a for a in sig.appliances if a.learned]
    assert len(other) == 1 and other[0].id == "other_l1_1150" and summary["other_loads"][0]["power"] == 1165
    assert winner(sig, 1160, hour=13) == "other_l1_1150"
    # hidden: no sensors, not in the card
    assert not any("other_" in topic for topic, _ in discovery_configs(sig))


def test_accuracy_and_confusions():
    rows = [
        {"best": "mikro_ugn", "label": "kaffemaskin"}, {"best": "mikro_ugn", "label": "kaffemaskin"},
        {"best": "mikro_ugn", "label": "mikro_ugn"}, {"best": "tvattmaskin", "label": "tvattmaskin"},
        {"best": "unknown", "label": "none"}, {"best": "kaffemaskin", "label": "none"},
    ]
    acc = accuracy(rows, {"mikro_ugn": "Mikro"})
    assert acc["labels"] == 6 and acc["correct"] == 3 and acc["accuracy"] == 0.5
    micro = next(a for a in acc["appliances"] if a["id"] == "mikro_ugn")
    assert micro["precision"] == 0.33 and micro["recall"] == 1.0 and micro["name"] == "Mikro"
    assert acc["confusions"][0] == {"predicted": "mikro_ugn", "actual": "kaffemaskin", "n": 2}
    assert "precision" in render_learning(acc, None)


def test_feedback_event_from_the_card(tmp_path):
    path, _ = setup(tmp_path)
    db = Database(":memory:")
    svc = EnergyService(Settings(energy_signatures=str(path)), db, None, TZ)
    ids = insert(db, microwave_evenings(), [None] * 10)
    for event_id in ids:
        svc.on_event({"event_type": "hass_intel_feedback", "data": {"event_id": event_id, "label": "mikro_ugn"}})
    svc.on_event({"event_type": "hass_intel_feedback", "data": {"event_id": 99999, "label": "kaffemaskin"}})
    svc.on_event({"event_type": "hass_intel_feedback", "data": {"event_id": ids[0], "label": "bogus"}})
    assert len(db.energy_labels()) == 10
    assert svc.learning["appliances"]["mikro_ugn"]["n"] == 10
    assert svc.monitor.dis.by_id["mikro_ugn"].phases["L1"] < 1650       # the live model learned
    # the card sees the label on the run, with the model's original pick
    tl = svc.timeline(DAY0 + 9 * 86400 + 20 * 3600)
    micro = next(a for a in tl["appliances"] if a["id"] == "mikro_ugn")
    run = micro["runs"][0]
    assert run["lbl"] == "mikro_ugn" and run["was"] == "kaffemaskin" and run["p"] == 1.0 and run["id"] == ids[9]
    assert not next(a for a in tl["appliances"] if a["id"] == "kaffemaskin")["runs"]
    # clearing a label
    svc.on_event({"event_type": "hass_intel_feedback", "data": {"event_id": ids[9], "label": None}})
    assert ids[9] not in db.energy_labels()
    fb = feedback_digest(db, svc.monitor.sig, TZ)
    assert fb["labels"] == 9 and fb["accuracy"] == 0.0


def test_prune_keeps_labelled_events():
    db = Database(":memory:")
    ids = insert(db, [ev(0, 7, 0, 1500, "kaffemaskin"), ev(0, 8, 0, 1500, "kaffemaskin")], ["kaffemaskin", None])
    db.prune(DAY0 + 10 * 86400)
    assert [e["id"] for e in db.energy_events(0, 2e10)] == [ids[0]]
