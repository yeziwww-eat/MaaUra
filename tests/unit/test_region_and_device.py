import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from maaura.core import (
    clock,
    get_region,
    list_regions,
    paths,
    resolve_ocr_model_dir,
    resolve_template_path,
)
from maaura.core.device_config import load_device_config, parse_device_config, resolve_adb_address
from maaura.vision.matcher import TemplateMatcher


class RegionContract(unittest.TestCase):
    def test_profiles(self):
        self.assertEqual(get_region('tw').official_apk_hosts, ('pkg-uma.komoejoy.com',))
        for region in ('cn', 'jp'):
            self.assertEqual(get_region(region).official_apk_hosts, ())
        self.assertEqual(get_region().id, 'tw')
        self.assertEqual(tuple(p.id for p in list_regions()), ('tw', 'cn', 'jp'))
        for key, package, hours in [('tw', 'com.komoe.umamusumeofficial', 8),
                                    ('cn', 'com.bilibili.umamusu', 8), ('jp', 'jp.co.cygames.umamusume', 9)]:
            profile = get_region(key.upper())
            self.assertEqual((profile.id, profile.package_name, profile.reset_hour), (key, package, 5))
            self.assertEqual(profile.timezone.utcoffset(None), timedelta(hours=hours))
            self.assertEqual(clock.now_for_region(profile).tzinfo, profile.timezone)
            self.assertEqual(profile.locale_file, f'locales/{key}.json')
        for bad in ('', 'kr', '../tw', False):
            self.assertRaisesRegex(ValueError, 'region', get_region, bad)

    def test_calendar(self):
        dt = datetime.fromisoformat('2026-12-27T04:30:00+08:00')
        tw, jp = get_region().timezone, get_region('jp').timezone
        self.assertEqual(clock.game_day_key(dt, tz=tw), '2026-12-26')
        self.assertEqual(clock.game_day_key(dt, tz=jp), '2026-12-27')
        self.assertEqual(clock.next_game_day_reset(dt, tz=jp).isoformat(), '2026-12-28T05:00:00+09:00')
        self.assertEqual(clock.next_game_month_reset(dt, tz=jp).isoformat(), '2027-01-01T05:00:00+09:00')
        monday = dt.replace(day=28)
        self.assertNotEqual(clock.game_week_key(monday, tz=tw), clock.game_week_key(monday, tz=jp))
        self.assertEqual(clock.game_month_key(dt.replace(day=1), tz=jp, reset_hour=6), '2026-11')
        for fn in (clock.game_day_of, clock.game_day_key, clock.game_week_key, clock.game_month_key,
                   clock.next_game_day_reset, clock.next_game_month_reset):
            self.assertRaisesRegex(ValueError, 'dt', fn, dt.replace(tzinfo=None), tz=tw)
            for bad in (True, -1, 24, 5.0):
                self.assertRaisesRegex(ValueError, 'reset_hour', fn, dt, reset_hour=bad)

    def test_templates(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        for layer, width in [('', 2), ('shared', 3), ('jp', 4)]:
            path = root / layer / 'icon.png'
            path.parent.mkdir(exist_ok=True)
            image = Image.new('L', (width, 2))
            image.putpixel((0, 0), 255)
            image.save(path)
            self.assertEqual(resolve_template_path(root, 'icon.png', region='jp'), path)
            self.assertEqual(TemplateMatcher(root, region='JP').load_template('icon.png')[2], (width, 2))
        self.assertEqual(TemplateMatcher(root).load_template('icon.png')[2], (3, 2))
        self.assertEqual(resolve_template_path(root, 'missing.png'), root / 'missing.png')
        for bad in ('../secret.png', r'..\secret.png', str(root / 'icon.png'), '  '):
            self.assertRaisesRegex(ValueError, 'rel_path', TemplateMatcher(root).load_template, bad)

    def test_models(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        base = paths.ocr_model_dir(root)
        self.assertEqual(resolve_ocr_model_dir('jp', root=root), base)
        (base / 'jp').mkdir(parents=True)
        self.assertEqual(resolve_ocr_model_dir('jp', root=root), base / 'jp')
        self.assertEqual(resolve_ocr_model_dir(root=root), base)


class DirectDeviceContract(unittest.TestCase):
    direct = dict(adb_executable='adb.exe', adb_address='localhost:5555')

    @patch('subprocess.run')
    def test_direct(self, run):
        for extra in ({}, dict(mumu_manager_executable=None, instance_index=None),
                      dict(mumu_manager_executable='  '), dict(mumu_manager_executable='missing.exe')):
            config = parse_device_config(self.direct | extra)
            self.assertTrue(config.is_direct_adb)
            self.assertEqual((config.region, config.instance_index), ('tw', 0))
            self.assertEqual(resolve_adb_address(config), self.direct['adb_address'])
        self.assertEqual(parse_device_config(self.direct | {'region': 'JP'}).region, 'jp')
        example = Path(__file__).resolve().parents[2] / 'assets/examples/device.direct_adb.example.json'
        self.assertTrue(resolve_adb_address(load_device_config(example)).endswith(':5555'))
        run.assert_not_called()

    def test_invalid_config(self):
        for field, values in [('region', ('xx', None, 1)), ('instance_index', (-1, '0', True)),
                              ('adb_address', ('bad', 'host:0', 'host:65536', ':5555'))]:
            for bad in values:
                self.assertRaisesRegex(ValueError, field, parse_device_config, self.direct | {field: bad})
        auto = dict(schema_version=1, adb_executable='adb.exe', mumu_manager_executable='manager.exe')
        self.assertRaisesRegex(ValueError, 'instance_index', parse_device_config, auto)
        self.assertRaisesRegex(ValueError, 'mumu_manager_executable', parse_device_config,
                               dict(auto, instance_index=0, mumu_manager_executable=' '))
