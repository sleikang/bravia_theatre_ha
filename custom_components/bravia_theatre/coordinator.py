"""Coordinator that owns the BLE session.

设计要点（都是真机踩出来的）：

* 回音壁关机/休眠会断链，关机后不值得一直重连 —— 用 BLE 广播是否还在判断"设备醒着"。
* 回音壁用私有随机地址，十几分钟换一次 —— 靠名字/服务 UUID 找回，并把新地址写回条目。
* 自动模式每次都由 HA 解析连接适配器；指定模式的广播发现和 GATT 连接都固定使用所选来源。
  Bond 密钥属于各自的主机/代理，换来源后集成会按需重新配对。
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .client import BraviaTheatreClient, BraviaTheatreError
from .identity import family_of, identity_of, is_tandem, looks_like, name_of
from .const import (
    ADAPTER_AUTO,
    CAP_POWER,
    CONF_ADAPTER,
    CONF_CONNECT_TIMEOUT,
    CONNECT_TIMEOUT,
    DOMAIN,
    POLL_CODES,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


def _device_source(device: BLEDevice) -> str | None:
    """这条 BLEDevice 是哪台适配器/代理给的（HA 放在 details['source'] 里）。"""
    details = getattr(device, "details", None) or {}
    if isinstance(details, dict):
        return details.get("source") or details.get("scanner_source")
    return None


class BraviaTheatreCoordinator(DataUpdateCoordinator[dict]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, address: str) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )
        self.address = address.upper()
        self.client: BraviaTheatreClient | None = None
        self._entry = entry
        # auto = 每次都让 HA 自己挑适配器；否则广播发现和连接固定用该来源。
        self._adapter: str = (
            entry.options.get(CONF_ADAPTER)
            or entry.data.get(CONF_ADAPTER)
            or ADAPTER_AUTO
        )
        self._connect_timeout = max(
            10.0,
            min(
                float(
                    entry.options.get(CONF_CONNECT_TIMEOUT)
                    or entry.data.get(CONF_CONNECT_TIMEOUT)
                    or CONNECT_TIMEOUT
                ),
                30.0,
            ),
        )
        self._source: str | None = None
        self._round_robin = 0
        self.last_seen = 0.0
        self.data = {}
        self.last_error: str | None = None
        self._aliases: list[str] = []
        self._connect_lock = asyncio.Lock()
        self._recovery_lock = asyncio.Lock()
        self._connect_task: asyncio.Task | None = None
        self._keepalive: asyncio.Task | None = None
        self._reconnect: asyncio.Task | None = None
        self._shutdown = False
        self._connecting = False

    # ------------------------------------------------------------------ presence
    _looks_like = staticmethod(looks_like)
    _identity = staticmethod(identity_of)

    @staticmethod
    def _age(info) -> float:
        """广播距今多少秒。

        HA 的 BluetoothServiceInfoBleak.time 是 time.monotonic()（真机日志里是
        113191.75 这种开机秒数），不是 epoch。早先按 time.time() 相减，算出来的
        "年龄"是十几亿秒，于是所有广播都被当场过滤掉了。
        """
        stamp = getattr(info, "time", 0) or 0
        now = time.time() if stamp > 1_000_000_000 else time.monotonic()
        return max(0.0, now - stamp)

    def _devices(self) -> list[dict]:
        """按广播族归并后的设备列表，每个身份只留最新的一条地址。

        同一台机器会同时开几个广播组：一条带名字 `LE_家庭影`，另一条只有 Sony
        厂商数据、连名字都没有（HA 拿地址当名字）。以前把它们当两台设备，于是
        "当前地址不在候选里 → 暂不切换"永远成立，一直卡在失效地址上。
        现在同族里没名字的那条归到带名字的那条名下当 aliases。
        """
        families: dict[str, dict[str, list[dict]]] = {}
        # Auto mode can discover through any scanner. A pinned mode is filtered
        # by _matches_selected_source so addresses cannot leak across adapters.
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=False):
            if not self._matches_selected_source(info):
                continue
            if not (info.address.upper() == self.address or self._looks_like(info)):
                continue
            age = self._age(info)
            item = {
                "address": info.address.upper(),
                "name": name_of(info),
                "age": round(age, 1),
                "rssi": getattr(info, "rssi", None),
                "tandem": is_tandem(info),
            }
            bucket = families.setdefault(family_of(info), {"named": [], "anon": []})
            bucket["named" if item["name"] else "anon"].append(item)

        merged: list[dict] = []
        # 广播里经常压根没有 Local Name（原始广播里连 0x09 段都没有），同一个广播组
        # 由不同代理上报时一条有名字、一条没有，UUID 集合也可能被裁过，于是落到
        # 两个"族"里。命名族只有一个时，把纯匿名族并进来当它的 aliases。
        named_fams = [fam for fam, bucket in families.items() if bucket["named"]]
        if len(named_fams) == 1:
            keeper = families[named_fams[0]]
            for fam, bucket in list(families.items()):
                if fam == named_fams[0] or bucket["named"]:
                    continue
                keeper["anon"].extend(bucket["anon"])
                del families[fam]

        for bucket in families.values():
            # 同族里同名地址可能有多条（旧地址 + 新地址），每个名字只留最新的一条
            by_name: dict[str, list[dict]] = {}
            for item in bucket["named"]:
                by_name.setdefault(item["name"].upper(), []).append(item)
            heads: list[dict] = []
            for items in by_name.values():
                items.sort(key=lambda it: it["age"])
                head = dict(items[0])
                head["aliases"] = [it["address"] for it in items[1:]]
                heads.append(head)
            if not heads:
                # 整族都没名字：只能当成一台
                anon = sorted(bucket["anon"], key=lambda it: it["age"])
                head = dict(anon[0])
                head["aliases"] = [it["address"] for it in anon[1:]]
                heads.append(head)
            else:
                # 没名字的广播组挂到最新那个名字下面（同一台机器的另一个广播组）
                heads.sort(key=lambda it: it["age"])
                for item in sorted(bucket["anon"], key=lambda it: it["age"]):
                    for head in heads:
                        if head["address"] != item["address"]:
                            head.setdefault("aliases", []).append(item["address"])
            merged.extend(heads)
        merged.sort(key=lambda item: item["age"])
        return merged

    def _scan_matches(self) -> list[dict]:
        return self._devices()

    def _matches_selected_source(self, info) -> bool:
        """自动模式看所有来源；指定模式只接收所选适配器自己的广播。"""
        if self._adapter == ADAPTER_AUTO:
            return True
        source = getattr(info, "source", None)
        return bool(source and source.upper() == self._adapter.upper())

    def _entry_names(self) -> set[str]:
        names = {self._entry.title.upper()}
        ident = (self._entry.data.get("ident") or "").upper()
        if ident:
            names.add(ident.split("|")[-1])
        return {n for n in names if n}

    @property
    def seen(self) -> list[dict]:
        return self._scan_matches()

    @property
    def presence(self) -> bool:
        """设备是不是还醒着（最近几分钟内还在广播）。关机休眠后会变 False，此时不再尝试连接。"""
        return bool(self._scan_matches())

    @property
    def connected(self) -> bool:
        return bool(self.client and self.client.connected)

    @property
    def source(self) -> str | None:
        """最近一次连接实际使用的适配器来源。"""
        return self._source

    @property
    def capabilities(self) -> dict[str, dict]:
        """设备下发的能力表（各能力码的 min/max），连上之前是空的。"""
        return getattr(self.client, "capabilities", None) or {}

    @property
    def adapter(self) -> str:
        """连接方式：auto 或指定的适配器 source（MAC）。"""
        return self._adapter

    @property
    def connect_timeout(self) -> float:
        """每个候选地址的 GATT 连接超时（秒）。"""
        return self._connect_timeout

    @property
    def aliases(self) -> list[str]:
        return list(self._aliases or [])

    # ------------------------------------------------------------------ lookup
    def _candidates(self) -> list[tuple[str, float, str | None]]:
        """取 HA 保留的全部匹配广播地址，不按记录年龄过滤或冷却失败地址。"""
        raw: list[tuple[str, float, str | None]] = []
        seen: set[str] = set()
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=False):
            if not self._matches_selected_source(info):
                continue
            address = (info.address or "").upper()
            if not address or address in seen:
                continue
            if not (address == self.address or address in (self._aliases or []) or self._looks_like(info)):
                continue
            age = self._age(info)
            seen.add(address)
            name = name_of(info)
            # 带名字（SCAN_RSP 里有 Complete Local Name）说明这条广播可扫，
            # 匿名那条往往是代理缓存重放的旧地址，排后面。
            named = bool(name) or is_tandem(info)
            raw.append((address, 0.0 if named else 1.0, getattr(info, "source", None)))
        if not raw:
            return []
        raw.sort(key=lambda item: (item[1], self._age_of(item[0])))
        return raw

    def _age_of(self, address: str) -> float:
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=False):
            if self._matches_selected_source(info) and (info.address or "").upper() == address:
                return self._age(info)
        return 1e9

    def _adopt(self, address: str, why: str = "") -> None:
        if address == self.address:
            return
        _LOGGER.info("回音壁地址改用 %s（%s，原 %s）", address, why or "跟随广播", self.address)
        self.address = address
        if self.client is not None:
            self.client.address = address
        self._persist()

    def _connectable_from(self, pin: str | None, address: str) -> BLEDevice | None:
        """从某一台适配器（pin）拿这个地址的可连接句柄；pin 为空表示由 HA 挑。"""
        if pin:
            try:
                items = bluetooth.async_scanner_devices_by_address(
                    self.hass, address, connectable=True
                )
            except (KeyError, AttributeError):  # pragma: no cover - defensive
                items = []
            for item in items:
                source = getattr(item.scanner, "source", None)
                if source and source.upper() == pin.upper():
                    return item.ble_device
            return None
        return bluetooth.async_ble_device_from_address(self.hass, address, connectable=True)

    def _resolve_address(self, address: str) -> BLEDevice | None:
        """只解析当前候选地址；固定模式也只从所选 source 取句柄。"""
        pin = None if self._adapter == ADAPTER_AUTO else self._adapter
        device = self._connectable_from(pin, address)
        if device is not None:
            self._source = pin or _device_source(device)
        return device

    def _persist(self) -> None:
        data = {**self._entry.data, CONF_ADDRESS: self.address}
        if all(self._entry.data.get(k) == v for k, v in data.items()):
            return  # 没变就别反复写 .storage
        self.hass.config_entries.async_update_entry(self._entry, data=data)

    # ------------------------------------------------------------------ lifecycle
    async def async_setup(self) -> None:
        if not self.presence:
            _LOGGER.debug("回音壁没有广播，按关机处理，先不连接")
            return
        # 逐个尝试 HA 保留的广播地址，放到后台避免阻塞实体创建。
        self._start_connect_bg()

    def _start_connect_bg(self) -> None:
        """启动唯一的后台连接任务，并保留句柄供卸载/重载时取消。"""
        if self._shutdown or (self._connect_task and not self._connect_task.done()):
            return
        self._connecting = True
        self._connect_task = self.hass.async_create_task(self._connect_bg())

    def _on_link_down(self) -> None:
        """意外断链时立即按 HA 广播列表重连，不等下一轮轮询。"""
        if self._shutdown or not self.presence:
            return
        if self._reconnect is not None and not self._reconnect.done():
            return
        self._reconnect = self.hass.async_create_task(self._reconnect_soon())

    async def _reconnect_soon(self) -> None:
        await asyncio.sleep(0)
        if self._shutdown or self.connected or not self.presence:
            return
        _LOGGER.debug("链路断开，立即重连")
        self._start_connect_bg()

    def _start_keepalive(self) -> None:
        if not self._shutdown and self.connected and (
            self._keepalive is None or self._keepalive.done()
        ):
            self._keepalive = self.hass.async_create_background_task(
                self._keepalive_loop(), f"{DOMAIN}-keepalive"
            )

    async def _keepalive_loop(self) -> None:
        """设备空闲 30 秒左右会自己断链，每 15 秒发一个读请求把连接焐住。"""
        while True:
            await asyncio.sleep(15)
            if not self.connected:
                continue
            try:
                await self.client.keepalive()
            except (BleakError, OSError, TimeoutError) as err:
                await self._recover_stale_connection(err)
            except BraviaTheatreError as err:
                _LOGGER.debug("保活失败: %s", err)

    async def _recover_stale_connection(self, err: BaseException) -> None:
        """释放 BlueZ 已失效的 GATT 对象，并通过正常连接流程恢复。"""
        async with self._recovery_lock:
            self.last_error = f"BLE GATT 操作失败: {err}"
            _LOGGER.warning("BLE GATT 操作失败，关闭当前连接并安排重连: %s", err)
            if self.client is not None:
                await self.client.disconnect()
            self._on_link_down()

    async def _connect(self) -> None:
        # 代理一次只肯为同一个地址维护一条连接：并发发起会被回
        # "Connection request ignored, state: CONNECTING"，然后双双超时。
        async with self._connect_lock:
            candidates = self._candidates()
            if not candidates:
                self.last_error = "HA 蓝牙发现列表里没有匹配的回音壁广播记录"
                raise BraviaTheatreError(self.last_error)

            errors: list[str] = []
            connected = False
            for index, (address, _rank, scan_source) in enumerate(candidates, start=1):
                if self._shutdown:
                    return
                self._adopt(address, f"尝试 HA 广播列表第 {index}/{len(candidates)} 个地址")
                self._source = None
                _LOGGER.info(
                    "尝试候选 %s/%s：地址 %s，广播来源 %s，连接模式 %s",
                    index,
                    len(candidates),
                    address,
                    scan_source or "未知",
                    self._adapter,
                )
                self.client = BraviaTheatreClient(
                    lambda address=address: self._resolve_address(address),
                    self._handle_state,
                    address,
                    self._on_link_down,
                    self._connect_timeout,
                )
                self.client.resolve_now = lambda address=address: self._resolve_address(address)
                try:
                    await self.client.connect()
                    connected = True
                    self.last_error = None
                    break
                except Exception as err:
                    # Resolver and proxy backends can raise errors beyond BleakError;
                    # a bad cached address must not prevent trying later candidates.
                    self.last_error = str(err)
                    errors.append(f"{address}: {err}")
                    try:
                        await self.client.disconnect()
                    except Exception:
                        _LOGGER.debug("清理候选 %s 的连接失败", address, exc_info=True)
                    _LOGGER.info(
                        "候选 %s（广播来源 %s，连接来源 %s）连接/配对/握手失败，立即尝试下一个地址：%s",
                        address,
                        scan_source or "未知",
                        self._source or self._adapter,
                        err,
                        exc_info=True,
                    )

            if not connected:
                self.last_error = "；".join(errors) or "没有可连接的匹配广播地址"
                raise BraviaTheatreError(self.last_error)

        if self._source:
            _LOGGER.info("本次连接由适配器 %s 建立", self._source)
        self.data = dict(self.client.states)
        self._start_keepalive()

        missing = [code for code in POLL_CODES if code not in self.client.states]
        if missing:
            try:
                await self.client.request_states(missing)
            except (BleakError, OSError, TimeoutError) as err:
                await self._recover_stale_connection(err)
            except BraviaTheatreError as err:
                _LOGGER.debug("初始状态查询失败: %s", err)

    async def async_power_on(self) -> None:
        """用户按"开机"：无视退避，立刻连一次并把设备唤醒。"""
        if not self.connected:
            if not self.presence:
                raise HomeAssistantError(
                    "回音壁没有在广播（已深度待机或断电），先用遥控器/机身按键开机一次，"
                    "它恢复广播后就能被蓝牙唤醒"
                )
            try:
                await self._connect()
            except BraviaTheatreError as err:
                raise HomeAssistantError(f"连接失败：{err}") from err
        assert self.client is not None
        try:
            await self.client.set_bool(CAP_POWER, True)
        except (BleakError, OSError, TimeoutError) as err:
            await self._recover_stale_connection(err)
            raise HomeAssistantError(f"唤醒失败：{err}") from err
        except BraviaTheatreError as err:
            raise HomeAssistantError(f"唤醒失败：{err}") from err

    async def async_reconnect(self) -> None:
        if self.connected:
            await self.client.disconnect()
        await self._connect()

    async def async_repair(self) -> None:
        """强制重新配对（换了代理、bond 丢了时用）。"""
        if not self.connected:
            await self._connect()
        assert self.client is not None
        await self.client.pair_now()

    # ------------------------------------------------------------------ updates
    async def async_command(self, method: str, code: str, value) -> None:
        """统一出口：没连上就先连一次，再发命令。"""
        if not self.connected:
            try:
                await self._connect()
            except BraviaTheatreError as err:
                raise HomeAssistantError(f"设备未连接：{err}") from err
        if self.client is None:
            raise HomeAssistantError("设备未连接")
        try:
            await getattr(self.client, method)(code, value)
        except (BleakError, OSError, TimeoutError) as err:
            await self._recover_stale_connection(err)
            raise HomeAssistantError(f"发送失败：{err}") from err
        except BraviaTheatreError as err:
            raise HomeAssistantError(f"发送失败：{err}") from err

    def _handle_state(self, states: dict) -> None:
        self.data = dict(states)
        self.async_update_listeners()

    async def async_shutdown(self) -> None:
        self._shutdown = True
        tasks = (self._connect_task, self._keepalive, self._reconnect)
        for task in tasks:
            if task and not task.done():
                task.cancel()
        pending = [task for task in tasks if task and not task.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if self.client:
            await self.client.disconnect()

    async def _async_update_data(self) -> dict:
        if self.connected:
            missing = [code for code in POLL_CODES if code not in self.client.states]
            if missing:
                try:
                    await self.client.request_states(missing)
                except (BleakError, OSError, TimeoutError) as err:
                    await self._recover_stale_connection(err)
                except BraviaTheatreError as err:
                    _LOGGER.debug("状态查询失败: %s", err)
            return dict(self.client.states)

        if not self.presence:
            return dict(self.client.states) if self.client else {}
        # 连接要花几秒到几十秒，不能塞在更新回调里等（会把整轮 poll 阻塞住，
        # 日志里那些 "Finished fetching in 41 seconds" 就是这么来的）。丢后台跑，
        # 这一轮先把旧数据交回去。
        if not self._connecting:
            self._start_connect_bg()
        return dict(self.client.states) if self.client else {}

    async def _connect_bg(self) -> None:
        try:
            if self._shutdown:
                return
            await self._connect()
        except BraviaTheatreError:
            pass
        finally:
            self._connecting = False
            if self._connect_task is asyncio.current_task():
                self._connect_task = None
        if not self._shutdown:
            self.async_update_listeners()






