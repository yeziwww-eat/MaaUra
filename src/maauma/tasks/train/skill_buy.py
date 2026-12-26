from itertools import groupby
from time import sleep

from maauma.tasks.train import screens as s
from maauma.vision.matcher import color_ratio_in_roi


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


def buy_skills(ctx):
    page = (s.SKILL_PAGE,)
    s.wait(ctx, page)
    s.tap(ctx, s.SKILL_PAGE, s.PRESET)
    for point in (s.HINT, s.OK):
        s.wait(ctx, word='靈感Lv', roi=(180, 160, 360, 120))
        s.tap(ctx, 'train.skill_sort', point)
    s.wait(ctx, page)
    s.tap(ctx, s.SKILL_PAGE, s.DESC)
    selected = []
    while True:
        sleep(0.15)
        frame, _ = s.wait(ctx, page)
        y = next((y for y in _plus_rows(frame) if all(abs(y - p) > 35 for p in selected)), None)
        if y is None:
            break
        s.tap(ctx, s.SKILL_PAGE, (652, y))
        selected.append(y)
    if selected:
        s.tap(ctx, s.SKILL_PAGE, s.DECIDE)
        frame, _ = s.wait(ctx, word='確定', roi=(400, 1120, 250, 120))
        s.read(ctx, frame, (60, 370, 600, 670))
        s.tap(ctx, 'train.skill_confirm', s.OK)
        s.wait(ctx, word='關閉', roi=(200, 770, 320, 120))
        s.tap(ctx, 'train.skill_result', s.CLOSE)
        s.wait(ctx, page)
    s.tap(ctx, s.SKILL_PAGE, s.BACK)
    s.wait(ctx, word='尚未獲得技能並將返回首頁', roi=(50, 390, 620, 440))
    s.tap(ctx, 'train.skill_leave', s.LEAVE)


def resolve_evolutions(ctx):
    for _ in range(20):
        frame, spec = s.wait(ctx, (s.TRAIN_EVO, s.TRAIN_AWAKEN, s.TRAIN_RANK))
        if spec == s.TRAIN_RANK:
            return frame
        _, items = s.read(ctx, frame, (60, 1050, 600, 210))
        buttons = [i.box for i in items if i.text.strip() in ('決定', '進化', '確定', '繼續', 'OK')]
        if len(buttons) != 1:
            raise s.Review('进化按钮不唯一')
        x, y, w, h = buttons[0]
        s.tap(ctx, spec, (x + w // 2, y + h // 2))
        sleep(0.2)
    raise s.Review('进化未收敛')
