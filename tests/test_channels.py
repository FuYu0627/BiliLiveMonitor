import ctypes as c
from ctypes import wintypes as w
from itertools import product
import json
from pathlib import Path
import os
import sys
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import app,core,qmsg,win_tray
QQ_KEY = 'DEMO_qq_key_for_local_tests'
WX_KEY = 'SCT123456789FakeTestOnly12345'


class Profile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.settings = core.Settings(self.home)
        self.cfg = dict(self.settings.load(),enabled=True,rooms=[{'id':'10001','name':'示例主播'}],wechat_notify=True,qq_notify=True)
        self.settings.save(self.cfg)
        self.store = core.Store(self.home)
        self.now = time.time()

    def event(self,cfg=None,stamp=1):
        cfg = cfg or self.cfg
        snap = dict(room_id='10001',uid=1,live=1,live_start=stamp,observed_at=self.now,latency_ms=1)
        return self.store.ingest(cfg['rooms'][0],snap,dict(cfg,notify_existing=True),self.now)


class QueueTests(Profile):
    def test_all_eight_combinations_no_replay(self):
        for i,(qq,wx,pc) in enumerate(product((False,True),repeat=3)):
            with self.subTest(qq=qq,wx=wx,pc=pc):
                self.now+=70
                cfg = dict(self.cfg,qq_notify=qq,wechat_notify=wx,desktop_notify=pc)
                key=self.event(cfg,i+1)
                self.assertTrue(key)
                self.assertIsNone(self.event(cfg,i+1))
                self.assertEqual(self.store.claim_desktop(cfg,self.now),[key] if pc else [])
                self.assertEqual(bool(self.store.claim_qq(cfg,self.now)),qq)
                self.assertEqual(bool(self.store.claim(cfg,self.now)),wx)
                self.assertIsNone(self.store.claim_qq(self.cfg,self.now+6))
                self.assertIsNone(self.store.claim(self.cfg,self.now+6))
                self.assertEqual(self.store.claim_desktop(self.cfg,self.now+6),[])

    def test_old_config_and_database_not_resent(self):
        cfg=self.settings.load()
        del cfg['qq_notify'],cfg['wechat_notify']
        self.assertTrue(core.validate_config(cfg)['wechat_notify'])
        self.assertFalse(core.validate_config(cfg)['qq_notify'])
        key=self.event(cfg)
        with self.store.db() as db:
            db.execute("UPDATE events SET status='submitted',desktop_alerted=1")
            for col in ('qq_status','qq_error','qq_receipt','desktop_result'):
                db.execute('ALTER TABLE events DROP COLUMN '+col)
        upgraded=core.Store(self.home)
        self.assertEqual(upgraded.events()[0]['id'],key)
        self.assertEqual(upgraded.events()[0]['status'],'submitted')
        self.assertIsNone(upgraded.claim_qq(self.cfg))
        self.assertIsNone(upgraded.claim(self.cfg))
        self.assertFalse(upgraded.claim_desktop(self.cfg))

    def test_qq_disabled_does_not_backfill(self):
        self.event()
        self.store.cancel_channel('qq')
        self.assertIsNone(self.store.claim_qq(self.cfg))
        self.assertTrue(self.store.claim(self.cfg))
        self.assertTrue(self.store.claim_desktop(self.cfg))

    def test_qq_queue_time_and_removal(self):
        self.event()
        self.assertIsNone(self.store.claim_qq(dict(self.cfg,rooms=[])))
        self.assertEqual(self.store.events()[0]['qq_status'],'cancelled')
        self.now+=1
        self.event(stamp=2)
        self.assertIsNone(self.store.claim_qq(self.cfg,self.now+601))
        self.assertEqual(self.store.events()[0]['qq_status'],'expired')

    def test_qq_rate_persists_and_does_not_charge_wechat(self):
        self.event()
        self.event(stamp=2)
        self.assertTrue(self.store.claim_qq(self.cfg,self.now))
        self.assertIsNone(core.Store(self.home).claim_qq(self.cfg,self.now+3))
        self.assertTrue(self.store.claim_qq(self.cfg,self.now+3.3))
        self.assertEqual(self.store.daily_used(),0)
        self.assertEqual(self.store.daily_used(provider='qmsg'),2)

    def test_qq_500_and_wechat_5_independent(self):
        with self.store.db() as db:
            db.executemany("INSERT INTO attempts(ts,provider) VALUES (?,'qmsg')",[(self.now,)]*500)
        self.event()
        self.assertIsNone(self.store.claim_qq(self.cfg,self.now+8))
        self.assertTrue(self.store.claim(self.cfg))
        with self.assertRaises(ValueError):
            self.store.reserve_test('qq',self.cfg,self.now+8)
        self.assertTrue(self.store.claim_desktop(self.cfg))

    def test_wechat_exhausted_desktop_and_qq_still_work(self):
        with self.store.db() as db:
            db.executemany("INSERT INTO attempts(ts,provider) VALUES (?,'serverchan_turbo')",[(self.now,)]*5)
        self.event()
        self.assertIsNone(self.store.claim(self.cfg))
        self.store.meta('push_paused','pause')
        self.assertTrue(self.store.claim_qq(self.cfg))
        self.assertTrue(self.store.claim_desktop(self.cfg))
        self.store.recover()
        self.assertEqual(self.store.events()[0]['qq_status'],'unknown')
        self.assertIsNone(self.store.claim_qq(self.cfg,self.now+4))

    def test_worker_channel_isolation_failure(self):
        core.Vault(self.home).set(WX_KEY)
        qmsg.QmsgVault(self.home).set(QQ_KEY)
        self.event()
        with patch('app.BiliClient'),patch('app.launch_desktop') as pc,patch('app.send_push',return_value={'status':'submitted'}) as wx,patch('app.send_qq',side_effect=RuntimeError(QQ_KEY)) as qq:
            app.run_worker(self.home,max_seconds=.8)
        for f in (pc,wx,qq):
            f.assert_called_once()
        record=self.store.events()[0]
        self.assertEqual((record['status'],record['qq_status'],record['desktop_result']),('submitted','unknown','launched'))
        self.assertNotIn(QQ_KEY,(self.home/'monitor.log').read_text(encoding='utf8'))
        self.assertNotIn(QQ_KEY,json.dumps(record))

    def test_test_reservation_is_not_a_live_event(self):
        cfg=dict(self.cfg,enabled=False,qq_notify=False,wechat_notify=False)
        for ch in ('qq','wechat'):
            self.store.reserve_test(ch,cfg)
        self.assertFalse(self.store.claim_desktop(self.cfg))
        self.assertFalse(self.store.claim(self.cfg))
        self.assertFalse(self.store.claim_qq(self.cfg,self.now+10))
        self.assertFalse(list(self.store.pending_open(dict(self.cfg,auto_open=True))))
        self.store.recover()
        self.assertIn('testing',[r['status'] for r in self.store.events()])
        self.store.recover_tests()
        self.assertNotIn('testing',str(self.store.events()))

    def test_encrypted_credentials_are_separate(self):
        wx=core.Vault(self.home)
        qq=qmsg.QmsgVault(self.home)
        wx.set(WX_KEY)
        qq.set(QQ_KEY)
        self.assertNotEqual(wx.path,qq.path)
        self.assertEqual(wx.get(),WX_KEY)
        self.assertEqual(qq.get(),QQ_KEY)
        self.assertNotIn(QQ_KEY.encode(),qq.path.read_bytes())
        self.assertNotIn(QQ_KEY,self.settings.path.read_text(encoding='utf8'))
        for bad in (WX_KEY,'https://example.test/api','wrong path','123456789123',''):
            with self.assertRaises(ValueError):
                qq.set(bad)
        self.assertEqual(qq.get(),QQ_KEY)


