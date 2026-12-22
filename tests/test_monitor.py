import importlib.util
import json
from pathlib import Path
import sys
import ssl
import tempfile
import time
import urllib.error
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]/'src'
sys.path.insert(0,str(ROOT))
import core
TEST_KEY='SCT123456789TestKey123456789'

def snap(live,stamp=100,room='10001'):
    return dict(room_id=room,uid=101,live=int(live),live_start=stamp if live else 0,
                observed_at=time.time(),latency_ms=35)

class StateTests(unittest.TestCase):
    def test_first_live_is_baseline_and_repeated_live_is_silent(self):
        state,key=core.transition(None,snap(True),1000)
        self.assertIsNone(key)
        state,key=core.transition(state,snap(True),1010)
        self.assertIsNone(key)

    def test_new_live_detected_immediately_and_deduped(self):
        state,_=core.transition(None,snap(False),1000)
        state,key=core.transition(state,snap(True),1010)
        self.assertEqual(key,'10001:100')
        self.assertIsNone(core.transition(state,snap(True),1020)[1])

    def test_one_offline_response_does_not_create_duplicate(self):
        state,_=core.transition(None,snap(True),1000)
        state,_=core.transition(state,snap(False),1010)
        self.assertEqual(state['live'],1)
        state,key=core.transition(state,snap(True),1020)
        self.assertIsNone(key)

    def test_confirmed_offline_and_restart(self):
        state,_=core.transition(None,snap(True),1000)
        for now in (1010,1020):state,_=core.transition(state,snap(False),now)
        self.assertEqual(state['live'],0)
        state,key=core.transition(state,snap(True,200),1030)
        self.assertEqual(key,'10001:200')

    def test_restart_between_polls_detected_from_new_timestamp(self):
        state,_=core.transition(None,snap(True),1000)
        _,key=core.transition(state,snap(True,200),1010)
        self.assertEqual(key,'10001:200')

    def test_same_session_after_two_offline_samples_stays_silent(self):
        state,_=core.transition(None,snap(True),1000)
        for now in (1010,1020):state,_=core.transition(state,snap(False),now)
        self.assertIsNone(core.transition(state,snap(True),1030)[1])

    def test_initial_live_option(self):
        self.assertEqual(core.transition(None,snap(True),1000,True)[1],'10001:100')

    def test_no_start_timestamp_supported(self):
        state,_=core.transition(None,snap(False),1000)
        state,key=core.transition(state,snap(True,0),1010)
        self.assertEqual(key,'10001:g1')
        self.assertIsNone(core.transition(state,snap(True,0),1020)[1])

