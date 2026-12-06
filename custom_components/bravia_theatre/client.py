"""BLE transport and session handling for Sony BRAVIA Theatre (Tandem channel)."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from .const import (
    CAP_SESSION_ENABLE,
    CH_LINK_READY,
    CH_MAX_WRITE,
    CH_NOTIFY,
    CH_WRITE,
    CONNECT_TIMEOUT,
    CAP_VOLUME,
    MSG_CAPABILITIES,
    MSG_DEVICE_INFO,
    MSG_DEVICE_NAME,
    MSG_DEVICE_VERSION,
    MSG_EXEC,
    MSG_GET_STATES,
    MSG_HELLO,
    MSG_START_NOTIFY,
    MSG_STATE,
)
from .attributes import parse_attributes
from .protocol import (
    FrameParser,
    TYPE_ACK,
    _field_bytes,
    build_frame,
    exec_bool,
    exec_enum,
    exec_int,
    parse_states,
)

_LOGGER = logging.getLogger(__name__)

CHUNK = 20  # safe for any negotiated MTU; the app itself uses 20
ACK_TIMEOUT = 3.0

# The speaker only answers on an encrypted (bonded) link, so a plain connect is
# not enough - but the transport still has to survive RPA rotation and the
# "one connection at a time" limit, which is what the retry helper is for.
try:  # pragma: no cover - dependency is declared in manifest.json
    from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

    _SUPPORTS_BLE_DEVICE_CALLBACK = (
        "ble_device_callback"
        in inspect.signature(establish_connection).parameters
    )
except ImportError:  # very old HA without the helper
    BleakClientWithServiceCache = None  # type: ignore[assignment]
    establish_connection = None  # type: ignore[assignment]
    _SUPPORTS_BLE_DEVICE_CALLBACK = False
except (TypeError, ValueError):  # pragma: no cover - builtin/C function
    _SUPPORTS_BLE_DEVICE_CALLBACK = False


if BleakClientWithServiceCache is not None:

    class _TimedBleakClientWithServiceCache(BleakClientWithServiceCache):
        """Clamp bleak-retry-connector's hard-coded 20s connect timeout."""

        def __init__(self, *args, connect_timeout: float = CONNECT_TIMEOUT, **kwargs):
            self._connect_timeout = max(10.0, min(float(connect_timeout), 30.0))
            super().__init__(*args, **kwargs)

        async def connect(self, *args, **kwargs) -> None:
            requested = kwargs.get("timeout", self._connect_timeout)
            kwargs["timeout"] = min(float(requested), self._connect_timeout)
            await super().connect(*args, **kwargs)

else:  # pragma: no cover - dependency is declared in manifest.json
    _TimedBleakClientWithServiceCache = None


class BraviaTheatreError(Exception):
    """Raised when the Tandem session cannot be established."""


def _needs_pairing(err: BaseException) -> bool:
    """这条错误是不是"链路没绑定/没加密"，也就是补一次配对就能好。"""
    text = str(err).lower()
    return any(
        word in text
        for word in (
            "insufficient encryption",
            "insufficient authentication",
            "not paired",
            "not bonded",
            "authentication",
            "encrypt",
            "error=15",  # ATT Insufficient Encryption
            "error=5",  # ATT Insufficient Authentication
        )
    )


