import re
from dataclasses import replace
from datetime import timedelta
from time import monotonic, sleep

from maaura.core.clock import now_local
from maaura.core.text_norm import normalize_for_match, parse_int, parse_ratio
from maaura.tasks._base import TaskResult, TaskStatus as Status
from maaura.tasks.train import TrainPlugin, guards as g, screens as s
from maaura.tasks.train.guards import (is_hall_of_fame_limit_dialog, is_rental_auto_select_dialog,
                                      parse_panel_remaining, parse_tp_cost_line)
from maaura.tasks.train.scenarios import LATEST_SCENARIO_ID, choose_carousel_direction, matches_scenario as _matches_scenario
from maaura.tasks.train.skill_buy import buy_skills, resolve_evolutions
from maaura.vision.common_screens import COMMON_HOME
from maaura.vision.matcher import color_ratio_in_roi, frame_diff_score
from maaura.tasks.train.hall_retire import handle_limit
from maaura.vision.redline import RedlineViolationError


def _button(items, label, *, wait_missing=False):
    target = normalize_for_match(label).rstrip('!！')
    boxes = [i.box for i in items if normalize_for_match(i.text).rstrip('!！') == target]
    if not boxes and wait_missing:
        return None
    if len(boxes) != 1:
        raise s.Review(f'{label} 按钮不唯一')
    x, y, w, h = boxes[0]
    return x + w // 2, y + h // 2


def _balance(ctx):
    now = now_local()
    if not ctx.ledger.has_enough_tp(ctx.settings['tp_cost'], now=now):
        return TaskResult(Status.SKIPPED, '账本 TP 不足或未观测', now + timedelta(minutes=5))


def _panel(ctx, frame, spent=0):
    rem = parse_panel_remaining(ctx.engine.ocr_roi_text(frame, s.REMAINING))
    if rem is None:
        raise s.Review('面板剩余时间不可读')
    if rem > 0:
        return TaskResult(Status.WAITING, '自主训练中', now_local() + timedelta(seconds=rem + 15), spent_tp=spent)
    s.tap(ctx, s.TRAIN_PANEL, (517, 832))
    # 跨日恢复可能跳过履历，直接进入评价或因子页。
    expected = (s.TRAIN_HISTORY, s.TRAIN_END, s.TRAIN_RANK)
    deadline = monotonic() + 35
    while monotonic() < deadline:
        frame, spec = s.observe(ctx, expected)
        if spec in expected:
            return replace(_settle(ctx, spec, frame), spent_tp=spent)
        header, _ = s.read(ctx, frame, (0, 0, 720, 210))
        text, _ = s.read(ctx, frame, (45, 270, 630, 650))
        if (res := _resume_settlement(ctx, frame, header, text)) is not None:
            return replace(res, spent_tp=spent)
        sleep(.15)
    raise s.Review("未确认 ['train.history']")


def _gain(items, labels):
    # 累计粉丝常显示为总人数（+本次人数），不能把累计数记为增量。
    for n, i in enumerate(items):
        text = normalize_for_match(i.text)
        label = re.search(labels, text)
        if not label:
            continue
        tail = text[label.end():].lstrip(':')
        for j in items[n+1:n+3]:
            if not -20 <= j.box[1]-i.box[1] < 150 or tail not in ('', '+'):
                break
            tail += normalize_for_match(j.text)
        delta = re.fullmatch(r'[\d,]+人\(\+([\d,]+)人?\)', tail)
        if delta:
            tail = delta[1]
        elif '累計' in text or '累计' in text or not re.fullmatch(r'\+?[\d,]+人?', tail):
            continue
        if value := parse_int(tail):
            return value
    return None


def _enter_skills(ctx, frame):
    # 履历切场时标题先于底部按钮出现；旧落点压在 Pt 数字下缘，可能吞点。
    deadline = monotonic() + 8
    spec = s.TRAIN_END
    attempts = 0
    retry_at = 0
    while monotonic() < deadline:
        if attempts < 3 and monotonic() >= retry_at and spec == s.TRAIN_END and s.is_end_skill_btn_ready(frame):
            s.tap(ctx, spec, (207, 1063))
            attempts += 1
            started = monotonic()
            retry_at, deadline = started + 2.5, started + 3
        else:
            sleep(.15)
        frame, spec = s.observe(ctx, (s.SKILL_PAGE, s.TRAIN_END))
        if spec == s.SKILL_PAGE:
            return frame
        if attempts and spec is None:
            # 一旦离开结束页，只等加载完成，不能在切页残影上补拍。
            return s.wait(ctx, (s.SKILL_PAGE,), timeout=8)[0]
    if attempts:
        raise s.Review("未确认 ['train.skill_page']")
    raise s.Review('培育结束确认页技能按钮未就绪')


