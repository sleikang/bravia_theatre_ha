"""button platform: 手动重连 / 手动重新配对."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import BraviaTheatreError
from .const import DOMAIN, MANUFACTURER
from .coordinator import BraviaTheatreCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: BraviaTheatreCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            BraviaTheatreButton(coordinator, entry, "reconnect", "重新连接", "mdi:bluetooth-connect"),
            BraviaTheatreButton(coordinator, entry, "repair", "重新配对", "mdi:link-variant"),
        ]
    )


class BraviaTheatreButton(CoordinatorEntity[BraviaTheatreCoordinator], ButtonEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BraviaTheatreCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "manufacturer": MANUFACTURER,
            "name": entry.title,
        }

    async def async_press(self) -> None:
        try:
            if self._key == "reconnect":
                await self.coordinator.async_reconnect()
            else:
                await self.coordinator.async_repair()
        except (BraviaTheatreError, OSError, TimeoutError) as err:
            raise HomeAssistantError(f"{self._attr_name}失败：{err}") from err