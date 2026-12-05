"""switch platform: 夜间模式 / 声场 / 语音模式."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, SWITCHES
from .coordinator import BraviaTheatreCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: BraviaTheatreCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        BraviaTheatreSwitch(coordinator, entry, code, name) for code, name in SWITCHES.items()
    )


class BraviaTheatreSwitch(CoordinatorEntity[BraviaTheatreCoordinator], SwitchEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BraviaTheatreCoordinator,
        entry: ConfigEntry,
        code: str,
        name: str,
    ) -> None:
        super().__init__(coordinator)
        self._code = code
        self._attr_name = name
        self._attr_unique_id = f"{entry.entry_id}_{code}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "manufacturer": MANUFACTURER,
            "name": entry.title,
        }

    @property
    def is_on(self) -> bool | None:
        value = self.coordinator.data.get(self._code)
        return None if value is None else bool(value)

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_command("set_bool", self._code, True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_command("set_bool", self._code, False)