def _settle(ctx, spec, frame=None):
    fans = exp = remaining_pt = None
    if spec == s.TRAIN_HISTORY:
        s.tap(ctx, spec, (360, 1178))
        frame, spec = s.wait(ctx, (s.TRAIN_END,))
    if spec == s.TRAIN_END:
        if ctx.settings['buy_skills']:
            remaining_pt = buy_skills(ctx, _enter_skills(ctx, frame))
        s.tap(ctx, spec, (510, 1100))
        s.wait(ctx, word='結束', roi=(405, 730, 230, 110))
        s.tap(ctx, 'train.end_dialog', (527, 783))
    if spec in (s.TRAIN_END, s.TRAIN_AWAKEN, s.TRAIN_EVO):
        frame, spec = resolve_evolutions(ctx)
    score = None
    sent = set()
    factor_confirm_at = None
    # 无人岛评价、因子和分段报酬实测合计超过 40 帧；仅明确推进后重置空转预算。
    idle = 0
    for step in range(60):
        if spec == COMMON_HOME:
            return TaskResult(Status.SUCCESS, '育成结算完成', payload={
                'score': score, 'fans': fans, 'exp': exp, 'remaining_skill_pt': remaining_pt})
        if idle >= 25 or step == 59:
            break
        idle += 1
        text, items = s.settlement(ctx, frame)
        s.reject_destructive(text)
        fans = fans or _gain(items, r'(?:新增|获得)粉[絲丝]数?|粉[絲丝]数')
        exp = exp or _gain(items, r'exp|(?:获得|玩家|支援卡)[經经][驗验]值?|[經经][驗验]值')
        if score is None:
            score = s.settlement_score(ctx, frame, spec, text, items)
        # 确认淡出时可能只剩左键费用，不能依赖两个按钮文字都被识别。
        if factor_confirm_at is not None and _factor_afterimage(text, items):
            if monotonic() - factor_confirm_at >= 4.0:
                raise s.Review('疑似再次获得因子，停止结算')
            sleep(.25)
            frame, spec = s.observe(ctx, (s.TRAIN_RANK, COMMON_HOME))
            continue
        if (action := _result_action(spec, text, items)) and action[0] not in sent:
            s.tap(ctx, *action)
            if action[0] == 'train.factor_confirm':
                factor_confirm_at = monotonic()
            idle = 0
            if action[0] in ('train.factor', 'train.factor_confirm'):
                sent.add(action[0])
        elif (not action and idle >= 3 and text and not s.protected_page(text)
              and ('train.factor' not in sent or factor_confirm_at is not None)):
            outcome = s.fallback_dismiss(ctx, frame, reason='train_settle_unknown')
            if outcome == 'tapped':
                idle = 0
            elif outcome == 'wait':
                idle -= 1
        elif not text:
            idle -= 1
        sleep(.2)
        frame, spec = s.observe(ctx, (s.TRAIN_RANK, COMMON_HOME))
    raise s.Review('结算未回到主页')


def _factor_ready(items):
    def has(labels, left, right, top, bottom):
        return any(i.score >= .9 and i.text in labels and left <= i.box[0] < right
                   and top <= i.box[1] < bottom for i in items)
    return (has(('因子獲得',), 140, 270, 0, 100)
            and has(('再次獲得因子', '再次獲得'), 70, 230, 1130, 1190)
            and has(('確定因子', '確定'), 417, 544, 1140, 1195))


def _is_event_complete(text):
    return bool(re.search(r'达成[報报]酬[制製]霸', text) and re.search(r'已获得所有活动个人[報报]酬', text)
                and not any(t in text for t in ('消耗', '购买', '宝石', '取消', 'tp')))


def _left_fee(i):
    return (70 <= i.box[0] and i.box[0]+i.box[2] <= 342 and 1178 <= i.box[1] < 1215
            and normalize_for_match(i.text) in ('tp消耗30', 'tp消耗0'))


def _factor_afterimage(text, items):
    if '确定要' in text:
        return False
    if '因子' not in text and '再次获得' not in text and not any(map(_left_fee, items)):
        return False
    return not _other_cost(items)


def _other_cost(items):
    other = normalize_for_match(''.join(i.text for i in items if not _left_fee(i)))
    return any(t in other for t in ('tp', '消耗', '使用', '花费'))


