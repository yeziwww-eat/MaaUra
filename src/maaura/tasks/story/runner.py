import re
from time import monotonic, sleep

from maaura.core.clock import next_game_day_reset, now_local
from maaura.core.text_norm import normalize_for_match
from maaura.tasks._base import TaskResult, TaskStatus as Status
from maaura.tasks.story import screens as s
from maaura.tasks.story.plugin import StoryPlugin
from maaura.vision.common_screens import COMMON_HOME, COMMON_RACE_SKIP, COMMON_REDLINE_SPECS, race_skip_bright
from maaura.runtime.race_selector import SelectorStatus, parse_track_condition, select_best_runner
from maaura.vision.redline import RedlineViolationError, check_spend_guard

_DIALOG = (24, 360, 672, 600)
_LIST = (12, 90, 696, 946)
_TITLE = (245, 385, 235, 65)


def _texts(ctx, frame, roi, threshold=.9):
    return {normalize_for_match(i.text) for i in ctx.engine.ocr_roi(frame, roi, only_rec=True) if i.score >= threshold}


def _has(ctx, frame, roi, *labels, threshold=.9, exact=False):
    words = tuple(map(normalize_for_match, labels))
    return any(text in words if exact else any(word in text for word in words)
               for text in _texts(ctx, frame, roi, threshold))


def _is_cutscene_player(ctx, frame):
    b, g, r = frame[1190:1258, 618:686, :3].transpose(2, 0, 1)
    return (((b > 220) & (g > 220) & (r > 220)).mean() > .50 and
            ((r > 110) & (g < 95) & (b < 55)).mean() > .03 and
            _has(ctx, frame, (520, 1215, 80, 45), '拍攝', '拍摄', threshold=.85))


