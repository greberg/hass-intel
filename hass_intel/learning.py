"""Learning from labels: the user marks energy events as right, as another appliance, or as
"not one of the appliances" (in the timeline card), and the signatures move toward what
actually happens in the house.

It's a Bayesian-style blend, not a trained classifier: the signature file is the prior and
counts as PRIOR_WEIGHT observations, so ten labels move a parameter about two thirds of the
way. What is learned, per appliance with enough labels:
  - power (step size) and its spread (the tolerance), duration and time-of-day profile
And from "not an appliance" labels: recurring loads become their own hidden appliances
("other_..."), so they stop being claimed by a real one.

apply_learning() always starts from the signature file's values, so it can run again and
again (on every new label, and hourly) and on a live model without disturbing running loads.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime, tzinfo

from .nilm import UNKNOWN, Appliance, Signatures

NONE_LABEL = "none"           # "not one of my appliances"
PRIOR_WEIGHT = 5              # the signature file counts as this many observations
MIN_POWER_LABELS = 2          # power moves from this many labels
MIN_SPREAD_LABELS = 4         # tolerance and duration from this many
MIN_HOURLY_LABELS = 6         # time-of-day profile from this many
MIN_OTHER_LABELS = 3          # a recurring "not an appliance" load becomes its own appliance
OTHER_TOLERANCE = 0.12        # "not an appliance" events within ±12 % are the same load
TOL_RANGE = (4.0, 40.0)       # learned tolerance (σ in % of the power) is kept in this range
HOURLY_RANGE = (0.3, 3.0)


def baseline(sig: Signatures) -> dict[str, dict]:
    """The signature file's values, to learn from every time."""
    return {a.id: {"phases": dict(a.phases), "tolerance_pct": a.tolerance_pct, "duration": a.duration,
                   "priors": list(a.priors)} for a in sig.appliances if not a.learned}


def _truth(row: dict) -> str:
    return UNKNOWN if row["label"] == NONE_LABEL else row["label"]


def _hourly(hours: list[int], weight: float) -> list[float]:
    """Smoothed time-of-day profile, 1.0 = average, blended toward flat by `weight`."""
    counts = Counter(hours)
    raw = [counts.get(h, 0) for h in range(24)]
    smooth = [0.25 * raw[(h - 1) % 24] + 0.5 * raw[h] + 0.25 * raw[(h + 1) % 24] + 0.3 for h in range(24)]
    mean = sum(smooth) / 24
    lo, hi = HOURLY_RANGE
    return [round(min(max(1 + weight * (v / mean - 1), lo), hi), 2) for v in smooth]


def _stats(rows: list[dict], tz: tzinfo | None) -> dict:
    powers = [r["power"] for r in rows if r.get("power")]
    durations = [r["end"] - r["start"] for r in rows if r.get("end")]
    return {
        "n": len(rows), "powers": powers, "durations": durations,
        "hours": [datetime.fromtimestamp(r["start"], tz).hour for r in rows],
    }


def learned_parameters(base: dict, a: Appliance, st: dict) -> dict:
    """New phases/tolerance/duration/priors for one appliance from its labelled runs."""
    n = st["n"]
    w = n / (n + PRIOR_WEIGHT)
    out = {"phases": dict(base["phases"]), "tolerance_pct": base["tolerance_pct"],
           "duration": base["duration"], "priors": list(base["priors"]), "weight": round(w, 2), "n": n}
    powers = st["powers"]
    if a.any_combination or len(powers) < MIN_POWER_LABELS:
        return out
    sig_power = sum(base["phases"].values())
    mean = statistics.fmean(powers)
    scale = ((1 - w) * sig_power + w * mean) / sig_power if sig_power else 1.0
    out["phases"] = {p: round(v * scale) for p, v in base["phases"].items()}
    if len(powers) >= MIN_SPREAD_LABELS:
        if a.kind != "modulating":   # a modulating load's spread is its settings, not noise
            tol = 100 * statistics.pstdev(powers) / mean if mean else base["tolerance_pct"]
            tol = min(max(tol, TOL_RANGE[0]), TOL_RANGE[1])
            out["tolerance_pct"] = round((1 - w) * base["tolerance_pct"] + w * tol, 1)
        d = st["durations"]
        if len(d) >= MIN_SPREAD_LABELS:
            lo, typ, hi = base["duration"]
            typ = (1 - w) * typ + w * statistics.median(d)
            lo, hi = min(lo, 0.8 * min(d)), max(hi, 1.2 * max(d))
            out["duration"] = (round(lo), round(min(max(typ, lo), hi)), round(hi))
    if n >= MIN_HOURLY_LABELS:
        out["priors"] = list(base["priors"]) + [{"hourly": _hourly(st["hours"], w), "learned": True}]
    return out


