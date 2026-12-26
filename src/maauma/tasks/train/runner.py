from dataclasses import replace
from datetime import timedelta
from time import monotonic, sleep

from maauma.core.clock import now_local
from maauma.core.text_norm import normalize_for_match, parse_int
from maauma.tasks._base import TaskResult, TaskStatus as Status
from maauma.tasks.train import TrainPlugin, screens as s
from maauma.tasks.train.guards import (is_hall_of_fame_limit_dialog, is_rental_auto_select_dialog,
                                      parse_panel_remaining, parse_tp_cost_line)
from maauma.tasks.train.skill_buy import buy_skills, resolve_evolutions
from maauma.vision.common_screens import COMMON_HOME
from maauma.vision.redline import RedlineViolationError


def _button(items, label):
    boxes = [i.box for i in items if normalize_for_match(i.text) == normalize_for_match(label)]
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
    s.wait(ctx, (s.TRAIN_HISTORY,))
    return replace(_settle(ctx, s.TRAIN_HISTORY), spent_tp=spent)


def _settle(ctx, spec, frame=None):
    if spec == s.TRAIN_HISTORY:
        s.tap(ctx, spec, (360, 1178))
        _, spec = s.wait(ctx, (s.TRAIN_END,))
    if spec == s.TRAIN_END:
        if ctx.settings['buy_skills']:
            s.tap(ctx, spec, (230, 1100))
            buy_skills(ctx)
            s.wait(ctx, (spec,))
        s.tap(ctx, spec, (510, 1100))
        s.wait(ctx, word='結束', roi=(405, 730, 230, 110))
        s.tap(ctx, 'train.end_dialog', (527, 783))
        frame = resolve_evolutions(ctx)
    score = parse_int(ctx.engine.ocr_roi_text(frame, (300, 525, 390, 110)))
    for _ in range(6):
        s.tap(ctx, s.TRAIN_RANK, (362, 1175))
        sleep(0.2)
        _, spec = s.wait(ctx, (s.TRAIN_RANK, COMMON_HOME))
        if spec == COMMON_HOME:
            return TaskResult(Status.SUCCESS, '育成结算完成', payload={'score': score})
    raise s.Review('评价页未退出')


def _confirm(ctx, frame, items, payload):
    if result := _balance(ctx):
        return result
    _, line = s.read(ctx, frame, s.TP_LINE)
    pair = parse_tp_cost_line(line, expected_cost=ctx.settings['tp_cost'])
    if pair is None:
        raise s.Review('不能核实扣费为 15 TP')
    pos = _button(items, '開始自主訓練培育')
    payload.update(tp_before=pair[0], tp_after=pair[1])
    if ctx.settings['dry_run']:
        return TaskResult(Status.SKIPPED, 'dry_run 拦截：到达扣 TP 确认前已停手', payload=payload)
    if TrainPlugin.verified is not True or ctx.settings['enabled'] is not True:
        return TaskResult(Status.SKIPPED, '未验收或未启用，禁止扣费')
    # 进入独立只读等待态，不再分派开局事件，超时也不重试。
    s.tap(ctx, 'train.final_confirm', pos)
    payload['confirm_clicked'] = True
    panel, _ = s.wait(ctx, (s.TRAIN_PANEL,), timeout=ctx.settings['confirm_grace_s'])
    result = _panel(ctx, panel, ctx.settings['tp_cost'])
    return replace(result, payload=payload | result.payload)


def _setup(ctx, frame, header, text, footer, seen):
    # 新版从主页直达上次剧本；一览中只认首行 URA，不能按排序猜测。
    if ('', '培育') not in seen:
        return None
    if ('support', '開始培育！') in seen and '确认載入我的赛程表' in text and '要載入這份我的赛程表' in text:
        return 'schedule', '決定', (400, 770, 220, 110)
    if '竞赛預約完畢' in text and '已載入我的赛程表' in text:
        return 'loaded', '關閉', (260, 770, 200, 105)
    if '选择劇本' in header and '劇本一覽' in footer:
        if 'ura' not in text:
            return 'list', '劇本一覽', (535, 1025, 175, 100)
        return 'scenario', '繼續', None
    if ('list', '劇本一覽') in seen and ('ura', '選擇劇本') not in seen:
        row, _ = s.read(ctx, frame, (60, 130, 550, 200))
        if 'ura' in row and '決勝系列赛' in row:
            return 'ura', '選擇劇本', (425, 247, 165, 80)
    for name, page, previous in (('选择培育赛馬娘', 'character', 'scenario'), ('选择继承赛馬娘', 'inherit', 'character')):
        if (previous, '繼續') in seen and name in header and '继续' in footer:
            return page, '繼續', None
    if '編組支援' in header and ('inherit', '繼續') in seen:
        return 'support', '開始培育！', (230, 1000, 270, 145)


