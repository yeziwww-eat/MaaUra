"""离线回放单张 PNG 或按文件名排序的转储目录，不连接设备、不执行点击。"""

import argparse
import json
from functools import lru_cache
from pathlib import Path
from time import perf_counter

import numpy as np
from PIL import Image

from maaura.cli.check_assets import screen_groups
from maaura.core import paths
from maaura.core.device import wait_job_bounded
from maaura.core.region import resolve_template_path
from maaura.vision.common_screens import COMMON_REDLINE_SPECS, COMMON_SAFE_POPUPS
from maaura.vision.fallback import classify_unknown_screen
from maaura.vision.matcher import (
    TemplateMatcher,
    is_black_frame,
    match_color_points,
    match_template_color,
    to_gray_f32,
)
from maaura.vision.ocr import OcrRunner


def _offline_ocr():
    from maa.controller import CustomController
    from maa.resource import Resource
    from maa.tasker import Tasker

    class OfflineController(CustomController):
        def request_uuid(self):
            return 'offline-replay'

    resource, controller, tasker = Resource(), OfflineController(), Tasker()
    wait_job_bounded(resource.post_bundle(paths.resource_dir()), timeout_s=15, label='bundle')
    if not tasker.bind(resource, controller):
        raise RuntimeError('离线 OCR 绑定失败')
    return OcrRunner(tasker), resource, controller


class Replay:
    def __init__(self, groups, task, no_ocr):
        self.red = {s.screen_id: s for s in COMMON_REDLINE_SPECS}
        self.red.update((s.screen_id, s) for specs in groups.values() for s in specs if s.is_redline)
        self.popups = {s.screen_id: point for s, point in COMMON_SAFE_POPUPS}
        self.candidates = {s.screen_id: s for name, specs in groups.items()
                           if task is None or name in ('common', task) for s in specs}
        self.matcher = TemplateMatcher(paths.templates_dir())
        self.load = lru_cache(maxsize=512)(self._load)
        self.ocr = None
        self.skip = '--no-ocr' if no_ocr else None
        if not no_ocr and not all((paths.ocr_model_dir()/f).is_file()
                                  for f in ('det.onnx', 'rec.onnx', 'keys.txt')):
            self.skip = 'missing OCR model'

    def _load(self, key):
        path = resolve_template_path(self.matcher.templates_root, key)
        with Image.open(path, formats=['PNG']) as image:
            rgb = np.asarray(image.convert('RGB'))
        self.matcher.register_template_array(key, rgb[:, :, ::-1])
        tpl, norm, _ = self.matcher.load_template(key)
        return tpl, norm, tuple(rgb.mean(axis=(0, 1)))

    def _probe(self, frame, gray, anchor, key):
        x, y, w, h = anchor.roi
        dx, dy = anchor.offset
        left, top = max(0, x-dx), max(0, y-dy)
        crop = np.s_[top:y+h+dy, left:x+w+dx]
        tol = anchor.color_tolerance
        row = dict(template=key, threshold=anchor.threshold, color_tolerance=tol,
                   passed=False, score=None, rgb_distance=None, error=None)
        try:
            tpl, norm, mean = self.load(key)
            # 生产匹配器会把色距否决压成零；底层双阈值匹配保留原始峰。
            score, u, v, distance = match_template_color(
                frame[crop], gray[crop], tpl, norm, mean,
                color_tolerance=tol if tol is not None else 255*3**.5, threshold=anchor.threshold)
        except (OSError, ValueError, SyntaxError) as exc:
            row['error'] = str(exc)
            return row
        color_ok = tol is None or distance <= tol
        row.update(score=score, rgb_distance=distance, color_ok=color_ok,
                   structure_ok=score >= anchor.threshold, passed=color_ok and score >= anchor.threshold,
                   roi=(left+u, top+v, tpl.shape[1], tpl.shape[0]))
        return row

    def _screen(self, frame, gray, spec):
        rows, primary, alternatives = [], [], []
        for anchors, group in ((spec.anchors, primary), (spec.alternatives, alternatives)):
            for anchor in anchors:
                skins = [self._probe(frame, gray, anchor, k) for k in (anchor.template, *anchor.alternates)]
                winner = next((r for r in skins if r['passed']), max(skins, key=_score))
                group.append(winner)
                for row in skins:
                    row.update(alternative=group is alternatives, selected=row is winner)
                rows.extend(skins)
        points = not spec.color_points or match_color_points(frame, spec.color_points)
        branches = ([primary] if primary else []) + [[r] for r in alternatives]
        if spec.color_points and not primary:
            branches = [[]]
        def weakest(branch):
            return min(map(_score, branch), default=1.)
        passing = [b for b in branches if all(r['passed'] for r in b)]
        chosen = passing[0] if passing else max(branches, key=weakest, default=[])
        score = weakest(chosen) if branches else -2
        distances = [r['rgb_distance'] for r in chosen if r['rgb_distance'] is not None]
        return dict(screen_id=spec.screen_id, passed=bool(points and passing), color_points_ok=points,
                    score=score if score >= -1 else None, max_rgb_distance=max(distances, default=None),
                    anchors=rows)

    def match(self, frame, candidates, *, redline_specs):
        # 复用本帧已过双阈值的红线结果，缺少私有模板时也能继续离线分类。
        return self.red_hit

    def fullscreen_ocr_fallback(self, frame, *, reason):
        if self.ocr is None:
            self.ocr = _offline_ocr()
        self.used_ocr = True
        return self.ocr[0].fullscreen_ocr_fallback(frame, reason=reason)

    def _fallback(self, frame, redlines):
        self.red_hit = None
        self.used_ocr = False
        if redlines:
            hit = redlines[0]
            self.red_hit = self.red[hit['screen_id']]
        decision = classify_unknown_screen(frame, engine=self, save_sample=False,
                                           redline_specs=tuple(self.red.values()), items=() if self.skip else None)
        if self.skip and not redlines and frame.shape[0] >= frame.shape[1] and not is_black_frame(frame):
            return dict(category=None, action=None, reason='ocr_skipped', ocr_skipped=True, skip=self.skip)
        return dict(category=decision.category, action=decision.action, reason=decision.reason,
                    target_pos=decision.target_pos, ocr_skipped=not self.used_ocr, skip=self.skip)

    def diagnose(self, path, top):
        start = perf_counter()
        with Image.open(path, formats=['PNG']) as image:
            w, h = image.size
            frame = np.ascontiguousarray(np.asarray(image.convert('RGB'))[:, :, ::-1])
        gray = to_gray_f32(frame)
        black = is_black_frame(gray)
        scan = perf_counter()
        rows = {}
        if (w, h) == (720, 1280):
            for sid, spec in (self.red | self.candidates).items():
                rows[sid] = self._screen(frame, gray, spec)
        scan_ms = (perf_counter()-scan)*1000
        red = [rows[k] for k in self.red if k in rows and rows[k]['passed']]
        safe = [dict(rows[k], planned_click=p) for k, p in self.popups.items() if k in rows and rows[k]['passed']]
        ranked = sorted((rows[k] for k in self.candidates if k in rows),
                        key=lambda r: (r['passed'], _score(r)), reverse=True)
        errors = {a['template']: a['error'] for r in rows.values() for a in r['anchors'] if a['error']}
        fallback = self._fallback(frame, red)
        return dict(path=str(path), width=w, height=h, is_black_frame=black,
                    orientation='landscape' if w > h else 'portrait' if h > w else 'square',
                    redlines=red, safe_popups=safe, top=ranked[:top], scanned=len(rows), errors=errors,
                    fallback=fallback, template_ms=round(scan_ms, 2), total_ms=round((perf_counter()-start)*1000, 2))


