"""Probabilistic energy disaggregation (NILM) on per-phase power.

Pipeline (see HANDOFF design):
  1. untracked power per phase = phase power - measured loads on that phase (floored at 0)
  2. step detection per phase: median before vs after a candidate point, the new level must
     hold for settle_s
  3. steps on several phases within group_window_s become one event (3-phase / 2-phase loads)
  4. each rising event is scored against the signature library: exact phase pattern, power
     likelihood (normal around the signature), time-of-day/alarm priors, plus "unknown"
  5. tracking: a falling event of similar size on the same phases closes the active event;
     the duration likelihood then refines the probabilities. Thermostat loads may cycle.
  6. per appliance: power = measured step size when the best match is above the publish
     threshold, otherwise signature power x probability.

Pure logic, no I/O: feed samples with add_sample(), call tick() regularly.
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Iterable

import yaml

UNKNOWN = "unknown"
PHASES = ("L1", "L2", "L3")
UNIFORM_RANGE_W = 5000.0     # density of the "unknown" hypothesis per phase: 1/5000 W
CONTINUATION_BOOST = 3.0     # a thermostat load that just switched off is likely to switch on again
MAX_INTEGRATION_GAP_S = 300  # like max_sub_interval: never integrate across longer gaps
MODULATING_FACTOR = 0.4      # likelihood of a no-power-model load relative to "unknown"
# "unknown" has no duration model; this is about the average of an appliance's duration
# likelihood over its plausible range, so finishing doesn't systematically favour appliances
UNKNOWN_DURATION_LIKELIHOOD = 0.6
ALREADY_ON_FACTOR = 0.1      # candidate already explains another running load
HINT_ON_WEIGHT = 10.0         # appliance reports it is running
HINT_OFF_WEIGHT = 0.05        # appliance reports it is idle
MODULATION_SHARE = 0.85        # a falling step smaller than this share of the level is a modulation


def modulation_factor(a: Appliance | None, modulations: int) -> float:
    """Evidence from power changes while the load stays on (an induction zone stepping down).
    Modulating loads become more likely, on/off loads (thermostats, ovens) less likely."""
    m = min(modulations, 2)
    if m == 0:
        return 1.0
    kind = a.kind if a else "unknown"
    if kind == "modulating":
        return 1 + 1.5 * m
    if kind == "thermostat":
        return 0.5 ** m
    if kind == "cycle":
        return 0.8 ** m
    return 1.0


# -- configuration --------------------------------------------------------------

@dataclass
class Detection:
    min_step_w: float = 250
    window_s: float = 30
    settle_s: float = 20
    group_window_s: float = 10
    ramp_window_s: float = 45     # same-phase steps in the same direction within this = one ramp
    publish_threshold: float = 0.7
    unknown_weight: float = 1.0


@dataclass
class Appliance:
    id: str
    name: str
    phases: dict[str, float]
    tolerance_pct: float = 10
    kind: str = "cycle"
    duration: tuple[float, float, float] = (60, 600, 7200)
    priors: list[dict] = field(default_factory=list)
    confidence: str = "unknown"
    any_combination: bool = False
    group: str | None = None       # e.g. induction hob sections roll up into one sensor
    hint: dict | None = None       # {entity, on: [states], off: [states]} from the appliance itself
    icon: str | None = None        # mdi icon for dashboards; guessed from the id/name when missing
    learned: bool = False          # created from labels ("not a machine"), never published

    def hint_factor(self, states: dict[str, str]) -> float:
        """A status sensor on the appliance (e.g. Home Connect operation state) as evidence."""
        if not self.hint or self.hint.get("entity") not in states:
            return 1.0
        state = states[self.hint["entity"]]
        if state in self.hint.get("on", []):
            return float(self.hint.get("on_weight", HINT_ON_WEIGHT))
        if state in self.hint.get("off", []):
            return float(self.hint.get("off_weight", HINT_OFF_WEIGHT))
        return 1.0

    @property
    def power(self) -> float:
        return sum(self.phases.values())

    @property
    def phase_unknown(self) -> bool:
        return UNKNOWN in self.phases

    def prior(self, hour: int, alarm: str | None) -> float:
        w = 1.0
        for p in self.priors:
            if "hours" in p:
                lo, hi = p["hours"]
                if (lo <= hour < hi) if lo <= hi else (hour >= lo or hour < hi):
                    w *= float(p.get("weight", 1))
            elif "hourly" in p:            # learned from labels: 24 factors
                w *= float(p["hourly"][hour % 24])
            elif "alarm" in p and alarm is not None and alarm == p["alarm"]:
                w *= float(p.get("weight", 1))
        return w

    def duration_likelihood(self, seconds: float, finished: bool) -> float:
        lo, typ, hi = self.duration
        if not finished:  # still running: only penalise when it already ran too long
            return 1.0 if seconds <= hi else 0.05
        if seconds < lo or seconds > hi:
            return 0.05
        if seconds <= typ:
            return 0.3 + 0.7 * (seconds - lo) / max(typ - lo, 1)
        return 0.3 + 0.7 * (hi - seconds) / max(hi - typ, 1)


@dataclass
class Signatures:
    phases: dict[str, str]                 # L1 -> sensor entity
    measured: dict[str, list[str]]         # L1/L2/L3/three_phase -> measured load entities
    detection: Detection
    appliances: list[Appliance]
    alarm_entity: str | None = None
    baseline_only: list[str] = field(default_factory=list)
    groups: dict[str, str] = field(default_factory=dict)   # group id -> display name

    def group_members(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for a in self.appliances:
            if a.group:
                out.setdefault(a.group, []).append(a.id)
        return out

    @property
    def watched_entities(self) -> set[str]:
        out = set(self.phases.values())
        for ents in self.measured.values():
            out.update(ents)
        if self.alarm_entity:
            out.add(self.alarm_entity)
        return out | self.hint_entities

    @property
    def hint_entities(self) -> set[str]:
        return {a.hint["entity"] for a in self.appliances if a.hint}


def _parse_hint(raw) -> dict | None:
    if not isinstance(raw, dict) or not raw.get("entity"):
        return None
    # YAML 1.1 reads unquoted on/off keys as booleans; accept both spellings
    on = raw.get("on") if "on" in raw else raw.get(True)
    off = raw.get("off") if "off" in raw else raw.get(False)
    clean = {k: v for k, v in raw.items() if not isinstance(k, bool)}
    return {**clean, "on": [str(s) for s in on or []], "off": [str(s) for s in off or []]}


def load_signatures(path: str | Path) -> Signatures:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    det = Detection(**{k: v for k, v in (raw.get("detection") or {}).items() if k in Detection.__dataclass_fields__})
    appliances = []
    for a in raw.get("appliances") or []:
        phases = dict(a.get("phases") or {})
        any_comb = bool(phases.pop("any_combination", False))
        d = a.get("duration_s") or {}
        appliances.append(Appliance(
            id=str(a["id"]), name=str(a.get("name") or a["id"]),
            phases={str(k): float(v) for k, v in phases.items()},
            tolerance_pct=float(a.get("tolerance_pct", 10)), kind=str(a.get("kind", "cycle")),
            duration=(float(d.get("min", 60)), float(d.get("typical", 600)), float(d.get("max", 7200))),
            priors=list(a.get("priors") or []), confidence=str(a.get("confidence", "unknown")),
            any_combination=any_comb, group=a.get("group"),
            hint=_parse_hint(a.get("hint")), icon=a.get("icon"),
        ))
    measured = {str(k): list(v or []) for k, v in (raw.get("measured") or {}).items()}
    groups = {str(k): str(v) for k, v in (raw.get("groups") or {}).items()}
    for a in appliances:
        if a.group and a.group not in groups:
            groups[a.group] = a.group.replace("_", " ").capitalize()
    return Signatures(
        phases={str(k): str(v) for k, v in (raw.get("phases") or {}).items()},
        measured=measured, detection=det, appliances=appliances,
        alarm_entity=raw.get("alarm_entity"), baseline_only=list(raw.get("baseline_only") or []),
        groups=groups,
    )


# -- step detection ---------------------------------------------------------------

@dataclass
class Step:
    phase: str
    ts: float
    delta: float
    before: float
    after: float


class PhaseDetector:
    """Detects lasting level changes in one phase's untracked power."""

    def __init__(self, phase: str, det: Detection):
        self.phase = phase
        self.det = det
        self.samples: deque[tuple[float, float]] = deque()
        self.evaluated_until = -math.inf
        self.last_step = -math.inf

    def add(self, ts: float, value: float) -> list[Step]:
        d = self.det
        if self.samples and ts <= self.samples[-1][0]:
            return []
        self.samples.append((ts, value))
        horizon = ts - (d.window_s + d.settle_s + 120)
        while self.samples and self.samples[0][0] < horizon:
            self.samples.popleft()
        steps = []
        for tc, _ in list(self.samples):
            if tc <= self.evaluated_until:
                continue
            if tc > ts - d.settle_s:
                break
            self.evaluated_until = tc
            # The "before" level starts at the previous step, so quick successive steps (a hob
            # ramping up) are each detected without double-counting the earlier one
            before = [v for t, v in self.samples if max(tc - d.window_s, self.last_step) <= t < tc]
            after = [v for t, v in self.samples if tc <= t <= tc + d.settle_s]
            if len(before) < 2 or len(after) < 2:
                continue
            b, a = statistics.median(before), statistics.median(after)
            delta = a - b
            if abs(delta) < d.min_step_w:
                continue
            mid = b + delta / 2
            # the new level must hold for the whole settle period, and the old level must have
            # been stable before it (otherwise the "step" is just the end of a short blip)
            if delta > 0 and (min(after) < mid or max(before) > mid):
                continue
            if delta < 0 and (max(after) > mid or min(before) < mid):
                continue
            steps.append(Step(self.phase, tc, delta, b, a))
            self.last_step = tc
        return steps


