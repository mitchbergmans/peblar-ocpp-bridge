"""Orchestrates charger polling, the CSMS connection and the outbox."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ocpp.v16 import call
from ocpp.v16.enums import (
    Action,
    AvailabilityStatus,
    ChargePointErrorCode,
    ChargePointStatus,
    ChargingProfileStatus,
    MessageTrigger,
    Reason,
    ReadingContext,
    RegistrationStatus,
    ResetType,
    UnlockStatus,
)
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed
from websockets.typing import Subprotocol

from .charger import MIN_CURRENT_MA, Charger, ChargerInfo, ChargerSnapshot
from .config import Settings
from .configuration import Configuration
from .ocpp_cp import BridgeChargePoint
from .session import CONNECTOR_ID, SessionTracker, iso
from .smart_charging import SmartCharging
from .store import Store

LOGGER = logging.getLogger(__name__)
RECONNECT_DELAYS_S = (5, 10, 30, 60, 120)
INVALID_ID_TAG_STATUSES = {"Blocked", "Expired", "Invalid"}


class Bridge:
    """Virtual OCPP 1.6J charge point backed by a Peblar charger."""

    def __init__(
        self,
        settings: Settings,
        charger: Charger,
        store: Store,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.charger = charger
        self.store = store
        self.now = clock or (lambda: datetime.now(UTC))
        self.configuration = Configuration(store)
        self.info: ChargerInfo | None = None
        self.smart: SmartCharging = SmartCharging(store, phase_count=3)
        self.tracker = SessionTracker(store, self.smart, settings.id_tag)
        self.available: bool = store.get("available", True)
        self.pending_availability: bool | None = None
        self.pending_tx_profile: dict[str, Any] | None = None
        self.ha_limit_a: float | None = None
        self.applied_limit_ma: int | None = None
        self.last_id_tag_status: str | None = None
        self.cp: BridgeChargePoint | None = None
        self.online = False
        self._status_sent: tuple[ChargePointStatus, ChargePointErrorCode, str | None] | None = None
        self._last_meter_values: datetime | None = None
        self._wake = asyncio.Event()
        self._outbox_ready = asyncio.Event()
        self._listeners: list[Callable[[], None]] = []

    # --- public helpers used by the OCPP handlers and MQTT -----------------

    def wake(self) -> None:
        """Run the poll loop now instead of waiting for the interval."""
        self._wake.set()

    def add_listener(self, listener: Callable[[], None]) -> None:
        self._listeners.append(listener)

    def active_transaction_id(self) -> int | None:
        tx = self.tracker.transaction
        return tx.transaction_id if tx else None

    def change_availability(self, operative: bool) -> AvailabilityStatus:
        if not operative and self.tracker.transaction is not None:
            self.pending_availability = False
            return AvailabilityStatus.scheduled
        self._set_available(operative)
        return AvailabilityStatus.accepted

    def _set_available(self, operative: bool) -> None:
        self.available = operative
        self.pending_availability = None
        self.store.set("available", operative)

    def can_reset(self, reset_type: str) -> bool:
        return reset_type == ResetType.soft or bool(self.settings.charger_password)

    async def reset(self, reset_type: str) -> None:
        hard = reset_type == ResetType.hard
        self.tracker.stop(Reason.hard_reset if hard else Reason.soft_reset, self.now())
        await self._flush_outbox()
        if hard:
            await self.charger.reboot()
        if self.cp is not None:
            await self.cp._connection.close()

    async def unlock_connector(self) -> UnlockStatus:
        if not self.settings.charger_password:
            return UnlockStatus.not_supported
        self.tracker.stop(Reason.unlock_command, self.now())
        self._outbox_ready.set()
        try:
            await self.charger.unlock_connector()
        except Exception:  # noqa: BLE001 - any charger failure means not unlocked
            LOGGER.exception("Unlocking the connector failed")
            return UnlockStatus.unlock_failed
        return UnlockStatus.unlocked

    def composite_schedule(self, duration: int, unit: str | None) -> dict[str, Any]:
        return self.smart.composite_schedule(
            self.now(), duration, unit, self.tracker.transaction_start, self.settings.max_current_a
        )

    async def trigger(self, message: str) -> None:
        if message == MessageTrigger.boot_notification:
            await self._call(self._boot_notification())
        elif message == MessageTrigger.heartbeat:
            await self._call(call.Heartbeat())
        elif message == MessageTrigger.status_notification:
            self._status_sent = None
            await self._send_status()
        elif message == MessageTrigger.meter_values:
            await self._send_meter_values(ReadingContext.trigger)

    # --- limit and status ---------------------------------------------------

    def desired_limit_ma(self) -> int:
        amps = self.settings.max_current_a
        profile_limit = self.smart.limit_at(self.now(), self.tracker.transaction_start)
        if profile_limit is not None:
            amps = min(amps, profile_limit)
        if self.ha_limit_a is not None:
            amps = min(amps, self.ha_limit_a)
        if not self.available or self.tracker.blocked:
            amps = 0
        limit_ma = int(amps * 1000)
        return limit_ma if limit_ma >= MIN_CURRENT_MA else 0

    def status(self) -> tuple[ChargePointStatus, ChargePointErrorCode, str | None]:
        return self.tracker.status(self.available, self.desired_limit_ma())

    # --- OCPP sending -------------------------------------------------------

    async def _call(self, payload: Any) -> Any:
        if self.cp is None or not self.online:
            return None
        try:
            return await self.cp.call(payload)
        except (TimeoutError, ConnectionClosed):
            LOGGER.warning("No response to %s", type(payload).__name__)
            return None

    def _boot_notification(self) -> call.BootNotification:
        info = self.info
        assert info is not None
        return call.BootNotification(
            charge_point_vendor=self.settings.vendor,
            charge_point_model=self.settings.model,
            charge_box_serial_number=info.serial_number,
            charge_point_serial_number=info.serial_number,
            firmware_version=info.firmware_version,
            meter_type=f"Peblar {info.part_number}",
        )

    async def _send_status(self) -> None:
        status = self.status()
        if status == self._status_sent or not self.online:
            return
        state, error_code, vendor_code = status
        response = await self._call(
            call.StatusNotification(
                connector_id=CONNECTOR_ID,
                error_code=error_code,
                status=state,
                timestamp=iso(self.now()),
                vendor_error_code=vendor_code,
            )
        )
        if response is not None:
            self._status_sent = status

    def _sampled_values(self, snap: ChargerSnapshot, context: str) -> list[dict[str, Any]]:
        measurands = set(self.configuration.list_value("MeterValuesSampledData"))
        values: list[dict[str, Any]] = []

        def add(measurand: str, value: float, unit: str, phase: str | None = None) -> None:
            sample = {
                "value": str(round(value, 2)),
                "context": context,
                "measurand": measurand,
                "location": "Outlet",
                "unit": unit,
            }
            if phase:
                sample["phase"] = phase
            values.append(sample)

        if "Energy.Active.Import.Register" in measurands:
            add("Energy.Active.Import.Register", snap.energy_total_wh, "Wh")
        if "Power.Active.Import" in measurands:
            add("Power.Active.Import", snap.power_w, "W")
        if "Current.Import" in measurands:
            for index, current in enumerate(snap.currents_a, start=1):
                add("Current.Import", current, "A", f"L{index}")
        if "Voltage" in measurands:
            for index, voltage in enumerate(snap.voltages_v, start=1):
                add("Voltage", voltage, "V", f"L{index}-N")
        if "Current.Offered" in measurands:
            add("Current.Offered", snap.limit_actual_ma / 1000, "A")
        return values

    async def _send_meter_values(self, context: str) -> None:
        snap = self.tracker.last_snapshot
        if snap is None:
            return
        tx = self.tracker.transaction
        payload = {
            "connector_id": CONNECTOR_ID,
            "meter_value": [
                {"timestamp": iso(self.now()), "sampled_value": self._sampled_values(snap, context)}
            ],
        }
        if tx is None:
            await self._call(call.MeterValues(**payload))
            return
        # Transaction-related meter values are kept until delivered.
        self.store.enqueue(Action.meter_values, payload, tx.local_id)
        self._outbox_ready.set()

    async def _flush_outbox(self) -> None:
        while self.online and (message := self.store.outbox_peek()) is not None:
            payload = dict(message.payload)
            if message.action != Action.start_transaction and message.local_tx is not None:
                transaction_id = self.store.transaction_id(message.local_tx)
                if transaction_id is None:
                    LOGGER.error("Dropping %s: its StartTransaction was never confirmed", message.action)
                    self.store.outbox_delete(message.id)
                    continue
                payload["transaction_id"] = transaction_id
            try:
                response = await self.cp.call(getattr(call, message.action)(**payload))
            except (TimeoutError, ConnectionClosed):
                LOGGER.warning("Could not deliver %s, will retry", message.action)
                return
            if response is None:
                LOGGER.error("CSMS returned an error for %s, dropping it", message.action)
            elif message.action == Action.start_transaction:
                self._on_transaction_started(message.local_tx, response)
            elif message.action == Action.stop_transaction and response.id_tag_info:
                self.last_id_tag_status = response.id_tag_info.get("status")
            self.store.outbox_delete(message.id)

    def _on_transaction_started(self, local_id: int, response: Any) -> None:
        self.store.set_transaction_id(local_id, response.transaction_id)
        status = response.id_tag_info.get("status")
        self.last_id_tag_status = status
        LOGGER.info("Transaction %s confirmed, id tag status %s", response.transaction_id, status)
        tx = self.tracker.transaction
        if tx is None or tx.local_id != local_id:
            return
        if self.pending_tx_profile is not None:
            profile = {**self.pending_tx_profile, "transaction_id": response.transaction_id}
            self.pending_tx_profile = None
            if self.smart.set_profile(CONNECTOR_ID, profile, response.transaction_id) != ChargingProfileStatus.accepted:
                LOGGER.warning("Charging profile from RemoteStartTransaction rejected")
        if status in INVALID_ID_TAG_STATUSES and self.configuration.bool_value("StopTransactionOnInvalidId"):
            self.tracker.deauthorize(self.now())
        self.wake()

    # --- loops --------------------------------------------------------------

    async def poll_once(self) -> None:
        """Read the charger, update transactions, apply limits and report."""
        now = self.now()
        try:
            snap = await self.charger.snapshot()
        except Exception:  # noqa: BLE001 - keep running while the charger is away
            LOGGER.warning("Charger not reachable", exc_info=True)
            self.tracker.last_snapshot = None
        else:
            self.tracker.on_snapshot(snap, now, self.available)
            if self.tracker.transaction is None and self.pending_availability is not None:
                self._set_available(self.pending_availability)
            limit_ma = self.desired_limit_ma()
            if snap.limit_ma != limit_ma or self.applied_limit_ma != limit_ma:
                try:
                    await self.charger.set_current_limit(limit_ma)
                    self.applied_limit_ma = limit_ma
                except Exception:  # noqa: BLE001
                    LOGGER.warning("Setting the charge current limit failed", exc_info=True)
            interval = self.configuration.int_value("MeterValueSampleInterval")
            if (
                self.tracker.transaction is not None
                and interval > 0
                and (
                    self._last_meter_values is None
                    or (now - self._last_meter_values).total_seconds() >= interval
                )
            ):
                self._last_meter_values = now
                await self._send_meter_values(ReadingContext.sample_periodic)
        if self.store.outbox_size():
            self._outbox_ready.set()
        await self._send_status()
        for listener in self._listeners:
            listener()

    async def poll_loop(self) -> None:
        while True:
            await self.poll_once()
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.settings.poll_interval_s)

    async def _outbox_loop(self) -> None:
        while self.online:
            await self._outbox_ready.wait()
            self._outbox_ready.clear()
            await self._flush_outbox()

    async def _heartbeat_loop(self) -> None:
        while self.online:
            await asyncio.sleep(self.configuration.int_value("HeartbeatInterval"))
            await self._call(call.Heartbeat())

    def _headers(self) -> dict[str, str]:
        if not self.settings.csms_password:
            return {}
        credentials = f"{self.settings.charge_point_id}:{self.settings.csms_password}"
        return {"Authorization": "Basic " + base64.b64encode(credentials.encode()).decode()}

    async def _session(self, websocket: Any) -> None:
        self.cp = BridgeChargePoint(self.settings.charge_point_id, websocket, self)
        reader = asyncio.create_task(self.cp.start())
        tasks: list[asyncio.Task[None]] = []
        try:
            while True:
                response = await self.cp.call(self._boot_notification())
                if response is not None and response.status == RegistrationStatus.accepted:
                    break
                await asyncio.sleep(response.interval if response and response.interval else 60)
            if response.interval:
                self.configuration.change("HeartbeatInterval", str(response.interval))
            LOGGER.info("Registered with CSMS at %s", self.settings.csms_url)
            self.online = True
            self._status_sent = None
            await self._send_status()
            self._outbox_ready.set()
            tasks = [
                asyncio.create_task(self._outbox_loop()),
                asyncio.create_task(self._heartbeat_loop()),
            ]
            await reader
        finally:
            self.online = False
            for task in (*tasks, reader):
                task.cancel()
            self.cp = None

    async def connection_loop(self) -> None:
        attempt = 0
        while True:
            try:
                async with connect(
                    self.settings.csms_endpoint,
                    subprotocols=[Subprotocol("ocpp1.6")],
                    additional_headers=self._headers(),
                ) as websocket:
                    attempt = 0
                    await self._session(websocket)
            except (OSError, ConnectionClosed, TimeoutError) as err:
                LOGGER.warning("CSMS connection lost: %s", err)
            except Exception:
                LOGGER.exception("Unexpected error in CSMS connection")
            delay = RECONNECT_DELAYS_S[min(attempt, len(RECONNECT_DELAYS_S) - 1)]
            attempt += 1
            await asyncio.sleep(delay)

    async def run(self) -> None:
        self.info = await self.charger.info()
        self.smart = SmartCharging(self.store, self.info.phase_count)
        self.tracker = SessionTracker(self.store, self.smart, self.settings.id_tag)
        LOGGER.info(
            "Charger %s (%s), firmware %s",
            self.info.serial_number,
            self.info.part_number,
            self.info.firmware_version,
        )
        await asyncio.gather(self.poll_loop(), self.connection_loop())
