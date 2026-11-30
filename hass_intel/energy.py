"""Live energy disaggregation service, publishing and the energy part of the digest.

Runs inside `hass_intel run`: the collector hands every raw HA event to on_event() before
any throttling, so the per-phase sensors keep their ~10 s resolution. Every few seconds the
disaggregator advances, energy is integrated (left Riemann, gaps capped like
max_sub_interval) and per-appliance sensors are published to Home Assistant, via MQTT
discovery or, without a broker, through HA's REST API.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import os
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime, tzinfo
from pathlib import Path

from .config import Settings
from .db import Database
from .ha_client import HAClient
from .learning import NONE_LABEL, accuracy, apply_learning, baseline
from .timeline import TIMELINE_ENTITY, appliance_icon, day_timeline
from .nilm import (
    MAX_INTEGRATION_GAP_S, UNKNOWN, ClosedLoad, Disaggregator, Signatures, energy_between,
    load_signatures, untracked_power,
)

log = logging.getLogger(__name__)

TICK_S = 5
# Appliance energy is booked per load from its level history, split by the final probabilities
# when it ends. Long loads get interim bookings so counters keep moving.
INTERIM_AFTER_S = 900
INTERIM_LAG_S = 300
FLUSH_S = 60
REPUBLISH_S = 300
STATE_TOPIC = "hass_intel/energy/{id}/state"
TIMELINE_STATE_TOPIC = "hass_intel/energy/timeline/state"
TIMELINE_ATTR_TOPIC = "hass_intel/energy/timeline/attributes"
TIMELINE_S = 60
FEEDBACK_EVENT = "hass_intel_feedback"
RELEARN_S = 3600
AVAILABILITY_TOPIC = "hass_intel/energy/status"
DEVICE = {"identifiers": ["hass_intel_energy"], "name": "Hass-intel energi",
          "manufacturer": "hass-intel", "model": "Energidisaggregering (NILM)"}


def to_watts(state, unit: str | None) -> float | None:
    try:
        value = float(state)
    except (TypeError, ValueError):
        return None  # unavailable/unknown: keep the last good value instead
    return value * 1000 if (unit or "").strip() == "kW" else value


# -- live monitor -----------------------------------------------------------------

class EnergyMonitor:
    def __init__(self, sig: Signatures, db: Database, tz: tzinfo | None):
        self.sig = sig
        self.db = db
        self.tz = tz
        self.dis = Disaggregator(sig, tz)
        self.values: dict[str, float] = {}
        self.phase_of = {entity: phase for phase, entity in sig.phases.items()}
        self.totals: dict[str, float] = db.energy_totals()
        self.pending_daily: Counter = Counter()
        self.last_tick: float | None = None
        self.last_power: dict[str, float] = {}
        self.booked_until: dict[int, float] = {}
        self.samples: Counter = Counter()          # phase samples received, for diagnostics
        self.last_sample: dict[str, float] = {}
        self.events_seen = 0

    def on_state(self, entity_id: str, ts: float, state, unit: str | None = None) -> None:
        if entity_id == self.sig.alarm_entity:
            self.dis.alarm = str(state)
            return
        if entity_id in self.sig.hint_entities:
            self.dis.hints[entity_id] = str(state)
            return
        watts = to_watts(state, unit)
        if watts is None:
            return
        self.values[entity_id] = watts
        phase = self.phase_of.get(entity_id)
        if phase:
            self.samples[phase] += 1
            self.last_sample[phase] = ts
            self.dis.add_sample(phase, ts, untracked_power(phase, self.values, self.sig))

    def missing_inputs(self) -> set[str]:
        need = set(self.sig.phases.values()) | {e for ents in self.sig.measured.values() for e in ents}
        return need - set(self.values)

    def prime(self, entities: dict[str, dict]) -> None:
        """Seed values from the last registry sync, so slow-changing loads are subtracted."""
        for eid in self.sig.hint_entities - set(self.dis.hints):
            if (entities.get(eid) or {}).get("state") is not None:
                self.dis.hints[eid] = str(entities[eid]["state"])
        if self.sig.alarm_entity and self.dis.alarm is None and entities.get(self.sig.alarm_entity):
            self.dis.alarm = str(entities[self.sig.alarm_entity].get("state"))
        for eid in self.missing_inputs():
            e = entities.get(eid)
            if e:
                w = to_watts(e.get("state"), e.get("unit"))
                if w is not None:
                    self.values[eid] = w

    def powers(self) -> dict[str, float]:
        out = {}
        for aid, st in self.dis.appliance_state().items():
            out[f"appliance:{aid}"] = st["power"]
        for phase, entity in self.sig.phases.items():
            if entity in self.values:
                out[f"phase:{phase}"] = self.values[entity]
                out[f"untracked:{phase}"] = untracked_power(phase, self.values, self.sig)
        for group, ents in self.sig.measured.items():
            for e in ents:
                if e in self.values:
                    out[f"measured:{e}"] = self.values[e]
        return out

    def tick(self, now: float) -> list[ClosedLoad]:
        self._integrate(now)
        self.dis.tick(now)
        closed = self.dis.drain_closed()
        self.events_seen += len(closed)
        self._book_appliance_energy(now, closed)
        if closed:
            self.db.insert_energy_events(event_row(c) for c in closed)
            for c in closed:
                name, p = c.best
                log.info("Energy event %s %s: %s (%.0f%%), %.0f W, %.0f min",
                         "+".join(sorted(c.deltas)), datetime.fromtimestamp(c.start, self.tz).strftime("%H:%M"),
                         name, p * 100, sum(abs(v) for v in c.deltas.values()), (c.end - c.start) / 60)
        self.last_power = self.powers()
        return closed

    def _add(self, key: str, kwh: float, ts: float) -> None:
        if kwh > 0:
            day = datetime.fromtimestamp(ts, self.tz).strftime("%Y-%m-%d")
            self.totals[key] = self.totals.get(key, 0.0) + kwh
            self.pending_daily[(day, key)] += kwh

    def _integrate(self, now: float) -> None:
        """Measured quantities (phases, untracked, measured loads): left Riemann per tick."""
        if self.last_tick is not None:
            dt = min(max(now - self.last_tick, 0), MAX_INTEGRATION_GAP_S)
            for key, watts in self.last_power.items():
                if not key.startswith("appliance:"):
                    self._add(key, watts * dt / 3_600_000, now)
        self.last_tick = now

    def _book(self, load_id: int, history: list, probs: dict[str, float], start: float, end: float) -> None:
        kwh = energy_between(history, start, end)
        for aid, p in probs.items():
            self._add(f"appliance:{aid}", kwh * p, end)
        self.booked_until[load_id] = end

    def _book_appliance_energy(self, now: float, closed: list[ClosedLoad]) -> None:
        for c in closed:
            self._book(c.id, c.level_history, c.probs, self.booked_until.pop(c.id, c.start), c.end)
            self.booked_until.pop(c.id, None)
        for load in self.dis.active:
            since = self.booked_until.get(load.id, load.event.ts)
            if now - since > INTERIM_AFTER_S:
                self._book(load.id, load.level_history, load.probs, since, now - INTERIM_LAG_S)

    def status(self, now: float) -> tuple[str, list[str]]:
        """One-line health summary plus problems worth a warning."""
        problems = []
        parts = []
        for phase, entity in self.sig.phases.items():
            last = self.last_sample.get(phase)
            age = f"{now - last:.0f}s ago" if last else "never"
            parts.append(f"{phase} {self.samples[phase]} samples (last {age})")
            if not last:
                problems.append(f"no data from {entity} ({phase}): wrong entity id?")
            elif now - last > 600:
                problems.append(f"{entity} ({phase}) silent for {(now - last) / 60:.0f} min")
        missing = sorted(self.missing_inputs() - set(self.sig.phases.values()))
        if missing:
            problems.append("no value yet for measured loads: " + ", ".join(missing))
        line = "; ".join(parts) + f"; active loads {len(self.dis.active)}; finished loads {self.events_seen}"
        if self.dis.hints:
            line += "; hints " + ", ".join(f"{e}={s}" for e, s in sorted(self.dis.hints.items()))
        for e in sorted(self.sig.hint_entities - set(self.dis.hints)):
            problems.append(f"no state yet for hint {e}")
        return line, problems

    def flush(self) -> None:
        self.db.add_energy_daily(dict(self.pending_daily))
        self.pending_daily.clear()
        self.db.save_energy_totals(self.totals)

    def snapshot(self) -> dict:
        state = self.dis.appliance_state()
        appliances = []
        for a in self.sig.appliances + [None]:
            if a is not None and a.learned:
                continue
            aid = a.id if a else UNKNOWN
            st = state.get(aid, {"power": 0.0, "probability": 0.0})
            appliances.append({
                "id": aid, "name": a.name if a else "Okänd last",
                "power": round(st["power"]), "probability": round(st["probability"], 2),
                "energy": round(self.totals.get(f"appliance:{aid}", 0.0), 3),
            })
        by_id = {a["id"]: a for a in appliances}
        for gid, members in self.sig.group_members().items():
            rows = [by_id[m] for m in members if m in by_id]
            appliances.append({
                "id": gid, "name": self.sig.groups.get(gid, gid), "group": True, "members": members,
                "power": round(sum(r["power"] for r in rows)),
                "probability": max((r["probability"] for r in rows), default=0.0),
                "energy": round(sum(self.totals.get(f"appliance:{m}", 0.0) for m in members), 3),
            })
        active = [{
            "since": load.event.ts, "deltas": {p: round(v) for p, v in load.event.deltas.items()},
            "candidates": [{"id": k, "p": round(v, 2)} for k, v in list(load.probs.items())[:3]],
        } for load in self.dis.active]
        phases = {
            p: {"power": round(self.values.get(e, 0)), "untracked": round(untracked_power(p, self.values, self.sig))}
            for p, e in self.sig.phases.items()
        }
        return {"appliances": appliances, "active": active, "phases": phases,
                "missing_inputs": sorted(self.missing_inputs()), "alarm": self.dis.alarm,
                "samples": dict(self.samples), "finished_loads": self.events_seen}


def event_row(c: ClosedLoad) -> dict:
    best, p = c.best
    return {
        "start": c.start, "end": c.end, "phases": sorted(c.deltas),
        "deltas": {k: round(v) for k, v in c.deltas.items()},
        "power": round(sum(abs(v) for v in c.deltas.values())),
        "best": best, "best_prob": round(p, 3),
        "probs": {k: round(v, 3) for k, v in list(c.probs.items())[:5]}, "reason": c.reason,
        "kwh": round(energy_between(c.level_history, c.start, c.end), 4) if c.level_history else None,
    }


# -- publishing -------------------------------------------------------------------

def published_objects(snapshot: dict) -> dict[str, dict]:
    """object id -> values, as published to HA."""
    out = {a["id"]: {"power": a["power"], "probability": a["probability"], "energy": a["energy"]}
           for a in snapshot["appliances"]}
    for phase, v in snapshot["phases"].items():
        out[f"untracked_{phase.lower()}"] = {"power": v["untracked"]}
    return out


def discovery_configs(sig: Signatures, prefix: str = "homeassistant") -> list[tuple[str, dict]]:
    """MQTT discovery messages: power, probability and energy per appliance, untracked per phase."""
    configs = []
    avail = {"availability_topic": AVAILABILITY_TOPIC, "device": DEVICE}
    real = [a for a in sig.appliances if not a.learned]
    icons = {a.id: appliance_icon(a) for a in real}
    items = [(a.id, a.name) for a in real] + list(sig.groups.items()) + [(UNKNOWN, "Okänd last")]
    for aid, name in items:
        state_topic = STATE_TOPIC.format(id=aid)
        for kind, extra in (
            ("power", {"unit_of_measurement": "W", "device_class": "power", "state_class": "measurement"}),
            ("probability", {"state_class": "measurement", "suggested_display_precision": 2,
                             "icon": "mdi:chart-bell-curve"}),
            ("energy", {"unit_of_measurement": "kWh", "device_class": "energy",
                        "state_class": "total_increasing", "suggested_display_precision": 2}),
        ):
            label = {"power": "effekt", "probability": "sannolikhet", "energy": "energi"}[kind]
            if kind != "probability" and aid in icons:
                extra = {**extra, "icon": icons[aid]}
            configs.append((f"{prefix}/sensor/hass_intel_{aid}_{kind}/config", {
                "name": f"{name} {label}", "unique_id": f"hass_intel_{aid}_{kind}",
                "default_entity_id": f"sensor.{aid}_{kind}", "state_topic": state_topic,
                "value_template": f"{{{{ value_json.{kind} }}}}", **extra, **avail,
            }))
    for phase in sig.phases:
        oid = f"untracked_{phase.lower()}"
        configs.append((f"{prefix}/sensor/hass_intel_{oid}/config", {
            "name": f"Ospårad effekt {phase}", "unique_id": f"hass_intel_{oid}",
            "default_entity_id": f"sensor.hass_intel_{oid}", "state_topic": STATE_TOPIC.format(id=oid),
            "value_template": "{{ value_json.power }}", "unit_of_measurement": "W",
            "device_class": "power", "state_class": "measurement", **avail,
        }))
    configs.append((f"{prefix}/sensor/hass_intel_energy_timeline/config", {
        "name": "Maskiner idag", "unique_id": "hass_intel_energy_timeline",
        "default_entity_id": TIMELINE_ENTITY, "state_topic": TIMELINE_STATE_TOPIC,
        "json_attributes_topic": TIMELINE_ATTR_TOPIC, "unit_of_measurement": "körningar",
        "icon": "mdi:chart-timeline", **avail,
    }))
    return configs


class MqttPublisher:
    def __init__(self, settings: Settings, sig: Signatures):
        self.settings = settings
        self.sig = sig
        self.client = None
        self._connected = asyncio.Event()

    async def run(self) -> None:
        import aiomqtt

        backoff = 5
        while True:
            try:
                async with aiomqtt.Client(
                    self.settings.mqtt_host, self.settings.mqtt_port,
                    username=self.settings.mqtt_username or None, password=self.settings.mqtt_password or None,
                    identifier="hass-intel-energy",
                    will=aiomqtt.Will(AVAILABILITY_TOPIC, "offline", retain=True),
                ) as client:
                    for topic, payload in discovery_configs(self.sig, self.settings.mqtt_discovery_prefix):
                        await client.publish(topic, json.dumps(payload), retain=True)
                    await client.publish(AVAILABILITY_TOPIC, "online", retain=True)
                    self.client = client
                    self._connected.set()
                    log.info("MQTT connected to %s; announced %d energy sensors",
                             self.settings.mqtt_host, len(discovery_configs(self.sig)))
                    backoff = 5
                    async for _ in client.messages:  # keeps the connection open until it drops
                        pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("MQTT connection failed: %s (retrying in %ss)", exc, backoff)
            self.client = None
            self._connected.clear()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300)

    async def publish(self, obj_id: str, values: dict) -> bool:
        if self.client is None:
            return False
        try:
            await self.client.publish(STATE_TOPIC.format(id=obj_id), json.dumps(values), retain=True)
            return True
        except Exception as exc:  # noqa: BLE001
            log.debug("MQTT publish failed: %s", exc)
            return False

    async def publish_timeline(self, payload: dict) -> bool:
        if self.client is None:
            return False
        try:
            await self.client.publish(TIMELINE_ATTR_TOPIC, json.dumps(payload, separators=(",", ":")), retain=True)
            await self.client.publish(TIMELINE_STATE_TOPIC, str(payload["runs"]), retain=True)
            return True
        except Exception as exc:  # noqa: BLE001
            log.debug("MQTT publish failed: %s", exc)
            return False


class RestPublisher:
    """Fallback without a broker: sets states through HA's REST API (entities have no unique_id
    and reappear only after the next publish when HA restarts)."""

    def __init__(self, ha: HAClient, sig: Signatures):
        self.ha = ha
        self.names = {a.id: a.name for a in sig.appliances}
        self.names.update(sig.groups)
        self.names[UNKNOWN] = "Okänd last"

    async def run(self) -> None:
        return None

    async def publish(self, obj_id: str, values: dict) -> bool:
        try:
            if obj_id.startswith("untracked_"):
                phase = obj_id.split("_", 1)[1].upper()
                await self._set(f"sensor.hass_intel_{obj_id}", values["power"], {
                    "unit_of_measurement": "W", "device_class": "power", "state_class": "measurement",
                    "friendly_name": f"Ospårad effekt {phase}"})
                return True
            name = self.names.get(obj_id, obj_id)
            await self._set(f"sensor.{obj_id}_power", values["power"], {
                "unit_of_measurement": "W", "device_class": "power", "state_class": "measurement",
                "friendly_name": f"{name} effekt"})
            await self._set(f"sensor.{obj_id}_probability", values["probability"], {
                "state_class": "measurement", "friendly_name": f"{name} sannolikhet"})
            await self._set(f"sensor.{obj_id}_energy", values["energy"], {
                "unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total_increasing",
                "friendly_name": f"{name} energi"})
            return True
        except Exception as exc:  # noqa: BLE001
            log.debug("REST publish failed: %s", exc)
            return False

    async def publish_timeline(self, payload: dict) -> bool:
        try:
            await self._set(TIMELINE_ENTITY, payload["runs"], {
                **payload, "friendly_name": "Maskiner idag", "icon": "mdi:chart-timeline",
                "unit_of_measurement": "körningar"})
            return True
        except Exception as exc:  # noqa: BLE001
            log.debug("REST publish failed: %s", exc)
            return False

    async def _set(self, entity_id: str, state, attributes: dict) -> None:
        await self.ha.post(f"/api/states/{entity_id}", {"state": state, "attributes": attributes})


# -- service ----------------------------------------------------------------------

class EnergyService:
    def __init__(self, settings: Settings, db: Database, ha: HAClient | None, tz: tzinfo | None):
        self.settings = settings
        self.db = db
        self.ha = ha
        self.tz = tz
        self.path = Path(settings.energy_signatures) if settings.energy_signatures else None
        self.monitor: EnergyMonitor | None = None
        self.publisher = None
        self._mtime = 0.0
        self._published: dict[str, tuple[dict, float]] = {}
        self._timeline: tuple[dict | None, float] = (None, 0.0)
        self.base: dict[str, dict] = {}
        self.learning: dict | None = None
        self.error: str | None = None
        self._load()

    @property
    def enabled(self) -> bool:
        return self.monitor is not None

    def _load(self) -> None:
        if not self.path or not self.path.is_file():
            if self.path:
                log.info("Energy model off: %s not found. Mount your config folder at /app/config "
                         "(see config/signatures.example.yaml)", self.path)
            return
        try:
            sig = load_signatures(self.path)
        except Exception as exc:  # noqa: BLE001
            self.error = f"could not read {self.path}: {exc}"
            log.error("Energy model: %s", self.error)
            return
        self._mtime = self.path.stat().st_mtime
        old = self.monitor
        self.base = baseline(sig)
        self.monitor = EnergyMonitor(sig, self.db, self.tz)
        self.relearn()
        if old is not None:  # hot reload keeps live values and counters
            self.monitor.values = old.values
            self.monitor.totals = old.totals
            self.monitor.pending_daily = old.pending_daily
        self.error = None
        log.info("Energy model loaded: %d appliances, phases %s", len(sig.appliances), ", ".join(sig.phases))

    def relearn(self) -> None:
        """Moves the live signatures toward the labelled runs (see learning.py)."""
        m = self.monitor
        if m is None:
            return
        try:
            rows = self.db.labelled_energy_events()
            self.learning = apply_learning(m.sig, self.base, rows, self.tz)
            m.dis.by_id = {a.id: a for a in m.sig.appliances}
            if rows:
                log.info("Energy model learned from %d labels: %d appliances adjusted, %d other loads",
                         len(rows), len(self.learning["appliances"]), len(self.learning["other_loads"]))
        except Exception:  # noqa: BLE001 - a bad label must never stop the energy model
            log.exception("Learning from labels failed")

    def label(self, event_id: int, label: str | None) -> bool:
        """A label from the timeline card: appliance id, "none", or None to remove it."""
        m = self.monitor
        valid = {a.id for a in m.sig.appliances if not a.learned} | {NONE_LABEL}
        if label is not None and label not in valid:
            log.warning("Feedback for event %s ignored: unknown label %r", event_id, label)
            return False
        if not self.db.set_energy_label(event_id, label):
            log.warning("Feedback for event %s ignored: no such event", event_id)
            return False
        log.info("Energy event %s labelled %s", event_id, label or "(cleared)")
        self.relearn()
        self._timeline = (None, 0.0)   # show it in the card right away
        return True

    def on_event(self, ev: dict) -> None:
        """Collector listener: raw HA event, before throttling."""
        if self.monitor is None:
            return
        if ev.get("event_type") == FEEDBACK_EVENT:
            data = ev.get("data") or {}
            try:
                event_id = int(data.get("event_id"))
            except (TypeError, ValueError):
                log.warning("Feedback without a valid event_id: %s", data)
                return
            label = data.get("label")
            self.label(event_id, str(label) if label not in (None, "") else None)
            return
        if ev.get("event_type") != "state_changed":
            return
        data = ev.get("data") or {}
        eid = data.get("entity_id")
        new = data.get("new_state")
        if eid not in self.monitor.sig.watched_entities or not new:
            return
        ts = ev.get("time_fired")
        try:
            ts = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
        except ValueError:
            ts = time.time()
        self.monitor.on_state(eid, ts, new.get("state"), (new.get("attributes") or {}).get("unit_of_measurement"))

    def _make_publisher(self):
        mode = self.settings.energy_publish
        if mode == "auto":
            mode = "mqtt" if self.settings.mqtt_host else ("rest" if self.ha else "none")
        if mode == "mqtt":
            return MqttPublisher(self.settings, self.monitor.sig)
        if mode == "rest" and self.ha is not None:
            return RestPublisher(self.ha, self.monitor.sig)
        return None

    async def run(self) -> None:
        if not self.enabled:
            return
        self.publisher = self._make_publisher()
        pub_task = asyncio.create_task(self.publisher.run()) if self.publisher else None
        log.info("Energy publishing via %s", type(self.publisher).__name__ if self.publisher else "nothing")
        last_flush = last_prime = last_learn = time.monotonic()
        next_status = time.monotonic() + 120   # first health report after 2 minutes, then every 15
        self.monitor.prime(self.db.entities())
        try:
            while True:
                await asyncio.sleep(TICK_S)
                now = time.time()
                try:
                    self.monitor.tick(now)
                    await self._publish(now)
                    mono = time.monotonic()
                    if mono - last_flush >= FLUSH_S:
                        last_flush = mono
                        self.monitor.flush()
                        self._check_reload()
                    if mono - last_learn >= RELEARN_S:
                        last_learn = mono
                        self.relearn()
                    if self.monitor.missing_inputs() and mono - last_prime >= FLUSH_S:
                        last_prime = mono
                        self.monitor.prime(self.db.entities())
                    if mono >= next_status:
                        next_status = mono + 900
                        line, problems = self.monitor.status(now)
                        log.info("Energy model status: %s", line)
                        for p in problems:
                            log.warning("Energy model: %s (check with: python -m hass_intel energy check)", p)
                except Exception:  # noqa: BLE001 - never let the energy model stop the service
                    log.exception("Energy tick failed")
        finally:
            if self.monitor:
                self.monitor.flush()
            if pub_task:
                pub_task.cancel()

    async def _publish(self, now: float) -> None:
        if self.publisher is None:
            return
        for obj_id, values in published_objects(self.monitor.snapshot()).items():
            last = self._published.get(obj_id)
            if last and last[0] == values and now - last[1] < REPUBLISH_S:
                continue
            if await self.publisher.publish(obj_id, values):
                self._published[obj_id] = (values, now)
        last, at = self._timeline
        if now - at >= TIMELINE_S:
            payload = self.timeline(now)
            if (payload != last or now - at >= REPUBLISH_S) and await self.publisher.publish_timeline(payload):
                self._timeline = (payload, now)

    def timeline(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        m = self.monitor
        return day_timeline(self.db, m.sig, self.tz, now, m.dis.active, dict(m.pending_daily))

    def _check_reload(self) -> None:
        try:
            if self.path and self.path.stat().st_mtime != self._mtime:
                log.info("Signature file changed; reloading")
                self._load()
        except OSError:
            pass


# -- digest / reporting -----------------------------------------------------------

def feedback_digest(db: Database, sig: Signatures | None, tz: tzinfo | None) -> dict | None:
    """Accuracy against the user's labels and what was learned from them."""
    rows = db.labelled_energy_events()
    if not rows:
        return None
    names = {a.id: a.name for a in sig.appliances} if sig else {}
    out = accuracy(rows, names)
    if sig is not None:
        from .learning import copy_signatures
        live = copy_signatures(sig)
        out["learned"] = apply_learning(live, baseline(live), rows, tz)
    return out