@dataclass
class Event:
    ts: float
    deltas: dict[str, float]

    @property
    def sign(self) -> int:
        return 1 if sum(self.deltas.values()) > 0 else -1

    @property
    def power(self) -> float:
        return sum(abs(v) for v in self.deltas.values())

    @property
    def phase_set(self) -> frozenset:
        return frozenset(self.deltas)


class Grouper:
    """Steps of the same sign on different phases within group_window_s form one event, and
    consecutive same-sign steps on one phase within ramp_window_s add up (a ramp)."""

    def __init__(self, group_window_s: float, ramp_window_s: float = 0, report_delay_s: float = 0):
        self.window = group_window_s
        self.ramp = ramp_window_s
        # steps reach the grouper report_delay_s after they happened (the settle check), so
        # wait that long on top of the windows before an event is complete
        self.delay = report_delay_s
        self.pending: list[Step] = []

    def add(self, steps: Iterable[Step]) -> None:
        self.pending.extend(steps)
        self.pending.sort(key=lambda s: s.ts)

    def flush(self, now: float) -> list[Event]:
        events = []
        while self.pending and now - self.pending[0].ts >= max(self.window, self.ramp) + self.delay:
            first = self.pending.pop(0)
            deltas = {first.phase: first.delta}
            last = {first.phase: first.ts}
            rest = []
            for s in self.pending:
                same_sign = (s.delta > 0) == (first.delta > 0)
                if same_sign and s.phase in last and s.ts - last[s.phase] <= self.ramp:
                    deltas[s.phase] += s.delta
                    last[s.phase] = s.ts
                elif same_sign and s.phase not in deltas and s.ts - first.ts <= self.window:
                    deltas[s.phase] = s.delta
                    last[s.phase] = s.ts
                else:
                    rest.append(s)
            self.pending = rest
            events.append(Event(first.ts, deltas))
        return events


