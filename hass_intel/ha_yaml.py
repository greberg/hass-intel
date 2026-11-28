"""Reads automations and scripts straight from Home Assistant's YAML configuration.

HA's config API only exposes automations.yaml / scripts.yaml (the UI-managed files).
Automations split into folders with !include_dir_merge_list and friends, or living in
packages, are invisible to it. With the config directory mounted read-only, this module
follows configuration.yaml the way HA does.

secrets.yaml is never opened: !secret, !env_var and !input become placeholder strings.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from pathlib import Path

import yaml

log = logging.getLogger(__name__)

MAX_DEPTH = 20


class _Loader(yaml.SafeLoader):
    """SafeLoader that knows the file it reads, for relative includes."""

    path: Path
    root: Path
    depth: int


def _yaml_files(directory: Path) -> list[Path]:
    """*.yaml below directory, recursively, skipping hidden files/folders (like HA)."""
    if not directory.is_dir():
        return []
    files = []
    for p in sorted(directory.rglob("*.yaml")):
        rel = p.relative_to(directory)
        if any(part.startswith(".") for part in rel.parts) or p.name == "secrets.yaml":
            continue
        files.append(p)
    return files


def load_yaml(path: Path, root: Path | None = None, depth: int = 0):
    if depth > MAX_DEPTH:
        raise ValueError(f"include depth exceeded at {path}")
    with open(path, encoding="utf-8") as f:
        loader = _Loader(f)
        loader.path = path
        loader.root = root or path.parent
        loader.depth = depth
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()


def _target(loader: _Loader, node) -> Path:
    return (loader.path.parent / loader.construct_scalar(node)).resolve()


def _child(loader: _Loader, path: Path):
    if path.name == "secrets.yaml":
        return None
    try:
        data = load_yaml(path, loader.root, loader.depth + 1)
    except (OSError, yaml.YAMLError, ValueError) as exc:
        log.warning("Skipping %s: %s", path, exc)
        return None
    # Remember which file each automation/script came from, for diagnostics
    try:
        source = str(path.relative_to(loader.root))
    except ValueError:
        source = str(path)
    for item in (data if isinstance(data, list) else [data]):
        if isinstance(item, dict) and SOURCE_KEY not in item and _looks_like_config(item):
            item[SOURCE_KEY] = source
    if isinstance(data, dict) and not _looks_like_config(data):  # named scripts: {object_id: config}
        for value in data.values():
            if isinstance(value, dict) and SOURCE_KEY not in value and _looks_like_config(value):
                value[SOURCE_KEY] = source
    return data


SOURCE_KEY = "_source"


def _looks_like_config(d: dict) -> bool:
    return any(k in d for k in ("alias", "trigger", "triggers", "action", "actions", "sequence", "use_blueprint"))


def _include(loader, node):
    return _child(loader, _target(loader, node))


def _dir_list(loader, node):
    return [d for d in (_child(loader, p) for p in _yaml_files(_target(loader, node))) if d is not None]


def _dir_merge_list(loader, node):
    out = []
    for p in _yaml_files(_target(loader, node)):
        data = _child(loader, p)
        if isinstance(data, list):
            out.extend(data)
        elif isinstance(data, dict):
            out.append(data)
    return out


def _dir_named(loader, node):
    return {p.stem: _child(loader, p) for p in _yaml_files(_target(loader, node))}


def _dir_merge_named(loader, node):
    out = {}
    for p in _yaml_files(_target(loader, node)):
        data = _child(loader, p)
        if isinstance(data, dict):
            out.update(data)
    return out


def _placeholder(tag):
    def construct(loader, node):
        return f"{tag} {loader.construct_scalar(node)}"
    return construct


def _unknown(loader, suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_Loader.add_constructor("!include", _include)
_Loader.add_constructor("!include_dir_list", _dir_list)
_Loader.add_constructor("!include_dir_merge_list", _dir_merge_list)
_Loader.add_constructor("!include_dir_named", _dir_named)
_Loader.add_constructor("!include_dir_merge_named", _dir_merge_named)
for _tag in ("!secret", "!env_var", "!input"):
    _Loader.add_constructor(_tag, _placeholder(_tag))
_Loader.add_multi_constructor("!", _unknown)


def _as_list(value) -> list[dict]:
    if isinstance(value, list):
        return [v for v in value if isinstance(v, dict)]
    if isinstance(value, dict):
        return [value]
    return []


def read_ha_config(config_dir: str | Path) -> dict:
    """{"automations": [config, ...], "scripts": {object_id: config}} from configuration.yaml."""
    root = Path(config_dir)
    main = root / "configuration.yaml"
    if not main.is_file():
        raise FileNotFoundError(f"{main} not found")
    config = load_yaml(main, root) or {}
    blocks = [("configuration.yaml", config)]
    packages = (config.get("homeassistant") or {}).get("packages") if isinstance(config.get("homeassistant"), dict) else None
    if isinstance(packages, dict):
        blocks += [(f"package {name}", p) for name, p in packages.items() if isinstance(p, dict)]
    automations: list[dict] = []
    scripts: dict[str, dict] = {}
    for origin, block in blocks:
        for key, value in block.items():
            if not isinstance(key, str):
                continue
            if key == "automation" or key.startswith("automation "):
                for item in _as_list(value):
                    item.setdefault(SOURCE_KEY, origin)
                    automations.append(item)
            elif (key == "script" or key.startswith("script ")) and isinstance(value, dict):
                for k, v in value.items():
                    if isinstance(v, dict):
                        v.setdefault(SOURCE_KEY, origin)
                        scripts[k] = v
    return {"automations": automations, "scripts": scripts}


def slugify(text: str) -> str:
    """Close to HA's slugify: transliterate, lowercase, non-alphanumerics to underscores."""
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def match_automation(entity: dict, configs: list[dict]) -> dict | None:
    """Find the YAML config for one automation entity (see match_automations)."""
    return match_automations([entity], configs).get(entity["entity_id"])


def match_automations(entities: list[dict], configs: list[dict]) -> dict[str, dict]:
    """entity_id -> YAML config. Passes from most to least certain, each config used once:
    id, alias = friendly name, alias slug = object id, alias slug = object id without a
    numeric suffix (HA appends _2, _3 for duplicate aliases)."""
    out: dict[str, dict] = {}
    used: set[int] = set()

    def take(pred) -> None:
        for e in entities:
            if e["entity_id"] in out:
                continue
            for i, c in enumerate(configs):
                if i not in used and pred(e, c):
                    out[e["entity_id"]] = c
                    used.add(i)
                    break

    def object_id(e):
        return e["entity_id"].split(".", 1)[1]

    take(lambda e, c: e.get("config_id") is not None and c.get("id") is not None
         and str(c["id"]) == str(e["config_id"]))
    take(lambda e, c: bool(e.get("name")) and c.get("alias") == e["name"] and c.get("id") is None)
    take(lambda e, c: bool(e.get("name")) and c.get("alias") == e["name"])
    take(lambda e, c: bool(c.get("alias")) and slugify(c["alias"]) == object_id(e))
    take(lambda e, c: bool(c.get("alias")) and slugify(c["alias"]) == re.sub(r"_\d+$", "", object_id(e)))
    return out
