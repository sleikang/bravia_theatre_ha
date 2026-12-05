"""Coordinator that owns the BLE session.

设计要点（都是真机踩出来的）：

* 回音壁关机/休眠会断链，关机后不值得一直重连 —— 用 BLE 广播是否还在判断"设备醒着"。
* 回音壁用私有随机地址，十几分钟换一次 —— 靠名字/服务 UUID 找回，并把新地址写回条目。
* HA 可能有多个蓝牙代理。自动模式先复用上次成功的来源，失败后交给 HA 选路；指定模式固定使用所选来源。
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
    BACKOFF,
    CAP_POWER,
    CONF_ADAPTER,
    CONF_SOURCE,
    CONNECT_WINDOW,
    DEAD_TTL,
    DOMAIN,
    POLL_CODES,
    PRESENCE_FRESH,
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
        self._preferred: str | None = entry.data.get(CONF_SOURCE)
        # auto = 让 HA 自己挑适配器；否则固定用用户指定的那台（source = 适配器 MAC）
        self._adapter: str = (
            entry.options.get(CONF_ADAPTER)
            or entry.data.get(CONF_ADAPTER)
            or ADAPTER_AUTO
        )
        self._source: str | None = None
        self._round_robin = 0
        self._backoff_step = 0
        self._next_try = 0.0
        self.last_seen = 0.0
        self.data = {}
        self.last_error: str | None = None
        self._aliases: list[str] = []
        self._connect_lock = asyncio.Lock()
        self._connect_task: asyncio.Task | None = None
        self._keepalive: asyncio.Task | None = None
        self._reconnect: asyncio.Task | None = None
        self._shutdown = False
        self._connecting = False
        self._prefer_source = True
        # 链路层不应答的地址（代理缓存重放的幽灵 RPA）：address -> 解禁时间
        self._dead: dict[str, float] = {}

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
        # App scans all advertisements, including those heard by listen-only
        # proxies. Discover identity/address from all scanners; GATT resolution
        # below still requires a connectable handle.
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=False):
            if not (info.address.upper() == self.address or self._looks_like(info)):
                continue
            age = self._age(info)
            if age > PRESENCE_FRESH:
                continue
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

    def _entry_names(self) -> set[str]:
        names = {self._entry.title.upper()}
        ident = (self._entry.data.get("ident") or "").upper()
        if ident:
            names.add(ident.split("|")[-1])
        return {n for n in names if n}

    def _fresh_info(self):
        """刷新一遍当前地址（跟着广播轮换走），并返回它的 service_info。

        地址从候选队列里取第一条：有名字的优先，其次按新鲜度；已经被判定
        "连不上"的地址排到后面，省得每轮都撞在幽灵广播上（status=133）。
        """
        candidates = self._candidates()
        if not candidates:
            return None
        self.last_seen = time.monotonic()
        best = candidates[0]
        self._adopt(best[0], f"{self._age_of(best[0]):.0f}s 前收到广播")
        self._aliases = [addr for addr, _r, _s in candidates[1:]]
        return bluetooth.async_last_service_info(self.hass, self.address, connectable=False)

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
    def preferred_source(self) -> str | None:
        return self._preferred

    @property
    def capabilities(self) -> dict[str, dict]:
        """设备下发的能力表（各能力码的 min/max），连上之前是空的。"""
        return getattr(self.client, "capabilities", None) or {}

    @property
    def adapter(self) -> str:
        """连接方式：auto 或指定的适配器 source（MAC）。"""
        return self._adapter

    @property
    def aliases(self) -> list[str]:
        return list(self._aliases or [])

    # ------------------------------------------------------------------ lookup
    def _candidates(self) -> list[tuple[str, float, str | None]]:
        """本机所有"还新鲜"的地址，按（有名字优先，再按新鲜度）排序。

        为什么要多个地址一起排队：同一台回音壁会在拓扑里留下好几条 RPA，有些是
        代理缓存里被反复重放出来的"幽灵"（时间戳很新，但链路层根本没人应答，
        连上去就是 status=133）。只认最新那条会永远撞在幽灵上，所以这里给出
        完整候选序列，连不上的那条会被 _dead 拉黑，下一轮自动换下一台地址/代理。
        """
        now = time.monotonic()
        raw: list[tuple[str, float, str | None]] = []
        seen: set[str] = set()
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=False):
            address = (info.address or "").upper()
            if not address or address in seen:
                continue
            if not (address == self.address or address in (self._aliases or []) or self._looks_like(info)):
                continue
            age = self._age(info)
            if age > PRESENCE_FRESH:
                continue
            seen.add(address)
            name = name_of(info)
            # 带名字（SCAN_RSP 里有 Complete Local Name）说明这条广播可扫，
            # 匿名那条往往是代理缓存重放的旧地址，排后面。
            named = bool(name) or is_tandem(info)
            raw.append((address, 0.0 if named else 1.0, getattr(info, "source", None)))
        if not raw:
            return []
        alive = [item for item in raw if self._dead.get(item[0], 0.0) <= now]
        picked = alive or raw  # 全被拉黑时重新放开，别把自己锁死
        picked.sort(key=lambda item: (item[1], self._age_of(item[0])))
        return picked

    def _age_of(self, address: str) -> float:
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=False):
            if (info.address or "").upper() == address:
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

    def _mark_dead(self, address: str) -> None:
        """链路层没有应答的地址，10 分钟内不再优先尝试。"""
        if not address:
            return
        self._dead[address.upper()] = time.monotonic() + DEAD_TTL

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

    def _resolve_sync(self) -> BLEDevice | None:
        """给一个可连接的 BLEDevice。

        候选地址按"有名字优先、再按新鲜度"排队，已确认连不上的先排除。
        - 配置为 auto：按队列顺序交给 HA 解析。
        - 配置为某台适配器：广播可来自任意扫描器，但 GATT 句柄必须属于所选适配器。
        """
        candidates = self._candidates()
        if not candidates:
            return None

        if self._adapter and self._adapter != ADAPTER_AUTO:
            for address, _rank, _source in candidates:
                # 广播列表是全局的；连接句柄必须从所选适配器取。
                # 即使另一台适配器看到了更新的 RPA，也绝不能悄悄换代理连接。
                device = self._connectable_from(self._adapter, address)
                if device is not None:
                    self._source = self._adapter
                    self._adopt(address, f"通过指定适配器 {self._adapter} 连接")
                    return device
            _LOGGER.debug(
                "指定的适配器 %s 没有候选广播地址的可连接句柄；保持指定模式",
                self._adapter,
            )
            return None

        if self._preferred and self._prefer_source:
            for address, _rank, _source in candidates:
                device = self._connectable_from(self._preferred, address)
                if device is not None:
                    self._source = self._preferred
                    self._adopt(address, f"复用上次成功的适配器 {self._preferred}")
                    return device

        for address, _rank, source in candidates:
            device = self._connectable_from(None, address)
            if device is not None:
                self._source = _device_source(device) or source
                self._adopt(address)
                return device
        return None

    def _resolve_now(self) -> BLEDevice | None:
        """同步版解析：给 establish_connection 的重试回调，每轮都能拿到最新地址/适配器。"""
        try:
            # 全局扫描用于跟随设备轮换的 RPA；是否能连接仍由 _resolve_sync 按模式决定。
            self._fresh_info()
        except Exception:  # pragma: no cover - 诊断信息不该拖垮连接
            _LOGGER.debug("刷新广播信息失败", exc_info=True)
        return self._resolve_sync()

    async def _resolve(self) -> BLEDevice | None:
        if not self.presence:
            return None
        device = self._resolve_sync()
        if device is None:
            if self._adapter and self._adapter != ADAPTER_AUTO:
                raise BraviaTheatreError(
                    f"所选蓝牙适配器 {self._adapter} 暂无回音壁的可连接路径；"
                    "扫描到广播的适配器不一定能替它建立连接"
                )
            _LOGGER.debug(
                "暂时没有可连接的路径 %s（广播里能看到，但没适配器/代理提供可连接句柄）",
                self.address,
            )
            return None
        _LOGGER.debug(
            "连接目标 %s（适配器 %s，配置 %s）",
            device.address,
            self._source,
            self._adapter,
        )
        return device

    def _persist(self) -> None:
        data = {**self._entry.data, CONF_ADDRESS: self.address}
        if self._preferred:
            data[CONF_SOURCE] = self._preferred
        if all(self._entry.data.get(k) == v for k, v in data.items()):
            return  # 没变就别反复写 .storage
        self.hass.config_entries.async_update_entry(self._entry, data=data)

    # ------------------------------------------------------------------ lifecycle
    async def async_setup(self) -> None:
        if not self.presence:
            _LOGGER.debug("回音壁没有广播，按关机处理，先不连接")
            return
        # 连接窗口最长 40 秒，别把 HA 启动/实体创建卡在这儿，丢后台跑
        self._start_connect_bg()

    def _start_connect_bg(self) -> None:
        """启动唯一的后台连接任务，并保留句柄供卸载/重载时取消。"""
        if self._shutdown or (self._connect_task and not self._connect_task.done()):
            return
        self._connecting = True
        self._connect_task = self.hass.async_create_task(self._connect_bg())

    def _on_link_down(self) -> None:
        """设备空闲/被 App 抢走导致的意外断链：马上重连，不等 30 秒轮询。"""
        if self._shutdown or not self.presence:
            return
        if self._reconnect is not None and not self._reconnect.done():
            return
        self._reconnect = self.hass.async_create_task(self._reconnect_soon())

    async def _reconnect_soon(self) -> None:
        await asyncio.sleep(2.0)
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
            except (BraviaTheatreError, BleakError, OSError, TimeoutError) as err:
                _LOGGER.debug("保活失败: %s", err)

    async def _connect(self, window: float | None = None) -> None:
        # 代理一次只肯为同一个地址维护一条连接：并发发起会被回
        # "Connection request ignored, state: CONNECTING"，然后双双超时。
        async with self._connect_lock:
            if not self.presence:
                # 没广播就没有"新地址"可跟，连接一定失败，直接把原因说清楚
                self.last_error = "设备没有在广播（关机休眠，或被 BRAVIA Connect App 占用蓝牙）"
                raise BraviaTheatreError(self.last_error)
            # 官方 App 也是"慢但一定能连上"：它在几十秒内反复重试。这里照做，
            # 在 CONNECT_WINDOW 内每轮都重新解析地址与设备（RPA 换了、适配器变了都能跟），
            # 窗口结束才退避，而不是一次失败就等 30 秒。
            deadline = time.monotonic() + (CONNECT_WINDOW if window is None else window)
            attempts = 0
            self._prefer_source = True
            while True:
                if self._shutdown:
                    return
                attempts += 1
                self.client = BraviaTheatreClient(
                    self._resolve, self._handle_state, self.address, self._on_link_down
                )
                self.client.resolve_now = self._resolve_now
                self._source = None
                try:
                    await self.client.connect()
                    break
                except BraviaTheatreError as err:
                    self.last_error = str(err)
                    # 把这次撞的地址拉黑 10 分钟，下一轮换下一个候选（幽灵 RPA 只会在
                    # 这里被消耗掉一次，不会每 30 秒又回来占坑）
                    self._mark_dead(self.client.address or self.address)
                    await self.client.disconnect()
                    if self._adapter == ADAPTER_AUTO and self._prefer_source:
                        self._prefer_source = False
                        if self._preferred:
                            _LOGGER.info(
                                "上次成功的适配器 %s 连接失败，本窗口后续尝试交给 HA 自动选择",
                                self._preferred,
                            )
                    if not self.presence:
                        self.last_error = "设备没有在广播（连接过程中关机/休眠了）"
                        self._schedule_retry()
                        raise BraviaTheatreError(self.last_error) from err
                    if time.monotonic() >= deadline or attempts >= 8:
                        _LOGGER.debug("连接窗口内仍失败：%s", err)
                        self._schedule_retry()
                        raise
                    _LOGGER.debug("连接失败，窗口内 2 秒后重试：%s", err)
                    # 给适配器一点时间把失败的连接彻底收掉，否则下一轮会撞上 CONNECTING
                    await asyncio.sleep(2.0)
            self.last_error = None

        if self._source and self._source != self._preferred:
            _LOGGER.info(
                "本次由 %s 连接（上次 %s），链路按需重新配对过了",
                self._source,
                self._preferred,
            )
            self._preferred = self._source
            self._persist()
        self._backoff_step = 0
        self._next_try = 0.0
        self.data = dict(self.client.states)
        self._start_keepalive()

        missing = [code for code in POLL_CODES if code not in self.client.states]
        if missing:
            try:
                await self.client.request_states(missing)
            except (BraviaTheatreError, OSError, TimeoutError) as err:
                _LOGGER.debug("初始状态查询失败: %s", err)

    def _schedule_retry(self) -> None:
        delay = BACKOFF[min(self._backoff_step, len(BACKOFF) - 1)]
        self._backoff_step += 1
        self._next_try = time.monotonic() + delay
        _LOGGER.debug("连接失败，%s 秒后再试", delay)

    async def async_power_on(self) -> None:
        """用户按"开机"：无视退避，立刻连一次并把设备唤醒。"""
        self._next_try = 0.0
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
        except (BraviaTheatreError, OSError) as err:
            raise HomeAssistantError(f"唤醒失败：{err}") from err

    async def async_reconnect(self) -> None:
        self._backoff_step = 0
        if self.connected:
            await self.client.disconnect()
        await self._connect()

    async def async_repair(self) -> None:
        """强制重新配对（换了代理、bond 丢了时用）。"""
        self._next_try = 0.0
        if not self.connected:
            await self._connect()
        assert self.client is not None
        await self.client.pair_now()

    # ------------------------------------------------------------------ updates
    async def async_command(self, method: str, code: str, value) -> None:
        """统一出口：没连上就先连一次，再发命令。"""
        if not self.connected:
            self._next_try = 0.0
            try:
                # 用户点了实体：别让服务调用等满整个连接窗口
                await self._connect(window=10.0)
            except BraviaTheatreError as err:
                raise HomeAssistantError(f"设备未连接：{err}") from err
        if self.client is None:
            raise HomeAssistantError("设备未连接")
        try:
            await getattr(self.client, method)(code, value)
        except (BraviaTheatreError, OSError) as err:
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
                except (BraviaTheatreError, OSError, TimeoutError) as err:
                    _LOGGER.debug("状态查询失败: %s", err)
            return dict(self.client.states)

        if not self.presence:
            return dict(self.client.states) if self.client else {}
        if time.monotonic() < self._next_try:
            return dict(self.client.states) if self.client else {}

        # 连接要花几秒到几十秒，不能塞在更新回调里等（会把整轮 poll 阻塞住，
        # 日志里那些 "Finished fetching in 41 seconds" 就是这么来的）。丢后台跑，
        # 这一轮先把旧数据交回去。
        if not self._connecting:
            self._start_connect_bg()
        return dict(self.client.states) if self.client else {}

    async def _connect_bg(self) -> None:
        try:
            if self._shutdown or time.monotonic() < self._next_try:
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






