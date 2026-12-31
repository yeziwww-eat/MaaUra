import re
from dataclasses import replace
from datetime import timedelta
from time import monotonic, sleep

from maaura.core.clock import now_local
from maaura.core.text_norm import normalize_for_match, parse_int
from maaura.tasks._base import TaskResult, TaskStatus as Status
from maaura.tasks.train import TrainPlugin, scenarios as setup, screens as s
from maaura.tasks.train.guards import (is_hall_of_fame_limit_dialog, is_rental_auto_select_dialog,
                                      is_continue_career_dialog, opening_pages, parse_panel_remaining, parse_tp_cost_line)
from maaura.tasks.train.skill_buy import buy_skills, resolve_evolutions
from maaura.vision.common_screens import COMMON_HOME
from maaura.vision.matcher import frame_diff_score
from maaura.tasks.train.hall_retire import handle_limit
from maaura.vision.redline import RedlineViolationError


def _balance(ctx):
    now = now_local()
    if not ctx.ledger.has_enough_tp(ctx.settings['tp_cost'], now=now):
        return TaskResult(Status.SKIPPED, '账本 TP 不足或未观测', now + timedelta(minutes=5))


def _panel(ctx, frame, spent=0):
    for attempt in range(4):
        if attempt:
            sleep(.15)
            frame, spec = s.observe(ctx, (s.TRAIN_PANEL,))
            if spec != s.TRAIN_PANEL:
                continue
        rem = parse_panel_remaining(ctx.engine.ocr_roi_text(frame, s.REMAINING))
        if rem is not None:
            break
    else:
        raise s.Recoverable('面板剩余时间不可读')
    if rem > 0:
        return TaskResult(Status.WAITING, '自主训练中', now_local() + timedelta(seconds=rem + 15), spent_tp=spent)
    s.tap(ctx, s.TRAIN_PANEL, (517, 832))
    # 跨日恢复可能跳过履历，直接进入评价或因子页。
    expected = (s.TRAIN_HISTORY, s.TRAIN_END, s.GRADE, s.GRADE_TITLE, s.TRAIN_RANK)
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
    raise s.Recoverable("未确认 ['train.history']")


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
    loading = False
    while monotonic() < deadline:
        if not loading and attempts < 3 and monotonic() >= retry_at and spec == s.TRAIN_END and s.is_end_skill_btn_ready(frame):
            s.tap(ctx, spec, (207, 1063))
            attempts += 1
            started = monotonic()
            retry_at, deadline = started + 2.5, started + 3
        else:
            sleep(.15)
        frame, spec = s.observe(ctx, (s.SKILL_PAGE, s.TRAIN_END))
        if spec == s.SKILL_PAGE:
            return frame
        if attempts and spec is None and not loading:
            # 一旦离开结束页，只等加载完成，不能在切页残影上补拍。
            loading = True
            deadline = monotonic() + 8
    if attempts:
        raise s.Recoverable("未确认 ['train.skill_page']")
    raise s.Recoverable('培育结束确认页技能按钮未就绪')


def _settle(ctx, spec, frame=None, *, initial=None):
    if ctx.settings['dry_run']:
        return TaskResult(Status.SKIPPED, '演练模式跳过培育结算')
    remaining_pt = None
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
    return _results(ctx, spec, frame, remaining_pt, initial)


