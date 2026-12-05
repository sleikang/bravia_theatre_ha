"""Tandem BLE frame codec + minimal protobuf helpers.

Wire frame (verified against ~350 captured frames):

    3E | type | seq | 00 | 00 | len | payload                        | crc | 3C
    payload = 00 00 | msgid_be16 | protobuf body

    type  0x07 request / 0x27 notification / 0x01 ack
    msgid LSB 1 = response to the request with LSB 0
    crc   = sum(every byte between 3E and crc) & 0xFF
"""

from __future__ import annotations

import json
import logging

_LOGGER = logging.getLogger(__name__)

START = 0x3E
END = 0x3C

TYPE_REQUEST = 0x07
TYPE_NOTIFY = 0x27
TYPE_ACK = 0x01


# ---------------------------------------------------------------- protobuf
def _varint(value: int) -> bytes:
    if value < 0:  # 64-bit two's complement, as the device does it
        value += 1 << 64
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            break
    if result >= 1 << 63:
        result -= 1 << 64
    return result, pos


def _field_bytes(num: int, payload: bytes) -> bytes:
    return _varint((num << 3) | 2) + _varint(len(payload)) + payload


def _field_int(num: int, value: int) -> bytes:
    return _varint(num << 3) + _varint(value)


def decode_multi(buf: bytes) -> dict[int, list]:
    """Decode a protobuf message keeping every occurrence of a repeated field.

    The device packs dozens of state items into a single 0x0104 body, all under
    the same field number 1, so a plain dict would keep only the last one.
    """
    out: dict[int, list] = {}
    pos = 0
    try:
        while pos < len(buf):
            key, pos = _read_varint(buf, pos)
            num, wire = key >> 3, key & 0x07
            if num == 0:
                return out
            if wire == 0:
                val, pos = _read_varint(buf, pos)
            elif wire == 2:
                size, pos = _read_varint(buf, pos)
                val = buf[pos : pos + size]
                if len(val) != size:
                    return out
                pos += size
                if val:
                    try:
                        text = val.decode()
                        val = text if text.isprintable() else val
                    except UnicodeDecodeError:
                        pass
            elif wire == 5:
                val = buf[pos : pos + 4]
                pos += 4
            elif wire == 1:
                val = buf[pos : pos + 8]
                pos += 8
            else:
                return out
            out.setdefault(num, []).append(val)
    except (IndexError, ValueError):
        return out
    return out


def decode(buf: bytes) -> dict[int, object]:
    """Decode a protobuf message into {field: value} (last one wins)."""
    out: dict[int, object] = {}
    pos = 0
    try:
        while pos < len(buf):
            key, pos = _read_varint(buf, pos)
            num, wire = key >> 3, key & 0x07
            if num == 0:
                return out
            if wire == 0:
                val, pos = _read_varint(buf, pos)
                out[num] = val
            elif wire == 2:
                size, pos = _read_varint(buf, pos)
                chunk = buf[pos : pos + size]
                if len(chunk) != size:
                    return out
                pos += size
                if not chunk:
                    # an empty sub-message means "false"/"unset", keep it as bytes
                    out[num] = b""
                    continue
                try:
                    text = chunk.decode()
                    out[num] = text if text.isprintable() else chunk
                except UnicodeDecodeError:
                    out[num] = chunk
            elif wire == 5:
                pos += 4
            elif wire == 1:
                pos += 8
            else:
                return out
    except (IndexError, ValueError):
        return out
    return out


# ---------------------------------------------------------------- frames
def build_frame(msgid: int, body: bytes = b"", seq: int = 0, mtype: int = TYPE_REQUEST) -> bytes:
    payload = b"\x00\x00" + msgid.to_bytes(2, "big") + body
    # 6 byte header: type, seq, 00, 00, 00, length
    header = bytes([mtype, seq, 0x00, 0x00, 0x00, len(payload)])
    crc = (sum(header) + sum(payload)) & 0xFF
    return bytes([START]) + header + payload + bytes([crc, END])


