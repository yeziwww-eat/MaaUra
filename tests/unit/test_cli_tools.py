"""合成截图隔离 CLI 的命中、否决、缺图及坏图路径。"""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from maaura.cli import check_assets, replay
from maaura.core import paths
from maaura.tasks._base import ScreenAnchor, ScreenSpec


class CliToolsTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.enterContext(patch.object(paths, 'PROJECT_ROOT', root))
        self.assets = paths.templates_dir()
        self.assets.mkdir(parents=True)
        self.dump = root / 'dump'
        self.dump.mkdir()
        self.png = self.dump / '002.png'
        self.tile = np.random.default_rng(23).integers(40, 170, (8, 8, 3), dtype=np.uint8)
        Image.fromarray(self.tile).save(self.assets / 'icon_test.png')
        self.frame = np.full((1280, 720, 3), 90, dtype=np.uint8)
        self.frame[20:28, 10:18] = self.tile
        Image.fromarray(self.frame).save(self.png)
        self.anchor = ScreenAnchor('icon_test.png', (10, 20, 8, 8), color_tolerance=5)
        self.spec = ScreenSpec('foo.tile', (self.anchor,))
        self.plugins = [SimpleNamespace(id='foo', screens=lambda: (self.spec,))]
        self.enterContext(patch.object(check_assets, 'list_plugins', return_value=self.plugins))

    def run_json(self, main, args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(args), code)
        return json.loads(out.getvalue())

    def test_replay_single(self):
        report = self.run_json(replay.main, [str(self.png), '--no-ocr', '--json'])['frames'][0]
        self.assertEqual((report['width'], report['height']), (720, 1280))
        self.assertFalse(report['is_black_frame'])
        self.assertTrue(report['fallback']['ocr_skipped'])
        hit = report['top'][0]
        self.assertEqual(hit['screen_id'], 'foo.tile')
        self.assertTrue(hit['passed'])
        self.assertAlmostEqual(hit['score'], 1.)
        self.assertEqual(hit['max_rgb_distance'], 0.)
        self.assertGreaterEqual(report['total_ms'], report['template_ms'])

    def test_directory_order_and_color_veto_without_model(self):
        self.frame[20:28, 10:18] += 45
        Image.fromarray(self.frame).save(self.dump / '001.PNG')
        Image.new('RGB', (1280, 720)).save(self.dump / '003.png')
        (self.dump / 'metadata.txt').touch()
        frames = self.run_json(replay.main, [str(self.dump), '--task', 'foo', '--json'])['frames']
        self.assertEqual([Path(r['path']).name for r in frames], ['001.PNG', '002.png', '003.png'])
        row = next(r for r in frames[0]['top'] if r['screen_id'] == 'foo.tile')
        self.assertFalse(row['passed'])
        self.assertAlmostEqual(row['score'], 1.)
        self.assertFalse(row['anchors'][0]['color_ok'])
        self.assertAlmostEqual(row['max_rgb_distance'], 45*3**.5)
        self.assertTrue(frames[1]['fallback']['ocr_skipped'])
        self.assertTrue(frames[2]['is_black_frame'])
        self.assertEqual(frames[2]['orientation'], 'landscape')
        self.assertEqual(frames[2]['fallback']['category'], 'loading_or_transition')

    def test_redline_outside_task(self):
        red = ScreenSpec('bar.block', (self.anchor,), is_redline=True)
        self.plugins.append(SimpleNamespace(id='bar', screens=lambda: (red,)))
        args = [str(self.png), '--no-ocr', '--task', 'foo', '--json']
        report = self.run_json(replay.main, args)['frames'][0]
        self.assertEqual(report['redlines'][0]['screen_id'], 'bar.block')
        self.assertEqual(report['fallback']['category'], 'redline_spend')
        self.assertNotIn('bar.block', [r['screen_id'] for r in report['top']])

    def test_missing_orphan_and_manifest(self):
        alt = ScreenAnchor('title.png', (0, 0, 8, 8), alternates=('item_badge.png',))
        self.spec = ScreenSpec('foo.tile', (self.anchor,), alternatives=(alt,))
        Image.fromarray(self.tile).save(self.assets / 'unused.png')
        args = ['--templates-dir', str(self.assets), '--json']
        report = self.run_json(check_assets.main, args, 1)
        self.assertIn('item_badge.png', report['missing'])
        self.assertIn('title.png', report['missing'])
        self.assertEqual(report['orphan'], ['unused.png'])
        self.assertEqual(report['plugins']['foo'], dict(total=3, graphic=2, regional=1,
                                                        graphic_pct=66.67, regional_pct=33.33))
        self.assertEqual(self.run_json(check_assets.main, args+['--allow-missing']), report)

    def test_bad_assets_not_waived(self):
        (self.assets / 'broken.png').write_bytes(b'not png')
        Image.new('RGB', (9, 8)).save(self.assets / 'icon_test.png')
        report = self.run_json(check_assets.main, ['--allow-missing', '--json'], 1)
        self.assertEqual(set(report['invalid']), {'broken.png', 'icon_test.png'})
        self.assertIn('ROI', report['invalid']['icon_test.png'])
