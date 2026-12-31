import re
import time
from dataclasses import dataclass, replace

from maaura.core.text_norm import normalize_for_match
from maaura.tasks.legend_race.plugin import CHARACTERS
from maaura.tasks.legend_race.screens import (
    RESUME_BTN_ROI, RESUME_TITLE_ROI, hub_match as _hub_match,
    DATE_CHANGED, LEGEND_ENTRY, LEGEND_LIST,
)
from maaura.vision.common_screens import COMMON_RACE_SKIP, COMMON_REDLINE_SPECS, race_skip_bright
from maaura.vision.matcher import MatchResult
from maaura.vision.redline import RedlineViolationError, check_spend_guard


class _Skip(Exception):
    pass


def _guard(ctx, text):
    verdict = check_spend_guard(text)
    if verdict.blocked:
        try:
            ctx.engine.dump_failure_frames('legend_redline', runtime_root=ctx.runtime_root)
        except OSError as exc:
            raise RedlineViolationError(verdict) from exc
        raise RedlineViolationError(verdict)


def _check_ticket_text(ctx, text):
    _guard(ctx, text)
    text = ''.join(text.split()).replace('／', '/')
    if re.search(r'剩[餘余].*0|0/1|[寶宝]石|恢[復复]|道具|消耗', text):
        raise _Skip('免费传奇券不足或存在消费提示')
    return text


def _is_blank(text: str) -> bool:
    return not re.search(r'[\u4e00-\u9fff0-9A-Za-z]', text)


def _ticket(ctx, page, *, resumed=False, from_opponent=False, modal=False):
    if modal:
        # 2.30.5 选马页用赛道详情替代券数，只有对手页已核券才能沿用。
        top = _check_ticket_text(ctx, ctx.engine.ocr_roi_text(page.frame, (604, 9, 82, 30), only_rec=True) or '')
        label = _label(top).replace('詳', '详')
        if top == '1/1' or (from_opponent and (_is_blank(label) or label in ('赛道详情', '赛场详情'))):
            return True
        raise _Skip('选马页顶部免费券无法核验')
    roi = (360, 210, 340, 50) if page.match.screen_id == LEGEND_LIST.screen_id else (330, 956, 360, 54)
    text = ctx.engine.ocr_roi_text(page.frame, roi, only_rec=True)
    if resumed:
        _guard(ctx, text or '')
        return
    text = _check_ticket_text(ctx, text or '')
    if text == '1/1' or re.fullmatch(r'(?:今日)?剩[餘余](?:次[數数][:：]?1(?:/1)?|[:：]?1/1)', text):
        return True
    # 模态框背后的顶栏已模糊，不能把它当作新的券数证据。
    if from_opponent and page.match.screen_id == LEGEND_ENTRY.screen_id:
        if _is_blank(text):
            return False
    else:
        top = _check_ticket_text(ctx, ctx.engine.ocr_roi_text(page.frame, (604, 9, 82, 30), only_rec=True) or '')
        if top == '1/1':
            return True
        if from_opponent and not text and not top:
            return False
    raise _Skip('免费传奇券不足或无法核验' if text else '免费传奇券不可读')


def _items(ctx, page, roi):
    # 多行必须检测文字框，单行识别不提供可点击的行坐标。
    items = ctx.engine.ocr_roi(page.frame, roi, only_rec=False)
    _guard(ctx, ' '.join(i.text for i in items))
    return items


def _label(text):
    return normalize_for_match(text).translate(str.maketrans('戰內傳', '战内传'))


def _locate(items, roi, labels, *, first=False):
    labels = tuple(map(_label, labels))
    hits = [i for i in items if i.score >= .9 and _label(i.text) in labels]
    if not hits or (not first and len(hits) != 1):
        raise _Skip('未找到明确可用目标或按钮')
    hit = min(hits, key=lambda i: (labels.index(_label(i.text)), i.box[1]))
    x, y, w, h = hit.box
    if not (0 < w and 0 < h and roi[0] <= x < x+w <= roi[0]+roi[2]
            and roi[1] <= y < y+h <= roi[1]+roi[3]):
        raise _Skip('目标框越界')
    return x + w//2, y + h//2


def _col(item):
    x = item.box[0] + item.box[2] // 2
    return 0 if x < 245 else 1 if x < 475 else 2


