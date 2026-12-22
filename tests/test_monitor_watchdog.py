import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT=Path(__file__).resolve().parents[1]/'src'
sys.path.insert(0,str(ROOT))
import core
import watchdog
import app
import desktop


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.home=Path(self.temp.name)
        settings = core.Settings(self.home)
        settings.save(dict(settings.load(),enabled=True,rooms=[{'id':'10001','name':'示例主播'}]))
    def tearDown(self):
        assert self.home.parent == Path(__file__).resolve().parent
        self.temp.cleanup()
    def status(self, **changes):
        return dict({'running':True,'pid':os.getpid(),'heartbeat':1000},**changes)
    def test_live_process_and_fresh_heartbeat_are_healthy(self):
        self.assertTrue(watchdog.process_alive(os.getpid()))
        self.assertEqual(watchdog.fault_kind(self.status(),1002),'')
    def test_dead_process_detected_even_with_fresh_heartbeat(self):
        self.assertEqual(watchdog.fault_kind(self.status(),1002,lambda pid:False),'stopped')
    def test_stale_heartbeat_is_uncertain_not_claimed_as_dead(self):
        self.assertEqual(watchdog.fault_kind(self.status(),1031,lambda pid:True),'stale')
    def test_process_access_denied_is_not_a_false_death(self):
        self.assertEqual(watchdog.fault_kind(self.status(),1002,lambda pid:None),'')
    def test_recovery_is_reported(self):
        status=self.status(running=False,recovering=True)
        self.assertEqual(watchdog.fault_kind(status,1002,lambda pid:True),'recovering')
    def test_bad_json_shape_and_clock_change_are_handled(self):
        self.assertEqual(watchdog.fault_kind([],1000),'unreadable')
        self.assertEqual(watchdog.fault_kind(self.status(heartbeat='bad'),1000),'unreadable')
        self.assertEqual(watchdog.fault_kind(self.status(heartbeat=1200),1000),'stale')
    def test_startup_grace_and_two_observations(self):
        gate=watchdog.FaultGate(0)
        self.assertFalse(gate.observe('stopped',3))
        self.assertFalse(gate.observe('stopped',15))
        self.assertTrue(gate.observe('stopped',18))
    def test_single_glitch_clears_without_alert(self):
        gate=watchdog.FaultGate(0)
        self.assertFalse(gate.observe('unreadable',20))
        self.assertFalse(gate.observe('',23))
        self.assertFalse(gate.observe('unreadable',26))
    def test_same_outage_deduplicated_until_stable_recovery(self):
        gate=watchdog.FaultGate(0)
        gate.observe('stopped',15)
        self.assertTrue(gate.observe('stopped',18));gate.alerted=True
        self.assertFalse(gate.observe('recovering',60))
        gate.observe('',63);gate.observe('',72)
        self.assertTrue(gate.alerted)
        gate.observe('',75)
        self.assertFalse(gate.alerted)
        gate.observe('stopped',78)
        self.assertTrue(gate.observe('stopped',81))
    def test_manual_stop_exits_without_launching_alert(self):
        settings=core.Settings(self.home)
        settings.save(dict(settings.load(),enabled=False))
        launch=Mock()
        watchdog.run_watchdog(self.home,launch,max_seconds=1)
        launch.assert_not_called()
        self.assertFalse(core.load_json(self.home/'watchdog-status.json')['running'])
    def test_runtime_launches_once_without_touching_secrets_or_database(self):
        clock=[0]
        def sleep(seconds):clock[0]+=seconds
        launch=Mock(return_value=Mock(poll=Mock(return_value=0)))
        with patch('watchdog.time.monotonic',side_effect=lambda:clock[0]), patch('watchdog.time.sleep',side_effect=sleep), patch('watchdog.fault_kind',return_value='stopped'):
            watchdog.run_watchdog(self.home,launch,max_seconds=45)
        launch.assert_called_once_with(self.home,'stopped')
        self.assertFalse((self.home/'state.sqlite3').exists())
        self.assertFalse((self.home/'serverchan.dpapi').exists())
    def test_guardian_singleton(self):
        lock=core.FileLock(self.home/'watchdog.lock')
        self.assertTrue(lock.acquire())
        launch=Mock()
        try:
            watchdog.run_watchdog(self.home,launch,max_seconds=1)
        finally:
            lock.close()
        launch.assert_not_called()
    def test_fault_popup_smoke_is_topmost_without_database_or_push(self):
        with patch('desktop.Store',side_effect=AssertionError('No DB access')), patch('desktop.play_sound') as sound:
            desktop.show_fault_alert(self.home,'stopped',Mock(),test=True,smoke=True)
        report=core.load_json(self.home/'fault-smoke.json')
        self.assertTrue(report['topmost'])
        self.assertGreaterEqual(report['size'][0],650)
        sound.assert_not_called()
        self.assertFalse((self.home/'state.sqlite3').exists())


if __name__=='__main__':unittest.main(verbosity=2)