def _result_action(spec, text, items):
    # 因子左键会额外扣 TP，二次确认还可能透出底页标题。
    if _factor_ready(items) and '确定要' not in text and not _other_cost(items):
        return 'train.factor', (512, 1178)
    if '确定要再次获得' in text or ('tp' in text and any(t in text for t in ('消耗', '使用', '花费'))):
        raise s.Review('疑似再次获得因子，停止结算')
    if '确定要获得此因子' in text:
        if not any(t in text for t in ('消耗', '再次获得此因子', 'tp')):
            if '确认获得因子' in text:
                if not (any(i.score >= .9 and i.text == '確認獲得因子' and 0 <= i.box[1] < 120 for i in items)
                        and any(i.box[1] >= 1000 and re.search('确定[後后]将[無无]法再次', normalize_for_match(i.text)) for i in items)):
                    return None
                btns = [i for i in items if i.score >= .9 and i.text == '確定'
                        and 440 <= i.box[0] < 550 and 1140 <= i.box[1] < 1200]
                # 淡入时正文先出现，空候选等下一帧，重复候选仍由 _button 拒绝。
                return ('train.factor_confirm', _button(btns, '確定')) if btns else None
            if any(i.score >= .9 and i.text == '確認' and 410 <= i.box[0] < 560 and
                   740 <= i.box[1] < 805 for i in items):
                return 'train.factor_confirm', (527, 783)
            return None
        raise s.Review('因子确认疑似扣费')
    footer = [i for i in items if i.score >= .9 and i.box[1] >= 925]
    if ('再次培育' in text or '培育结束' in text) and not any(t in text for t in ('前往主頁面', '前往主页面')):
        return None
    if any(t in text for t in ('前往主頁面', '前往主页面', '再次培育', '开放赛馬娘故事', '培育结束')) or _is_event_complete(text):
        home = ('前往主頁面', '前往主页面')
        labels = home if any(t in text for t in home) else ('关闭',)
        targets = [i for i in items if i.score >= .9 and i.box[1] >= 700
                   and (labels == home or i.box[1] < 1060) and normalize_for_match(i.text).rstrip('!！') in labels]
        pos = _button(targets, targets[0].text) if len(targets) == 1 else None
        return ('train.finished', pos) if pos is not None else None
    if '因子获得' in text:
        return None
    if '再次获得' in text:
        return None
    if spec or s.is_grade(items) or any(t in text for t in ('詳情', '详情', '历代', '获得', '報酬', '报酬', '已領取', '已领取', '新增粉絲', 'rank')):
        targets = [i for i in footer if normalize_for_match(i.text) in ('继续', '下一步', 'ok', '关闭')]
        if len(targets) == 1 and 240 <= targets[0].box[0] + targets[0].box[2] // 2 <= 480:
            return 'train.result', _button(targets, targets[0].text)
        if not targets and spec == s.TRAIN_RANK:
            return spec, (362, 1175)


def _running(ctx, frame, *, menu=False):
    top, header = s.read(ctx, frame, (0, 0, 720, 320))
    if '最后确认' in top.replace('後', '后'):
        return (), ()
    # URA 的倒计时与训练状态都在底栏；中部是动态演出，只有打开菜单才需搜按钮。
    if not menu and any(i.score >= .9 and normalize_for_match(i.text) == '自主训练培育' for i in header):
        footer, buttons = s.read(ctx, frame, (35, 925, 650, 320))
        if ('开始自主训练培育' not in footer and '自主训练中' in footer
                and any(i.score >= .9 and '剩余时间' in normalize_for_match(i.text) for i in buttons)):
            return (top, footer), (*header, *buttons)
        return (), ()
    middle, items = s.read(ctx, frame, (90, 320, 540, 605))
    text = top + middle
    running = any(i.score >= .90 and any(w in normalize_for_match(i.text) for w in ('自主训练中', '剩余时间'))
                  for i in (*header, *items))
    if not running and not menu:
        return (), ()
    footer, buttons = s.read(ctx, frame, (35, 925, 650, 320))
    if '最后确认' in text.replace('後', '后') or '开始自主训练培育' in text + footer:
        return (), ()
    return ((top, middle) if running else ()), (*header, *items, *buttons)


def _menu_home_button(items) -> tuple[int, int] | None:
    # 右侧是「放棄」，即使误读成主页也不能让识别框跨过中线。
    home = [i for i in items if i.score >= .90 and i.box[0] + i.box[2] <= 360
            and normalize_for_match(i.text) == '前往主頁面']
    return _button(home, '前往主頁面') if len(home) == 1 else None


def _return_home(ctx, text, items):
    home = _menu_home_button(items)
    menu_seen = any(i.score >= .90 and normalize_for_match(i.text) == '选單' for i in items)
    for point in s.MENU_ICON_POINTS:
        if home:
            break
        if not menu_seen and text:
            s.tap(ctx, 'train.auto_running', point)
        started = monotonic()
        deadline = started + 5.0
        while monotonic() < deadline:
            sleep(.20)
            frame, spec = s.observe(ctx, (COMMON_HOME,))
            if spec == COMMON_HOME:
                return True
            text, items = _running(ctx, frame, menu=True)
            home = _menu_home_button(items)
            if home:
                break
            # 淡入时标题可能先于按钮出现，后续漏识别也不能再点三横线关闭菜单。
            if not menu_seen and any(i.score >= .90 and normalize_for_match(i.text) == '选單' for i in items):
                menu_seen = True
                deadline = min(started + 6.0, max(deadline, monotonic() + 3.0))
        if home or menu_seen or not text:
            break
    if not home:
        return False
    s.tap(ctx, 'train.auto_menu', home)
    try:
        s.wait(ctx, (COMMON_HOME,), timeout=20)
    except s.Review:
        return False
    return True