# -- matching ---------------------------------------------------------------------

def _normal(x: float, mu: float, sigma: float) -> float:
    sigma = max(sigma, 1.0)
    z = (x - mu) / sigma
    return math.exp(-0.5 * z * z) / (sigma * math.sqrt(2 * math.pi))


def power_likelihood(a: Appliance, event: Event) -> float:
    """P(observed step | appliance); 0 when the phase pattern doesn't fit."""
    n = len(event.deltas)
    if a.any_combination:
        # Modulating multi-zone load without a power model: kept below "unknown", so it can
        # gain probability from its priors but never wins on time of day alone
        return MODULATING_FACTOR * (1 / UNIFORM_RANGE_W) ** n if event.power >= 800 else 0.0
    if a.phase_unknown:
        if n != 1:
            return 0.0
        mu = a.phases[UNKNOWN]
        return _normal(event.power, mu, mu * a.tolerance_pct / 100)
    if set(a.phases) != set(event.deltas):
        return 0.0
    like = 1.0
    for phase, mu in a.phases.items():
        like *= _normal(abs(event.deltas[phase]), mu, mu * a.tolerance_pct / 100)
    return like


def score_event(event: Event, appliances: list[Appliance], hour: int, alarm: str | None,
                recently_off: dict[str, float], det: Detection,
                hints: dict[str, str] | None = None) -> dict[str, float]:
    """Unnormalised score (likelihood x prior) per appliance id plus 'unknown'."""
    scores = {}
    for a in appliances:
        like = power_likelihood(a, event)
        if like <= 0:
            continue
        prior = a.prior(hour, alarm) * a.hint_factor(hints or {})
        if a.kind == "thermostat" and a.id in recently_off:
            gap = event.ts - recently_off[a.id]
            if 0 <= gap <= 3 * a.duration[1]:
                prior *= CONTINUATION_BOOST
        scores[a.id] = like * prior
    scores[UNKNOWN] = (1 / UNIFORM_RANGE_W) ** len(event.deltas) * det.unknown_weight
    return scores