def _card_name(ctx, page, badge, items, labels, x):
    y, c = badge.box[1], _col(badge)
    noise = r'NEW|VS|距離|開放|還剩|★|可[綻绽]放|篩選|競賽新增順序|升序|降序'
    names = [i for i in items if _col(i) == c and y-10 <= i.box[1] <= y+185
             and i.text.strip() not in labels and re.search(r'[\u4e00-\u9fff]', i.text)
             and not re.search(noise, i.text, re.I)]
    if names:
        return min(names, key=lambda i: i.box[1]).text.strip()
    # 第三排白底赛名被列表 ROI 截断，艺术字低置信时仅补读本列。
    if y+145 > 965 and y+147 <= 1027:
        line = ctx.engine.ocr_roi(page.frame, (x-44, y+115, 92, 32), only_rec=True)
        _guard(ctx, ' '.join(i.text for i in line))
        if not line:
            raise _Skip('同排多个传奇目标，无法核验本列赛名')
        if len(line) == 1 and line[0].score >= .9 and not re.search(noise, line[0].text, re.I):
            return line[0].text
    # 浮条遮挡时只记录真实徽标和位置，不把低置信的乱码当作对手名。
    return f'col{c}_{y}_{badge.text.strip()}'


def _grid_items(ctx, page, roi):
    return [i for i in _items(ctx, page, roi) if i.score >= .9 and i.box[1]+i.box[3]//2 < 955]


def _candidates(ctx, page, roi, sequence):
    items = _grid_items(ctx, page, roi)
    labels = ('未首通', 'NEW', '可挑戰')
    badges = [i for i in items if i.text.strip() in labels]
    # 双锚点先于自动滚动结束，不能沿用过渡帧的券数和坐标。
    deadline = time.monotonic() + 2.5
    while not badges and time.monotonic() + .25 <= deadline:
        if sequence and any(i.text.strip() in CHARACTERS for i in items):
            break
        ctx.check_cancelled()
        time.sleep(.25)
        frame = ctx.engine.capture(tag='legend_race')
        hit = _hub_match(ctx, frame, DATE_CHANGED, LEGEND_LIST)
        if not hit or hit.screen_id != LEGEND_LIST.screen_id:
            raise _Skip('补采时无法核实传奇列表')
        page = replace(page, frame=frame, match=hit)
        _ticket(ctx, page)
        items = _grid_items(ctx, page, roi)
        badges = [i for i in items if i.text.strip() in labels]
    grid = len({_col(i) for i in badges}) > 1 or any('距離' in i.text for i in items)
    seen = set()
    for badge in sorted(badges, key=lambda i: (i.box[1] // 60, _col(i), i.box[1])):
        if not sequence and badge.text.strip() == '可挑戰':
            continue
        pos = _locate([badge], roi, labels)
        y, c = badge.box[1], _col(badge)
        if grid:
            x = (135, 360, 585)[c]
            name = _card_name(ctx, page, badge, items, labels, x)
            pos = x, min(y+55, 940)
        else:
            names = {i.text.strip() for i in items if abs(i.box[1]-y) <= 48 and i.text.strip() not in labels}
            name = names.pop() if len(names) == 1 else ''
        if name:
            seen.add(name)
            yield name, pos
    # 已首通卡可能没有 NEW，只接受明确识别的角色，不将赛道或筛选文字当成卡片。
    if sequence:
        for item in items:
            name = item.text.strip()
            if name in CHARACTERS and name not in seen:
                yield name, _locate(items, roi, (name,))


def _target(ctx, page, settings, failed):
    roi = (30, 260, 660, 705)
    if settings['mode'] == 'target_name':
        name = settings['target_preset'] or settings['target_name'].strip()
        if name in failed:
            raise _Skip('指定赛事已标记跳过')
        return name, _locate(_grid_items(ctx, page, roi), roi, (name,)), None
    sequence = settings['mode'] == 'sequence'
    candidates = _candidates(ctx, page, roi, sequence)
    if sequence:
        ordered = sorted(candidates, key=lambda pair: (pair[1][1] // 60, pair[1][0], pair[1][1]))
        if not ordered:
            raise _Skip('未找到明确可用的轮换赛事')
        start = settings['sequence_cursor'] % len(ordered)
        candidates = ordered[start:] + ordered[:start]
    first = None
    for offset, (name, pos) in enumerate(candidates):
        cursor = (start + offset + 1) % len(ordered) if sequence else None
        if name not in failed:
            return name, pos, cursor
        if not first:
            first = name, pos, cursor
    if first and settings['retry_skipped_on_cycle']:
        failed.clear()
        return first
    raise _Skip('未找到明确可用的未跳过赛事')


_LOSS = re.compile(r'LOSE|[敗败]北|(?<!\d)(?:[2-9]|1[0-8])[名着]')


def _result(text, name, failed, payload):
    text = ''.join(text.split()).upper() if text else ''
    if _LOSS.search(text):
        failed.append(name)
        message = f'每日传奇竞赛「{name}」跑输，已自动标记下次跳过（可在配置清空重试）'
        payload.update(lost_target=name, alert=dict(level='warning', message=message))
    elif not re.search(r'WIN|[勝胜]利|(?<!\d)1[名着]', text):
        payload['alert'] = dict(level='error', message='每日传奇竞赛胜负不可读，请检查赛果')
    if 'lost_target' in payload or 'cleared_failed_skip' in payload:
        payload.update(failed_skip=failed, persist_settings={'failed_skip': ','.join(failed)})


def _is_resume_dialog(ctx, frame):
    title = ctx.engine.ocr_roi_text(frame, RESUME_TITLE_ROI, only_rec=True) or ''
    _guard(ctx, title)
    if _label(title) != '继续竞赛':
        return None
    # 绿底白字检测仅得 0.8688；只允许唯一同文按钮在原框单行复核。
    for only_rec in (False, True):
        buttons = ctx.engine.ocr_roi(frame, RESUME_BTN_ROI, only_rec=only_rec)
        _guard(ctx, ' '.join(i.text for i in buttons))
        if len(buttons) != 1 or _label(buttons[0].text) != '继续':
            return None
        if buttons[0].score >= .9:
            _locate(buttons, RESUME_BTN_ROI, ('继续',))
            return MatchResult('legend_race.resume', buttons[0].score, RESUME_BTN_ROI, 1, False)
    return None


@dataclass(frozen=True, slots=True)
class _PreLineup(MatchResult):
    title: str = ''


def _is_pre_lineup(ctx, frame):
    # 未扣券的缓存名单有返回和繼續；已扣券名单只有居中的參賽！。
    # 整块徽标和绿钮的边框会干扰单行识别，实机宽框曾将「繼續」读作「-繼網」。
    anchors = (((210, 65, 370, 48), r'[\u4e00-\u9fff（）() ]{2,30}HARD'),
               ((40, 77, 46, 25), 'EX'), ((20, 1135, 130, 80), '返回'),
               ((310, 1155, 100, 40), '繼續'))
    hits = []
    for roi, pattern in anchors:
        items = ctx.engine.ocr_roi(frame, roi, only_rec=True)
        _guard(ctx, ' '.join(i.text for i in items))
        if len(items) != 1 or not items[0].score >= .95 or not re.fullmatch(pattern, items[0].text):
            return None
        hits.append(items[0])
    return _PreLineup('legend_race.pre_lineup', min(i.score for i in hits), anchors[-1][0], 1, title=hits[0].text)


def _click(ctx, pos, screen):
    ctx.check_cancelled()
    ctx.engine.tap(*pos, asserted_screen=screen, allow_danger_band=1090 <= pos[1] <= 1265)
    ctx.navigator.record_step()


def _lineup(ctx, frame, button):
    # 接管后名单的「參賽！」不是花券确认；必须同时看到赛名、己方标记与居中单按钮。
    x, y, w, h = button.box
    if not (300 <= x < x+w <= 420 and 1140 <= y < y+h <= 1200):
        return None
    title = ctx.engine.ocr_roi_text(frame, (210, 65, 370, 48), only_rec=True) or ''
    marker = ctx.engine.ocr_roi_text(frame, (300, 818, 250, 50), only_rec=True) or ''
    _guard(ctx, title + marker)
    if marker == '自主訓練賽馬娘' and re.fullmatch(r'[\u4e00-\u9fff（）() ]{2,30}HARD', title):
        return title


def _item_confirm(ctx, frame):
    def read(roi):
        text = ctx.engine.ocr_roi_text(frame, roi, only_rec=True) or ''
        _guard(ctx, text)
        return text

    if read((250, 300, 220, 56)) != '選擇道具' or read((250, 415, 220, 48)) != '請選擇道具':
        return False
    row = ctx.engine.ocr_roi_text(frame, (60, 822, 600, 134), only_rec=False) or ''
    _guard(ctx, row)
    for x in (248, 380):
        slot = frame[712:800, x:x+92, :3]
        if slot.shape != (88, 92, 3) or not (slot.mean(axis=(0, 1)).min() > 235 and slot.std() < 12):
            raise _Skip('選擇道具页已有道具被选中，停止出赛')
    buttons = read((120, 880, 170, 60)), read((440, 870, 140, 48)), read((455, 912, 115, 32))
    if buttons != ('取消', '參賽！', '消耗1') or re.search(r'[寶宝]石|[TR]P|恢[復复]|金幣', row, re.I):
        raise _Skip('選擇道具页按钮或消耗异常')
    # 斜杠曾被识别为数字 1，四个数字和两个券图标必须分别成立。
    digits = tuple(read((x, 829, w, 34)) for x, w in ((331, 20), (366, 20), (422, 24), (458, 24)))
    if digits != ('1', '1', '0', '1'):
        raise _Skip('選擇道具页免费传奇券核验失败')
    for x, y, w, h in ((186, 830, 36, 34), (396, 912, 42, 32)):
        icon = frame[y:y+h, x:x+w, :3].astype(int)
        red = (icon[:, :, 2] > 140) & (icon[:, :, 2] - icon[:, :, 0] > 40)
        if icon.shape != (h, w, 3) or red.mean() < .08:
            raise _Skip('選擇道具页免费传奇券核验失败')
    _click(ctx, (513, 910), 'legend_race.item_confirm')
    return True


def _paddock(ctx, frame, playback):
    # 扣券后可能停在展示页；灰色「觀看結果」带锁，只有右侧绿钮能进入演出。
    if 'paid_lineup' in playback:
        return False
    if 'paddock' in playback:
        if frame[1145:1200, 230:490, 1].mean() < 185:
            return False
        buttons = ctx.engine.ocr_roi(frame, (180, 1090, 540, 155), only_rec=False)
        _guard(ctx, ' '.join(i.text for i in buttons))
        if len(buttons) != 1 or buttons[0].text != '參賽！' or not buttons[0].score >= .95:
            return False
        pos = _locate(buttons, (300, 1140, 120, 60), ('參賽！',))
        title = ctx.engine.ocr_roi_text(frame, (210, 65, 370, 48), only_rec=True)
        badge = ctx.engine.ocr_roi_text(frame, (40, 77, 46, 25), only_rec=True)
        _guard(ctx, (title or '') + (badge or ''))
        if not title or _label(title) != _label(playback['paddock']) or badge != 'EX':
            return False
        _click(ctx, pos, 'legend_race.paid_lineup')
        playback['paid_lineup'] = True
        return True
    blue, green, red = frame[1145:1200, 380:550, :3].mean(axis=(0, 1))
    if not (green > 185 and green - blue > 100 and green - red > 30):
        return False
    anchors = (((380, 1148, 170, 55), '前往競賽'), ((175, 1148, 155, 55), '觀看結果'),
               ((32, 1150, 90, 50), '返回'), ((170, 20, 380, 50), r'[\u4e00-\u9fff（）() ]{2,30}HARD'))
    for roi, pattern in anchors:
        items = ctx.engine.ocr_roi(frame, roi, only_rec=True)
        _guard(ctx, ' '.join(i.text for i in items))
        if len(items) != 1 or not items[0].score >= .95 or not re.fullmatch(pattern, items[0].text):
            return False
    if 'pre_lineup' in playback and _label(items[0].text) != _label(playback['pre_lineup']):
        raise _Skip('展示页赛事与出赛名单不一致')
    _click(ctx, (464, 1174), 'legend_race.paddock')
    playback['paddock'] = items[0].text
    return True


def _settlement(ctx, frame, stage, playback, skips=None):
    def read(roi):
        text = ctx.engine.ocr_roi_text(frame, roi, only_rec=True) or ''
        _guard(ctx, text)
        return ''.join(text.split())

    if stage == 'race' and read((230, 820, 260, 50)) == '新的獎盃已置於獎盃室':
        if read((260, 610, 270, 45)).startswith('傳奇競賽VS') and read((300, 890, 120, 55)) == '關閉':
            _click(ctx, (360, 918), 'legend_race.trophy')
            return 'trophy'
    elif stage in ('race', 'trophy', 'summary'):
        title = read((135, 25, 510, 36))
        won = title.startswith('恭喜獲勝')
        if not won and not _LOSS.search(title):
            if stage == 'summary':
                return None
            if 'item_confirmed' in playback or 'resumed_race' in playback:
                if stage == 'race' and _paddock(ctx, frame, playback):
                    return stage
                stage = _return_from_opponent(ctx, read, stage, playback)
            if stage == 'race' and skips is not None and len(skips) < 8 and (
                    not skips or time.monotonic() - skips[-1] >= 1.5):
                hit = ctx.engine.match(frame, (COMMON_RACE_SKIP,), redline_specs=COMMON_REDLINE_SPECS)
                if hit and hit.screen_id == COMMON_RACE_SKIP.screen_id and race_skip_bright(frame):
                    _click(ctx, (561, 1223), hit.screen_id)
                    skips.append(time.monotonic())
            return stage
        # 下沿的背景字会被识别成第三个按钮，且拉低「繼續」的置信度。
        buttons = ctx.engine.ocr_roi(frame, (80, 1140, 560, 70), only_rec=False)
        _guard(ctx, ' '.join(i.text for i in buttons))
        texts = [i.text for i in buttons if i.score >= .9]
        if len(texts) == len(buttons) and (texts == ['名次表', '繼續'] or (not won and texts == ['繼續'])):
            pos = _locate(buttons, (400, 1140, 230, 80), ('繼續',))
            if stage == 'summary':
                return MatchResult('legend_race.summary', 1, (400, 1140, 230, 80), 1, False)
            stage = 'victory' if won else 'defeat'
            playback['outcome'] = 'WIN' if won else title
            _click(ctx, pos, 'legend_race.' + stage)
            return stage
    elif stage == 'defeat' or (stage == 'victory' and read((28, 513, 78, 26)) == '勝利報酬'):
        if read((28, 321, 78, 26)).endswith('報酬') and read((300, 1150, 120, 55)) == '繼續':
            _click(ctx, (360, 1178), 'legend_race.reward')
            return 'reward'
    if stage in ('reward', 'defeat', 'victory'):
        return _return_from_opponent(ctx, read, stage, playback)
    return None if stage == 'summary' else stage


def _return_from_opponent(ctx, read, stage, playback):
    if read((15, 10, 145, 36)) == '每日傳奇競賽':
        if read((40, 1060, 74, 40)) == '返回':
            # 直接返回时没有胜负证据，交给赛果判定提示复核。
            playback.setdefault('outcome', None)
            _click(ctx, (75, 1078), 'legend_race.opponent')
            return 'returning'
    elif stage == 'reward' and 'sale_cancelled' not in playback and read((240, 387, 240, 52)) == '限時特賣開放':
        if read((140, 809, 125, 50)) == '取消' and read((410, 805, 215, 55)) == '前往限時特賣':
            _click(ctx, (200, 834), 'legend_race.sale_cancel')
            playback['sale_cancelled'] = True
            # 取消特卖后仍停在原奖励页，须重新核验奖励与继续按钮。
            return 'victory' if playback['outcome'] == 'WIN' else 'defeat'
    return stage


def _opponent(ctx, frame):
    # 三列 NEW 卡先进入对手页，红色 HARD 赛事行并不是出赛确认框。
    card = frame[640:740, 45:245, :3]
    if not card.size or ((card[:, :, 2] > 180) & (card[:, :, 1] < 155)).mean() < .45:
        return None
    title = ctx.engine.ocr_roi_text(frame, (12, 10, 150, 40), only_rec=True) or ''
    _guard(ctx, title)
    if title != '每日傳奇競賽':
        return None
    roi = (30, 610, 660, 148)
    text = ctx.engine.ocr_roi_text(frame, roi, only_rec=False) or ''
    _guard(ctx, text)
    if not ('HARD' in text and '主要報酬' in text and re.search(r'(草地|沙地)\s*\d{4}m', text)):
        return None
    # 淡入时斜杠可能被读成 1，等下一帧重新核验，不推断券数。
    ticket = _check_ticket_text(ctx, ctx.engine.ocr_roi_text(frame, (604, 9, 82, 30), only_rec=True) or '')
    if ticket == '1/1':
        return MatchResult('legend_race.opponent', 1, roi, 1, False)
    return None


def _playback(ctx, frame, playback, last):
    # 限于演出底部，避免把尚未消失的存档「繼續」再次点击。
    roi = (180, 1090, 540, 155)
    items = ctx.engine.ocr_roi(frame, roi, only_rec=False)
    _guard(ctx, ' '.join(i.text for i in items))
    labels = tuple(map(_label, ('觀看結果', '观看结果', '快進', '快进', '继续')))
    if len(items) == 1 and items[0].score >= .9:
        label = _label(items[0].text)
        if items[0].text == '參賽！' and 'lineup' not in playback:
            if title := _lineup(ctx, frame, items[0]):
                playback.update(lineup=True, resumed_race=title)
                _click(ctx, (360, 1170), 'legend_race.resumed_lineup')
                return 'race', last
        elif label in labels and label != last and 'pre_lineup' not in playback:
            _click(ctx, _locate(items, roi, labels), 'legend_race.playback')
            last = label
    return None, last