def other_loads(rows: list[dict], tz: tzinfo | None, template: Appliance | None = None) -> list[Appliance]:
    """Recurring "not an appliance" events (same phases, similar power) as hidden appliances."""
    by_phases = defaultdict(list)
    for r in rows:
        if r["label"] == NONE_LABEL and r.get("power"):
            by_phases[tuple(sorted(r["phases"] or []))].append(r)
    out = []
    for phases, evs in sorted(by_phases.items()):
        evs.sort(key=lambda r: r["power"])
        clusters: list[list[dict]] = []
        for r in evs:
            if clusters and r["power"] <= statistics.fmean(x["power"] for x in clusters[-1]) * (1 + 2 * OTHER_TOLERANCE):
                clusters[-1].append(r)
            else:
                clusters.append([r])
        for c in clusters:
            if len(c) < MIN_OTHER_LABELS:
                continue
            st = _stats(c, tz)
            mean = statistics.fmean(st["powers"])
            per_phase = {p: round(statistics.fmean(abs((r["deltas"] or {}).get(p, 0)) for r in c)) for p in phases}
            tol = min(max(100 * statistics.pstdev(st["powers"]) / mean, 8.0), 25.0)
            d = st["durations"] or [600]
            label = "+".join(phases)
            out.append(Appliance(
                id=f"other_{label.lower().replace('+', '')}_{int(round(mean / 50) * 50)}",
                name=f"Annan last {int(round(mean, -1))} W {label}",
                phases=per_phase, tolerance_pct=round(tol, 1), kind="cycle",
                duration=(round(0.8 * min(d)), round(statistics.median(d)), round(1.2 * max(d))),
                priors=[{"hourly": _hourly(st["hours"], len(c) / (len(c) + PRIOR_WEIGHT)), "learned": True}]
                if len(c) >= MIN_HOURLY_LABELS else [],
                confidence="learned", learned=True,
            ))
    return out


def apply_learning(sig: Signatures, base: dict[str, dict], rows: list[dict], tz: tzinfo | None) -> dict:
    """Moves the (live) signatures toward the labelled runs. Returns a summary."""
    positives = defaultdict(list)
    for r in rows:
        if r["label"] != NONE_LABEL:
            positives[r["label"]].append(r)
    summary = {"labels": len(rows), "appliances": {}, "other_loads": []}
    for a in sig.appliances:
        if a.learned or a.id not in base:
            continue
        b = base[a.id]
        if a.id in positives:
            p = learned_parameters(b, a, _stats(positives[a.id], tz))
        else:
            p = {**b, "n": 0, "weight": 0.0}
        a.phases, a.tolerance_pct, a.duration, a.priors = p["phases"], p["tolerance_pct"], p["duration"], p["priors"]
        if p["n"]:
            summary["appliances"][a.id] = {
                "n": p["n"], "weight": p["weight"],
                "power": [round(sum(b["phases"].values())), round(sum(p["phases"].values()))],
                "tolerance_pct": [b["tolerance_pct"], p["tolerance_pct"]],
                "typical_min": [round(b["duration"][1] / 60, 1), round(p["duration"][1] / 60, 1)],
                "hourly": any(x.get("learned") for x in p["priors"]),
            }
    others = other_loads(rows, tz)
    sig.appliances[:] = [a for a in sig.appliances if not a.learned] + others
    summary["other_loads"] = [{"id": o.id, "name": o.name, "power": round(sum(o.phases.values()))} for o in others]
    return summary


