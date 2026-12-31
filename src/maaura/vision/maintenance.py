import re
from typing import Literal

from maaura.core.text_norm import normalize_for_match
from maaura.vision.common_screens import (COMMON_APP_UPDATE, COMMON_DATA_DOWNLOAD, COMMON_DATE_CHANGED,
                                          COMMON_MAINTENANCE)
from maaura.vision.redline import check_gem_screen, check_spend_guard

DIALOG_TITLE_ROI = (220, 385, 280, 60)
DIALOG_BODY_ROI = (80, 480, 560, 260)
DIALOG_BTN_ROI = (200, 790, 320, 90)
ACTION_ROI = (100, 760, 520, 140)
_MAINT = ('维护中', '紧急维护', '伺服器维护', '服务器维护')
_UPDATE = ('新版本', '应用程序更新', '应用程式更新', '版本更新', '更新应用程式', '更新应用程序')
_DOWNLOAD = ('资料下载', '发现新资料', '下载资料', '需要下载')
DATE_ACTIONS = ('ok', '确定', '确认', '返回标题', '关闭')
_DATE = ('日期已变更', '日期已更新', '已切换至新的一天')
_EXCLUDED = ('公告', '奖励', '补偿', '预告', '預告', '通知一览', '通知一覽')
_VARIANTS = str.maketrans('維護緊進務標題應現發確認間請資載儲容寶購買費刪棄轉錯誤敗斷變畫還頁換',
                          '维护紧进务标题应现发确认间请资载储容宝购买费删弃转错误败断变画还页换')


def _norm(text):
    return normalize_for_match(text).translate(_VARIANTS)


def _has(text, words):
    return any(word in text for word in words)


def unsafe_download(text: str) -> bool:
    return (check_gem_screen(text).blocked or check_spend_guard(text).blocked or
            _has(_norm(text), ('前往商店', '宝石', '购买', '消耗', '付费', '删除', '放弃', '转蛋', '道具',
                               '错误', '失败', '中断', '重试', '重試', 'error', 'failed')))


def is_download_progress_screen(text: str) -> bool:
    return _has(_norm(text), ('下载中', '资料下载', 'downloading')) and not unsafe_download(text)


def _safe_date(text):
    return not unsafe_download(text) and not _has(_norm(text), (*_EXCLUDED, '取消', *_MAINT, *_UPDATE, *_DOWNLOAD))


def is_date_changed_text(text: str) -> bool:
    return _has(_norm(text), (*_DATE, '将返回标题画面')) and _safe_date(text)


def is_title_screen(items, text):
    if _has(_norm(text), ('确定', '确认', '取消', '前往商店', '更新应用程式', '公告', '维护', '日期',
                          '删除', '放弃', '消耗', '购买', '宝石', '道具', 'loading', 'connecting', '下载中',
                          _norm('遊戲啟動中'), _norm('游戏启动中'))):
        return False
    prompt = ''.join(normalize_for_match(i.text) for i in items if i.score >= .9)
    if _has(prompt, map(normalize_for_match, ('tap to start', '點選畫面', '点选画面', '點擊畫面', '点击画面', '遊戲開始', '游戏开始'))):
        return True
    # 呼吸动画会把 START 截成 STAR；仅在弹窗区域无文字时使用两角常亮标识。
    if any(250 <= i.box[1] + i.box[3] / 2 <= 900 and len(normalize_for_match(i.text)) >= 2 for i in items):
        return False
    return (any(i.score >= .9 and i.box[0] < 80 and i.box[1] < 40 and i.text.startswith('Ver.')
                and i.text[4:5].isdigit() for i in items)
            and sum(i.text == '© Cygames, Inc.' and i.score >= .9 and 560 <= x+w/2 <= 710 and 0 <= y+h/2 <= 50
                    for i in items for x, y, w, h in [i.box]) == 1)