def _advance(ctx, frame, buttons, action, seen):
    page, label, roi = action
    if (page, label) in seen:
        return False
    targets = buttons if roi is None else s.read(ctx, frame, roi)[1]
    pos = _button([i for i in targets if i.score >= .90], label)
    s.tap(ctx, 'train.' + page, pos)
    seen.add((page, label))
    return True


def _start(ctx, payload):
    expected = (s.TRAIN_PANEL, s.TRAIN_HISTORY, s.TRAIN_END, s.TRAIN_RANK, s.TRAIN_MODE, COMMON_HOME)
    seen = set()
    deadline = monotonic() + 12
    while monotonic() < deadline:
        frame, spec = s.observe(ctx, expected)
        if spec == s.TRAIN_PANEL:
            return _panel(ctx, frame)
        if spec in (s.TRAIN_HISTORY, s.TRAIN_END, s.TRAIN_RANK):
            return _settle(ctx, spec, frame)
        text, items = s.read(ctx, frame, (45, 270, 630, 650))
        if is_hall_of_fame_limit_dialog(text):
            skip = ctx.settings['hall_limit_policy'] == 'skip'
            return TaskResult(Status.SKIPPED if skip else Status.NEEDS_REVIEW, '殿堂上限，停止育成')
        if is_rental_auto_select_dialog(text):
            s.tap(ctx, 'train.rental', s.RENTAL_CANCEL)
            return TaskResult(Status.SKIPPED, '已取消租借')
        header, _ = s.read(ctx, frame, (0, 0, 720, 210))
        footer, buttons = s.read(ctx, frame, (35, 925, 650, 320))
        # 预约弹窗淡出时底层确认按钮也能读到，不能把两屏重叠帧当作确认页。
        if '竞赛預約完畢' not in text and '最后确认' in header.replace('後', '后') and '开始自主训练培育' in footer:
            return _confirm(ctx, frame, buttons, payload)
        if spec != COMMON_HOME and (result := _balance(ctx)):
            return result
        action = _setup(ctx, frame, header, text, footer, seen)
        if action:
            if _advance(ctx, frame, buttons, action, seen):
                deadline = monotonic() + 20
            sleep(.15)
            continue
        if spec == COMMON_HOME:
            label = '培育'
        elif spec == s.TRAIN_MODE:
            label = '決定' if ('', '一般模式') in seen else '一般模式'
        elif '剧本' in header.replace('劇', '剧') and 'ura' in text:
            label = '下一步' if ('', 'URA') in seen else 'URA'
        elif '下一步' in footer and any(w in header for w in ('培育赛馬娘', '继承', '支援卡')):
            label = '下一步'
        else:
            sleep(0.15)
            continue
        key = (header if label == '下一步' else '', label)
        if key not in seen:
            s.tap(ctx, spec or 'train.setup', _button((*items, *buttons), label))
            seen.add(key)
            expected = (s.TRAIN_PANEL, s.TRAIN_MODE)
            if len(seen) > 10:
                raise s.Review('开局页面未收敛')
            deadline = monotonic() + 20
        sleep(0.15)
    raise s.Review('开局后继页未确认')


def run_train(ctx):
    ctx = replace(ctx, settings=TrainPlugin().validate_settings(ctx.settings))
    started = ctx.navigator.reset_perf()
    payload = {'confirm_clicked': False}
    try:
        result = _start(ctx, payload)
    except RedlineViolationError as exc:
        result = TaskResult(Status.BLOCKED_REDLINE, str(exc), payload=payload)
    except s.Review as exc:
        result = TaskResult(Status.NEEDS_REVIEW, str(exc), payload=payload)
    if result.status in (Status.BLOCKED_REDLINE, Status.NEEDS_REVIEW):
        try:
            ctx.engine.dump_failure_frames(result.status.value, runtime_root=ctx.runtime_root)
        except OSError as exc:
            ctx.log(f'留证失败：{exc}')
    perf = ctx.navigator.snapshot_perf(started)
    ctx.log(perf.format_line('train'))
    return replace(result, perf=perf)
