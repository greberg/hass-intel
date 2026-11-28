import asyncio
from pathlib import Path

from hass_intel.attribution import automation_targets
from hass_intel.collector import collect_references
from hass_intel.ha_yaml import match_automation, read_ha_config, slugify


def write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def ha_config(tmp_path: Path) -> Path:
    write(tmp_path, "configuration.yaml", """
homeassistant:
  name: Hemma
  packages: !include_dir_named packages
http:
  api_password: !secret http_password
automation: !include automations.yaml
automation split: !include_dir_merge_list automatiseringar/
script: !include_dir_merge_named skript/
sensor: !include sensors.yaml
""")
    write(tmp_path, "automations.yaml", "")
    write(tmp_path, "secrets.yaml", "this: is: not: valid: yaml: {{{")   # must never be parsed
    write(tmp_path, "sensors.yaml", "- platform: template\n")
    write(tmp_path, "automatiseringar/ventilation/natt.yaml", """
- alias: Set extra air during night
  id: 9e9dcabf30424e82b5b0c15c498cdf98
  trigger:
    platform: time
    at: "00:00:00"
  action:
  - service: switch.turn_on
    entity_id: switch.modbus_extra_luft
""")
    write(tmp_path, "automatiseringar/belysning/kväll.yaml", """
alias: Tänd utebelysning
trigger: {platform: sun, event: sunset}
action:
  - service: light.turn_on
    target: {entity_id: light.ute}
""")  # a single automation as a mapping in a merge_list file
    write(tmp_path, "automatiseringar/.trash/old.yaml", "- alias: Hidden\n")
    write(tmp_path, "skript/sova.yaml", """
godnatt:
  alias: Godnatt
  sequence:
    - service: scene.turn_on
      target: {entity_id: scene.good_night}
""")
    write(tmp_path, "packages/pool.yaml", """
automation:
  - alias: Poolpump natt
    id: pool_1
    trigger: {platform: time, at: "22:00:00"}
    action: [{service: switch.turn_off, entity_id: switch.poolpump}]
script:
  poolrengoring:
    sequence: [{service: switch.turn_on, entity_id: switch.poolpump}]
""")
    return tmp_path


def test_reads_split_config_like_ha(tmp_path):
    cfg = read_ha_config(ha_config(tmp_path))
    aliases = sorted(a["alias"] for a in cfg["automations"])
    assert aliases == ["Poolpump natt", "Set extra air during night", "Tänd utebelysning"]
    assert set(cfg["scripts"]) == {"godnatt", "poolrengoring"}
    night = next(a for a in cfg["automations"] if a.get("id") == "9e9dcabf30424e82b5b0c15c498cdf98")
    assert automation_targets(night) == [("switch.modbus_extra_luft", "switch.turn_on")]


def test_matching_by_id_alias_and_slug(tmp_path):
    configs = read_ha_config(ha_config(tmp_path))["automations"]
    by_id = match_automation({"entity_id": "automation.x", "config_id": "9e9dcabf30424e82b5b0c15c498cdf98"}, configs)
    assert by_id["alias"] == "Set extra air during night"
    by_alias = match_automation({"entity_id": "automation.y", "name": "Poolpump natt"}, configs)
    assert by_alias["id"] == "pool_1"
    by_slug = match_automation({"entity_id": "automation.tand_utebelysning", "name": None}, configs)
    assert by_slug["alias"] == "Tänd utebelysning"
    assert match_automation({"entity_id": "automation.unknown", "name": "Nope"}, configs) is None
    assert slugify("Tänd utebelysning (kväll)") == "tand_utebelysning_kvall"


def test_secrets_are_never_read(tmp_path, monkeypatch):
    root = ha_config(tmp_path)
    opened = []
    real_open = open

    def spy(path, *a, **kw):
        opened.append(str(path))
        return real_open(path, *a, **kw)

    monkeypatch.setattr("builtins.open", spy)
    read_ha_config(root)
    assert opened and not any(p.endswith("secrets.yaml") for p in opened)


def test_file_scripts_are_used_for_references(tmp_path):
    cfg = read_ha_config(ha_config(tmp_path))

    class WS:
        async def command(self, type_, **kw):
            raise RuntimeError("no dashboards")

    class HA:
        async def get(self, path):
            raise RuntimeError("API can't read YAML scripts")

    states = [{"entity_id": "script.godnatt", "attributes": {"friendly_name": "Godnatt"}}]
    known = {"scene.good_night", "script.godnatt"}
    refs, unreadable = asyncio.run(collect_references(WS(), HA(), states, [], known, cfg["scripts"]))
    assert ("scene.good_night", "script: Godnatt") in refs and unreadable == 0