def _score(row):
    return row['score'] if row['score'] is not None else -2


def _fmt(value):
    return '-' if value is None else f'{value:.4f}'


def _print(report):
    print('{path} {width}x{height} {orientation} black={is_black_frame} scanned={scanned}'.format(**report))
    for key in ('redlines', 'safe_popups'):
        print(key, [(r['screen_id'], r['score'], r.get('planned_click')) for r in report[key]])
    for row in report['top']:
        print(row['screen_id'], 'PASS' if row['passed'] else 'MISS',
              'min='+_fmt(row['score']), 'maxRGB='+_fmt(row['max_rgb_distance']), 'points=', row['color_points_ok'])
        for a in row['anchors']:
            print(' ', a['template'], _fmt(a['score'])+'/'+_fmt(a['threshold']),
                  'RGB='+_fmt(a['rgb_distance'])+'/'+_fmt(a['color_tolerance']), 'PASS' if a['passed'] else 'MISS')
    if report['errors']:
        print('errors', report['errors'])
    print('fallback', json.dumps(report['fallback'], ensure_ascii=False))
    print('template_ms={template_ms} total_ms={total_ms}'.format(**report))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path)
    groups = screen_groups()
    parser.add_argument('--task', choices=tuple(groups))
    parser.add_argument('--top', type=int, default=10)
    parser.add_argument('--no-ocr', action='store_true')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if args.top <= 0:
        parser.error(f'--top={args.top}，期望正整数')
    paths_in = sorted(args.path.iterdir()) if args.path.is_dir() else [args.path]
    files = [p for p in paths_in if p.is_file() and p.suffix.lower() == '.png']
    if not files:
        parser.error(f'path={args.path}，期望 PNG 或含 PNG 的目录')
    engine = Replay(groups, args.task, args.no_ocr)
    reports = []
    for path in files:
        try:
            report = engine.diagnose(path, args.top)
        except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
            parser.error(f'path={path}，期望有效 PNG: {exc}')
        if args.json:
            reports.append(report)
        else:
            _print(report)
    if args.json:
        print(json.dumps(dict(frames=reports), ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
