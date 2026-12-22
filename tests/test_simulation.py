from itertools import product
from pathlib import Path
import json
import gc
import sys
import time
import threading
from unittest.mock import patch,Mock
from test_channels import Profile, QQ_KEY, WX_KEY
import app,core,tones,qmsg


class SimulationTests(Profile):
    def test_all_switches_budgets_no_auto_open(self):
        config=dict(self.cfg,auto_open=True,enabled=False)
        for i,(qq,wx,pc) in enumerate(product((False,True),repeat=3)):
            with self.subTest(qq=qq,wx=wx,pc=pc):
                cfg=dict(config,qq_notify=qq,wechat_notify=wx,desktop_notify=pc)
                when=self.now+70*i
                if not any((qq,wx,pc)):
                    with self.assertRaises(ValueError):
                        self.store.reserve_simulation(cfg['rooms'][0],cfg,{},when)
                    self.assertEqual(self.store.events(),[])
                    continue
                e=self.store.reserve_simulation(cfg['rooms'][0],cfg,{},when)
                for column,enabled in [('qq_status',qq),('status',wx),('desktop_result',pc)]:
                    self.assertEqual(e[column],'testing' if enabled else 'off')
                self.assertEqual(list(self.store.pending_open(config,when)),[])
                self.assertEqual(self.store.claim_desktop(config,when),[])
                self.assertIsNone(self.store.claim_qq(config,when+4))
                self.assertIsNone(self.store.claim(config,when+4))
        self.assertEqual(len(self.store.events()),7)
        self.assertEqual(self.store.daily_used(self.now),4)
        self.assertEqual(self.store.daily_used(self.now,'qmsg'),4)
        self.assertFalse(self.store.states())

    def test_live_transition_after_simulation(self):
        cfg=self.cfg
        room=cfg['rooms'][0]
        snap=dict(room_id=room['id'],uid=1,live=0,live_start=0,observed_at=self.now,latency_ms=1)
        self.store.ingest(room,snap,cfg,self.now)
        before=self.store.states()
        self.store.reserve_simulation(room,cfg,{},self.now+1)
        self.assertEqual(before,self.store.states())
        live=dict(snap,live=1,live_start=int(self.now+4),observed_at=self.now+5)
        key=self.store.ingest(room,live,cfg,self.now+5)
        self.assertTrue(key)
        self.assertEqual(self.store.claim(cfg,self.now+5)['id'],key)
        self.assertEqual(self.store.claim_qq(cfg,self.now+5)['id'],key)
        self.assertEqual(self.store.claim_desktop(cfg,self.now+5),[key])

    def test_quota_and_missing_key_isolation(self):
        cfg=dict(self.cfg,daily_limit=1)
        self.store.reserve_test('wechat',cfg,self.now)
        event=self.store.reserve_simulation(cfg['rooms'][0],cfg,{},self.now+.2)
        self.assertEqual((event['status'],event['qq_status'],event['desktop_result']),('skipped','testing','testing'))
        self.assertIn('上限',event['error'])
        event=self.store.reserve_simulation(cfg['rooms'][0],cfg,{'wechat':'无密钥'},self.now+.3)
        self.assertIn('间隔',event['qq_error'])
        self.assertEqual(event['error'],'无密钥')
        self.assertEqual(self.store.daily_used(),1)
        self.assertEqual(self.store.daily_used(provider='qmsg'),1)

    def test_interrupted_and_late_results(self):
        e=self.store.reserve_simulation(self.cfg['rooms'][0],self.cfg,{})
        self.store.recover()
        self.assertEqual(self.store.events()[0]['status'],'testing')
        self.assertEqual(self.store.expire_test(e['id'],'desktop_result'),'unknown')
        self.store.finish_desktop(e['id'],'displayed')
        self.assertEqual(self.store.expire_test(e['id'],'desktop_result'),'displayed')
        self.store.recover_tests()
        row=self.store.events()[0]
        self.assertEqual((row['status'],row['qq_status'],row['desktop_result']),('unknown','unknown','displayed'))

    def test_message_marking_even_with_restricted_room_name(self):
        room={'id':'456','name':'主播12345'}
        event=self.store.reserve_simulation(room,self.cfg,{})
        msg=qmsg.message_for(event)
        self.assertIn('模拟开播测试',msg)
        self.assertNotRegex(msg,r'\d|https?')
        with patch('core.request_json',return_value={'code':0}) as req,patch('core.BiliClient') as bili:
            self.assertEqual(core.send_push(WX_KEY,event)['status'],'submitted')
            self.assertIn('模拟开播测试',req.call_args.kwargs['body']['title'])
            self.assertIn('主播12345',req.call_args.kwargs['body']['title'])
            bili.assert_not_called()


