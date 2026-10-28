"""Bridge settings, read from the Home Assistant add-on options or env vars."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, fields
from pathlib import Path

ADDON_OPTIONS = Path("/data/options.json")


@dataclass(slots=True)
class Settings:
    """Runtime settings of the bridge."""

    charger_host: str
    charger_password: str
    csms_url: str
    charge_point_id: str
    csms_password: str = ""
    id_tag: str = "PLUGANDCHARGE"
    vendor: str = "PeblarOcppBridge"
    model: str = "BlueBuilt via bridge"
    max_current_a: float = 16.0
    poll_interval_s: float = 5.0
    db_path: str = "/data/bridge.sqlite3"
    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""
    mqtt_discovery_prefix: str = "homeassistant"
    log_level: str = "info"

    @property
    def csms_endpoint(self) -> str:
        """Return the websocket URL including the charge point id."""
        return f"{self.csms_url.rstrip('/')}/{self.charge_point_id}"

    @classmethod
    def load(cls) -> Settings:
        """Load from the add-on options file, falling back to BRIDGE_* env vars."""
        raw: dict[str, object] = {}
        if ADDON_OPTIONS.exists():
            raw = json.loads(ADDON_OPTIONS.read_text())
        for f in fields(cls):
            env = os.environ.get(f"BRIDGE_{f.name.upper()}")
            if env is not None:
                raw[f.name] = env
        known = {f.name: f for f in fields(cls)}
        values: dict[str, object] = {}
        for key, value in raw.items():
            if key not in known or value is None:
                continue
            kind = known[key].type
            if kind == "float":
                value = float(value)
            elif kind == "int":
                value = int(value)
            values[key] = value
        return cls(**values)
