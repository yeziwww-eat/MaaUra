from typing import Final

from maaura.tasks._base import ScreenAnchor, ScreenSpec
from maaura.vision.common_screens import COMMON_GACHA, COMMON_HOME, COMMON_REDLINE_SPECS

HOME_TAB: Final = (355, 1215)
BACK_KEY: Final = 4
CLOSE = ScreenSpec('home.close_white', (
    ScreenAnchor('home/common_btn_close_white.png', (195, 765, 330, 135), .95, offset=(6, 6), color_tolerance=35.0),
), alternatives=(
    ScreenAnchor('home/common_btn_close_white.png', (195, 1100, 330, 150), .95, offset=(6, 6), color_tolerance=35.0),
))
BACK = ScreenSpec('home.back', (
    ScreenAnchor('home/common_btn_back.png', (0, 1025, 175, 210), offset=(6, 6),
                 alternates=('home/common_btn_back_plain.png',), color_tolerance=6.),
), alternatives=(ScreenAnchor('home/common_btn_back.png', (0, 0, 175, 105), offset=(6, 6)),))
LOGIN_SKIP = ScreenSpec('home.login_skip', (
    ScreenAnchor('home/login_reward_skip.png', (560, 1080, 160, 170), .96, offset=(6, 6)),))
CONTINUE = ScreenSpec('home.continue', (
    ScreenAnchor('home/btn_continue.png', (180, 895, 360, 190), .96, offset=(6, 6)),))
TRAIN = ScreenSpec('home.train_btn', (
    ScreenAnchor('home/btn_train.png', (440, 930, 280, 220), color_tolerance=50.0),))
GACHA_LEAVE = ScreenSpec('home.gacha_leave', COMMON_GACHA.anchors, is_redline=True)
STORY_TAB = ScreenSpec('home.story_tab', (
    ScreenAnchor('home/story_tab_heading.png', (5, 161, 150, 49), offset=(6, 6), color_tolerance=38.),
    ScreenAnchor('home/story_main_label.png', (139, 901, 149, 41), offset=(6, 6), color_tolerance=38.),
))
BACK_GREEN = ScreenSpec('home.back_green', (
    ScreenAnchor('home/common_btn_back_green.png', (55, 1020, 165, 140), offset=(6, 6), color_tolerance=25.),
))
# 屋顶上方会透出不同大厅的背景，右侧还会叠加徽章；只取校舍主体，保留遮罩验色。
HOME_TAB_UNSELECTED_ANCHOR = ScreenAnchor(
    'home/home_tab_unselected.png', (321, 1202, 68, 34), offset=(6, 6), color_tolerance=25.)
ENHANCE_TAB = ScreenSpec('home.enhance_tab', (
    ScreenAnchor('home/enhance_tab_active.png', (14, 1158, 124, 116), offset=(6, 6), color_tolerance=25.),
    HOME_TAB_UNSELECTED_ANCHOR,
))
RACE_TAB = ScreenSpec('home.race_tab', (
    ScreenAnchor('home/race_tab_heading.png', (4, 161, 134, 45), offset=(6, 6), color_tolerance=30.),
    HOME_TAB_UNSELECTED_ANCHOR,
))
DAILY_CHALLENGE_HUB = ScreenSpec('home.daily_challenge_hub', (
    ScreenAnchor('home/daily_challenge_heading.png', (327, 769, 168, 27), offset=(6, 6), color_tolerance=30.),
    HOME_TAB_UNSELECTED_ANCHOR,
))
TOUR_RESULT_CONTINUE = ScreenSpec('home.tour_result_continue', (
    ScreenAnchor('home/tour_result_title.png', (180, 106, 362, 46), threshold=.90, offset=(6, 6), color_tolerance=28.),
    ScreenAnchor('home/tour_result_continue.png', (250, 1152, 220, 50), threshold=.90, offset=(6, 6), color_tolerance=28.),
))
# 每日挑战也有绿色返回键，优先直达主页，避免多退一层。
HOME_TAB_SCREENS = (STORY_TAB, ENHANCE_TAB, RACE_TAB, DAILY_CHALLENGE_HUB)
SCREENS = (CLOSE, BACK, LOGIN_SKIP, CONTINUE, TRAIN, GACHA_LEAVE, *HOME_TAB_SCREENS, BACK_GREEN, TOUR_RESULT_CONTINUE)
# 恢复框可能覆盖转蛋背景，优先停手；培育卡可能被气泡遮挡，不用于断言主页。
REDLINES = tuple(sorted(COMMON_REDLINE_SPECS, key=lambda s: s == COMMON_GACHA))
# 「繼續」不能单独证明登录奖励页，不作为通用点击目标。
EXPECTED = (CLOSE, BACK, LOGIN_SKIP, COMMON_HOME)
