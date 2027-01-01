import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import numpy as np

from maaura.tasks._base import ScreenSpec
from maaura.vision import MatchResult, Navigator, OcrItem
from maaura.vision.common_screens import COMMON_REDLINE_SPECS
from maaura.vision.diagnose import PopupDiagnoser


DONE = ScreenSpec('test.done', ())
POP = ScreenSpec('test.popup', ())


def hit(sid):
    return MatchResult(sid, .98, (300, 1100, 120, 40), 1.)


class DiagnoseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.frame = np.full((1280, 720, 3), 160, dtype=np.uint8)
        self.frame[1100:1140, 300:420] = (20, 180, 40)
        self.rows = [OcrItem('活動報酬', .95, (250, 200, 220, 40)), OcrItem('繼續', .9, (300, 1100, 120, 40))]
        self.engine = Mock()
        self.engine.capture.return_value = self.frame.copy()
        self.engine.match.return_value = None
        self.engine.dump_failure_frames.return_value = ()
        self.engine.fullscreen_ocr_fallback.return_value = self.rows
        self.delays = []
        self.diag = PopupDiagnoser([], sleep_fn=self.delays.append)
        self.nav = Navigator(self.engine, sleep_fn=self.delays.append, monotonic_fn=lambda: sum(self.delays))

    def test_move_to_front(self):
        for sid in '1234':
            self.diag.register_popup(ScreenSpec(sid, ()))
        for sid, before, after in [('4', '1234', '4123'), ('3', '4123', '3412')]:
            self.engine.match.return_value = hit(sid)
            result = self.diag.match_lru(self.frame, engine=self.engine)
            self.assertEqual(result.screen_id, sid)
            self.assertEqual(tuple(s.screen_id for s in self.engine.match.call_args.args[1]), tuple(before))
            self.assertEqual(self.diag.order(), tuple(after))

    def test_second_round_template_or_redline(self):
        self.diag.register_popup(POP, (360, 1182))
        for spec, action in [(POP, 'tap_dismiss'), (COMMON_REDLINE_SPECS[1], 'abort_redline')]:
            self.engine.match.side_effect = [None, hit(spec.screen_id)]
            result = self.diag.diagnose_unknown(self.frame, engine=self.engine)
            self.assertEqual((result.source, result.action, result.rounds_scanned), ('popup_lru', action, 2))
            self.assertEqual(result.allow_danger_band, spec == POP)
            self.assertIs(self.engine.match.call_args.args[0], self.engine.capture.return_value)
        self.assertEqual(self.delays, [.2, .2])
        for call in self.engine.match.call_args_list:
            self.assertEqual(call.kwargs['redline_specs'], COMMON_REDLINE_SPECS)
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    def test_two_misses_sample_and_forbidden_box(self):
        result = self.diag.diagnose_unknown(self.frame, engine=self.engine, runtime_root=self.root)
        self.assertEqual((result.source, result.rounds_scanned), ('ocr_fallback', 2))
        self.assertTrue(result.sample_path.is_file())
        self.assertEqual(result.sample_path.parent, self.root / 'tmp' / 'fallback_hits')
        self.engine.fullscreen_ocr_fallback.assert_called_once_with(self.engine.capture.return_value,
                                                                  reason='fallback_classify')
        opts = dict(asserted_prefix='test', items=self.rows, save_sample=False)
        blocked = self.nav.probe_unknown(self.frame, forbid_boxes=[(360, 1120, 1, 1)], **opts)
        self.assertEqual(blocked.action, 'unknown')
        self.engine.tap.assert_not_called()
        self.assertEqual(self.nav.probe_unknown(self.frame, **opts).action, 'dismissed')
        self.engine.tap.assert_called_once_with(360, 1120, asserted_screen='test.fallback', allow_danger_band=True)

    def test_template_chain_hard_deadline(self):
        self.engine.match.return_value = hit(POP.screen_id)
        result = self.nav.ui_loop([DONE], safe_popups=[(POP, None)], stuck_timeout_s=2,
                                  click_interval_s=.5, poll_ms=500, runtime_root=self.root)
        self.assertEqual((result.status, result.elapsed_s, result.steps), ('timeout', 22, 44))
        self.engine.fullscreen_ocr_fallback.assert_not_called()

    def test_probe_scrubs_injected_trace_and_ocr(self):
        secret = 'https://example.invalid/hook/private token=private ' + chr(88) + ':/Users/private/home'
        self.nav.trace_task_id = 'demo'
        self.nav.trace_logger = Mock()
        self.nav.trace_logger.recent_lines.side_effect = lambda limit: [f'{n} {secret}' for n in range(30)][-limit:]
        result = self.nav.probe_unknown(self.frame, asserted_prefix='alias', runtime_root=self.root,
                                        items=[*self.rows, OcrItem(secret, .95, (5, 10, 200, 40))])
        self.assertEqual(result.action, 'dismissed')
        self.assertTrue(result.sample_path.is_file())
        raw = result.sample_path.with_suffix('.json').read_text(encoding='utf-8')
        self.assertNotRegex(raw, r'private|example\.invalid|[A-Za-z]:[/\\]')
        data = json.loads(raw)
        self.assertEqual((data['task_id'], data['trigger_reason']), ('demo', 'probe_unknown'))
        self.assertEqual(data['decision']['action'], 'tap_dismiss')
        self.assertEqual([int(line.split()[0]) for line in data['recent_trace']], list(range(10, 30)))
        self.nav.trace_logger.recent_lines.assert_called_once_with(limit=20)

    def test_ocr_chain_extends_to_success(self):
        self.engine.match.side_effect = lambda f, specs, **kw: (
            hit(DONE.screen_id) if DONE in specs and self.engine.tap.call_count == 3 else None)
        result = self.nav.ui_loop([DONE], stuck_timeout_s=2, poll_ms=500, click_interval_s=.5,
                                  fallback_after_frames=1, fallback_after_s=0, runtime_root=self.root)
        self.assertEqual((result.status, result.elapsed_s, result.fallback_hits), ('matched', 3, 3))
        self.engine.tap.assert_called_with(360, 1120, asserted_screen='fallback.继续', allow_danger_band=True)

    def test_throttled_popup_does_not_renew(self):
        self.engine.match.return_value = hit(POP.screen_id)
        result = self.nav.ui_loop([DONE], safe_popups=[(POP, None)], stuck_timeout_s=2,
                                  click_interval_s=5, poll_ms=500, runtime_root=self.root)
        self.assertEqual((result.status, result.elapsed_s, result.steps), ('timeout', 2, 1))
