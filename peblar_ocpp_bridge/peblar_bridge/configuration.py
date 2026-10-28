"""OCPP configuration keys exposed by the bridge (GetConfiguration/ChangeConfiguration)."""

from __future__ import annotations

from typing import Any

from ocpp.v16.enums import ConfigurationStatus

from .store import Store

STORE_KEY = "ocpp_configuration"

# key: (default value, read-only)
DEFAULTS: dict[str, tuple[str, bool]] = {
    "HeartbeatInterval": ("300", False),
    "MeterValueSampleInterval": ("60", False),
    "MeterValuesSampledData": (
        "Energy.Active.Import.Register,Power.Active.Import,Current.Import,Voltage,Current.Offered",
        False,
    ),
    "ClockAlignedDataInterval": ("0", False),
    "ConnectionTimeOut": ("120", False),
    "StopTransactionOnInvalidId": ("false", False),
    "LocalAuthListEnabled": ("true", False),
    "AuthorizeRemoteTxRequests": ("false", True),
    "LocalAuthorizeOffline": ("true", True),
    "LocalPreAuthorize": ("true", True),
    "StopTransactionOnEVSideDisconnect": ("true", True),
    "UnlockConnectorOnEVSideDisconnect": ("true", True),
    "NumberOfConnectors": ("1", True),
    "SupportedFeatureProfiles": ("Core,SmartCharging,RemoteTrigger,LocalAuthListManagement", True),
    "ChargeProfileMaxStackLevel": ("10", True),
    "ChargingScheduleAllowedChargingRateUnit": ("Current,Power", True),
    "ChargingScheduleMaxPeriods": ("24", True),
    "MaxChargingProfilesInstalled": ("10", True),
    "LocalAuthListMaxLength": ("100", True),
    "SendLocalListMaxLength": ("100", True),
    "GetConfigurationMaxKeys": ("50", True),
}

INTEGER_KEYS = {
    "HeartbeatInterval",
    "MeterValueSampleInterval",
    "ClockAlignedDataInterval",
    "ConnectionTimeOut",
}
BOOLEAN_KEYS = {"StopTransactionOnInvalidId", "LocalAuthListEnabled"}
SUPPORTED_MEASURANDS = {
    "Energy.Active.Import.Register",
    "Power.Active.Import",
    "Current.Import",
    "Current.Offered",
    "Voltage",
}


class Configuration:
    """Configuration keys with persisted overrides."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._overrides: dict[str, str] = store.get(STORE_KEY, {})

    def value(self, key: str) -> str:
        return self._overrides.get(key, DEFAULTS[key][0])

    def int_value(self, key: str) -> int:
        return int(self.value(key))

    def bool_value(self, key: str) -> bool:
        return self.value(key).lower() == "true"

    def list_value(self, key: str) -> list[str]:
        return [item.strip() for item in self.value(key).split(",") if item.strip()]

    def get(self, keys: list[str] | None) -> tuple[list[dict[str, Any]], list[str]]:
        requested = keys or list(DEFAULTS)
        known = [
            {"key": key, "readonly": DEFAULTS[key][1], "value": self.value(key)}
            for key in requested
            if key in DEFAULTS
        ]
        unknown = [key for key in requested if key not in DEFAULTS]
        return known, unknown

    def change(self, key: str, value: str) -> ConfigurationStatus:
        if key not in DEFAULTS:
            return ConfigurationStatus.not_supported
        if DEFAULTS[key][1]:
            return ConfigurationStatus.rejected
        if key in INTEGER_KEYS and (not value.isdigit()):
            return ConfigurationStatus.rejected
        if key in BOOLEAN_KEYS and value.lower() not in ("true", "false"):
            return ConfigurationStatus.rejected
        if key == "MeterValuesSampledData":
            items = {item.strip() for item in value.split(",") if item.strip()}
            if not items <= SUPPORTED_MEASURANDS:
                return ConfigurationStatus.rejected
        self._overrides[key] = value
        self._store.set(STORE_KEY, self._overrides)
        return ConfigurationStatus.accepted
