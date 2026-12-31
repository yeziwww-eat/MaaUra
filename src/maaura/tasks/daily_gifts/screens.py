from maaura.tasks._base import ScreenAnchor, ScreenSpec


def _spec(name, template, roi):
    return ScreenSpec(f'daily_gifts.{name}', (ScreenAnchor(f'daily_gifts/{template}.png', roi, offset=(6, 6)),))


# 实机右栏上方是任务，下方才是礼物；反置会导致两张模板均落在搜索区外。
GIFT_ICON = _spec('gift_icon', 'icon_gift', (560, 840, 150, 140))
GIFT_CLAIM_ALL = _spec('gift_claim_all', 'gift_btn_claim_all', (340, 1080, 360, 140))
GIFT_CLOSE = _spec('gift_close', 'gift_btn_close', (40, 1080, 360, 140))
# 多件奖励的「領取完畢」会把关闭键下推到底部，横向限中避免命中礼物盒左侧关闭键。
GIFT_RESULT_CLOSE = _spec('gift_result_close', 'common_btn_close_white', (180, 700, 360, 550))
MISSION_ICON = _spec('mission_icon', 'icon_mission', (560, 740, 150, 140))
MISSION_BACK = _spec('mission_back', 'common_btn_back', (10, 1025, 190, 165))
SCREENS = (GIFT_ICON, GIFT_CLAIM_ALL, GIFT_CLOSE, GIFT_RESULT_CLOSE, MISSION_ICON, MISSION_BACK)
MISSION_TABS = {'每日': (100, 485), '主要': (265, 485), '稱號': (460, 485), '限定': (645, 485)}
MISSION_CLAIM_ALL = (360, 1105)
