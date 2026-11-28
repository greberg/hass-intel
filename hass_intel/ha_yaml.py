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
        return load_yaml(path, loader.root, loader.depth + 1)
    except (OSError, yaml.YAMLError, ValueError) as exc:
        log.warning("Skipping %s: %s", path, exc)
        return None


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
    blocks = [config]
    packages = (config.get("homeassistant") or {}).get("packages") if isinstance(config.get("homeassistant"), dict) else None
    if isinstance(packages, dict):
        blocks += [p for p in packages.values() if isinstance(p, dict)]
    automations: list[dict] = []
    scripts: dict[str, dict] = {}
    for block in blocks:
        for key, value in block.items():
            if not isinstance(key, str):
                continue
            if key == "automation" or key.startswith("automation "):
                automations.extend(_as_list(value))
            elif (key == "script" or key.startswith("script ")) and isinstance(value, dict):
                scripts.update({k: v for k, v in value.items() if isinstance(v, dict)})
    return {"automations": automations, "scripts": scripts}


def slugify(text: str) -> str:
    """Close to HA's slugify: transliterate, lowercase, non-alphanumerics to underscores."""
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def match_automation(entity: dict, configs: list[dict]) -> dict | None:
    """Find the YAML config for an automation entity: by id, then alias, then entity id slug."""
    cid = entity.get("config_id")
    if cid is not None:
        for c in configs:
            if c.get("id") is not None and str(c["id"]) == str(cid):
                return c
    name = entity.get("name")
    if name:
        for c in configs:
            if c.get("alias") == name:
                return c
    object_id = entity["entity_id"].split(".", 1)[1]
    for c in configs:
        if c.get("alias") and slugify(c["alias"]) == object_id:
            return c
    return None