class QmsgTests(unittest.TestCase):
    event = {'payload':json.dumps({'name':'示例主播','room_id':'10001'})}
    def test_content_constraints(self):
        self.assertIn('示例主播',qmsg.message_for(self.event))
        for name in ('123456','https://x.example','10.0.0.1','标题\n恶意',''):
            data = {'payload':json.dumps({'name':name})}
            self.assertEqual(qmsg.message_for(data),'B站开播提醒\n你关注的主播 开播了！')

    @patch('qmsg.time.sleep')
    def test_submission_and_receipt(self,sleep):
        for state,expected in ((1,'sent'),(2,'failed'),(-1,'failed'),(0,'submitted')):
            queue = [{'success':True,'data':41}]+[{'success':True,'data':state}]*3
            with patch('qmsg.request_json',side_effect=queue) as req:
                result = qmsg.send_qq(QQ_KEY,self.event)
            self.assertEqual(result['status'],expected)
            self.assertEqual(result['receipt'],'41')
            self.assertEqual(req.call_args_list[0].args[0],'https://qmsg.zendee.cn/v3/jsend/'+QQ_KEY)
            self.assertEqual(req.call_args_list[0].kwargs['body'],{'msg':'B站开播提醒\n示例主播 开播了！'})
            self.assertEqual(req.call_args_list[1].args[0],'https://qmsg.zendee.cn/v3/msg/status/'+QQ_KEY+'?msgId=41')
            self.assertEqual(sum('body' in call.kwargs for call in req.call_args_list),1)

    @patch('qmsg.time.sleep')
    def test_uncertain_or_failed_never_resubmit_or_leak(self,sleep):
        for queue,status in [([{'success':False,'message':QQ_KEY}],'failed'),
                             ([core.ApiError(QQ_KEY)],'unknown'),
                             ([{'success':True,'data':QQ_KEY}],'unknown'),
                             ([{'success':True,'data':77},core.ApiError(QQ_KEY)],'submitted')]:
            with patch('qmsg.request_json',side_effect=queue) as req:
                result=qmsg.send_qq(QQ_KEY,self.event)
            self.assertEqual(result['status'],status)
            self.assertNotIn(QQ_KEY,str(result))
            self.assertEqual(sum('body' in call.kwargs for call in req.call_args_list),1)