def _background(ctx, text, items, payload):
    rem = next((n for n in map(parse_panel_remaining, text) if n is not None), None)
    delay = rem + 15 if rem and rem > 0 else s.DEFAULT_AUTO_TRAIN_MINUTES * 60
    # 菜单轮询中途触发红线时，异常出口也必须知道已扣 TP。
    payload['backgrounded'] = False
    if _return_home(ctx, text, items):
        payload['backgrounded'] = True
    reason = '自主训练已启动并放后台' if payload['backgrounded'] else '自主训练已启动（待人工回主页）'
    return TaskResult(Status.WAITING, reason, now_local() + timedelta(seconds=delay),
                      spent_tp=ctx.settings['tp_cost'], payload=payload)


def _confirm(ctx, frame, items, payload):
    if result := _balance(ctx):
        return result
    _, line = s.read(ctx, frame, s.TP_LINE)
    pair = parse_tp_cost_line(line, expected_cost=ctx.settings['tp_cost'])
    if pair is None:
        raise s.Review(f"不能核实扣费为 {ctx.settings['tp_cost']} TP")
    pos = _button(items, '開始自主訓練培育')
    payload.update(tp_before=pair[0], tp_after=pair[1])
    mode = ctx.settings['inherit_mode']
    has_gold_fee = '消耗金币' in normalize_for_match(''.join(i.text for i in items))
    if has_gold_fee and mode == 'auto':
        raise s.Review('未授权租借却出现消耗金币行')
    if has_gold_fee and mode == 'auto_with_rental':
        amounts = [normalize_for_match(ctx.engine.ocr_roi_text(frame, roi)) for roi in (s.GOLD_COST, s.GOLD_BALANCE)]
        if not all(re.fullmatch(r'\d{1,3}(?:,\d{3})*|\d+', v) for v in amounts):
            raise s.Review('继承金币余额不足或不能核实')
        cost, balance = (int(v.replace(',', '')) for v in amounts)
        if cost > balance:
            raise s.Review('继承金币余额不足或不能核实')
    if ctx.settings['dry_run']:
        payload.setdefault('inherit_applied', 'keep')
        payload.setdefault('support_deck_selected', 0)
        payload.setdefault('schedule_applied', 'skip' if ctx.settings['schedule_mode'] == 'skip' else None)
        return TaskResult(Status.SKIPPED, 'dry_run 拦截：到达扣 TP 确认前已停手', payload=payload)
    if ctx.settings['enabled'] is not True or not (TrainPlugin.verified is True or ctx.allow_unverified is True):
        return TaskResult(Status.SKIPPED, '未验收或未启用，禁止扣费')
    # 进入独立只读等待态，不再分派开局事件，超时也不重试。
    s.tap(ctx, 'train.final_confirm', pos)
    payload['confirm_clicked'] = True
    deadline = monotonic() + ctx.settings['confirm_grace_s']
    while monotonic() < deadline:
        frame, spec = s.observe(ctx, (s.TRAIN_PANEL,))
        if spec == s.TRAIN_PANEL:
            payload['panel_entered'] = True
            result = _panel(ctx, frame, spent=ctx.settings['tp_cost'])
            return replace(result, payload=payload | result.payload)
        text, items = _running(ctx, frame)
        if text:
            return _background(ctx, text, items, payload)
        sleep(.15)
    raise s.Review('确认后未核实进入自主训练（严禁重试扣 TP）')


LOADED_TITLES = ('竞赛預約完畢', '參加竞赛設定完成')
SCHEDULE_OVERLAYS = (*LOADED_TITLES, '确认載入我的赛程表', '要載入這份我的赛程表', '已載入我的赛程表')
SCENARIO_NEXT = (694, 584)
# 2.30.5 宽底栏活动角标会拉低绿钮置信度。
CONTINUE_ROI = (210, 1025, 300, 100)


class _Carousel:
    def __init__(self):
        self.turns = 0
        self.previous = None

    def select(self, ctx, frame):
        x, y, w, h = s.SCENARIO_INFO_ROI
        crop = frame[y:y+h, x:x+w]
        page = normalize_for_match(ctx.engine.ocr_roi_text(frame, s.SCENARIO_PAGE_ROI))
        if self.previous is not None:
            old_page, old_crop = self.previous
            if page == old_page and frame_diff_score(old_crop, crop) < .012:
                return False
        ratio = parse_ratio(page)
        scenario = ctx.settings['scenario']
        info = '' if scenario == LATEST_SCENARIO_ID else s.read(ctx, frame, s.SCENARIO_INFO_ROI)[0]
        if _matches_scenario(ratio, info, scenario):
            return True
        limit = max(12, ratio[1] + 2) if ratio else 12
        if self.turns >= limit:
            raise s.Review('未找到目标剧本')
        self.previous = page, crop.copy()
        self.turns += 1
        arrow = SCENARIO_NEXT if choose_carousel_direction(ratio, scenario) == 'next' else s.SCENARIO_PREV
        s.tap(ctx, 'train.scenario', arrow)
        return False


