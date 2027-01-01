import re
from time import monotonic, sleep

from maaura.core.device import DeviceConnectionError, JobTimeoutError
from maaura.core.text_norm import normalize_text
from maaura.tasks._base import TaskResult
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.train import screens as s
from maaura.tasks.train.plugin import FILTERS, STARS, TrainPlugin
from maaura.vision.common_screens import COMMON_HOME
from maaura.vision.matcher import frame_diff_score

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


def _candidate(ctx, frame, *, require_full_grid=True):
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
        elif re.search(r'\d{4,}|\d+[, .]\d+', text) and any(abs(b-y) <= 14 for _, y in CELLS):
            raise s.Review('分数格式异常')
    if not scores or (require_full_grid and len(scores) != 25) or set(scores) != set(CELLS[:len(scores)]):
        raise s.Review('殿堂分数网格不完整')
    if not locked.issubset(scores):
        raise s.Review('编组卡缺少分数')
    choices = []
    for x, y in CELLS[:len(scores)]:
        b, g, r = frame[y-150:y-20, x-70:x+70].astype('int16').T
        orange = (r > 220) & (g < 150) & (b < 95) & (r-g > 90)
        if (x, y) not in locked and orange.sum() < 300:
            choices.append((scores[x, y], x, y))
    if not choices:
        raise s.Review('无非编组候选')
    return sorted(choices, key=lambda c: c[0]), len(scores)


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


def _count(ctx, frame, boxes, row, *, expect_filter_on=False):
    parts = sorted((x, t, q) for t, x, y, q in boxes if abs(y-row) <= 20)
    wanted, opposite = ('ON', 'OFF') if expect_filter_on else ('OFF', 'ON')
    if any(opposite in t.upper() for _, t, _ in parts):
        return None
    patch = frame[row-18:row+16, 278:401].astype('int16')
    b, g, r = patch.T
    green = ((g > 145) & (g-b > 65) & (g-r > 22)).mean()
    if patch.std() > 10 and (green < .4 if expect_filter_on else green > .05):
        return None
    state = _tight(ctx, frame, (322, row-18, 54, 30)) or _tight(ctx, frame, (329, row-14, 43, 24))
    if state.upper() != wanted:
        return None
    line = ''.join(t for x, t, q in parts if x < 410 and q >= .85)
    match = re.fullmatch(r'(?:登錄[数數]门?)?(\d{3})[/1]340\D*', line)
    if not match:
        match = re.fullmatch(r'(\d{3})[/1]340', _tight(ctx, frame, (115 if row == 988 else 145, row-18, 110, 34), .85))
    if match and int(match[1]) <= 340:
        return int(match[1])
    return None


def _preview(text):
    match = re.fullmatch(ASSET + SP + '[▸▶→]?' + SP + r'\(\+(\d+|\d{1,3}(?:,\d{3})+)\)', text)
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


def _list(ctx, frame, stage, target=None, *, filtered=False, before=None):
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
    n = _count(ctx, frame, boxes, 988 if normal else 910, expect_filter_on=filtered)
    if n is None or (stage != 'result' and before is not None and n != before):
        return None
    green, badges = _signals(frame)
    if stage == 'selected':
        preview = _asset_row(ctx, frame, boxes, _preview)
        cards, base, gain, candidates = target
        if green and set(badges) == {card[1:] for card in cards} and preview and preview[:2] == base:
            if preview[3] <= gain or _candidate(ctx, frame, require_full_grid=not filtered) != candidates:
                raise s.Review('选卡后候选变化或收益未递增')
            return preview
    elif not green and not badges:
        if normal:
            if any(re.search(ASSET, t) for t, x, y, q in boxes if abs(y-982) <= 21):
                return None
        elif not (balance := _asset_row(ctx, frame, boxes, _balance)):
            return None
        if stage == 'result':
            if n not in (before, before-target[1]):
                raise s.Review(f'转籍后登记数异常：{n}')
            return (frame, n, normal) if n != before else None
        if normal:
            return frame, n, normal
        return _candidate(ctx, frame, require_full_grid=not filtered), balance, n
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


