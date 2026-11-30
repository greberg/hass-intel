"""Streams every Home Assistant event into the local database."""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import logging
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from .config import Settings
from .db import Database
from .ha_client import HAClient, HAError
from .ha_yaml import SOURCE_KEY, match_automations, read_ha_config

log = logging.getLogger(__name__)

# Internal housekeeping events that say nothing about the house
IGNORED_EVENT_TYPES = {
    "hass_intel_feedback",   # labels from the timeline card, handled by the energy service
    "service_registered", "service_removed", "component_loaded", "panels_updated",
    "themes_updated", "lovelace_updated", "recorder_5min_statistics_generated",
    "recorder_hourly_statistics_generated", "entity_registry_updated", "device_registry_updated",
    "area_registry_updated", "repairs_issue_registry_updated", "data_entry_flow_progressed",
    "core_config_updated", "user_added", "user_updated", "timer_out_of_sync",
    "persistent_notifications_updated", "homeassistant_started", "homeassistant_start",
    "homeassistant_close", "homeassistant_final_write", "homeassistant_stop",
}

# Attributes worth keeping on state changes (everything else lives in HA)
KEEP_ATTRIBUTES = (
    "brightness", "color_temp_kelvin", "temperature", "current_temperature", "hvac_action",
    "current_position", "media_title", "source", "percentage", "preset_mode",
)

REGISTRY_REFRESH_S = 3600

# call_service is kept (compactly) only for services that act on entities; these never do
NOISY_SERVICE_DOMAINS = {
    "system_log", "logbook", "recorder", "persistent_notification", "notify", "tts", "frontend",
    "browser_mod", "conversation", "logger", "hassio", "backup", "update",
}


def _parse_ts(value) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def _is_number(value) -> bool:
    try:
        float(value)
        return True
    except (TypeError, ValueError):
        return False


class EventNormalizer:
    """Turns raw HA events into DB rows, filtering noise and throttling chatty sensors."""

    def __init__(self, ignore: list[str], sensor_throttle: int):
        self.ignore = ignore
        self.sensor_throttle = sensor_throttle
        self._last_numeric: dict[str, float] = {}
        # Raw state writes per (entity, UTC day), including attribute-only and ignored ones:
        # this is what HA's recorder stores, used to spot noisy entities
        self.update_counts: Counter = Counter()

    def pop_update_counts(self) -> Counter:
        counts, self.update_counts = self.update_counts, Counter()
        return counts

    def ignored(self, entity_id: str | None) -> bool:
        return bool(entity_id) and any(fnmatch.fnmatch(entity_id, p) for p in self.ignore)

    def __call__(self, ev: dict) -> dict | None:
        et = ev.get("event_type")
        if not et or et in IGNORED_EVENT_TYPES:
            return None
        data = ev.get("data") or {}
        ctx = ev.get("context") or {}
        row = {
            "ts": _parse_ts(ev.get("time_fired") or time.time()),
            "event_type": et,
            "context_id": ctx.get("id"),
            "user_id": ctx.get("user_id"),
            "parent_id": ctx.get("parent_id"),
            "origin": ev.get("origin"),
        }
        if et == "state_changed":
            entity_id = data.get("entity_id")
            new, old = data.get("new_state"), data.get("old_state")
            if entity_id and new is not None:
                self.update_counts[(entity_id, time.strftime("%Y-%m-%d", time.gmtime(row["ts"])))] += 1
            if not entity_id or new is None or self.ignored(entity_id):
                return None
            old_state = old.get("state") if old else None
            new_state = new.get("state")
            if old_state == new_state:
                return None  # attribute-only update
            domain = entity_id.split(".", 1)[0]
            if domain == "sensor" and _is_number(new_state) and _is_number(old_state):
                last = self._last_numeric.get(entity_id, 0.0)
                if row["ts"] - last < self.sensor_throttle:
                    return None
                self._last_numeric[entity_id] = row["ts"]
            attrs = {k: v for k, v in (new.get("attributes") or {}).items() if k in KEEP_ATTRIBUTES}
            row.update(
                entity_id=entity_id, domain=domain, old_state=old_state, new_state=new_state,
                attributes=json.dumps(attrs) if attrs else None,
            )
            return row
        if et == "call_service":
            return self._call_service(row, data)
        entity_id = data.get("entity_id") if isinstance(data.get("entity_id"), str) else None
        if self.ignored(entity_id):
            return None
        row.update(
            entity_id=entity_id,
            domain=entity_id.split(".", 1)[0] if entity_id else None,
            data=json.dumps(data, default=str)[:4000],
        )
        return row


    def _call_service(self, row: dict, data: dict) -> dict | None:
        """Keep who called which service on which entities; used to attribute state changes
        from integrations that don't propagate the caller's context."""
        if data.get("domain") in NOISY_SERVICE_DOMAINS:
            return None
        sd = data.get("service_data") or {}
        raw = sd.get("entity_id")
        if isinstance(raw, str):
            entities = [e.strip() for e in raw.split(",")]
        elif isinstance(raw, list):
            entities = [e for e in raw if isinstance(e, str)]
        else:
            entities = []
        entities = [e for e in entities if "." in e and not self.ignored(e)]
        if not entities:
            return None
        row.update(
            entity_id=entities[0] if len(entities) == 1 else None,
            domain=data.get("domain"),
            data=json.dumps({"domain": data.get("domain"), "service": data.get("service"), "entity_ids": entities}),
        )
        return row


