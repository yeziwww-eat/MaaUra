"""检查注册模板、孤儿 PNG 与三服迁移工作量（文件名启发式估算）。"""

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path

from PIL import Image

from maaura.core import paths
from maaura.core.region import list_regions, resolve_template_path
from maaura.tasks.registry import list_plugins
from maaura.vision.common_screens import (
    COMMON_HOME,
    COMMON_RACE_SKIP,
    COMMON_REDLINE_SPECS,
    COMMON_SAFE_POPUPS,
)

_GRAPHIC = re.compile(r'(?:^|_)(?:icon|btn_back|skip|radio|check|badge|clover|rainbow|gold|silver)')


def screen_groups():
    common = (*COMMON_REDLINE_SPECS, *(s for s, _ in COMMON_SAFE_POPUPS), COMMON_HOME, COMMON_RACE_SKIP)
    return {'common': common, **{p.id: tuple(p.screens()) for p in list_plugins()}}


def _graphic(key):
    path = Path(key.lower())
    return path.parts[0] == 'shared' or bool(_GRAPHIC.search(path.stem))


def _stats(keys, graphics):
    graphic = len(graphics.intersection(keys))
    total = len(keys)
    return dict(total=total, graphic=graphic, regional=total-graphic,
                graphic_pct=round(100*graphic/total, 2) if total else 0,
                regional_pct=round(100*(total-graphic)/total, 2) if total else 0)


def _health(path, rois):
    try:
        with Image.open(path, formats=['PNG']) as image:
            image.load()
            w, h = image.size
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        return f'PNG decode: {exc}'
    for width, height in sorted(rois):
        if not (0 < w <= width and 0 < h <= height):
            return f'{w}x{h} exceeds ROI {width}x{height}'
    return None


def check_assets(root):
    limits = defaultdict(set)
    owners = {}
    for name, specs in screen_groups().items():
        owners[name] = set()
        for spec in specs:
            for anchor in (*spec.anchors, *spec.alternatives):
                for key in (anchor.template, *anchor.alternates):
                    owners[name].add(key)
                    limits[key].add(anchor.roi[2:])
    disk = {p for p in root.rglob('*') if p.suffix.lower() == '.png' and p.is_file()}
    referenced = defaultdict(set)
    missing = []
    manifest = {'graphic': [], 'regional': []}
    for key in sorted(limits):
        default = resolve_template_path(root, key)
        if not default.is_file():
            missing.append(key)
        logical = default.relative_to(root).as_posix()
        manifest['graphic' if _graphic(logical) else 'regional'].append(key)
        for region in list_regions():
            path = resolve_template_path(root, key, region=region.id)
            if path.is_file():
                referenced[path].update(limits[key])
    invalid = {}
    for path in sorted(disk):
        if error := _health(path, referenced.get(path, ())):
            invalid[path.relative_to(root).as_posix()] = error
    orphan = sorted(p.relative_to(root).as_posix() for p in disk - referenced.keys())
    graphics = set(manifest['graphic'])
    files = sorted(p.relative_to(root).as_posix() for p in disk)
    icons = {key for key in files if _graphic(key)}
    return dict(png=len(disk), missing=missing, orphan=orphan, invalid=invalid, manifest=manifest,
                disk_summary=_stats(files, icons), disk_graphic=sorted(icons),
                disk_regional=[key for key in files if key not in icons],
                summary=_stats(limits, graphics),
                plugins={name: _stats(keys, graphics) for name, keys in owners.items()})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--templates-dir', type=Path, default=paths.templates_dir())
    parser.add_argument('--allow-missing', action='store_true')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if args.templates_dir.exists() and not args.templates_dir.is_dir():
        parser.error(f'--templates-dir={args.templates_dir}，期望目录')
    report = check_assets(args.templates_dir)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(f"PNG={report['png']}")
        for key in ('missing', 'orphan', 'invalid'):
            print(f'[{key}] {len(report[key])}', report[key])
        print('[migration] plugin total graphic regional(tw/cn/jp)')
        for name, row in {'DISK': report['disk_summary'], 'DECLARED': report['summary'], **report['plugins']}.items():
            print(name, '{total} {graphic} ({graphic_pct}%) {regional} ({regional_pct}%)'.format(**row))
    return int(bool(report['invalid'] or (report['missing'] and not args.allow_missing)))


if __name__ == '__main__':
    raise SystemExit(main())
