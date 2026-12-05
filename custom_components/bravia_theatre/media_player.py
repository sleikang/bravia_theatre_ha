"""media_player platform: 电源 / 音量 / 静音 / 输入源.

关机或休眠时只呈现一个"开机"按钮：state 直接给 OFF，不显示为不可用，
这样界面上就只剩电源按钮，点它会走 coordinator.async_power_on() 尝试唤醒。
"""

from __future__ import annotations

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CAP_INPUT,
    CAP_MUTE,
    CAP_POWER,
    CAP_VOLUME,
    DOMAIN,
    INPUTS,
    MANUFACTURER,
)
from .coordinator import BraviaTheatreCoordinator

_INPUT_TO_ID = {label: key for key, label in INPUTS.items()}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: BraviaTheatreCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([BraviaTheatreMediaPlayer(coordinator, entry)])


class BraviaTheatreMediaPlayer(CoordinatorEntity[BraviaTheatreCoordinator], MediaPlayerEntity):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_supported_features = (
        MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.TURN_OFF
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_STEP
        | MediaPlayerEntityFeature.VOLUME_MUTE
        | MediaPlayerEntityFeature.SELECT_SOURCE
    )

    def __init__(self, coordinator: BraviaTheatreCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_media_player"
        self._attr_source_list = list(_INPUT_TO_ID)

    @property
    def device_info(self) -> dict:
        client = self.coordinator.client
        return {
            "identifiers": {(DOMAIN, self._entry.entry_id)},
            "manufacturer": MANUFACTURER,
            "name": self._entry.title,
            "model": client.info.get("model") if client else None,
            "sw_version": client.info.get("firmware") if client else None,
        }

    # ------------------------------------------------------------- state
    @property
    def available(self) -> bool:
        return True

    @property
    def state(self) -> MediaPlayerState:
        if not self.coordinator.connected:
            return MediaPlayerState.OFF
        return MediaPlayerState.OFF if self.coordinator.data.get(CAP_POWER) is False else MediaPlayerState.ON

    @property
    def volume_level(self) -> float | None:
        if not self.coordinator.connected:
            return None
        value = self.coordinator.data.get(CAP_VOLUME)
        return None if value is None else round(float(value) / 100, 2)

    @property
    def is_volume_muted(self) -> bool | None:
        value = self.coordinator.data.get(CAP_MUTE)
        return None if value is None else bool(value)

    @property
    def source(self) -> str | None:
        value = self.coordinator.data.get(CAP_INPUT)
        if value is None:
            return None
        try:
            return INPUTS.get(int(value))
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------- commands
    async def async_turn_on(self) -> None:
        await self.coordinator.async_power_on()

    async def async_turn_off(self) -> None:
        await self.coordinator.async_command("set_bool", CAP_POWER, False)

    async def async_set_volume_level(self, volume: float) -> None:
        await self.coordinator.async_command("set_int", CAP_VOLUME, round(volume * 100))

    async def async_volume_up(self) -> None:
        current = int(self.coordinator.data.get(CAP_VOLUME) or 0)
        await self.coordinator.async_command("set_int", CAP_VOLUME, min(100, current + 1))

    async def async_volume_down(self) -> None:
        current = int(self.coordinator.data.get(CAP_VOLUME) or 0)
        await self.coordinator.async_command("set_int", CAP_VOLUME, max(0, current - 1))

    async def async_mute_volume(self, mute: bool) -> None:
        await self.coordinator.async_command("set_bool", CAP_MUTE, mute)

    async def async_select_source(self, source: str) -> None:
        await self.coordinator.async_command("set_enum", CAP_INPUT, _INPUT_TO_ID[source])
