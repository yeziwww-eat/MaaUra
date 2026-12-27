from typing import Literal

from maaura.core.text_norm import normalize_for_match
from maaura.vision.common_screens import COMMON_APP_UPDATE, COMMON_MAINTENANCE

DIALOG_TITLE_ROI = (220, 385, 280, 60)
DIALOG_BODY_ROI = (80, 480, 560, 260)
DIALOG_BTN_ROI = (200, 790, 320, 90)
_MAINT = ('维护中', '紧急维护', '伺服器维护', '服务器维护')
_UPDATE = ('新版本', '应用程序更新', '应用程式更新', '版本更新')
_VARIANTS = str.maketrans('維護緊進務標題應現發確認間請', '维护紧进务标题应现发确认间请')


def _norm(text):
    return normalize_for_match(text).translate(_VARIANTS)


def _has(text, words):
    return any(word in text for word in words)


def classify_service_notice(title: str, body: str, button: str = '') -> Literal['common.maintenance', 'common.app_update'] | None:
    title, body, button = map(_norm, (title, body, button))
    if _has(title, ('公告', '奖励', '补偿', '预告', '預告', '通知一览')):
        return None
    prompt = body + button
    if _has(title, _UPDATE) and (_has(prompt, ('商店更新', '更新应用程序', '更新应用程式',
                                             '更新至最新版本', '更新到最新版本'))
                                or ('前往商店' in prompt and '更新' in prompt)):
        return COMMON_APP_UPDATE
    if _has(title, _MAINT) and (_has(body, ('正在进行维护', '维护期间', '耐心等候', '服务器维护', '伺服器维护'))
                                or _has(button, ('返回标题', '确定', '确认'))):
        return COMMON_MAINTENANCE
    return None


def detect_maintenance_or_update(engine, frame) -> str | None:
    def read(roi):
        # 宽标题两侧有装饰，正文多行；仅在裁片内定位字框，避免整块误作单行。
        items = engine.ocr_roi(frame, roi, only_rec=False)
        if not isinstance(items, (tuple, list)):
            return ''
        return ''.join(item.text for item in items if item.score >= .90)

    title = _norm(read(DIALOG_TITLE_ROI))
    if not _has(title, _MAINT + _UPDATE):
        return None
    return classify_service_notice(title, read(DIALOG_BODY_ROI), read(DIALOG_BTN_ROI))