def _setup(header, text, footer, seen):
    if '培育剧本一览' in header.replace('劇', '剧').replace('覽', '览'):
        return 'scenario_list', '關閉', (200, 1130, 320, 100)
    scenario = '选择剧本' in header.replace('劇', '剧')
    if not scenario and ('', '培育') not in seen and ('scenario', '繼續') not in seen:
        return None
    if ('support', '開始培育！') in seen and '确认載入我的赛程表' in text and '要載入這份我的赛程表' in text:
        return 'schedule', '決定', (400, 770, 220, 110)
    if any(t in text for t in LOADED_TITLES) and '已載入我的赛程表' in text:
        return 'loaded', '關閉', (260, 770, 200, 105)
    if scenario:
        return 'scenario', '繼續', CONTINUE_ROI
    for name, page, previous in (('选择培育赛馬娘', 'character', 'scenario'), ('选择继承赛馬娘', 'inherit', 'character')):
        if (previous, '繼續') in seen and name in header and '继续' in footer:
            return page, '繼續', CONTINUE_ROI
    if '編組支援' in header and ('inherit', '繼續') in seen:
        return 'support', '開始培育！', (230, 1000, 270, 145)


def _at(items, label, point, radius=55):
    matches = [i for i in items if i.score >= .9 and normalize_for_match(i.text) == normalize_for_match(label)]
    if len(matches) != 1:
        return False
    x, y, w, h = matches[0].box
    return abs(x+w//2-point[0]) <= radius and abs(y+h//2-point[1]) <= 32


class _Opening:
    def __init__(self, ctx, payload):
        self.ctx, self.payload = ctx, payload
        self.inherit = ctx.settings['inherit_mode']
        self.deck = ctx.settings['support_deck']
        self.schedule = ctx.settings['schedule_mode']
        self.policy_clicked = False
        self.requested = self.accepted = self.switched = False
        self.toggles = self.turns = 0
        self.last_deck = None
        self.confirm_ready_at = None
        self.watch = s.OpeningWatch(monotonic())

    def await_final(self, frame, text, items, footer, buttons, seen):
        # 支援页后底层确认会先于赛程弹窗出现；已处理弹窗或直接恢复确认页时无需等待。
        if ('开始自主训练培育' in footer and (('support', '開始培育！') in seen or self.switched)
                and not seen.intersection({('schedule', '決定'), ('schedule', '取消'), ('loaded', '關閉')})):
            self.confirm_ready_at = self.confirm_ready_at or monotonic() + 1.5
            if monotonic() < self.confirm_ready_at:
                sleep(.2)
                return
        before = self.switched, 'schedule_applied' in self.payload
        if result := self.final(frame, text, items, footer, buttons, seen):
            return result
        if before != (self.switched, 'schedule_applied' in self.payload):
            self.watch.progress(monotonic())
        sleep(.15)

    def rental(self, frame, text, items):
        self.watch.misses = 0
        before = self.toggles, self.accepted
        if result := self.handle_rental(frame, text, items):
            return result
        if before != (self.toggles, self.accepted):
            self.watch.progress(monotonic())
        else:
            sleep(.15)

    def handle_rental(self, frame, text, items):
        if self.accepted:
            return
        if not self.requested or self.inherit not in ('auto', 'auto_with_rental'):
            s.tap(self.ctx, 'train.rental', s.RENTAL_CANCEL)
            return TaskResult(Status.SKIPPED, '已取消租借')
        if not g.is_auto_select_ok_ready(frame, text, items):
            return
        checked = g.is_rental_checkbox_checked(frame)
        if checked is (self.inherit == 'auto_with_rental'):
            s.tap(self.ctx, 'train.auto_select', s.PROMPT_OK)
            self.accepted = True
            self.payload['inherit_applied'] = self.inherit
        elif checked is None or self.toggles >= 2:
            s.tap(self.ctx, 'train.rental', s.PROMPT_CANCEL)
            if self.inherit == 'auto':
                raise s.Review('自动选择未能关闭租借勾选，已取消防花金币')
            raise s.Review('无法确认租借勾选，已取消')
        else:
            s.tap(self.ctx, 'train.rental', s.RENTAL_TOGGLE)
            self.toggles += 1
            # 动画残影不能作为再次反转的依据，仍需外层重新确认弹窗再点 OK。
            until = monotonic() + 1.2
            while (remaining := until - monotonic()) > 0:
                sleep(min(.15, remaining))
                current = g.is_rental_checkbox_checked(s.observe(self.ctx, ())[0])
                if current is not None and current != checked:
                    break

    def prepare(self, page, frame):
        if page == 'inherit' and self.inherit != 'keep' and not self.accepted:
            if self.requested:
                return False
            clear = self.inherit == 'clear'
            label, point = ('重置', s.RESET) if clear else ('自動選擇', s.AUTO_SELECT)
            if not _at(s.read(self.ctx, frame, s.INHERIT_ROW)[1], label, point):
                return False
            s.tap(self.ctx, 'train.inherit', point)
            self.requested = True
            if clear:
                self.accepted = True
                self.payload['inherit_applied'] = 'clear'
            return True
        if page == 'support' and self.deck:
            deck = g.detect_support_deck(frame, '') or g.detect_support_deck(
                frame, self.ctx.engine.ocr_roi_text(frame, s.DECK_TITLE))
            if not deck or deck[0] == self.last_deck:
                return False
            current, total = deck
            if current != self.deck:
                if self.turns >= 12 or self.deck > total:
                    raise s.Review('未找到目标支援牌组')
                direction = g.choose_deck_direction(current, self.deck, total)
                s.tap(self.ctx, 'train.support', s.DECK_ARROW[direction])
                self.last_deck = current
                self.turns += 1
                return True
            self.payload['support_deck_selected'] = current

    def prompt(self, text, items, seen):
        if ('schedule', '取消') in seen or ('schedule', '決定') in seen:
            return False
        accept = self.schedule == f'slot_{g.parse_schedule_slot(text)}'
        label, point = ('決定', s.PROMPT_OK) if accept else ('取消', s.PROMPT_CANCEL)
        if not _at(items, label, point):
            return False
        s.tap(self.ctx, 'train.schedule', point)
        seen.add(('schedule', label))
        if accept or self.schedule == 'skip':
            self.payload['schedule_applied'] = self.schedule
        return True

    def advance(self, frame, spec, header, text, items, footer, buttons, seen, carousel):
        action = _setup(header, text, footer, seen)
        if action:
            if action[0] == 'schedule' and self.schedule != 'auto_load':
                return self.prompt(text, items, seen)
            return _advance(self.ctx, frame, action, seen, carousel, self)
        label = _next_label(spec, seen, header, footer)
        key = (header if label == '下一步' else '', label)
        if not label or key in seen:
            return False
        s.tap(self.ctx, spec or 'train.setup', _button((*items, *buttons), label))
        seen.add(key)
        if len(seen) > 10:
            raise s.Review('开局页面未收敛')
        return True

    def policy_ready(self, frame, items):
        policy = self.ctx.settings['auto_policy']
        if policy == 'keep':
            return True
        labels = {'balance': '平衡', 'stamina': '持久力', 'sprint': '短距離'}
        visible = [i for i in items if i.score >= .90]
        if not any('方針' in i.text or '方针' in i.text for i in visible):
            raise s.Review('未核实自主训练方针')
        points = {k: _button(visible, label) for k, label in labels.items()}
        if not all(70 <= x <= 650 and 270 <= y <= 920 for x, y in points.values()):
            raise s.Review('方针按钮位置异常')
        # 只认唯一亮绿选中态，切换后必须在新帧重新核实，避免动画残影导致重复点击。
        active = [k for k, (x, y) in points.items() if color_ratio_in_roi(
            frame, (max(0, x-95), max(0, y-40), 60, 60),
            lambda b, g, r: (g > 140) & (g > r+20) & (g > b+35)) > .12]
        if active == [policy]:
            self.payload['auto_policy_applied'] = policy
            return True
        if len(active) == 1 and not self.policy_clicked:
            s.tap(self.ctx, 'train.auto_confirm', points[policy])
            self.policy_clicked = True
        return False

    def final(self, frame, text, items, footer, buttons, seen):
        if '开始自主训练培育' not in footer:
            if not self.switched and '开始培育' in footer and _at(
                    s.read(self.ctx, frame, s.AUTO_TABS)[1], '自主訓練培育', s.AUTO_TAB):
                s.tap(self.ctx, 'train.general', s.AUTO_TAB)
                self.switched = True
            return
        if self.schedule.startswith('slot_') and 'schedule_applied' not in self.payload:
            if '参赛行程表' in text.replace('參', '参') and _at(items, '編輯', s.SCHEDULE_EDIT):
                s.tap(self.ctx, 'train.auto_confirm', s.SCHEDULE_EDIT)
                _load_slot(self.ctx, int(self.schedule[-1]))
                self.payload['schedule_applied'] = self.schedule
            return
        if self.inherit != 'keep' and not self.accepted or self.deck and 'support_deck_selected' not in self.payload:
            raise s.Review('开局配置未完成，拒绝确认')
        if ('schedule', '決定') in seen and self.schedule == 'auto_load':
            self.payload['schedule_applied'] = 'auto_load'
        if self.policy_ready(frame, items):
            return _confirm(self.ctx, frame, buttons, self.payload)


def _load_slot(ctx, slot):
    opened = clicked = decided = loaded = closed = False
    swipes = 0
    deadline = monotonic() + 20
    while monotonic() < deadline:
        sleep(.15)
        frame, _ = s.observe(ctx, ())
        text, items = s.read(ctx, frame, (45, 270, 630, 650))
        if any(t in text for t in SCHEDULE_OVERLAYS):
            if clicked and not decided and '确认載入我的赛程表' in text and _at(items, '決定', s.PROMPT_OK):
                if g.parse_schedule_slot(text) != slot:
                    raise s.Review('载入确认的赛程表编号不一致')
                s.tap(ctx, 'train.schedule', s.PROMPT_OK)
                decided = True
            elif clicked and not loaded and '已載入我的赛程表' in text and _at(items, '關閉', s.CLOSE):
                s.tap(ctx, 'train.loaded', s.CLOSE)
                loaded = True
            continue
        _, title = s.read(ctx, frame, (0, 0, 720, 210))
        _, footer = s.read(ctx, frame, (35, 925, 650, 320))
        if not _at(footer, '關閉', s.SCHEDULE_CLOSE):
            continue
        if _at(title, '參賽行程表', (360, 65)):
            if loaded:
                s.tap(ctx, 'train.editor', s.SCHEDULE_CLOSE)
                return
            if not opened and _at(footer, '我的賽程表', s.MY_SCHEDULE):
                s.tap(ctx, 'train.editor', s.MY_SCHEDULE)
                opened = True
        elif opened and not closed and _at(title, '我的賽程表', (360, 65)):
            if loaded:
                s.tap(ctx, 'train.my_schedule', s.SCHEDULE_CLOSE)
                closed = True
            elif not clicked:
                cards = s.read(ctx, frame, s.SCHEDULE_CARDS)[1]
                if pos := g.find_schedule_load_button(frame, cards, slot):
                    s.tap(ctx, 'train.my_schedule', pos)
                    clicked = True
                elif slot >= 3 and swipes < 3:
                    ctx.check_cancelled()
                    ctx.engine.swipe(360, 860, 360, 420, 350, asserted_screen='train.my_schedule')
                    ctx.navigator.record_step()
                    swipes += 1
                else:
                    s.tap(ctx, 'train.my_schedule', s.SCHEDULE_CLOSE)
                    raise s.Review(f'我的赛程表{slot}不可载入或为空')
    raise s.Review(f'未核实我的赛程表{slot}载入完成')


def _advance(ctx, frame, action, seen, carousel, opening):
    page, label, roi = action
    if (page, label) in seen:
        return False
    if (changed := opening.prepare(page, frame)) is not None:
        return changed
    if page == 'support' and g.is_support_start_disabled(frame):
        raise s.Review('当前支援牌组未编组完整，開始培育按钮不可用')
    if page == 'scenario':
        turns = carousel.turns
        if not carousel.select(ctx, frame):
            return carousel.turns != turns
    targets = s.read(ctx, frame, roi)[1]
    ready = [i for i in targets if i.score >= .90]
    # 标题可能先于按钮淡入；缺失时沿用外层截止时间，歧义仍立即停手。
    pos = _button(ready, label, wait_missing=True)
    if pos is None:
        return False
    s.tap(ctx, 'train.' + page, pos)
    seen.add((page, label))
    return True


def _resume_settlement(ctx, frame, header, text):
    if _is_event_complete(text) or ('培育等級' in header and s.is_grade(s.settlement(ctx, frame)[1])):
        return _settle(ctx, None, frame)
    if '确认技能進化' in header or ('技能進化' in text and any(
            i.score >= .9 and i.text == '技能進化！' and 800 <= i.box[1] <= 890
            for i in s.settlement(ctx, frame)[1])):
        frame, spec = resolve_evolutions(ctx)
        return _settle(ctx, spec, frame)
    if '赛馬娘詳情' in header and '培育資訊' in text and (
            ctx.engine.ocr_roi_text(frame, (349, 203, 190, 33)) == '自主訓練賽馬娘'):
        return _settle(ctx, None, frame)
    if '确认获得因子' in header:
        # 全高弹窗的问句位于 y=1050，入口中段 ROI 不覆盖。
        if '确定要获得此因子' in text or '确定要获得此因子' in s.read(ctx, frame, (25, 965, 670, 290))[0]:
            return _settle(ctx, None, frame)
    elif '因子获得' in header and _factor_ready(s.settlement(ctx, frame)[1]):
        return _settle(ctx, None, frame)


def _next_label(spec, seen, header, footer):
    if spec == COMMON_HOME:
        return '培育'
    if spec == s.TRAIN_MODE:
        return '決定' if ('', '一般模式') in seen else '一般模式'
    if '下一步' in footer and any(w in header for w in ('培育赛馬娘', '继承', '支援卡')):
        return '下一步'


def _resume(ctx, spec, frame, text, items, header, payload):
    if spec is None and '培育结束' in text:
        final, _ = s.settlement(ctx, frame)
        if '再次培育' in final and '前往主頁面' in final:
            return _settle(ctx, None, frame)
    if is_hall_of_fame_limit_dialog(text):
        return handle_limit(ctx, frame, items, payload)
    if spec is None and (result := _resume_settlement(ctx, frame, header, text)):
        return result
    if ctx.settings['hall_limit_policy'] in ('auto', 'filter') and '殿堂赛馬娘一覽' in header:
        if ctx.settings['dry_run']:
            return handle_limit(ctx, frame, items, payload, rehearse=True)
        return handle_limit(ctx, frame, items, payload, from_list=True)


def _start(ctx, payload, *, allow_retire=True):
    opening = _Opening(ctx, payload)
    settlement = (s.TRAIN_HISTORY, s.TRAIN_END, s.TRAIN_AWAKEN, s.TRAIN_EVO, s.TRAIN_RANK)
    expected = (s.TRAIN_PANEL, *settlement, s.TRAIN_MODE, COMMON_HOME)
    seen, seen_retry_home, carousel = set(), False, _Carousel()
    prev_frame, watch = None, opening.watch
    while monotonic() < watch.deadline:
        frame, spec = s.observe(ctx, expected)
        if spec == s.TRAIN_PANEL:
            return _panel(ctx, frame)
        if spec in settlement:
            return _settle(ctx, spec, frame)
        previous, prev_frame = prev_frame, frame
        if previous is not None and monotonic() - watch.last_action < .8 and frame_diff_score(previous, frame) < .012:
            sleep(.15)
            continue
        text, items = s.read(ctx, frame, (45, 270, 630, 650))
        if is_rental_auto_select_dialog(text):
            if result := opening.rental(frame, text, items):
                return result
            continue
        header, _ = s.read(ctx, frame, (0, 0, 720, 210))
        if not allow_retire and (is_hall_of_fame_limit_dialog(text) or '殿堂赛馬娘一覽' in header):
            raise s.Review('单轮转籍后仍遇殿堂上限，防止死循环停止')
        if result := _resume(ctx, spec, frame, text, items, header, payload):
            if allow_retire and payload.get('hall_home') and payload['hall_retired'] > 0 and not ctx.settings['dry_run']:
                return _start(ctx, payload, allow_retire=False)
            return result
        footer, buttons = s.read(ctx, frame, (35, 925, 650, 320))
        page = header + text + footer
        s.reject_destructive(page)
        watch.protected |= s.protected_page(page)
        if not any(t in text for t in SCHEDULE_OVERLAYS) and '最后确认' in header.replace('後', '后'):
            if result := opening.await_final(frame, text, items, footer, buttons, seen):
                return result
            continue
        opening.confirm_ready_at = None
        if spec != COMMON_HOME and (result := _balance(ctx)):
            return result
        # 连接常需 4～6 秒，过早补点会在切页瞬间打开劇本一覽。
        retry_home = (not seen_retry_home and spec == COMMON_HOME and seen == {('', '培育')}
                      and monotonic() - watch.last_action >= 8.0)
        if retry_home:
            s.tap(ctx, COMMON_HOME, _button((*items, *buttons), '培育'))
            seen_retry_home = True
        if retry_home or opening.advance(frame, spec, header, text, items, footer, buttons, seen, carousel):
            if not retry_home and seen == {('', '培育')}:
                expected = (s.TRAIN_PANEL, s.TRAIN_MODE, COMMON_HOME)
            elif ('', '培育') in seen or ('', '一般模式') in seen or any(label == '下一步' for _, label in seen):
                expected = (s.TRAIN_PANEL, s.TRAIN_MODE)
            watch.progress(monotonic())
        elif spec or _setup(header, text, footer, seen) or _next_label(spec, seen, header, footer):
            watch.misses = 0
        elif allow_retire and not (opening.requested and not opening.accepted):
            watch.unknown(ctx, frame, monotonic())
        sleep(0.15)
    if watch.protected or not allow_retire or (opening.requested and not opening.accepted):
        raise s.Review('开局后继页未确认')
    raise s.Recoverable('开局非消费导航未收敛，交调度器排后重入')


def run_train(ctx):
    ctx = replace(ctx, settings=TrainPlugin().validate_settings(ctx.settings))
    started = ctx.navigator.reset_perf()
    payload = {'confirm_clicked': False}
    try:
        result = _start(ctx, payload)
    except RedlineViolationError as exc:
        result = TaskResult(Status.BLOCKED_REDLINE, str(exc), payload=payload)
    except s.ServiceNotice as exc:
        result = TaskResult(exc.status, str(exc), payload=payload)
    except s.Recoverable as exc:
        committed = payload['confirm_clicked'] or 'backgrounded' in payload or payload.get('hall_retired', 0) > 0
        result = TaskResult(Status.NEEDS_REVIEW if committed else Status.RECOVERABLE, str(exc), payload=payload)
    except s.Review as exc:
        result = TaskResult(Status.NEEDS_REVIEW, str(exc), payload=payload)
    if result.status in (Status.BLOCKED_REDLINE, Status.NEEDS_REVIEW, Status.RECOVERABLE):
        try:
            ctx.engine.dump_failure_frames(result.status.value, runtime_root=ctx.runtime_root)
        except OSError as exc:
            ctx.log(f'留证失败：{exc}')
    perf = ctx.navigator.snapshot_perf(started)
    ctx.log(perf.format_line('train'))
    # 训练已启动后即使菜单阶段触发红线也不能丢账。
    spent = ctx.settings['tp_cost'] if 'backgrounded' in payload or 'panel_entered' in payload else result.spent_tp
    return replace(result, perf=perf, spent_tp=spent)
