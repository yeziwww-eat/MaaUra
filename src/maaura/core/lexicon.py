"""区服词典仅提供语言提示，不替代同帧安全判定。"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, fields
from functools import cache, lru_cache
from typing import TypeVar
from unicodedata import normalize

from maaura.core.paths import assets_dir
from maaura.core.region import DEFAULT_REGION_ID, get_region, list_regions

Words = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Redline:
    gem_currency: Words
    gem_spend_verbs: Words
    gem_strong_words: Words
    reward_verbs: Words
    ask_refill_words: Words
    refill_item_words: Words
    gacha_labels: Words
    crystal_words: Words
    crystal_consume_verbs: Words


@dataclass(frozen=True, slots=True)
class ServiceNotice:
    maintenance: Words
    app_update: Words
    date_changed: Words
    connection_error: Words
    loading: Words


@dataclass(frozen=True, slots=True)
class SafeActions:
    close: Words
    cancel: Words
    ok: Words
    continue_: Words
    skip: Words
    back: Words


@dataclass(frozen=True, slots=True)
class Race:
    surfaces: Words
    distances: Words
    styles: Words
    stats: Words


@dataclass(frozen=True, slots=True)
class RegionLexicon:
    region: str
    redline: Redline
    service_notice: ServiceNotice
    safe_actions: SafeActions
    race: Race


Group = TypeVar('Group', Redline, ServiceNotice, SafeActions, Race)


def supported_regions() -> tuple[str, ...]:
    return tuple(profile.id for profile in list_regions())


def normalize_region(region: str) -> str:
    if not isinstance(region, str):
        raise ValueError(f'region={region!r}，期望 {supported_regions()}')
    return get_region(region).id


def _group(data: dict, name: str, cls: type[Group]) -> Group:  # noqa: UP047 —— PEP 695 迁移另立任务，勿在加固 PR 改语法
    raw = data.get(name)
    expected = {field.name.removesuffix('_') for field in fields(cls)}
    if not isinstance(raw, dict) or raw.keys() != expected:
        raise ValueError(f'{name}={raw!r}，期望字段 {sorted(expected)}')
    result: dict[str, Words] = {}
    for field in fields(cls):
        key = field.name.removesuffix('_')
        items = raw[key]
        if (not isinstance(items, list) or not items or
                any(not isinstance(w, str) or not w or w != w.strip() for w in items) or
                len(set(items)) != len(items)):
            raise ValueError(f'{name}.{key}={items!r}，期望非空、无重复、无首尾空白的字符串列表')
        result[field.name] = tuple(items)
    return cls(**result)


@cache
def _load(region: str) -> RegionLexicon:
    path = assets_dir() / get_region(region).locale_file
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError(f'{path}={data!r}，期望 JSON 对象')
    version = data.get('schema_version')
    if type(version) is not int or version != 1:
        raise ValueError(f'{path}: schema_version={version!r}，期望整数 1')
    if data.get('region') != region:
        raise ValueError(f"{path}: region={data.get('region')!r}，期望 {region!r}")
    return RegionLexicon(region, _group(data, 'redline', Redline), _group(data, 'service_notice', ServiceNotice),
                         _group(data, 'safe_actions', SafeActions), _group(data, 'race', Race))


def get_lexicon(region: str = DEFAULT_REGION_ID) -> RegionLexicon:
    return _load(normalize_region(region))


@lru_cache(maxsize=1)
def _distinct_terms() -> dict[str, set[str]]:
    # 台服红线和维护常量已转简，不能拿它们反推原始字形。
    terms: dict[str, set[str]] = {}
    for region in supported_regions():
        lex = get_lexicon(region)
        terms[region] = set(lex.redline.gacha_labels)
        for group in (lex.race, lex.safe_actions):
            for field in fields(group):
                terms[region].update(getattr(group, field.name))
    return {r: words.difference({'確認'}, *(other for s, other in terms.items() if s != r))
            for r, words in terms.items()}


def detect_region_hint(texts: Sequence[str] | str) -> str | None:
    text = normalize('NFKC', texts if isinstance(texts, str) else '\n'.join(texts))
    if not text.strip():
        return None
    hits = {r for r, words in _distinct_terms().items() if any(word in text for word in words)}
    if re.search('[ぁ-ゖァ-ヺ]', text):
        hits.add('jp')
    # 避开日文共用的「獲得」「報酬」「有償」「距離」「確認」等字形。
    if re.search('[寶轉賽藥體變應關網錯獎]|維護|伺服器|連線|購買|馬娘|恢復|領取|遊戲', text):
        hits.add('tw')
    if re.search('[宝转维护赛马药变应训练领关网错误奖购买竞偿获复离费认优闪补务]|游戏', text):
        hits.add('cn')
    return hits.pop() if len(hits) == 1 else None
