"""设备身份识别：把"同一台回音壁的多条广播"归成一个身份。

回音壁用可解析私有地址（RPA），每十几分钟换一次；HA 里多台 ESP32 代理又会各自
缓存自己最后收到的那条广播。更麻烦的是同一台机器会同时开多个广播组，有的带
Local Name（`LE_家庭影`），有的只带 Sony 厂商数据、连名字都没有 —— HA 就把地址
当成名字显示出来。

所以身份分两级：

* `family_of()`：Sony 厂商 ID + 广播服务 UUID，与名字、地址都无关，用来把
  「带名字的那条」和「没名字的那条」认成同一台机器；
* `identity_of()`：族 + 名字（名字缺失时为空），族里有多台同名设备时靠它区分。
"""

from __future__ import annotations

from .const import NAME_HINTS, NAME_PREFIX, SONY_COMPANY_ID, SVC_TANDEM


def _uuids(info) -> list[str]:
    return sorted(u.lower() for u in (getattr(info, "service_uuids", None) or []))


def _is_sony(info) -> bool:
    return SONY_COMPANY_ID in (getattr(info, "manufacturer_data", None) or {})


def looks_like(info) -> bool:
    """这条广播像不像 Sony 的回音壁/家庭影院。"""
    if SVC_TANDEM in _uuids(info):
        return True
    if _is_sony(info):
        return True
    name = info.name or ""
    return any(hint in name for hint in NAME_HINTS) or name.startswith(NAME_PREFIX)


def name_of(info) -> str:
    """广播里的设备名；HA 在没收到 Local Name 时会把地址填进 name，这种算没有名字。"""
    name = (info.name or "").strip()
    if not name or name.upper() == (getattr(info, "address", "") or "").upper():
        return ""
    return name


def is_tandem(info) -> bool:
    """带 TANDEM/控制服务 UUID 的那条，最可能是回音壁本体而不是旁边的一台电视。"""
    return SVC_TANDEM in _uuids(info)


def family_of(info) -> str:
    """广播族：与名字、地址都无关。同一台机器的多个广播组会落到同一个族里。"""
    company = "sony" if _is_sony(info) else "-"
    return f"{company}|{','.join(_uuids(info))}"


def identity_of(info) -> str:
    """带名字的身份，用来区分同族里的两台同名设备。同一台设备换地址后身份不变。"""
    return f"{family_of(info)}|{name_of(info).upper()}"