def classify_service_notice(title: str, body: str, button: str = '') -> Literal[
        'common.maintenance', 'common.app_update', 'common.data_download', 'common.date_changed'] | None:
    raw = title + body + button
    title, body, button = map(_norm, (title, body, button))
    if _has(title, _EXCLUDED):
        return None
    prompt = body + button
    if _has(title, _UPDATE) and (_has(prompt, ('前往商店', '商店更新', '更新应用程序', '更新应用程式',
                                             '更新至最新版本', '更新到最新版本'))
                                or ('最新版本' in prompt and '下载更新' in prompt)):
        return COMMON_APP_UPDATE
    if _has(title, _MAINT) and (_has(body, ('正在进行维护', '维护期间', '耐心等候', '服务器维护', '伺服器维护'))
                                or _has(button, ('返回标题', '确定', '确认'))):
        return COMMON_MAINTENANCE
    if (_has(title + body, _DOWNLOAD) and re.search(r'\d+(?:\.\d+)?\s*(?:mb|gb|kb)', body)
            and not unsafe_download(raw) and (_has(button, ('确定', 'ok', '下载')) or
                                              (not button and '取消' not in body))):
        return COMMON_DATA_DOWNLOAD
    if ((_has(title + body, _DATE) or ('日期' in title + body and '返回标题' in prompt))
            and (not button or button in DATE_ACTIONS) and _safe_date(raw)):
        return COMMON_DATE_CHANGED
    return None


def find_dialog_action_button(engine, frame, labels: tuple[str, ...]) -> tuple[int, int] | None:
    allowed = tuple(map(_norm, labels))
    items = engine.ocr_roi(frame, ACTION_ROI, only_rec=False)
    if labels == DATE_ACTIONS and (len(items) != 1 or not _safe_date(items[0].text)):
        return None
    hits = [i for i in items if i.score >= .90 and _norm(i.text) in allowed]
    if not hits and 'ok' in allowed and len(items) == 2:
        # 2.30.5 绿底白字 OK 原图仅 .76；要求左侧取消和右侧 OK 同帧，再反相蓝通道复核。
        cancel, ok = sorted(items, key=lambda i: i.box[0])
        if (cancel.text == '取消' and cancel.score >= .90 and 150 <= cancel.box[0] <= 180
                and _norm(ok.text) == 'ok' and 475 <= ok.box[0] <= 495 and 805 <= ok.box[1] <= 825):
            roi = (480, 812, 76, 42)
            contrast = frame.copy()
            contrast[812:854, 480:556] = 255 - frame[812:854, 480:556, :1]
            hits = [i for i in engine.ocr_roi(contrast, roi, only_rec=True)
                    if i.score >= .90 and _norm(i.text) == 'ok']
    if len(hits) == 1:
        x, y, w, h = hits[0].box
        if 100 <= x < x+w <= 620 and 760 <= y < y+h <= 900:
            return x + w // 2, y + h // 2
    return None


def detect_maintenance_or_update(engine, frame) -> str | None:
    def read(roi):
        # 宽标题两侧有装饰，正文多行；仅在裁片内定位字框，避免整块误作单行。
        items = engine.ocr_roi(frame, roi, only_rec=False)
        if not isinstance(items, (tuple, list)):
            return ''
        return ''.join(item.text for item in items if item.score >= .90)

    title = _norm(read(DIALOG_TITLE_ROI))
    if not _has(title, _MAINT + _UPDATE + _DOWNLOAD + ('日期', '通知', '提示', '已切换至新的一天')):
        return None
    body, button = read(DIALOG_BODY_ROI), read(DIALOG_BTN_ROI)
    # 旧单按钮裁片只覆盖了左侧「消」和半个 OK，禁止直接据残字确认。
    if (title == '下载资料' and '下载追加资料' in _norm(body) and button == '消'
            and find_dialog_action_button(engine, frame, ('ok',))):
        button = 'OK'
    return classify_service_notice(title, body, button)
