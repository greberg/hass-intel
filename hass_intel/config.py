"""Settings loaded from environment variables (set in docker-compose.yml or the systemd unit)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_IGNORE = [
    "sensor.*_rssi",
    "sensor.*_linkquality",
    "sensor.*_signal_strength",
    "sensor.*_uptime",
    "sensor.*_last_boot",
    "sensor.time*",
    "sensor.date*",
]


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass
class Settings:
    ha_url: str = ""
    ha_token: str = ""
    llm_backend: str = "ollama"
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = ""
    ollama_num_ctx: int = 16384
    ollama_timeout: int = 1800
    ollama_keep_alive: str = ""
    ollama_num_predict: int = 6144
    ollama_think: str = ""
    model: str = "claude-opus-5-5"
    effort: str = "high"
    db_path: str = "data/intel.db"
    report_dir: str = "data/reports"
    retention_days: int = 90
    backfill_days: int = 10
    analysis_time: str = "07:00"
    lookback_days: int = 14
    timezone: str = ""
    sensor_throttle: int = 300
    ignore: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE))
    web_host: str = "127.0.0.1"
    web_port: int = 8099
    public_url: str = ""
    notify_service: str = ""
    web_password: str = ""
    energy_signatures: str = "config/signatures.yaml"
    energy_publish: str = "auto"
    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""
    mqtt_discovery_prefix: str = "homeassistant"
    ha_config: str = ""

    @property
    def ha_configured(self) -> bool:
        return bool(self.ha_url and self.ha_token)

    @classmethod
    def from_env(cls) -> "Settings":
        ignore = _env("INTEL_IGNORE")
        s = cls(
            ha_url=_env("HA_URL").rstrip("/"),
            ha_token=_env("HA_TOKEN"),
            llm_backend=_env("INTEL_LLM", "ollama").lower(),
            ollama_url=_env("OLLAMA_URL", "http://localhost:11434"),
            ollama_model=_env("INTEL_OLLAMA_MODEL"),
            ollama_num_ctx=int(_env("INTEL_OLLAMA_NUM_CTX", "16384")),
            ollama_timeout=int(_env("INTEL_OLLAMA_TIMEOUT", "1800")),
            ollama_keep_alive=_env("INTEL_OLLAMA_KEEP_ALIVE"),
            ollama_num_predict=int(_env("INTEL_OLLAMA_NUM_PREDICT", "6144")),
            ollama_think=_env("INTEL_OLLAMA_THINK").lower(),
            model=_env("INTEL_MODEL", "claude-opus-5-5"),
            effort=_env("INTEL_EFFORT", "high"),
            db_path=_env("INTEL_DB", "data/intel.db"),
            report_dir=_env("INTEL_REPORT_DIR", "data/reports"),
            retention_days=int(_env("INTEL_RETENTION_DAYS", "90")),
            backfill_days=int(_env("INTEL_BACKFILL_DAYS", "10")),
            analysis_time=_env("INTEL_ANALYSIS_TIME", "07:00"),
            lookback_days=int(_env("INTEL_LOOKBACK_DAYS", "14")),
            timezone=_env("INTEL_TIMEZONE"),
            sensor_throttle=int(_env("INTEL_SENSOR_THROTTLE", "300")),
            web_host=_env("INTEL_WEB_HOST", "127.0.0.1"),
            web_port=int(_env("INTEL_WEB_PORT", "8099")),
            notify_service=_env("INTEL_NOTIFY_SERVICE"),
            web_password=_env("INTEL_WEB_PASSWORD"),
            energy_signatures=os.environ.get("INTEL_ENERGY_SIGNATURES", "config/signatures.yaml").strip(),
            energy_publish=_env("INTEL_ENERGY_PUBLISH", "auto").lower(),
            mqtt_host=_env("INTEL_MQTT_HOST"),
            mqtt_port=int(_env("INTEL_MQTT_PORT", "1883")),
            mqtt_username=_env("INTEL_MQTT_USERNAME"),
            mqtt_password=_env("INTEL_MQTT_PASSWORD"),
            mqtt_discovery_prefix=_env("INTEL_MQTT_DISCOVERY_PREFIX", "homeassistant"),
            ha_config=_env("INTEL_HA_CONFIG"),
        )
        if ignore:
            s.ignore = DEFAULT_IGNORE + [p.strip() for p in ignore.split(",") if p.strip()]
        s.public_url = _env("INTEL_PUBLIC_URL") or f"http://{s.web_host}:{s.web_port}"
        return s
