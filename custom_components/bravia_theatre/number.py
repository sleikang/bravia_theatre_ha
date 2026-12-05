"""number platform: 后置环绕音量 / 低音电平 / A-V 同步."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, NUMBERS
from .coordinator import BraviaTheatreCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: BraviaTheatreCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        BraviaTheatreNumber(coordinator, entry, code, name, low, high, step)
        for code, (name, low, high, step) in NUMBERS.items()
    )


class BraviaTheatreNumber(CoordinatorEntity[BraviaTheatreCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_mode = NumberMode.SLIDER

    def __init__(
        self,
        coordinator: BraviaTheatreCoordinator,
        entry: ConfigEntry,
        code: str,
        name: str,
        low: float,
        high: float,
        step: float,
    ) -> None:
        super().__init__(coordinator)
        self._code = code
        self._attr_name = name
        self._attr_unique_id = f"{entry.entry_id}_{code}"
        self._attr_native_min_value = low
        self._attr_native_max_value = high
        self._attr_native_step = step
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "manufacturer": MANUFACTURER,
            "name": entry.title,
        }
        self._apply_range()

    def _apply_range(self) -> None:
        """设备下发的能力表（0x1031 里的 eg1_attributes.json）才是范围的真话。

        连上以后拿到表就按表改上下限；拿不到才退回常量里的 ±10。
        """
        caps = getattr(self.coordinator, "capabilities", None) or {}
        spec = caps.get(self._code)
        if not spec:
            return
        low, high = spec.get("min"), spec.get("max")
        if low is None or high is None:
            return
        if (low, high) == (self._attr_native_min_value, self._attr_native_max_value):
            return
        self._attr_native_min_value = float(low)
        self._attr_native_max_value = float(high)
        step = spec.get("step")
        if step:
            self._attr_native_step = float(step)
        self.async_write_ha_state()

    def _handle_coordinator_update(self) -> None:
        self._apply_range()
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> float | None:
        value = self.coordinator.data.get(self._code)
        return None if value is None else float(value)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_command("set_int", self._code, int(value))
