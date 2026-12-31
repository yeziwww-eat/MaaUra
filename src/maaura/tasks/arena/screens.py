from maaura.tasks._base import ScreenAnchor, ScreenSpec
from maaura.vision.common_screens import COMMON_HOME


def _screen(name, image, roi, threshold=0.90, alternate=None):
    def anchor(stem):
        tolerance = {'result_btn': 20, 'entry_race2': 30, 'reward': 45, 'done': 45, 'race_end': 45}.get(stem)
        return ScreenAnchor(f'arena/arena_{stem}.png', roi, threshold, offset=(6, 6), color_tolerance=tolerance)
    return ScreenSpec('arena.' + name, (anchor(image),), (anchor(alternate),) if alternate else ())


def reward_bright(frame):
    if frame.ndim != 3:
        return False
    button = frame[1140:1210, 220:500].astype('int16')
    g, r = button[:, :, 1], button[:, :, 2]
    return ((g > 140) & (g - r > 35)).mean() > .65


def detail_buttons(frame):
    if frame.ndim != 3:
        return False, False
    b, g, r = map(int, frame[1225, 300])
    blue, green, red = map(int, frame[1225, 580])
    single = g > 160 and g - max(b, r) > 40
    dual = r > 200 and g < 150 and green > 160 and green - max(blue, red) > 40
    return single, dual


ARENA_RACE = _screen('race', 'race_title', (5, 158, 200, 74))
ARENA_LOBBY = _screen('lobby', 'lobby_logo', (110, 312, 520, 100))
ARENA_SELECT = _screen('select', 'select_title', (258, 184, 220, 62), 0.85)
ARENA_ENTRY = _screen('entry', 'entry_race2', (10, 752, 220, 62))
ARENA_ITEM_SELECT = _screen('item_select', 'item_title', (352, 858, 312, 96))
ARENA_RESULT = _screen('result', 'result_btn', (212, 1128, 296, 104))
# 旧框 130×140 放不下 324×144 原图，贴右边界向左扩至 x=396。
ARENA_WIN = _screen('win', 'win', (396, 1090, 324, 144))
ARENA_WIN_DETAIL = _screen('win_detail', 'win_detail_smiley', (20, 600, 680, 180))
ARENA_REWARD = _screen('reward', 'reward', (200, 70, 320, 120))
ARENA_DONE = _screen('done', 'done', (150, 300, 420, 190))
ARENA_DONE_SINGLE = _screen('done_single', 'done2', (150, 300, 420, 190), 0.88, 'done_lose')
ARENA_RACE_END = _screen('race_end', 'race_end', (130, 10, 460, 115))
ARENA_SUMMARY = _screen('summary', 'race_end', (130, 10, 460, 115))

OPPONENTS = {1: (135, 370), 2: (135, 670), 3: (135, 980)}
START = (ARENA_LOBBY, ARENA_RACE, COMMON_HOME)
DONE = (ARENA_DONE, ARENA_DONE_SINGLE)
ROUTE = {
    COMMON_HOME: ((545, 1215), (ARENA_RACE,)),  # 右侧紧邻轉蛋，禁止右移。
    ARENA_RACE: (None, (ARENA_LOBBY,)),
    # 上次在道具页停手后大厅显示「參賽中」，对手已锁定，直接恢复报名页。
    ARENA_LOBBY: ((360, 843), (ARENA_SELECT, ARENA_ENTRY)),
    ARENA_SELECT: (None, (ARENA_ENTRY,)),
    ARENA_ENTRY: ((357, 1085), (ARENA_ITEM_SELECT,)),
    ARENA_ITEM_SELECT: ((505, 905), (ARENA_RESULT,)),
    ARENA_RESULT: ((360, 1180), (ARENA_SUMMARY, ARENA_WIN, ARENA_WIN_DETAIL, ARENA_REWARD, *DONE)),
    ARENA_WIN: ((360, 640), (ARENA_SUMMARY, ARENA_WIN_DETAIL, ARENA_REWARD, *DONE)),
    ARENA_SUMMARY: ((360, 1110), (ARENA_WIN_DETAIL, ARENA_REWARD, *DONE)),
    ARENA_WIN_DETAIL: ((359, 1173), (ARENA_REWARD, *DONE)),
    ARENA_REWARD: ((360, 1179), (*DONE, ARENA_WIN_DETAIL)),
    ARENA_DONE: ((573, 1179), (ARENA_RACE_END, *START)),  # 左钮再次參賽会重复扣款。
    ARENA_DONE_SINGLE: ((360, 1188), (ARENA_RACE_END, *START)),
    ARENA_RACE_END: ((79, 1163), START),
}
