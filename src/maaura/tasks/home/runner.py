import time
from dataclasses import replace

import numpy as np

from maaura.core.clock import now_local
from maaura.core.text_norm import normalize_for_match
from maaura.runtime.apk_updater import perform_official_apk_update
from maaura.runtime.context import TaskContext
from maaura.runtime.power import launch_game_app, restart_game_app
from maaura.runtime.recovery import login_close_point, login_reward_allowed, wait_data_download
from maaura.tasks._base import ScreenSpec, TaskResult, TaskStatus
from maaura.tasks.home.screens import (BACK, BACK_GREEN, BACK_KEY, CLOSE, EXPECTED, HOME_TAB, HOME_TAB_SCREENS,
                                       HOME_TAB_UNSELECTED_ANCHOR, LOGIN_SKIP, REDLINES, TOUR_RESULT_CONTINUE)
from maaura.vision.common_screens import (COMMON_APP_UPDATE, COMMON_DATA_DOWNLOAD, COMMON_DATE_CHANGED,
                                          COMMON_GACHA, COMMON_HOME, COMMON_MAINTENANCE, continue_career_cancel)
from maaura.vision.maintenance import (DATE_ACTIONS, detect_maintenance_or_update, find_dialog_action_button,
                                       is_date_changed_text, is_title_screen, unsafe_download)
from maaura.vision.ocr import OcrItem
from maaura.vision.redline import (DANGER_Y_MAX, DANGER_Y_MIN, GEM_SPEND_VERBS, RedlineViolationError,
                                   check_gem_screen, check_spend_guard)


def _refresh(ctx, frame, *, sleep_fn=time.sleep):
    # 刚回主页时任务横幅可能遮住顶栏，不能用旧帧推断新帧仍是主页。
    for attempt in range(4):
        if attempt:
            ctx.check_cancelled()
            sleep_fn(.4)
            frame = ctx.engine.capture(tag='home.resources')
            hit = ctx.engine.match(frame, (COMMON_HOME,), redline_specs=REDLINES)
            if hit and hit.is_redline:
                return TaskStatus.BLOCKED_REDLINE, f'{hit.screen_id}：停手询问用户'
            if not hit or hit.screen_id != COMMON_HOME.screen_id:
                return None
        tp, rp = ctx.engine.read_tp(frame), ctx.engine.read_rp(frame)
        if tp is not None and rp is not None:
            break
    now = now_local()
    if tp is not None:
        ctx.ledger.observe_tp(tp[0], maximum=tp[1], now=now)
    if rp is not None:
        ctx.ledger.observe_rp(rp[0], maximum=rp[1], now=now)
    pair = ctx.engine.read_gold_gems(frame)
    if isinstance(pair, tuple) and len(pair) == 2 and all(type(x) is int for x in pair):
        ctx.ledger.observe_assets(gold=pair[0], gems=pair[1])
    return TaskStatus.SUCCESS, '已回主页'


DESKTOP = ('游戏中心', '遊戲中心', '每日新发现', '每日新發現', '系统应用', '系統應用', '应用商店', '應用商店')


def _unique(items, label, left, top, right, bottom):
    return sum(i.text == label and i.score >= .9 and left <= x+w/2 <= right and top <= y+h/2 <= bottom
               for i in items for x, y, w, h in [i.box]) == 1


def _race_tab(ctx, frame, items):
    return (_unique(items, '競賽', 30, 155, 160, 215) and _unique(items, '隊伍競技場', 80, 850, 340, 965)
            and _home_tab_ready(ctx, frame, items))


def _challenge_hub(ctx, frame, items):
    return (_unique(items, '每日挑戰內容', 260, 740, 540, 815)
            and _unique(items, '每日競賽', 90, 950, 340, 1040)
            and _unique(items, '每日傳奇競賽', 370, 950, 640, 1040)
            and _home_tab_ready(ctx, frame, items))


def _story_tab(ctx, frame, items):
    titles = [i for i in items if i.box[1] < 220 and i.text.lstrip('↺↻⟳⟲ ') == '故事']
    return (len(titles) == 1 and _unique(titles, titles[0].text, 30, 150, 160, 220)
            and _unique(items, '主線故事', 100, 860, 320, 970)
            and _home_tab_ready(ctx, frame, items))


