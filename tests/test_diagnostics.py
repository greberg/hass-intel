from datetime import datetime

from hass_intel.collector import parse_log_entries, parse_traces
from hass_intel.db import Database
from hass_intel.patterns import build_digest
from hass_intel.reporting import entities_by_automation, render_automations, render_report

from test_attribution import AUTO_IDS, FAN, TZ, _seed

END = datetime(2026, 10, 2, 12, 0, tzinfo=TZ)


def _db_with_diagnostics():
    db = Database(":memory:")
    _seed(db, 14, END)
    # config ids in _seed are "0", "1", "2"
    db.upsert_traces(parse_traces([
        {"run_id": "r1", "item_id": "0", "timestamp": {"start": "2026-10-01T22:00:00+00:00"},
         "state": "stopped", "script_execution": "error", "last_step": "action/0",
         "error": "Timeout writing modbus register 12"},
        {"run_id": "r2", "item_id": "2", "timestamp": {"start": "2026-10-02T06:00:00+00:00"},
         "state": "stopped", "script_execution": "failed_conditions"},
        {"run_id": "r3", "item_id": "0", "timestamp": {"start": "2026-09-30T22:00:00+00:00"},
         "state": "stopped", "script_execution": "finished"},
    ], {a["config_id"]: a["entity_id"] for a in db.automations()}))
    db.upsert_log_entries(parse_log_entries([
        {"name": "homeassistant.components.modbus.modbus", "level": "ERROR",
         "message": ["Pymodbus: modbus_hub: Error: device: 1 address: 12 -> Modbus Error: No response"],
         "source": ["components/modbus/modbus.py", 412], "timestamp": END.timestamp() - 3600,
         "first_occurred": END.timestamp() - 86400, "count": 17},
        {"name": "homeassistant.components.automation.set_extra_air_during_night", "level": "ERROR",
         "message": ["Set extra air during night: Error executing script. Error for call_service at pos 1: "
                     "switch.modbus_extra_luft not responding"],
         "source": ["helpers/script.py", 525], "timestamp": END.timestamp() - 7200, "count": 2},
        {"name": "x", "level": "INFO", "message": ["noise"], "source": ["a", 1], "timestamp": END.timestamp()},
    ]))
    return db


def _digest(db):
    return build_digest(db, END.timestamp() - 14 * 86400, END.timestamp(), TZ)


def test_automation_activity_has_targets_changes_and_errors():
    autos = {a["entity_id"]: a for a in _digest(_db_with_diagnostics())["automations"]["existing"]}
    night = autos[AUTO_IDS[0]]
    assert night["targets"] == [{"entity_id": FAN, "name": "Extra luft"}]
    assert night["changed_entities"][0]["entity_id"] == FAN and night["changed_entities"][0]["times"] == 13
    assert night["failed_runs"] == 1 and "Timeout writing modbus" in night["last_error"]
    assert autos[AUTO_IDS[2]]["blocked_by_conditions"] == 1
    assert autos[AUTO_IDS[2]]["failed_runs"] == 0
    # failing automations sort first
    assert next(iter(autos)) == AUTO_IDS[0]


def test_ha_errors_linked_to_entities_and_automations():
    errors = _digest(_db_with_diagnostics())["ha_errors"]
    assert [e["level"] for e in errors] == ["ERROR", "ERROR"]  # INFO dropped
    assert errors[0]["count"] == 17                             # most frequent first
    script_err = errors[1]
    related = {r["entity_id"] for r in script_err["related"]}
    assert {FAN, AUTO_IDS[0]} <= related


def test_log_upsert_keeps_history():
    db = _db_with_diagnostics()
    db.upsert_log_entries(parse_log_entries([
        {"name": "homeassistant.components.modbus.modbus", "level": "ERROR",
         "message": ["Pymodbus: modbus_hub: Error: device: 1 address: 12 -> Modbus Error: No response"],
         "source": ["components/modbus/modbus.py", 412], "timestamp": END.timestamp(), "count": 3},
    ]))  # after an HA restart the count starts over
    row = [e for e in db.log_entries(0) if "Pymodbus" in e["message"]][0]
    assert row["count"] == 17 and row["last_ts"] == END.timestamp()


def test_rendered_output_references_names_and_ids():
    digest = _digest(_db_with_diagnostics())
    text = render_automations(digest)
    assert "Set extra air during night (automation.set_extra_air_during_night)" in text
    assert "changed: Extra luft (switch.modbus_extra_luft) ×13" in text
    assert "last error" in text and "Timeout writing modbus register 12" in text
    assert "blocked by conditions 1" in text
    assert "ERROR ×17" in text
    inverse = entities_by_automation(digest)
    assert inverse[0]["entity_id"] == FAN and len(inverse[0]["automations"]) == 2
    md = render_report(digest, None, None, [])
    assert "## Automations" in md and "## Errors and warnings from Home Assistant" in md


def test_dashboard_shows_automations_and_errors():
    import asyncio

    from aiohttp.test_utils import TestClient, TestServer

    from hass_intel.config import Settings
    from hass_intel.engine import AnalysisEngine
    from hass_intel.web import Dashboard

    db = _db_with_diagnostics()
    db.save_analysis(0, END.timestamp(), None, _digest(db), None, "stats only")
    settings = Settings()

    async def go():
        app = Dashboard(settings, db, AnalysisEngine(settings, db, None), None).app()
        async with TestClient(TestServer(app)) as client:
            return await (await client.get("/")).text()

    page = asyncio.run(go())
    assert "<h2>Automations</h2>" in page and "Entities changed by automations" in page
    assert "Timeout writing modbus register 12" in page and "switch.modbus_extra_luft" in page
    assert "Errors &amp; warnings" in page and "ERROR ×17" in page


def test_dashboard_renders_digest_from_older_version():
    import asyncio

    from aiohttp.test_utils import TestClient, TestServer

    from hass_intel.config import Settings
    from hass_intel.engine import AnalysisEngine
    from hass_intel.reporting import render_automations
    from hass_intel.web import Dashboard

    old_digest = {  # shape saved before automation details / errors existed
        "overview": {"period_days": 14},
        "automations": {"existing": [
            {"entity_id": "automation.a", "name": "A", "enabled": True, "runs_in_period": 3,
             "triggers": None, "conditions": None, "actions": None},
        ], "never_ran_in_period": [], "most_active": []},
    }
    db = Database(":memory:")
    db.save_analysis(0, 1, None, old_digest, None, None)
    settings = Settings()

    async def go():
        app = Dashboard(settings, db, AnalysisEngine(settings, db, None), None).app()
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/")
            return resp.status, await resp.text()

    status, page = asyncio.run(go())
    assert status == 200 and "A <span" in page
    assert "A (automation.a): runs 3" in render_automations(old_digest)