class PanelSimulation(Profile):
    def setUp(self):
        # Collect previous tests' destroyed Tcl interpreters on their owner thread.
        gc.collect()
        super().setUp()
        cfg=dict(self.cfg,enabled=False,auto_open=True,rooms=self.cfg['rooms']+[{'id':'123','name':'第二位'}])
        self.settings.save(cfg)
        self.root=app.tk.Tk()
        self.root.withdraw()
        self.p=app.App(self.root,self.home,smoke=True)
        self.p.smoke=False
        self.addCleanup(self.p.destroy)
        self.p.vault.set(WX_KEY)
        self.p.qq_vault.set(QQ_KEY)

    def settle(self):
        end=time.monotonic()+5
        while self.p.sim_event and time.monotonic()<end:
            time.sleep(.03)
            self.p.refresh()
        self.assertIsNone(self.p.sim_event)
        self.assertTrue(self.p.sim_button.instate(['!disabled']))

    def test_one_click_three_concurrent_jobs_and_single_record(self):
        p=self.p
        p.sim_room.current(1)
        gate=threading.Barrier(3,timeout=2)
        def desktop(home,key):
            gate.wait()
            self.store.finish_desktop(key,'displayed')
        def qq(token,event):
            gate.wait()
            return {'status':'sent','receipt':'111'}
        def wx(token,event):
            gate.wait()
            return {'status':'submitted','receipt':'222'}
        with patch('app.launch_desktop',side_effect=desktop) as pc,patch('app.send_qq',side_effect=qq) as q,patch('app.send_push',side_effect=wx) as w,patch('app.start_worker') as worker,patch('app.open_room') as visit:
            p.sim_button.invoke()
            self.assertTrue(p.sim_button.instate(['disabled']))
            p.simulate_live()
            self.settle()
            p.simulate_live()
            for f in (pc,q,w):
                f.assert_called_once()
            visit.assert_not_called()
            worker.assert_not_called()
        self.assertFalse(self.settings.load()['enabled'])
        self.assertFalse(self.store.states())
        self.assertEqual(len(self.store.events()),1)
        row=self.store.events()[0]
        self.assertEqual(json.loads(row['payload'])['room_id'],'123')
        self.assertEqual((row['status'],row['qq_status'],row['desktop_result']),('submitted','sent','displayed'))
        self.assertEqual(self.store.daily_used(),1)
        self.assertEqual(self.store.daily_used(provider='qmsg'),1)
        self.assertIn('电脑 已弹窗',p.sim_feedback.get())
        self.assertIn('模拟开播',p.history_tree.item(row['id'],'values')[1])

    def test_failure_does_not_pause_real_pushes_or_reveal_secrets(self):
        self.store.meta('push_paused','original')
        with patch('app.launch_desktop',side_effect=OSError),patch('app.send_qq',side_effect=Exception(QQ_KEY)),patch('app.send_push',return_value={'status':'failed','pause':True,'error':'test'}):
            self.p.simulate_live()
            self.settle()
        row=self.store.events()[0]
        self.assertEqual((row['status'],row['qq_status'],row['desktop_result']),('failed','unknown','failed'))
        self.assertNotIn(QQ_KEY,str(row))
        self.assertEqual(self.store.meta('push_paused'),'original')

    def test_unsaved_or_unavailable_keys_never_send(self):
        self.p.qq_token.set('changed')
        with patch.object(self.p.vault,'get',side_effect=OSError),patch('app.launch_desktop',side_effect=OSError),patch('app.send_push') as w,patch('app.send_qq') as q:
            self.p.simulate_live()
            self.settle()
            q.assert_not_called()
            w.assert_not_called()
        self.assertEqual(self.store.daily_used(),0)
        self.assertEqual(self.store.daily_used(provider='qmsg'),0)
        self.assertEqual(self.p.qq_vault.get(),QQ_KEY)
        self.assertIn('密钥',self.p.sim_feedback.get())

    def test_save_sound_does_not_change_monitor_and_preview_is_local(self):
        p=self.p
        p.tone_box.current(1)
        p.volume_box.set('30%')
        p.save_tone()
        p.desktop_sound.set(False)
        p.change_sound()
        cfg=self.settings.load()
        self.assertEqual((cfg['sound_tone'],cfg['sound_volume'],cfg['desktop_sound'],cfg['enabled']),('bell',30,False,False))
        with patch('tones.Preview') as player,patch('app.launch_desktop') as pc,patch('app.send_qq') as q,patch('app.send_push') as w:
            player.return_value.start.return_value=(1200,False)
            p.preview_button.invoke()
            self.assertEqual(p.preview_button.cget('text'),'停止')
            p.preview_button.invoke()
            player.return_value.stop.assert_called_once()
            self.assertEqual(p.preview_button.cget('text'),'试听')
            for fn in (pc,q,w):
                fn.assert_not_called()
        self.assertEqual(self.store.events(),[])

    def test_import_and_persist_after_original_moved(self):
        original=self.home/'声音 样本.wav'
        original.write_bytes(tones.wav_bytes(tones.melody('bell')))
        with patch('app.filedialog.askopenfilename',return_value=str(original)):
            self.p.pick_tone()
        original.unlink()
        cfg=self.settings.load()
        self.assertEqual((cfg['sound_tone'],cfg['sound_filename']),('custom',original.name))
        self.assertFalse(tones.render(self.home,cfg)[2])
        self.p.save_tone('bad.mp3')
        self.assertEqual(cfg,self.settings.load())
        self.assertFalse(tones.render(self.home,cfg)[2])


