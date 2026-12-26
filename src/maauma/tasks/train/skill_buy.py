from itertools import groupby
from time import sleep

from maauma.core.text_norm import normalize_for_match
from maauma.tasks._base import ScreenAnchor
from maauma.tasks.train import screens as s
from maauma.vision.matcher import color_ratio_in_roi, frame_diff_score, to_gray_f32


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


def _scroll(ctx, spec):
    ctx.check_cancelled()
    ctx.engine.swipe(360, 900, 360, 620, 350, asserted_screen=spec.screen_id)
    ctx.navigator.record_step()


def _select_skills(ctx):
    selected, previous = [], None
    max_scrolls = 4
    for scrolls in range(max_scrolls + 1):
        sleep(.15)
        frame, _ = s.wait(ctx, (s.SKILL_PAGE,))
        if previous is not None and frame_diff_score(previous, frame, roi=(60, 555, 620, 420)) < .012:
            break
        rows = []
        while (y := next((y for y in _plus_rows(frame) if all(abs(y-p) > 35 for p in rows)), None)):
            s.tap(ctx, s.SKILL_PAGE, (652, y))
            rows.append(y)
            sleep(.15)
            frame, _ = s.wait(ctx, (s.SKILL_PAGE,))
        selected.extend(rows)
        if (scrolls and not rows) or scrolls == max_scrolls:
            break
        previous = frame
        _scroll(ctx, s.SKILL_PAGE)
    return bool(selected)


def _purchase(ctx):
    for _ in range(16):
        frame, _ = s.observe(ctx, ())
        button, _ = s.read(ctx, frame, (400, 1120, 250, 120))
        if button in ('确定', '确定获得'):
            break
        if button == '获得技能':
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
            s.wait(ctx, (s.SKILL_PAGE,))
            return
        if any(normalize_for_match(t) in text for t in ('不會發動', '不会发动')) and warnings < 3:
            s.tap(ctx, 'train.skill_warning', s.OK)
            warnings += 1
    raise s.Review('技能获得结果未确认')


def buy_skills(ctx):
    page = (s.SKILL_PAGE,)
    s.wait(ctx, page)
    s.tap(ctx, s.SKILL_PAGE, s.PRESET)
    for point in (s.HINT, s.OK):
        s.wait(ctx, word='靈感Lv', roi=(180, 160, 360, 120))
        s.tap(ctx, 'train.skill_sort', point)
    s.wait(ctx, page)
    s.tap(ctx, s.SKILL_PAGE, s.DESC)
    if _select_skills(ctx):
        s.tap(ctx, s.SKILL_PAGE, s.DECIDE)
        _purchase(ctx)
    _leave(ctx)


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
    gray = to_gray_f32(frame[200:1080, left:left+width]).copy()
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


def resolve_evolutions(ctx):
    last, selected, decided = None, [], False
    for _ in range(16):
        frame, spec = s.observe(ctx, (s.TRAIN_EVO, s.TRAIN_AWAKEN, s.TRAIN_RANK))
        if spec == s.TRAIN_RANK:
            return frame, spec
        if spec != last:
            last, selected, decided = spec, [], False
        if not spec or decided:
            text, items = s.settlement(ctx, frame)
            if s.is_grade(items):
                return frame, None
            if any(t in text for t in ('因子获得', '获得此因子', '報酬', '詳情', '前往主頁面', '历代', '获得宝石')):
                return frame, None
            buttons = [i for i in items if normalize_for_match(i.text) in ('确认', '決定', '确定')
                       and i.score >= .9 and 410 <= i.box[0] <= 610 and 710 <= i.box[1] <= 850]
            if len(buttons) == 1 and ('進化' in text or '确认' in text or decided) and 'tp' not in text:
                x, y, w, h = buttons[0].box
                s.tap(ctx, 'train.evo_confirm', (x+w//2, y+h//2))
                spec = last = None
        if decided and spec == s.TRAIN_AWAKEN:
            _scroll(ctx, spec)
            selected, decided = [], False
        elif spec and not decided:
            point = None if spec == s.TRAIN_EVO and len(selected) == 2 else _option(ctx, frame, spec, selected)
            if point:
                s.tap(ctx, spec, point)
                selected.append(point[1])
            elif selected or spec == s.TRAIN_AWAKEN:
                s.tap(ctx, spec, (520, 1175))
                decided = True
        sleep(.2)
    raise s.Review('进化未收敛')
