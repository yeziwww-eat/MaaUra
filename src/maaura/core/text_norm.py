import re
import unicodedata


_SIMPLIFIED = str.maketrans(
    '寶償購買兌換費將轉確認補復結幣競賽繼續歷獲開獎勵個點數達閉關選擇動訓練時餘間還',
    '宝偿购买兑换费将转确认补复结币竞赛继续历获开奖励个点数达闭关选择动训练时余间还',
)
_GROUPED = r'\d{1,3}(?:,\d{3})+'


def _nfkc(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError(f'text={text!r}，应为 str')
    return unicodedata.normalize('NFKC', text).replace('\u200b', '').replace('\ufeff', '')


def normalize_text(text: str) -> str:
    return ''.join(_nfkc(text).split())


def normalize_for_match(text: str) -> str:
    return normalize_text(text).lower().translate(_SIMPLIFIED)


def strip_countdown(text: str) -> str:
    # 秒位限定为两位，防止「量利05:1826/100」把紧挨着的 26 一并吃掉。
    return re.sub(r'\d{1,2}:\d{2}(?::\d{2})?', ' ', _nfkc(text))


def parse_ratio(text: str, *, min_denominator: int | None = None,
                max_denominator: int | None = None) -> tuple[int, int] | None:
    for match in re.finditer(r'(?<!\d)(\d+)\s*/\s*(\d+)(?!\d)', strip_countdown(text)):
        cur, cap = map(int, match.groups())
        if cap <= 0 or (min_denominator is not None and cap < min_denominator):
            continue
        if max_denominator is None or cap <= max_denominator:
            return cur, cap
    return None


def parse_grouped_ints(text: str) -> tuple[int, ...]:
    numbers = re.findall(rf'(?<!\d){_GROUPED}(?!\d)', _nfkc(text))
    return tuple(int(n.replace(',', '')) for n in numbers)


def parse_int(text: str) -> int | None:
    # 不能先删空白，否则相邻的两笔资源会被拼成一个大数。
    match = re.fullmatch(rf'[^\d]*?(?<![-−.,])({_GROUPED}|\d+)\D*', _nfkc(text))
    return int(match[1].replace(',', '')) if match else None


def parse_remaining_seconds(text: str) -> int | None:
    text = normalize_for_match(text)
    clock = re.fullmatch(r'\D*?(?<![-−])(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[^\d:]*', text)
    if clock:
        hours, minutes, seconds = clock.groups()
    else:
        units = re.fullmatch(r'\D*?(?<![-−])(?:(\d+)小时)?(?:(\d+)分)?(?:(\d+)秒)?\D*', text)
        if not units or not any(units.groups()):
            return None
        hours, minutes, seconds = units.groups()
    if int(seconds or 0) >= 60 or (hours is not None and int(minutes or 0) >= 60):
        return None
    return int(hours or 0) * 3600 + int(minutes or 0) * 60 + int(seconds or 0)