def _done(ctx, frame, preview):
    white = frame[801:866, 223:497].min(axis=2) >= 220
    if white.mean() < .70 or _tight(ctx, frame, (294, 396, 132, 36)) != '轉籍完畢':
        return False
    s.read(ctx, frame, (40, 450, 640, 330))
    asset, base, after, gain = preview
    body = _tight(ctx, frame, (225, 581, 270, 31)).translate(str.maketrans('过转获币', '過轉獲幣'))
    label = _tight(ctx, frame, (112, 665, 52, 30)).replace('金币', '金幣')
    amount = _tight(ctx, frame, (277, 663, 248, 33))
    return (body == '已透過轉籍獲得以下' + asset.removeprefix('持有') and label in (asset, asset.removeprefix('持有'))
            and after-base == gain > 0 and amount in (f'{after:,}(+{gain})', f'{after:,}(+{gain:,})')
            and _tight(ctx, frame, (323, 815, 75, 38)) == '關閉')


def _capture(ctx):
    frame, _ = s.observe(ctx, ())
    if frame.shape != (1280, 720, 3):
        raise s.Review('殿堂画幅不符')
    return frame


def _advance(ctx, pos, stage, expected=None, *, filtered=False, before=None):
    s.tap(ctx, 'train.hall.' + stage, pos)
    closed_done = False
    deadline = monotonic() + (20 if stage == 'result' else 10)
    while monotonic() < deadline:
        frame = _capture(ctx)
        if stage == 'result' and not closed_done and _done(ctx, frame, expected[0]):
            s.tap(ctx, 'train.hall.done', (360, 834))
            closed_done = True
            continue
        value = (_confirm(ctx, frame, expected) if stage == 'confirm' else
                 _list(ctx, frame, stage, expected, filtered=filtered, before=before))
        if value:
            return value
        sleep(.15)
    raise s.Review(f'殿堂 {stage} 核验超时，不重试点击')


def _dialog(ctx, frame):
    return (_tight(ctx, frame, (294, 47, 133, 38)) == '顯示設定'
            and _tight(ctx, frame, (494, 123, 75, 33)) == '篩選')


def _reset_visible(ctx, frame):
    return _tight(ctx, frame, (461, 1057, 151, 32)) == '重置篩選項目'


def _open_reset(ctx):
    s.tap(ctx, 'train.hall.entry', (461, 987))
    switched = False
    deadline = monotonic()+8
    while monotonic() < deadline:
        frame = _capture(ctx)
        if _dialog(ctx, frame):
            if _reset_visible(ctx, frame):
                s.tap(ctx, 'train.hall.filter', (536, 1073))
                sleep(.4)
                return _capture(ctx)
            if not switched:
                s.tap(ctx, 'train.hall.settings', (530, 139))
                switched = True
        sleep(.15)
    raise s.Review('未确认筛选重置入口')


def _checked(frame, x, y, radius=17):
    b, g, r = frame[y-radius:y+radius, x-radius:x+radius].astype('int16').T
    return bool(((g > 160) & (g-b > 70) & (g-r > 20)).mean() >= .12)


STAR_GROUP = '基礎能力因子篩選條件'