def _player(ctx, frame, phase):
    if phase == 'skip':
        if (_has(ctx, frame, (620, 1125, 65, 32), '履歷') and
                _has(ctx, frame, (620, 830, 65, 30), '跳過', '跳通', '跳調', threshold=.65)):
            return (651, 823), 'reward'
        items = ctx.engine.ocr_roi(frame, (585, 740, 130, 430), only_rec=False)
        text = ''.join(''.join(i.text.split()) for i in items)
        if check_spend_guard(text).blocked or re.search('消耗|[購购][買买]|花[費费]|[兌兑][換换]', text):
            return Status.BLOCKED_REDLINE, '跳过菜单存在消费风险'
        hits = [i.box for i in items if i.score >= .65 and re.search('跳[過过通調]', i.text)]
        if len(hits) == 1:
            x, y, w, h = hits[0]
            if 585 <= x < x+w <= 715 and 740 <= y < y+h <= 1170:
                return (x+w//2, y+h//2), 'reward'
    player = phase in ('playing', 'reward', 'start')
    titles = _texts(ctx, frame, _TITLE) if player or phase in ('ex_reward', 'continue') else ()
    if player or phase == 'ex_reward':
        if normalize_for_match('領取完畢') in titles and _has(ctx, frame, (310, 805, 100, 55), '關閉', exact=True):
            return (360, 832), 'continue'
    if player or phase == 'continue':
        if normalize_for_match('確認播放') in titles and _has(ctx, frame, (140, 800, 170, 65), '取消', exact=True):
            return (225, 832), 'return'
    if player:
        if _has(ctx, frame, (450, 1227, 47, 20), '拍攝') and _has(ctx, frame, (515, 1195, 95, 48), 'AUTO'):
            return (646 if phase == 'playing' else 652, 1224), 'skip'
        if _is_cutscene_player(ctx, frame):
            return (652, 1224), 'skip'
    return None, phase


def _button(items, labels, *, home=False):
    for item in items:
        if item.score >= .9 and normalize_for_match(item.text) in labels:
            x, y, w, h = item.box
            if home or y+h//2 < 1090:
                return x+w//2, y+h//2
    return None


def _badge_episode(frame, items, dispatched):
    # 缩略图花底会漏识 NEW；锁头也有黄色，必须同时核验同卡白底。
    episodes = [i for i in items if i.score >= .9 and i.box[0] >= 220 and re.fullmatch(r'第\d+[話话]', i.text)]
    for item in sorted(episodes, key=lambda i: i.box[1], reverse=True):
        _, y, _, h = item.box
        cy = y + h//2
        if not (_LIST[1] <= y and y + max(36, h) <= _LIST[1] + _LIST[3]):
            continue
        if any(abs(prev[1]-cy) < 48 for prev in dispatched) or frame[y:y+36, 430:570, :3].mean() < 225:
            continue
        b, g, r = frame[y-26:y+18, 18:106, :3].transpose(2, 0, 1)
        if ((r > 210) & (g > 180) & (b < 90)).mean() < .06:
            continue
        row = normalize_for_match(''.join(i.text for i in items if -52 < i.box[1]-y < 72))
        if not re.search('鎖|锁|解放|未开放|消耗|购买', row):
            return 360, cy
    return None


def _unread(frame, items, dispatched):
    markers = [i for i in items if i.score >= .9 and normalize_for_match(i.text) in ('new', '未讀', '未读')]
    for item in markers:
        y = item.box[1]
        if y + 48 > _LIST[1] + _LIST[3]:
            continue
        row = [i for i in items if -52 < i.box[1]-y < 72]
        text = normalize_for_match(''.join(i.text for i in row))
        white = frame[y:y+48, 220:510, :3].min(axis=2) > 222
        if white.mean() <= .55 or re.search('鎖|锁|解放|未开放|消耗|购买', text):
            continue
        # NEW 跨在卡片上沿，点其中心可能只命中边框。
        titles = []
        for i in row:
            x, top, w, h = i.box
            cx, cy = x+w//2, top+h//2
            if (i.score >= .9 and 220 <= cx <= 510 and y+28 <= cy <= y+65
                    and normalize_for_match(i.text) not in ('new', '未讀', '未读', '')):
                titles.append((w, (cx, cy)))
        pos = max(titles, default=(0, (360, y+36)))[1]
        if not any(abs(prev[1]-pos[1]) < 48 for prev in dispatched):
            return pos
    return _badge_episode(frame, items, dispatched)


class _UnlockBlocked(RuntimeError):
    pass


def _ex_reader(ctx, frame):
    def read(roi, *buttons, only_rec=False):
        items = ctx.engine.ocr_roi(frame, roi, only_rec=only_rec)
        text = ''.join(''.join(i.text.split()) for i in items)
        verdict = check_spend_guard(text)
        if verdict.blocked:
            raise RedlineViolationError(verdict)
        if re.search('解放道具|[鑰钥]匙|[購购][買买]|消耗', text) or (
                roi != s.EX_RESULT and re.search('[寶宝]石', text)):
            raise _UnlockBlocked('禁止付费或道具解锁')
        if not buttons:
            return ''.join(''.join(i.text.split()) for i in items if i.score >= .9)
        label = text if roi in (s.EX_ENTRY, s.EX_ENTRY_TEXT) else text.rstrip('！!')
        if len(items) == 1 and items[0].score >= .9 and label in buttons:
            x, y, w, h = items[0].box
            if roi[0] <= x < x+w <= roi[0]+roi[2] and roi[1] <= y < y+h <= roi[1]+roi[3]:
                return x+w//2, y+h//2
    return read


def _ex_detail(ctx, frame):
    read = _ex_reader(ctx, frame)
    rank = re.search(r'第\d+話開放條件[:：]?\s*(?:前(\d+)名|第(\d+)名(?:以[內内])?)', read(s.EX_REQUIREMENT))
    if not rank or not 1 <= int(rank[1] or rank[2]) <= 18:
        return None
    track = parse_track_condition(read(s.EX_TRACK))
    name = read(s.EX_NAME)
    if not track or not name:
        return None
    # 绿钮反光时检测框会混入背景，独立复核文字而不降低阈值。
    entry = read(s.EX_ENTRY, '參賽', '参赛') or read(s.EX_ENTRY_TEXT, '參賽', '参赛', only_rec=True)
    if entry:
        return dict(name=name, required_rank=int(rank[1] or rank[2]), track=track, entry=entry)
    return None


def _pre_race(phase, read, name):
    def heading(roi):
        title = normalize_for_match(read(roi, only_rec=True))
        return len(title) >= 2 and (title in normalize_for_match(name) or title.upper() in ('GI', 'GII', 'GIII', 'OP', 'EX'))

    if phase == 'ex_result':
        if (btn := read(s.EX_NEXT, '繼續')) and heading(s.EX_LINEUP):
            return btn, 'ex_paddock'
        if view := read(s.EX_VIEW, '觀看結果'):
            return view, 'ex_finish'
    if phase == 'ex_paddock' and (btn := read(s.EX_FORWARD, '前往競賽')) and heading(s.EX_PADDOCK):
        return btn, 'ex_start'
    if phase == 'ex_start' and (btn := read(s.EX_NEXT, '參賽', '参赛')) and heading(s.EX_LINEUP):
        return btn, 'ex_live'
    return None, phase


def _ex(ctx, frame, phase, cfg, race, payload):
    read = _ex_reader(ctx, frame)

    if phase == 'play':
        if read(s.EX_TITLE) != '競賽詳情':
            return None, phase
        detail = _ex_detail(ctx, frame)
        if not detail:
            return None, 'unsafe_detail'
        if cfg['dry_run']:
            if cancel := read(s.EX_CANCEL, '取消'):
                ctx.check_cancelled()
                ctx.engine.tap(*cancel, asserted_screen='story.ex_detail', allow_danger_band=True)
                ctx.navigator.record_step()
            return Status.SKIPPED, 'dry_run 拦截：检测到主线竞赛，参赛前停手'
        if race:
            return Status.SUCCESS, '本轮已完成主线竞赛，不重复出赛'
        race.update(detail)
        payload['race_name'] = race['name']
        return race['entry'], 'ex_select'
    if phase in ('ex_select', 'ex_decide'):
        if not _has(ctx, frame, s.EX_SELECT, '選擇參賽賽馬娘', exact=True, threshold=.85) or read(s.EX_DECIDE) != '決定':
            return None, phase
        if phase == 'ex_decide':
            return (360, 1076), 'ex_result'
        outcome = select_best_runner(ctx, condition=race['track'], asserted_screen='story.ex_select')
        if outcome.status == SelectorStatus.SELECTED:
            payload['first_card_score'] = outcome.first_card_score
            return None, 'ex_decide'
        reason = outcome.reason
        if outcome.status == SelectorStatus.NO_QUALIFIED_RUNNER:
            reason = '当前符合该赛道资质的最高评分马娘缺失，请检查阵容'
            payload['alert'] = dict(level='error', message='主线剧情竞赛：当前赛道无符合资质的候补赛马娘，请检查阵容')
        return Status.NEEDS_REVIEW, reason
    if phase in ('ex_result', 'ex_paddock', 'ex_start'):
        pos, target = _pre_race(phase, read, race['name'])
        if pos or phase != 'ex_result':
            return pos, target
    if phase == 'ex_live' and read(s.EX_WIN, only_rec=True).rstrip('！!') in ('恭喜獲勝', '恭喜獲得勝利'):
        if read(s.EX_RANK) in ('第1', '第1名') and (btn := read(s.EX_WIN_NEXT, '繼續')):
            payload.update(actual_rank=1, required_rank=race['required_rank'])
            return btn, 'ex_reward'
    if phase == 'ex_reward':
        pos, _ = _player(ctx, frame, phase)
        return pos, 'return' if pos else phase
    if read(s.EX_TITLE, only_rec=phase == 'ex_live') not in ('競賽結果', '競賽結算'):
        return None, phase
    if not (close := read(s.EX_CLOSE, '關閉', '結束', '下一步')):
        return None, phase
    result, required = read(s.EX_RESULT), race['required_rank']
    rank = re.search(r'(?<!\d)(1[0-8]|[1-9])[名着]', result)
    actual = int(rank[1]) if rank else None
    payload.update(actual_rank=actual, required_rank=required)
    if (actual <= required if actual and required else re.search(r'已開放第\d+話|WIN|クリア', result)):
        return close, 'return'
    if not (actual and required or re.search('LOSE|敗北|未達成', result)):
        return None, phase
    reason = '当前符合该赛道资质的最高评分马娘未能达标，请检查阵容'
    payload.update(ex_race_failed=True, required_rank=required, actual_rank=actual,
                   alert=dict(level='error', message='主线剧情竞赛：'+reason))
    return Status.NEEDS_REVIEW, reason


def _action(ctx, frame, sid, phase, cfg, dispatched, race, payload, retry=False):
    character = cfg['category'] == 'character'
    if phase == 'ex_live' and not sid:
        return _ex(ctx, frame, phase, cfg, race, payload)
    def read(roi):
        return ctx.engine.ocr_roi(frame, roi, only_rec=False)

    listing = sid in (s.EPISODES_LIST.screen_id, s.CHARACTER_LIST.screen_id)
    items = read(_LIST if listing else _DIALOG)
    text = normalize_for_match(''.join(i.text for i in items))
    if check_spend_guard(text).blocked or re.search('解放道具|[鑰钥]匙|解[鎖锁]确认', text):
        return Status.BLOCKED_REDLINE, '禁止付费或道具解锁'
    if re.search('购买|消耗', text) or (not listing and s.unlock_risk(text)):
        return None, phase
    if retry:
        if listing:
            return _unread(frame, items, dispatched[:-1]), phase
        phase = 'start'
    if phase == 'back':
        if sid == s.STORY_CATEGORIES.screen_id:
            return (508, 923), 'character'
        if sid in (s.MAIN_CHAPTERS.screen_id, s.MAIN_PARTS.screen_id):
            return None, 'back'
        return None, 'waiting_back'
    if phase in ('start', 'category', 'parts', 'chapters'):
        if sid == COMMON_HOME.screen_id:
            return _button(read((0, 1190, 720, 90)), ('故事', '劇情', '剧情'), home=True), 'category'
        if sid == s.STORY_CATEGORIES.screen_id:
            return ((508, 923), 'character') if character else ((212, 923), 'parts')
        if sid == s.MAIN_PARTS.screen_id:
            return (109, 563), 'chapters'
        if sid == s.MAIN_CHAPTERS.screen_id:
            return (561, 461), 'list'

    if listing and phase in ('start', 'list', 'character', 'continue', 'return'):
        count = len(dispatched) + ('resumed' in payload) + payload.get('main_episodes', 0)
        if count >= cfg['max_episodes']:
            return Status.SUCCESS, f'已领取 {count} 话'
        if not items:
            return None, phase
        if pos := _unread(frame, items, dispatched):
            return pos, 'play'
        if cfg['category'] == 'all':
            payload['main_episodes'] = count
            return None, 'back'
        return (Status.SUCCESS if count or race else Status.SKIPPED), '无免费未读话数'
    if phase == 'character' and not sid:
        heading = ctx.engine.ocr_roi_text(frame, (10, 8, 200, 44), only_rec=True)
        if re.search('赛[馬马]娘故事', normalize_for_match(heading)):
            return _unread(frame, read(_LIST), ()), 'list'
    if sid == s.PLAY_DIALOG.screen_id:
        if phase not in ('play', 'ready') or '故事播放确认' not in text:
            return None, phase
        if cfg['dry_run']:
            return _button(items, ('取消',)), 'cancelled'
        if phase == 'play' and cfg['mute_voice']:
            if _has(ctx, frame, (425, 665, 105, 50), '無語音') or re.search('[無无][語语]音', text):
                return (477, 690), 'ready'
            return None, phase
        return (518, 834), 'playing'
    if not sid and not (phase == 'start' and cfg['dry_run']):
        if not character and (phase == 'play' or phase.startswith('ex_')):
            return _ex(ctx, frame, phase, cfg, race, payload)
        pos, target = _player(ctx, frame, phase)
        if phase == 'start' and pos:
            payload['resumed'] = True
        return pos, target
    return None, phase


def _match(ctx, frame, phase, scopes, source):
    if phase == 'ex_live':
        hit = ctx.engine.match(frame, (COMMON_RACE_SKIP,), redline_specs=COMMON_REDLINE_SPECS)
        if hit:
            return hit
    expected = (s.CONNECTION_LOST, s.PLAY_DIALOG, *scopes.get(phase, ()))
    if source:
        expected += (source,)
    return ctx.engine.match(frame, expected, redline_specs=COMMON_REDLINE_SPECS)


def _skip_live(ctx, frame, skips):
    if len(skips) < 10 and (not skips or monotonic() - skips[-1] >= .6) and race_skip_bright(frame):
        ctx.check_cancelled()
        ctx.engine.tap(561, 1223, asserted_screen=COMMON_RACE_SKIP.screen_id, allow_danger_band=True)
        skips.append(monotonic())
        ctx.navigator.record_step()
    sleep(.12)


def _scopes(cfg):
    pages = (s.CHARACTER_LIST,) if cfg['category'] == 'character' else (s.EPISODES_LIST,)
    route = () if cfg['category'] == 'character' else (s.MAIN_PARTS, s.MAIN_CHAPTERS)
    return {'start': (s.STORY_CATEGORIES, *route, *pages, COMMON_HOME), 'category': (s.STORY_CATEGORIES,),
            'parts': (s.MAIN_PARTS,), 'chapters': (s.MAIN_CHAPTERS,), 'character': pages,
            'list': pages, 'continue': pages, 'return': pages}


def _back_to_categories(ctx, sid, cfg, payload, dispatched):
    cfg['category'] = 'character'
    dispatched.clear()
    payload.pop('resumed', None)
    scopes = _scopes(cfg)
    # 回退只认更上层页面，不能对残留帧重复按返回。
    path = (s.EPISODES_LIST, s.MAIN_CHAPTERS, s.MAIN_PARTS, s.STORY_CATEGORIES)
    scopes['back'] = path[next(i for i, page in enumerate(path) if page.screen_id == sid)+1:]
    ctx.check_cancelled()
    ctx.engine.press_key(4)
    ctx.navigator.record_step()
    return scopes


def _poll(ctx, frame, sid, phase, cfg, dispatched, race, payload, guard, now):
    retry = guard.source is not None and guard.source.screen_id == sid
    try:
        pos, target = _action(ctx, frame, sid, phase, cfg, dispatched, race, payload, retry)
        if target == 'unsafe_detail':
            guard.unsafe = True
            return None, phase
        if sid or pos or guard.unsafe or phase in ('playing', 'skip') or (phase.startswith('ex_') and phase != 'ex_reward'):
            guard.misses = 0
        else:
            return guard.unknown(ctx, frame, now)
    except (RedlineViolationError, _UnlockBlocked) as exc:
        return Status.BLOCKED_REDLINE, str(exc)
    if retry and not isinstance(pos, Status):
        guard.retry(ctx, pos, now)
        return None, phase
    return pos, target


def _dispatch(ctx, sid, phase, pos, target, dispatched):
    ctx.check_cancelled()
    ctx.engine.tap(*pos, asserted_screen=sid or f'story.{phase}',
                   allow_danger_band=sid == COMMON_HOME.screen_id or target == 'skip' or phase == 'skip' or
                   target == 'ex_select' or phase in ('ex_result', 'ex_paddock', 'ex_start', 'ex_finish', 'ex_live'))
    ctx.navigator.record_step()
    # 开播后只接受播放器控件；加载残帧不得再次触发确认。
    if target == 'play':
        dispatched.append(pos)
    elif target == 'ex_select':
        dispatched.pop()


def _run(ctx, cfg, payload):
    scopes = _scopes(cfg)
    guard = s.NavigationGuard()
    phase, dispatched, skips = 'start', [], []
    race, landscape, deadline = {}, False, monotonic() + 15
    while (now := monotonic()) < deadline:
        ctx.check_cancelled()
        frame = ctx.engine.capture(tag=phase)
        if frame.shape[1] > frame.shape[0]:
            guard = s.NavigationGuard()
            if not landscape:
                landscape, deadline = True, monotonic() + 15
            sleep(.5)
            continue
        if landscape:
            landscape, deadline = False, monotonic() + 25
        hit = _match(ctx, frame, phase, scopes, guard.source)
        sid = hit.screen_id if hit else None
        if hit and hit.is_redline:
            status, reason = Status.BLOCKED_REDLINE, sid
            break
        if sid == COMMON_RACE_SKIP.screen_id:
            _skip_live(ctx, frame, skips)
            continue
        if sid == s.CONNECTION_LOST.screen_id:
            status, reason = Status.RECOVERABLE, '剧情通信断连'
            break
        pos, target = _poll(ctx, frame, sid, phase, cfg, dispatched, race, payload, guard, now)
        if isinstance(pos, Status):
            status, reason = pos, target
            break
        if target == 'dismissed':
            deadline = max(deadline, monotonic() + 15)
        elif target == 'back':
            guard = s.NavigationGuard()
            scopes = _back_to_categories(ctx, sid, cfg, payload, dispatched)
            phase, deadline = 'back', monotonic() + 15
        elif pos:
            _dispatch(ctx, sid, phase, pos, target, dispatched)
            if target == 'cancelled':
                status, reason = Status.SKIPPED, 'dry_run 拦截：已核验免费未读话数，开播前停手'
                break
            # 首次练习赛没有观看结果按钮，3200 米全程播放超过三分钟。
            budget = {'play': 25, 'playing': 20, 'reward': 25, 'ex_live': 330, 'ex_start': 35}
            tapped = monotonic()
            guard.arm(sid, pos, tapped)
            phase, deadline = target, tapped + budget.get(target, 15)
        elif target == 'ex_decide' and phase != target:
            phase, deadline = target, monotonic() + 15
        sleep(.08 if phase == 'ex_live' else .12)
    else:
        status = Status.RECOVERABLE
        reason = '剧情切入横屏过场未切回竖屏' if landscape else f'等待剧情 {phase} 超时'
    return status, reason, phase


def run_story(ctx):
    cfg = StoryPlugin().validate_settings(ctx.settings)
    if not cfg['dry_run'] and not (cfg['enabled'] and (StoryPlugin.verified is True or ctx.allow_unverified is True)):
        return TaskResult(Status.SKIPPED, '未启用或未验证，禁止开播')
    started = ctx.navigator.reset_perf()
    payload = {}
    status, reason, phase = _run(ctx, cfg, payload)
    if status in (Status.NEEDS_REVIEW, Status.RECOVERABLE):
        ctx.engine.dump_failure_frames('story_'+phase, runtime_root=ctx.runtime_root)
    perf = ctx.navigator.snapshot_perf(started)
    ctx.log(perf.format_line('story'))
    retry = next_game_day_reset(now_local()) if status in (Status.SKIPPED, Status.SUCCESS) else None
    return TaskResult(status, reason, retry, perf=perf, payload=payload)