def energy_digest(db: Database, start: float, end: float, tz: tzinfo, sig: Signatures | None) -> dict | None:
    """Energy per appliance and phase over the period, plus what the model couldn't explain."""
    since_day = datetime.fromtimestamp(start, tz).strftime("%Y-%m-%d")
    daily = db.energy_daily(since_day)
    events = db.energy_events(start, end)
    if not daily and not events:
        return None
    names = {a.id: a.name for a in sig.appliances} if sig else {}
    names[UNKNOWN] = "Okänd last"
    days = max((end - start) / 86400, 1)

    by_best: dict[str, list[dict]] = defaultdict(list)
    for e in events:
        by_best[e["best"] if e["best_prob"] >= 0.5 else UNKNOWN].append(e)

    appliances = []
    for aid in list(names) + [k for k in by_best if k not in names]:
        evs = by_best.get(aid, [])
        kwh = daily.get(f"appliance:{aid}", 0.0)
        if not evs and kwh < 0.01:
            continue
        hours = Counter(datetime.fromtimestamp(e["start"], tz).hour for e in evs)
        durations = [(e["end"] - e["start"]) / 60 for e in evs if e.get("end")]
        appliances.append({
            "id": aid, "name": names.get(aid, aid), "kwh": round(kwh, 2),
            "kwh_per_day": round(kwh / days, 2), "runs": len(evs),
            "median_minutes": round(statistics.median(durations)) if durations else None,
            "typical_hours": [h for h, _ in hours.most_common(3)],
            "avg_confidence": round(sum(e["best_prob"] for e in evs) / len(evs), 2) if evs else None,
        })
    if sig:
        by_id = {a["id"]: a for a in appliances}
        for gid, members in sig.group_members().items():
            rows = [by_id[m] for m in members if m in by_id]
            if rows:
                appliances.append({
                    "id": gid, "name": sig.groups.get(gid, gid), "group": True,
                    "kwh": round(sum(r["kwh"] for r in rows), 2),
                    "kwh_per_day": round(sum(r["kwh"] for r in rows) / days, 2),
                    "runs": sum(r["runs"] for r in rows), "members": [r["id"] for r in rows],
                })
    appliances.sort(key=lambda a: -a["kwh"])

    phases = {}
    for key, kwh in daily.items():
        if key.startswith("phase:"):
            p = key.split(":", 1)[1]
            untracked = daily.get(f"untracked:{p}", 0.0)
            phases[p] = {"kwh": round(kwh, 1), "untracked_kwh": round(untracked, 1),
                         "untracked_share": round(untracked / kwh, 2) if kwh else None}

    measured = sorted(
        ({"entity_id": k.split(":", 1)[1], "kwh": round(v, 1)} for k, v in daily.items() if k.startswith("measured:")),
        key=lambda m: -m["kwh"],
    )

    # Unidentified = "unknown" wins or still holds a sizeable share: recurring ones are
    # candidates for new signatures even when a weak prior (e.g. dinner time) tipped them
    unidentified = [e for e in events if e["best"] == UNKNOWN or (e["probs"] or {}).get(UNKNOWN, 0) >= 0.3]
    unknown = sorted((
        {"phases": ph, "power_w": int(round(statistics.mean(e["power"] for e in evs), -1)), "count": len(evs),
         "typical_hour": Counter(datetime.fromtimestamp(e["start"], tz).hour for e in evs).most_common(1)[0][0],
         "median_minutes": round(statistics.median([(e["end"] - e["start"]) / 60 for e in evs if e.get("end")] or [0]))}
        for ph, evs in cluster_by_power(unidentified) if len(evs) >= 2
    ), key=lambda c: -c["count"])[:8]

    phase_discovery = {}
    for a in (sig.appliances if sig else []):
        if a.phase_unknown:
            found = Counter("+".join(e["phases"]) for e in by_best.get(a.id, []))
            if found:
                phase_discovery[a.id] = dict(found.most_common())

    confident = sum(1 for e in events if e["best_prob"] >= 0.7)
    return {
        "note": "Model estimates from per-phase power; measured loads are exact",
        "appliances": appliances,
        "phases": phases,
        "measured": measured[:10],
        "unknown_recurring_loads": unknown,
        "unknown_phase_appliances": phase_discovery,
        "events": len(events),
        "confident_share": round(confident / len(events), 2) if events else None,
        "feedback": _compact_feedback(feedback_digest(db, sig, tz)),
    }


