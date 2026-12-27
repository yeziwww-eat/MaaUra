import re
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass

from maaura.core.text_norm import normalize_for_match
from maaura.vision.common_screens import COMMON_APP_UPDATE
from maaura.vision.maintenance import DIALOG_BTN_ROI, find_dialog_action_button
from maaura.vision.ocr import OcrItem
from maaura.vision.redline import DANGER_Y_MIN, check_spend_guard


@dataclass(frozen=True, slots=True)
class StoreUpdateOutcome:
    ok: bool
    reason: str
    updated: bool = False
    before_version: int | None = None
    after_version: int | None = None


def read_package_version_code(adb_executable: str, adb_address: str, package_name: str, *,
                              timeout_s: float = 8.0) -> int | None:
    if not re.fullmatch(r'[a-zA-Z0-9_.]+', package_name):
        return None
    try:
        result = subprocess.run([adb_executable, '-s', adb_address, 'shell', 'dumpsys', 'package', package_name],
                                capture_output=True, encoding='utf-8', timeout=timeout_s,
                                creationflags=subprocess.CREATE_NO_WINDOW, check=True)
        match = re.search(r'\bversionCode=(\d+)\b', result.stdout)
        return int(match[1]) if match else None
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError):
        return None


_VARIANTS = str.maketrans('錄帳戶無國區權許並載裝啟遊戲輸網應請', '录账户无国区权许并载装启游戏输网应请')
_BLOCKS = (
    ('商店需要登录', ('登入', '登录', 'signin', 'login')),
    ('商店地区或设备不支持安装', ('不支援', '不支持', '无法在您的国家', '地区不可用', 'itemnotavailable',
                             'notavailableinyourcountry', '不相容', '不兼容', '无法安装', 'notcompatible')),
    ('商店涉及购买或付款', ('购买', '付款', '支付', '付费', 'buy', 'purchase', 'payment', 'nt$', 'hk$', 'usd', '¥')),
    ('商店要求权限或同意', ('权限', '允许', '同意并继续', '接受', 'permission', 'allow', 'accept', 'agreeandcontinue')),
)
_UPDATE = ('更新', '立即更新', '下载更新', 'update')
_READY = ('开启', '打开', '开始游戏', 'open', 'play', '播放')
_PROGRESS = ('下载中', '安装中', '正在下载', '正在安装', '等待中', 'downloading', 'installing', 'pending')


def _norm(text):
    return normalize_for_match(text).translate(_VARIANTS)


def _blocked(text):
    verdict = check_spend_guard(text)
    if verdict.blocked:
        return verdict.reason
    for reason, words in _BLOCKS:
        if any(word in text for word in words):
            return reason


def classify_store_screen(items: Sequence[OcrItem]) -> tuple[str, tuple[int, int] | None, str]:
    text = _norm(''.join(i.text for i in items))
    if reason := _blocked(text):
        return 'blocked', None, reason
    updates, ready = [], []
    for item in items:
        x, y, w, h = item.box
        center = x + w // 2, y + h // 2
        if not (item.score >= .90 and 0 <= x < x+w <= 720 and 0 <= y < y+h <= 1280 and center[1] >= 120):
            continue
        label = _norm(item.text)
        if label in _UPDATE:
            updates.append(center)
        elif label in _READY:
            ready.append(center)
    if len(updates) > 1:
        return 'blocked', None, '商店页出现多个更新按钮，拒绝盲点'
    if not updates and ('搜索或输入网址' in text or 'searchortypewebaddress' in text):
        return 'blocked', None, '跳转到了空白浏览器，本机模拟器未安装可用应用商店'
    # 原弹窗正文也可能被 OCR 单独切出「下载更新」。
    if any(word in text for word in ('前往商店', '更新应用程式', '更新应用程序', '请前往下载更新')):
        return 'unknown', None, '等待商店页面加载'
    if updates:
        if updates[0][1] >= DANGER_Y_MIN:
            return 'blocked', None, '更新按钮位于危险带，拒绝点击'
        return 'update', updates[0], '检测到商店更新按钮'
    if any(word in text for word in _PROGRESS) or re.search(r'\d{1,3}%', text):
        return 'installing', None, '正在下载或安装更新'
    if len(ready) == 1:
        return 'ready', ready[0], '商店显示已可开启'
    return 'unknown', None, '等待商店页面加载'


def _dialog_action(engine, frame):
    # 「確認」可能来自消费框，不在跳转白名单内，先用按钮小区排除。
    labels = ('前往商店', '确定', 'ok')
    buttons = engine.ocr_roi(frame, DIALOG_BTN_ROI, only_rec=False)
    if any(_norm(i.text) == '确认' for i in buttons):
        return None, '无法确认唯一前往商店按钮'
    items = engine.fullscreen_ocr_fallback(frame, reason='app_update_guard')
    if not items:
        return None, '无法复核强更弹窗'
    if reason := _blocked(_norm(''.join(i.text for i in items))):
        return None, reason
    return find_dialog_action_button(engine, frame, labels), '无法确认唯一前往商店按钮'


def attempt_store_app_update(engine, dialog_frame, *, package_name, version_reader=None, check_cancelled=None,
                             sleep_fn=time.sleep, monotonic_fn=time.monotonic, store_wait_s=20.0,
                             install_timeout_s=600.0) -> StoreUpdateOutcome:
    check = check_cancelled or (lambda: None)
    read_version = version_reader or (lambda: None)

    def pause(seconds):
        while seconds > 0:
            check()
            step = min(.25, seconds)
            sleep_fn(step)
            seconds -= step
        check()

    check()
    point, reason = _dialog_action(engine, dialog_frame)
    if point is None:
        return StoreUpdateOutcome(False, reason)
    before = read_version()
    current = None
    check()
    engine.tap(*point, asserted_screen=COMMON_APP_UPDATE, allow_danger_band=False)
    installing = False
    deadline = monotonic_fn() + store_wait_s
    while monotonic_fn() < deadline:
        check()
        if installing:
            current = read_version()
            if before is not None and current is not None and current > before:
                break
        frame = engine.capture(tag='store_update')
        items = engine.fullscreen_ocr_fallback(frame, reason='store_update')
        kind, point, reason = classify_store_screen(items)
        check()
        if kind == 'blocked':
            return StoreUpdateOutcome(False, reason, before_version=before, after_version=current)
        if monotonic_fn() >= deadline:
            continue
        if kind == 'ready':
            if not installing:
                current = read_version()
            break
        if not installing and kind in ('update', 'installing'):
            if kind == 'update':
                engine.tap(*point, asserted_screen='common.store_update', allow_danger_band=False)
            installing = True
            deadline = monotonic_fn() + install_timeout_s
        pause(min(3 if installing else 2, deadline - monotonic_fn()))
    else:
        reason = '商店下载或安装客户端超时（10 分钟）' if installing else '跳转商店超时，未找到明确「更新」按钮'
        return StoreUpdateOutcome(False, reason, before_version=before, after_version=current)
    check()
    engine.start_app(package_name)
    pause(2)
    return StoreUpdateOutcome(True, '客户端已通过商店更新并重新拉起游戏', True, before, current)
