from dataclasses import dataclass
from typing import Literal

from maaura.core.text_norm import normalize_for_match


@dataclass(frozen=True, slots=True)
class ScenarioSpec:
    id: str
    index: int
    label: str
    keywords: tuple[str, ...]


LATEST_SCENARIO_ID = 'latest'
SCENARIOS: tuple[ScenarioSpec, ...] = (
    ScenarioSpec('ura_1', 1, '第 1 剧本 · 新設立！URA 決勝系列賽',
                 ('ura', '决胜系列赛', '新设立')),
    ScenarioSpec('aoharu_2', 2, '第 2 剧本 · 青春盃～閃耀吧，團隊的羈絆～',
                 ('青春杯', '团队的羁绊', '闪耀吧')),
    ScenarioSpec('mant_3', 3, '第 3 剧本 · Make a new track!!～巔峰盃開跑～',
                 ('makeanewtrack', '巅峰杯', '开跑')),
    ScenarioSpec('grand_live_4', 4, '第 4 剧本 · 我們的 Grand Live',
                 ('grandlive', '系起', '照亮', '我们的grand')),
    ScenarioSpec('grand_masters_5', 5, '第 5 剧本 · Grand Masters -繼承者們-',
                 ('grandmasters', '继承者', '三女神')),
    ScenarioSpec('larc_6', 6, '第 6 剧本 · Reach for the stars 凱旋門賞計畫',
                 ('reachforthestars', '凯旋门', 'larc')),
    ScenarioSpec('uaf_7', 7, '第 7 剧本 · U.A.F. Ready GO!',
                 ('uaf', 'readygo', '运动员')),
    ScenarioSpec('food_8', 8, '第 8 剧本 · 收穫！滿腹！大豐食祭',
                 ('大丰食祭', '收获', '满腹')),
    ScenarioSpec('mech_9', 9, '第 9 剧本 · 打造夢想的機械賽馬娘',
                 ('机械赛马娘', '打造梦想', 'st2')),
    ScenarioSpec('legends_10', 10, '第 10 剧本 · The Twinkle Legends',
                 ('twinklelegends', 'thetwinkle')),
    # 艺术字「島」实测会误读为「鳥」，保留副标题和首行介绍作独立证据。
    ScenarioSpec('island_11', 11, '第 11 剧本 · 歡迎來到無人島',
                 ('designyourisland', '无人岛计画', '无人岛计划', '突如其来的无人', '欢迎来到')),
)
SCENARIO_BY_ID: dict[str, ScenarioSpec] = {spec.id: spec for spec in SCENARIOS}
VALID_SCENARIO_IDS: frozenset[str] = frozenset((*SCENARIO_BY_ID, LATEST_SCENARIO_ID))
_SIMPLIFIED = str.maketrans(
    '無島計畫來歡決勝設盃閃團隊羈絆巔開繫現們繼凱門賞運動員穫滿豐夢機賽馬傳說',
    '无岛计画来欢决胜设杯闪团队羁绊巅开系现们继凯门赏运动员获满丰梦机赛马传说',
    ".'’",
)


def normalize_scenario_text(text: str) -> str:
    return normalize_for_match(text).translate(_SIMPLIFIED)


def scenario_options() -> list[dict[str, str]]:
    return [dict(label='自动选择最新剧本', value=LATEST_SCENARIO_ID),
            *(dict(label=spec.label, value=spec.id) for spec in reversed(SCENARIOS))]


def _fixed_spec(scenario_id: str) -> ScenarioSpec:
    if scenario_id not in SCENARIO_BY_ID:
        raise ValueError(f'scenario={scenario_id!r} 应为 {sorted(VALID_SCENARIO_IDS)} 之一')
    return SCENARIO_BY_ID[scenario_id]


def matches_scenario(page: tuple[int, int] | None, info_text: str, scenario_id: str) -> bool:
    if scenario_id == LATEST_SCENARIO_ID:
        return page is not None and page[0] == page[1] >= 1
    spec = _fixed_spec(scenario_id)
    # 1/11 也是 11/11 的子串，且新剧本只改变总页数。
    if page is None or not 1 <= page[0] == spec.index <= page[1]:
        return False
    info = normalize_scenario_text(info_text)
    return any(word in info for word in spec.keywords)


def choose_carousel_direction(page: tuple[int, int] | None, scenario_id: str) -> Literal['next', 'prev']:
    if page is None or not 1 <= page[0] <= page[1]:
        return 'prev'
    cur, total = page
    target = total if scenario_id == LATEST_SCENARIO_ID else min(_fixed_spec(scenario_id).index, total)
    forward, backward = (target - cur) % total, (cur - target) % total
    return 'next' if forward <= backward else 'prev'
