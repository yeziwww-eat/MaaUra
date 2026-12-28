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
    anchors=(ScreenAnchor("common/refill_confirm.png", (40, 845, 650, 110)),),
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
        ScreenAnchor("common/home_tab.png", (315, 1242, 80, 38)),
        ScreenAnchor("common/home_gift_icon.png", (560, 840, 150, 140)),
    ),
)

COMMON_REDLINE_SPECS = (COMMON_GACHA, COMMON_REFILL_PANEL, COMMON_REFILL_CONFIRM)
