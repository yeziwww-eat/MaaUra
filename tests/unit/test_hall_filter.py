from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from maaura.core.clock import now_local
from maaura.runtime.context import TaskContext
from maaura.runtime.ledger import ResourceLedger
from maaura.tasks._base import TaskStatus as Status
from maaura.tasks.train import TrainPlugin
from maaura.vision.common_screens import COMMON_HOME
from maaura.vision.navigator import Navigator
from maaura.vision.ocr import OcrItem
from tests.unit.test_task_train import Replay, item


GROUPS = {
    'surface': ('場地資質', ['草地', '沙地']),
    'distance': ('距離資質', ['短距離', '一哩', '中距離', '長距離']),
    'style': ('腳質資質', ['領頭', '前列', '居中', '後追']),
    'basic_factors': ('基礎能力因子', ['速度', '持久力', '力量', '意志力', '智力']),
    'favorite': ('我的最愛', ['未設定']),
    'memo': ('備忘錄', ['設定中', '未設定']),
}
OPTIONS = dict(hall_limit_policy='filter', enabled=True, hall_retire_count=2, hall_filter_expected_count=4,
               hall_filter_surface=['草地'], hall_filter_distance=['一哩'], hall_filter_style=['居中'],
               hall_filter_basic_factors=['速度'], hall_filter_star='★★以上', hall_filter_favorite=['未設定'],
               hall_filter_memo=['未設定'])
CAP = [item('殿堂賽馬娘上限340/340', 250, 500), item('前往', 507, 808)]
TITLE = item('殿堂賽馬娘一覽', 84, 18)
TOP = [item('場地資質', 65, 190), item('草地', 102, 255), item('距離資質', 65, 337), item('哩', 352, 400),
       item('腳質資質', 65, 555), item('居中', 553, 620), item('基礎能力因子', 65, 780), item('速度', 103, 845)]
MID = [item('基礎能力因子篩選條件', 42, 335), item('不限制★', 104, 385), item('★★以上', 340, 385),
       item('僅★★★', 554, 385), item('Q我的最愛圖示', 32, 610), item('未設定', 103, 680),
       item('設定中', 325, 680), item('設定中的圖示', 40, 750)]
END = [item('Q備忘錄', 33, 920), item('備忘錄設定中', 103, 990), item('備忘錄未設定', 325, 990)]
PICKS = [(70, 265), (295, 410), (521, 630), (70, 855), (295, 395), (70, 690), (295, 1000)]
OK = (516, 1180)


def tight(text, roi):
    return OcrItem(text, .99, roi)


def dialog(lines=(), checked=(), *, tab=True):
    fields = [tight('顯示設定', (294, 47, 133, 38)), tight('篩選', (494, 123, 75, 33)),
              tight('OK', (477, 1160, 84, 42))]
    if tab:
        fields.append(tight('重置篩選項目', (461, 1057, 151, 32)))
    return fields + list(lines) + [item('绿勾', x, y) for x, y in checked]


def entry(n=340, on=False):
    return [TITLE, item('轉籍', 428, 1069), item('特殊轉籍', 610, 1069), item(f'登錄數{n}/340', 110, 978),
            tight('ON' if on else 'OFF', (322, 970, 54, 30)), item('主頁面', 350, 1238)]


def amount(k):
    return f'35,376,690 {35376690+520*k:,}(+{520*k:,})' if k else '35,376,690-'


def grid(k=0, *, total=4, on=True, n=340):
    fields = [TITLE, item('轉籍', 350, 1069), item(f'登錄數{n}/340', 110, 900),
              tight('ON' if on else 'OFF', (322, 892, 54, 30)), item('金幣', 110, 972),
              item(amount(k), 220, 972), item('編組中', 214, 115)]
    cells = [(x, y) for y in (256, 411, 569, 725, 882) for x in (90, 224, 357, 488, 620)]
    for j, (x, y) in enumerate(cells[:total]):
        fields.append(item(f'{33000+j:,}', x-10, y-10))
    if k:
        fields.extend([item('粉徽', 300, 122), item('亮绿')])
    if k == 2:
        fields.append(item('第二徽', 430, 122))
    return fields


def confirm(k):
    return [item('轉籍', 349, 55), item('金幣', 90, 1051), item(amount(k), 220, 1051),
            item('轉籍後的賽馬娘資料將遭到刪除', 130, 1105), item('取消', 191, 1170), item('OK', 506, 1170)]


def done(k):
    return [tight('轉籍完畢', (294, 396, 132, 36)), tight('已透過轉籍獲得以下金幣', (225, 581, 270, 31)),
            tight('金幣', (112, 665, 52, 30)), tight(amount(k).split()[1], (277, 663, 248, 33)),
            tight('關閉', (323, 815, 75, 38))]