class Collector:
    def __init__(self, settings: Settings, db: Database, ha: HAClient):
        self.settings = settings
        self.db = db
        self.ha = ha
        self.normalize = EventNormalizer(settings.ignore, settings.sensor_throttle)
        self.connected = False
        self.listeners: list = []  # called with every raw HA event, before filtering/throttling
        self.last_event_ts: float | None = None
        self.events_stored = 0

    async def run(self) -> None:
        backoff = 5
        while True:
            try:
                async with self.ha.websocket() as ws:
                    self.connected = True
                    backoff = 5
                    await self.sync_registry(ws)
                    if self.db.first_event_ts() is None and self.settings.backfill_days > 0:
                        asyncio.create_task(self._safe_backfill())
                    await self._stream(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the collector alive
                log.warning("Collector disconnected: %s (retrying in %ss)", exc, backoff)
            self.connected = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300)

    async def _stream(self, ws) -> None:
        buffer: list[dict] = []
        last_flush = last_sync = last_counts = time.monotonic()
        async for ev in ws.events():
            for listener in self.listeners:
                try:
                    listener(ev)
                except Exception:  # noqa: BLE001 - a listener must never stop collection
                    log.exception("Event listener failed")
            row = self.normalize(ev)
            if row:
                buffer.append(row)
            now = time.monotonic()
            if buffer and (len(buffer) >= 200 or now - last_flush > 2):
                self.events_stored += self.db.insert_events(buffer)
                self.last_event_ts = buffer[-1]["ts"]
                buffer.clear()
                last_flush = now
            if now - last_counts > 60:
                last_counts = now
                self.db.add_update_counts(self.normalize.pop_update_counts())
            if now - last_sync > REGISTRY_REFRESH_S:
                last_sync = now
                asyncio.create_task(self._safe_sync())

    async def _safe_sync(self) -> None:
        try:
            async with self.ha.websocket() as ws:
                await self.sync_registry(ws)
        except Exception as exc:  # noqa: BLE001
            log.warning("Registry sync failed: %s", exc)

    async def _safe_backfill(self) -> None:
        try:
            n = await backfill_logbook(self.ha, self.db, self.settings, self.normalize)
            log.info("Backfilled %d historical state changes from the logbook", n)
        except Exception as exc:  # noqa: BLE001
            log.warning("Backfill failed: %s", exc)

    async def sync_registry(self, ws) -> None:
        """Refresh entity names/areas/units and the list of existing automations."""
        states = await ws.command("get_states")
        areas = {a["area_id"]: a["name"] for a in await ws.command("config/area_registry/list")}
        devices = {d["id"]: d for d in await ws.command("config/device_registry/list")}
        registry = {e["entity_id"]: e for e in await ws.command("config/entity_registry/list")}
        config = await ws.command("get_config")
        if config and config.get("time_zone"):
            self.db.set_meta("time_zone", config["time_zone"])

        def device_name(reg: dict) -> str | None:
            dev = devices.get(reg.get("device_id")) or {}
            return dev.get("name_by_user") or dev.get("name")

        entities, automations = [], []
        for st in states:
            eid = st["entity_id"]
            attrs = st.get("attributes") or {}
            reg = registry.get(eid) or {}
            area_id = reg.get("area_id") or (devices.get(reg.get("device_id")) or {}).get("area_id")
            entities.append({
                "entity_id": eid,
                "name": attrs.get("friendly_name") or reg.get("name") or eid,
                "area": areas.get(area_id),
                "device_class": attrs.get("device_class") or reg.get("original_device_class"),
                "unit": attrs.get("unit_of_measurement"),
                "state": st.get("state"),
                "platform": reg.get("platform"),
                "device": device_name(reg),
                "disabled_by": reg.get("disabled_by"),
                "hidden_by": reg.get("hidden_by"),
                "entity_category": reg.get("entity_category"),
                "last_changed": _parse_ts(st["last_changed"]) if st.get("last_changed") else None,
                "restored": 1 if attrs.get("restored") else 0,
                "in_states": 1,
            })
            # From the state, not the registry: automations without `id:` have no registry entry
            if eid.startswith("automation."):
                automations.append({
                    "entity_id": eid,
                    "name": attrs.get("friendly_name"),
                    "config_id": attrs.get("id"),
                    "state": st.get("state"),
                    "last_triggered": attrs.get("last_triggered"),
                })
        in_states = {e["entity_id"] for e in entities}
        for eid, reg in registry.items():  # disabled entities have no state
            if eid not in in_states:
                area_id = reg.get("area_id") or (devices.get(reg.get("device_id")) or {}).get("area_id")
                entities.append({
                    "entity_id": eid, "name": reg.get("name") or reg.get("original_name") or eid,
                    "area": areas.get(area_id), "platform": reg.get("platform"), "device": device_name(reg),
                    "disabled_by": reg.get("disabled_by"), "hidden_by": reg.get("hidden_by"),
                    "entity_category": reg.get("entity_category"), "in_states": 0,
                })
        self.db.upsert_entities(entities, replace=True)

        denied = no_id = 0
        for a in automations:
            if not a["config_id"]:
                no_id += 1  # automations without `id:` can't be read through the API
                continue
            try:
                a["config"] = await self.ha.get(f"/api/config/automation/config/{a['config_id']}")
            except HAError as exc:
                a["config"] = None
                if " -> 401" in str(exc) or " -> 403" in str(exc):
                    denied += 1
            except Exception:  # noqa: BLE001
                a["config"] = None
        if denied:
            log.warning(
                "HA refused to return %d automation configs (401/403): HA_TOKEN must belong to an "
                "administrator. Automation targets, traces and the error log need admin access.", denied)
        from_api = sum(1 for a in automations if a.get("config"))
        file_cfg = await self._read_yaml_config()
        from_files = 0
        if file_cfg:
            pending = [a for a in automations if not a.get("config")]
            api_ids = {str(a["config_id"]) for a in automations if a.get("config")}
            candidates = [c for c in file_cfg["automations"] if str(c.get("id")) not in api_ids or c.get("id") is None]
            matches = match_automations(pending, candidates)
            for a in pending:
                if a["entity_id"] in matches:
                    a["config"] = matches[a["entity_id"]]
                    from_files += 1
            matched = {id(c) for c in matches.values()}
            unmatched_entities = [
                {"entity_id": a["entity_id"], "name": a.get("name"), "id": a.get("config_id"), "state": a.get("state")}
                for a in automations if not a.get("config")
            ]
            unmatched_configs = [
                {"alias": c.get("alias"), "id": c.get("id"), "source": c.get(SOURCE_KEY)}
                for c in candidates if id(c) not in matched
            ]
            self.db.set_meta("yaml_unmatched", json.dumps(
                {"entities": unmatched_entities, "configs": unmatched_configs}, ensure_ascii=False, default=str))
            if unmatched_entities or unmatched_configs:
                log.info("YAML matching: %d automation entities without a config, %d YAML automations without "
                         "an entity (details: python -m hass_intel automations --unmatched)",
                         len(unmatched_entities), len(unmatched_configs))
        missing = len(automations) - from_api - from_files
        log.info("Automation configs: %d of %d from the API, %d from YAML files, %d unreadable%s",
                 from_api, len(automations), from_files, missing,
                 "" if file_cfg or not missing else " (set INTEL_HA_CONFIG to read split YAML configs)")
        self.db.replace_automations(automations)
        refs, unreadable = await collect_references(
            ws, self.ha, states, automations, {e["entity_id"] for e in entities},
            (file_cfg or {}).get("scripts") or {},
        )
        self.db.replace_refs(refs)
        self.db.set_meta("refs_unreadable", str(unreadable))
        log.info("Synced %d entities, %d areas, %d automations, %d references",
                 len(entities), len(areas), len(automations), len(refs))
        await sync_diagnostics(ws, self.db)

    async def _read_yaml_config(self) -> dict | None:
        if not self.settings.ha_config:
            return None
        try:
            cfg = await asyncio.to_thread(read_ha_config, self.settings.ha_config)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not read HA's YAML config at %s: %s", self.settings.ha_config, exc)
            return None
        log.info("Read HA YAML config: %d automations, %d scripts",
                 len(cfg["automations"]), len(cfg["scripts"]))
        return cfg


