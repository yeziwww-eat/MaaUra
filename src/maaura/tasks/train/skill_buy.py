import re
from itertools import groupby
from time import sleep

import numpy as np

from maaura.core.text_norm import normalize_for_match, parse_int
from maaura.tasks._base import ScreenAnchor
from maaura.tasks.train import screens as s
from maaura.vision.matcher import color_ratio_in_roi, frame_diff_score, to_gray_f32


def _plus_rows(frame):
    x, top, w, h = s.PLUS

    def green(b, g, r):
        return (g > 150) & (g - r > 45) & (g - b > 55)

    # 底部排序箭头与加号同列，不能作为技能购买目标。
    for active, ys in groupby(range(top, min(top + h, 975), 5),
                              lambda y: color_ratio_in_roi(frame, (x, y, w, 5), green) > 0.12):
        rows = list(ys)
        if active and 2 <= len(rows) <= 13:
            yield (rows[0] + rows[-1] + 5) // 2


def _scroll(ctx, spec, *, up=False):
    ctx.check_cancelled()
    start, end, ms = (580, 920, 400) if up else (900, 620, 750 if spec == s.SKILL_PAGE else 350)
    ctx.engine.swipe(360, start, 360, end, ms, asserted_screen=spec.screen_id)
    ctx.navigator.record_step()


def _drag(ctx, before, *, up=False):
    _scroll(ctx, s.SKILL_PAGE, up=up)
    previous = before
    for _ in range(6):
        sleep(.12)
        frame, _ = s.wait(ctx, (s.SKILL_PAGE,))
        if frame_diff_score(previous, frame, roi=s.SKILL_LIST) < .012:
            break
        previous = frame
    return frame, frame_diff_score(before, frame, roi=s.SKILL_LIST) < .012


def _scroll_to_top(ctx, frame):
    for _ in range(6):
        frame, stuck = _drag(ctx, frame, up=True)
        if stuck:
            break
    return frame