def normalize(scores: dict[str, float]) -> dict[str, float]:
    total = sum(scores.values())
    if total <= 0:
        return {UNKNOWN: 1.0}
    return {k: v / total for k, v in sorted(scores.items(), key=lambda kv: -kv[1])}


# -- tracking ---------------------------------------------------------------------

@dataclass
class ActiveLoad:
    id: int
    event: Event
    base: dict[str, float]          # unnormalised scores at switch-on
    probs: dict[str, float]
    below_since: float | None = None
    level: float = 0.0              # current power, follows modulation steps
    modulations: int = 0
    level_history: list = field(default_factory=list)   # [(ts, level)] for exact energy

    def __post_init__(self):
        if not self.level:
            self.level = self.event.power
        if not self.level_history:
            self.level_history = [(self.event.ts, self.level)]

    def set_level(self, ts: float, level: float) -> None:
        self.level = max(level, 0.0)
        self.level_history.append((ts, self.level))

    @property
    def best(self) -> tuple[str, float]:
        k = max(self.probs, key=self.probs.get)
        return k, self.probs[k]


@dataclass
class ClosedLoad:
    id: int
    start: float
    end: float
    deltas: dict[str, float]
    probs: dict[str, float]
    reason: str
    level_history: list = field(default_factory=list)

    @property
    def best(self) -> tuple[str, float]:
        k = max(self.probs, key=self.probs.get)
        return k, self.probs[k]


def energy_between(history: list, start: float, end: float) -> float:
    """kWh of a step-shaped power history [(ts, W), ...] between start and end."""
    if end <= start or not history:
        return 0.0
    total = 0.0
    for i, (ts, w) in enumerate(history):
        seg_end = history[i + 1][0] if i + 1 < len(history) else math.inf
        lo, hi = max(ts, start), min(seg_end, end)
        if hi > lo:
            total += w * (hi - lo)
    return total / 3_600_000


