"""Config flow for Sony BRAVIA Theatre."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_discovered_service_info,
    async_scanner_devices_by_address,
)
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback

from .const import ADAPTER_AUTO, CONF_ADAPTER, DOMAIN, SVC_TANDEM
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
    """列出"能连到这台回音壁"的适配器/代理，供下拉框选。

    source 是适配器的 MAC（主机自带蓝牙是本地适配器地址，ESP32 代理是它自己的地址）。
    标签带上信号强度，方便一眼看出哪台是真扫得到、哪台只是缓存里还留着。
    """
    choices: dict[str, str] = {}
    coordinator = (hass.data.get(DOMAIN) or {}).get(entry.entry_id)
    names: set[str] = {entry.title.upper()}
    ident = (entry.data.get("ident") or "").upper()
    if ident:
        names.add(ident.split("|")[-1])
    addresses: list[str] = []
    for addr in [entry.data.get(CONF_ADDRESS), getattr(coordinator, "address", None)]:
        if addr and addr not in addresses:
            addresses.append(addr)
    if coordinator is not None:
        for addr in list(getattr(coordinator, "aliases", []) or []):
            if addr and addr not in addresses:
                addresses.append(addr)

    # 1) 广播视角：谁真的扫到了这台机器（含还没写回条目的新地址）
    labels: dict[str, str] = {}
    for info in async_discovered_service_info(hass, connectable=True):
        source = getattr(info, "source", None)
        if not source or not _belongs(info, addresses, names):
            continue
        rssi = getattr(info, "rssi", None)
        labels[source] = f"{source}  {rssi}dBm" if isinstance(rssi, int) else source

    # 2) 可连接句柄视角：补上适配器/代理自己的名字
    scanner_names: dict[str, str] = {}
    for addr in addresses:
        try:
            items = async_scanner_devices_by_address(hass, addr, connectable=True)
        except (KeyError, AttributeError):  # pragma: no cover - defensive
            items = []
        for item in items:
            source = getattr(item.scanner, "source", None)
            if not source:
                continue
            scanner_names[source] = getattr(item.scanner, "name", None) or ""

    for source in set(labels) | set(scanner_names):
        detail = labels.get(source, source)
        name = scanner_names.get(source) or ""
        choices[source] = f"{name}（{detail}）" if name else detail

    if current != ADAPTER_AUTO and current not in choices:
        choices[current] = f"{current}（当前设置，暂时没看到广播）"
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
        if user_input is not None:
            if user_input["mode"] == MODE_AUTO:
                return self.async_create_entry(title="", data={CONF_ADAPTER: ADAPTER_AUTO})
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
                title="", data={CONF_ADAPTER: user_input[CONF_ADAPTER]}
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

