from maaura.core.text_norm import normalize_for_match
from maaura.tasks._base import ScreenAnchor, ScreenSpec


COMMON_MAINTENANCE = 'common.maintenance'
COMMON_APP_UPDATE = 'common.app_update'
COMMON_DATA_DOWNLOAD = 'common.data_download'
COMMON_DATE_CHANGED = 'common.date_changed'

# 底栏常驻「轉蛋」，只有左上横幅能用于判定转蛋页。
COMMON_GACHA = ScreenSpec(
    "common.gacha",
    anchors=(ScreenAnchor("common/gacha_banner.png", (0, 0, 260, 78)),),
    is_redline=True,
)
COMMON_REFILL_PANEL = ScreenSpec(
    "common.refill_panel",
    anchors=(ScreenAnchor("common/refill_panel.png", (128, 126, 110, 96)),),
    is_redline=True,
)
COMMON_REFILL_CONFIRM = ScreenSpec(
    "common.refill_confirm",
    anchors=(ScreenAnchor("common/refill_confirm.png", (40, 845, 650, 110), 0.95),),
    is_redline=True,
)
COMMON_RACE_SKIP = ScreenSpec(
    'common.race_skip',
    anchors=(ScreenAnchor('common/race_skip_btn.png', (515, 1175, 95, 95), 0.90),),
)


def race_skip_bright(frame):
    # 灰暗禁用态仍可匹配图案，必须同帧核验白圆。
    return (frame[1192:1254, 532:592, :3] > 210).all(axis=2).mean() > .35


COMMON_HOME = ScreenSpec(
    "common.home",
    # 「選擇劇本」底栏仍亮起（0.992），主页中层空载卡死也可能保留页签。
    # 同帧必须有右侧礼盒；公共模板独立存放，不依赖 daily_gifts 插件资源。
    anchors=(
        ScreenAnchor("common/home_tab.png", (315, 1242, 80, 38), color_tolerance=50.0),
        ScreenAnchor("common/home_gift_icon.png", (560, 840, 150, 140), color_tolerance=50.0),
    ),
)

# 旧确认图只有通用白绿双钮，会误撞继续培育；保留符号但不作为独立红线锚点。
COMMON_REDLINE_SPECS = (COMMON_GACHA, COMMON_REFILL_PANEL)


def _story_unlock(suffix: str, title_y: int, close_y: int) -> ScreenSpec:
    return ScreenSpec(f'common.story_unlock{suffix}', anchors=(
        ScreenAnchor(f'common/story_unlock_title{suffix}.png', (246, title_y, 228, 36),
                     threshold=.90, offset=(6, 6), color_tolerance=28.0),
        ScreenAnchor(f'common/story_unlock_close{suffix}.png', (321, close_y, 78, 34),
                     threshold=.90, offset=(6, 6), color_tolerance=28.0),
    ))


COMMON_STORY_UNLOCK_TALL = _story_unlock('_tall', 48, 1165)
COMMON_STORY_UNLOCK = _story_unlock('', 396, 817)
COMMON_CLAIM_DONE_TALL = ScreenSpec('common.claim_done_tall', anchors=(
    ScreenAnchor('common/claim_done_title_tall.png', (294, 48, 132, 36),
                 threshold=.90, offset=(6, 6), color_tolerance=28.0),
    ScreenAnchor('common/claim_done_close_tall.png', (321, 1165, 78, 34),
                 threshold=.90, offset=(6, 6), color_tolerance=28.0),
))
COMMON_CLAIM_DONE = ScreenSpec('common.claim_done', anchors=(
    ScreenAnchor('common/claim_done_title.png', (294, 396, 132, 36),
                 threshold=.90, offset=(6, 6), color_tolerance=28.0),
    ScreenAnchor('common/claim_done_close.png', (321, 817, 78, 34),
                 threshold=.90, offset=(6, 6), color_tolerance=28.0),
))
COMMON_EVENT_REWARD_BOX = ScreenSpec('common.event_reward_box', anchors=(
    ScreenAnchor('common/event_reward_box_title.png', (236, 65, 250, 62),
                 threshold=.90, offset=(6, 6), color_tolerance=28.0),
    ScreenAnchor('common/event_reward_continue.png', (321, 1160, 78, 36),
                 threshold=.90, offset=(6, 6), color_tolerance=28.0),
))
# 两页继续按钮同中心但字距不同，复用宝箱按钮时结构分仅 0.64。
COMMON_EVENT_PT_RESULT = ScreenSpec('common.event_pt_result', anchors=(
    ScreenAnchor('common/event_pt_bar.png', (36, 274, 116, 23),
                 threshold=.90, offset=(6, 6), color_tolerance=28.0),
    ScreenAnchor('common/event_pt_continue.png', (321, 1160, 78, 36),
                 threshold=.90, offset=(6, 6), color_tolerance=28.0),
))
COMMON_MAIN_STORY_UNLOCK = ScreenSpec('common.main_story_unlock', anchors=(
    ScreenAnchor('common/main_story_unlock_title.png', (264, 396, 192, 36),
                 threshold=.90, offset=(6, 6), color_tolerance=28.0),
    ScreenAnchor('common/main_story_unlock_close.png', (321, 817, 78, 34),
                 threshold=.90, offset=(6, 6), color_tolerance=28.0),
))
# 特卖右侧为前往商店，必须同帧确认左侧取消钮。
COMMON_LIMITED_SALE_OPEN = ScreenSpec('common.limited_sale_open', anchors=(
    ScreenAnchor('common/limited_sale_title.png', (264, 396, 192, 36),
                 threshold=.90, offset=(6, 6), color_tolerance=28.0),
    ScreenAnchor('common/limited_sale_cancel.png', (158, 813, 84, 38),
                 threshold=.90, offset=(6, 6), color_tolerance=28.0),
))
# 多锚返回最弱匹配，可能是标题；危险带关闭钮必须明确指定中心。
COMMON_SAFE_POPUPS: tuple[tuple[ScreenSpec, tuple[int, int] | None], ...] = (
    (COMMON_STORY_UNLOCK_TALL, (360, 1182)),
    (COMMON_STORY_UNLOCK, (360, 834)),
    (COMMON_CLAIM_DONE_TALL, (360, 1182)),
    (COMMON_EVENT_REWARD_BOX, (360, 1178)),
    (COMMON_EVENT_PT_RESULT, (360, 1178)),
    (COMMON_MAIN_STORY_UNLOCK, (360, 834)),
    (COMMON_LIMITED_SALE_OPEN, (200, 832)),
    (COMMON_CLAIM_DONE, (360, 834)),
)


def continue_career_cancel(frame, text, items):
    # 灰显的删除入口与继续存档同屏，只允许白色取消和右侧继续同时存在。
    text = normalize_for_match(text)
    unsafe = ('宝石', '回复', '恢复', '购买', '转蛋', '抽卡', '补充', '道具', '消耗', '有偿', '彩虹结晶', '花费', '放棄', '放弃')
    if '继续培育' not in text or any(word in text for word in unsafe):
        return None

    def unique(label, left, right, top, bottom):
        hits = [(x+w//2, y+h//2) for i in items for x, y, w, h in [i.box]
                if i.score >= .9 and normalize_for_match(i.text) == label
                and left <= x+w/2 <= right and top <= y+h/2 <= bottom]
        return hits[0] if len(hits) == 1 else None

    if unique('继续培育', 260, 460, 260, 380) and unique('继续', 375, 665, 870, 970):
        cancel = unique('取消', 50, 345, 870, 970)
        if cancel and (frame[895:945, 80:325, :3] > 190).all(axis=2).mean() > .55:
            return cancel
    return None