class Disaggregator:
    """Holds state across samples: detectors, grouping, active loads, per-appliance output."""

    def __init__(self, sig: Signatures, tz: tzinfo | None = None):
        self.sig = sig
        self.tz = tz
        self.by_id = {a.id: a for a in sig.appliances}
        self.detectors = {p: PhaseDetector(p, sig.detection) for p in sig.phases}
        self.grouper = Grouper(sig.detection.group_window_s, sig.detection.ramp_window_s,
                               sig.detection.settle_s + 10)
        self.active: list[ActiveLoad] = []
        self.closed: list[ClosedLoad] = []      # drained by the caller
        self.recently_off: dict[str, float] = {}
        self.alarm: str | None = None
        self.hints: dict[str, str] = {}   # hint entity -> current state
        self.untracked: dict[str, float] = {}
        self._next_id = 1
        self.unmatched_off = 0

    # -- input
    def add_sample(self, phase: str, ts: float, untracked_w: float) -> None:
        self.untracked[phase] = untracked_w
        self.grouper.add(self.detectors[phase].add(ts, untracked_w))

    def _hour(self, ts: float) -> int:
        return datetime.fromtimestamp(ts, self.tz).hour

    # -- processing
    def tick(self, now: float) -> None:
        for event in self.grouper.flush(now):
            if event.sign > 0:
                self._switch_on(event)
            else:
                self._switch_off(event)
        self._refresh(now)

    def _modulating_mass(self, load: ActiveLoad) -> float:
        return sum(p for k, p in load.probs.items()
                   if k in self.by_id and self.by_id[k].kind == "modulating")

    def _switch_on(self, event: Event) -> None:
        for load in sorted(self.active, key=lambda a: -a.event.ts):
            if load.event.phase_set != event.phase_set:
                continue
            # Back up after a modulation step down (e.g. boost again): same load, not a new one
            if load.modulations and load.level + event.power <= load.event.power * 1.15 + 150:
                load.set_level(event.ts, load.level + event.power)
                return
            # A small step up while a likely-modulating load runs: the user turned it up
            if self._modulating_mass(load) >= 0.3 and event.power <= 0.5 * load.level:
                load.set_level(event.ts, load.level + event.power)
                load.modulations += 1
                return
        base = score_event(event, self.sig.appliances, self._hour(event.ts), self.alarm,
                           self.recently_off, self.sig.detection, self.hints)
        # An appliance can't switch on while it is already on: an appliance that confidently
        # explains a running load is a poor candidate for this one
        for load in self.active:
            busy, p = load.best
            if busy in base and busy != UNKNOWN and p >= 0.5:
                base[busy] *= ALREADY_ON_FACTOR
        self.active.append(ActiveLoad(self._next_id, event, base, normalize(base)))
        self._next_id += 1

    def _switch_off(self, event: Event) -> None:
        size = event.power

        def mismatch(a: ActiveLoad) -> float:  # vs the current level or the original step
            return min(abs(a.level - size), abs(a.event.power - size))

        fits = [
            a for a in self.active
            if a.event.phase_set == event.phase_set and mismatch(a) <= max(0.25 * a.level, 150)
        ]
        if fits:
            load = min(fits, key=lambda a: (mismatch(a), -a.event.ts))
            self._close(load, event.ts, "off_step")
            return
        # One step down the size of two running loads together: both ended (or one load's
        # level was split, e.g. a hob turned up by a small step that became its own load)
        same = [a for a in self.active if a.event.phase_set == event.phase_set]
        pairs = [
            (a, b) for i, a in enumerate(same) for b in same[i + 1:]
            if abs(a.level + b.level - size) <= max(0.15 * size, 150)
        ]
        if pairs:
            a, b = min(pairs, key=lambda ab: abs(ab[0].level + ab[1].level - size))
            self._close(a, event.ts, "off_step_pair")
            self._close(b, event.ts, "off_step_pair")
            return
        # A smaller step down while the load keeps running: modulation
        stepping = [
            a for a in self.active
            if a.event.phase_set == event.phase_set and size < MODULATION_SHARE * a.level
        ]
        if stepping:
            load = max(stepping, key=lambda a: a.event.ts)
            load.set_level(event.ts, load.level - size)
            load.modulations += 1
            return
        # Loose match: level tracking drifts with modulation, so a step of roughly the load's
        # size still ends it rather than leaving a phantom load running for hours
        loose = [
            a for a in self.active
            if a.event.phase_set == event.phase_set and 0.6 * a.level <= size <= 1.7 * a.level
        ]
        if loose:
            load = min(loose, key=lambda a: abs(math.log(size / max(a.level, 1))))
            self._close(load, event.ts, "off_step_loose")
            return
        self.unmatched_off += 1

    def _close(self, load: ActiveLoad, ts: float, reason: str) -> None:
        duration = ts - load.event.ts
        final = {}
        for k, v in load.base.items():
            a = self.by_id.get(k)
            final[k] = (v * (a.duration_likelihood(duration, True) if a else UNKNOWN_DURATION_LIKELIHOOD)
                        * modulation_factor(a, load.modulations))
        probs = normalize(final)
        self.active.remove(load)
        closed = ClosedLoad(load.id, load.event.ts, ts, dict(load.event.deltas), probs, reason,
                            list(load.level_history))
        self.closed.append(closed)
        best, p = closed.best
        if best != UNKNOWN and p >= 0.5:
            self.recently_off[best] = ts

    def _refresh(self, now: float) -> None:
        for load in list(self.active):
            elapsed = now - load.event.ts
            scores = {}
            for k, v in load.base.items():
                a = self.by_id.get(k)
                scores[k] = (v * (a.duration_likelihood(elapsed, False) if a else 1.0)
                             * modulation_factor(a, load.modulations))
            load.probs = normalize(scores)
            # the load is clearly gone when every phase dropped well below its current level
            ratio = load.level / load.event.power if load.event.power else 1.0
            gone = all(
                self.untracked.get(p, 0) < 0.4 * abs(d) * ratio for p, d in load.event.deltas.items()
            )
            if gone:
                load.below_since = load.below_since or now
                # wait longer than step detection + grouping, so a real off step closes it first
                det = self.sig.detection
                if now - load.below_since >= 2 * det.settle_s + max(det.group_window_s, det.ramp_window_s) + 20:
                    self._close(load, load.below_since, "level_drop")
                    continue
            else:
                load.below_since = None
            longest = max((self.by_id[k].duration[2] for k in load.base if k in self.by_id), default=0)
            if elapsed > max(1.5 * longest, 6 * 3600):
                self._close(load, now, "timeout")

    # -- output
    def appliance_state(self) -> dict[str, dict]:
        """Per appliance: current estimated power (W) and probability of being on."""
        thr = self.sig.detection.publish_threshold
        out = {a.id: {"power": 0.0, "probability": 0.0} for a in self.sig.appliances}
        out[UNKNOWN] = {"power": 0.0, "probability": 0.0}
        for load in self.active:
            best, best_p = load.best
            for k, p in load.probs.items():
                a = self.by_id.get(k)
                if k == best and p >= thr:
                    w = load.level
                elif a is not None and not a.any_combination:
                    w = min(a.power, load.level * 1.25) * p
                else:
                    w = load.level * p
                out[k]["power"] += w
                out[k]["probability"] = max(out[k]["probability"], p)
        return out

    def drain_closed(self) -> list[ClosedLoad]:
        closed, self.closed = self.closed, []
        return closed


def untracked_power(phase: str, values: dict[str, float], sig: Signatures) -> float:
    """Phase power minus measured loads on it (3-phase loads count a third), floored at 0."""
    total = values.get(sig.phases[phase], 0.0)
    tracked = sum(values.get(e, 0.0) for e in sig.measured.get(phase, []))
    tracked += sum(values.get(e, 0.0) for e in sig.measured.get("three_phase", [])) / 3
    return max(total - tracked, 0.0)
