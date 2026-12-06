"""Config flow for Sony BRAVIA Theatre."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_current_scanners,
    async_discovered_service_info,
)
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback

from .const import (
    ADAPTER_AUTO,
    CONF_ADAPTER,
    CONF_CONNECT_TIMEOUT,
    CONNECT_TIMEOUT,
    DOMAIN,
    SVC_TANDEM,
)
from .identity import family_of, identity_of, looks_like, name_of

_LOGGER = logging.getLogger(__name__)
MODE_AUTO = "auto"
MODE_ADAPTER = "adapter"


def _belongs(info: Any, addresses: list[str], names: set[str]) -> bool:
    """这条广播是不是本机：地址认识、名字对上，或广播特征像索尼回音壁。"""
    addr = (getattr(info, "address", "") or "").upper()
    if addr in addresses:
        return True
    name = (getattr(info, "name", None) or "").upper()
    if name and name != addr and name in names:
        return True
    return looks_like(info)


def adapter_choices(hass: Any, entry: ConfigEntry, current: str) -> dict[str, str]:
    """列出 HA 当前注册的全部蓝牙扫描器，不要求已发现回音壁广播。

    source 是适配器的 MAC（主机自带蓝牙是本地适配器地址，ESP32 代理是它自己的地址）。
    """
    choices: dict[str, str] = {}
    for scanner in async_current_scanners(hass):
        source = getattr(scanner, "source", None)
        if not source:
            continue
        name = getattr(scanner, "name", None) or ""
        choices[source] = f"{name}（{source}）" if name else source

    if current != ADAPTER_AUTO and current not in choices:
        choices[current] = f"{current}（当前未连接）"
    return choices


class BraviaTheatreConfigFlow(ConfigFlow, domain=DOMAIN):
    """Pick a discovered soundbar and validate that the Tandem channel answers."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> "BraviaTheatreOptionsFlow":
        return BraviaTheatreOptionsFlow()

    def __init__(self) -> None:
        self._address: str | None = None
        self._name: str = "Sony BRAVIA Theatre"
        self._ident: str | None = None

    def _same_device_configured(self, name: str | None, ident: str | None) -> bool:
        """回音壁用的是私有随机地址，换个地址不代表换了设备。

        优先比身份（与地址无关），旧条目没有存身份时退回比名字。
        """
        for entry in self._async_current_entries():
            if ident and entry.data.get("ident") == ident:
                return True
            if name and entry.title == name:
                return True
        return False

    async def async_step_bluetooth(self, discovery_info: BluetoothServiceInfoBleak) -> ConfigFlowResult:
        await self.async_set_unique_id(discovery_info.address.replace(":", "").lower())
        self._abort_if_unique_id_configured()
        ident = identity_of(discovery_info)
        if self._same_device_configured(discovery_info.name, ident):
            return self.async_abort(reason="already_configured")
        self._address = discovery_info.address
        self._name = discovery_info.name or self._name
        self._ident = ident
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            assert self._address
            data = {CONF_ADDRESS: self._address}
            if self._ident:
                data["ident"] = self._ident
            return self.async_create_entry(title=self._name, data=data)
        return self.async_show_form(
            step_id="confirm",
            description_placeholders={"name": self._name, "address": self._address or ""},
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._address = user_input[CONF_ADDRESS]
            return self.async_create_entry(
                title=self._name, data={CONF_ADDRESS: self._address}
            )

        # 同一台回音壁会在发现列表里出现多条（RPA 换地址 + 多台代理各自缓存一条，
        # 其中有的没名字）。按"广播族"归并，同一族里优先选带名字的那条，
        # 别把同一台机器列成两台让用户挑。
        groups: dict[str, dict] = {}
        # Follow the app: discover from every advertisement source, including
        # listen-only proxies. Connection is validated separately below.
        for info in async_discovered_service_info(self.hass, connectable=False):
            if not (SVC_TANDEM in [u.lower() for u in info.service_uuids] or looks_like(info)):
                continue
            name = name_of(info)
            entry = {
                "named": name is not None,
                "stamp": getattr(info, "time", 0) or 0,
                "address": info.address,
                "label": name or (info.name or info.address),
            }
            fam = family_of(info)
            prev = groups.get(fam)
            better = prev is None or (entry["named"], entry["stamp"]) > (prev["named"], prev["stamp"])
            if better:
                groups[fam] = entry

        if not groups:
            return self.async_abort(reason="no_devices_found")

        choices = {
            item["address"]: f"{item['label']} ({item['address']})" for item in groups.values()
        }
        address = async_ble_device_from_address(self.hass, next(iter(choices)))
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_ADDRESS): vol.In(choices)}),
            description_placeholders={"found": str(len(choices)), "probe": "ok" if address else "n/a"},
        )


class BraviaTheatreOptionsFlow(OptionsFlow):
    """选择由 HA 自动决定连接路径，或固定使用某台适配器。"""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        current = (
            entry.options.get(CONF_ADAPTER)
            or entry.data.get(CONF_ADAPTER)
            or ADAPTER_AUTO
        )
        current_timeout = float(
            entry.options.get(CONF_CONNECT_TIMEOUT)
            or entry.data.get(CONF_CONNECT_TIMEOUT)
            or CONNECT_TIMEOUT
        )
        if user_input is not None:
            self._pending_timeout = user_input[CONF_CONNECT_TIMEOUT]
            if user_input["mode"] == MODE_AUTO:
                return self.async_create_entry(
                    title="",
                    data={
                        CONF_ADAPTER: ADAPTER_AUTO,
                        CONF_CONNECT_TIMEOUT: self._pending_timeout,
                    },
                )
            return await self.async_step_adapter()
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "mode",
                        default=MODE_AUTO if current == ADAPTER_AUTO else MODE_ADAPTER,
                    ): vol.In(
                        {
                            MODE_AUTO: "HA 自动选择",
                            MODE_ADAPTER: "指定蓝牙适配器",
                        }
                    ),
                    vol.Required(
                        CONF_CONNECT_TIMEOUT, default=current_timeout
                    ): vol.All(
                        vol.Coerce(float), vol.Range(min=10.0, max=30.0)
                    ),
                }
            ),
        )

    async def async_step_adapter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        current = (
            entry.options.get(CONF_ADAPTER)
            or entry.data.get(CONF_ADAPTER)
            or ADAPTER_AUTO
        )
        choices = adapter_choices(self.hass, entry, current)
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    CONF_ADAPTER: user_input[CONF_ADAPTER],
                    CONF_CONNECT_TIMEOUT: getattr(
                        self, "_pending_timeout", CONNECT_TIMEOUT
                    ),
                },
            )
        if not choices:
            return self.async_abort(reason="no_adapters_found")
        default = current if current in choices else next(iter(choices))
        return self.async_show_form(
            step_id="adapter",
            data_schema=vol.Schema(
                {vol.Required(CONF_ADAPTER, default=default): vol.In(choices)}
            ),
        )

