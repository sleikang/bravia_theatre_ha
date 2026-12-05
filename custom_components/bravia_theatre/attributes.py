"""解析设备在 0x1031 里下发的能力表（gzip 压缩的 eg1_attributes.json）。

这份表才是"某个能力码的取值范围"的权威来源：App 的滑块上下限就是照它画的。
以前是硬编码 ±10，跟真机回报的 ±6 对不上，越调越乱。
"""

from __future__ import annotations

import gzip
import json
import logging

_LOGGER = logging.getLogger(__name__)

_RANGE_KEYS = ("min", "minimum", "minValue", "min_value")
_MAX_KEYS = ("max", "maximum", "maxValue", "max_value")
_STEP_KEYS = ("step", "span", "interval", "unit")


def _iter_fields(data: bytes):
    i, n = 0, len(data)
    while i < n:
        key = data[i]
        i += 1
        field, wire = key >> 3, key & 7
        if wire == 0:
            while i < n and data[i] & 0x80:
                i += 1
            i += 1
        elif wire == 2:
            ln = 0
            shift = 0
            while i < n and data[i] & 0x80:
                ln |= (data[i] & 0x7F) << shift
                shift += 7
                i += 1
            if i >= n:
                return
            ln |= (data[i] & 0x7F) << shift
            i += 1
            yield field, data[i : i + ln]
            i += ln
        elif wire == 5:
            i += 4
        elif wire == 1:
            i += 8
        else:
            return


def _code_of(node: dict) -> str | None:
    for key in ("code", "id", "name", "key", "attribute", "capability", "cap"):
        value = node.get(key)
        if isinstance(value, str) and 1 <= len(value) <= 4 and value[0].isalpha():
            return value
    return None


def _num(node: dict, keys: tuple[str, ...]) -> float | None:
    for key in keys:
        value = node.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return None


def _walk(node, out: dict[str, dict]) -> None:
    if isinstance(node, dict):
        code = _code_of(node)
        lo, hi, step = _num(node, _RANGE_KEYS), _num(node, _MAX_KEYS), _num(node, _STEP_KEYS)
        if code and lo is not None and hi is not None:
            out.setdefault(code, {"min": lo, "max": hi, "step": step or 1})
        for value in node.values():
            _walk(value, out)
    elif isinstance(node, list):
        for value in node:
            _walk(value, out)


def parse_attributes(body: bytes) -> dict[str, dict]:
    """从 0x1031 的 protobuf 里掏出 gzip 段并解析成 {能力码: {min,max,step}}。"""
    for _field, chunk in _iter_fields(body):
        if not chunk.startswith(b"\x1f\x8b"):
            continue
        try:
            raw = gzip.decompress(chunk)
        except Exception:  # noqa: BLE001 - 截断/夹杂的包直接放弃
            continue
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("capability blob is not JSON: %r", raw[:80])
            continue
        out: dict[str, dict] = {}
        _walk(data, out)
        if out:
            _LOGGER.info("能力表解析出 %s 个带范围的项", len(out))
        return out
    return {}