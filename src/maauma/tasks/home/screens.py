from typing import Final

from maauma.tasks._base import ScreenAnchor, ScreenSpec
from maauma.vision.common_screens import COMMON_GACHA, COMMON_HOME, COMMON_REDLINE_SPECS

HOME_TAB: Final = (355, 1215)
BACK_KEY: Final = 4
CLOSE = ScreenSpec('home.close_white', (
    ScreenAnchor('home/common_btn_close_white.png', (195, 765, 330, 135), .95),
), alternatives=(ScreenAnchor('home/common_btn_close_white.png', (195, 1100, 330, 150), .95),))
BACK = ScreenSpec('home.back', (
    ScreenAnchor('home/common_btn_back.png', (0, 1110, 175, 125)),
), alternatives=(ScreenAnchor('home/common_btn_back.png', (0, 0, 175, 105)),))
TRAIN = ScreenSpec('home.train_btn', (ScreenAnchor('home/btn_train.png', (440, 930, 280, 220)),))
GACHA_LEAVE = ScreenSpec('home.gacha_leave', COMMON_GACHA.anchors, is_redline=True)
SCREENS = (CLOSE, BACK, TRAIN, GACHA_LEAVE)
# 恢复框可能覆盖转蛋背景，优先停手；培育卡可能被气泡遮挡，不用于断言主页。
REDLINES = tuple(sorted(COMMON_REDLINE_SPECS, key=lambda s: s == COMMON_GACHA))
EXPECTED = (CLOSE, BACK, COMMON_HOME)