def accuracy(rows: list[dict], names: dict[str, str] | None = None) -> dict:
    """How often the model's own pick (at the time) matched the label."""
    names = names or {}
    if not rows:
        return {"labels": 0}
    predicted = Counter()
    hits = Counter()
    actual = Counter()
    confusions = Counter()
    for r in rows:
        pred = r["best"] if not str(r["best"]).startswith("other_") else UNKNOWN
        truth = _truth(r)
        predicted[pred] += 1
        actual[truth] += 1
        if pred == truth:
            hits[pred] += 1
        else:
            confusions[(pred, truth)] += 1
    per = []
    for aid in sorted(set(predicted) | set(actual), key=lambda k: -(predicted[k] + actual[k])):
        per.append({
            "id": aid, "name": names.get(aid, "Okänd last" if aid == UNKNOWN else aid),
            "labelled": actual[aid], "predicted": predicted[aid], "correct": hits[aid],
            "precision": round(hits[aid] / predicted[aid], 2) if predicted[aid] else None,
            "recall": round(hits[aid] / actual[aid], 2) if actual[aid] else None,
        })
    return {
        "labels": len(rows), "correct": sum(hits.values()),
        "accuracy": round(sum(hits.values()) / len(rows), 2),
        "appliances": per,
        "confusions": [{"predicted": p, "actual": t, "n": n} for (p, t), n in confusions.most_common(8)],
    }


def render_learning(acc: dict, summary: dict | None) -> str:
    if not acc.get("labels"):
        return ("Inga märkta körningar ännu. Märk körningar som rätt eller fel i tidslinjekortet "
                "(öppna en rad och använd ✓ / ✎ / ✗).")
    lines = [f"Märkta körningar: {acc['labels']}, modellen hade rätt i {acc['correct']} "
             f"({acc['accuracy'] * 100:.0f} %)", "", "Träffsäkerhet per apparat (precision = när modellen sa X, "
             "hur ofta det var X; recall = när det var X, hur ofta modellen sa X):"]
    for a in acc["appliances"]:
        prec = f"{a['precision'] * 100:.0f} %" if a["precision"] is not None else "–"
        rec = f"{a['recall'] * 100:.0f} %" if a["recall"] is not None else "–"
        lines.append(f"  {a['name']:<34} märkta {a['labelled']:>3}  precision {prec:>5}  recall {rec:>5}")
    if acc["confusions"]:
        lines += ["", "Vanligaste förväxlingar (modellen sa → det var):"]
        lines += [f"  {c['predicted']} → {c['actual']}: {c['n']}" for c in acc["confusions"]]
    if summary:
        if summary["appliances"]:
            lines += ["", "Inlärt jämfört med signaturfilen (vikt = hur mycket märkningarna väger):"]
            for aid, s in summary["appliances"].items():
                lines.append(
                    f"  {aid:<24} {s['n']:>3} märkta, vikt {s['weight']:.2f}: effekt {s['power'][0]}→{s['power'][1]} W, "
                    f"tolerans {s['tolerance_pct'][0]}→{s['tolerance_pct'][1]} %, typisk tid "
                    f"{s['typical_min'][0]}→{s['typical_min'][1]} min{', dygnsprofil' if s['hourly'] else ''}")
        if summary["other_loads"]:
            lines += ["", "Återkommande laster som inte är någon av apparaterna (egna dolda signaturer):"]
            lines += [f"  {o['name']}" for o in summary["other_loads"]]
    return "\n".join(lines)


def copy_signatures(sig: Signatures) -> Signatures:
    """A copy whose appliances can be changed without touching the original."""
    return replace(sig, appliances=[replace(a, phases=dict(a.phases), priors=list(a.priors)) for a in sig.appliances])
