"""时间（concepts · 时间和时区、decisions/0017）：服务写出的时间（存储和对外）一律是北京时间的 ISO 8601
（`2026-11-10T10:00:00+08:00`，decisions/0009），内部计算用带时区的 datetime。

调用方传入的时间分两种：
- 发生时间（`local_time`）：必须带数字偏移，偏移是用户当时所在地的时区，算“用户的哪一天”就靠它；`Z`、不带偏移的拒收；
- 时刻（`time`）：只比较先后，必须带时区，`Z` 也行。
2026-11-17 之前入库的发生时间可能是 `Z` 或不带偏移：offset_of 按 `+08:00` 处理（和当时一致，不迁移）。

时间字符串带的偏移可能不同，比较先后要用 parse 之后的 datetime，不比字符串。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

DEFAULT_OFFSET = "+08:00"   # 只用于：存量数据没写偏移、用户还没有任何素材时
SERVICE_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")  # 服务写出的时间用北京时间
_OFFSET = re.compile(r"([+-])(\d{2}):?(\d{2})$")
_CLOCK = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?"
_LOCAL_TIME = re.compile(_CLOCK + r"[+-]\d{2}:\d{2}")
_INSTANT = re.compile(_CLOCK + r"(?:Z|[+-]\d{2}:\d{2})")
MIN_OFFSET, MAX_OFFSET = timedelta(hours=-12), timedelta(hours=14)  # 世界上实际用到的时区范围
LOCAL_TIME_HINT = "发生时间要写成带用户当地时区偏移的 ISO 8601，如 2026-11-17T20:00:00+08:00；不能用 Z，也不能不带偏移"
INSTANT_HINT = "时间要写成带时区的 ISO 8601，如 2026-11-17T20:00:00+08:00 或 2026-11-17T12:00:00Z"


def _valid(ts: str, pattern: re.Pattern) -> bool:
    if not isinstance(ts, str) or not pattern.fullmatch(ts):
        return False
    try:
        dt = parse(ts)
    except ValueError:  # 格式对但日期不存在，如 02-30
        return False
    return MIN_OFFSET <= dt.utcoffset() <= MAX_OFFSET


def is_local_time(ts: object) -> bool:
    """发生时间：`YYYY-MM-DDTHH:MM[:SS[.ffffff]]±HH:MM`，偏移在 −12:00 ~ +14:00；`Z`、不带偏移都不算。"""
    return _valid(ts, _LOCAL_TIME)  # type: ignore[arg-type]


def is_instant(ts: object) -> bool:
    """时刻：同上，但 `Z` 也可以。"""
    return _valid(ts, _INSTANT)  # type: ignore[arg-type]


def parse(ts: str) -> datetime:
    """ISO 8601 → 带时区的 datetime；没写时区的按 UTC。"""
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(SERVICE_TZ).replace(microsecond=0).isoformat()


def ts_key(ts: str | None) -> datetime:
    """按时刻排序、比较时间字符串（偏移可能不同）；空值排最前。"""
    return parse(ts) if ts else datetime.min.replace(tzinfo=timezone.utc)


def now() -> datetime:
    return datetime.now(timezone.utc)


def offset_of(ts: str | None) -> str:
    """发生时间里的用户时区偏移。新写入的一定带偏移；存量数据写的 `Z` 或没写偏移时按默认值（不迁移）。"""
    if not ts or ts.endswith("Z"):
        return DEFAULT_OFFSET
    m = _OFFSET.search(ts[10:])
    return f"{m.group(1)}{m.group(2)}:{m.group(3)}" if m else DEFAULT_OFFSET


def tz(offset: str) -> timezone:
    m = _OFFSET.search(offset)
    if not m:
        return tz(DEFAULT_OFFSET)
    delta = timedelta(hours=int(m.group(2)), minutes=int(m.group(3)))
    return timezone(-delta if m.group(1) == "-" else delta)


def local(dt: datetime, offset: str) -> datetime:
    return dt.astimezone(tz(offset))


def local_day(dt: datetime, offset: str) -> date:
    return local(dt, offset).date()


def day_window(day: date, offset: str) -> tuple[datetime, datetime]:
    """用户时区的这一天 → UTC 半开区间 [start, end)。"""
    start = datetime(day.year, day.month, day.day, tzinfo=tz(offset))
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


def any_zone_window(day: date) -> tuple[datetime, datetime]:
    """不知道是哪个时区时，“某一天”可能落在的全部时刻：从最东边（+14:00）这天开始，到最西边（−12:00）这天结束。
    只用来缩小查询范围，查出来再按各自的本地日期精确筛。"""
    return day_window(day, "+14:00")[0], day_window(day, "-12:00")[1]


def hms(dt: datetime, offset: str) -> str:
    return local(dt, offset).strftime("%H:%M:%S")