def _results(ctx, spec, frame, remaining_pt, initial):
    fans = exp = score = None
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
        grade = spec in (s.GRADE, s.GRADE_TITLE) or (spec is None and not sent and s.identify(ctx, frame, (s.GRADE, s.GRADE_TITLE)))
        if grade:
            score = score or parse_int(ctx.engine.ocr_roi_text(frame, (340, 612, 180, 54)).replace(',', ''))
            frame, spec = s.continue_page(ctx, s.GRADE, (s.FACTOR, s.TRAIN_RANK, COMMON_HOME))
            # 标题只用来停止补点，不能作为因子操作的授权。
            if spec == s.FACTOR:
                spec = None
            continue
        text, items = initial if step == 0 and initial is not None else s.settlement(ctx, frame)
        s.reject_destructive(text)
        fans = fans or _gain(items, r'(?:新增|获得)粉[絲丝]数?|粉[絲丝]数')
        exp = exp or _gain(items, r'exp|(?:获得|玩家|支援卡)[經经][驗验]值?|[經经][驗验]值')
        if score is None:
            score = s.settlement_score(ctx, frame, spec, text, items)
        # 确认淡出时可能只剩左键费用，不能依赖两个按钮文字都被识别。
        if ((factor_confirm_at is not None or ('train.factor' in sent and any(map(_left_fee, items))))
                and _factor_afterimage(text, items)):
            if factor_confirm_at is not None and monotonic() - factor_confirm_at >= 4.0:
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
            outcome = s.probe(ctx, frame, items)
            if outcome == 'dismissed':
                idle = 0
            elif outcome == 'wait':
                idle -= 1
        elif not text:
            idle -= 1
        sleep(.2)
        frame, spec = s.observe(ctx, (s.TRAIN_RANK, COMMON_HOME))
    if sent or remaining_pt is not None:
        raise s.Review('结算未回到主页')
    raise s.Recoverable('结算过场未回到主页')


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
                return ('train.factor_confirm', s.button(btns, '確定')) if btns else None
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
        pos = s.button(targets, targets[0].text) if len(targets) == 1 else None
        return ('train.finished', pos) if pos is not None else None
    if '因子获得' in text:
        return None
    if '再次获得' in text:
        return None
    if spec or s.is_grade(items) or any(t in text for t in ('詳情', '详情', '历代', '获得', '報酬', '报酬', '已領取', '已领取', '新增粉絲', 'rank')):
        targets = [i for i in footer if normalize_for_match(i.text) in ('继续', '下一步', 'ok', '关闭')]
        if len(targets) == 1 and 240 <= targets[0].box[0] + targets[0].box[2] // 2 <= 480:
            return 'train.result', s.button(targets, targets[0].text)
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
    return s.button(home, '前往主頁面') if len(home) == 1 else None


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
    pos = s.button(items, '開始自主訓練培育')
    payload.update(tp_before=pair[0], tp_after=pair[1])
    mode = ctx.settings['inherit_mode']
    has_gold_fee = '消耗金币' in normalize_for_match(''.join(i.text for i in items))
    if has_gold_fee and mode != 'auto_with_rental':
        raise s.Review('未授权租借却出现消耗金币行')
    if has_gold_fee:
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


def _await_final(opening, frame, text, items, footer, buttons, seen):
    # 支援页后底层确认会先于赛程弹窗出现；已处理弹窗或直接恢复确认页时无需等待。
    if ('开始自主训练培育' in footer and (('support', '開始培育！') in seen or opening.switched)
            and not seen.intersection({('schedule', '決定'), ('schedule', '取消'), ('loaded', '關閉')})):
        opening.confirm_ready_at = opening.confirm_ready_at or monotonic() + 1.5
        if monotonic() < opening.confirm_ready_at:
            sleep(.2)
            return
    before = opening.switched, 'schedule_applied' in opening.payload
    if opening.ready(frame, text, items, footer, seen):
        return _confirm(opening.ctx, frame, buttons, opening.payload)
    if before != (opening.switched, 'schedule_applied' in opening.payload):
        opening.watch.progress(monotonic())
    sleep(.15)


