"""End-to-end: bridge with a fake charger against a mock CSMS over a real websocket."""

import asyncio
import contextlib
import itertools
from datetime import UTC, datetime
from typing import Any

import pytest
from ocpp.routing import on
from ocpp.v16 import ChargePoint
from ocpp.v16 import call, call_result
from ocpp.v16.enums import Action, RegistrationStatus
from peblar import CPState
from websockets.asyncio.server import serve

from peblar_bridge.bridge import Bridge
from peblar_bridge.charger import ChargerInfo, ChargerSnapshot
from peblar_bridge.config import Settings
from peblar_bridge.store import Store

TX_IDS = itertools.count(100)


class FakeCharger:
    def __init__(self) -> None:
        self.cp_state = CPState.NO_EV_CONNECTED
        self.energy_wh = 10_000
        self.limit_ma = 16_000
        # Limit set by another controller, e.g. EVCC over Modbus.
        self.external_limit_ma = 32_000
        self.limit_writes: list[int] = []
        self.reachable = True

    async def info(self) -> ChargerInfo:
        return ChargerInfo("SN123", "WLAC1", "1.10.0", 3)

    async def snapshot(self) -> ChargerSnapshot:
        if not self.reachable:
            raise ConnectionError("charger offline")
        actual_ma = min(self.limit_ma, self.external_limit_ma)
        charging = self.cp_state == CPState.CHARGING and actual_ma > 0
        return ChargerSnapshot(
            cp_state=self.cp_state if actual_ma > 0 or self.cp_state == CPState.NO_EV_CONNECTED else CPState.CHARGING_SUSPENDED,
            energy_total_wh=self.energy_wh,
            energy_session_wh=0,
            power_w=11_000 if charging else 0,
            currents_a=[16.0, 16.0, 16.0] if charging else [0.0, 0.0, 0.0],
            voltages_v=[230.0, 230.0, 230.0],
            limit_ma=self.limit_ma,
            limit_actual_ma=actual_ma,
        )

    async def set_current_limit(self, limit_ma: int) -> None:
        self.limit_ma = limit_ma
        self.limit_writes.append(limit_ma)

    async def reboot(self) -> bool:
        return True

    async def unlock_connector(self) -> bool:
        return True

    async def close(self) -> None:
        pass


class Csms(ChargePoint):
    def __init__(self, cp_id: str, connection: Any, log: list) -> None:
        super().__init__(cp_id, connection)
        self.log = log

    @on(Action.boot_notification)
    async def boot(self, **kwargs):
        self.log.append(("BootNotification", kwargs))
        return call_result.BootNotification(
            current_time=datetime.now(UTC).isoformat(), interval=300, status=RegistrationStatus.accepted
        )

    @on(Action.heartbeat)
    async def heartbeat(self, **kwargs):
        return call_result.Heartbeat(current_time=datetime.now(UTC).isoformat())

    @on(Action.status_notification)
    async def status(self, **kwargs):
        self.log.append(("StatusNotification", kwargs))
        return call_result.StatusNotification()

    @on(Action.start_transaction)
    async def start_tx(self, **kwargs):
        transaction_id = next(TX_IDS)
        self.log.append(("StartTransaction", {**kwargs, "assigned_id": transaction_id}))
        return call_result.StartTransaction(transaction_id=transaction_id, id_tag_info={"status": "Accepted"})

    @on(Action.meter_values)
    async def meter_values(self, **kwargs):
        self.log.append(("MeterValues", kwargs))
        return call_result.MeterValues()

    @on(Action.stop_transaction)
    async def stop_tx(self, **kwargs):
        self.log.append(("StopTransaction", kwargs))
        return call_result.StopTransaction()


