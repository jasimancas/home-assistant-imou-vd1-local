"""Buttons for the Imou VD1 integration."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, MODE_ON_DEMAND
from .entity import ImouVd1Entity

_LOGGER = logging.getLogger(__name__)

WAKE_CONNECT_TIMEOUT = 15.0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    conn = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        ImouVd1WakeButton(conn, entry),
        ImouVd1DoorbellButton(conn, entry),
    ])


class ImouVd1WakeButton(ImouVd1Entity, ButtonEntity):
    _attr_translation_key = "wake"

    def __init__(self, conn, entry) -> None:
        super().__init__(conn, entry)
        self._attr_unique_id = f"{entry.entry_id}-wake"

    async def async_press(self) -> None:
        await self.hass.async_add_executor_job(self._conn.wake)


class ImouVd1DoorbellButton(ImouVd1Entity, ButtonEntity):
    _attr_translation_key = "doorbell"
    _attr_icon = "mdi:doorbell"

    def __init__(self, conn, entry) -> None:
        super().__init__(conn, entry)
        self._attr_unique_id = f"{entry.entry_id}-doorbell"

    async def async_press(self) -> None:
        mode = self.hass.data.get(DOMAIN, {}).get(
            f"{self._entry.entry_id}_mode", "continuous"
        )
        if mode == MODE_ON_DEMAND and not self._conn.is_connected:
            _LOGGER.info("Doorbell: waking camera")
            await asyncio.wait_for(
                self.hass.async_add_executor_job(self._conn.wake_and_connect),
                timeout=WAKE_CONNECT_TIMEOUT,
            )
            await asyncio.sleep(2.0)

        from homeassistant.helpers import entity_registry as er
        reg = er.async_get(self.hass)
        cam = next(
            (e for e in er.async_entries_for_config_entry(reg, self._entry.entry_id)
             if e.domain == "camera"),
            None,
        )
        if cam is None:
            _LOGGER.error("Doorbell: no camera entity found")
            return

        await self.hass.services.async_call(
            "camera", "snapshot",
            {"entity_id": cam.entity_id, "filename": "/media/timbre/snap.jpg"},
            blocking=True,
        )

        self.hass.bus.async_fire("imou_vd1_doorbell", {
            "entry_id": self._entry.entry_id,
            "camera": cam.entity_id,
            "snapshot": "/media/timbre/snap.jpg",
        })