def _resume_settlement(ctx, frame, header, text):
    if _is_event_complete(text):
        return _settle(ctx, None, frame)
    if '培育等級' in header or '因子获得' in header or '确认获得因子' in header:
        initial = s.settlement(ctx, frame)
        if (('培育等級' in header and s.is_grade(initial[1]))
                or ('因子获得' in header and _factor_ready(initial[1]))
                or ('确认获得因子' in header and '确定要获得此因子' in text + initial[0])):
            return _settle(ctx, None, frame, initial=initial)
    if '确认技能進化' in header or ('技能進化' in text and any(
            i.score >= .9 and i.text == '技能進化！' and 800 <= i.box[1] <= 890
            for i in s.settlement(ctx, frame)[1])):
        if ctx.settings['dry_run']:
            return TaskResult(Status.SKIPPED, '演练模式跳过培育结算')
        frame, spec = resolve_evolutions(ctx)
        return _settle(ctx, spec, frame)
    if '赛馬娘詳情' in header and '培育資訊' in text and (
            ctx.engine.ocr_roi_text(frame, (349, 203, 190, 33)) == '自主訓練賽馬娘'):
        return _settle(ctx, None, frame)


def _resume(ctx, spec, frame, text, items, header, payload, allow_retire):
    if not allow_retire and (is_hall_of_fame_limit_dialog(text) or '殿堂赛馬娘一覽' in header):
        raise s.Review('单轮转籍后仍遇殿堂上限，防止死循环停止')
    if spec is None and '培育结束' in text:
        final, boxes = s.settlement(ctx, frame)
        if '再次培育' in final and '前往主頁面' in final:
            return _settle(ctx, None, frame, initial=(final, boxes))
    if is_hall_of_fame_limit_dialog(text):
        return handle_limit(ctx, frame, items, payload)
    if spec is None and (result := _resume_settlement(ctx, frame, header, text)):
        return result
    if ctx.settings['hall_limit_policy'] in ('auto', 'filter') and '殿堂赛馬娘一覽' in header:
        if ctx.settings['dry_run']:
            return handle_limit(ctx, frame, items, payload, rehearse=True)
        return handle_limit(ctx, frame, items, payload, from_list=True)


def _opening_dialog(opening, frame, text, items, payload, seen):
    opening.watch.protected = True
    if '继续培育' not in text:
        return opening.rental(frame, text, items)
    ctx, watch = opening.ctx, opening.watch
    edges, edge_items = s.read(ctx, frame, (0, 0, 720, 210), (35, 925, 650, 320))
    page = edges + text
    # 原正文与页脚恰好切断两钮，保留原红线文本并同帧补读完整按钮。
    extra, dialog = s.read(ctx, frame, (45, 270, 630, 710))
    if not is_continue_career_dialog(frame, page + extra, dialog):
        if sum(normalize_for_match(i.text) == '继续' for i in dialog) > 1:
            raise s.Review('继续培育按钮不唯一')
        # 灰色删除入口先于双按钮淡入，不据此判定为删除确认。
        s.reject_destructive(normalize_for_match(''.join(
            i.text for i in (*edge_items, *items, *dialog)
            if not (i.box[0] >= 360 and i.box[1] < 400 and i.text in ('刪除資料', '删除资料')))))
        sleep(.15)
        return
    if ctx.settings['dry_run']:
        return TaskResult(Status.SKIPPED, '演练模式跳过继续培育弹窗', payload=payload)
    key = ('continue_career', '繼續')
    if key not in seen:
        seen.add(key)
        s.tap(ctx, 'train.continue_career', (520, 920))
        watch.progress(monotonic())
    elif monotonic() - watch.last_action > 8:
        raise s.Review('继续培育弹窗点击未生效')
    else:
        sleep(.15)


def _navigate(opening, frame, spec, seen, carousel):
    if result := _balance(opening.ctx):
        return result
    if spec not in (s.INHERIT_TITLE, s.SCENARIO_TITLE) and opening.navigate(frame, spec, seen, carousel):
        opening.watch.progress(monotonic())
    else:
        sleep(.15)


