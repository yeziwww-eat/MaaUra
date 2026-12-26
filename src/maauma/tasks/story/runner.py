import re
from time import monotonic, sleep

from maauma.core.clock import next_game_day_reset, now_local
from maauma.core.text_norm import normalize_for_match
from maauma.tasks._base import TaskResult, TaskStatus as Status
from maauma.tasks.story import screens as s
from maauma.tasks.story.plugin import StoryPlugin
from maauma.vision.common_screens import COMMON_HOME, COMMON_REDLINE_SPECS
from maauma.vision.redline import check_spend_guard

_DIALOG = (24, 360, 672, 600)
_LIST = (28, 90, 664, 946)
_CONTROLS = {'menu': ('选單', '选单'), 'skip': ('跳過', '跳过'), 'reward': ('关闭', 'ok'),
             'mute': ('無語音', '无语音', '無', '无')}


def _button(items, labels, *, home=False):
    for item in items:
        if item.score >= .9 and normalize_for_match(item.text) in labels:
            x, y, w, h = item.box
            if home or y+h//2 < 1090:
                return x+w//2, y+h//2
    return None


def _unread(frame, items, dispatched):
    for item in items:
        if normalize_for_match(item.text) not in ('new', '未讀', '未读') or item.score < .9:
            continue
        _, y, _, h = item.box
        row = [normalize_for_match(i.text) for i in items if abs(i.box[1]-y) < 52]
        white = frame[y:y+48, 220:510, :3].min(axis=2) > 222
        pos = 360, y+h//2
        if white.mean() > .55 and not re.search('鎖|锁|解放|未开放|消耗|购买', ''.join(row)):
            if not any(abs(prev[1]-pos[1]) < 48 for prev in dispatched):
                return pos
    return None


def _action(ctx, frame, sid, phase, cfg, dispatched):
    character = cfg['category'] == 'character'
    def read(roi):
        return ctx.engine.ocr_roi(frame, roi, only_rec=False)

    listing = sid in (s.EPISODES_LIST.screen_id, s.CHARACTER_LIST.screen_id)
    items = read(_LIST if listing else _DIALOG)
    text = normalize_for_match(''.join(i.text for i in items))
    if check_spend_guard(text).blocked or re.search('解放道具|[鑰钥]匙|购买|消耗|解[鎖锁]确认', text) or (
            not listing and re.search('解[鎖锁]', text)):
        return Status.BLOCKED_REDLINE, '禁止付费或道具解锁'
    if phase == 'continue' and re.search('[連连]续播放', text):
        return _button(items, ('取消',)), 'return'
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
        count = len(dispatched)
        if count >= cfg['max_episodes']:
            return Status.SUCCESS, f'已领取 {count} 话'
        if not items:
            return Status.NEEDS_REVIEW, '无法读取话数列表'
        if pos := _unread(frame, items, dispatched):
            return pos, 'play'
        return (Status.SUCCESS if count else Status.SKIPPED), '无免费未读话数'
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
            return _button(items, _CONTROLS['mute']), 'ready'
        return (518, 834), 'menu'
    if not sid and phase in ('menu', 'skip'):
        controls = read((440, 0, 280, 350) if phase == 'menu' else (50, 100, 620, 750))
        return _button(controls, _CONTROLS[phase]), 'skip' if phase == 'menu' else 'reward'
    if phase == 'reward' and re.search('已[領领]取|获得|[領领]取完[畢毕]', text):
        return _button(items, _CONTROLS[phase]), 'continue'
    return None, phase


def run_story(ctx):
    cfg = StoryPlugin().validate_settings(ctx.settings)
    if not cfg['dry_run'] and not (cfg['enabled'] and StoryPlugin.verified is True):
        return TaskResult(Status.SKIPPED, '未启用或未验证，禁止开播')
    started = ctx.navigator.reset_perf()
    pages = (s.CHARACTER_LIST,) if cfg['category'] == 'character' else (s.EPISODES_LIST,)
    route = () if cfg['category'] == 'character' else (s.MAIN_PARTS, s.MAIN_CHAPTERS)
    scopes = {'start': (s.STORY_CATEGORIES, *route, *pages, COMMON_HOME), 'category': (s.STORY_CATEGORIES,),
              'parts': (s.MAIN_PARTS,), 'chapters': (s.MAIN_CHAPTERS,), 'character': pages,
              'list': pages, 'continue': pages, 'return': pages}
    phase, dispatched = 'start', set()
    deadline = monotonic()+15
    while monotonic() < deadline:
        ctx.check_cancelled()
        frame = ctx.engine.capture(tag=phase)
        expected = (s.CONNECTION_LOST, s.PLAY_DIALOG, *scopes.get(phase, ()))
        hit = ctx.engine.match(frame, expected, redline_specs=COMMON_REDLINE_SPECS)
        sid = hit.screen_id if hit else None
        if hit and hit.is_redline:
            status, reason = Status.BLOCKED_REDLINE, sid
            break
        if sid == s.CONNECTION_LOST.screen_id:
            status, reason = Status.NEEDS_REVIEW, '剧情通信断连'
            break
        pos, target = _action(ctx, frame, sid, phase, cfg, dispatched)
        if isinstance(pos, Status):
            status, reason = pos, target
            break
        if pos:
            ctx.check_cancelled()
            ctx.engine.tap(*pos, asserted_screen=sid or f'story.{phase}', allow_danger_band=sid == COMMON_HOME.screen_id)
            ctx.navigator.record_step()
            if target == 'cancelled':
                status, reason = Status.SKIPPED, 'dry_run 拦截：已核验免费未读话数，开播前停手'
                break
            # 开播后只接受播放器控件；加载残帧不得再次触发确认。
            if target == 'play':
                dispatched.add(pos)
            phase, deadline = target, monotonic()+15
        sleep(.12)
    else:
        status, reason = Status.NEEDS_REVIEW, f'等待剧情 {phase} 超时'
    if status == Status.NEEDS_REVIEW:
        ctx.engine.dump_failure_frames('story_'+phase, runtime_root=ctx.runtime_root)
    perf = ctx.navigator.snapshot_perf(started)
    ctx.log(perf.format_line('story'))
    retry = next_game_day_reset(now_local()) if status in (Status.SKIPPED, Status.SUCCESS) else None
    return TaskResult(status, reason, retry, perf=perf)
