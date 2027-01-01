import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from maaura.cli import audit_templates as cli
from maaura.tasks._base import ScreenAnchor, ScreenSpec


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.shots = self.root / 'frames'
        self.shots.mkdir()
        tile = np.random.default_rng(0).integers(70, 255, (20, 20, 3), dtype=np.uint8)
        Image.fromarray(tile).save(self.root / 'icon.png')
        frame = np.zeros((1280, 720, 3), dtype=np.uint8)
        frame[5:25, 10:30] = tile
        Image.fromarray(frame).save(self.shots / 'positive.png')
        Image.fromarray((frame * .63).astype(np.uint8)).save(self.shots / 'dim.png')
        self.specs = tuple(ScreenSpec(name, (ScreenAnchor('icon.png', (10, 5, 20, 20),
                                                         color_tolerance=tol),), is_redline=tol is not None)
                           for name, tol in [('a.free', None), ('b.guard', 25)])

    def test_collision_and_gray_guard(self):
        report = cli.audit(self.shots, self.specs, self.root)
        pair, = report['collisions']
        self.assertEqual((pair['kind'], pair['count'], pair['screens']), ('REDLINE', 1, ('a.free', 'b.guard')))
        leak, = report['gray_leaks']
        self.assertEqual((leak['screen'], leak['count']), ('a.free', 2))
        self.assertGreater(leak['rgb_distance'], 25)
        self.assertEqual([s['rate'] for s in report['screens']], [1, .5])

    def test_recursive_dedup_size_and_limit(self):
        nested = self.shots / 'nested'
        nested.mkdir()
        (nested / 'copy.png').write_bytes((self.shots / 'positive.png').read_bytes())
        Image.new('RGB', (1280, 720)).save(self.shots / 'landscape.png')
        self.assertEqual(cli.audit(self.shots, self.specs, self.root)['frames'], 2)
        self.assertEqual(cli.audit(self.shots, self.specs, self.root, 1)['frames'], 1)

    def test_main(self):
        out = io.StringIO()
        dest = self.root / 'report.json'
        with patch.object(cli, 'registered_screens', return_value=self.specs), \
                patch.object(cli, 'templates_dir', return_value=self.root), redirect_stdout(out):
            self.assertEqual(cli.main(['--shots-dir', str(self.shots)]), 0)
            self.assertEqual(cli.main(['--shots-dir', str(self.shots), '--json', str(dest)]), 0)
        for section in ('COLLISION', 'GRAY_LEAK', 'HIGH_RATE', 'LOW_MARGIN'):
            self.assertIn(f'[{section}]', out.getvalue())
        self.assertEqual(json.loads(dest.read_text(encoding='utf-8'))['frames'], 2)