class Harness:
    def __init__(self, tmp_path) -> None:
        self.log: list[tuple[str, dict]] = []
        self.csms: Csms | None = None
        self.charger = FakeCharger()
        self.db = str(tmp_path / "bridge.sqlite3")
        self.server = None
        self.port = 0
        self.bridge: Bridge | None = None
        self.task: asyncio.Task | None = None

    async def start_server(self) -> None:
        async def handler(ws):
            self.csms = Csms(ws.request.path.strip("/"), ws, self.log)
            await self.csms.start()

        self.server = await serve(handler, "127.0.0.1", self.port, subprotocols=["ocpp1.6"])
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop_server(self) -> None:
        self.server.close()
        await self.server.wait_closed()

    def start_bridge(self) -> None:
        settings = Settings(
            charger_host="fake",
            charger_password="secret",
            csms_url=f"ws://127.0.0.1:{self.port}",
            charge_point_id="CP1",
            poll_interval_s=0.05,
            db_path=self.db,
        )
        self.bridge = Bridge(settings, self.charger, Store(self.db))
        self.bridge.configuration.change("MeterValueSampleInterval", "1")
        self.task = asyncio.create_task(self.bridge.run())

    async def stop_bridge(self) -> None:
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task

    def messages(self, action: str) -> list[dict]:
        return [payload for name, payload in self.log if name == action]

    def statuses(self) -> list[str]:
        return [p["status"] for p in self.messages("StatusNotification")]


