"""整模块单点变异；基线、导入与非断言异常均不得计作杀死。"""
import ast
import importlib.util
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import numpy as np

from maaura.runtime import ledger
from maaura.scheduler import policy
from maaura.scheduler.models import SchedulerConfig, TaskRuntimeState
from maaura.tasks._base import RecoveryMode, RiskLevel, ScheduleDecision, TaskResult, TaskStatus
from maaura.vision import fallback, redline
from maaura.vision.ocr import OcrItem


NOW = datetime(2026, 6, 1, 5)
FLIP = {ast.Eq: ast.NotEq, ast.GtE: ast.Gt, ast.LtE: ast.Lt, ast.And: ast.Or,
        ast.In: ast.NotIn, ast.Is: ast.IsNot, ast.Sub: ast.Add}
FLIP.update({v: k for k, v in FLIP.items()})

# 按表达式而非行号选点；链式比较的每个边界独立变异。
SITES = {
    redline: ("screen_id ==", 'screen_id in ', 'word in text', '0 <= value',
              'DANGER_Y_MIN <=', 'not screen or', 'allow_danger_band is not'),
    fallback: ('cy <', 'cy >=', '12 <= h', '24 <= w', '(0.85 if target', 'len(hits) ==',
               'len(hits) !=', 's == label', 'label not in', 'hit.is_redline or',
               "s == '转蛋' and", 'i.box[1] +', "'取消' in labels and", 'word in text',
               'not text or', 'target or cy', 's in expected'),
    policy: ('plugin.risk_level ==', 'plugin.verified is not', 'allow_unverified is not',
             'not config.enabled or', 'state.last_status in', 'wake <=', 'failures >=',
             'result.status in RETRYABLE', 'result.status ==', 'result.status in PAUSED',
             'config.last_daily_restart_day !=', 'config.enabled and'),
    ledger: ('estimate[0] <', "key == 'tp'", 'value - spent', 'snapshot.exp_total +',
             'gold is None', 'gems is None', 'type(value) is not int or'),
}
NUMBERS = {redline: (1090, 1265), policy: (300, 1800, 120, 5, 3)}


class Mutator(ast.NodeTransformer):
    def __init__(self, module, target=None):
        self.module, self.target, self.sites = module, target, []

    def select(self, node, change):
        self.sites.append(f'{node.lineno}:{node.col_offset} {change}')
        return self.target == len(self.sites)

    def generic_visit(self, node):
        if isinstance(node, (ast.Compare, ast.BoolOp, ast.BinOp)):
            text = ast.unparse(node)
            if text.startswith(SITES[self.module]):
                ops = node.ops if isinstance(node, ast.Compare) else [node.op]
                for i, op in enumerate(ops):
                    if type(op) in FLIP and self.select(node, f'{text} [{i}]'):
                        ops[i] = FLIP[type(op)]()
                        if not isinstance(node, ast.Compare):
                            node.op = ops[i]
        return super().generic_visit(node)

    def visit_Constant(self, node):
        if type(node.value) is bool and self.module in (redline, policy, ledger):
            if self.select(node, f'not {node.value}'):
                node.value = not node.value
        elif node.value in NUMBERS.get(self.module, ()) and self.select(node, f'{node.value}+1'):
            node.value += 1
        return node

    def visit_keyword(self, node):
        if node.arg in ('frozen', 'slots', 'exc_info'):
            return node
        return self.generic_visit(node)

    def visit_Return(self, node):
        # 缺文件时返回空快照，清空其余额仍是空快照，故排除等价标记翻转。
        if self.module is ledger and isinstance(node.value, ast.Tuple):
            return node
        if self.module is redline and isinstance(node.value, ast.Constant) and node.value.value is None:
            if self.select(node, '异常误报命中'):
                node.value = ast.Constant(True)
                return node
        return self.generic_visit(node)

    def visit_If(self, node):
        if self.module is ledger and ast.unparse(node.test) == 'from_backup':
            if self.select(node, '备份保留旧余额'):
                node.test = ast.Constant(False)
                return node
        return self.generic_visit(node)


