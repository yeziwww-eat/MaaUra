import re
from datetime import date, datetime, timedelta, timezone

from maaura.core.region import RegionProfile, get_region


GAME_DAY_RESET_HOUR = 5
TP_RECOVERY_SECONDS = 600
TP_MAX = 100
RP_RECOVERY_SECONDS = 7200
RP_MAX = 5


def now_local() -> datetime:
    return datetime.now().astimezone()


def now_for_region(region: str | RegionProfile | None = None) -> datetime:
    profile = region if isinstance(region, RegionProfile) else get_region(region)
    return datetime.now(profile.timezone)


def _game_time(dt: datetime, tz: timezone | None, reset_hour: int) -> datetime:
    if type(reset_hour) is not int or not 0 <= reset_hour <= 23:
        raise ValueError(f'reset_hour={reset_hour!r}，期望 0..23 的整数')
    if tz is None:
        return dt
    if dt.utcoffset() is None:
        raise ValueError(f'dt={dt!r}，指定 tz 时必须带时区')
    return dt.astimezone(tz)


def game_day_of(dt: datetime, *, tz: timezone | None = None, reset_hour: int = GAME_DAY_RESET_HOUR) -> date:
    return (_game_time(dt, tz, reset_hour) - timedelta(hours=reset_hour)).date()


def game_day_key(dt: datetime, *, tz: timezone | None = None, reset_hour: int = GAME_DAY_RESET_HOUR) -> str:
    return game_day_of(dt, tz=tz, reset_hour=reset_hour).isoformat()


def next_game_day_reset(dt: datetime, *, tz: timezone | None = None,
                        reset_hour: int = GAME_DAY_RESET_HOUR) -> datetime:
    dt = _game_time(dt, tz, reset_hour)
    reset = dt.replace(hour=reset_hour, minute=0, second=0, microsecond=0)
    return reset if dt < reset else reset + timedelta(days=1)


def game_month_key(dt: datetime, *, tz: timezone | None = None, reset_hour: int = GAME_DAY_RESET_HOUR) -> str:
    return game_day_key(dt, tz=tz, reset_hour=reset_hour)[:7]


def next_game_month_reset(dt: datetime, *, tz: timezone | None = None,
                          reset_hour: int = GAME_DAY_RESET_HOUR) -> datetime:
    reset = next_game_day_reset(dt, tz=tz, reset_hour=reset_hour)
    if reset.day == 1:
        return reset
    return (reset.replace(day=28) + timedelta(days=4)).replace(day=1)


def game_week_key(dt: datetime, *, tz: timezone | None = None, reset_hour: int = GAME_DAY_RESET_HOUR) -> str:
    year, week, _ = game_day_of(dt, tz=tz, reset_hour=reset_hour).isocalendar()
    return f'{year:04d}-W{week:02d}'


def format_iso(dt: datetime) -> str:
    if not isinstance(dt, datetime):
        raise ValueError(f'dt={dt!r}，应为 datetime')
    return dt.isoformat()


def parse_iso(raw: str) -> datetime:
    # fromisoformat 也接受纯日期和任意单字符分隔符，不能让损坏的锚点静默变成午夜。
    pattern = (r'[0-9]{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?'
               r'(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d{1,6})?)?)?')
    if not isinstance(raw, str) or not re.fullmatch(pattern, raw, re.ASCII):
        raise ValueError(f'raw={raw!r}，应为 ISO-8601 日期时间（精确到秒或更细）')
    try:
        return datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError as exc:
        raise ValueError(f'raw={raw!r}，应为有效 ISO-8601 日期时间') from exc


def advance_recovery(value: int, anchor: datetime, now: datetime, *, maximum: int,
                     interval_seconds: int) -> tuple[int, datetime]:
    for field, n, minimum in (('value', value, 0), ('maximum', maximum, 1),
                              ('interval_seconds', interval_seconds, 1)):
        if type(n) is not int or n < minimum:
            raise ValueError(f'{field}={n!r}，应为 >= {minimum} 的整数')
    if not isinstance(anchor, datetime) or not isinstance(now, datetime):
        raise ValueError(f'anchor={anchor!r}, now={now!r}，应均为 datetime')
    if (anchor.utcoffset() is None) != (now.utcoffset() is None):
        raise ValueError(f'anchor={anchor!r}, now={now!r}，须同时带或不带时区')
    if value >= maximum:
        return value, max(anchor, now)
    if now <= anchor:
        return value, anchor
    # 避免浮点舍入提前发放资源；未满时保留最后一个完整周期之后的零头。
    elapsed = now - anchor
    gained = (elapsed.days * 86400 + elapsed.seconds) // interval_seconds
    if value + gained >= maximum:
        return maximum, now
    return value + gained, anchor + timedelta(seconds=gained * interval_seconds)