class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.store=core.Store(self.temp.name)
        self.config=dict(core.DEFAULT_CONFIG,enabled=True,rooms=[{'id':'10001','name':'示例主播'}],wechat_notify=True)
        self.room=self.config['rooms'][0]
        self.now=time.time()
    def tearDown(self):
        assert Path(self.temp.name).resolve().parent == Path(__file__).resolve().parent
        self.temp.cleanup()
    def test_restart_keeps_deduplication(self):
        self.store.ingest(self.room,snap(False),self.config)
        self.store.ingest(self.room,snap(True),self.config)
        restored=core.Store(self.temp.name)
        restored.ingest(self.room,snap(True),self.config)
        self.assertEqual(len(restored.events()),1)
    def test_network_failure_preserves_live_state(self):
        self.store.ingest(self.room,snap(True),self.config)
        self.store.error('10001','test outage')
        self.assertEqual(self.store.states()['10001']['live'],1)
    def test_empty_error_is_not_baseline(self):
        self.store.error('10001','test outage')
        self.assertIsNone(self.store.states()['10001']['live'])
        self.store.ingest(self.room,snap(True),self.config)
        self.assertEqual(self.store.events(),[])
    def test_crash_during_submission_is_unknown_not_retried(self):
        key=self.store.add_test()
        self.store.claim(self.config)
        self.store.recover()
        self.assertEqual(self.store.events()[0]['status'],'unknown')
        self.assertIsNone(self.store.claim(self.config))
    def test_expire_before_sending(self):
        self.store.add_test(self.now-601)
        self.assertIsNone(self.store.claim(self.config,self.now))
        self.assertEqual(self.store.events()[0]['status'],'expired')
    def test_four_request_per_minute_guard_includes_tests(self):
        for _ in range(5):self.store.add_test(self.now)
        for _ in range(4):self.assertIsNotNone(self.store.claim(self.config,self.now))
        self.assertIsNone(self.store.claim(self.config,self.now))
        self.assertIsNotNone(self.store.claim(self.config,self.now+61))
    def test_removed_room_event_cancelled(self):
        self.store.ingest(self.room,snap(False),self.config)
        self.store.ingest(self.room,snap(True),self.config)
        config=dict(self.config,rooms=[{'id':'1','name':'other'}])
        self.assertIsNone(self.store.claim(config))
        self.assertEqual(self.store.events()[0]['status'],'cancelled')
    def test_disabled_auto_open_never_replays_old_events(self):
        self.store.ingest(self.room,snap(False),self.config)
        self.store.ingest(self.room,snap(True),self.config)
        self.assertEqual(list(self.store.pending_open(self.config)),[])
        self.assertEqual(list(self.store.pending_open(dict(self.config,auto_open=True))),[])
    def test_push_failure_pause_blocks_further_attempts(self):
        key=self.store.add_test()
        self.store.claim(self.config)
        self.store.finish(key,{'status':'failed','pause':True,'error':'account restricted'})
        self.store.add_test()
        self.assertIsNone(self.store.claim(self.config))
    def test_free_daily_limit_counts_tests_and_recovers_next_day(self):
        for _ in range(6):self.store.add_test(self.now)
        for i in range(5):
            self.assertIsNotNone(self.store.claim(self.config,self.now+i*61))
        self.assertEqual(self.store.daily_used(self.now+305),5)
        self.assertIsNone(self.store.claim(self.config,self.now+305))
        self.store.add_test(self.now+86400)
        self.assertIsNotNone(self.store.claim(self.config,self.now+86400))
    def test_old_provider_attempts_do_not_consume_new_quota(self):
        with self.store.db() as db:
            for _ in range(6):db.execute("INSERT INTO attempts (ts,provider) VALUES (?,'pushplus')",(self.now,))
        self.assertEqual(self.store.daily_used(),0)
        self.store.add_test()
        self.assertIsNotNone(self.store.claim(self.config))

