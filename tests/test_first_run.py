"""Fresh downloads start with no subscriptions and no phone pushes."""
import gc
from pathlib import Path
import sys
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import app
import core
import desktop


class FreshInstall(unittest.TestCase):
    def setUp(self):
        gc.collect()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.settings = core.Settings(self.home)
        self.root = tk.Tk()
        self.root.withdraw()
        self.panel = app.App(self.root, self.home, smoke=True)
        self.addCleanup(self.panel.destroy)

    def test_empty_startup(self):
        cfg = self.settings.load()
        self.assertEqual(cfg['rooms'], [])
        self.assertFalse(cfg['enabled'] or cfg['wechat_notify'] or cfg['qq_notify'])
        self.assertTrue(cfg['desktop_notify'])
        self.assertFalse(list(self.home.glob('*.dpapi')))
        self.assertTrue(self.panel.sim_button.instate(['disabled']))
        self.panel.simulate_live()
        self.assertEqual(self.panel.store.events(), [])
        self.assertTrue(self.panel.save_settings())
        self.assertFalse(self.settings.load()['enabled'])

    def test_first_room_enables_monitor_and_preserves_later_pause(self):
        p = self.panel
        p.rooms.append({'id': '10001', 'name': '示例主播'})
        p.refresh_rooms()
        self.assertTrue(p.sim_button.instate(['!disabled']))
        self.assertTrue(p.save_settings())
        self.assertTrue(self.settings.load()['enabled'])
        p.toggle()
        self.assertTrue(p.save_settings())
        self.assertFalse(self.settings.load()['enabled'])

    def test_preview_needs_no_subscription(self):
        with patch('desktop.open_room') as visit, patch('desktop.play_sound') as play:
            desktop.show_alert(self.home, test=True, smoke=True)
            self.assertIsNone(core.load_json(self.home/'desktop-smoke.json')['room_id'])
            play.assert_not_called()
            visit.assert_not_called()

    def test_diagnosis_does_not_query_an_unconfigured_room(self):
        with patch.object(sys, 'argv', ['app.py', '--data-dir', str(self.home), '--diagnose']), \
                patch('core.BiliClient.poll') as poll, patch('builtins.print'):
            app.main()
            poll.assert_not_called()
            self.assertIsNone(core.load_json(self.home/'diagnosis.json')['room'])

