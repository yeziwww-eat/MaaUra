"""离线审计注册屏的同帧共现、暗态穿透和结构分余量。"""

import argparse
import os
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from functools import partial
from hashlib import sha256
from itertools import combinations, zip_longest
from pathlib import Path
from time import perf_counter

import numpy as np
from PIL import Image

from maaura.core.atomic_io import write_json_atomic
from maaura.core.paths import runtime_paths, templates_dir
from maaura.core.region import resolve_template_path
from maaura.tasks._base import ScreenSpec
from maaura.vision.common_screens import (
    COMMON_HOME,
    COMMON_RACE_SKIP,
    COMMON_REDLINE_SPECS,
    COMMON_SAFE_POPUPS,
)
from maaura.vision.matcher import TemplateMatcher, to_gray_f32


def registered_screens() -> tuple[ScreenSpec, ...]:
    from maaura.tasks.registry import list_plugins

    specs = [*COMMON_REDLINE_SPECS, *(s for s, _ in COMMON_SAFE_POPUPS), COMMON_HOME, COMMON_RACE_SKIP]
    specs.extend(s for plugin in list_plugins() for s in plugin.screens())
    unique = {}
    for spec in specs:
        if unique.setdefault(spec.screen_id, spec) != spec:
            raise ValueError(f'同名屏定义冲突: {spec.screen_id}')
    return tuple(unique.values())


def _keys(spec):
    for anchor in (*spec.anchors, *spec.alternatives):
        yield from (anchor.template, *anchor.alternates)


def _sample(directory, limit):
    # 按目录轮转，避免一个长录像或重复转储独占预算。
    groups = defaultdict(list)
    for path in sorted(directory.rglob('*.png')):
        groups[path.parent].append(path)
    seen, paths, invalid = set(), [], []
    for batch in zip_longest(*groups.values()):
        for path in filter(None, batch):
            try:
                with Image.open(path) as image:
                    if image.size != (720, 1280) or image.format != 'PNG':
                        continue
                digest = sha256(path.read_bytes()).digest()
            except OSError as exc:
                invalid.append(str(exc))
                continue
            if digest not in seen:
                seen.add(digest)
                paths.append(path)
                if len(paths) == limit:
                    return paths, invalid
    return paths, invalid


def _evidence(matcher, spec, frame, gray, means):
    # 生产匹配只返回最弱分；命中后再追溯实际皮肤、各锚阈值与色距。
    def probe(anchor):
        for key in (anchor.template, *anchor.alternates):
            single = replace(anchor, template=key, alternates=())
            score, (x, y, w, h) = matcher.match_anchor(gray, single, frame_bgr=frame)
            if score >= anchor.threshold:
                rgb = frame[y:y+h, x:x+w].mean(axis=(0, 1))[::-1]
                return dict(template=key, margin=score-anchor.threshold,
                            rgb_distance=float(np.linalg.norm(rgb-means[key])))

    hits = []
    for anchor in spec.anchors:
        hit = probe(anchor)
        if not hit:
            break
        hits.append(hit)
    else:
        if hits or spec.color_points:
            return hits
    for anchor in spec.alternatives:
        if hit := probe(anchor):
            return [hit]
    raise ValueError(f'无法复现命中屏: {spec.screen_id}')


def _scan(paths, *, specs, root):
    matcher = TemplateMatcher(root)
    means = {}
    for key in {k for spec in specs for k in _keys(spec)}:
        with Image.open(resolve_template_path(root, key)) as image:
            rgb = np.asarray(image.convert('RGB'))
        matcher.register_template_array(key, rgb[:, :, ::-1])
        means[key] = rgb.mean(axis=(0, 1))
    results, invalid = [], []
    for path in paths:
        try:
            with Image.open(path) as image:
                frame = np.asarray(image.convert('RGB'))[:, :, ::-1].copy()
        except OSError as exc:
            invalid.append(str(exc))
            continue
        gray = to_gray_f32(frame)
        dim = None
        hits = {}
        for spec in specs:
            match = matcher.match_screen(frame, spec, frame_gray=gray)
            if not match:
                continue
            anchors = _evidence(matcher, spec, frame, gray, means)
            margin = min((a['margin'] for a in anchors), default=None)
            leaks = []
            if anchors:
                if dim is None:
                    dim = (frame * np.float32(.63)).astype(np.uint8)
                    dark_gray = to_gray_f32(dim)
                if matcher.match_screen(dim, spec, frame_gray=dark_gray):
                    leaks = _evidence(matcher, spec, dim, dark_gray, means)
            hits[spec.screen_id] = match.score, margin, leaks
        results.append((path, hits))
    return results, invalid


