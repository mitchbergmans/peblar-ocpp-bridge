"""OCPP 1.6J charge point: handlers for CSMS-initiated messages.

Each handler delegates to the Bridge. Actions without a handler are answered
by the ocpp library with a NotImplemented CallError.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from ocpp.routing import after, on
from ocpp.v16 import ChargePoint
from ocpp.v16 import call_result as result
from ocpp.v16.enums import (
    Action,
    AvailabilityType,
    CancelReservationStatus,
    ChargingProfileStatus,
    ClearCacheStatus,
    ClearChargingProfileStatus,
    ConfigurationStatus,
    DataTransferStatus,
    GetCompositeScheduleStatus,
    MessageTrigger,
    RemoteStartStopStatus,
    ReservationStatus,
    ResetStatus,
    TriggerMessageStatus,
    UnlockStatus,
    UpdateStatus,
)

if TYPE_CHECKING:
    from .bridge import Bridge


class BridgeChargePoint(ChargePoint):
    """The bridge as seen by the CSMS."""

    def __init__(self, charge_point_id: str, connection: Any, bridge: Bridge) -> None:
        super().__init__(charge_point_id, connection)
        self.bridge = bridge

    @on(Action.remote_start_transaction)
    async def on_remote_start(self, id_tag: str, **_: Any) -> result.RemoteStartTransaction:
        accepted = self.bridge.tracker.remote_start(id_tag)
        return result.RemoteStartTransaction(
            status=RemoteStartStopStatus.accepted if accepted else RemoteStartStopStatus.rejected
        )

    @after(Action.remote_start_transaction)
    async def after_remote_start(self, charging_profile: dict | None = None, **_: Any) -> None:
        if charging_profile is not None:
            self.bridge.pending_tx_profile = charging_profile
        self.bridge.wake()

    @on(Action.remote_stop_transaction)
    async def on_remote_stop(self, transaction_id: int, **_: Any) -> result.RemoteStopTransaction:
        accepted = self.bridge.tracker.remote_stop(transaction_id, self.bridge.now())
        if accepted:
            self.bridge.wake()
        return result.RemoteStopTransaction(
            status=RemoteStartStopStatus.accepted if accepted else RemoteStartStopStatus.rejected
        )

    @on(Action.change_availability)
    async def on_change_availability(
        self, connector_id: int, type: str, **_: Any
    ) -> result.ChangeAvailability:
        status = self.bridge.change_availability(type == AvailabilityType.operative)
        self.bridge.wake()
        return result.ChangeAvailability(status=status)

    @on(Action.reset)
    async def on_reset(self, type: str, **_: Any) -> result.Reset:
        if not self.bridge.can_reset(type):
            return result.Reset(status=ResetStatus.rejected)
        return result.Reset(status=ResetStatus.accepted)

    @after(Action.reset)
    async def after_reset(self, type: str, **_: Any) -> None:
        # After-handlers run inside the receive loop; the reset sends calls
        # of its own and must not block that loop waiting for their answers.
        if self.bridge.can_reset(type):
            asyncio.create_task(self.bridge.reset(type))

    @on(Action.unlock_connector)
    async def on_unlock(self, connector_id: int, **_: Any) -> result.UnlockConnector:
        status = await self.bridge.unlock_connector()
        return result.UnlockConnector(status=status)

    @on(Action.get_configuration)
    async def on_get_configuration(self, key: list[str] | None = None, **_: Any) -> result.GetConfiguration:
        known, unknown = self.bridge.configuration.get(key)
        return result.GetConfiguration(configuration_key=known, unknown_key=unknown or None)

    @on(Action.change_configuration)
    async def on_change_configuration(self, key: str, value: str, **_: Any) -> result.ChangeConfiguration:
        status = self.bridge.configuration.change(key, value)
        if status == ConfigurationStatus.accepted:
            self.bridge.wake()
        return result.ChangeConfiguration(status=status)

    @on(Action.clear_cache)
    async def on_clear_cache(self, **_: Any) -> result.ClearCache:
        return result.ClearCache(status=ClearCacheStatus.accepted)

    @on(Action.set_charging_profile)
    async def on_set_charging_profile(
        self, connector_id: int, cs_charging_profiles: dict, **_: Any
    ) -> result.SetChargingProfile:
        status = self.bridge.smart.set_profile(
            connector_id, cs_charging_profiles, self.bridge.active_transaction_id()
        )
        if status == ChargingProfileStatus.accepted:
            self.bridge.wake()
        return result.SetChargingProfile(status=status)

    @on(Action.clear_charging_profile)
    async def on_clear_charging_profile(
        self,
        id: int | None = None,
        charging_profile_purpose: str | None = None,
        stack_level: int | None = None,
        **_: Any,
    ) -> result.ClearChargingProfile:
        removed = self.bridge.smart.clear(id, charging_profile_purpose, stack_level)
        self.bridge.wake()
        return result.ClearChargingProfile(
            status=ClearChargingProfileStatus.accepted if removed else ClearChargingProfileStatus.unknown
        )

    @on(Action.get_composite_schedule)
    async def on_get_composite_schedule(
        self,
        connector_id: int,
        duration: int,
        charging_rate_unit: str | None = None,
        **_: Any,
    ) -> result.GetCompositeSchedule:
        if connector_id not in (0, 1):
            return result.GetCompositeSchedule(status=GetCompositeScheduleStatus.rejected)
        schedule = self.bridge.composite_schedule(duration, charging_rate_unit)
        return result.GetCompositeSchedule(
            status=GetCompositeScheduleStatus.accepted,
            connector_id=connector_id,
            schedule_start=schedule["start_schedule"],
            charging_schedule=schedule,
        )

    @on(Action.trigger_message)
    async def on_trigger_message(self, requested_message: str, **_: Any) -> result.TriggerMessage:
        supported = {
            MessageTrigger.boot_notification,
            MessageTrigger.heartbeat,
            MessageTrigger.status_notification,
            MessageTrigger.meter_values,
        }
        status = (
            TriggerMessageStatus.accepted
            if requested_message in supported
            else TriggerMessageStatus.not_implemented
        )
        return result.TriggerMessage(status=status)

    @after(Action.trigger_message)
    async def after_trigger_message(self, requested_message: str, **_: Any) -> None:
        # Run outside the handler so the response goes out first.
        asyncio.create_task(self.bridge.trigger(requested_message))

    @on(Action.send_local_list)
    async def on_send_local_list(self, list_version: int, **_: Any) -> result.SendLocalList:
        # Plug and charge: the list is not used, only its version is kept.
        self.bridge.store.set("local_list_version", list_version)
        return result.SendLocalList(status=UpdateStatus.accepted)

    @on(Action.get_local_list_version)
    async def on_get_local_list_version(self, **_: Any) -> result.GetLocalListVersion:
        return result.GetLocalListVersion(list_version=self.bridge.store.get("local_list_version", 0))

    @on(Action.reserve_now)
    async def on_reserve_now(self, **_: Any) -> result.ReserveNow:
        return result.ReserveNow(status=ReservationStatus.rejected)

    @on(Action.cancel_reservation)
    async def on_cancel_reservation(self, **_: Any) -> result.CancelReservation:
        return result.CancelReservation(status=CancelReservationStatus.rejected)

    @on(Action.data_transfer)
    async def on_data_transfer(self, **_: Any) -> result.DataTransfer:
        return result.DataTransfer(status=DataTransferStatus.unknown_vendor_id)