class FrameParser:
    """Incremental frame extractor for the notification stream."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[tuple[int, int, int, bytes]]:
        """Append raw notification data and return every complete frame."""
        self._buf.extend(data)
        out: list[tuple[int, int, int, bytes]] = []
        while True:
            idx = self._buf.find(START)
            if idx < 0:
                self._buf.clear()
                break
            if idx:
                del self._buf[:idx]
            if len(self._buf) < 8:
                break
            length = self._buf[6]
            end = 7 + length
            if len(self._buf) < end + 2:
                break
            header = bytes(self._buf[1:7])
            payload = bytes(self._buf[7:end])
            crc = self._buf[end]
            if (sum(header) + sum(payload)) & 0xFF != crc:
                del self._buf[:1]  # bad frame, resync on the next start byte
                continue
            out.append(
                (header[0], header[1], int.from_bytes(payload[2:4], "big"), payload[4:])
            )
            cut = end + 1
            if len(self._buf) > cut and self._buf[cut] == END:
                cut += 1
            del self._buf[:cut]
        return out


# ---------------------------------------------------------------- commands
def exec_int(code: str, value: int) -> bytes:
    """{1: {1: code, 2: 1, 4: {1: value}}} - int flavour (seen for Va/Vd/Vf)."""
    inner = _field_bytes(1, code.encode()) + _field_int(2, 1) + _field_bytes(4, _field_int(1, value))
    return _field_bytes(1, inner)


def exec_bool(code: str, value: bool) -> bytes:
    """{1: {1: code, 2: 1, 5: {1: 0|1}}} - bool flavour (Aa/Vb/Sa/Sd/Se/Sc/Sf/Yc/Yf)."""
    inner = _field_bytes(1, code.encode()) + _field_int(2, 1) + _field_bytes(5, _field_int(1, int(value)))
    return _field_bytes(1, inner)


def exec_enum(code: str, value: int) -> bytes:
    """{1: {1: code, 2: 1, 8: {1: index}}} - enum flavour (Sj/Sb/Sl/Sg/Yg/Ye/Pa)."""
    inner = _field_bytes(1, code.encode()) + _field_int(2, 1) + _field_bytes(8, _field_int(1, value))
    return _field_bytes(1, inner)


# ---------------------------------------------------------------- responses
_STATE_KIND = {2: "int", 3: "bool", 4: "int", 5: "text", 6: "enum", 8: "enum"}


def _unwrap_json(text: str):
    """A reply may carry its payload as a JSON string, e.g. {"value":1}."""
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        try:  # plain number in text form
            return int(text.strip())
        except (ValueError, AttributeError):
            return text
    if isinstance(obj, dict):
        for key in ("value", "v", "state", "current", "index", "enum", "level", "volume"):
            if key in obj:
                return _coerce(obj[key])
        # a single-entry object such as {"0":2} or {"level_setting":2}
        values = [v for v in obj.values() if isinstance(v, (int, float, bool))]
        if len(values) == 1:
            return _coerce(values[0])
        return obj
    return _coerce(obj)


def _coerce(value):
    """Booleans and numeric strings back to numbers, leave the rest alone."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except (ValueError, AttributeError):
            return value
    return value


def _parse_item(item: bytes) -> tuple[str, object] | None:
    """One state item: {1: code, 2: int, 3: bool, 5: text, 6: enum}."""
    single = decode(item)
    code = single.get(1)
    if not isinstance(code, str):
        return None
    for field, kind in _STATE_KIND.items():
        if field not in single:
            continue
        chunk = single[field]
        if isinstance(chunk, bytes):
            if not chunk:
                # 空容器是 protobuf 的默认值：开关=false，数值/枚举=0，文本才是"没有"。
                # 这条被真机数据反复验证：电视输入时 Pa 就是 32 00，并不是"未知"。
                if kind == "bool":
                    return code, False
                if kind in ("int", "enum"):
                    return code, 0
                return None
            value = decode(chunk).get(1)
            if kind == "text" and isinstance(value, str):
                return code, _unwrap_json(value)
            if isinstance(value, int):
                return code, bool(value) if kind == "bool" else value
            if isinstance(value, (bytes, bytearray)):
                # 枚举偶尔以 bytes 形式给出（Af = 0a0100 就是列举值 0）
                number = int.from_bytes(value, "little") if value else 0
                return code, bool(number) if kind == "bool" else number
            if kind == "text" and isinstance(value, bytes):
                return code, value
            return code, None
        if isinstance(chunk, str):
            return code, _unwrap_json(chunk)
    return code, None


def parse_states(body: bytes) -> dict[str, object]:
    """Parse a 0x0104 / 0x0101 state notification into {code: value}."""
    states: dict[str, object] = {}
    for item in decode_multi(body).get(1, []):
        if not isinstance(item, bytes):
            continue
        parsed = _parse_item(item)
        if parsed is not None and parsed[1] is not None:
            states[parsed[0]] = parsed[1]
    return states


def parse_text_fields(body: bytes) -> list[str]:
    """Collect every printable string in a message (device name / info replies)."""
    out: list[str] = []

    def walk(chunk: bytes, depth: int) -> None:
        if depth > 3:
            return
        for value in decode(chunk).values():
            if isinstance(value, str) and value:
                out.append(value)
            elif isinstance(value, bytes):
                walk(value, depth + 1)

    walk(body, 0)
    return out