def _rank(results, specs, directory):
    stats, pairs, leaks = {}, {}, {}
    safe = {s.screen_id for s, _ in COMMON_SAFE_POPUPS}
    red = {s.screen_id for s in specs if s.is_redline}
    for s in specs:
        unchecked = [a.template for a in (*s.anchors, *s.alternatives) if a.color_tolerance is None]
        stats[s.screen_id] = dict(screen=s.screen_id, hits=0, rate=0., min_score=None,
                                  margin=None, unchecked=unchecked)
    for path, hits in results:
        shot = path.relative_to(directory).as_posix()
        for pair in combinations(sorted(hits), 2):
            category = ('REDLINE' if red.intersection(pair) else 'POPUP' if safe.intersection(pair)
                        else 'CROSS' if pair[0].split('.')[0] != pair[1].split('.')[0] else 'STAGE')
            row = pairs.setdefault(pair, dict(screens=pair, kind=category, count=0, example=shot))
            row['count'] += 1
        for name, (score, margin, dark) in hits.items():
            row = stats[name]
            row['hits'] += 1
            row['rate'] = row['hits']/len(results)
            if row['min_score'] is None or score < row['min_score']:
                row.update(min_score=score, weakest=shot)
            if margin is not None and (row['margin'] is None or margin < row['margin']):
                row.update(margin=margin, edge=shot)
            for a in dark:
                key = name, a['template']
                leak = leaks.setdefault(key, dict(screen=name, template=key[1], count=0, rgb_distance=-1))
                leak['count'] += 1
                if a['rgb_distance'] > leak['rgb_distance']:
                    leak.update(rgb_distance=a['rgb_distance'], example=shot)
    priority = ('REDLINE', 'POPUP', 'CROSS', 'STAGE')
    return dict(frames=len(results), screens=sorted(stats.values(), key=lambda r: -r['hits']),
                collisions=sorted(pairs.values(), key=lambda r: (priority.index(r['kind']), -r['count'])),
                gray_leaks=sorted(leaks.values(), key=lambda r: (-r['count'], -r['rgb_distance'])))


def audit(directory: Path, specs: tuple[ScreenSpec, ...], root: Path, limit: int = 200) -> dict:
    if limit <= 0 or not directory.is_dir():
        raise ValueError(f'shots-dir={directory}, limit={limit}，期望存在的目录和正整数')
    files = {k: resolve_template_path(root, k) for s in specs for k in _keys(s)}
    missing = sorted(k for k, p in files.items() if not p.is_file())
    unused = set(root.rglob('*.png')) - set(files.values())
    skipped = [s.screen_id for s in specs if set(_keys(s)).intersection(missing)]
    active = tuple(s for s in specs if s.screen_id not in skipped)
    paths, invalid = _sample(directory, limit)
    workers = min(10, os.cpu_count() or 1, max(1, len(paths)//5))
    scan = partial(_scan, specs=active, root=root)
    if workers == 1:
        batches = [scan(paths)]
    else:
        with ProcessPoolExecutor(workers) as pool:
            batches = list(pool.map(scan, [paths[i::workers] for i in range(workers)]))
    results = sorted(item for batch, _ in batches for item in batch)
    invalid.extend(error for _, errors in batches for error in errors)
    return dict(_rank(results, active, directory), missing=missing, skipped=skipped, invalid=invalid,
                unreferenced=sorted(p.relative_to(root).as_posix() for p in unused))


def _print_report(report):
    print(f"frames={report['frames']} screens={len(report['screens'])} "
          f"unreferenced={len(report['unreferenced'])} missing={report['missing']} "
          f"skipped={report['skipped']} invalid={report['invalid']}")
    print(f"[COLLISION] {len(report['collisions'])} pairs (co-occurrence, not confirmed errors)")
    for kind in ('REDLINE', 'POPUP', 'CROSS', 'STAGE'):
        pairs = [r for r in report['collisions'] if r['kind'] == kind]
        top = pairs[:8] if kind in ('CROSS', 'STAGE') else pairs
        print(f'{kind} Top {len(top)} / {len(pairs)}')
        for r in top:
            print(r['count'], ' + '.join(r['screens']), r['example'])
    print(f"[GRAY_LEAK] {len(report['gray_leaks'])} (63%, max RGB distance)")
    for r in report['gray_leaks']:
        print(f"{r['count']} {r['screen']} {r['template']} RGB={r['rgb_distance']:.2f} {r['example']}")
    hits = [r for r in report['screens'] if r['hits']]
    edges = sorted((r for r in hits if r['margin'] is not None), key=lambda r: r['margin'])
    for title, rows in [('HIGH_RATE', hits), ('LOW_MARGIN', edges)]:
        print(f'[{title}] Top 10 / {len(rows)} (* unchecked color)')
        for r in rows[:10]:
            flag = '*' if r['unchecked'] else ''
            margin = '-' if r['margin'] is None else f"{r['margin']:.4f}"
            sample = r['edge'] if title == 'LOW_MARGIN' else r['weakest']
            print(f"{r['screen']}{flag} {r['hits']} {r['rate']:.1%} min={r['min_score']:.4f} "
                  f"margin={margin} {sample}")


def main(argv=None) -> int:
    start = perf_counter()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--shots-dir', type=Path, default=runtime_paths().tmp)
    parser.add_argument('--limit', type=int, default=200)
    parser.add_argument('--json', type=Path)
    args = parser.parse_args(argv)
    if args.limit <= 0 or not args.shots_dir.is_dir():
        parser.error(f'--shots-dir={args.shots_dir}, --limit={args.limit}，期望存在的目录和正整数')
    report = audit(args.shots_dir, registered_screens(), templates_dir(), args.limit)
    _print_report(report)
    if args.json:
        write_json_atomic(args.json, report, keep_backup=False)
    print(f'elapsed={perf_counter()-start:.2f}s')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
