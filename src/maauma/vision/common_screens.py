from maauma.tasks._base import ScreenAnchor, ScreenSpec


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
COMMON_HOME = ScreenSpec(
    "common.home",
    # 页签楼体有动画；只搜静态字形和下沿，避免礼物盒边框错位命中。
    anchors=(ScreenAnchor("common/home_tab.png", (315, 1242, 80, 38)),),
)

COMMON_REDLINE_SPECS = (COMMON_GACHA, COMMON_REFILL_PANEL, COMMON_REFILL_CONFIRM)
