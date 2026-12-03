"""Mode selector for the Imou VD1 integration."""

from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DEFAULT_MODE, DOMAIN, MODE_CONTINUOUS, MODE_ON_DEMAND
from .entity import ImouVd1Entity

_LOGGER = logging.getLogger(__name__)

OPTIONS = [MODE_CONTINUOUS, MODE_ON_DEMAND]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    conn = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([ImouVd1ModeSelect(conn, entry)])


class ImouVd1ModeSelect(ImouVd1Entity, SelectEntity, RestoreEntity):
    _attr_translation_key = "mode"
    _attr_options = OPTIONS
    _attr_current_option = DEFAULT_MODE

    def __init__(self, conn, entry) -> None:
        super().__init__(conn, entry)
        self._attr_unique_id = f"{entry.entry_id}-mode"

    async def async_added_to_hass(self) -> None:
        last = await self.async_get_last_state()
        if last and last.state in OPTIONS:
            self._attr_current_option = last.state

        self.hass.data[DOMAIN][f"{self._entry.entry_id}_mode"] = self._attr_current_option
        await self._apply_mode(self._attr_current_option)

    async def async_select_option(self, option: str) -> None:
        if option == self._attr_current_option:
            return
        self._attr_current_option = option
        self.hass.data[DOMAIN][f"{self._entry.entry_id}_mode"] = option
        self.async_write_ha_state()
        await self._apply_mode(option)

    async def _apply_mode(self, mode: str) -> None:
        conn = self._conn
        if mode == MODE_CONTINUOUS:
            _LOGGER.info("Switching to continuous mode")
            if not conn.is_connected:
                await self.hass.async_add_executor_job(conn.wake_and_connect)
        else:
            _LOGGER.info("Switching to on-demand mode")
            await self.hass.async_add_executor_job(conn.suspend)
