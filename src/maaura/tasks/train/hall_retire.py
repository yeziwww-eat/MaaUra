import re
from time import monotonic, sleep

from maaura.core.device import DeviceConnectionError, JobTimeoutError
from maaura.core.text_norm import normalize_text
from maaura.tasks._base import TaskResult, TaskStatus as Status
from maaura.tasks.train import screens as s
from maaura.tasks.train.plugin import TrainPlugin

# r274 选中帧实测：头像在分数上方约 70px；旧点击偏移 -159 会落在上一行，不能外推。
CELLS = tuple((x, y) for y in (256, 411, 569, 725, 882) for x in (90, 224, 357, 488, 620))
SP = r'(\d{1,3}(?:,\d{3})+)'


def _boxes(items):
    for i in items:
        x, y, w, h = i.box
        yield normalize_text(i.text), x + w // 2, y + h // 2, i.score


def _unique(boxes, word, x, y, dx=35, dy=22, threshold=.9):
    hits = [(a, b, q) for t, a, b, q in boxes if t == word]
    return len(hits) == 1 and abs(hits[0][0]-x) <= dx and abs(hits[0][1]-y) <= dy and hits[0][2] >= threshold


def _candidate(ctx, frame):
    _, items = s.read(ctx, frame, (15, 100, 685, 798))
    scores, locked = {}, set()
    for text, a, b, quality in _boxes(items):
        if re.fullmatch(r'\d{2,3}[,.]\d{3}', text):
            cell = next((p for p in CELLS if abs(a-p[0]) <= 12 and abs(b-p[1]) <= 14), None)
            if not cell or cell in scores or not quality >= .85:
                raise s.Review('分数重复、错位或低置信')
            scores[cell] = int(text[:-4] + text[-3:])
        elif '編組' in text or '编组' in text:
            match = {p for p in CELLS if abs(a-p[0]) <= 70 and 20 <= p[1]-b <= 150}
            if len(match) != 1:
                raise s.Review('编组标记归属不明')
            locked.update(match)
    if len(scores) != 25:
        raise s.Review('殿堂分数网格不完整')
    choices = []
    for x, y in CELLS:
        b, g, r = frame[y-150:y-20, x-70:x+70].astype('int16').T
        orange = (r > 220) & (g < 150) & (b < 95) & (r-g > 90)
        if (x, y) not in locked and orange.sum() < 300:
            choices.append((scores[x, y], x, y))
    if not choices:
        raise s.Review('无非编组候选')
    return min(choices, key=lambda c: c[0])


def _signals(frame):
    b, g, r = frame[1064:1092, 324:344].mean(axis=(0, 1))
    green = r > 170 and g > 200 and b < 190
    b, g, r = frame[:900].astype('int16').transpose(2, 0, 1)
    pink = (r > 220) & (g < 115) & (b >= 95) & (b-g >= 25)
    badges = [(x, y) for x, y in CELLS if pink[y-145:y-94, x-66:x-17].sum() >= 300]
    return green, badges


ASSET = r'(持有SP|金幣|金币)'


def _tight(ctx, frame, roi, threshold=.9):
    items = ctx.engine.ocr_roi(frame, roi, only_rec=True)
    if len(items) == 1 and items[0].score >= threshold:
        return normalize_text(items[0].text)
    return ''


def _count(ctx, frame, boxes, row):
    parts = sorted((x, t, q) for t, x, y, q in boxes if abs(y-row) <= 20)
    if any('ON' in t.upper() for _, t, _ in parts):
        return None
    line = ''.join(t for x, t, q in parts if x < 410 and q >= .85)
    if match := re.fullmatch(r'登錄[数數]门?(\d{3})[/1]340[^\d]*?OFF', line):
        return int(match[1])
    match = re.fullmatch(r'(?:登錄[数數]门?)?(\d{3})[/1]340\D*', line)
    if not match:
        match = re.fullmatch(r'(\d{3})[/1]340', _tight(ctx, frame, (145, row-18, 110, 34), .85))
    if match and _tight(ctx, frame, (322, row-18, 54, 30)) == 'OFF':
        return int(match[1])
    return None


def _preview(text):
    match = re.fullmatch(ASSET + SP + '[▸▶→]?' + SP + r'\(\+(\d+)\)', text)
    if match:
        base, after, gain = (int(n.replace(',', '')) for n in match.groups()[1:])
        if after - base == gain > 0:
            return match[1].replace('金币', '金幣'), base, after, gain
    return None


def _balance(text):
    if match := re.fullmatch(ASSET + SP + '[▸▶→]?-?', text):
        return match[1].replace('金币', '金幣'), int(match[2].replace(',', ''))
    return None


def _asset_row(ctx, frame, boxes, parse, *, confirm=False):
    row = 1061 if confirm else 982
    line = ''.join(t for t, x, y, q in boxes if abs(y-row) <= 21 and q >= .85)
    if value := parse(line):
        return value
    # 左侧图标有时混入资产名；已读到冲突标签时不能改用另一资产。
    label = _tight(ctx, frame, (65, 1040, 95, 40) if confirm else (65, 962, 95, 42))
    if not re.fullmatch(ASSET, label) or any(a.replace('金币', '金幣') != label.replace('金币', '金幣')
                                           for a in re.findall(ASSET, line)):
        return None
    _, values = s.read(ctx, frame, (170, 1040 if confirm else 962, 500, 42))
    return parse(label + ''.join(t for t, x, y, q in _boxes(values) if q >= .85))


