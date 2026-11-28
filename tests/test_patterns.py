from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from hass_intel.collector import EventNormalizer
from hass_intel.db import Database
from hass_intel.patterns import build_digest
from hass_intel.reporting import render_report
from hass_intel.simulate import TZ, simulate
from hass_intel.web import md, parse_automation_yaml


@pytest.fixture(scope="module")
def digest():
    db = Database(":memory:")
    end = datetime(2026, 3, 1, 12, 0, tzinfo=ZoneInfo(TZ))
    simulate(db, days=21, end=end)
    return build_digest(db, end.timestamp() - 21 * 86400, end.timestamp(), ZoneInfo(TZ))


def test_morning_routine(digest):
    hits = [r for r in digest["manual_routines"] if r["entity_id"] == "light.kitchen" and r["state"] == "on"]
    assert hits, digest["manual_routines"]
    assert hits[0]["days_matched"] >= 10


def test_motion_precedes_kitchen_light(digest):
    assert any(
        p["trigger"] == "binary_sensor.kitchen_motion" and p["action"] == "light.kitchen"
        and p["action_state"] == "on"
        for p in digest["precursors"]
    ), digest["precursors"]


def test_tv_precedes_lamp(digest):
    assert any(
        p["trigger"] == "media_player.living_room_tv" and p["action"] == "light.living_room_lamp"
        for p in digest["precursors"]
    ), digest["precursors"]


def test_override_detected(digest):
    o = [r for r in digest["automation_overrides"] if r["automation"] == "automation.living_room_lights_off"]
    assert o and o[0]["overrides"] >= 6


def test_heater_left_on_while_away(digest):
    assert any(r["entity_id"] == "switch.office_heater" and r["hours_on_while_away"] > 5 for r in digest["left_on"])


def test_window_open_while_heating(digest):
    assert any(r["opening"] == "binary_sensor.living_room_window" for r in digest["comfort"])


def test_reliability_and_battery(digest):
    rel = digest["reliability"]
    assert any(f["entity_id"] == "sensor.garage_temperature" for f in rel["flaky_entities"])
    assert rel["low_batteries"][0]["entity_id"] == "sensor.hallway_motion_battery"


def test_presence_and_energy(digest):
    alex = next(p for p in digest["presence"] if p["person"] == "person.alex")
    assert alex["typical_departure_weekday"].startswith("07:")
    assert digest["energy"]["power_sensors"][0]["avg_w"] > 200


def test_report_renders_without_llm(digest):
    text = render_report(digest, None, "no key", [])
    assert "Kitchen ceiling" in text


def test_normalizer_filters_and_throttles():
    n = EventNormalizer(["sensor.*_rssi"], sensor_throttle=300)

    def sc(eid, old, new, t):
        return {
            "event_type": "state_changed", "time_fired": t, "context": {"id": "c"},
            "data": {"entity_id": eid, "old_state": {"state": old}, "new_state": {"state": new, "attributes": {}}},
        }

    assert n(sc("light.a", "off", "off", "2026-01-01T00:00:00+00:00")) is None  # attribute-only
    assert n(sc("sensor.x_rssi", "1", "2", "2026-01-01T00:00:00+00:00")) is None  # ignored
    assert n(sc("sensor.p", "1", "2", "2026-01-01T00:00:00+00:00")) is not None
    assert n(sc("sensor.p", "2", "3", "2026-01-01T00:01:00+00:00")) is None  # throttled
    assert n(sc("sensor.p", "3", "4", "2026-01-01T00:06:00+00:00")) is not None
    assert n({"event_type": "service_registered", "time_fired": "2026-01-01T00:00:00+00:00"}) is None


def test_parse_automation_yaml():
    cfg = parse_automation_yaml(
        "alias: Test\ntriggers:\n  - trigger: state\n    entity_id: binary_sensor.m\n"
        "actions:\n  - action: light.turn_on\n    target:\n      entity_id: light.k\n"
    )
    assert cfg["alias"] == "Test"
    with pytest.raises(ValueError):
        parse_automation_yaml("alias: nothing")


def test_markdown_escapes():
    out = md("Hello **world** <script>\n\n- one\n- two")
    assert "<strong>world</strong>" in out and "&lt;script&gt;" in out and "<li>two</li>" in out


def test_dashboard_auth_and_health():
    import asyncio
    import base64

    from aiohttp.test_utils import TestClient, TestServer

    from hass_intel.config import Settings
    from hass_intel.engine import AnalysisEngine
    from hass_intel.web import Dashboard

    async def go():
        settings = Settings(web_password="s3cret")
        db = Database(":memory:")
        app = Dashboard(settings, db, AnalysisEngine(settings, db, None), None).app()
        async with TestClient(TestServer(app)) as client:
            assert (await client.get("/healthz")).status == 200
            assert (await client.get("/")).status == 401
            bad = base64.b64encode(b"x:wrong").decode()
            assert (await client.get("/", headers={"Authorization": f"Basic {bad}"})).status == 401
            good = base64.b64encode(b"anyone:s3cret").decode()
            resp = await client.get("/", headers={"Authorization": f"Basic {good}"})
            assert resp.status == 200 and "Home Intelligence" in await resp.text()

    asyncio.run(go())
