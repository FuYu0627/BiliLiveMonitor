import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(ROOT))
import core
import app


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.home = Path(self.temp.name)

    def tearDown(self):
        assert self.home.parent == Path(__file__).resolve().parent
        self.temp.cleanup()

    def test_atomic_save_retries_transient_replace_denial(self):
        path = self.home / 'status.json'
        core.atomic_json(path, {'old': True})
        original_replace = os.replace
        calls = []
        def replace(source, destination):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError(13, 'transient lock')
            original_replace(source, destination)
        with patch('core.os.replace', side_effect=replace), patch('core.time.sleep'):
            core.atomic_json(path, {'new': True})
        self.assertEqual(core.load_json(path), {'new': True})
        self.assertEqual(len(calls), 3)
        self.assertEqual(list(self.home.glob('*.tmp')), [])

    def test_permanent_denial_is_bounded_and_preserves_previous_file(self):
        path = self.home / 'status.json'
        core.atomic_json(path, {'old': True})
        with patch('core.os.replace', side_effect=PermissionError(13, 'denied')) as replace, patch('core.time.sleep'):
            with self.assertRaises(PermissionError):
                core.atomic_json(path, {'new': True})
        self.assertEqual(replace.call_count, 6)
        self.assertEqual(core.load_json(path), {'old': True})
        self.assertEqual(list(self.home.glob('*.tmp')), [])

    def test_config_read_retries_without_replacing_settings_with_defaults(self):
        path = self.home / 'config.json'
        with patch.object(Path, 'read_text', side_effect=[PermissionError(13, 'locked'), '{"enabled":false}']), patch('core.time.sleep'):
            self.assertEqual(core.load_json(path), {'enabled': False})

    @unittest.skipUnless(os.name == 'nt', 'Windows file sharing semantics')
    def test_real_windows_lock_reproduces_old_failure_and_new_save_recovers(self):
        path = self.home / 'status.json'
        core.atomic_json(path, {'old': True})
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                      ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        # Read/write shared, delete/rename not shared: a real transient Windows lock.
        handle = kernel.CreateFileW(str(path), 0x80000000, 3, None, 3, 0, None)
        self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
        probe = self.home / 'old-save.tmp'
        probe.write_text('{}')
        timer = None
        try:
            with self.assertRaises(PermissionError):
                os.replace(probe, path)
            timer = threading.Timer(.12, lambda: kernel.CloseHandle(handle))
            timer.start()
            core.atomic_json(path, {'recovered': True})
        finally:
            if timer:
                timer.join()
            else:
                kernel.CloseHandle(handle)
        self.assertEqual(core.load_json(path), {'recovered': True})

    def test_status_failures_are_nonfatal_throttled_and_recover(self):
        log = Mock()
        writer = app.StatusWriter(self.home/'status.json', log)
        with patch('app.atomic_json', side_effect=PermissionError(13, 'private detail')):
            for _ in range(3):
                self.assertFalse(writer.write({'running': True}))
        log.warning.assert_called_once()
        self.assertTrue(writer.write({'running': True}))
        self.assertFalse(writer.failed)
        log.info.assert_called_once()

    def test_worker_still_detects_live_when_heartbeat_cannot_be_written(self):
        config = dict(core.DEFAULT_CONFIG,enabled=True,rooms=[{'id':'10001','name':'示例主播'}],wechat_notify=True)
        core.Settings(self.home).save(config)
        store = core.Store(self.home)
        snapshot = dict(room_id='10001', uid=1, live=0, live_start=0,
                        observed_at=time.time(), latency_ms=1)
        store.ingest(config['rooms'][0], snapshot, config)
        snapshot.update(live=1, live_start=100)
        with patch('app.BiliClient') as api, patch('app.launch_desktop') as desktop, patch('app.atomic_json', side_effect=PermissionError(13, 'heartbeat locked')):
            api.return_value.poll.return_value = snapshot
            app.run_worker(self.home, max_seconds=1.2)
        desktop.assert_called_once_with(self.home, '10001:100')
        self.assertEqual(len(store.events()), 1)
        self.assertEqual(store.daily_used(), 0)

    def test_session_error_restarts_automatically_and_singleton_stays_locked(self):
        calls = []
        def session(home, settings, log, status, remaining):
            contender = core.FileLock(self.home/'worker.lock')
            self.assertFalse(contender.acquire())
            contender.close()
            calls.append(1)
            if len(calls) == 1:
                raise PermissionError(13, 'private detail')
        with patch('app._run_worker_session', side_effect=session), patch('app.time.sleep') as sleep:
            app.run_worker(self.home)
        self.assertEqual(len(calls), 2)
        sleep.assert_called_once_with(5)
        contender = core.FileLock(self.home/'worker.lock')
        self.assertTrue(contender.acquire())
        contender.close()

    def test_user_stop_prevents_recovery_from_restarting_monitoring(self):
        settings = core.Settings(self.home)
        config = settings.load()
        calls = []
        def fail_and_stop(*args):
            calls.append(1)
            if len(calls) == 1:
                settings.save(dict(config, enabled=False))
                raise PermissionError(13, 'transient')
            return real_session(*args)
        real_session = app._run_worker_session
        with patch('app._run_worker_session', side_effect=fail_and_stop), patch('app.time.sleep'), patch('app.BiliClient') as api:
            app.run_worker(self.home)
        self.assertEqual(len(calls), 2)
        api.return_value.poll.assert_not_called()
        self.assertFalse(core.load_json(self.home/'status.json')['running'])

    def test_error_diagnostics_do_not_include_private_url_or_exception_text(self):
        try:
            raise PermissionError(13, 'https://sctapi.ftqq.com/SECRET.send')
        except PermissionError as exc:
            detail = app.safe_error_detail(exc)
        self.assertIn('PermissionError', detail)
        self.assertIn('test_monitor_recovery.py', detail)
        self.assertIn('errno=13', detail)
        self.assertNotIn('SECRET', detail)


if __name__ == '__main__':
    unittest.main(verbosity=2)