def _list(ctx, frame, stage, target=None):
    _, items = s.read(ctx, frame, (0, 0, 235, 65), (12, 888, 696, 235))
    boxes = list(_boxes(items))
    if not _unique(boxes, '殿堂賽馬娘一覽', 94, 28, 65, 30):
        if not _unique(boxes, '殿堂賽馬娘一覽', 94, 28, 65, 30, .8):
            return None
        title = ctx.engine.ocr_roi(frame, (10, 10, 175, 38), only_rec=True)
        if not (len(title) == 1 and title[0].score >= .9 and normalize_text(title[0].text) == '殿堂賽馬娘一覽'):
            return None
    normal = _unique(boxes, '特殊轉籍', 620, 1079)
    if stage != 'result' and normal != (stage == 'entry'):
        return None
    if not _unique(boxes, '轉籍', 438 if normal else 360, 1079):
        return None
    n = _count(ctx, frame, boxes, 988 if normal else 910)
    if n is None:
        return None
    green, badges = _signals(frame)
    if stage == 'selected':
        preview = _asset_row(ctx, frame, boxes, _preview)
        card, base = target
        if n == 340 and green and badges == [card[1:]] and preview and preview[:2] == base:
            if _candidate(ctx, frame) != card:
                raise s.Review('选卡后最低分目标变化')
            return preview
    elif not green and not badges:
        if normal:
            if any(re.search(ASSET, t) for t, x, y, q in boxes if abs(y-982) <= 21):
                return None
        elif not (balance := _asset_row(ctx, frame, boxes, _balance)):
            return None
        if stage == 'result':
            if n not in (339, 340):
                raise s.Review(f'转籍后登记数异常：{n}')
            return n == 339
        if n == 340:
            return True if normal else (_candidate(ctx, frame), balance)
    return None


def _confirm(ctx, frame, preview):
    _, items = s.read(ctx, frame, (270, 25, 180, 75), (45, 270, 630, 650), (10, 1030, 700, 205))
    boxes = list(_boxes(items))
    warning = ''.join(t for t, x, y, q in boxes if abs(y-1115) <= 22 and q >= .85)
    # 绿底白字易漏检，紧框低置信结果仅在其他条件全部成立后采信。
    b, g, r = frame[1165:1195, 400:450].mean(axis=(0, 1))
    return bool(g > 190 and g > r > b and _unique(boxes, '轉籍', 359, 65)
                and '轉籍後的賽馬娘資料將遭到刪除' in warning and _unique(boxes, '取消', 201, 1180)
                and preview and _asset_row(ctx, frame, boxes, _preview, confirm=True) == preview
                and (_unique(boxes, 'OK', 516, 1180, threshold=.8)
                     or _tight(ctx, frame, (460, 1152, 115, 56), .55).upper() == 'OK'))


def _advance(ctx, pos, stage, expected=None):
    s.tap(ctx, 'train.hall.' + stage, pos)
    deadline = monotonic() + (20 if stage == 'result' else 10)
    while monotonic() < deadline:
        frame, _ = s.observe(ctx, ())
        if frame.shape != (1280, 720, 3):
            raise s.Review('殿堂画幅不符')
        value = _confirm(ctx, frame, expected) if stage == 'confirm' else _list(ctx, frame, stage, expected)
        if value:
            return value
        sleep(.15)
    raise s.Review(f'殿堂 {stage} 核验超时，不重试点击')


def handle_limit(ctx, frame, items, payload, *, rehearse=False, from_list=False):
    policy = ctx.settings['hall_limit_policy']
    if policy != 'auto':
        return TaskResult(Status.SKIPPED if policy == 'skip' else Status.NEEDS_REVIEW, '殿堂上限，停止育成')
    if frame.shape != (1280, 720, 3):
        raise s.Review('殿堂画幅不符')
    if rehearse and ctx.settings['dry_run']:
        target = _list(ctx, frame, 'grid')
        if not target:
            raise s.Review('演练需未选中的转籍列表')
        return TaskResult(Status.SKIPPED, '只读演练选卡', payload=payload | {'hall_target': target[0]})
    if not from_list:
        boxes = list(_boxes(items))
        text = ''.join(t for t, x, y, q in boxes if q >= .9)
        if '殿堂賽馬娘上限' not in text or '340/340' not in text or not _unique(boxes, '前往', 517, 818, 33, 30):
            raise s.Review('上限标题、满额或前往按钮未核实')
    if ctx.settings['dry_run']:
        return TaskResult(Status.SKIPPED, '只读演练：请在未选中的转籍列表运行选卡')
    if not ctx.settings['enabled'] or not (TrainPlugin.verified or ctx.allow_unverified is True):
        return TaskResult(Status.SKIPPED, '未启用或未获手动授权，禁止转籍')
    try:
        if not from_list:
            _advance(ctx, (517, 818), 'entry')
        if not from_list or _list(ctx, frame, 'entry'):
            target, base = _advance(ctx, (438, 1079), 'grid')
        elif grid := _list(ctx, frame, 'grid'):
            target, base = grid
        else:
            raise s.Review('非满额殿堂一览页，禁止直接转籍')
        payload['hall_target'] = target
        preview = _advance(ctx, (target[1], target[2]-70), 'selected', (target, base))
        _advance(ctx, (360, 1078), 'confirm', preview)
        payload['hall_ok_attempted'] = True
        _advance(ctx, s.OK, 'result')
    except (DeviceConnectionError, JobTimeoutError) as exc:
        # 育成允许会话重入，但转籍断连后不能让调度器重放不可逆操作。
        raise s.Review(f'转籍设备异常，禁止重试：{exc}') from exc
    return TaskResult(Status.SKIPPED, '转籍一张已核验 340→339，本次未育成', payload=payload)
