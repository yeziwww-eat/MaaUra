from maaura.tasks._base import ScreenAnchor, ScreenSpec


EX_TITLE = (225, 25, 270, 85)
EX_NAME = (40, 110, 640, 200)
EX_REQUIREMENT = (40, 560, 460, 95)
EX_TRACK = (45, 400, 399, 48)
EX_ENTRY = (400, 1120, 250, 110)
EX_ENTRY_TEXT = (468, 1154, 104, 52)
EX_CANCEL = (60, 1120, 250, 110)
EX_SELECT = (15, 10, 160, 34)
EX_DECIDE = (313, 1055, 94, 49)
EX_VIEW = (340, 1000, 350, 230)
EX_LINEUP = (348, 70, 95, 39)
EX_NEXT = (303, 1148, 120, 53)
EX_PADDOCK = (315, 24, 115, 41)
EX_FORWARD = (279, 1146, 161, 55)
EX_WIN = (136, 25, 175, 35)
EX_RANK = (98, 225, 198, 150)
EX_WIN_NEXT = (303, 1148, 120, 59)
EX_RESULT = (40, 110, 640, 480)
EX_CLOSE = (220, 1120, 280, 100)


def _anchor(name, x, y, w, h):
    return ScreenAnchor(f'story/{name}.png', (x-6, y-6, w+12, h+12), 0.92)


STORY_CATEGORIES = ScreenSpec('story.categories', (
    _anchor('category_heading', 52, 164, 79, 45), _anchor('category_main', 151, 908, 122, 29),
    _anchor('category_character', 430, 908, 157, 30)))
MAIN_PARTS = ScreenSpec('story.parts', (
    _anchor('parts_heading', 22, 17, 86, 24), _anchor('parts_first', 35, 537, 148, 52),
    _anchor('parts_second', 375, 536, 130, 54)))
MAIN_CHAPTERS = ScreenSpec('story.chapters', (
    _anchor('chapter_part_heading', 15, 12, 82, 33), _anchor('chapter_first', 477, 441, 168, 41),
    _anchor('chapter_first_title', 468, 497, 176, 27)))
EPISODES_LIST = ScreenSpec('story.episodes', (
    _anchor('episodes_heading', 21, 17, 128, 27), _anchor('episodes_back', 51, 1066, 62, 28),
    _anchor('episodes_book_settings', 570, 1068, 102, 27)))
# 主线标题包含具体章号，角色故事只能复用底栏。
CHARACTER_LIST = ScreenSpec('story.character', EPISODES_LIST.anchors[1:])
PLAY_DIALOG = ScreenSpec('story.play', (
    _anchor('play_title', 264, 398, 193, 35), _anchor('voice_heading', 32, 618, 94, 29),
    _anchor('play_ok', 481, 815, 75, 38)))
CONNECTION_LOST = ScreenSpec('story.connection', (
    _anchor('connection_title', 295, 398, 132, 34), _anchor('connection_message', 230, 597, 251, 28),
    _anchor('return_title', 301, 816, 119, 36)))
SCREENS = (CONNECTION_LOST, PLAY_DIALOG, STORY_CATEGORIES, MAIN_PARTS, MAIN_CHAPTERS, EPISODES_LIST, CHARACTER_LIST)