def _compact_feedback(fb: dict | None) -> dict | None:
    """The labels part for the LLM digest: accuracy, confusions and what moved most."""
    if not fb:
        return None
    learned = fb.get("learned") or {}
    return {
        "labels": fb["labels"], "accuracy": fb["accuracy"],
        "per_appliance": [{k: a[k] for k in ("id", "labelled", "precision", "recall")} for a in fb["appliances"][:8]],
        "confusions": fb["confusions"][:5],
        "learned": {aid: {"n": v["n"], "power": v["power"], "tolerance_pct": v["tolerance_pct"],
                          "typical_min": v["typical_min"]} for aid, v in (learned.get("appliances") or {}).items()},
        "other_loads": learned.get("other_loads") or [],
    }


def cluster_by_power(events: list[dict], tolerance: float = 0.1) -> list[tuple[str, list[dict]]]:
    """Group events with the same phases and a power within ±tolerance of the group mean."""
    clusters: list[tuple[str, list[dict]]] = []
    for e in sorted(events, key=lambda e: e["power"]):
        phases = "+".join(e["phases"])
        for ph, evs in clusters:
            mean = statistics.mean(x["power"] for x in evs)
            if ph == phases and abs(e["power"] - mean) <= max(tolerance * mean, 100):
                evs.append(e)
                break
        else:
            clusters.append((phases, [e]))
    return clusters