def _retry_home(ctx, spec, seen, watch, items, buttons):
    # 连接常需 4～6 秒，过早补点会在切页瞬间打开劇本一覽。
    if spec != COMMON_HOME or seen != {('', '培育')} or monotonic() - watch.last_action < 8.0:
        return False
    s.tap(ctx, COMMON_HOME, s.button((*items, *buttons), '培育'))
    return True


def _start(ctx, payload, *, allow_retire=True):
    opening = setup.Opening(ctx, payload, s.OpeningWatch(monotonic()))
    settlement = (s.TRAIN_HISTORY, s.TRAIN_END, s.TRAIN_AWAKEN, s.TRAIN_EVO, s.GRADE, s.GRADE_TITLE, s.TRAIN_RANK)
    expected = (s.TRAIN_PANEL, *settlement, s.TRAIN_MODE, COMMON_HOME)
    seen, seen_retry_home, carousel = set(), False, setup.Carousel()
    prev_frame, watch = None, opening.watch
    while monotonic() < watch.deadline:
        frame, spec = s.observe(ctx, (*opening_pages(seen), *expected))
        watch.protected = spec == s.FINAL_TITLE
        if spec == s.TRAIN_PANEL:
            return _panel(ctx, frame)
        if spec in settlement:
            return _settle(ctx, spec, frame)
        if spec in (s.SCENARIO, s.INHERIT, s.SUPPORT_READY, s.SUPPORT, s.INHERIT_TITLE, s.SCENARIO_TITLE):
            if result := _navigate(opening, frame, spec, seen, carousel):
                return result
            expected = (s.TRAIN_PANEL, s.TRAIN_MODE)
            continue
        previous, prev_frame = prev_frame, frame
        if previous is not None and monotonic() - watch.last_action < .8 and frame_diff_score(previous, frame) < .012:
            sleep(.15)
            continue
        text, items = s.read(ctx, frame, (45, 270, 630, 650))
        if is_rental_auto_select_dialog(text) or '继续培育' in text:
            if result := _opening_dialog(opening, frame, text, items, payload, seen):
                return result
            continue
        header, titles = s.read(ctx, frame, (0, 0, 720, 210))
        if result := _resume(ctx, spec, frame, text, items, header, payload, allow_retire):
            if allow_retire and payload.get('hall_home') and payload['hall_retired'] > 0 and not ctx.settings['dry_run']:
                return _start(ctx, payload, allow_retire=False)
            return result
        footer, buttons = s.read(ctx, frame, (35, 925, 650, 320))
        if spec == COMMON_HOME and ctx.settings['dry_run'] and '确定因子前' in footer.replace('確', '确'):
            return TaskResult(Status.SKIPPED, '演练模式跳过待确定因子结算', payload=payload)
        page = header + text + footer
        s.reject_destructive(page)
        watch.protected = spec == s.FINAL_TITLE or s.protected_page(page)
        if not any(t in text for t in setup.SCHEDULE_OVERLAYS) and '最后确认' in header.replace('後', '后'):
            if result := _await_final(opening, frame, text, items, footer, buttons, seen):
                return result
            continue
        opening.confirm_ready_at = None
        if spec != COMMON_HOME and (result := _balance(ctx)):
            return result
        retry_home = not seen_retry_home and _retry_home(ctx, spec, seen, watch, items, buttons)
        seen_retry_home |= retry_home
        if retry_home or opening.advance(frame, spec, header, text, items, footer, buttons, seen, carousel):
            if ('', '培育') in seen or ('', '一般模式') in seen or any(label == '下一步' for _, label in seen):
                home = (COMMON_HOME,) if not retry_home and seen == {('', '培育')} else ()
                expected = (s.TRAIN_PANEL, s.TRAIN_MODE, *home)
            watch.progress(monotonic())
        elif spec or setup.setup_action(header, text, footer, seen) or setup.next_label(spec, seen, header, footer):
            watch.misses = 0
        elif allow_retire and not (opening.requested and not opening.accepted):
            watch.unknown(ctx, frame, monotonic(), (*titles, *items, *buttons))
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
