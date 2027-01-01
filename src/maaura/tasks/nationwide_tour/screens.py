from maaura.tasks._base import ColorPoint, ScreenAnchor, ScreenSpec

TOUR_HOME_ENTRY = ScreenSpec('nationwide_tour.home_entry', (
    ScreenAnchor('nationwide_tour/home_tour_icon.png', (303, 1057, 55, 65), offset=(6, 6)),))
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


def anchor(name, roi, *skins, threshold=.94, tolerance=38.):
    # 「選擇巡演」与「選擇賽場」实测相关性达 .903。
    return ScreenAnchor(f'nationwide_tour/{name}.png', roi, threshold=threshold, offset=(6, 6), color_tolerance=tolerance,
                        alternates=tuple(f'nationwide_tour/{skin}.png' for skin in skins))


def screen(name, *anchors):
    return ScreenSpec('nationwide_tour.' + name, anchors)


TOUR_HUB = screen('hub', anchor('hub', (20, 14, 91, 29)))
TOUR_MAP = screen('map', anchor('map', (20, 14, 91, 29)))
CONTINUE = anchor('next', (317, 1062, 86, 40))
TOUR_DETAIL = screen('detail', *TOUR_MAP.anchors, CONTINUE)
TOUR_OPTIONS = screen('options', anchor('options', (20, 14, 91, 29)), anchor('pick', (250, 1062, 220, 40)))
TOUR_TEAM = screen('team', anchor('team', (20, 14, 168, 29)), CONTINUE)
# 白底棕字灰化后平均色差较小，不能沿用大面积绿钮的容差。
BOND_ORDER = screen('bond_order', anchor('bond', (420, 896, 61, 20), tolerance=12.),
                    anchor('ascending', (610, 897, 63, 20), tolerance=12.))
TEAM_RESET = screen('team_reset', anchor('reset', (177, 978, 49, 21), tolerance=12.))
TOUR_CONFIRM = screen('confirm', anchor('confirm', (20, 14, 132, 29)),
                      anchor('question', (225, 1001, 267, 31)), anchor('start', (309, 1062, 96, 40)))
# 顶部成就通知可能盖住标题上半部；底部必须同时命中左侧返回按钮，不能点到再次巡演。
TOUR_RESULT = screen('result', anchor('result', (180, 106, 362, 46)), anchor('return', (110, 1156, 188, 41)))
TOUR_RESULT_CONTINUE = screen('result_continue', anchor('result', (180, 106, 362, 46), tolerance=28.),
                              anchor('result_continue', (250, 1152, 220, 50), tolerance=28.))
TOUR_STORY = screen('story', anchor('story', (240, 391, 240, 43)), anchor('body', (250, 696, 220, 34)),
                    anchor('close', (319, 814, 82, 40)))
TOUR_STORY_TALL = screen('story_tall', anchor('story_tall', (240, 43, 240, 43)),
                         anchor('body_tall', (260, 1094, 200, 34), 'body_multi'), anchor('close', (319, 1162, 82, 40)))
TOUR_LOADING = screen('loading', anchor('loading', (389, 1219, 218, 37)))
REWARD_BANNER = screen('reward_banner', anchor('reward_banner', (26, 534, 96, 23)))
# 盛冈底图较亮，横幅实测 .9023；另须同帧倒计时为零。
DONE = tuple(screen(f'done_{i}', anchor('done', (68, 594+144*i, 152, 34), threshold=.88)) for i in range(3))
EMPTY = tuple(screen(f'empty_{i}', anchor('empty', (302, 630+144*i, 114, 31))) for i in range(3))
PAGES = {HUB: TOUR_HUB, MAP: TOUR_MAP, OPTIONS: TOUR_OPTIONS, TEAM: TOUR_TEAM, CONFIRM: TOUR_CONFIRM}
INCOMPLETE = tuple(screen('pending_' + spec.screen_id.split('.')[-1], spec.anchors[0])
                   for spec in (TOUR_CONFIRM, TOUR_OPTIONS, TOUR_TEAM, TOUR_RESULT, TOUR_STORY, TOUR_STORY_TALL))
REWARDS = (TOUR_STORY, TOUR_STORY_TALL, TOUR_RESULT, TOUR_RESULT_CONTINUE)
TEMPLATES = (TOUR_HOME_ENTRY, *PAGES.values(), TOUR_DETAIL, *REWARDS, TOUR_LOADING, REWARD_BANNER,
             BOND_ORDER, TEAM_RESET, *DONE, *EMPTY)


def story_green(frame, position):
    b, g, r = map(int, frame[position])
    return g > 145 and g > max(b, r) + 40
