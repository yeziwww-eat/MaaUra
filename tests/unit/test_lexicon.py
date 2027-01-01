import unittest
from dataclasses import FrozenInstanceError, astuple

from maaura.core.lexicon import detect_region_hint, get_lexicon, supported_regions
from maaura.vision import maintenance, redline


class LexiconTests(unittest.TestCase):
    def test_regions_and_schema(self):
        self.assertEqual(supported_regions(), ('tw', 'cn', 'jp'))
        for region in supported_regions():
            lex = get_lexicon(region)
            self.assertEqual(lex.region, region)
            self.assertIs(lex, get_lexicon(region.upper()))
            self.assertEqual(tuple(map(len, astuple(lex)[1:])), (9, 5, 6, 4))
            for group in astuple(lex)[1:]:
                for words in group:
                    self.assertIsInstance(words, tuple)
                    self.assertTrue(words and all(isinstance(w, str) and w.strip() == w != '' for w in words))
                    self.assertEqual(len(words), len(set(words)))
            self.assertTrue(set(lex.redline.gacha_labels).isdisjoint(lex.redline.gem_strong_words))
        with self.assertRaises(FrozenInstanceError):
            get_lexicon().race.stats = ()
        for invalid in ('invalid', '', None, '../tw'):
            with self.assertRaises(ValueError):
                get_lexicon(invalid)

    def test_tw_zero_drift(self):
        tw = get_lexicon()
        self.assertEqual(tw.region, 'tw')
        self.assertEqual(tw.redline.gem_currency, redline.FORBID_CURRENCY_WORDS)
        self.assertEqual(tw.redline.gem_spend_verbs, redline.GEM_SPEND_VERBS)
        self.assertEqual(tw.redline.gem_strong_words, redline.GEM_STRONG_WORDS)
        self.assertEqual(tw.redline.ask_refill_words, redline.ASK_REFILL_WORDS)
        self.assertEqual(tw.redline.reward_verbs, redline.REWARD_MARKERS)
        self.assertEqual(tw.redline.crystal_words, redline.CRYSTAL_WORDS)
        self.assertEqual(tw.redline.crystal_consume_verbs, redline.CRYSTAL_CONSUME_VERBS)
        self.assertEqual(tw.service_notice.maintenance, maintenance._MAINT)
        self.assertEqual(tw.service_notice.app_update, maintenance._UPDATE)
        self.assertEqual(tw.service_notice.date_changed, maintenance._DATE)

    def test_cn_jp_terms(self):
        cn, jp = get_lexicon('cn'), get_lexicon('jp')
        for lex, gem, label, draw, refill, notice in (
                (cn, '宝石', '转蛋', '确认转蛋', '恢复药', '维护'),
                (jp, 'ジュエル', 'ガチャ', '10回引く', '回復', 'メンテナンス')):
            self.assertIn(gem, lex.redline.gem_currency)
            self.assertIn(label, lex.redline.gacha_labels)
            self.assertIn(draw, lex.redline.gem_strong_words)
            self.assertIn(refill, lex.redline.ask_refill_words)
            self.assertIn(notice, lex.service_notice.maintenance)
        self.assertIn('有償ジュエル', jp.redline.gem_currency)
        self.assertEqual(jp.redline.refill_item_words, ('タフネス30', 'にんじんゼリー'))
        self.assertEqual(cn.race.surfaces, ('草地', '泥地'))
        self.assertEqual(jp.race.surfaces, ('芝', 'ダート'))
        self.assertEqual(jp.race.distances, ('短距離', 'マイル', '中距離', '長距離'))
        self.assertEqual(jp.race.styles, ('逃げ', '先行', '差し', '追込'))
        self.assertEqual(jp.race.stats, ('スピード', 'スタミナ', 'パワー', '根性', '賢さ'))

    def test_region_hints(self):
        for expected, samples in [('jp', ['ジュエル購入確認', '日付が変わりました', '追込', 'ｶﾞﾁｬ']),
                                  ('tw', ['獲得 寶石×50', ['維護中', '轉蛋'], '領頭']),
                                  ('cn', ['服务器维护', ['转蛋', '宝石'], '短距离']),
                                  (None, ['', [], '123', 'TP 30/100', '取消', '短距離 先行',
                                          ['寶石', '宝石'], 'ガチャ轉蛋', ['维护', '通信エラー']])]:
            for sample in samples:
                self.assertEqual(detect_region_hint(sample), expected, sample)
