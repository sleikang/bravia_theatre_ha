"""select platform: 枚举型设置（声音切换 / 声场类型 / 音频DRC / 输入源 ...）."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, SELECTS
from .coordinator import BraviaTheatreCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: BraviaTheatreCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        BraviaTheatreSelect(coordinator, entry, code, name, options)
        for code, (name, options) in SELECTS.items()
    )


class BraviaTheatreSelect(CoordinatorEntity[BraviaTheatreCoordinator], SelectEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BraviaTheatreCoordinator,
        entry: ConfigEntry,
        code: str,
        name: str,
        options: dict[int, str],
    ) -> None:
        super().__init__(coordinator)
        self._code = code
        self._options = options
        self._attr_name = name
        self._attr_unique_id = f"{entry.entry_id}_{code}"
        self._attr_options = [options[k] for k in sorted(options)]
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "manufacturer": MANUFACTURER,
            "name": entry.title,
        }

    @property
    def current_option(self) -> str | None:
        value = self.coordinator.data.get(self._code)
        if value is None:
            return None
        try:
            return self._options.get(int(value))
        except (TypeError, ValueError):
            return None

    async def async_select_option(self, option: str) -> None:
        for key, label in self._options.items():
            if label == option:
                await self.coordinator.async_command("set_enum", self._code, key)
                return
        raise ValueError(f"{option} is not a valid choice for {self._code}")