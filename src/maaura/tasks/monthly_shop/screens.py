import numpy as np

from maaura.tasks._base import ScreenAnchor, ScreenSpec
from maaura.vision.matcher import color_ratio_in_roi, match_template_zncc, to_gray_f32

SHOP_HOME_ENTRY = ScreenSpec('monthly_shop.home_entry', (
    ScreenAnchor('monthly_shop/home_shop_icon.png', (214, 1060, 68, 62), offset=(6, 6), color_tolerance=35.0),))
HEADER, BALANCE = (5, 4, 90, 50), (525, 9, 147, 34)
LIST = (140, 460, 415, 560)
HEADING, TITLE = (280, 305, 165, 50), (210, 496, 300, 40)
COST, QTY = (146, 827, 427, 43), (340, 652, 42, 46)
BEFORE, AFTER = (286, 753, 119, 34), (479, 753, 120, 35)
CANCEL, CONFIRM = (150, 886, 105, 65), (376, 880, 283, 79)
RECEIPT, PAID = (282, 395, 155, 43), (468, 710, 130, 35)
SHOPS = {'friend_pt': ('好友Pt', (130, 520, 170, 65)), 'clover': ('四葉草', (470, 665, 190, 60)),
         'rainbow_hoof': ('彩虹蹄鐵', (75, 460, 150, 55)), 'gold_hoof': ('黃金蹄鐵', (300, 460, 155, 55)),
         'silver_hoof': ('白銀蹄鐵', (535, 460, 145, 55))}

def _currency(key):
    roi = (487, 9, 43, 33) if key == 'clover' else (485, 10, 31, 30)
    anchor = ScreenAnchor(f'monthly_shop/{key.split("_")[0]}_icon.png', roi, offset=(6, 6), color_tolerance=35.0)
    return ScreenSpec('monthly_shop.' + key, (anchor,))

SPECS = {key: _currency(key) for key in SHOPS if key != 'friend_pt'}
SHOP_CLOVER, SHOP_RAINBOW_HOOF, SHOP_GOLD_HOOF, SHOP_SILVER_HOOF = SPECS.values()
SPECS['home_entry'] = SHOP_HOME_ENTRY

def friend_icon(frame):
    return color_ratio_in_roi(frame, (485, 10, 31, 30), lambda b,g,r: (r > g+35) & (b > g+15)) > .4

def same_currency(frame, y):
    # 同店也不能假定每一行都扣顶栏币，取同帧图标内芯避开行底色。
    def smooth(crop):
        # 好友币行图标存在亚像素偏移，平滑后无需放低相关度阈值。
        return np.lib.stride_tricks.sliding_window_view(to_gray_f32(crop), (3,3)).mean(axis=(-1,-2))
    icon = smooth(frame[12:38, 487:514])
    icon -= icon.mean()
    norm = np.linalg.norm(icon)
    return norm > 1e-6 and match_template_zncc(smooth(frame[y+20:y+78, 198:254]), icon, norm)[0] >= .90
