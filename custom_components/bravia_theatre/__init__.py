"""Set up the Sony BRAVIA Theatre integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, Platform
from homeassistant.core import HomeAssistant

from .client import BraviaTheatreError
from .const import (
    ADAPTER_AUTO,
    CONF_ADAPTER,
    CONF_CONNECT_TIMEOUT,
    CONNECT_TIMEOUT,
    DOMAIN,
)
from .coordinator import BraviaTheatreCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.MEDIA_PLAYER,
    Platform.SELECT,
    Platform.SWITCH,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.BUTTON,
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = BraviaTheatreCoordinator(hass, entry, entry.data[CONF_ADDRESS])
    try:
        await coordinator.async_setup()
    except BraviaTheatreError as err:
        # 回音壁睡着了或暂时连不上：实体照常创建（界面显示为关机），轮询会自己重试
        _LOGGER.info("首次连接未成功（%s），实体照常创建，稍后自动重试", err)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    # 选项（用哪台适配器连接）改了要重建会话，才能按新适配器解析设备
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    # data 里的轮换地址会随连接变化被写回，那种改动不该触发重载，
    # 连接方式或单地址超时变更时重建会话。
    coordinator = (hass.data.get(DOMAIN) or {}).get(entry.entry_id)
    wanted = (
        entry.options.get(CONF_ADAPTER)
        or entry.data.get(CONF_ADAPTER)
        or ADAPTER_AUTO
    )
    wanted_timeout = float(
        entry.options.get(CONF_CONNECT_TIMEOUT)
        or entry.data.get(CONF_CONNECT_TIMEOUT)
        or CONNECT_TIMEOUT
    )
    if (
        coordinator is not None
        and coordinator.adapter == wanted
        and coordinator.connect_timeout == wanted_timeout
    ):
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        coordinator: BraviaTheatreCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_shutdown()
    return unloaded