class ApiTests(unittest.TestCase):
    def test_room_url_validation(self):
        self.assertEqual(core.room_id('https://live.bilibili.com/10001?foo=bar'),'10001')
        for invalid in ['https://evil.example/10001','-1','0','javascript:123','https://live.bilibili.com:123/1','https://live.bilibili.com.evil/1']:
            with self.assertRaises(ValueError):core.room_id(invalid)
    def test_error_response_does_not_become_offline(self):
        with patch('core.request_json',return_value={'code':-101,'data':None}):
            with self.assertRaises(core.ApiError):core.BiliClient().poll('10001')
    def event(self):
        return {'created':time.time(),'tries':1,'payload':json.dumps({'test':True,'observed_at':time.time()})}
    def test_push_is_https_post_and_accepted_not_delivered(self):
        with patch('core.request_json',return_value={'code':0,'data':{'pushid':'123456','readkey':'secret-readkey','errno':0}}) as call:
            result=core.send_push(TEST_KEY,self.event())
            self.assertEqual(result['status'],'submitted')
            self.assertEqual(result['receipt'],'123456')
            self.assertNotIn('secret-readkey',json.dumps(result))
            args,kwargs=call.call_args
            self.assertEqual(args[0],f'https://sctapi.ftqq.com/{TEST_KEY}.send')
            self.assertIn('desp',kwargs['body'])
            self.assertNotIn('token',kwargs['body'])
    def test_timeout_is_not_blindly_retried(self):
        with patch('core.request_json',side_effect=core.ApiError('timeout')):
            self.assertEqual(core.send_push(TEST_KEY,self.event())['status'],'unknown')
    def test_account_limits_suspend_push(self):
        for code in [40001,40002,429]:
            with patch('core.request_json',return_value={'code':code}):
                self.assertTrue(core.send_push(TEST_KEY,self.event())['pause'])
    def test_rejection_does_not_burn_daily_quota_with_retries(self):
        with patch('core.request_json',return_value={'code':500}):
            event=self.event()
            self.assertEqual(core.send_push(TEST_KEY,event)['status'],'failed')
    def test_wrong_provider_key_never_sent(self):
        with patch('core.request_json') as call:
            for key in ['sctp123twrongkindkey','fake_pushplus_token123']:
                self.assertEqual(core.send_push(key,self.event())['status'],'failed')
            call.assert_not_called()
    def test_nested_error_does_not_become_success(self):
        with patch('core.request_json',return_value={'code':0,'data':{'errno':5,'error':'failure'}}):
            self.assertEqual(core.send_push(TEST_KEY,self.event())['status'],'failed')
    def test_sendkey_scrubbed_from_error_and_receipt(self):
        response={'code':400,'message':f'Bad key {TEST_KEY} at https://sctapi.ftqq.com/{TEST_KEY}.send'}
        with patch('core.request_json',return_value=response):
            self.assertNotIn(TEST_KEY,json.dumps(core.send_push(TEST_KEY,self.event())))
        with patch('core.request_json',return_value={'code':0,'data':{'pushid':TEST_KEY}}):
            self.assertEqual(core.send_push(TEST_KEY,self.event())['receipt'],'')
    def test_old_config_migrates_without_losing_rooms(self):
        old=dict(core.DEFAULT_CONFIG,version=1,daily_limit=190)
        old.pop('provider')
        new=core.validate_config(old)
        self.assertEqual(new['rooms'],old['rooms'])
        self.assertEqual(new['daily_limit'],5)
        self.assertEqual(new['provider'],'serverchan_turbo')
    def test_dpapi_roundtrip_no_plaintext(self):
        raw=b'test-secret-not-a-real-token'
        encrypted=core.dpapi(raw)
        self.assertNotIn(raw,encrypted)
        self.assertEqual(core.dpapi(encrypted,True),raw)

class CertificateTests(unittest.TestCase):
    def test_windows_context_requires_hostname_and_certificate_verification(self):
        context=core.tls_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode,ssl.CERT_REQUIRED)

    def test_certificate_failure_is_specific_and_does_not_leak_url(self):
        problem=urllib.error.URLError(ssl.SSLCertVerificationError('secret-url-'+TEST_KEY))
        with patch('core.urllib.request.build_opener') as build:
            build.return_value.open.side_effect=problem
            with self.assertRaises(core.ApiError) as raised:
                core.request_json('https://sctapi.ftqq.com/'+TEST_KEY+'.send',body={})
            self.assertEqual(raised.exception.kind,'certificate')
            self.assertNotIn(TEST_KEY,str(raised.exception))

    def test_certificate_rejection_pauses_without_blind_retry(self):
        with patch('core.request_json',side_effect=core.ApiError('private TLS detail',kind='certificate')):
            outcome=core.send_push(TEST_KEY,{'payload':json.dumps({'test':True,'observed_at':time.time()})})
        self.assertEqual(outcome['status'],'failed')
        self.assertTrue(outcome['pause'])
        self.assertIn('证书',outcome['error'])
        self.assertNotIn('private TLS detail',outcome['error'])

class DesktopAlertTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.store=core.Store(self.temp.name)
        self.config=dict(core.DEFAULT_CONFIG,enabled=True,rooms=[{'id':'10001','name':'示例主播'}],wechat_notify=True)
        self.room=self.config['rooms'][0]
        self.now=time.time()
    def tearDown(self):
        assert Path(self.temp.name).resolve().parent == Path(__file__).resolve().parent
        self.temp.cleanup()
    def live_event(self, stamp=100, now=None):
        self.store.ingest(self.room,snap(False),self.config,now or self.now)
        return self.store.ingest(self.room,snap(True,stamp),self.config,now or self.now)
    def test_popup_independent_of_wechat_pause_and_quota_and_once_after_restart(self):
        key=self.live_event()
        self.store.meta('push_paused','quota exhausted')
        config=dict(self.config,daily_limit=0)
        self.assertEqual(self.store.claim_desktop(config,self.now+1),[key])
        self.assertEqual(core.Store(self.temp.name).claim_desktop(config,self.now+2),[])
        self.assertEqual(self.store.daily_used(),0)
        self.assertEqual(self.store.events()[0]['status'],'pending')
    def test_disabled_popup_does_not_replay_when_enabled(self):
        self.live_event()
        self.assertEqual(self.store.claim_desktop(dict(self.config,desktop_notify=False),self.now+1),[])
        self.assertEqual(self.store.claim_desktop(self.config,self.now+2),[])
    def test_tests_old_events_and_removed_rooms_do_not_popup(self):
        self.store.add_test(self.now)
        self.live_event(now=self.now-121)
        self.assertEqual(self.store.claim_desktop(self.config,self.now),[])
        self.store.ingest(self.room,snap(True,200),self.config,self.now)
        self.assertEqual(self.store.claim_desktop(dict(self.config,rooms=[{'id':'1','name':'other'}]),self.now+1),[])
    def test_upgrade_does_not_replay_existing_events(self):
        self.live_event()
        with self.store.db() as db:
            db.execute('ALTER TABLE events DROP COLUMN desktop_alerted')
        upgraded=core.Store(self.temp.name)
        self.assertEqual(upgraded.claim_desktop(self.config,self.now+1),[])
    def test_worker_launches_popup_without_sendkey(self):
        import app
        core.Settings(self.temp.name).save(self.config)
        self.store.ingest(self.room,snap(False),self.config,self.now)
        with patch('app.BiliClient') as api, patch('app.launch_desktop') as show, patch('app.configure_logging'):
            api.return_value.poll.return_value=snap(True)
            app.run_worker(self.temp.name,max_seconds=1)
        show.assert_called_once_with(self.temp.name,'10001:100')
        self.assertEqual(self.store.daily_used(),0)

class PanelFeedbackTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        import app
        self.temp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root=tk.Tk();self.root.withdraw()
        self.panel=app.App(self.root,self.temp.name,smoke=True)
    def tearDown(self):
        self.root.destroy()
        assert Path(self.temp.name).resolve().parent == Path(__file__).resolve().parent
        self.temp.cleanup()
    def test_saved_key_and_result_are_visible_without_history_tab(self):
        self.panel.token.set(TEST_KEY)
        self.panel.test_push()
        self.assertEqual(self.panel.token.get(),'')
        self.assertEqual(self.panel.vault.get(),TEST_KEY)
        self.assertIn('已加密保存',self.panel.token_ready.get())
        self.assertTrue(self.panel.test_button.instate(['disabled']))
        key=self.panel.test_event
        self.panel.test_push()
        self.assertEqual(len(self.panel.store.events()),1)
        self.panel.store.finish(key,{'status':'failed','error':'HTTPS 证书验证失败'})
        self.panel.refresh()
        self.assertIn('HTTPS 证书验证失败',self.panel.notice.get())
        self.assertTrue(self.panel.test_button.instate(['!disabled']))
    def test_reached_daily_limit_does_not_enqueue_another_test(self):
        self.panel.vault.set(TEST_KEY)
        with patch.object(self.panel.store,'daily_used',return_value=5):
            self.panel.test_push()
        self.assertFalse(self.panel.store.events())
        self.assertIn('发送上限',self.panel.notice.get())
    def test_desktop_preview_never_queues_a_wechat_test(self):
        with patch('app.launch_desktop') as show:
            self.panel.test_desktop()
        show.assert_called_once()
        self.assertEqual(self.panel.store.events(),[])
        self.assertEqual(self.panel.store.daily_used(),0)
        self.assertTrue(self.panel.current_config()['desktop_notify'])

if __name__=='__main__':unittest.main(verbosity=2)