def _read_roi(ctx, frame, roi):
    return ctx.engine.ocr_roi(frame, roi, only_rec=True)


HOME_TAB_ICON = ScreenSpec('home.tab_unselected', (HOME_TAB_UNSELECTED_ANCHOR,))


def _home_tab_ready(ctx, frame, items):
    if _unique(items, '主頁面', 315, 1225, 395, 1275):
        return True
    # 全屏检测会把底栏图标混入字框；只在原位唯一低分同文时复核，不降高危带阈值。
    labels = [i for i in items if i.text in ('主頁面', '主页面') and 1225 <= i.box[1] <= 1275]
    if len(labels) != 1 or not 315 <= labels[0].box[0] <= 395 or labels[0].score >= .9:
        return False
    if not ctx.engine.matcher.templates_root.joinpath(HOME_TAB_ICON.anchors[0].template).is_file():
        return False
    hit = ctx.engine.match(frame, (HOME_TAB_ICON,), redline_specs=REDLINES)
    return hit is not None and not hit.is_redline and hit.screen_id == HOME_TAB_ICON.screen_id


def _date_dialog(ctx, frame, items, text, *, localized):
    if localized:
        if unsafe_download(text) or '取消' in text:
            return '跨日弹窗安全复核未通过', 'blocked'
        point = find_dialog_action_button(ctx.engine, frame, DATE_ACTIONS)
    else:
        buttons = [i for i in items if normalize_for_match(i.text) in (*DATE_ACTIONS[:-1], '返回標題')]
        if len(buttons) != 1 or not buttons[0].score >= .90:
            return None, 'hold'
        x, y, w, h = buttons[0].box
        point = (x+w//2, y+h//2) if 0 <= x < x+w <= 720 and 0 <= y < y+h <= DANGER_Y_MIN else None
    if not point:
        return None, 'hold'
    ctx.check_cancelled()
    ctx.engine.tap(*point, asserted_screen=COMMON_DATE_CHANGED, allow_danger_band=False)
    return None, 'advance'


def _recover(ctx, frame, *, starting, localized=False):
    items = ctx.engine.fullscreen_ocr_fallback(frame, reason='home_unknown')
    ctx.check_cancelled()
    text = normalize_for_match(''.join(i.text for i in items))
    # 普通页余额不是消费；跨日确认和带关闭按钮的未知弹窗仍按严格规则复核。
    strict = localized or is_date_changed_text(text) or any(normalize_for_match(i.text) == '关闭' for i in items)
    for verdict in (check_gem_screen(text), check_spend_guard(text, strict_currency=strict)):
        if verdict.blocked:
            return verdict.reason, 'blocked'
    if localized or is_date_changed_text(text):
        return _date_dialog(ctx, frame, items, text, localized=localized)
    # 2.30.5 启动进度条仍保留版本号和版权角标，不能当成待点击的标题页。
    for action, (label, roi) in PROGRESS.items():
        if any(i.score >= .90 and i.text == label and abs(i.box[1] - roi[1]) <= 12 for i in items):
            return None, action
    if not text or any(word in text for word in ('connecting', 'loading', '下載中', '下载中')):
        return None, 'loading'
    if cancel := continue_career_cancel(frame, text, items):
        ctx.check_cancelled()
        ctx.engine.tap(*cancel, asserted_screen='home.continue_career', allow_danger_band=False)
        return None, 'advance'
    if dialog := _startup_dialog(ctx, frame, items, text):
        return dialog
    reason, action = _navigate(ctx, frame, items, text, starting)
    if action != 'hold' or not isinstance(frame, np.ndarray):
        return reason, action
    try:
        decision = ctx.navigator.probe_unknown(
            frame, items=items, asserted_prefix='home', redline_specs=REDLINES,
            allow_danger_band=False, cancel_event=ctx.cancel_event, runtime_root=ctx.runtime_root)
    except RedlineViolationError as exc:
        return str(exc), 'blocked'
    if decision.action == 'service_notice':
        if decision.service_kind in (COMMON_MAINTENANCE, COMMON_APP_UPDATE):
            return decision.reason, decision.service_kind
        # 跨日、下载、连线异常须由专用规则复核，不能用通用按钮替代。
        return None, 'hold'
    if decision.action == 'wait':
        return None, 'loading'
    if decision.action == 'dismissed':
        ctx.log(f'已清除新弹窗「{decision.matched_label}」，请补模板，样本：{decision.sample_path}')
        return None, 'advance'
    return None, 'hold'


ICON_CHARS = str.maketrans('後遊戲圖連線錯誤標題畫', '后游戏图连线错误标题画')
UNSAFE_DIALOG = (*GEM_SPEND_VERBS, '宝石', '购买', '道具', '刪除', '删除', '取消')


def _conn_error(ctx, items, text):
    if any(v in text for v in (*UNSAFE_DIALOG, '维护', '維護', '更新')):
        return None, 'hold'
    return _dialog_action(ctx, items, ('连线错误', 320, 390, 400, 435), ('返回游戏标题画面', '返回标题画面'),
                          (550, 730), ('返回标题', 310, 790, 410, 875), 'home.conn_error', 'advance')


def _dialog_action(ctx, items, title, hints, rows, button, screen, action):
    labels = [OcrItem(normalize_for_match(i.text).translate(ICON_CHARS), i.score, i.box) for i in items]
    buttons = [i for i in labels if i.text == button[0]]
    if not (_unique(labels, *title) and len(buttons) == 1 and _unique(buttons, *button)
            and any(i.score >= .9 and rows[0] <= i.box[1] <= rows[1] and any(h in i.text for h in hints) for i in labels)):
        return None, 'hold'
    x, y, w, h = buttons[0].box
    if not (0 <= x < x+w <= 720 and 0 <= y < y+h <= DANGER_Y_MIN):
        return None, 'hold'
    ctx.engine.tap(x+w//2, y+h//2, asserted_screen=screen, allow_danger_band=False)
    return None, action


ARENA_RETRY = ('再次參賽', '再次参賽', '再次参赛')
ARENA_RESULTS = ('所有競賽結果', '分數資訊')


def _arena_exit(ctx, frame, items, text):
    if (any(w in text for w in (*UNSAFE_DIALOG, '消費', '消费', '支付', '确认', '确定', '放棄', '放弃', '转籍'))
            or sum(i.text == '隊伍競技場' and i.score >= .90 and 0 <= i.box[1] <= 110 for i in items) != 1
            or not any(_unique(items, title, 0, 110, 720, 1090) for title in ARENA_RESULTS)
            or sum(i.text in ARENA_RETRY and i.score >= .80 and 0 <= i.box[0] <= 360
                   and 1120 <= i.box[1] <= 1265 for i in items) != 1):
        return None, 'hold'
    # 左键会再次参赛，右键底缘须独立验色；无符号减法会把偏红按钮误判为绿色。
    b, g, r = frame[1202:1236, 400:645, :3].astype(np.int16).transpose(2, 0, 1)
    if ((g > 150) & (g-r > 30) & (g-b > 30)).mean() <= .55:
        return None, 'hold'
    labels = ('繼續', '继续')
    buttons = [i for i in items if i.text in labels and i.score >= .90]
    if buttons:
        if len(buttons) != 1 or not _unique(buttons, buttons[0].text, 386, 1150, 653, 1237):
            return None, 'hold'
    else:
        # 实图白字始于 y=1184，过高的裁框会截断下半字形。
        local = _read_roi(ctx, frame, (460, 1174, 120, 56))
        if len(local) != 1 or local[0].text not in labels or not local[0].score >= .90:
            return None, 'hold'
    ctx.check_cancelled()
    ctx.engine.tap(573, 1179, asserted_screen='home.arena_done_continue', allow_danger_band=True)
    return None, 'advance'


def _left_exit(ctx, frame, items, text):
    unsafe = ('宝石', '有偿', '抽卡', '转蛋', '彩虹结晶', '恢复', '回复')
    if (any(word in text for word in unsafe) or not isinstance(frame, np.ndarray)
            or frame.ndim != 3 or frame.shape[:2] != (1280, 720) or frame.shape[2] < 3):
        return None, 'hold'
    if any(i.text in (*ARENA_RETRY, *ARENA_RESULTS) for i in items):
        return _arena_exit(ctx, frame, items, text)
    if '每日竞赛券' in text:
        if (_unique(items, '購買每日競賽券', 240, 385, 480, 445)
                and any(i.score >= .9 and '每日竞赛券不足' in normalize_for_match(i.text)
                        and 560 <= i.box[1] <= 660 for i in items)
                and _unique(items, '取消', 150, 805, 250, 860)
                and (frame[800:860, 80:320, :3].min(axis=2) > 215).mean() > .70):
            ctx.engine.tap(200, 832, asserted_screen='home.daily_ticket_cancel', allow_danger_band=False)
            return None, 'advance'
        return None, 'hold'
    # 巡演完成页禁用系统返回，右侧再次巡演只能用作定位锚点。
    if ('购买' in text or '消耗' in text
            or sum(i.text.rstrip('!！') == '巡演完成' and i.score >= .9
                   and 200 <= x+w/2 <= 520 and 50 <= y+h/2 <= 160
                   for i in items for x, y, w, h in [i.box]) != 1):
        return None, 'hold'
    if ('再次巡演' not in text and '全國巡演首頁' not in ''.join(i.text for i in items)
            and all(any(i.score >= .9 and label in i.text for i in items) for label in ('獲得道具', '親密度'))
            and _unique(items, '繼續', 310, 1152, 410, 1202)):
        b, g, r = frame[1152:1202, 250:470, :3].astype(np.int16).transpose(2, 0, 1)
        if ((g > 160) & (g-r > 30) & (g-b > 30)).mean() > .70:
            ctx.check_cancelled()
            ctx.engine.tap(360, 1177, asserted_screen=TOUR_RESULT_CONTINUE.screen_id, allow_danger_band=True)
            return None, 'advance'
    if (_unique(items, '全國巡演首頁', 80, 1140, 320, 1210)
            and _unique(items, '再次巡演', 400, 1140, 620, 1210)
            and (frame[1140:1205, 80:330, :3].min(axis=2) > 215).mean() > .60):
        ctx.engine.tap(202, 1175, asserted_screen='home.tour_result_exit', allow_danger_band=True)
        return None, 'advance'
    return None, 'hold'


def _startup_dialog(ctx, frame, items, text):
    # 培育确认含消耗动词，缺锚时不能退回通用导航，更不能点右侧扣费钮。
    starts = ('开始培育', '开始自主训练培育')
    if '最後确认' in text or any(label in text for label in starts):
        if (any(word in text for word in ('宝石', '抽卡', '转蛋', '彩虹结晶', '恢复', '回复', '道具', '购买'))
                or not _unique(items, '最後確認', 310, 40, 410, 90)
                or not _unique(items, '取消', 160, 1150, 240, 1205)
                or not any(i.score >= .9 and i.box[0] >= 350 and 1145 <= i.box[1] <= 1210
                           and any(label in normalize_for_match(i.text) for label in starts) for i in items)):
            return None, 'hold'
        ctx.engine.tap(200, 1180, asserted_screen='home.train_confirm_cancel', allow_danger_band=True)
        return None, 'advance'
    if '连线错误' in text.translate(ICON_CHARS):
        return _conn_error(ctx, items, text)
    if (allowed := login_reward_allowed(items, text)) is not None:
        if not allowed:
            return None, 'hold'
        ctx.engine.tap(360, 640, asserted_screen='home.login_reward', allow_danger_band=False)
        return None, 'advance'
    if (any(i.text in (*ARENA_RETRY, *ARENA_RESULTS) for i in items)
            or any(label in text for label in ('购买每日竞赛券', '每日竞赛券不足', '巡演完成', '再次巡演'))):
        return _left_exit(ctx, frame, items, text)
    # 2.30.5 登录促销含购买动词，只允许三锚同帧确认后取消，不能放宽通用购买拦截。
    if (_unique(items, '可購買高級通行證', 340, 400, 380, 430)
            and _unique(items, '取消', 185, 815, 215, 850)
            and _unique(items, '購買', 500, 815, 535, 850)):
        ctx.engine.tap(200, 832, asserted_screen='home.pass_cancel', allow_danger_band=False)
        return None, 'advance'
    # 空白公告的关闭键位于危险带，不能复用通用关闭按钮规则。
    if (len(items) == 2 and _unique(items, '公告', 345, 50, 375, 80)
            and _unique(items, '關閉', 345, 1170, 375, 1195)):
        ctx.engine.tap(360, 1181, asserted_screen='home.blank_notice', allow_danger_band=True)
        return None, 'advance'
    if (_unique(items, '禮物盒', 330, 50, 390, 80)
            and _unique(items, '領取紀錄', 500, 120, 560, 150)
            and _unique(items, '關閉', 180, 1165, 225, 1200)):
        ctx.engine.tap(201, 1181, asserted_screen='home.gift_box_close', allow_danger_band=True)
        return None, 'advance'
    if '更换app图示' in text.translate(ICON_CHARS) or '确认更换后将关闭游戏' in text.translate(ICON_CHARS):
        if any(v in text for v in UNSAFE_DIALOG):
            return None, 'hold'
        return _dialog_action(ctx, items, ('更换app图示', 340, 315, 380, 345), ('确认更换后将关闭游戏',),
                              (825, 845), ('确认', 345, 900, 375, 935), 'home.icon_change', 'icon_change')


def _navigate(ctx, frame, items, text, starting):
    if any(v in text for v in GEM_SPEND_VERBS):
        return None, 'hold'
    if any(word in text for word in DESKTOP):
        return None, 'desktop'
    if point := login_close_point(items, text):
        ctx.engine.tap(*point, asserted_screen='home.close_ocr', allow_danger_band=False)
        return None, 'advance'
    labels = {normalize_for_match(i.text) for i in items}
    if labels & {'关闭', 'skip'}:
        return None, 'hold'
    # 两种确认同时存在，不能让通用规则选中其中一个。
    if labels == {'确定', '确认'}:
        if not starting:
            ctx.engine.press_key(BACK_KEY)
        return None, 'loading'
    if is_title_screen(items, text):
        ctx.engine.tap(360, 640, asserted_screen='home.title_screen', allow_danger_band=False)
        return None, 'advance'
    # 一级页系统返回键无效，只有标题、入口与底栏同帧定位才允许切页。
    if not any(w in text for w in ('确定', '确认', '取消')):
        if _race_tab(ctx, frame, items):
            screen = 'home.race_tab'
        elif _challenge_hub(ctx, frame, items):
            screen = 'home.challenge_hub'
        else:
            screen = 'home.story_tab' if _story_tab(ctx, frame, items) else None
        if screen:
            ctx.engine.tap(*HOME_TAB, asserted_screen=screen, allow_danger_band=True)
            return None, 'advance'
    return None, 'hold'


def _expected(ctx):
    # 旧版资源包缺登录奖励图标，不能因此阻断后面的主页匹配，也不能改靠坐标盲点。
    template = LOGIN_SKIP.anchors[0].template
    root = ctx.engine.matcher.templates_root
    expected = EXPECTED
    anchor = BACK.anchors[0]
    if not root.joinpath(anchor.alternates[0]).is_file():
        legacy = replace(BACK, anchors=(replace(anchor, alternates=(), color_tolerance=None),))
        expected = tuple(legacy if spec == BACK else spec for spec in expected)
    if not root.joinpath(template).is_file():
        ctx.log(f'缺少 {template}，本轮禁用登录奖励图标跳过')
        expected = tuple(spec for spec in expected if spec != LOGIN_SKIP)
    for spec in (*HOME_TAB_SCREENS, BACK_GREEN, TOUR_RESULT_CONTINUE):
        if all(root.joinpath(a.template).is_file() for a in spec.anchors):
            expected += (spec,)
    return expected


def _finish(ctx, started, status, reason):
    if status != TaskStatus.SUCCESS:
        try:
            ctx.engine.dump_failure_frames(f'home_{status.value}', runtime_root=ctx.runtime_root)
        except OSError as exc:
            ctx.log(f'转储失败：{exc}')
    perf = ctx.navigator.snapshot_perf(started)
    ctx.log(perf.format_line(ctx.task_id))
    return ctx.make_result(status, reason, perf=perf)


def _known(ctx, frame, hit, escaping, sleep_fn):
    sid = hit.screen_id
    if sid == COMMON_GACHA.screen_id:
        if not escaping:
            ctx.engine.press_key(BACK_KEY)
    elif sid == COMMON_HOME.screen_id:
        if ctx.settings['sync_resources']:
            return _refresh(ctx, frame, sleep_fn=sleep_fn)
        return TaskStatus.SUCCESS, '已回主页'
    elif sid == TOUR_RESULT_CONTINUE.screen_id:
        ctx.engine.tap(360, 1177, asserted_screen=sid, allow_danger_band=True)
    elif any(sid == spec.screen_id for spec in HOME_TAB_SCREENS):
        ctx.engine.tap(*HOME_TAB, asserted_screen=sid, allow_danger_band=True)
    elif sid in (CLOSE.screen_id, BACK.screen_id, BACK_GREEN.screen_id, LOGIN_SKIP.screen_id):
        x, y, w, h = hit.matched_roi
        cy = y + h // 2
        ctx.engine.tap(x + w // 2, cy, asserted_screen=sid, allow_danger_band=DANGER_Y_MIN <= cy <= DANGER_Y_MAX)
    else:
        return TaskStatus.BLOCKED_REDLINE, f'{sid}：停手询问用户'


def _wait_data_download(ctx, start_frame, sleep_fn, monotonic_fn, timeout_s=600.0):
    expected = tuple(s for s in _expected(ctx) if s in (COMMON_HOME, LOGIN_SKIP, CLOSE))
    try:
        return wait_data_download(ctx.engine, start_frame, expected, REDLINES, ctx.check_cancelled,
                                  sleep_fn, monotonic_fn, timeout_s)
    except RedlineViolationError as exc:
        return start_frame, TaskResult(TaskStatus.BLOCKED_REDLINE, str(exc))


PROGRESS = {'startup': ('遊戲啟動中', (234, 1125, 122, 36)),
            'downloading': ('資料下載中', (27, 1077, 132, 36))}


def _wait_progress(ctx, action, sleep_fn, monotonic_fn):
    label, roi = PROGRESS[action]
    deadline = monotonic_fn() + (600 if action == 'downloading' else 180)
    while monotonic_fn() < deadline:
        for _ in range(8):
            ctx.check_cancelled()
            sleep_fn(.25)
        frame = ctx.engine.capture(tag=action)
        if hit := ctx.engine.match(frame, (COMMON_HOME,), redline_specs=REDLINES):
            if hit.is_redline:
                return TaskStatus.BLOCKED_REDLINE, f'{hit.screen_id}：停手询问用户'
            return _known(ctx, frame, hit, False, sleep_fn)
        # 下载确认框会模糊底部进度字；此时交回主循环重新验屏，不复用旧帧。
        items = _read_roi(ctx, frame, roi)
        if not any(i.text == label and i.score >= .90 for i in items):
            return None
    return TaskStatus.MAINTENANCE, f'{label}等待超时，保留现场稍后复查'


def _should_restart(ctx, stagnant, escaping, restarted, action):
    return (stagnant >= 12 and not (escaping or restarted) and action != 'desktop'
            and ctx.settings['auto_restart_on_stuck'])


def _recover_unknown(ctx, frame, starting, sleep_fn, monotonic_fn):
    reason, action = _recover(ctx, frame, starting=starting)
    if action == COMMON_MAINTENANCE:
        return action, (TaskStatus.MAINTENANCE, '官服维护中')
    if action == COMMON_APP_UPDATE:
        return action, (TaskStatus.APP_UPDATE_REQUIRED, '检测到客户端强制更新，请手动安装新版本后恢复挂机')
    if reason:
        return action, (TaskStatus.BLOCKED_REDLINE, reason)
    if action == 'icon_change':
        # Android 切换 ActivityAlias 后异步关闭游戏，避免在旧窗口重复确认。
        for _ in range(10):
            ctx.check_cancelled()
            sleep_fn(.25)
    if action in PROGRESS:
        return action, _wait_progress(ctx, action, sleep_fn, monotonic_fn)
    return action, None


def _update(ctx, frame, tried, sleep_fn, monotonic_fn):
    if tried or not ctx.settings['auto_official_apk_update']:
        return '检测到客户端强制更新，请手动安装新版本后恢复挂机'
    outcome = perform_official_apk_update(ctx.engine, frame, runtime_root=ctx.runtime_root,
                                          check_cancelled=ctx.check_cancelled, log_fn=ctx.log,
                                          sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)
    return None if outcome.ok else outcome.reason


def _service_notice(ctx, notice, frame, action, tried, sleep_fn, monotonic_fn):
    if notice == COMMON_MAINTENANCE:
        return action, (TaskStatus.MAINTENANCE, '官服维护中')
    if notice == COMMON_APP_UPDATE:
        reason = _update(ctx, frame, tried, sleep_fn, monotonic_fn)
        return action, (TaskStatus.APP_UPDATE_REQUIRED, reason) if reason else None
    if action != COMMON_DATE_CHANGED:
        reason, step = _recover(ctx, frame, starting=True, localized=True)
        if reason:
            return action, (TaskStatus.BLOCKED_REDLINE, reason)
        if step == 'advance':
            action = COMMON_DATE_CHANGED
    return action, None


def run_home(ctx: TaskContext, *, sleep_fn=time.sleep, monotonic_fn=time.monotonic) -> TaskResult:
    engine, nav = ctx.engine, ctx.navigator
    started, expected = nav.reset_perf(), _expected(ctx)
    unknown = stagnant = landscape = 0
    action = None
    inspected = loading = escaping = launched = restarted = apk_update_tried = False
    for _ in range(ctx.settings['max_steps']):
        ctx.check_cancelled()
        nav.record_step()
        frame = engine.capture(tag='home')
        if isinstance(frame, np.ndarray) and frame.ndim >= 2 and frame.shape[1] > frame.shape[0]:
            landscape += 1
            inspected, stagnant, unknown = False, 0, 0
            if landscape < 3:
                sleep_fn(.8)
                continue
            if restarted or not ctx.settings['auto_restart_on_stuck']:
                return _finish(ctx, started, TaskStatus.FAILED, '持续横屏，无法识别竖屏主页')
            restart_game_app(engine, sleep_fn=sleep_fn)
            restarted = launched = loading = True
            landscape, action = 0, None
            continue
        landscape = 0
        hit = engine.match(frame, expected, redline_specs=REDLINES)
        ctx.check_cancelled()
        if hit is None:
            if not unknown:
                since = monotonic_fn()
            unknown += 1
            # 只累计与已过 L3 安全检查的帧完全相同的连续帧，桌面由自动拉起开关管理。
            unchanged = inspected and np.array_equal(frame, last)
            stagnant = stagnant + 1 if unchanged else 0
            if _should_restart(ctx, stagnant, escaping, restarted, action):
                restart_game_app(engine, sleep_fn=sleep_fn)
                restarted = launched = loading = True
                inspected, stagnant, unknown = False, 0, 0
            elif not unchanged and nav.should_trigger_l3(unknown, monotonic_fn() - since):
                notice = detect_maintenance_or_update(engine, frame)
                if notice in (COMMON_MAINTENANCE, COMMON_APP_UPDATE, COMMON_DATE_CHANGED):
                    action, result = _service_notice(ctx, notice, frame, action, apk_update_tried, sleep_fn, monotonic_fn)
                    if result:
                        return _finish(ctx, started, *result)
                    apk_update_tried |= notice == COMMON_APP_UPDATE
                    inspected, stagnant, unknown, loading = False, 0, 0, True
                    continue
                if notice == COMMON_DATA_DOWNLOAD:
                    frame, outcome = _wait_data_download(ctx, frame, sleep_fn, monotonic_fn)
                    if outcome:
                        return _finish(ctx, started, outcome.status, outcome.reason)
                    inspected, stagnant, unknown = False, 0, 0
                    hit = engine.match(frame, expected, redline_specs=REDLINES)
                    ctx.check_cancelled()
                else:
                    inspected, last, unknown = True, frame, 0
                    action, result = _recover_unknown(ctx, frame, loading or launched, sleep_fn, monotonic_fn)
                    if result:
                        return _finish(ctx, started, *result)
                    if action == 'icon_change':
                        launched = loading = inspected = False
                        stagnant = unknown = 0
                        continue
                    if action in PROGRESS:
                        inspected, stagnant, unknown = False, 0, 0
                    loading = action in ('desktop', 'loading', 'advance', *PROGRESS)
                    if action == 'desktop' and ctx.settings['auto_launch'] and not launched:
                        launch_game_app(engine, sleep_fn=sleep_fn)
                        launched, inspected = True, False
        if hit is not None:
            unknown = stagnant = 0
            inspected = loading = False
            if result := _known(ctx, frame, hit, escaping, sleep_fn):
                return _finish(ctx, started, *result)
            escaping |= hit.screen_id == COMMON_GACHA.screen_id
        sleep_fn(.4 if loading else .15)
    status, reason = (TaskStatus.BLOCKED_REDLINE, '转蛋脱离未确认') if escaping else (TaskStatus.FAILED, '回主页超过最大步数')
    return _finish(ctx, started, status, reason)