_ENTITY_TOKEN = re.compile(r"\b[a-z_]+\.[a-z0-9_]+\b")


def references_in(obj, known: set[str]) -> set[str]:
    """Entity ids mentioned anywhere in a config object (incl. templates and blueprint inputs)."""
    return set(_ENTITY_TOKEN.findall(json.dumps(obj, default=str))) & known


async def collect_references(ws, ha: HAClient, states: list[dict], automations: list[dict],
                             known: set[str], file_scripts: dict[str, dict] | None = None,
                             ) -> tuple[list[tuple[str, str]], int]:
    """Where each entity is used: automations, scripts, scenes/groups, dashboards, energy."""
    refs: set[tuple[str, str]] = set()

    def add(obj, source: str, exclude: str | None = None) -> None:
        refs.update((e, source) for e in references_in(obj, known) if e != exclude)

    unreadable = scripts_unreadable = 0
    for a in automations:
        if a.get("config"):
            add(a["config"], f"automation: {a.get('name') or a['entity_id']}", a["entity_id"])
        else:
            unreadable += 1
    for st in states:
        eid, attrs = st["entity_id"], st.get("attributes") or {}
        name = attrs.get("friendly_name") or eid
        members = attrs.get("entity_id")
        if isinstance(members, list):  # scenes, groups, light/switch groups...
            add(members, f"{eid.split('.')[0]}: {name}", eid)
        if isinstance(attrs.get("device_trackers"), list):
            add(attrs["device_trackers"], f"person: {name}", eid)
        if eid.startswith("script."):
            object_id = eid.split(".", 1)[1]
            if file_scripts and object_id in file_scripts:
                add(file_scripts[object_id], f"script: {name}", eid)
                continue
            try:
                add(await ha.get(f"/api/config/script/config/{object_id}"), f"script: {name}", eid)
            except Exception:  # noqa: BLE001 - YAML scripts aren't readable through the API
                unreadable += 1
                scripts_unreadable += 1
    try:
        dashboards = [None] + [d.get("url_path") for d in await ws.command("lovelace/dashboards/list")]
    except Exception:  # noqa: BLE001
        dashboards = [None]
    for url_path in dashboards:
        try:
            cfg = await ws.command("lovelace/config", url_path=url_path) if url_path else await ws.command("lovelace/config")
            add(cfg, f"dashboard: {url_path or 'overview'}")
        except Exception:  # noqa: BLE001 - auto-generated dashboards have no stored config
            pass
    try:
        add(await ws.command("energy/get_prefs"), "energy dashboard")
    except Exception:  # noqa: BLE001
        pass
    if unreadable:
        log.info("References unreadable for %d automations and %d scripts (YAML-only or no access)",
                 unreadable - scripts_unreadable, scripts_unreadable)
    return sorted(refs), unreadable