def _balance(ctx, frame) -> int | None:
    _, digits = s.read(ctx, frame, s.SKILL_PT_DIGITS, only_rec=True)
    if len(digits) == 1 and digits[0].score >= .85:
        value = digits[0].text.replace(',', '')
        if re.fullmatch(r'\d{1,5}', value):
            return int(value)
    _, items = s.read(ctx, frame, s.SKILL_PT_ROI)
    for i in items:
        label = normalize_for_match(i.text)
        if label.startswith(('現有技能pt', '现有技能pt')):
            if (value := parse_int(label)) is not None:
                return value
            cy = i.box[1] + i.box[3]//2
            values = [parse_int(j.text) for j in items if j.box[0] > i.box[0] and
                      abs(j.box[1]+j.box[3]//2-cy) < 22 and normalize_for_match(j.text).replace(',', '').isdigit()]
            return values[0] if len(values) == 1 else None
    return None


MIN_SKILL_PT = 60
# 单项通常需 80–240 Pt；高余额时客户端会置灰已选或买不起的行，无需逐项复读。
FAST_BATCH_PT = 350


def _scan(ctx, frame):
    picked, stuck = False, 0
    pt = _balance(ctx, frame)
    x, y0, w, h = s.SKILL_PT_ROI
    for page in range(25):
        if pt is not None and pt < MIN_SKILL_PT:
            break
        rows = []
        batch = pt is not None and pt >= FAST_BATCH_PT
        # 余额耗尽后可能出现新亮行，批次只覆盖首帧可见且当前仍亮的加号。
        visible = tuple(_plus_rows(frame))
        current = visible
        while len(rows) < 8:
            y = next((y for y in current if all(abs(y-p) > 35 for p in rows)
                      and (not batch or any(abs(y-v) <= 35 for v in visible))), None)
            if y is None:
                break
            s.tap(ctx, s.SKILL_PAGE, (652, y))
            rows.append(y)
            picked = True
            sleep(.12 if batch else .15)
            frame, _ = s.wait(ctx, (s.SKILL_PAGE,))
            if not batch:
                pt = _balance(ctx, frame)
                if pt is not None and pt < MIN_SKILL_PT:
                    break
            current = _plus_rows(frame)
        if batch and rows:
            pt = _balance(ctx, frame)
        if (pt is not None and pt < MIN_SKILL_PT) or page == 24:
            break
        # 纯滚动不扣点；仅整块余额区逐像素相同时复用上一屏末读数。
        before = frame[y0:y0+h, x:x+w].copy()
        frame, static = _drag(ctx, frame)
        if pt is None or not np.array_equal(before, frame[y0:y0+h, x:x+w]):
            pt = _balance(ctx, frame)
        stuck = stuck + 1 if static else 0
        if stuck == 2:
            break
    return frame, pt, picked


def _purchase(ctx):
    for _ in range(16):
        frame, _ = s.observe(ctx, ())
        button, _ = s.read(ctx, frame, (400, 1120, 250, 120))
        if button in ('确定', '确定获得', '获得技能'):
            title, _ = s.read(ctx, frame, (200, 25, 320, 75))
            prompt, _ = s.read(ctx, frame, (170, 1080, 400, 63))
            if title == '技能获得确认' and '确定要获得以上技能' in prompt:
                break
        sleep(.15)
    else:
        raise s.Review('技能获得确认未识别')
    s.read(ctx, frame, (60, 370, 600, 670))
    s.tap(ctx, 'train.skill_confirm', s.OK)
    warnings = 0
    for _ in range(24):
        sleep(.15)
        frame, _ = s.observe(ctx, ())
        text, _ = s.read(ctx, frame, (60, 350, 600, 550), (390, 1120, 265, 120))
        if '关闭' in text:
            s.tap(ctx, 'train.skill_result', s.CLOSE)
            return s.wait(ctx, (s.SKILL_PAGE,))
        if any(normalize_for_match(t) in text for t in ('不會發動', '不会发动')) and warnings < 3:
            s.tap(ctx, 'train.skill_warning', s.OK)
            warnings += 1
    raise s.Review('技能获得结果未确认')


def buy_skills(ctx, frame=None) -> int | None:
    page = (s.SKILL_PAGE,)
    if frame is None:
        frame, _ = s.wait(ctx, page)
    if normalize_for_match(ctx.engine.ocr_roi_text(frame, s.SORT_ORDER_ROI)) == '升序':
        s.tap(ctx, s.SKILL_PAGE, s.DESC)
        frame, _ = s.wait(ctx, page)
    _, items = s.read(ctx, frame, s.COMPACT_ROI)
    for i in items:
        if normalize_for_match(i.text) in ('省略說明off', '省略说明off'):
            x, y, w, h = i.box
            s.tap(ctx, s.SKILL_PAGE, (x+w//2, y+h//2))
            frame, _ = s.wait(ctx, page)
            break
    frame, pt, picked = _scan(ctx, _scroll_to_top(ctx, frame))
    if picked:
        if pt is not None and pt >= MIN_SKILL_PT:
            frame, pt, _ = _scan(ctx, _scroll_to_top(ctx, frame))
        s.tap(ctx, s.SKILL_PAGE, s.DECIDE)
        frame, _ = _purchase(ctx)
        remaining = _balance(ctx, frame)
        if remaining is not None:
            pt = remaining
    _leave(ctx)
    return pt


def _leave(ctx):
    s.tap(ctx, s.SKILL_PAGE, s.BACK)
    for _ in range(24):
        frame, spec = s.observe(ctx, (s.TRAIN_END,))
        if spec:
            return
        text, _ = s.read(ctx, frame, (50, 390, 620, 490))
        if '尚未获得技能' in text or '确定要返回' in text:
            s.tap(ctx, 'train.skill_leave', s.LEAVE)
            s.wait(ctx, (s.TRAIN_END,))
            return
        sleep(.15)
    raise s.Review('技能页未退出')


def _option(ctx, frame, spec, selected):
    awaken = spec == s.TRAIN_AWAKEN
    left, width, names = (35, 80, ('evo_radio', 'awaken_radio')) if awaken else (30, 90, ('evo_check',))
    gray = to_gray_f32(frame[200:1080, left:left+width])
    if np.shares_memory(gray, frame):
        gray = gray.copy()
    loaded, points = False, []
    for name in names:
        anchor = ScreenAnchor(f'train/{name}.png', (0, 0, width, 880), .9)
        for _ in range(14):
            try:
                score, (x, y, w, h) = ctx.engine.matcher.match_anchor(gray, anchor)
            except FileNotFoundError:
                break
            loaded = True
            if score < anchor.threshold:
                break
            gray[y:y+h] = 0
            cy = 200 + y + h // 2
            if any(abs(cy-p) <= 60 for p in selected):
                continue
            points.append((left + x + w // 2, cy))
    if not loaded:
        raise s.Review('缺少进化选项模板')
    for x, cy in sorted(set(points), key=lambda p: p[1]):
        if awaken:
            # 留出字高，避免恰在 ±80 边缘的「不進化」被裁掉。
            _, labels = s.read(ctx, frame, (105, cy-105, 580, 211))
            text = ''.join(normalize_for_match(i.text) for i in labels if abs(i.box[1]+i.box[3]//2-cy) <= 80)
            if not text or '不進化' in text or '不进化' in text:
                continue
        return x, cy


def _confirm_evolution(ctx, frame, text, items):
    if '确定要讓技能照此進化嗎' not in text or any(w in text for w in ('tp', '消耗', '使用', '花费')):
        return False
    buttons = [i for i in items if i.text == '決定' and 445 <= i.box[0] <= 530 and 1140 <= i.box[1] <= 1190]
    if len(buttons) != 1:
        return False
    button = buttons[0]
    if button.score < .9:
        # 绿底白字检测框实测仅 0.687，固定内框单行复读 0.999；不降低危险带阈值。
        checks = ctx.engine.ocr_roi(frame, (476, 1164, 84, 36), only_rec=True)
        if len(checks) != 1 or checks[0].text != '決定' or checks[0].score < .9:
            return False
        button = checks[0]
    x, y, w, h = button.box
    s.tap(ctx, 'train.evo_confirm', (x+w//2, y+h//2))
    return True


EVO_TAP_ROI = (260, 1140, 200, 90)


def _is_evo_animation(ctx, frame, items) -> bool:
    if not any(i.score >= .9 and i.text == '技能進化！' and 800 <= i.box[1] <= 890 for i in items):
        return False

    def has_tap(candidates):
        return any(i.score >= .9 and i.text == 'TAP' and 300 <= i.box[0] <= 340
                   and 1160 <= i.box[1] <= 1205 for i in candidates)

    # 底部宽框截到斜幅大字时会漏掉半透明带上的 TAP。
    return has_tap(items) or has_tap(ctx.engine.ocr_roi(frame, EVO_TAP_ROI, only_rec=False))


def resolve_evolutions(ctx):
    last, selected, decided = None, [], False
    confirmed = False
    # 多项技能会分段播放，留出转场时间，避免连拍残影。
    animated = False
    taps, last_tap_step = 0, -99
    idle = 0
    for step in range(64):
        if idle >= (24 if confirmed or animated else 16):
            break
        idle += 1
        frame, spec = s.observe(ctx, (s.TRAIN_EVO, s.TRAIN_AWAKEN, s.TRAIN_RANK, s.GRADE, s.GRADE_TITLE))
        if spec in (s.TRAIN_RANK, s.GRADE, s.GRADE_TITLE):
            return frame, spec
        if spec != last:
            last, selected, decided = spec, [], False
        if not spec or decided:
            text, items = s.settlement(ctx, frame)
            if s.is_grade(items):
                return frame, None
            if any(t in text for t in ('因子获得', '获得此因子', '報酬', '赛馬娘詳情', '前往主頁面', '历代', '获得宝石')):
                return frame, None
            if _is_evo_animation(ctx, frame, items):
                if taps < 4 and step - last_tap_step >= 3:
                    s.tap(ctx, 'train.evo_animation', (360, 640))
                    taps += 1
                    last_tap_step = step
                    animated = True
                    idle = 0
                sleep(.2)
                continue
            if any(i.score >= .9 and i.text == '確認技能進化' and i.box[1] < 90 for i in items):
                if not confirmed and _confirm_evolution(ctx, frame, text, items):
                    confirmed = True
                    idle = 0
                sleep(.2)
                continue
            buttons = [i for i in items if normalize_for_match(i.text) in ('确认', '決定', '确定')
                       and i.score >= .9 and 410 <= i.box[0] <= 610 and 710 <= i.box[1] <= 850]
            if len(buttons) == 1 and ('進化' in text or '确认' in text or decided) and 'tp' not in text:
                x, y, w, h = buttons[0].box
                s.tap(ctx, 'train.evo_confirm', (x+w//2, y+h//2))
                idle = 0
                spec = last = None
        if decided and spec == s.TRAIN_AWAKEN:
            _scroll(ctx, spec)
            idle = 0
            selected, decided = [], False
        elif spec and not decided:
            point = None if spec == s.TRAIN_EVO and len(selected) == 2 else _option(ctx, frame, spec, selected)
            if point:
                s.tap(ctx, spec, point)
                idle = 0
                selected.append(point[1])
            elif selected or spec == s.TRAIN_AWAKEN:
                s.tap(ctx, spec, (520, 1175))
                idle = 0
                decided = True
        sleep(.2)
    raise s.Review('进化未收敛')
