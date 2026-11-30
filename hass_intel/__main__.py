"""Command line entry point.

    python -m hass_intel run            # collector + daily analysis + dashboard
    python -m hass_intel analyze        # one analysis now
    python -m hass_intel digest         # print the statistics digest (no LLM call)
    python -m hass_intel automations    # automations, the entities they control, errors
    python -m hass_intel cleanup        # orphaned / dead / unused / noisy entities
    python -m hass_intel energy [check|events|accuracy|label]  # energy model status, events, labels
    python -m hass_intel backfill       # import history from the HA logbook
    python -m hass_intel simulate       # fill a database with synthetic events
    python -m hass_intel web            # dashboard only
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import signal
import sys
import time
from datetime import datetime, timedelta

import aiohttp

from .config import Settings
from .db import Database

log = logging.getLogger("hass_intel")


def _seconds_until(hhmm: str, tz) -> float:
    h, m = (int(x) for x in hhmm.split(":"))
    now = datetime.now(tz)
    target = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


async def _scheduler(settings: Settings, db: Database, engine) -> None:
    from .patterns import DAY, resolve_tz

    while True:
        tz = resolve_tz(db, settings.timezone)
        wait = _seconds_until(settings.analysis_time, tz)
        log.info("Next analysis in %.1f h", wait / 3600)
        await asyncio.sleep(wait)
        try:
            removed = db.prune(time.time() - settings.retention_days * DAY)
            if removed:
                log.info("Pruned %d old events", removed)
            await engine.run()
        except Exception:  # noqa: BLE001
            log.exception("Scheduled analysis failed")


async def cmd_run(settings: Settings, db: Database) -> None:
    from .collector import Collector
    from .engine import AnalysisEngine
    from .ha_client import HAClient
    from .web import Dashboard, start_web

    if not settings.ha_configured:
        sys.exit("HA_URL and HA_TOKEN must be set (see docker-compose.yml)")
    from .energy import EnergyService
    from .patterns import resolve_tz

    async with aiohttp.ClientSession() as session:
        ha = HAClient(settings.ha_url, settings.ha_token, session)
        engine = AnalysisEngine(settings, db, ha)
        collector = Collector(settings, db, ha)
        energy = EnergyService(settings, db, ha, resolve_tz(db, settings.timezone))
        if energy.enabled:
            collector.listeners.append(energy.on_event)
        runner = await start_web(
            Dashboard(settings, db, engine, ha, collector, energy), settings.web_host, settings.web_port
        )
        try:
            await asyncio.gather(collector.run(), _scheduler(settings, db, engine), energy.run())
        finally:
            await runner.cleanup()


async def cmd_web(settings: Settings, db: Database) -> None:
    from .engine import AnalysisEngine
    from .ha_client import HAClient
    from .web import Dashboard, start_web

    async with aiohttp.ClientSession() as session:
        ha = HAClient(settings.ha_url, settings.ha_token, session) if settings.ha_configured else None
        engine = AnalysisEngine(settings, db, ha)
        runner = await start_web(Dashboard(settings, db, engine, ha), settings.web_host, settings.web_port)
        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()


async def cmd_analyze(settings: Settings, db: Database, args) -> None:
    from .engine import AnalysisEngine
    from .ha_client import HAClient

    async with aiohttp.ClientSession() as session:
        ha = HAClient(settings.ha_url, settings.ha_token, session) if settings.ha_configured else None
        engine = AnalysisEngine(settings, db, ha)
        aid = await engine.run(days=args.days, use_llm=not args.no_llm, send_notifications=not args.no_notify)
    latest = db.latest_analysis()
    print(f"Analysis {aid} done. Report: {latest['report_path']}")
    if latest.get("error"):
        print(f"Note: {latest['error']}")


async def cmd_backfill(settings: Settings, db: Database, args) -> None:
    from .collector import Collector, EventNormalizer, backfill_logbook
    from .ha_client import HAClient

    if not settings.ha_configured:
        sys.exit("HA_URL and HA_TOKEN must be set (see docker-compose.yml)")
    if args.days:
        settings.backfill_days = args.days
    async with aiohttp.ClientSession() as session:
        ha = HAClient(settings.ha_url, settings.ha_token, session)
        async with ha.websocket() as ws:
            await Collector(settings, db, ha).sync_registry(ws)
        n = await backfill_logbook(ha, db, settings, EventNormalizer(settings.ignore, settings.sensor_throttle))
    print(f"Imported {n} state changes")


async def cmd_automations(settings: Settings, db: Database, args) -> None:
    from .collector import sync_diagnostics
    from .ha_client import HAClient
    from .patterns import DAY, build_digest, resolve_tz
    from .reporting import render_automations

    if args.refresh:
        if not settings.ha_configured:
            sys.exit("--refresh needs HA_URL and HA_TOKEN")
        async with aiohttp.ClientSession() as session:
            async with HAClient(settings.ha_url, settings.ha_token, session).websocket() as ws:
                await sync_diagnostics(ws, db)
    if args.unmatched:
        print_unmatched(db)
        return
    end = time.time()
    start = end - (args.days or settings.lookback_days) * DAY
    digest = build_digest(db, start, end, resolve_tz(db, settings.timezone), settings.ignore,
                          settings.energy_signatures)
    print(render_automations(digest))


def print_unmatched(db: Database) -> None:
    raw = db.get_meta("yaml_unmatched")
    if not raw:
        print("No YAML matching data yet (needs INTEL_HA_CONFIG and one registry sync).")
        return
    data = json.loads(raw)
    print(f"Automation entities in HA without a YAML config ({len(data['entities'])}):")
    for e in data["entities"]:
        print(f"  {e.get('name') or '?'} ({e['entity_id']})  id={e.get('id') or '—'}  state={e.get('state')}")
    print(f"\nYAML automations without an entity in HA ({len(data['configs'])}):")
    ids = [c.get("id") for c in data["configs"] if c.get("id") is not None]
    for c in data["configs"]:
        dup = "  ← duplicate id" if c.get("id") is not None and ids.count(c["id"]) > 1 else ""
        print(f"  {c.get('alias') or '(no alias)'}  id={c.get('id') or '—'}  {c.get('source') or ''}{dup}")
    print("\nTypical causes: renamed in the UI (alias no longer matches), duplicate ids (HA loads only one),"
          "\ninvalid configs (see HA's log), or automations HA hasn't loaded since the files changed.")


async def cmd_cleanup(settings: Settings, db: Database, args) -> None:
    from .cleanup import find_cleanup
    from .collector import Collector
    from .ha_client import HAClient
    from .patterns import DAY
    from .reporting import render_cleanup

    if args.refresh:
        if not settings.ha_configured:
            sys.exit("--refresh needs HA_URL and HA_TOKEN")
        async with aiohttp.ClientSession() as session:
            ha = HAClient(settings.ha_url, settings.ha_token, session)
            async with ha.websocket() as ws:
                await Collector(settings, db, ha).sync_registry(ws)
    end = time.time()
    result = find_cleanup(db, end - (args.days or settings.lookback_days) * DAY, end, settings.ignore)
    if args.only:
        keep = set(args.only.split(","))
        result = {k: (v if k in keep or k in ("summary", "unused_by_platform") else []) for k, v in result.items()}
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(render_cleanup(result))


def cmd_energy(settings: Settings, db: Database, args) -> None:
    from datetime import datetime

    from .energy import check_entities, energy_digest, load_signatures_safe, render_energy
    from .patterns import DAY, resolve_tz

    sig = load_signatures_safe(settings.energy_signatures)
    if sig is None:
        sys.exit(f"No signature file at {settings.energy_signatures!r} (INTEL_ENERGY_SIGNATURES)")
    tz = resolve_tz(db, settings.timezone)
    if args.action == "check":
        ok = True
        for r in check_entities(sig, db.entities()):
            if r["found"]:
                print(f"  ✓ {r['role']:<22} {r['entity_id']}  = {r['state']} {r['unit'] or ''}")
            else:
                ok = False
                hint = f"  → did you mean: {', '.join(r['suggestions'])}" if r["suggestions"] else ""
                print(f"  ✗ {r['role']:<22} {r['entity_id']}  NOT FOUND{hint}")
        print("\nPublished sensors per appliance: sensor.<id>_power, sensor.<id>_probability, sensor.<id>_energy")
        print("Appliances: " + ", ".join(a.id for a in sig.appliances))
        if not ok:
            print("\nFix the ids in the signature file; it is reloaded automatically within a minute.")
        return
    end = time.time()
    start = end - (args.days or settings.lookback_days) * DAY
    if args.action == "accuracy":
        from .energy import feedback_digest
        from .learning import render_learning
        fb = feedback_digest(db, sig, tz) or {"labels": 0}
        print(render_learning(fb, fb.get("learned")))
        return
    if args.action == "label":
        from .learning import NONE_LABEL
        if len(args.values) not in (1, 2):
            sys.exit("usage: energy label <event id> [<appliance id>|none]   (no label: remove it)")
        label = args.values[1] if len(args.values) == 2 else None
        valid = {a.id for a in sig.appliances} | {NONE_LABEL}
        if label is not None and label not in valid:
            sys.exit(f"Unknown label {label!r}. Use one of: {', '.join(sorted(valid))}")
        if not db.set_energy_label(int(args.values[0]), label):
            sys.exit(f"No energy event with id {args.values[0]}")
        print(f"Event {args.values[0]} labelled {label or '(removed)'}; the running service learns from it within an hour.")
        return
    if args.action == "events":
        events = list(reversed(db.energy_events(start, end, limit=args.limit)))
        labels = db.energy_labels(e["id"] for e in events)
        for e in events:
            when = datetime.fromtimestamp(e["start"], tz).strftime("%m-%d %H:%M")
            mins = round((e["end"] - e["start"]) / 60) if e.get("end") else "?"
            cands = ", ".join(f"{k} {int(v * 100)}%" for k, v in list((e["probs"] or {}).items())[:3])
            lbl = f"  ← märkt: {labels[e['id']]}" if e["id"] in labels else ""
            print(f"#{e['id']:<6} {when}  {'+'.join(e['phases']):<9} {round(e['power']):>5} W  {mins:>4} min  "
                  f"{cands}  [{e['reason']}]{lbl}")
        return
    print(render_energy(energy_digest(db, start, end, tz, sig)) or "No energy data yet.")


def cmd_digest(settings: Settings, db: Database, args) -> None:
    from .patterns import DAY, build_digest, resolve_tz

    end = time.time()
    start = end - (args.days or settings.lookback_days) * DAY
    digest = build_digest(db, start, end, resolve_tz(db, settings.timezone), settings.ignore,
                          settings.energy_signatures)
    print(json.dumps(digest, indent=2, ensure_ascii=False, default=str))


def main() -> None:
    parser = argparse.ArgumentParser(prog="hass_intel", description="Home intelligence for Home Assistant")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--db", help="database path (overrides INTEL_DB)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="collector + scheduled analysis + dashboard")
    sub.add_parser("web", help="dashboard only")
    p = sub.add_parser("analyze", help="run one analysis now")
    p.add_argument("--days", type=int)
    p.add_argument("--no-llm", action="store_true", help="statistics only, skip Claude")
    p.add_argument("--no-notify", action="store_true")
    p = sub.add_parser("digest", help="print the statistics digest as JSON")
    p.add_argument("--days", type=int)
    p = sub.add_parser("automations", help="print automations, the entities they control and errors")
    p.add_argument("--days", type=int)
    p.add_argument("--refresh", action="store_true", help="fetch latest traces and error log from HA first")
    p.add_argument("--unmatched", action="store_true", help="list automations HA and the YAML files disagree on")
    p = sub.add_parser("cleanup", help="list orphaned, dead, unused and noisy entities")
    p.add_argument("--days", type=int, help="observation window (default INTEL_LOOKBACK_DAYS)")
    p.add_argument("--refresh", action="store_true", help="re-sync entities and references from HA first")
    p.add_argument("--only", help="comma-separated: orphaned,dead,dead_devices,noisy,unused")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("energy", help="energy model: summary, events, check, accuracy or label")
    p.add_argument("action", nargs="?", default="summary", choices=["summary", "events", "check", "accuracy", "label"])
    p.add_argument("values", nargs="*", help="for label: <event id> [<appliance id>|none]")
    p.add_argument("--days", type=int)
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("backfill", help="import history from the HA logbook")
    p.add_argument("--days", type=int)
    p = sub.add_parser("simulate", help="fill the database with synthetic events")
    p.add_argument("--days", type=int, default=21)
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    settings = Settings.from_env()
    if args.db:
        settings.db_path = args.db
    db = Database(settings.db_path)

    def _stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _stop)  # docker stop / systemctl stop -> clean shutdown
    with contextlib.suppress(KeyboardInterrupt):
        if args.cmd == "run":
            asyncio.run(cmd_run(settings, db))
        elif args.cmd == "web":
            asyncio.run(cmd_web(settings, db))
        elif args.cmd == "analyze":
            asyncio.run(cmd_analyze(settings, db, args))
        elif args.cmd == "backfill":
            asyncio.run(cmd_backfill(settings, db, args))
        elif args.cmd == "automations":
            asyncio.run(cmd_automations(settings, db, args))
        elif args.cmd == "cleanup":
            asyncio.run(cmd_cleanup(settings, db, args))
        elif args.cmd == "energy":
            cmd_energy(settings, db, args)
        elif args.cmd == "digest":
            cmd_digest(settings, db, args)
        elif args.cmd == "simulate":
            from .simulate import simulate

            if db.first_event_ts() is not None:
                sys.exit(f"{settings.db_path} already has events; use --db to pick a fresh file")
            n = simulate(db, days=args.days)
            print(f"Wrote {n} synthetic events to {settings.db_path}")


if __name__ == "__main__":
    main()