class BraviaTheatreClient:
    """Maintains the Tandem session and exposes state + commands."""

    def __init__(
        self,
        resolve: Callable[[], Awaitable[BLEDevice | None]],
        on_state: Callable[[dict], None],
        address: str = "",
        on_link_down: Callable[[], None] | None = None,
        connect_timeout: float = CONNECT_TIMEOUT,
    ) -> None:
        self._resolve = resolve
        # 同步版解析，给 establish_connection 的重试用：每轮都能拿到最新地址/适配器
        self.resolve_now: Callable[[], BLEDevice | None] | None = None
        self._on_state = on_state
        self._on_link_down = on_link_down
        self._closing = False
        self._address = address
        self._connect_timeout = max(10.0, min(float(connect_timeout), 30.0))
        self._client = None
        self._parser = FrameParser()
        self._seq = 0
        self._ack_seq = 1
        self._request_ack = asyncio.Event()
        self._waiting_for_ack = False
        self._lock = asyncio.Lock()
        self._request_lock = asyncio.Lock()
        self._info: dict[str, str] = {}
        self.states: dict[str, object] = {}
        self.capabilities: dict[str, dict] = {}
        self._encrypted = False
        self._logged = 0

    # ------------------------------------------------------------- lifecycle
    async def connect(self) -> None:
        device = await self._resolve()
        if device is None:
            raise BraviaTheatreError(
                f"{self._address or 'speaker'} is not visible to any Bluetooth adapter"
            )

        if establish_connection is None:
            raise BraviaTheatreError("bleak-retry-connector is missing")

        self._parser = FrameParser()  # drop anything left over from the previous session
        self._seq = 0
        self._ack_seq = 1
        self._request_ack.clear()
        self._waiting_for_ack = False
        self._encrypted = False
        self._logged = 0

        try:
            client = await establish_connection(
                _TimedBleakClientWithServiceCache,
                device,
                self._address or device.address,
                disconnected_callback=self._on_disconnect,
                max_attempts=1,
                use_services_cache=True,
                pair=True,
                connect_timeout=self._connect_timeout,
                **self._retry_kwargs(),
            )
        except (BleakError, asyncio.TimeoutError, OSError) as err:
            raise BraviaTheatreError(f"connect failed: {err}") from err

        self._client = client
        await self._ensure_encrypted(device)
        await client.start_notify(CH_NOTIFY, self._on_notify)
        try:
            await self._handshake()
        except (BleakError, OSError) as err:
            # 链路刚建立时没加密，第一条写就可能被拒（Insufficient Encryption）。
            # 这种情况补一次配对再重放握手，而不是把整个连接判死。
            if not _needs_pairing(err):
                raise BraviaTheatreError(f"handshake failed: {err}") from err
            _LOGGER.debug("握手报加密错误，补一次配对：%s", err)
            await self._ensure_encrypted(device)
            await self._handshake()
        _LOGGER.debug("Tandem session established with %s", device.address)

    def _retry_kwargs(self) -> dict:
        """bleak-retry-connector 支持 `ble_device_callback` 时，让它每次重试都重新解析。

        RPA 十几分钟一换、多代理各自缓存不同地址，固定一个 BLEDevice 重试等于对着
        旧地址死磕；有回调就能每轮拿到当前最新的那条。
        """
        if _SUPPORTS_BLE_DEVICE_CALLBACK and self.resolve_now is not None:
            return {"ble_device_callback": self.resolve_now}
        return {}

    async def _ensure_encrypted(self, device: BLEDevice) -> None:
        """The speaker answers only on an encrypted link.

        ESPHome >= 2026.11 proxies expose FEATURE_PAIRING, so the SMP exchange can be
        driven from here: `BleakClient.pair()` turns into a BluetoothDeviceRequest(PAIR)
        and the ESP32 does the bonding itself, keeping the keys in its own NVS.
        """
        if await self._verify_encrypted():
            self._encrypted = True
            return

        pair = getattr(self._client, "pair", None)
        if pair is None:
            raise BraviaTheatreError(
                "link is not encrypted and this Home Assistant build cannot pair through a proxy"
            )

        _LOGGER.debug("link not encrypted, asking the proxy to pair with %s", device.address)
        try:
            await pair()
        except NotImplementedError as err:  # firmware has no PAIRING flag
            raise BraviaTheatreError(
                "蓝牙代理固件没有 PAIRING 能力（ESPHome 需 >= 2026.11），请重新编译并 OTA 固件"
            ) from err
        except (BleakError, OSError, asyncio.TimeoutError) as err:
            raise BraviaTheatreError(f"pairing failed: {err}") from err

        for _ in range(6):
            await asyncio.sleep(0.4)
            if await self._verify_encrypted():
                self._encrypted = True
                _LOGGER.info("paired with %s, link is now encrypted", device.address)
                return
        raise BraviaTheatreError(
            "配对返回成功，但链路仍未加密（回音壁可能已经绑定了别的设备，先删掉旧的手机绑定再试）"
        )

    async def _verify_encrypted(self) -> bool:
        """c91 只有加密链路才读得通，读通即证明链路已加密。"""
        return await self.read_max_write() is not None

    def _on_disconnect(self, _client) -> None:
        self._encrypted = False
        self._request_ack.set()
        _LOGGER.debug("speaker disconnected")
        if not self._closing and self._on_link_down is not None:
            # 主动断开（换连接、退出）不算，只有意外断链才触发快速重连
            self._on_link_down()

    async def disconnect(self) -> None:
        self._closing = True
        try:
            if self._client:
                try:
                    await self._client.disconnect()
                except (BleakError, OSError):
                    pass
                self._client = None
        finally:
            self._closing = False

    @property
    def connected(self) -> bool:
        return bool(self._client and self._client.is_connected)

    @property
    def info(self) -> dict[str, str]:
        """Device name / model / firmware collected during the handshake."""
        return self._info

    @property
    def address(self) -> str:
        return self._address

    @address.setter
    def address(self, value: str) -> None:
        self._address = value

    @property
    def encrypted(self) -> bool:
        return self._encrypted

    async def ensure_connected(self) -> None:
        if not self.connected:
            await self.connect()

    # ------------------------------------------------------------- handshake
    async def _handshake(self) -> None:
        """Replays the app's own start-up sequence (no registration step exists)."""
        try:
            await self._client.read_gatt_char(CH_LINK_READY)  # warms up the link
        except (BleakError, EOFError, OSError):
            pass

        await self._send(MSG_HELLO)
        await asyncio.sleep(0.2)
        await self._send(MSG_DEVICE_NAME)
        await self._send(MSG_DEVICE_INFO)
        await self._send(MSG_DEVICE_VERSION)
        await self._send(MSG_CAPABILITIES)
        await self._send(MSG_START_NOTIFY)
        await asyncio.sleep(0.3)
        # the app always re-sends this enable flag right after the session starts
        await self._send(MSG_EXEC, exec_bool(CAP_SESSION_ENABLE, True))
        await asyncio.sleep(0.4)
        # 空 body 的 0x0100：碰运气要一份全量快照（设备不回也无害）
        await self._send(MSG_GET_STATES)
        await asyncio.sleep(0.3)
        # Ad 是设备侧的整份设置 JSON（App 也是靠它把滑块的初值填出来的），
        # Vd / Sk 这类"只写不推"的项只能从这里拿到真值。
        await self._send(MSG_GET_STATES, _field_bytes(1, b"Ad"))
        await asyncio.sleep(0.3)

    async def read_max_write(self) -> int | None:
        """c91 holds the largest writable payload; it needs a bonded (encrypted) link."""
        try:
            raw = await self._client.read_gatt_char(CH_MAX_WRITE)
        except (BleakError, EOFError, OSError) as err:
            _LOGGER.debug("c91 read failed (link not bonded?): %s", err)
            return None
        return int.from_bytes(raw[:2], "little") if len(raw) >= 2 else None

    # ------------------------------------------------------------- transport
    async def _send(self, msgid: int, body: bytes = b"") -> None:
        async with self._request_lock:
            seq = self._seq
            async with self._lock:
                client = self._client
                if client is None or not client.is_connected:
                    raise BraviaTheatreError("cannot send Tandem request: GATT is disconnected")
                frame = build_frame(msgid, body, seq)
                _LOGGER.debug("tx msgid=0x%04x type=0x07 seq=%d", msgid, seq)
                self._request_ack.clear()
                self._waiting_for_ack = True
                for offset in range(0, len(frame), CHUNK):
                    await client.write_gatt_char(
                        CH_WRITE, frame[offset : offset + CHUNK], response=False
                    )
                    await asyncio.sleep(0.02)

            try:
                await asyncio.wait_for(self._request_ack.wait(), ACK_TIMEOUT)
            except asyncio.TimeoutError as err:
                _LOGGER.warning("Tandem ACK timeout: msgid=0x%04x seq=%d", msgid, seq)
                raise BraviaTheatreError(
                    f"Tandem ACK timeout for msgid=0x{msgid:04x}, seq={seq}"
                ) from err
            finally:
                self._waiting_for_ack = False

            if not self.connected:
                raise BraviaTheatreError("GATT disconnected while waiting for Tandem ACK")

    def _queue_ack(self) -> asyncio.Task | None:
        client = self._client
        if client is None or not client.is_connected:
            return None
        seq = self._ack_seq
        self._ack_seq ^= 1
        return asyncio.create_task(self._send_ack(client, seq))

    async def _send_ack(self, client, seq: int) -> None:
        frame = build_frame(0, seq=seq, mtype=TYPE_ACK)
        try:
            async with self._lock:
                if self._client is not client or not client.is_connected:
                    return
                await client.write_gatt_char(CH_WRITE, frame, response=False)
        except (BleakError, OSError, asyncio.TimeoutError) as err:
            _LOGGER.debug("failed to send Tandem ACK seq=%d: %s", seq, err)

    def _on_notify(self, _sender, data: bytearray) -> None:
        for mtype, seq, msgid, body in self._parser.feed(bytes(data)):
            if self._logged < 60:
                self._logged += 1
                _LOGGER.debug(
                    "rx msgid=0x%04x type=0x%02x seq=%d body=%s",
                    msgid,
                    mtype,
                    seq,
                    body.hex(),
                )
            # The app sends an empty type-0x01 frame for received Tandem frames.
            ack_task = self._queue_ack()
            if mtype == TYPE_ACK:
                # ACK seq carries the next request sequence (the protocol uses
                # an alternating 0/1 bit, not an incrementing byte counter).
                self._seq = seq & 1
                _LOGGER.debug("rx Tandem ACK; next request seq=%d", self._seq)
                if self._waiting_for_ack:
                    if ack_task is None:
                        self._request_ack.set()
                    else:
                        ack_task.add_done_callback(lambda _task: self._request_ack.set())
                continue
            if msgid in (MSG_STATE, MSG_GET_STATES + 1):
                parsed = parse_states(body)
                if not parsed and body:
                    self._log_ad(body)
                self.states.update(parsed)
                ad = parsed.get("Ad")
                if isinstance(ad, dict):
                    self._log_settings(ad)
                self._on_state(self.states)
            elif msgid == MSG_DEVICE_NAME + 1:
                self._capture_info(body, ("name", "region"))
            elif msgid == MSG_DEVICE_INFO + 1:
                self._capture_info(body, ("model", "serial"))
            elif msgid == MSG_DEVICE_VERSION + 1:
                self._capture_info(body, ("firmware", "model_id"))
            elif msgid == MSG_CAPABILITIES + 1:
                caps = parse_attributes(body)
                if caps:
                    self.capabilities = caps
                    interesting = {
                        code: caps[code]
                        for code in ("Vd", "Sk", "Si", "Va", "Vf")
                        if code in caps
                    }
                    _LOGGER.info("能力码范围（设备下发）: %s", interesting)

    def _log_ad(self, body: bytes) -> None:
        """兜底：万一 0x0101 的载荷不是键值对而是整段 JSON，原样打出来一次。"""
        from .protocol import parse_text_fields

        texts = [t for t in parse_text_fields(body) if t]
        if not texts:
            return
        blob = max(texts, key=len)
        if "{" not in blob:
            return
        _LOGGER.info("Ad 原始文本（%s 字节）：%s", len(blob), blob[:3500])

    def _log_settings(self, settings: dict) -> None:
        """打印设备侧整份设置 JSON（只打一次），用来确认低音/后置电平的真值和键名。"""
        if getattr(self, "_settings_logged", False):
            keys = {k: v for k, v in settings.items() if k in ("Vd", "Sk", "Si", "Va", "Vf")}
            if keys:
                self.states.update(keys)
                self._on_state(self.states)
            return
        self._settings_logged = True
        _LOGGER.info("Ad 设置 JSON（%s 项）：%s", len(settings), str(settings)[:3500])
        for code in ("Vd", "Sk", "Si", "Va", "Vf", "Skb"):
            if code in settings:
                _LOGGER.info("Ad 里的 %s = %s", code, settings[code])

    def _capture_info(self, body: bytes, keys: tuple[str, ...]) -> None:
        from .protocol import parse_text_fields

        for key, value in zip(keys, parse_text_fields(body)):
            self._info.setdefault(key, value)
        _LOGGER.debug("device info: %s", self._info)

    # ------------------------------------------------------------- commands
    async def set_bool(self, code: str, value: bool) -> None:
        await self.ensure_connected()
        await self._send(MSG_EXEC, exec_bool(code, value))
        self.states[code] = value
        self._on_state(self.states)

    async def set_int(self, code: str, value: int) -> None:
        await self.ensure_connected()
        await self._send(MSG_EXEC, exec_int(code, value))
        self.states[code] = value
        self._on_state(self.states)

    async def set_enum(self, code: str, value: int) -> None:
        await self.ensure_connected()
        await self._send(MSG_EXEC, exec_enum(code, value))
        self.states[code] = value
        self._on_state(self.states)

    async def request_states(self, codes: list[str]) -> None:
        """Ask for one capability code per frame (the app never batches them)."""
        await self.ensure_connected()
        for code in codes:
            await self._send(MSG_GET_STATES, _field_bytes(1, code.encode()))
            await asyncio.sleep(0.05)

    async def keepalive(self) -> None:
        """空闲 30 秒左右设备就会主动断开连接，定期发一个读请求把链路焐热。"""
        if not self.connected:
            return
        self._ka = not getattr(self, "_ka", False)
        code = "Aa" if self._ka else CAP_VOLUME
        await self._send(MSG_GET_STATES, _field_bytes(1, code.encode()))

    async def pair_now(self) -> None:
        """Force a (re)pair with the current proxy, even if the link looks fine."""
        await self.ensure_connected()
        pair = getattr(self._client, "pair", None)
        if pair is None:
            raise BraviaTheatreError("当前 HA 版本不支持通过代理配对")
        try:
            await pair()
        except NotImplementedError as err:
            raise BraviaTheatreError("代理固件缺少 PAIRING 能力（需 ESPHome >= 2026.11）") from err
        except (BleakError, OSError, asyncio.TimeoutError) as err:
            raise BraviaTheatreError(f"pairing failed: {err}") from err
        self._encrypted = await self._verify_encrypted()
        if not self._encrypted:
            raise BraviaTheatreError("配对返回成功但链路仍未加密")