class AudioTests(Profile):
    def test_defaults_and_fallback(self):
        cfg=core.validate_config({})
        self.assertEqual((cfg['sound_tone'],cfg['sound_volume']),('classic',80))
        self.assertEqual(core.validate_config({'sound_volume':'bad'})['sound_volume'],80)
        cfg['sound_tone']='custom'
        wave,ms,fallback=tones.render(self.home,cfg)
        self.assertTrue(fallback)
        self.assertTrue(wave.startswith(b'RIFF'))
        (self.home/tones.CUSTOM).write_bytes(b'broken')
        with patch('tones.winsound.PlaySound') as player:
            tones.play_sound(self.home,cfg)
            self.assertEqual(player.call_args.args[0],wave)

    def test_three_presets_and_per_program_gain(self):
        clips=set()
        for tone in ('classic','bell','urgent'):
            data,ms,fallback=tones.render(self.home,dict(self.cfg,sound_tone=tone,sound_volume=100))
            self.assertFalse(fallback)
            clips.add(data)
            self.assertTrue(500<ms<4000)
            full=tones.array('h',data[44:])
            soft=tones.render(self.home,dict(self.cfg,sound_tone=tone,sound_volume=20))[0]
            self.assertAlmostEqual(max(tones.array('h',soft[44:]))/max(full),.2,places=3)
        self.assertEqual(len(clips),3)

    def test_wav_duration_bounded_and_invalid_rejected(self):
        f=self.home/'输入.wav'
        f.write_bytes(tones.wav_bytes(tones.melody('classic')*14))
        clip=tones.import_clip(f)
        self.assertEqual(len(clip),tones.RATE*tones.MAX_SECONDS*2+44)
        f.write_bytes(b'invalid')
        with self.assertRaises(Exception):
            tones.import_clip(f)

    def test_mp3_import(self):

        import lameenc
        encoder=lameenc.Encoder()
        encoder.set_in_sample_rate(tones.RATE)
        encoder.set_channels(1)
        encoded=encoder.encode(tones.melody('urgent').tobytes())+encoder.flush()
        f=self.home/'提示 音.mp3'
        f.write_bytes(encoded)
        data=tones.import_clip(f)
        self.assertTrue(data.startswith(b'RIFF'))
        self.assertGreater(len(data),tones.RATE*2)