async def wait_for(predicate, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


@pytest.fixture
async def harness(tmp_path):
    h = Harness(tmp_path)
    await h.start_server()
    yield h
    if h.task:
        await h.stop_bridge()
    await h.stop_server()


async def test_plug_and_charge_session(harness):
    harness.start_bridge()
    await wait_for(lambda: harness.statuses() == ["Available"])
    boot = harness.messages("BootNotification")[0]
    assert boot["charge_point_vendor"] == "PeblarOcppBridge"
    assert boot["charge_box_serial_number"] == "SN123"

    harness.charger.cp_state = CPState.CHARGING
    await wait_for(lambda: harness.messages("StartTransaction"))
    start = harness.messages("StartTransaction")[0]
    assert start["meter_start"] == 10_000
    assert start["id_tag"] == "PLUGANDCHARGE"
    await wait_for(lambda: "Charging" in harness.statuses())

    harness.charger.energy_wh = 17_500
    await wait_for(lambda: any(
        v["value"] == "17500" for m in harness.messages("MeterValues") for v in m["meter_value"][0]["sampled_value"]
    ))
    assert all(m["transaction_id"] == harness.bridge.active_transaction_id() for m in harness.messages("MeterValues"))

    harness.charger.cp_state = CPState.NO_EV_CONNECTED
    await wait_for(lambda: harness.messages("StopTransaction"))
    stop = harness.messages("StopTransaction")[0]
    assert stop["meter_stop"] == 17_500
    assert stop["reason"] == "EVDisconnected"
    assert stop["transaction_id"] == start["assigned_id"]
    await wait_for(lambda: harness.statuses()[-1] == "Available")


async def test_charging_profile_sets_current_limit(harness):
    harness.start_bridge()
    await wait_for(lambda: harness.csms is not None and harness.bridge.online)
    harness.charger.cp_state = CPState.CHARGING
    await wait_for(lambda: harness.bridge.active_transaction_id() is not None)

    response = await harness.csms.call(call.SetChargingProfile(
        connector_id=1,
        cs_charging_profiles={
            "chargingProfileId": 1,
            "stackLevel": 0,
            "chargingProfilePurpose": "TxProfile",
            "chargingProfileKind": "Relative",
            "chargingSchedule": {"chargingRateUnit": "A", "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 10}]},
        },
    ))
    assert response.status == "Accepted"
    await wait_for(lambda: harness.charger.limit_ma == 10_000)

    composite = await harness.csms.call(call.GetCompositeSchedule(connector_id=1, duration=300))
    assert composite.charging_schedule["charging_schedule_period"][0]["limit"] == 10


async def test_pause_by_other_controller_reports_suspended_evse(harness):
    harness.charger.external_limit_ma = 0
    harness.start_bridge()
    await wait_for(lambda: harness.bridge.online)
    harness.charger.cp_state = CPState.CHARGING
    await wait_for(lambda: harness.messages("StartTransaction"))
    await wait_for(lambda: harness.statuses()[-1] == "SuspendedEVSE")

    harness.charger.external_limit_ma = 16_000
    await wait_for(lambda: harness.statuses()[-1] == "Charging")
    assert len(harness.messages("StartTransaction")) == 1
    assert not harness.messages("StopTransaction")


async def test_remote_stop_pauses_until_unplugged(harness):
    harness.start_bridge()
    await wait_for(lambda: harness.csms is not None and harness.bridge.online)
    harness.charger.cp_state = CPState.CHARGING
    await wait_for(lambda: harness.bridge.active_transaction_id() is not None)
    tx_id = harness.bridge.active_transaction_id()

    response = await harness.csms.call(call.RemoteStopTransaction(transaction_id=tx_id))
    assert response.status == "Accepted"
    await wait_for(lambda: harness.messages("StopTransaction"))
    assert harness.messages("StopTransaction")[0]["reason"] == "Remote"
    await wait_for(lambda: harness.charger.limit_ma == 0)
    await wait_for(lambda: harness.statuses()[-1] == "Finishing")
    await asyncio.sleep(0.3)
    assert len(harness.messages("StartTransaction")) == 1, "no new transaction while paused"

    harness.charger.cp_state = CPState.NO_EV_CONNECTED
    await wait_for(lambda: harness.charger.limit_ma == 16_000)
    await wait_for(lambda: harness.statuses()[-1] == "Available")


async def test_remote_start_after_remote_stop(harness):
    harness.start_bridge()
    await wait_for(lambda: harness.csms is not None and harness.bridge.online)
    harness.charger.cp_state = CPState.CHARGING
    await wait_for(lambda: harness.bridge.active_transaction_id() is not None)
    await harness.csms.call(call.RemoteStopTransaction(transaction_id=harness.bridge.active_transaction_id()))
    await wait_for(lambda: harness.charger.limit_ma == 0)

    response = await harness.csms.call(call.RemoteStartTransaction(id_tag="APPUSER", connector_id=1))
    assert response.status == "Accepted"
    await wait_for(lambda: len(harness.messages("StartTransaction")) == 2)
    assert harness.messages("StartTransaction")[1]["id_tag"] == "APPUSER"
    await wait_for(lambda: harness.charger.limit_ma == 16_000)


async def test_offline_session_is_delivered_after_reconnect(harness):
    harness.start_bridge()
    await wait_for(lambda: harness.bridge.online)
    await harness.stop_server()
    await wait_for(lambda: not harness.bridge.online)

    harness.charger.cp_state = CPState.CHARGING
    await asyncio.sleep(0.3)
    harness.charger.energy_wh = 12_000
    harness.charger.cp_state = CPState.NO_EV_CONNECTED
    await asyncio.sleep(0.3)
    assert harness.bridge.store.outbox_size() >= 2

    await harness.start_server()
    await wait_for(lambda: harness.messages("StopTransaction"), timeout=15)
    start = harness.messages("StartTransaction")[0]
    stop = harness.messages("StopTransaction")[0]
    assert start["meter_start"] == 10_000
    assert stop["meter_stop"] == 12_000
    assert harness.bridge.store.outbox_size() == 0


async def test_restart_mid_session_keeps_transaction(harness):
    harness.start_bridge()
    await wait_for(lambda: harness.bridge.online)
    harness.charger.cp_state = CPState.CHARGING
    await wait_for(lambda: harness.bridge.active_transaction_id() is not None)
    tx_id = harness.bridge.active_transaction_id()
    await harness.stop_bridge()

    harness.charger.energy_wh = 15_000
    harness.start_bridge()
    await wait_for(lambda: harness.bridge.online)
    await asyncio.sleep(0.3)
    assert len(harness.messages("StartTransaction")) == 1
    assert harness.bridge.active_transaction_id() == tx_id

    harness.charger.cp_state = CPState.NO_EV_CONNECTED
    await wait_for(lambda: harness.messages("StopTransaction"))
    assert harness.messages("StopTransaction")[0]["transaction_id"] == tx_id
    assert harness.messages("StopTransaction")[0]["meter_stop"] == 15_000


async def test_unknown_configuration_and_unsupported_actions(harness):
    harness.start_bridge()
    await wait_for(lambda: harness.csms is not None and harness.bridge.online)
    config = await harness.csms.call(call.GetConfiguration(key=["HeartbeatInterval", "Bogus"]))
    assert config.configuration_key[0]["key"] == "HeartbeatInterval"
    assert config.unknown_key == ["Bogus"]
    changed = await harness.csms.call(call.ChangeConfiguration(key="NumberOfConnectors", value="2"))
    assert changed.status == "Rejected"
    reserve = await harness.csms.call(call.ReserveNow(connector_id=1, expiry_date="2030-01-01T00:00:00Z", id_tag="X", reservation_id=1))
    assert reserve.status == "Rejected"
