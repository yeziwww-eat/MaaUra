import logging
import re
from dataclasses import dataclass
from enum import StrEnum
from functools import wraps
from typing import Any, Callable

from maaura.core.text_norm import normalize_for_match
from maaura.tasks._base import TaskStatus

DANGER_Y_MIN, DANGER_Y_MAX = 1090, 1265
SCREEN_WIDTH, SCREEN_HEIGHT = 720, 1280

# 绝不把单独「轉蛋」加入整屏红线，否则首页常驻底栏也会误拦。
GEM_STRONG_WORDS = ('转蛋确认', '确认转蛋', '抽转蛋', '抽1次', '抽10次', '抽卡',
                    '进行转蛋', '10连转蛋', '十连转蛋', '确定抽取', '确认抽取')
FORBID_CURRENCY_WORDS = ('宝石', '有偿')
# 结晶仅拦消耗动词，不拦商店买入的结晶或结晶片商品。
CRYSTAL_WORDS = ('彩虹结晶',)
CRYSTAL_CONSUME_VERBS = ('将使用', '消耗', '使用', '花费')
GEM_SPEND_VERBS = ('将使用', '使用', '消耗', '抽取', '购买', '兑换', '花费', '支付', '付费')
REWARD_MARKERS = ('获得', '奖励', '報酬', '报酬', '領取', '领取')
_REFILL_ACTION_WORDS = ('使用', '消耗', '恢复', '回复', '补充', '确定', '确认',
                        '购买', '兑换', '支付', '付费', '花费')
ASK_REFILL_WORDS = ('使用道具', '道具回复', '回复道具', '使用物品', '消耗道具',
                    '补充tp', '补充rp', 'tp补充', 'rp补充', '补充体力', '体力补充',
                    '补充體力', '體力补充', '补充道具', '道具补充',
                    '恢复tp', '恢复rp', '回复tp', '回复rp', 'tp恢复', 'rp恢复', 'tp回复', 'rp回复',
                    '恢复道具', '恢复药', '回复药', 'tp药水', 'rp药水', '活力药水')
_VARIANTS = str.maketrans('藥飲體進連', '药饮体进连')
_SEPARATORS = re.compile(r'[\s·・:：/／\-—_()（）\[\]【】!！?？,，.。]+')


class RedlineKind(StrEnum):
    NONE = 'none'
    GACHA_FORBIDDEN = 'gacha_forbidden'
    GEM_SPEND_FORBIDDEN = 'gem_spend_forbidden'
    REFILL_ASK_USER = 'refill_ask_user'


@dataclass(frozen=True, slots=True)
class RedlineVerdict:
    blocked: bool
    kind: RedlineKind
    matched: tuple[str, ...] = ()
    reason: str = ''

    @property
    def task_status(self) -> TaskStatus | None:
        return TaskStatus.BLOCKED_REDLINE if self.blocked else None


class RedlineViolationError(RuntimeError):
    def __init__(self, verdict: RedlineVerdict):
        super().__init__(verdict.reason)
        self.verdict = verdict


class DangerZoneClickError(RuntimeError):
    pass


_SAFE = RedlineVerdict(False, RedlineKind.NONE)


def check_redline_screen(screen_id: str | None) -> RedlineVerdict:
    if screen_id == 'common.gacha':
        return RedlineVerdict(True, RedlineKind.GACHA_FORBIDDEN, (screen_id,), '禁止转蛋')
    if screen_id in ('common.refill_panel', 'common.refill_confirm'):
        return RedlineVerdict(True, RedlineKind.REFILL_ASK_USER, (screen_id,), '恢复需询问用户')
    return _SAFE


def _hit(text: str, words: tuple[str, ...]) -> str | None:
    return next((word for word in words if word in text), None)


def _compact(text: str) -> str:
    # OCR 会把中点、冒号插进消费词；只在红线匹配时去除，保留数字与奖励乘号。
    return _SEPARATORS.sub('', normalize_for_match(text).translate(_VARIANTS))


def check_gem_screen(text: str) -> RedlineVerdict:
    return _check_gem(_compact(text))


def _check_gem(text: str) -> RedlineVerdict:
    if word := _hit(text, GEM_STRONG_WORDS):
        return RedlineVerdict(True, RedlineKind.GACHA_FORBIDDEN, (word,), '禁止转蛋')
    for resources, verbs in ((FORBID_CURRENCY_WORDS, GEM_SPEND_VERBS),
                             (CRYSTAL_WORDS, CRYSTAL_CONSUME_VERBS)):
        if (resource := _hit(text, resources)) and (verb := _hit(text, verbs)):
            return RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN,
                                  (resource, verb), f'禁止消耗{resource}')
    return _SAFE


def check_spend_guard(text: str, *, strict_currency: bool = True) -> RedlineVerdict:
    text = _compact(text)
    verdict = _check_gem(text)
    if verdict.blocked:
        return verdict
    if word := _hit(text, ASK_REFILL_WORDS):
        return RedlineVerdict(True, RedlineKind.REFILL_ASK_USER, (word,), '恢复需询问用户')
    if match := re.search(r'(?:恢复|回复|补充)\d+(?:tp|rp)', text):
        return RedlineVerdict(True, RedlineKind.REFILL_ASK_USER, (match[0],), '恢复需询问用户')
    # 剧情活动「下一個報酬：能量飲料30」仅展示奖品；同屏有操作词时仍可能是恢复弹窗。
    if word := _hit(text, ('能量饮料', '体力药')):
        if not _hit(text, REWARD_MARKERS) or _hit(text, _REFILL_ACTION_WORDS):
            return RedlineVerdict(True, RedlineKind.REFILL_ASK_USER, (word,), '恢复需询问用户')
    if strict_currency and (word := _hit(text, FORBID_CURRENCY_WORDS)) and not _hit(text, REWARD_MARKERS):
        return RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN, (word,), '疑似付费确认')
    return _SAFE


def verdict_for_fallback(reason: str) -> RedlineVerdict:
    """仅用于已标记为红线的自定义模板或旧版拦截决策。"""
    verdict = check_redline_screen(reason)
    if verdict.blocked:
        return verdict
    verdict = check_spend_guard(reason)
    if verdict.blocked:
        return verdict
    return RedlineVerdict(True, RedlineKind.GEM_SPEND_FORBIDDEN, (reason,), reason)


def assert_safe_click(x: int, y: int, *, asserted_screen: str | None,
                      allow_danger_band: bool = False) -> None:
    for name, value, bound in (('x', x, SCREEN_WIDTH), ('y', y, SCREEN_HEIGHT)):
        if type(value) is not int or not 0 <= value < bound:
            raise ValueError(f'{name}={value!r}，应为 [0, {bound}) 内的整数')
    screen = asserted_screen.strip().lower() if isinstance(asserted_screen, str) else None
    verdict = check_redline_screen(screen)
    if verdict.blocked:
        raise RedlineViolationError(verdict)
    if DANGER_Y_MIN <= y <= DANGER_Y_MAX:
        if not screen or screen == 'unknown' or allow_danger_band is not True:
            raise DangerZoneClickError(f'危险带 ({x}, {y}) 需要精确认屏与显式授权')


def fail_closed_analyze(fn: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception:
            # MaaFW 会将回调抛出的异常误判为已识别并放行，必须显式返回未命中。
            logging.getLogger(__name__).warning('自定义识别异常，按未命中处理', exc_info=True)
            return None
    return wrapped
