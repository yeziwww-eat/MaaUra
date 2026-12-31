from maaura.tasks._base import ColorPoint, ScreenAnchor, ScreenSpec

TOUR_HOME_ENTRY = ScreenSpec('nationwide_tour.home_entry', (
    ScreenAnchor('nationwide_tour/home_tour_icon.png', (303, 1057, 55, 65), offset=(6, 6)),))
TEMPLATES = (TOUR_HOME_ENTRY,)
VENUES = ('札幌', '函館', '盛岡', '新潟', '福島', '中山')
HUB, MAP, OPTIONS, TEAM, CONFIRM = '全國巡演', '選擇賽場', '選擇巡演', '選擇參加的賽馬娘', '巡演開始確認'
HEADER = (5, 5, 220, 50)
POPUP = ((190, 300, 340, 56), (95, 495, 530, 50), (95, 555, 530, 50))
# 目录底部「一起縮短時間」(352,1042,167,80) 是绝对禁区；只点完成横幅或空位。
SLOTS = tuple(((60, 588+d, 145, 42), (285, 624+d, 150, 40), (418, 600+d, 166, 36))
              for d in (0, 144, 288))
CARDS = tuple((x, y, 150, 46) for y in (670, 815, 960) for x in (175, 510))
MAP_HEADER = (15, 12, 100, 32)
DETAIL, NEXT = (325, 167, 70, 42), (300, 1050, 130, 60)
OPTION, DURATION, PICK = (240, 355, 300, 50), (580, 625, 110, 55), (240, 1045, 260, 70)
# 合框曾误读 515；教学页的继续在危险带，不能作为选人确认。
SELECTED, CAPACITY, TUTORIAL = (174, 891, 30, 38), (214, 891, 30, 38), (280, 1180, 160, 52)
NAME, QUESTION, START = (235, 460, 295, 55), (215, 991, 300, 49), (300, 1050, 100, 60)
RESULT, CLOSE, RETURN = (200, 60, 320, 75), (280, 1140, 160, 60), (65, 1140, 255, 60)
ITEMS = (240, 955, 240, 55)
STORY_TITLE, STORY_BODY, STORY_CLOSE = (225, 394, 270, 42), (230, 693, 260, 40), (313, 813, 94, 44)
STORY_TALL_TITLE, STORY_TALL_BODY = (225, 40, 270, 50), (240, 1085, 240, 45)
CARD_LIGHTS = tuple(ColorPoint(x+130, y+5, (255,)*3, 35) for x, y, _, _ in CARDS)
STORIES = (
    (STORY_TITLE, STORY_BODY, STORY_CLOSE, (410, 190), ColorPoint(260, 830, (255,)*3, 39)),
    (STORY_TALL_TITLE, STORY_TALL_BODY, CLOSE, (65, 190), ColorPoint(260, 1180, (255,)*3, 39)),
)


def story_green(frame, position):
    b, g, r = map(int, frame[position])
    return g > 145 and g > max(b, r) + 40