def filtering():
    return [entry(), dialog(tab=False), dialog(), *(dialog(TOP, PICKS[:i]) for i in range(5)),
            *([dialog(MID)]*3), dialog(MID, PICKS[4:5]), dialog(MID, PICKS[4:6]), *([dialog(END)]*3), dialog(END, PICKS[6:]),
            entry(on=True), grid()]


def cleanup(n):
    return [entry(n, True), dialog(), dialog(), entry(n)]


class HallReplay(Replay):
    def capture(self, *, tag):
        frame = super().capture(tag=tag)
        if not isinstance(self.screen, list):
            return frame
        if self.screen and self.screen[0].text == '顯示設定':
            frame[168:1040] = 0
            for _, y, _, _ in (i.box for i in self.screen if 168 <= i.box[1] < 1020):
                frame[y:y+20, 100:400] = 255
        for i in self.screen:
            x, y, _, _ = i.box
            if i.text == '绿勾':
                frame[y-8:y+8, x-8:x+8] = (33, 208, 137)
            if i.text == 'ON':
                frame[y:y+34, 278:401] = (33, 208, 137)
            if i.text == '第二徽':
                frame[122:142, 430:450] = (120, 40, 245)
            if i.text == '關閉':
                frame[801:866, 223:497] = 250
        return frame

    def ocr_roi(self, frame, roi, *, only_rec):
        if only_rec and isinstance(self.screen, list):
            return tuple(i for i in self.screen if i.box == roi)
        return super().ocr_roi(frame, roi, only_rec=only_rec)