def check_entities(sig: Signatures, entities: dict[str, dict]) -> list[dict]:
    """Verify the configured entity ids against HA; suggest close matches for missing ones."""
    power_like = [e for e, v in entities.items() if (v.get("unit") or "") in ("W", "kW")]
    rows = []
    wanted = [("phase " + p, e) for p, e in sig.phases.items()]
    wanted += [(f"measured {g}", e) for g, ents in sig.measured.items() for e in ents]
    if sig.alarm_entity:
        wanted.append(("alarm", sig.alarm_entity))
    for a in sig.appliances:
        if a.hint:
            wanted.append((f"hint {a.id}", a.hint["entity"]))
    for role, eid in wanted:
        e = entities.get(eid)
        rows.append({
            "role": role, "entity_id": eid, "found": e is not None,
            "state": e.get("state") if e else None, "unit": e.get("unit") if e else None,
            "suggestions": [] if e else difflib.get_close_matches(eid, power_like, n=3, cutoff=0.6),
        })
    return rows


def render_energy(section: dict | None, markdown: bool = False) -> str:
    if not section:
        return ""
    h = (lambda t: f"## {t}") if markdown else (lambda t: f"{t}\n{'─' * len(t)}")
    b = "- " if markdown else "  "
    lines = [h("Energy per appliance (model estimate)"), ""]
    for a in section["appliances"]:
        extra = []
        if a["runs"]:
            extra.append(f"{a['runs']} runs")
        if a.get("median_minutes"):
            extra.append(f"median {a['median_minutes']} min")
        if a.get("typical_hours"):
            extra.append("usually " + ", ".join(f"{h:02d}" for h in a["typical_hours"]))
        if a.get("avg_confidence") is not None:
            extra.append(f"confidence {int(a['avg_confidence'] * 100)}%")
        label = f"{a['name']} (sum of {', '.join(a['members'])})" if a.get("group") else a["name"]
        lines.append(f"{b}{label}: {a['kwh']} kWh ({a['kwh_per_day']}/day)" + (f" — {', '.join(extra)}" if extra else ""))
    if section.get("phases"):
        lines += ["", "Phases: " + ", ".join(
            f"{p} {v['kwh']} kWh (untracked {v['untracked_kwh']}"
            + (f", {int(v['untracked_share'] * 100)}%" if v.get("untracked_share") is not None else "") + ")"
            for p, v in sorted(section["phases"].items()))]
    if section.get("unknown_recurring_loads"):
        lines += ["", "Recurring loads the model can't identify (candidates for new signatures):"]
        for u in section["unknown_recurring_loads"]:
            lines.append(f"{b}{u['power_w']} W on {u['phases']}: {u['count']}×, around {u['typical_hour']:02d}:00, "
                         f"median {u['median_minutes']} min")
    if section.get("unknown_phase_appliances"):
        lines += ["", "Phase seen for appliances with unknown phase:"]
        for aid, found in section["unknown_phase_appliances"].items():
            lines.append(f"{b}{aid}: " + ", ".join(f"{p} {n}×" for p, n in found.items()))
    if section.get("confident_share") is not None:
        lines += ["", f"{section['events']} events, {int(section['confident_share'] * 100)}% identified with ≥70% confidence."]
    lines.append("")
    return "\n".join(lines)


def load_signatures_safe(path: str) -> Signatures | None:
    try:
        return load_signatures(path) if path and os.path.isfile(path) else None
    except Exception:  # noqa: BLE001
        return None