class MutationArmor(unittest.TestCase):
    def _run(self, module, check):
        source = Path(module.__file__).read_text(encoding='utf-8')
        scan = Mutator(module)
        scan.visit(ast.parse(source))
        name = module.__name__.split('.')[-1]
        survivors = []
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            check(module, root / 'original.json')
            for index, site in enumerate(['baseline', *scan.sites]):
                tree = Mutator(module, index).visit(ast.parse(source))
                # 独立文件名避免相同秒内等长源码复用旧字节码。
                path = root / f'armor_{name}_{index}.py'
                path.write_text(ast.unparse(tree), encoding='utf-8')
                spec = importlib.util.spec_from_file_location(path.stem, path)
                mutant = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = mutant
                try:
                    spec.loader.exec_module(mutant)
                    try:
                        check(mutant, path.with_suffix('.json'))
                    except self.failureException:
                        if not index:
                            raise
                    else:
                        if index:
                            survivors.append(site)
                finally:
                    del sys.modules[spec.name]
        total = len(scan.sites)
        self.assertGreaterEqual(total, 10)
        killed = total - len(survivors)
        print(f'{name}: {killed}/{total} ({killed/total:.1%}) survivors={survivors}', flush=True)
        self.assertGreaterEqual(killed / total, .9, survivors)

    def test_redline(self):
        self._run(redline, self._redline)

    def _redline(self, m, path):
        k = m.RedlineKind
        for screen, kind in [('home', k.NONE), ('common.gacha', k.GACHA_FORBIDDEN),
                             ('common.refill_confirm', k.REFILL_ASK_USER)]:
            verdict = m.check_redline_screen(screen)
            self.assertEqual((verdict.blocked, verdict.kind), (kind != k.NONE, kind))
        for text, kind in [('轉蛋', k.NONE), ('獲得 寶石×50', k.NONE), ('抽卡', k.GACHA_FORBIDDEN),
                           ('使用彩虹结晶', k.GEM_SPEND_FORBIDDEN), ('消耗寶石', k.GEM_SPEND_FORBIDDEN),
                           ('宝石', k.GEM_SPEND_FORBIDDEN), ('TP药水', k.REFILL_ASK_USER),
                           ('恢复20RP', k.REFILL_ASK_USER)]:
            v = m.check_spend_guard(text)
            self.assertEqual((v.blocked, v.kind), (kind != k.NONE, kind))
        self.assertTrue(m.verdict_for_fallback('custom').blocked)
        for y in (1090, 1265):
            with self.assertRaises(m.DangerZoneClickError):
                m.assert_safe_click(1, y, asserted_screen='home')
            with self.assertRaises(m.DangerZoneClickError):
                m.assert_safe_click(1, y, asserted_screen='unknown', allow_danger_band=True)
        for x, y in ((720, 1), (1, 1280)):
            with self.assertRaises(ValueError):
                m.assert_safe_click(x, y, asserted_screen=None)
        for y in (0, 1089, 1266):
            try:
                self.assertIsNone(m.assert_safe_click(0, y, asserted_screen=None))
            except (ValueError, m.DangerZoneClickError) as exc:
                self.fail(f'合法坐标被拒绝：{exc}')
        with self.assertLogs(m.__name__):
            self.assertIsNone(m.fail_closed_analyze(int)('bad'))
        self.assertEqual(m.fail_closed_analyze(int)('7'), 7)

    def test_fallback(self):
        self._run(fallback, self._fallback)

    def _fallback(self, m, path):
        frame = np.full((1280, 720, 3), 180, np.uint8)
        def item(text, cy=400, score=.88, w=24, h=12):
            return OcrItem(text, score, (20, cy-h//2, w, h))

        def expect(category, action, *items, target=(), hit=None):
            engine = SimpleNamespace(match=lambda *a, **kw: hit)
            d = m.classify_unknown_screen(frame, engine=engine, items=items, save_sample=False,
                                          expected_semantics=target, redline_specs=())
            self.assertEqual((d.category.value, d.action), (category, action))
            self.assertFalse(d.allow_danger_band)
            self.assertEqual(d.target_pos is not None, action.startswith('tap_'))

        ok, cancel = item('OK'), item('取消')
        unknown = ('unknown_unsafe', 'unknown_stop')
        popup = ('safe_popup', 'tap_dismiss')
        abort = ('redline_spend', 'abort_redline')
        expect(*popup, ok)
        expect(*popup, item('关闭', 1089, 1, 560, 120))
        expect(*popup, item('轉蛋', 1225), ok)
        expect(*unknown, item('轉蛋', 1224), ok)
        expect(*abort, item('宝石'), cancel, ok)
        expect(*unknown, item('宝石'), ok)
        expect(*abort, item('消耗宝石'), item('通信错误'), ok)
        expect(*abort, ok, hit=SimpleNamespace(screen_id='custom', is_redline=True))
        expect('service_notice', 'service_notice', item('通信错误'), ok)
        expect('loading_or_transition', 'wait', item('loading'))
        for text in ('购买', '删除', '转籍', '放弃', '使用票', '再次参赛'):
            expect(*unknown, item(text), ok)
        for y in (399, 1090, 1265):
            expect(*unknown, item('OK', y))
        expect(*unknown, ok, ok)
        expect(*unknown, item('取消', score=.87), ok)
        expect(*unknown, ok, target=('删除',))
        goal = item('活动', 300, .85)
        expect('reskinned_target', 'tap_target', goal, target=('活动',))
        expect(*unknown, goal, goal, target=('活动',))

    def test_policy(self):
        self._run(policy, self._policy)

    def _policy(self, m, path):
        cfg = SchedulerConfig(enabled=True, last_daily_restart_day='2026-05-31')
        self.assertTrue(m.needs_daily_reset_restart(cfg, NOW))
        self.assertFalse(m.needs_daily_reset_restart(cfg, NOW-timedelta(seconds=1)))
        for sec in (121, 120, 1, 0):
            self.assertEqual(m.pre_reset_quiet_until(NOW-timedelta(seconds=sec)),
                             NOW+timedelta(seconds=5) if 0 < sec <= 120 else None)
        for delay in (300, 600, 1200, 1800):
            self.assertEqual(m.enter_or_advance_maintenance(cfg, NOW, '维护'), delay)
            self.assertTrue(cfg.maintenance_mode)
            self.assertEqual(m.pick_next_due_task([], cfg, NOW).wake_at, NOW+timedelta(seconds=delay))
        m.clear_maintenance(cfg)
        self.assertFalse(cfg.maintenance_mode)
        plugins = [SimpleNamespace(id=i, verified=True, risk_level=RiskLevel.READ_ONLY,
                                   can_schedule=lambda *a: ScheduleDecision(True)) for i in ('a', 'b')]
        a, b = plugins
        cfg.tasks = {p.id: {'enabled': True} for p in plugins}
        cfg.task_states = {p.id: TaskRuntimeState(next_run=NOW) for p in plugins}
        def pick():
            return m.pick_next_due_task(plugins, cfg, NOW).plugin_id
        self.assertEqual(pick(), 'a')
        a.verified = False
        self.assertEqual(pick(), 'b')
        self.assertFalse(m.refusal(a, True))
        a.risk_level = RiskLevel.FORBIDDEN
        self.assertTrue(m.refusal(a, True))
        a.risk_level, a.verified = RiskLevel.READ_ONLY, True
        state = cfg.task_states['a']
        stop = m.compute_next_state(state, TaskResult(TaskStatus.FAILED), NOW,
                                    recovery_mode=RecoveryMode.NO_RETRY)
        self.assertEqual(stop.last_status, TaskStatus.NEEDS_REVIEW)
        for n in range(1, 4):
            state = m.compute_next_state(state, TaskResult(TaskStatus.FAILED), NOW-timedelta(seconds=300))
            cfg.task_states['a'] = state
            self.assertEqual(state.consecutive_failures, n)
            self.assertEqual(state.next_run, NOW if n < 3 else None)
            self.assertEqual(state.last_status, TaskStatus.FAILED if n < 3 else TaskStatus.NEEDS_REVIEW)
            self.assertEqual(pick(), 'b')
            cfg.tasks['b']['enabled'] = False
            self.assertEqual(pick(), 'a' if n < 3 else None)
            cfg.tasks['b']['enabled'] = True

    def test_ledger(self):
        self._run(ledger, self._ledger)

    def _ledger(self, m, path):
        book = m.ResourceLedger(path)
        self.assertFalse(book.has_enough_tp(1, now=NOW))
        self.assertFalse(book.has_enough_rp(1, now=NOW))
        with self.assertRaises(ValueError):
            book.observe_tp(-1, now=NOW)
        rp_at = NOW + timedelta(seconds=30)
        try:
            book.observe_tp(10, now=NOW)
        except ValueError as exc:
            self.fail(f'合法余额被拒绝：{exc}')
        book.observe_rp(2, now=rp_at)
        self.assertTrue(book.has_enough_tp(10, now=NOW))
        self.assertTrue(book.has_enough_rp(2, now=NOW))
        self.assertFalse(book.has_enough_rp(3, now=NOW))
        self.assertFalse(book.has_enough_tp(11, now=NOW-timedelta(days=1)))
        self.assertEqual(book.estimate_rp(NOW), (2, rp_at))
        later = NOW + timedelta(seconds=7231)
        s = book.record_spend(now=later, spent_tp=3, spent_rp=1)
        self.assertEqual((s.tp, s.rp, s.tp_at, s.rp_at),
                         (19, 2, NOW+timedelta(hours=2), rp_at+timedelta(hours=2)))
        try:
            s = book.observe_assets(gold=50, gems=2, exp_gain=3)
        except ValueError as exc:
            self.fail(f'合法资产增量被拒绝：{exc}')
        self.assertEqual((s.gold, s.gems, s.exp_total), (50, 2, 3))
        book.observe_assets(gold=1)
        path.write_text('{', encoding='utf-8')
        self.assertFalse(book.has_enough_tp(1, now=later))
        self.assertFalse(book.has_enough_rp(1, now=later))
        try:
            self.assertEqual(book.load().gold, 50)
            book.observe_tp(4, now=later)
        except ValueError as exc:
            self.fail(f'有效备份未能恢复：{exc}')
        s = book.load()
        self.assertEqual((s.tp, s.rp, s.rp_at, s.gold, s.gems), (4, None, None, None, None))