class HallTests(TestCase):
    def setUp(self):
        self.enterContext(patch('maaura.tasks.train.hall_retire.sleep'))
        self.enterContext(patch('maaura.tasks.train.runner.sleep'))

    def play(self, frames, **settings):
        root = Path(self.enterContext(TemporaryDirectory()))
        ledger = ResourceLedger(runtime_root=root)
        ledger.observe_tp(50, now=now_local())
        self.engine = HallReplay(frames)
        ctx = TaskContext('train', OPTIONS | settings, self.engine, Navigator(self.engine), ledger, root,
                          allow_unverified=True)
        return TrainPlugin().run(ctx)

    def test_schema_and_defaults(self):
        plugin = TrainPlugin()
        schema = {f['key']: f for f in plugin.settings_schema()}
        defaults = plugin.default_settings()
        legacy = {k: v for k, v in defaults.items() if not k.startswith(('hall_filter_', 'hall_retire_'))}
        self.assertEqual(plugin.validate_settings(legacy), defaults)
        for suffix, (label, options) in GROUPS.items():
            key = 'hall_filter_' + suffix
            field = schema[key]
            self.assertEqual((field['type'], field['label'], defaults[key]), ('multi_select', label, []))
            self.assertEqual([o['value'] for o in field['options']], options)
            for invalid in (options[0], [options[0]]*2, [1], [[]], ['非法']):
                with self.assertRaisesRegex(ValueError, key):
                    plugin.validate_settings({key: invalid})
        for key, field in schema.items():
            if key.startswith(('hall_filter_', 'hall_retire_')):
                modes = ['auto', 'filter'] if key == 'hall_retire_count' else ['filter']
                self.assertEqual(field['visible_when'], {'hall_limit_policy': modes})
                self.assertNotIn('advanced', field)
        star = schema['hall_filter_star']
        self.assertEqual(star['visible_nonempty'], 'hall_filter_basic_factors')
        self.assertEqual([o['value'] for o in star['options']], ['不限制★', '★★以上', '★★★'])
        self.assertEqual(defaults['hall_filter_star'], '不限制★')
        for key, lo, hi in [('hall_retire_count', 1, 20), ('hall_filter_expected_count', 0, 340)]:
            self.assertEqual((schema[key]['min'], schema[key]['max'], defaults[key]), (lo, hi, lo))
            for n in (lo, hi):
                self.assertEqual(plugin.validate_settings({key: n})[key], n)
            for n in (lo-1, hi+1, True, 1.0):
                with self.assertRaisesRegex(ValueError, key):
                    plugin.validate_settings({key: n})
        for raw in [dict(hall_filter_favorite=['設定中']), dict(hall_filter_star='★★★以上'),
                    dict(hall_limit_policy='filter')]:
            with self.assertRaises(ValueError):
                plugin.validate_settings(raw)

    def test_filter_batch(self):
        result = self.play(filtering()+[grid(1), grid(2), confirm(2), done(2), done(2), grid(n=338)]+cleanup(338))
        self.assertEqual(result.status, Status.SKIPPED)
        self.assertEqual(result.payload['hall_targets'], [(33002, 357, 256), (33003, 488, 256)])
        self.assertEqual((result.payload['hall_retired'], result.payload['hall_count_after']), (2, 338))
        self.assertEqual(self.engine.clicks, [(461, 987), (530, 139), (536, 1073), *PICKS, (518, 1181), (438, 1079),
                                             (357, 186), (488, 186), (360, 1078), OK, (360, 834), (78, 1079),
                                             (461, 987), (536, 1073), (518, 1181)])
        self.assertEqual(len(self.engine.swipes), 2)

    def test_dry_run_restores_off(self):
        result = self.play(filtering()+cleanup(340), dry_run=True)
        self.assertEqual((result.status, result.reason), (Status.SKIPPED, '只读演练选卡'))
        self.assertTrue(result.payload['hall_filter_applied'])
        self.assertEqual(result.payload['hall_target'], (33002, 357, 256))
        self.assertEqual(len(result.payload['hall_targets']), 2)
        self.assertEqual(self.engine.clicks[-4:], [(78, 1079), (461, 987), (536, 1073), (518, 1181)])
        self.assertTrue({(357, 186), (360, 1078), OK}.isdisjoint(self.engine.clicks))

    def test_filter_waits_for_scroll_inertia(self):
        frames = filtering()
        frames[8:8] = [dialog([item(i.text, i.box[0], i.box[1]+dy) for i in MID]) for dy in (129, 60)]
        result = self.play(frames+cleanup(340), dry_run=True)
        self.assertEqual(result.reason, '只读演练选卡')
        self.assertEqual(self.engine.clicks[3:10], PICKS)

    def test_favorite_waits_for_delayed_check_without_retapping(self):
        frames = filtering()
        frames.insert(frames.index(dialog(MID, PICKS[4:6])), dialog(MID, PICKS[4:5]))
        result = self.play(frames+cleanup(340), dry_run=True)
        self.assertEqual((result.status, result.reason), (Status.SKIPPED, '只读演练选卡'))
        self.assertEqual(self.engine.clicks.count((70, 690)), 1)
        self.assertEqual(self.engine.clicks[3:10], PICKS)
        self.assertEqual(len(result.payload['hall_targets']), 2)

    def test_unconfirmed_check(self):
        frames = filtering()[:4] + [dialog(TOP)]*10
        with patch('maaura.tasks.train.hall_retire.monotonic', side_effect=(n*.16 for n in range(50))):
            result = self.play(frames)
        self.assertEqual(self.engine.clicks.count(PICKS[0]), 1)
        self.assertEqual(result.status, Status.NEEDS_REVIEW)
        self.assertIn('未确认：草地', result.reason)
        self.assertNotIn((518, 1181), self.engine.clicks)

    def test_missing_favorite_never_clicks_right(self):
        wrong = [i for i in MID if i.text != '未設定'] + [item('未設定', 325, 680)]
        result = self.play(filtering()[:8]+[dialog(wrong)]*3+[dialog(wrong, PICKS[4:5])]+[dialog()]*9)
        self.assertEqual(result.status, Status.NEEDS_REVIEW)
        self.assertIn('未命中', result.reason)
        self.assertTrue({(295, 690), (518, 1181)}.isdisjoint(self.engine.clicks))

    def test_expected_count(self):
        for total, expected in [(4, 3), (25, 24), (25, 25), (25, 26)]:
            result = self.play(filtering()[:-1]+[grid(total=total)], hall_filter_expected_count=expected)
            self.assertEqual(result.status, Status.NEEDS_REVIEW)
            self.assertIn('预期', result.reason)
            self.assertEqual(self.engine.clicks[-1], (438, 1079))

    def test_gain_must_increase(self):
        second = grid(2)
        second[5] = item(amount(1), 220, 972)
        result = self.play(filtering()+[grid(1), second])
        self.assertEqual(result.status, Status.NEEDS_REVIEW)
        self.assertIn('未递增', result.reason)
        self.assertNotIn((360, 1078), self.engine.clicks)

    def test_home_retry_once(self):
        frames = [CAP, entry(), grid(total=25, on=False), grid(1, total=25, on=False), confirm(1), done(1),
                  entry(339), COMMON_HOME, COMMON_HOME, CAP]
        result = self.play(frames, hall_limit_policy='auto', hall_retire_count=1)
        self.assertEqual(result.status, Status.NEEDS_REVIEW)
        self.assertIn('防止死循环', result.reason)
        self.assertEqual(result.payload['hall_count_after'], 339)
        self.assertEqual(self.engine.clicks.count(OK), 1)
        self.assertEqual(self.engine.clicks.count((517, 818)), 1)
        self.assertEqual(self.engine.clicks[-2:], [(360, 1210), (360, 300)])