def test_sources_are_recorded(tmp_path):
    cfg = read_ha_config(ha_config(tmp_path))
    src = {a["alias"]: a["_source"] for a in cfg["automations"]}
    assert src["Set extra air during night"] == "automatiseringar/ventilation/natt.yaml"
    assert src["Tänd utebelysning"] == "automatiseringar/belysning/kväll.yaml"
    assert src["Poolpump natt"] == "package pool"
    assert cfg["scripts"]["godnatt"]["_source"] == "skript/sova.yaml"


def test_matching_uses_each_config_once_and_handles_suffixes():
    from hass_intel.ha_yaml import match_automations

    configs = [{"alias": "Lampa av"}, {"alias": "Lampa av"}, {"alias": "Renamed later", "id": "r1"}]
    entities = [
        {"entity_id": "automation.lampa_av", "name": "Lampa av"},
        {"entity_id": "automation.lampa_av_2", "name": "Lampa av"},
        {"entity_id": "automation.something_else", "name": "New UI name", "config_id": "r1"},
        {"entity_id": "automation.orphan", "name": "Orphan"},
    ]
    m = match_automations(entities, configs)
    assert m["automation.lampa_av"] is configs[0] and m["automation.lampa_av_2"] is configs[1]
    assert m["automation.something_else"] is configs[2]
    assert "automation.orphan" not in m


def test_sync_registry_collects_automations_from_states(tmp_path):
    """Regression: automations were read inside the registry loop with stale state values,
    so every automation got the last state's name/state and id-less ones were missing."""
    import json

    from hass_intel.collector import Collector
    from hass_intel.config import Settings
    from hass_intel.db import Database
    from hass_intel.ha_client import HAError

    root = ha_config(tmp_path)
    states = [
        {"entity_id": "automation.set_extra_air_during_night", "state": "on",
         "attributes": {"friendly_name": "Set extra air during night", "id": "9e9dcabf30424e82b5b0c15c498cdf98"}},
        {"entity_id": "automation.tand_utebelysning", "state": "off",          # no id: no registry entry
         "attributes": {"friendly_name": "Tänd utebelysning"}},
        {"entity_id": "switch.modbus_extra_luft", "state": "off", "attributes": {"friendly_name": "Extra luft"}},
        {"entity_id": "sensor.hass_intel_untracked_l3", "state": "0",            # last state, as in the bug
         "attributes": {"friendly_name": "Hass-intel energi Ospårad effekt L3"}},
    ]
    registry = [
        {"entity_id": "automation.set_extra_air_during_night", "platform": "automation"},
        {"entity_id": "switch.modbus_extra_luft", "platform": "modbus"},
        {"entity_id": "sensor.hass_intel_untracked_l3", "platform": "mqtt"},
    ]

    class WS:
        async def command(self, type_, **kw):
            return {
                "get_states": states, "config/area_registry/list": [], "config/device_registry/list": [],
                "config/entity_registry/list": registry, "get_config": {"time_zone": "Europe/Stockholm"},
                "trace/list": [], "system_log/list": [], "lovelace/dashboards/list": [],
            }.get(type_, {})

    class HA:
        async def get(self, path):
            raise HAError(f"GET {path} -> 404: not found")   # YAML-only: the API can't read them

    db = Database(":memory:")
    settings = Settings(ha_config=str(root))
    asyncio.run(Collector(settings, db, HA()).sync_registry(WS()))

    autos = {a["entity_id"]: a for a in db.automations()}
    assert set(autos) == {"automation.set_extra_air_during_night", "automation.tand_utebelysning"}
    night, outdoor = autos["automation.set_extra_air_during_night"], autos["automation.tand_utebelysning"]
    assert night["name"] == "Set extra air during night" and night["state"] == "on"
    assert night["config_id"] == "9e9dcabf30424e82b5b0c15c498cdf98"
    assert night["config"]["alias"] == "Set extra air during night"
    assert outdoor["name"] == "Tänd utebelysning" and outdoor["state"] == "off"
    assert outdoor["config"]["alias"] == "Tänd utebelysning"
    unmatched = json.loads(db.get_meta("yaml_unmatched"))
    assert unmatched["entities"] == []
    assert ("switch.modbus_extra_luft", "automation: Set extra air during night") in [
        (r, s) for r, srcs in db.refs().items() for s in srcs]
