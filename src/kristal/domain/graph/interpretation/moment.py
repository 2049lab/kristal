"""解读写作时的“此刻”(给模型看的自然时间，internals/profile.md §7.2)：日期、星期、农历、时段，前后最近的中国节日、西方节日、节气。

日子、间隔都由代码算好再给，模型自己推算日期常错(同人生叙事给星期的做法)。农历和节气用 lunar_python(纯 Python，MIT)。
时刻是调模型那一刻、用户所在时区的时间(用户时区取最近一段素材的时区)。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta


def _lunar():
    """农历、节气（lunar_python，可选依赖：pip install "kristal[zh]"）：只有画像解读的“此刻”用到，用到时才导入。"""
    from lunar_python import Lunar
    return Lunar


WEEKDAYS = "一二三四五六日"
CN_NUM = "零一两三四五六七八九十"
PAST_DAYS = 30            # 过去的节日只提这么多天以内的【初值】
SOON_DAYS = 7             # 这么多天以内的节日都提，不只最近的一个【初值】

LUNAR_FESTIVALS = ((1, 1, "春节"), (1, 15, "元宵节"), (5, 5, "端午节"), (7, 7, "七夕"), (8, 15, "中秋节"),
                   (9, 9, "重阳节"), (12, 8, "腊八"))
CN_SOLAR = ((1, 1, "元旦"), (5, 1, "劳动节"), (10, 1, "国庆节"))
WEST_FIXED = ((2, 14, "情人节"), (10, 31, "万圣节"), (12, 24, "平安夜"), (12, 25, "圣诞节"))


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _easter(y: int) -> date:
    """复活节(公历，Anonymous Gregorian algorithm)。"""
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    return date(y, month, (h + l - 7 * m + 114) % 31 + 1)


def _ymd(s) -> date:
    return date(s.getYear(), s.getMonth(), s.getDay())


def chinese(years: range) -> list[tuple[date, str]]:
    out = [(date(y, m, d), n) for y in years for m, d, n in CN_SOLAR]
    for y in years:
        out += [(_ymd(_lunar().fromYmd(y, m, d).getSolar()), n) for m, d, n in LUNAR_FESTIVALS]
        out.append((_ymd(_lunar().fromYmd(y, 1, 1).getSolar()) - timedelta(days=1), "除夕"))
    return out


def western(years: range) -> list[tuple[date, str]]:
    out = [(date(y, m, d), n) for y in years for m, d, n in WEST_FIXED]
    for y in years:
        out += [(_easter(y), "复活节"), (_nth_weekday(y, 5, 6, 2), "母亲节"), (_nth_weekday(y, 6, 6, 3), "父亲节"),
                (_nth_weekday(y, 11, 3, 4), "感恩节")]
    return out


def solar_terms(years: range) -> list[tuple[date, str]]:
    """二十四节气。节气表按农历年给，表头表尾混着相邻年份的几个(键是拼音)，只取中文键，相邻年份的表会补上。"""
    return [(_ymd(s), n) for y in years for n, s in _lunar().fromYmd(y, 6, 1).getJieQiTable().items() if not n.isascii()]


def span(n: int) -> str:
    """间隔的说法：一周以内说天数，一个月以内说几周，再往后说几个月。"""
    if n < 7:
        return f" {n} 天"
    if n < 30:
        return f"{CN_NUM[n // 7]}周" + ("" if n % 7 == 0 else "多")
    m = n // 30
    return f"{CN_NUM[m]}个多月" if m <= 10 else f" {m} 个多月"


def phrase(day: date, name: str, today: date) -> str:
    n = (day - today).days
    if n == 0:
        return f"今天就是{name}"
    if abs(n) == 1:
        return f"明天就是{name}" if n > 0 else f"昨天是{name}"
    exact = "" if abs(n) < 7 else f"{abs(n)} 天"
    if n < 0:
        return f"{name}过去了{span(-n)}" + (f"({exact})" if exact else "")
    return f"距离{name}还有{span(n)}({day.month} 月 {day.day} 日，星期{WEEKDAYS[day.weekday()]}{'，' + exact if exact else ''})"


def nearby(days: list[tuple[date, str]], today: date) -> list[str]:
    """最近过去的一个(PAST_DAYS 天以内)、今天的、接下来的一个，以及 SOON_DAYS 天以内的全部。"""
    days = sorted(set(days))
    past = [x for x in days if -PAST_DAYS <= (x[0] - today).days < 0][-1:]
    ahead = [x for x in days if (x[0] - today).days >= 0]
    soon = [x for x in ahead if (x[0] - today).days <= SOON_DAYS] or ahead[:1]
    return [phrase(d, n, today) for d, n in past + soon]


def part_of_day(h: int) -> str:
    return next(name for end, name in ((5, "凌晨"), (8, "早上"), (11, "上午"), (13, "中午"), (17, "下午"),
                                       (19, "傍晚"), (23, "晚上"), (24, "深夜")) if h < end)


def moment(now: datetime) -> str:
    """now：用户所在时区的此刻。给模型看的几行自然时间。"""
    today, years = now.date(), range(now.year - 1, now.year + 2)
    lunar = _lunar().fromDate(datetime(today.year, today.month, today.day))
    week = f"星期{WEEKDAYS[today.weekday()]}" + ("(周末)" if today.weekday() >= 5 else "")
    hour = now.hour % 12 or 12
    lines = [f"今天是 {today.year} 年 {today.month} 月 {today.day} 日，{week}，农历{lunar.getMonthInChinese()}月"
             f"{lunar.getDayInChinese()}；现在是{part_of_day(now.hour)} {hour} 点{f' {now.minute} 分' if now.minute else ''}左右(这是你写这篇的时间)。"]
    for label, days in (("中国节日", chinese(years)), ("西方节日", western(years)), ("节气", solar_terms(years))):
        lines.append(f"{label}：" + "；".join(nearby(days, today)))
    return "\n".join(lines)
