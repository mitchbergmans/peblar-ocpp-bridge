"""Entry point: python -m peblar_bridge."""

from __future__ import annotations

import asyncio
import logging
import os

import aiohttp

from .bridge import Bridge
from .charger import PeblarCharger
from .config import Settings
from .mqtt import HomeAssistantMqtt
from .store import Store

LOGGER = logging.getLogger("peblar_bridge")


async def supervisor_mqtt() -> dict[str, str] | None:
    """Ask the HA Supervisor for the MQTT broker credentials, if available."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return None
    try:
        async with (
            aiohttp.ClientSession() as session,
            session.get(
                "http://supervisor/services/mqtt",
                headers={"Authorization": f"Bearer {token}"},
            ) as response,
        ):
            if response.status != 200:
                return None
            return (await response.json())["data"]
    except aiohttp.ClientError:
        return None


async def main() -> None:
    settings = Settings.load()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    charger = PeblarCharger(settings.charger_host, settings.charger_password)
    store = Store(settings.db_path)
    bridge = Bridge(settings, charger, store)

    tasks = [bridge.run()]
    mqtt = (
        {
            "host": settings.mqtt_host,
            "port": settings.mqtt_port,
            "username": settings.mqtt_username,
            "password": settings.mqtt_password,
        }
        if settings.mqtt_host
        else await supervisor_mqtt()
    )
    if mqtt:
        tasks.append(
            HomeAssistantMqtt(bridge).run(
                mqtt["host"], int(mqtt["port"]), mqtt.get("username", ""), mqtt.get("password", "")
            )
        )
    else:
        LOGGER.info("No MQTT broker configured, Home Assistant entities disabled")
    try:
        await asyncio.gather(*tasks)
    finally:
        await charger.close()
        store.close()


if __name__ == "__main__":
    asyncio.run(main())
