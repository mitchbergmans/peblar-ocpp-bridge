"""Home Assistant entities over MQTT discovery."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import aiomqtt

from .bridge import Bridge

LOGGER = logging.getLogger(__name__)


class HomeAssistantMqtt:
    """Publishes bridge state and accepts a current limit override from HA."""

    def __init__(self, bridge: Bridge) -> None:
        self._bridge = bridge
        settings = bridge.settings
        self._node = f"peblar_bridge_{settings.charge_point_id}".lower()
        self._base = f"peblar_bridge/{settings.charge_point_id}"
        self._dirty = asyncio.Event()
        bridge.add_listener(self._dirty.set)

    def _device(self) -> dict[str, Any]:
        info = self._bridge.info
        return {
            "identifiers": [self._node],
            "name": "Peblar OCPP bridge",
            "manufacturer": self._bridge.settings.vendor,
            "model": info.part_number if info else None,
            "serial_number": info.serial_number if info else None,
            "sw_version": info.firmware_version if info else None,
        }

    def _discovery(self) -> list[tuple[str, dict[str, Any]]]:
        state = f"{self._base}/state"
        common = {"device": self._device(), "state_topic": state}

        def sensor(key: str, name: str, **extra: Any) -> tuple[str, dict[str, Any]]:
            return (
                f"sensor/{self._node}/{key}/config",
                {
                    **common,
                    "name": name,
                    "unique_id": f"{self._node}_{key}",
                    "value_template": f"{{{{ value_json.{key} }}}}",
                    **extra,
                },
            )

        return [
            sensor("ocpp_status", "OCPP status"),
            sensor("power", "Power", unit_of_measurement="W", device_class="power", state_class="measurement"),
            sensor("session_energy", "Session energy", unit_of_measurement="kWh", device_class="energy", state_class="total"),
            sensor("energy_total", "Energy total", unit_of_measurement="kWh", device_class="energy", state_class="total_increasing"),
            sensor("limit", "Applied current limit", unit_of_measurement="A", device_class="current"),
            sensor("transaction_id", "Transaction id"),
            sensor("id_tag_status", "Id tag status"),
            sensor("outbox", "Undelivered OCPP messages"),
            (
                f"binary_sensor/{self._node}/csms_connected/config",
                {
                    **common,
                    "name": "CSMS connected",
                    "unique_id": f"{self._node}_csms_connected",
                    "device_class": "connectivity",
                    "value_template": "{{ 'ON' if value_json.csms_connected else 'OFF' }}",
                },
            ),
            (
                f"number/{self._node}/ha_limit/config",
                {
                    **common,
                    "name": "Max current (Home Assistant)",
                    "unique_id": f"{self._node}_ha_limit",
                    "command_topic": f"{self._base}/ha_limit/set",
                    "value_template": "{{ value_json.ha_limit }}",
                    "min": 0,
                    "max": self._bridge.settings.max_current_a,
                    "step": 1,
                    "unit_of_measurement": "A",
                    "mode": "box",
                },
            ),
        ]

    def _state(self) -> dict[str, Any]:
        bridge = self._bridge
        snap = bridge.tracker.last_snapshot
        tx = bridge.tracker.transaction
        session_wh = snap.energy_total_wh - tx.meter_start if snap and tx else 0
        return {
            "ocpp_status": bridge.status()[0],
            "power": snap.power_w if snap else None,
            "session_energy": round(session_wh / 1000, 3),
            "energy_total": round(snap.energy_total_wh / 1000, 3) if snap else None,
            "limit": bridge.desired_limit_ma() / 1000,
            "transaction_id": tx.transaction_id if tx else None,
            "id_tag_status": bridge.last_id_tag_status,
            "outbox": bridge.store.outbox_size(),
            "csms_connected": bridge.online,
            "ha_limit": bridge.ha_limit_a if bridge.ha_limit_a is not None else bridge.settings.max_current_a,
        }

    async def run(self, host: str, port: int, username: str, password: str) -> None:
        while True:
            try:
                async with aiomqtt.Client(
                    host, port, username=username or None, password=password or None
                ) as client:
                    prefix = self._bridge.settings.mqtt_discovery_prefix
                    for topic, payload in self._discovery():
                        await client.publish(f"{prefix}/{topic}", json.dumps(payload), retain=True)
                    await client.subscribe(f"{self._base}/ha_limit/set")
                    await asyncio.gather(self._publish_loop(client), self._command_loop(client))
            except aiomqtt.MqttError as err:
                LOGGER.warning("MQTT connection lost: %s", err)
                await asyncio.sleep(10)

    async def _publish_loop(self, client: aiomqtt.Client) -> None:
        while True:
            await client.publish(f"{self._base}/state", json.dumps(self._state()))
            await self._dirty.wait()
            self._dirty.clear()

    async def _command_loop(self, client: aiomqtt.Client) -> None:
        async for message in client.messages:
            try:
                value = float(message.payload.decode())
            except ValueError:
                continue
            max_current = self._bridge.settings.max_current_a
            self._bridge.ha_limit_a = None if value >= max_current else max(value, 0)
            LOGGER.info("Home Assistant current limit set to %s A", value)
            self._bridge.wake()
