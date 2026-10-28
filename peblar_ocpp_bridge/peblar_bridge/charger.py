"""Access to the Peblar charger through its local REST API and web API."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Protocol

from peblar import CPState, Peblar, PeblarApi

LOGGER = logging.getLogger(__name__)

# IEC 61851 minimum charge current; the charger pauses below this.
MIN_CURRENT_MA = 6000


@dataclass(slots=True)
class ChargerInfo:
    """Static identification of the charger."""

    serial_number: str
    part_number: str
    firmware_version: str
    phase_count: int


@dataclass(slots=True)
class ChargerSnapshot:
    """One poll of the charger's live state."""

    cp_state: CPState
    energy_total_wh: int
    energy_session_wh: int
    power_w: int
    currents_a: list[float] = field(default_factory=list)
    voltages_v: list[float] = field(default_factory=list)
    limit_ma: int = 0
    limit_actual_ma: int = 0
    error_codes: list[int] = field(default_factory=list)

    @property
    def ev_connected(self) -> bool:
        """Return whether a vehicle is plugged in."""
        return self.cp_state in (
            CPState.CHARGING_SUSPENDED,
            CPState.CHARGING,
            CPState.CHARGING_VENTILATION,
        )

    @property
    def charging(self) -> bool:
        """Return whether energy is flowing to the vehicle."""
        return self.cp_state in (CPState.CHARGING, CPState.CHARGING_VENTILATION)

    @property
    def faulted(self) -> bool:
        """Return whether the charger reports an error state."""
        return self.cp_state in (CPState.ERROR, CPState.FAULT) or bool(
            self.error_codes
        )


class Charger(Protocol):
    """What the bridge needs from a charger."""

    async def info(self) -> ChargerInfo: ...

    async def snapshot(self) -> ChargerSnapshot: ...

    async def set_current_limit(self, limit_ma: int) -> None: ...

    async def reboot(self) -> bool: ...

    async def unlock_connector(self) -> bool: ...

    async def close(self) -> None: ...


class PeblarCharger:
    """Charger implementation backed by the `peblar` library."""

    def __init__(self, host: str, password: str) -> None:
        self._web = Peblar(host=host)
        self._password = password
        self._api: PeblarApi | None = None

    async def _rest(self) -> PeblarApi:
        if self._api is None:
            await self._web.login(password=self._password)
            self._api = await self._web.rest_api()
        return self._api

    async def info(self) -> ChargerInfo:
        system = await (await self._rest()).system()
        return ChargerInfo(
            serial_number=system.product_serial_number,
            part_number=system.product_part_number,
            firmware_version=system.firmware_version,
            phase_count=system.phase_count,
        )

    async def snapshot(self) -> ChargerSnapshot:
        api = await self._rest()
        meter = await api.meter()
        ev = await api.ev_interface()
        system = await api.system()
        currents = [
            c / 1000
            for c in (meter.current_phase_1, meter.current_phase_2, meter.current_phase_3)
            if c is not None
        ]
        voltages = [
            float(v)
            for v in (meter.voltage_phase_1, meter.voltage_phase_2, meter.voltage_phase_3)
            if v is not None
        ]
        return ChargerSnapshot(
            cp_state=ev.cp_state,
            energy_total_wh=meter.energy_total,
            energy_session_wh=meter.energy_session,
            power_w=meter.power_total,
            currents_a=currents,
            voltages_v=voltages,
            limit_ma=ev.charge_current_limit,
            limit_actual_ma=ev.charge_current_limit_actual,
            error_codes=list(system.active_error_codes),
        )

    async def set_current_limit(self, limit_ma: int) -> None:
        LOGGER.info("Setting charge current limit to %s mA", limit_ma)
        await (await self._rest()).ev_interface(charge_current_limit=limit_ma)

    async def reboot(self) -> bool:
        await self._rest()
        await self._web.reboot()
        self._api = None
        return True

    async def unlock_connector(self) -> bool:
        await self._rest()
        await self._web.socket_unlock()
        return True

    async def close(self) -> None:
        if self._api is not None:
            await self._api.close()
        await self._web.close()
