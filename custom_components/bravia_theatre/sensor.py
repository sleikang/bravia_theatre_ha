"""sensor platform: 同步状态诊断（把设备真实回报的原始码表摊出来）."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, POLL_CODES
from .coordinator import BraviaTheatreCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: BraviaTheatreCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([BraviaTheatreDiagnostic(coordinator, entry)])


class BraviaTheatreDiagnostic(CoordinatorEntity[BraviaTheatreCoordinator], SensorEntity):
    """One entity that exposes every raw capability code the device reported."""

    _attr_has_entity_name = True
    _attr_name = "同步状态"
    _attr_icon = "mdi:bluetooth-connect"
    _attr_entity_registry_enabled_default = True

    def __init__(self, coordinator: BraviaTheatreCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_sync"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "manufacturer": MANUFACTURER,
            "name": entry.title,
        }

    @property
    def native_value(self) -> int:
        return len(self.coordinator.data or {})

    @property
    def extra_state_attributes(self) -> dict:
        states = self.coordinator.data or {}
        client = self.coordinator.client
        return {
            "codes": {k: (v if isinstance(v, (int, float, bool, str)) else str(v)) for k, v in states.items()},
            "missing": [c for c in POLL_CODES if c not in states],
            "connected": self.coordinator.connected,
            "encrypted": bool(client and client.encrypted),
            "presence": self.coordinator.presence,
            "seen": self.coordinator.seen,
            "last_error": self.coordinator.last_error,
            "address": self.coordinator.address,
            "adapter": self.coordinator.adapter,
            "connect_timeout": self.coordinator.connect_timeout,
            "connection_source": self.coordinator.source,
            "capabilities": self.coordinator.capabilities,
            "info": (client.info if client else {}),
        }