def parse_traces(traces: list[dict], config_to_entity: dict[str, str]) -> list[dict]:
    """HA `trace/list` summaries -> rows for the automation_traces table."""
    rows = []
    for t in traces or []:
        start = (t.get("timestamp") or {}).get("start")
        if not t.get("run_id") or not start:
            continue
        rows.append({
            "run_id": t["run_id"],
            "automation": config_to_entity.get(str(t.get("item_id")), f"automation.{t.get('item_id')}"),
            "ts": _parse_ts(start),
            "state": t.get("state"),
            "execution": t.get("script_execution"),
            "error": t.get("error"),
            "last_step": t.get("last_step"),
        })
    return rows


def parse_log_entries(entries: list[dict]) -> list[dict]:
    """HA `system_log/list` entries -> rows for the ha_log table."""
    rows = []
    for e in entries or []:
        message = e.get("message")
        message = "\n".join(message) if isinstance(message, list) else str(message or "")
        source = e.get("source")
        source = ":".join(str(s) for s in source) if isinstance(source, (list, tuple)) else str(source or "")
        key = hashlib.sha1(f"{e.get('name')}|{source}|{message[:200]}".encode()).hexdigest()[:20]
        rows.append({
            "key": key, "level": e.get("level"), "logger": e.get("name"), "message": message[:2000],
            "source": source, "exception": (e.get("exception") or "")[-2000:] or None,
            "count": e.get("count") or 1,
            "first_ts": e.get("first_occurred") or e.get("timestamp"), "last_ts": e.get("timestamp"),
        })
    return rows