class PanelTests(Profile):
    def setUp(self):
        super().setUp()
        self.settings.save(dict(self.cfg,enabled=False,qq_notify=False,wechat_notify=False,desktop_notify=False))
        self.root=tk.Tk()
        self.root.withdraw()
        self.panel=app.App(self.root,self.home,smoke=True)
        self.addCleanup(self.panel.destroy)

    def test_independent_immediate_switches(self):
        p=self.panel
        p.qq_notify.set(True)
        p.change_channel('qq')
        self.assertFalse(p.qq_notify.get())
        p.qq_token.set(QQ_KEY)
        p.token.set(WX_KEY)
        for ch in ('qq','wechat','desktop'):
            getattr(p,ch+'_notify').set(True)
            p.change_channel(ch)
            self.assertTrue(self.settings.load()[ch+'_notify'])
        p.change_channel('desktop')
        p.wechat_notify.set(False)
        p.change_channel('wechat')
        cfg=self.settings.load()
        self.assertTrue(cfg['desktop_notify'] and cfg['qq_notify'] and not cfg['wechat_notify'])
        self.assertFalse(cfg['enabled'])
        self.assertEqual(p.token.get()+p.qq_token.get(),'')

    def test_manual_tests_are_isolated_even_paused(self):
        p=self.panel
        p.smoke=False
        p.qq_token.set(QQ_KEY)
        p.token.set(WX_KEY)
        with patch('app.send_qq',return_value={'status':'sent','receipt':'11'}) as qq,patch('app.send_push',return_value={'status':'submitted'}) as wx,patch('app.launch_desktop') as pc,patch('app.start_worker') as start:
            for channel in ['qq','wechat']:
                p.test_channel(channel)
                p.test_channel(channel)
                end=time.time()+3
                while (p.test_event or p.qq_test_event) and time.time()<end:
                    time.sleep(.04)
                    p.refresh()
                self.assertIsNone(p.test_event or p.qq_test_event)
                if channel=='qq':
                    self.assertEqual(p.token.get(),WX_KEY)
                    wx.assert_not_called()
                    pc.assert_not_called()
            p.test_desktop()
            for f in (wx,qq,pc):
                f.assert_called_once()
            start.assert_not_called()
        self.assertEqual(len(self.store.events()),2)
        self.assertEqual(self.store.daily_used(),1)
        self.assertEqual(self.store.daily_used(provider='qmsg'),1)
        for key in ['enabled','wechat_notify','qq_notify','desktop_notify']:
            self.assertFalse(self.settings.load()[key])

    def test_layout_and_real_taskbar_icon_handles(self):
        p=self.panel
        self.root.deiconify()
        self.root.update()
        self.assertTrue(p.room_tree.winfo_viewable())
        self.assertFalse(p.token_input.winfo_viewable() or p.qq_input.winfo_viewable())
        p.tabs.select(2)
        self.root.update()
        self.assertTrue(p.token_input.winfo_viewable() and p.qq_input.winfo_viewable())
        self.assertFalse(p.room_tree.winfo_viewable())
        geticon=win_tray.api(win_tray.user,'SendMessageW',w.LPARAM,w.HWND,w.UINT,w.WPARAM,w.LPARAM)
        def icons(active):
            win_tray.set_window_icon(self.root,active)
            self.root.update()
            return tuple(geticon(int(self.root.frame(),16),0x7f,size,0) for size in (0,1))
        before,after=icons(False),icons(True)
        self.assertTrue(all(before+after),(before,after))
        self.assertNotEqual(before,after)
