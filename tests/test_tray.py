import ctypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]/'src'
sys.path.insert(0,str(ROOT))
import app
import core
import watchdog
import win_tray as tray


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


class ShellTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.home = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.settings = core.Settings(self.home)
        self.settings.save(dict(self.settings.load(),rooms=[{'id':'10001','name':'示例主播'}],enabled=False))
        for name in ('start_worker','start_watchdog','startup_value','set_startup'):
            p = patch.object(app,name)
            setattr(self,name,p.start())
            self.addCleanup(p.stop)
        self.startup_value.return_value = ''
        self.failures = []
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.report_callback_exception = lambda *args: self.failures.append(args[1])
        self.panel = app.App(self.root,self.home,hidden=True)
        self.addCleanup(self.cleanup)
        self.root.update()

    def cleanup(self):
        if not self.panel.closing:
            self.panel.destroy()
        self.assertFalse(self.failures,self.failures)

    def pump(self, seconds=.2):
        deadline = time.monotonic()+seconds
        while not self.panel.closing and time.monotonic()<deadline:
            self.root.update()
            time.sleep(.01)
        self.assertFalse(self.failures,self.failures)

    def show(self):
        self.panel.show_panel()
        self.root.geometry('940x640+40+40')
        self.root.update()

    def wheel(self, widget, delta=-120):
        widget.event_generate('<MouseWheel>',delta=delta,x=10,y=10)
        self.root.update()

    def test_hidden_launch_and_left_click(self):
        self.assertEqual(self.root.state(),'withdrawn')
        self.assertTrue(self.panel.tray.visible)
        self.assertIn('已暂停',self.panel.tray.data.tip)
        self.start_worker.assert_not_called()
        tray.post(self.panel.tray.hwnd,tray.WM_ICON,1,tray.WM_LBUTTONUP)
        self.pump()
        self.assertEqual(self.root.state(),'normal')
        self.root.tk.call(self.root.protocol('WM_DELETE_WINDOW'))
        self.assertEqual(self.root.state(),'withdrawn')
        self.assertFalse(self.settings.load()['enabled'])

    def test_second_launch_signals_existing_panel(self):
        self.assertTrue(tray.request_panel(self.home))
        self.pump()
        self.assertEqual(self.root.state(),'normal')
        self.assertTrue(self.panel.tray.visible)
        self.start_worker.assert_not_called()

    def test_restart_explorer_restores_icon(self):
        self.assertTrue(self.panel.tray.visible)
        tray.notify(tray.NIM_DELETE,ctypes.byref(self.panel.tray.data))
        tray.post(self.panel.tray.hwnd,tray.taskbar_created,0,0)
        self.pump(.06)
        self.assertFalse(self.panel.tray.visible)
        self.panel.update_health()
        self.assertTrue(self.panel.tray.visible)

    def test_right_click_pause_resume_exit(self):
        # Supply the menu result without clicking outside this test window.
        menu = self.panel.tray
        self.assertIn(('toggle','恢复监测'),menu.items)
        for action in ('toggle','toggle','toggle','exit'):
            index = next(i for i,it in enumerate(menu.items,1) if it[0]==action)
            enabled = self.settings.load()['enabled']
            with patch.object(tray,'track_menu',return_value=index) as track:
                tray.post(menu.hwnd,tray.WM_ICON,1,tray.WM_RBUTTONUP)
                self.pump()
                track.assert_called_once()
            if action == 'toggle':
                self.assertEqual(self.settings.load()['enabled'],not enabled)
                self.assertEqual(self.root.state(),'withdrawn')
        self.assertTrue(self.settings.load()['enabled'])
        self.assertFalse(core.monitoring_enabled(self.home,self.settings.load()))
        self.assertTrue(self.panel.closing)
        self.assertFalse(menu.visible)
        self.assertFalse(tray.find_window(tray.class_name(self.home),None))
        self.assertEqual(self.start_worker.call_count,2)

    def test_worker_and_guard_obey_exit(self):
        self.settings.save(dict(self.settings.load(),enabled=True))
        self.panel.exit_program()
        with patch('app.BiliClient') as api:
            app.run_worker(self.home,max_seconds=.5)
            api.return_value.poll.assert_not_called()
        watchdog.run_watchdog(self.home,self.fail,max_seconds=.5)
        for name in ['status','watchdog-status']:
            self.assertFalse(core.load_json(self.home/(name+'.json'))['running'])
        again=tk.Tk()
        again.withdraw()
        new=app.App(again,self.home,hidden=True)
        try:
            self.assertFalse((self.home/'exit.request').exists())
            self.start_worker.assert_called_once()
        finally:
            new.destroy()

    def test_save_while_paused_and_instant_startup_setting(self):
        self.panel.interval.set('19')
        self.panel.save_settings()
        self.panel.test_push()
        self.assertEqual(self.settings.load()['interval'],19)
        self.assertFalse(self.settings.load()['enabled'])
        self.start_worker.assert_not_called()
        self.assertFalse(self.panel.store.events())
        self.set_startup.assert_not_called()
        self.panel.startup.set(True)
        self.panel.change_startup()
        self.set_startup.assert_called_once_with(True)
        self.assertIn('--tray',app.startup_command())
        self.assertNotIn('--worker',app.startup_command())
        self.panel.save_settings()
        self.set_startup.assert_called_once()

    def test_quick_pause_resume_rechecks_worker(self):
        self.panel.toggle()
        self.assertTrue(self.settings.load()['enabled'])
        self.panel.toggle()
        self.assertFalse(self.settings.load()['enabled'])
        self.panel.toggle()
        self.assertEqual(self.start_worker.call_count,2)
        self.root.after_cancel(self.panel.worker_timer)
        self.panel.ensure_worker()
        self.assertEqual(self.start_worker.call_count,3)
        for file in ['status.json','watchdog-status.json']:
            core.atomic_json(self.home/file,dict(running=True,heartbeat=time.time()+.01,pid=os.getpid()))
        self.root.after_cancel(self.panel.worker_timer)
        self.panel.ensure_worker()
        self.assertIsNone(self.panel.worker_timer)
        self.panel.update_health()
        self.assertIn('监测中',self.panel.tray.data.tip)
        self.assertEqual(self.panel.tray.data.icon,self.panel.tray.icons['monitor'])

    def test_wheel_over_controls_and_fine_deltas(self):
        self.show()
        panel = self.panel
        self.root.geometry('800x520')
        self.root.update()
        self.assertLess(panel.canvas.yview()[1],1)
        self.wheel(panel.room_tree,-60)
        self.assertEqual(panel.canvas.yview()[0],0)
        self.wheel(panel.room_tree,-60)
        first = panel.canvas.yview()[0]
        self.assertGreater(first,0)
        self.wheel(panel.interval_input)
        self.assertGreater(panel.canvas.yview()[0],first)
        previous = panel.canvas.yview()[0]
        self.assertEqual(panel.interval.get(),'10')
        self.wheel(panel.canvas,120)
        self.assertLess(panel.canvas.yview()[0],previous)
        panel.tabs.select(2)
        self.root.update()
        self.wheel(panel.qq_input)
        self.assertGreater(panel.alert_canvas.yview()[0],0)
        self.wheel(panel.alert_canvas)
        position=panel.alert_canvas.yview()[0]
        self.wheel(panel.token_input)
        self.assertGreater(panel.alert_canvas.yview()[0],position)

    def test_room_overflow_scroll_and_handoff(self):
        self.show()
        self.root.geometry('800x520')
        self.root.update()
        p = self.panel
        for i in range(20):
            p.room_tree.insert('','end',values=(str(i),)*4)
        self.root.update()
        self.wheel(p.room_tree)
        self.assertGreater(p.room_tree.yview()[0],0)
        self.assertEqual(p.canvas.yview()[0],0)
        p.room_tree.yview_moveto(1)
        self.wheel(p.room_tree)
        self.assertGreater(p.canvas.yview()[0],0)

    def test_history_scroll_isolated(self):
        self.show()
        p=self.panel
        p.tabs.select(1)
        for i in range(40):
            p.history_tree.insert('','end',values=(str(i),)*3)
        self.root.update()
        self.wheel(p.history_tree)
        self.assertGreater(p.history_tree.yview()[0],0)
        self.assertEqual(p.canvas.yview()[0],0)
        self.wheel(p.history_tree,120)
        self.assertEqual(p.history_tree.yview()[0],0)


if __name__ == '__main__':
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
    unittest.main(verbosity=2)