async def sync_diagnostics(ws, db: Database) -> None:
    """Store automation run results (traces) and HA's error log. Needs an admin token."""
    config_to_entity = {str(a["config_id"]): a["entity_id"] for a in db.automations() if a.get("config_id")}
    try:
        db.upsert_traces(parse_traces(await ws.command("trace/list", domain="automation"), config_to_entity))
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not read automation traces: %s", exc)
    try:
        db.upsert_log_entries(parse_log_entries(await ws.command("system_log/list")))
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not read the HA error log: %s", exc)


async def backfill_logbook(ha: HAClient, db: Database, settings: Settings, normalize: EventNormalizer) -> int:
    """Import past state changes from the HA logbook, which keeps 'who did it' context.

    Only fills the period before the first event we already have, so it is safe to re-run.
    """
    end = datetime.fromtimestamp(db.first_event_ts() or time.time(), tz=timezone.utc)
    start = end - timedelta(days=settings.backfill_days)
    total = 0
    day = start
    last_state: dict[str, str] = {}
    while day < end:
        day_end = min(day + timedelta(days=1), end)
        entries = await ha.get(
            f"/api/logbook/{day.isoformat()}", params={"end_time": day_end.isoformat()}
        )
        rows = []
        for e in entries or []:
            eid, state = e.get("entity_id"), e.get("state")
            if not eid or state is None or normalize.ignored(eid):
                continue
            automated = e.get("context_event_type") == "automation_triggered" or (
                e.get("context_domain") in ("automation", "script")
            )
            rows.append({
                "ts": _parse_ts(e["when"]),
                "event_type": "state_changed",
                "entity_id": eid,
                "domain": eid.split(".", 1)[0],
                "old_state": last_state.get(eid),
                "new_state": state,
                "context_id": e.get("context_id"),
                "user_id": e.get("context_user_id"),
                "parent_id": "backfill:automation" if automated else None,
                "origin": "backfill",
            })
            last_state[eid] = state
        total += db.insert_events(rows)
        day = day_end
    db.set_meta("backfilled_until", str(end.timestamp()))
    return total