def _locate(items, group, opt):
    lines = [(normalize_text(i.text), i.box[0], i.box[1]+i.box[3]//2) for i in items if i.score >= .85]
    title = '我的最愛圖示' if group == '我的最愛' else group
    headings = [y for t, x, y in lines if t.removeprefix('Q').strip() == title and x < 200]
    if len(headings) != 1:
        return None
    top = headings[0]
    end = min([y for t, x, y in lines if y > top and t == '設定中的圖示'] + [top+165])
    hits = []
    for text, tx, cy in lines:
        if not (185 <= cy <= 1020 and top+25 < cy < end):
            continue
        if group == '我的最愛' and (opt != '未設定' or tx >= 250):
            continue
        if group == '備忘錄':
            if not (tx < 250 if opt == '設定中' else tx > 250):
                continue
            text = text.removeprefix('備忘錄')
        if group == STAR_GROUP:
            text = text.removeprefix('僅')
        if text != opt and not (opt == '一哩' and text == '哩' and 315 <= tx <= 410):
            continue
        cx = min((70, 295, 521), key=lambda c: abs(c-(tx-32)))
        if 0 < tx-cx < 85 and (group != STAR_GROUP or cx == (70, 295, 521)[STARS.index(opt)]):
            hits.append((cx, cy))
    return hits[0] if len(hits) == 1 else None


def _star_position(ctx, frame, items, opt):
    # 三星文字常被检测器整块漏掉，用同组默认项锚定行，再纯识别右列。
    anchor = _locate(items, STAR_GROUP, STARS[0])
    if anchor and opt == STARS[2]:
        y = anchor[1]
        if _tight(ctx, frame, (555, y-18, 105, 35)) in ('僅★★★', '★★★'):
            return 521, y


def _wait_scroll_stable(ctx, frame, *, timeout=4.5):
    deadline, stable = monotonic() + timeout, 0
    while monotonic() < deadline:
        sleep(.15)
        nxt = _capture(ctx)
        diff = frame_diff_score(frame, nxt, roi=(17, 168, 672, 872))
        stable = stable + 1 if diff < .008 else 0
        if stable >= 2:
            return nxt
        frame = nxt
    raise s.Review('筛选列表滚动未稳定')


def _select_filters(ctx, frame):
    pending = []
    for k, (group, _) in FILTERS.items():
        pending.extend((group, opt) for opt in ctx.settings[k])
        if k == 'hall_filter_basic_factors' and ctx.settings[k]:
            pending.append((STAR_GROUP, ctx.settings['hall_filter_star']))
    still = 0
    for page in range(7):
        if not _dialog(ctx, frame) or not _reset_visible(ctx, frame):
            raise s.Review('筛选页已变化')
        _, items = s.read(ctx, frame, (16, 168, 675, 872))
        for group, opt in pending.copy():
            pos = _locate(items, group, opt)
            if not pos and group == STAR_GROUP:
                pos = _star_position(ctx, frame, items, opt)
            if not pos:
                continue
            radio = group == STAR_GROUP
            radius = 12 if radio else 17
            if radio and opt == STARS[0]:
                confirmed = _checked(frame, *pos, radius) and _dialog(ctx, frame)
            else:
                if _checked(frame, *pos, radius):
                    raise s.Review('筛选重置后仍有选中项')
                s.tap(ctx, 'train.hall.filter', pos)
                # 绿勾动画可能滞后，补点反而会取消选择。
                confirmed = False
                check_deadline = monotonic() + 1.5
                while monotonic() < check_deadline:
                    sleep(.15)
                    frame = _capture(ctx)
                    if _checked(frame, *pos, radius) and _dialog(ctx, frame):
                        confirmed = True
                        break
            if not confirmed:
                raise s.Review(f'筛选勾选项未确认：{opt}')
            pending.remove((group, opt))
        if not pending:
            return frame
        if page == 6 or still >= 2:
            break
        ctx.check_cancelled()
        ctx.engine.swipe(360, 780, 360, 420, 800, asserted_screen='train.hall.filter')
        ctx.navigator.record_step()
        before_scroll = frame
        sleep(.25)
        frame = _wait_scroll_stable(ctx, _capture(ctx))
        still = still+1 if frame_diff_score(before_scroll, frame, roi=(17, 168, 672, 872)) < .005 else 0
    raise s.Review('存在未命中的筛选条件，中止')


def _apply_filter(ctx, before, *, enabled):
    frame = _open_reset(ctx)
    if enabled:
        frame = _select_filters(ctx, frame)
    b, g, r = frame[1165:1195, 400:450].mean(axis=(0, 1))
    if not (_dialog(ctx, frame) and _reset_visible(ctx, frame) and g > 190 and g > r > b
            and _tight(ctx, frame, (477, 1160, 84, 42), .65).upper() == 'OK'):
        raise s.Review('筛选 OK 未确认')
    return _advance(ctx, (518, 1181), 'entry', filtered=enabled, before=before)


def _reset_filter_to_off(ctx, before=None):
    return _apply_filter(ctx, before, enabled=False)


def _targets(ctx, candidates, filtered):
    choices, total = candidates
    expected = ctx.settings['hall_filter_expected_count']
    if filtered and expected:
        if total == 25:
            if expected < 25:
                raise s.Review(f'筛选命中数至少 25，大于预期 {expected}，停止退役')
            raise s.Review('筛选结果满一屏 25 匹，无法精确校验预期总数，安全停手')
        if total != expected:
            raise s.Review(f'筛选命中数 {total} 与预期 {expected} 不符，停止退役')
    return choices[:ctx.settings['hall_retire_count']]


def _retire(ctx, grid, payload, filtered, targets):
    candidates, base, before = grid
    gain = 0
    for index, (_, x, y) in enumerate(targets, 1):
        expected = targets[:index], base, gain, candidates
        preview = _advance(ctx, (x, y-70), 'selected', expected, filtered=filtered, before=before)
        gain = preview[3]
    _advance(ctx, (360, 1078), 'confirm', preview)
    payload['hall_ok_attempted'] = True
    result = _advance(ctx, s.OK, 'result', (preview, len(targets)), filtered=filtered, before=before)
    payload.update(hall_retired=len(targets), hall_count_after=result[1])
    return result


def _finish(ctx, result, payload, filtered, resume):
    frame, after, normal = result
    if not normal and (filtered or resume):
        frame, _, _ = _advance(ctx, (78, 1079), 'entry', filtered=filtered, before=after)
    if filtered:
        frame, _, _ = _reset_filter_to_off(ctx, after)
    count = payload['hall_retired']
    reason = f'转籍{"一" if count == 1 else count}张已核验 340→{after}，本次未育成'
    if resume:
        _, buttons = s.read(ctx, frame, (270, 1150, 180, 120))
        if _unique(list(_boxes(buttons)), '主頁面', 360, 1248, threshold=.85):
            s.tap(ctx, 'train.hall.entry', (360, 1210))
            try:
                s.wait(ctx, (COMMON_HOME,), timeout=15)
            except s.Review:
                reason += '，返回主页超时'
            else:
                payload['hall_home'] = True
    return TaskResult(Status.SKIPPED, reason, payload=payload)


def handle_limit(ctx, frame, items, payload, *, rehearse=False, from_list=False):
    policy = ctx.settings['hall_limit_policy']
    if policy not in ('auto', 'filter'):
        return TaskResult(Status.SKIPPED if policy == 'skip' else Status.NEEDS_REVIEW, '殿堂上限，停止育成')
    if frame.shape != (1280, 720, 3):
        raise s.Review('殿堂画幅不符')
    filtered = policy == 'filter'
    dry = ctx.settings['dry_run']
    if filtered and not any(ctx.settings[k] for k in FILTERS):
        raise s.Review('筛选退役至少需勾选 1 项筛选条件')
    from_list = from_list or (rehearse and dry)
    if not from_list:
        boxes = list(_boxes(items))
        text = ''.join(t for t, x, y, q in boxes if q >= .9)
        if '殿堂賽馬娘上限' not in text or '340/340' not in text or not _unique(boxes, '前往', 517, 818, 33, 30):
            raise s.Review('上限标题、满额或前往按钮未核实')
    if dry and not from_list and not filtered:
        return TaskResult(Status.SKIPPED, '只读演练：请在未选中的转籍列表运行选卡')
    if not dry and (not ctx.settings['enabled'] or not (TrainPlugin.verified or ctx.allow_unverified is True)):
        return TaskResult(Status.SKIPPED, '未启用或未获手动授权，禁止转籍')
    try:
        before = None if dry and from_list else 340
        entry = (_list(ctx, frame, 'entry', before=before) if from_list else
                 _advance(ctx, (517, 818), 'entry', before=before))
        grid = None if entry else _list(ctx, frame, 'grid', before=before)
        if not entry and not grid:
            raise s.Review('殿堂列表或登记数未确认')
        before = entry[1] if entry else grid[2]
        if filtered:
            if grid:
                _advance(ctx, (78, 1079), 'entry', before=before)
            _apply_filter(ctx, before, enabled=True)
            payload['hall_filter_applied'] = True
        if entry or filtered:
            grid = _advance(ctx, (438, 1079), 'grid', filtered=filtered, before=before)
        targets = _targets(ctx, grid[0], filtered)
        payload.update(hall_target=targets[0], hall_targets=targets)
        if dry:
            if entry or filtered:
                _advance(ctx, (78, 1079), 'entry', filtered=filtered, before=before)
            if filtered:
                _reset_filter_to_off(ctx, before)
            return TaskResult(Status.SKIPPED, '只读演练选卡', payload=payload)
        result = _retire(ctx, grid, payload, filtered, targets)
        return _finish(ctx, result, payload, filtered, not from_list)
    except (DeviceConnectionError, JobTimeoutError) as exc:
        # 育成允许会话重入，但转籍断连后不能让调度器重放不可逆操作。
        raise s.Review(f'转籍设备异常，禁止重试：{exc}') from exc
