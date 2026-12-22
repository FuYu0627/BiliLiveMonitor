from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import random
import subprocess
import sys
import threading
import time
import traceback
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import tones
import webbrowser

from core import (ApiError, BiliClient, FileLock, Settings, Store, Vault, atomic_json,
                  load_json, monitoring_enabled, open_room, room_id, send_push, time_text, validate_config)
from qmsg import QmsgVault, send_qq
from win_tray import set_window_icon, set_app_identity

APP_NAME = 'B站开播提醒'
BASE = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent
STATUS_NAMES = {'pending':'等待推送', 'sending':'正在提交', 'submitted':'推送服务已受理',
                'retry':'等待重试', 'failed':'发送失败', 'unknown':'投递结果未知',
                'expired':'过期取消', 'cancelled':'已取消', 'off':'已关闭',
                'testing':'测试中', 'sent':'已发送', 'launched':'已启动', 'displayed':'已弹窗',
                'skipped':'已跳过', '':'—'}


def command(*args):
    if getattr(sys, 'frozen', False):
        return [sys.executable, *args]
    executable = Path(sys.executable)
    pythonw = executable.with_name('pythonw.exe')
    return [str(pythonw if pythonw.exists() else executable), str(Path(__file__).resolve()), *args]


def start_worker(home):
    subprocess.Popen(command('--worker','--data-dir',str(home)), cwd=BASE,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))


def start_watchdog(home):
    return subprocess.Popen(command('--watchdog','--data-dir',str(home)), cwd=BASE,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))


def launch_fault(home, kind='stopped', test=False, smoke=False):
    args = ['--fault-alert',kind,'--data-dir',str(home)]
    if test: args.append('--fault-test')
    if smoke: args.append('--fault-smoke')
    return subprocess.Popen(command(*args), cwd=BASE, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))


def launch_desktop(home, event_id=None):
    args = ['--data-dir',str(home)]
    args += ['--desktop-event',event_id] if event_id else ['--desktop-test']
    return subprocess.Popen(command(*args), cwd=BASE, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))


RUN_KEY = r'Software\Microsoft\Windows\CurrentVersion\Run'
RUN_NAME = 'BiliLiveMonitor'


def startup_value():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, RUN_NAME)[0]
    except FileNotFoundError:
        return ''


def startup_command():
    return subprocess.list2cmdline(command('--tray'))


def startup_enabled():
    return startup_value() == startup_command()


def set_startup(enabled):
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, startup_command())
        elif startup_value() in (startup_command(), subprocess.list2cmdline(command('--worker'))):
            winreg.DeleteValue(key, RUN_NAME)
    if startup_enabled() != enabled:
        raise OSError('Startup setting verification failed')


def configure_logging(home):
    log = logging.getLogger('monitor')
    log.setLevel(logging.INFO)
    handler = RotatingFileHandler(Path(home)/'monitor.log', maxBytes=1_000_000, backupCount=3, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    log.addHandler(handler)
    return log


def safe_error_detail(exc):
    # Exception messages/locals can contain a SendKey URL. Record only code locations.
    frames = ' > '.join(f'{Path(f.filename).name}:{f.lineno}:{f.name}'
                        for f in traceback.extract_tb(exc.__traceback__))
    return (f'{type(exc).__name__} errno={getattr(exc,"errno",None)} '
            f'winerror={getattr(exc,"winerror",None)} at {frames}')


class StatusWriter:
    """Panel heartbeat failure must never stop actual room checks or notifications."""
    def __init__(self, path, log):
        self.path, self.log = path, log
        self.last_warning = float('-inf')
        self.failed = False

    def write(self, value):
        try:
            atomic_json(self.path, value)
        except OSError as exc:
            now = time.monotonic()
            if now-self.last_warning >= 60:
                self.log.warning('状态文件暂时无法更新，监测继续：%s', safe_error_detail(exc))
                self.last_warning = now
            self.failed = True
            return False
        if self.failed:
            self.log.info('状态文件写入已恢复。')
        self.failed = False
        return True


def run_worker(home, max_seconds=0):
    settings = Settings(home)
    lock = FileLock(Path(home)/'worker.lock')
    if not lock.acquire():
        return
    log = None
    deadline = time.monotonic()+max_seconds if max_seconds else None
    delay = 5
    try:
        log = configure_logging(home)
        status = StatusWriter(Path(home)/'status.json', log)
        while deadline is None or time.monotonic() < deadline:
            began = time.monotonic()
            try:
                remaining = max(.001, deadline-began) if deadline is not None else 0
                _run_worker_session(home, settings, log, status, remaining)
                return
            except Exception as exc:
                # Keep the singleton lock while recovering: another launcher cannot
                # submit the same event during this process's retry delay.
                if time.monotonic()-began >= 60:
                    delay = 5
                log.error('监测发生异常，约 %s 秒后自动恢复：%s', delay, safe_error_detail(exc))
                status.write({'running':False,'recovering':True,'pid':os.getpid(),
                              'heartbeat':time.time(),'retry_seconds':delay})
                wait = min(delay, max(0, deadline-time.monotonic())) if deadline is not None else delay
                time.sleep(wait)
                delay = min(60, delay*2)
    finally:
        lock.close()
        if log is not None:
            for handler in list(log.handlers):
                log.removeHandler(handler)
                handler.close()


def _run_worker_session(home, settings, log, status, max_seconds=0):
    store, vault, api = Store(home), Vault(home), BiliClient()
    pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix='bili')
    push_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='push')
    qq_pool = ThreadPoolExecutor(max_workers=1,thread_name_prefix='qmsg')
    qq_vault = QmsgVault(home)
    qq_job = None
    pending, due, failures = {}, {}, {}
    push_future = None
    push_event = None
    born = time.monotonic()
    last_heartbeat = 0
    last_guard_check = born
    try:
        config = settings.load()
        store.recover()
        log.info('后台监测启动，默认间隔 %s 秒。', config['interval'])
        while not max_seconds or time.monotonic()-born < max_seconds:
            updated_config = settings.load()
            for channel in ('wechat','qq','desktop'):
                flag = channel+'_notify'
                if config.get(flag) and not updated_config.get(flag):
                    store.cancel_channel(channel)
            if updated_config['interval'] != config['interval']:
                due.clear()
            config = updated_config
            if not monitoring_enabled(home, config):
                break
            now, mono = time.time(), time.monotonic()
            by_id = {r['id']:r for r in config['rooms']}
            for rid, (future, began) in list(pending.items()):
                if not future.done():
                    continue
                del pending[rid]
                if rid not in by_id:
                    continue
                try:
                    snapshot = future.result()
                    failures[rid] = 0
                    event_key = store.ingest(by_id[rid],snapshot,config)
                    log.info('检查 room=%s live=%s live_start=%s latency_ms=%s', rid,snapshot['live'],snapshot['live_start'],snapshot['latency_ms'])
                    if event_key:
                        log.info('发现开播 room=%s event=%s',rid,event_key)
                    due[rid] = max(mono+1,began+config['interval'])
                except Exception as exc:
                    failures[rid] = failures.get(rid,0)+1
                    delay = min(300, 15*2**min(failures[rid]-1,5))
                    due[rid] = mono+delay+random.uniform(0,2)
                    message = str(exc) if isinstance(exc,ApiError) else f'检查失败（{type(exc).__name__}）'
                    store.error(rid,message)
                    log.warning('room=%s %s；约 %s 秒后重试。',rid,message,delay)
            for rid in by_id:
                if len(pending) >= 3:
                    break
                if rid not in pending and mono >= due.get(rid,0):
                    pending[rid] = (pool.submit(api.poll,rid),mono)
            for rid in store.pending_open(config):
                try:
                    open_room(rid)
                    log.info('已请求打开直播间 room=%s',rid)
                except Exception:
                    log.warning('无法自动打开直播间 room=%s',rid)
            for event_id in store.claim_desktop(config):
                try:
                    launch_desktop(home,event_id)
                    store.finish_desktop(event_id,'launched')
                    log.info('已启动电脑提示 event=%s',event_id)
                except Exception:
                    store.finish_desktop(event_id,'failed')
                    log.warning('电脑提示启动失败 event=%s',event_id)
            if qq_job and qq_job[1].done():
                finish_qq_job(store,qq_job,log)
                qq_job = None
            qq_token = ''
            qq_error = ''
            if config['qq_notify']:
                try:
                    qq_token = qq_vault.get()
                    if not qq_token:
                        qq_error = '请在提醒设置中填写 QQ 密钥。'
                except Exception:
                    qq_error = 'QQ 密钥无法解密，请重新保存。'
                if qq_token and not qq_job:
                    event = store.claim_qq(config)
                    if event:
                        qq_job = (event['id'],qq_pool.submit(send_qq,qq_token,event))
            if push_future and push_future.done():
                try:
                    outcome = push_future.result()
                except Exception:
                    outcome = {'status':'unknown','error':'提交过程异常，投递结果未知。'}
                store.finish(push_event['id'],outcome)
                log.info('推送 event=%s status=%s %s',push_event['id'],outcome['status'],outcome.get('error',''))
                push_future = None
            token = ''
            token_error = ''
            try:
                token = vault.get() if config['wechat_notify'] else ''
            except Exception:
                token_error = '密钥无法解密，请在此 Windows 账号下重新保存。'
            if token and not push_future:
                event = store.claim(config)
                if event:
                    push_event = event
                    push_future = push_pool.submit(send_push,token,event)
            if mono-last_heartbeat >= 2:
                status.write({'running':True,'pid':os.getpid(),'heartbeat':now,
                    'token_ready':bool(token),'token_error':token_error,'push_paused':store.meta('push_paused'),
                    'qq_ready':bool(qq_token),'qq_error':qq_error,'qq_used':store.daily_used(provider='qmsg'),
                    'rooms':len(by_id),'interval':config['interval'], 'provider':'serverchan_turbo',
                    'daily_used':store.daily_used(), 'daily_limit':config['daily_limit']})
                last_heartbeat = mono
            if not max_seconds and mono-last_guard_check >= 30:
                last_guard_check = mono
                try:
                    guardian=load_json(Path(home)/'watchdog-status.json',{})
                    if not guardian.get('running') or now-guardian.get('heartbeat',0)>20:
                        start_watchdog(home)
                except (OSError,ValueError,TypeError):
                    log.warning('暂时无法检查独立守护，将稍后重试。')
            time.sleep(.3)
    finally:
        pool.shutdown(wait=True,cancel_futures=True)
        push_pool.shutdown(wait=True,cancel_futures=True)
        qq_pool.shutdown(wait=True)
        if qq_job:
            finish_qq_job(store,qq_job,log)
        if push_future and push_future.done():
            try:
                store.finish(push_event['id'],push_future.result())
            except Exception:
                pass
        status.write({'running':False,'pid':os.getpid(),'heartbeat':time.time()})
        log.info('后台监测已停止。')


def finish_qq_job(store,job,log):
    key,future = job
    try:
        outcome = future.result()
    except Exception:
        outcome = {'status':'unknown','error':'QQ 发送过程异常，未重发。'}
    store.finish_qq(key,outcome)
    log.info('QQ 推送 event=%s status=%s',key,outcome['status'])


class App:
    def __init__(self, root, home, smoke=False, hidden=False):
        self.root, self.home = root, Path(home)
        self.smoke, self.tray = smoke, None
        self.closing = False
        self.settings = Settings(home)
        self.lock = FileLock(self.home/'panel.lock')
        if not smoke and not self.lock.acquire():
            from win_tray import request_panel
            if not hidden and not request_panel(home):
                messagebox.showinfo(APP_NAME,'面板已在运行，请在任务栏或系统托盘打开。')
            root.destroy()
            self.closing = True
            return
        self.store, self.vault = Store(home), Vault(home)
        self.qq_vault = QmsgVault(home)
        self.store.recover_tests()
        self.config = self.settings.load()
        self.rooms = list(self.config['rooms'])
        self.mailbox = queue.Queue()
        self.test_event = None
        self.qq_test_event = None
        self.sim_event = None
        self.sim_started = None
        self.sim_rooms = None
        self.preview = None
        self.preview_timer = None
        self.pending_launch = 0
        self.worker_timer = None
        self.tray_timer = self.refresh_timer = None
        self.retry_needed = False
        self.last_tray_ok = time.monotonic()
        self.wheel_remainder = 0
        import panel_ui
        set_window_icon(root,self.config['enabled'])
        panel_ui.build(self)
        root.protocol('WM_DELETE_WINDOW',self.close_panel)
        root.bind('<Destroy>',self.on_destroy,add='+')
        self.refresh_rooms()
        if not smoke:
            (self.home/'exit.request').unlink(missing_ok=True)
            try:
                if startup_value() == subprocess.list2cmdline(command('--worker')):
                    set_startup(True)
                self.startup.set(startup_enabled())
            except OSError:
                self.notice.set('暂时无法读取登录启动项，请检查 Windows 启动应用设置。')
            try:
                from win_tray import Tray
                self.tray = Tray(home)
            except OSError:
                self.notice.set('托盘暂不可用，点 × 将最小化到任务栏。')
            if self.config['enabled']:
                self.launch_monitor()
            if self.tray:
                self.tray_timer = root.after(120,self.poll_tray)
            if not hidden or not self.tray:
                root.deiconify()
            self.refresh()
        else:
            self.refresh_timer = root.after(400,self.refresh)

    @staticmethod
    def add_scrollbar(parent, tree):
        scrollbar = ttk.Scrollbar(parent, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right',fill='y')
        tree.pack(fill='both',expand=True)

    def bind_wheel(self, widget):
        widget.bind('<MouseWheel>', self.scroll, add='+')
        for child in widget.winfo_children():
            self.bind_wheel(child)

    def scroll(self, event):
        target = self.root.winfo_containing(event.x_root,event.y_root) or event.widget
        if target.winfo_toplevel() != self.root:
            return
        self.wheel_remainder += event.delta
        steps = -int(self.wheel_remainder / 120)
        self.wheel_remainder += steps*120
        if not steps:
            return 'break'
        index = self.tabs.index('current')
        if index == 1:
            self.history_tree.yview_scroll(steps*3,'units')
            return 'break'
        if index==0 and (target == self.room_tree or target.master == self.room_tree.master):
            first,last = self.room_tree.yview()
            if (steps < 0 and first > 0) or (steps > 0 and last < 1):
                self.room_tree.yview_scroll(steps*3,'units')
                return 'break'
        canvas=self.pages[index]
        if canvas.yview() != (0.,1.):
            canvas.yview_scroll(steps*4,'units')
        return 'break'

    def change_startup(self):
        if self.smoke:
            return
        desired = self.startup.get()
        try:
            set_startup(desired)
            self.notice.set('已开启登录自启，启动时沿用上次的监测状态。' if desired else '已关闭登录自启，本次监测状态不变。')
        except OSError:
            self.startup.set(not desired)
            self.show_panel()
            messagebox.showerror('登录自启设置失败','无法更新 Windows 登录启动项，请检查当前账户的权限。',parent=self.root)

    def poll_tray(self):
        self.tray_timer = None
        while self.tray.actions:
            action = self.tray.actions.popleft()
            if action == 'show':
                self.show_panel()
            elif action == 'toggle':
                self.toggle()
            elif action == 'retry':
                self.launch_monitor()
            elif action == 'startup':
                self.startup.set(not self.startup.get())
                self.change_startup()
            elif action == 'exit':
                self.exit_program()
                if self.closing:
                    return
        self.tray_timer = self.root.after(120,self.poll_tray)

    def show_panel(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        if self.tray:
            from win_tray import foreground
            foreground(int(self.root.frame(),16))

    def close_panel(self):
        self.stop_preview()
        if self.smoke:
            self.destroy()
        elif self.tray and self.tray.visible:
            self.root.withdraw()
        else:
            self.notice.set('托盘暂不可用，窗口已最小化到任务栏。')
            self.root.iconify()

    def exit_program(self):
        try:
            (self.home/'exit.request').touch()
        except OSError:
            self.show_panel()
            messagebox.showerror('无法退出','无法通知后台停止，请检查数据目录的写入权限。',parent=self.root)
            return
        self.destroy()

    def destroy(self):
        self.root.destroy()

    def on_destroy(self,event):
        if event.widget != self.root:
            return
        self.closing = True
        self.stop_preview()
        for timer in (self.tray_timer, self.refresh_timer, self.worker_timer):
            if timer:
                self.root.after_cancel(timer)
        if self.tray:
            self.tray.close()
        self.lock.close()

    def toggle_or_retry(self):
        if self.retry_needed:
            self.launch_monitor()
        else:
            self.toggle()

    def toggle(self):
        try:
            config = self.settings.load()
            if not config['rooms']:
                self.show_panel()
                self.tabs.select(0)
                if self.rooms:
                    self.save_settings()
                else:
                    self.add_room()
                return
            config['enabled'] = not config['enabled']
            self.settings.save(config)
            self.config = config
        except (OSError,ValueError):
            self.show_panel()
            messagebox.showerror('监测状态未更改','无法更新监测设置，请检查数据目录。',parent=self.root)
            return
        if config['enabled']:
            self.launch_monitor()
            self.notice.set('已按保存的设置恢复监测。')
        else:
            self.pending_launch = 0
            self.notice.set('已暂停，下次登录仍会暂停。已提交的请求可能继续完成。')
        self.update_health()

    def launch_monitor(self):
        if self.smoke:
            return
        if self.worker_timer is not None:
            self.root.after_cancel(self.worker_timer)
        self.pending_launch = time.monotonic()+25
        self.launch_time = time.time()
        self.ensure_worker()

    def current_config(self):
        c = self.settings.load()
        c.update(interval=int(self.interval.get()),daily_limit=int(self.daily_limit.get()),
                 rooms=self.rooms,auto_open=self.auto_open.get(),notify_existing=self.notify_existing.get(),
                 wechat_notify=self.wechat_notify.get(),qq_notify=self.qq_notify.get(),
                 desktop_notify=self.desktop_notify.get(),desktop_sound=self.desktop_sound.get())
        return c

    def update_key_labels(self):
        for vault,status,key in ((self.vault,self.token_ready,'SendKey'),(self.qq_vault,self.qq_ready,'API Key')):
            status.set(key+' 已加密保存，留空沿用。' if vault.path.exists() else '尚未配置，请填入 '+key+'。')

    def save_key(self, channel):
        entry,vault = (self.token,self.vault) if channel=='wechat' else (self.qq_token,self.qq_vault)
        value = entry.get().strip()
        if value:
            vault.set(value)
            entry.set('')
            self.update_key_labels()
            if channel=='wechat':
                self.store.meta('push_paused','')
        return vault

    def change_channel(self, channel):
        flag = channel+'_notify'
        switch = getattr(self,flag)
        enabled = switch.get()
        label = {'wechat':'微信','qq':'QQ','desktop':'电脑置顶'}[channel]
        try:
            if enabled and channel != 'desktop':
                vault = self.save_key(channel)
                if not vault.get():
                    (self.qq_input if channel=='qq' else self.token_input).focus_set()
                    raise ValueError('请先填写并绑定 '+label+' 密钥。')
            c = self.settings.load()
            c[flag] = enabled
            self.settings.save(c)
            self.config = c
        except Exception as exc:
            switch.set(not enabled)
            self.notice.set(str(exc) if isinstance(exc,ValueError) else '无法保存开关，请检查密钥或数据目录。')
            return
        if not enabled:
            self.store.cancel_channel(channel)
        if not self.sim_event:
            self.describe_simulation()
        self.notice.set(label+'提醒已'+('开启。' if enabled else '关闭。已提交的请求可能继续完成。'))

    def change_sound(self):
        self.stop_preview()
        try:
            c = self.settings.load()
            c['desktop_sound'] = self.desktop_sound.get()
            self.settings.save(c)
            self.config = c
            self.notice.set('电脑提示音已'+('开启。' if self.desktop_sound.get() else '关闭。'))
        except (OSError,ValueError):
            self.desktop_sound.set(not self.desktop_sound.get())
            self.notice.set('无法保存声音选项。')

    def sync_tone(self):
        c = self.config
        self.tone_box.set(tones.TONES[c['sound_tone']])
        self.volume_box.set(str(c['sound_volume'])+'%')
        filename = c['sound_filename']
        if c['sound_tone']=='custom' and not (self.home/tones.CUSTOM).is_file():
            info = '自定义音频已丢失，暂用经典三声。请重新导入。'
        elif filename:
            info = '已导入 '+(filename if len(filename)<33 else filename[:18]+'…'+filename[-12:])+'  ·  最长播放 10 秒'
        else:
            info = '可导入 MP3 或 WAV，最多保留开头 10 秒。'
        self.tone_info.set(info)

    def save_tone(self, filename=None):
        self.stop_preview()
        try:
            c = self.settings.load()
            choice = list(tones.TONES)[self.tone_box.current()]
            if filename:
                data = tones.import_clip(filename)
                c['sound_filename'] = Path(filename).name
                choice = 'custom'
            elif choice=='custom' and not (self.home/tones.CUSTOM).is_file():
                self.sync_tone()
                self.pick_tone()
                return
            c['sound_tone'] = choice
            c['sound_volume'] = int(self.volume_box.get().rstrip('%'))
            if filename:
                tones.save_clip(self.home,data)
            self.settings.save(c)
            self.config = c
            self.notice.set('已保存提示音 · '+tones.TONES[choice]+' · '+self.volume_box.get()+
                            ('。' if c['desktop_sound'] else '。播放提示音仍关闭。'))
        except Exception:
            self.notice.set('无法导入，请选择可播放的 MP3 或 WAV 文件。' if filename else '提示音未保存，请检查数据目录。')
        self.sync_tone()

    def pick_tone(self):
        self.stop_preview()
        filename = filedialog.askopenfilename(parent=self.root,title='选择电脑提示音',
            filetypes=[('音频文件','*.mp3 *.wav'),('MP3','*.mp3'),('WAV','*.wav')])
        if filename:
            self.save_tone(filename)

    def stop_preview(self):
        if self.preview_timer:
            self.root.after_cancel(self.preview_timer)
            self.preview_timer = None
        if self.preview:
            self.preview.stop()
            if not self.closing:
                self.preview_button.configure(text='试听')

    def preview_tone(self):
        if self.preview_timer:
            self.stop_preview()
            self.notice.set('试听已停止。')
            return
        try:
            if not self.preview:
                self.preview = tones.Preview()
            duration,fallback = self.preview.start(self.home,self.config)
            self.preview_button.configure(text='停止')
            self.preview_timer = self.root.after(duration+100,self.stop_preview)
            self.notice.set('自定义音频无法播放，已改用经典三声。' if fallback else '仅在本机试听，不发送消息。')
        except Exception:
            self.stop_preview()
            self.notice.set('无法试听，请检查音频文件和声音输出设备。')

    def save_settings(self):
        try:
            config = validate_config(self.current_config())
            if config['rooms'] and not self.settings.load()['rooms']:
                config['enabled'] = True
            for entry,vault in ((self.token,self.vault),(self.qq_token,self.qq_vault)):
                if entry.get().strip():
                    vault.validate(entry.get().strip())
            self.save_key('wechat')
            self.save_key('qq')
            if config['qq_notify'] and not self.qq_vault.path.exists():
                raise ValueError('请先填写 Qmsg酱 API Key。')
            self.settings.save(config)
            self.config = config
            self.daily_limit.set(str(config['daily_limit']))
            if config['enabled']:
                self.launch_monitor()
            self.notice.set('设置已保存。' + ('隐藏窗口后继续监测。' if config['enabled'] else
                            '监测仍处于暂停状态。' if config['rooms'] else '请先添加主播。'))
            return True
        except Exception as exc:
            self.notice.set(str(exc) if isinstance(exc,ValueError) else '保存失败，请检查数据目录。')
            return False

    def ensure_worker(self):
        self.worker_timer = None
        # A quick pause/resume can race with an old worker draining a request.
        # Retry only during launch. Never override a pause or an explicit exit.
        remaining = self.pending_launch-time.monotonic()
        if remaining <= 0:
            return
        try:
            if not monitoring_enabled(self.home,self.settings.load()):
                return
            status = load_json(self.home/'status.json',{})
            guard = load_json(self.home/'watchdog-status.json',{})
            if not self.fresh(status, 12):
                start_worker(self.home)
            elif not self.fresh(guard, 15):
                start_watchdog(self.home)
            elif min(status['heartbeat'],guard['heartbeat']) > self.launch_time:
                self.pending_launch = 0
                return
        except (OSError, ValueError, TypeError, AttributeError):
            self.notice.set('后台启动遇到问题，正在重试。')
        self.worker_timer = self.root.after(3000,self.ensure_worker)

    @staticmethod
    def fresh(status, seconds):
        from watchdog import process_alive
        return (status.get('running') and abs(time.time()-status.get('heartbeat',0)) < seconds
                and process_alive(status.get('pid')) is not False)

    def describe_simulation(self):
        active = [label for label,switch in (('QQ',self.qq_notify),('微信',self.wechat_notify),
                                             ('电脑置顶',self.desktop_notify)) if switch.get()]
        self.sim_feedback.set('本次测试   '+'   ·   '.join(active) if active else '请先开启至少一个提醒渠道。')

    def simulate_live(self):
        if not self.rooms:
            self.notice.set('请在“直播间”页添加主播，再模拟开播。')
            return
        if self.sim_event or self.test_event or self.qq_test_event:
            self.notice.set('请等待本次测试完成。')
            return
        if self.sim_started is not None and time.monotonic()-self.sim_started < 3.3:
            self.notice.set('刚刚测试过，请稍候再试。')
            return
        tokens,errors = {},{}
        try:
            c = self.settings.load()
            room = self.rooms[self.sim_room.current()]
            for channel,entry,vault in (('qq',self.qq_token,self.qq_vault),('wechat',self.token,self.vault)):
                if not c[channel+'_notify']:
                    continue
                if entry.get().strip():
                    errors[channel] = '请先保存新密钥。'
                    continue
                try:
                    token = vault.get()
                    vault.validate(token)
                    tokens[channel] = token
                except Exception:
                    errors[channel] = '请检查已保存的密钥。'
            event = self.store.reserve_simulation(room,c,errors)
        except Exception as exc:
            text = str(exc) if isinstance(exc,ValueError) else '无法创建测试，请检查数据目录。'
            self.sim_feedback.set(text)
            self.notice.set(text)
            return
        self.stop_preview()
        self.sim_started = time.monotonic()
        self.sim_event = event['id']
        self.sim_button.state(['disabled'])
        self.sim_room.state(['disabled'])
        self.notice.set('模拟开播测试已开始。可在推送记录中查看各渠道结果。')
        self.refresh_simulation(event)
        if self.smoke:
            return
        for channel,column in (('desktop','desktop_result'),('qq','qq_status'),('wechat','status')):
            if event[column]=='testing':
                threading.Thread(target=self.send_simulation,args=(channel,event,tokens.get(channel)),daemon=True).start()

    def send_simulation(self,channel,event,token):
        key = event['id']
        try:
            if channel=='desktop':
                # The popup records success only once its topmost window is visible.
                try:
                    launch_desktop(self.home,key)
                except Exception:
                    self.store.finish_desktop(key,'failed')
                return
            try:
                result = (send_qq if channel=='qq' else send_push)(token,event)
            except Exception:
                result = {'status':'unknown','error':'测试请求异常，未自动重发。'}
            if channel=='qq':
                self.store.finish_qq(key,result)
            else:
                self.store.finish(key,dict(result,pause=False))
        except Exception:
            self.mailbox.put((self.notice.set,'未能记录测试结果，请检查数据目录。'))

    def refresh_simulation(self,event):
        running = False
        parts = []
        if event:
            elapsed = time.monotonic()-self.sim_started
            for label,column,error,deadline in (('QQ','qq_status','qq_error',45),
                        ('微信','status','error',45),('电脑','desktop_result',None,15)):
                state = event[column]
                if state=='testing' and elapsed>deadline:
                    state = self.store.expire_test(self.sim_event,column)
                running |= state=='testing'
                text = '已受理' if state=='submitted' else STATUS_NAMES.get(state,state)
                if state=='skipped':
                    text = event[error].split('，')[0].rstrip('。')
                parts.append(label+' '+text)
        self.sim_feedback.set('    ·    '.join(parts) if parts else '请在推送记录中查看结果。')
        if not running:
            self.sim_event = None
            self.sim_button.state(['!disabled'])
            self.sim_room.state(['!disabled','readonly'])
            self.notice.set('模拟开播测试结束。请核对实际收件，详情见“推送记录”。')

    def test_push(self):
        self.test_channel('wechat')

    def test_qq(self):
        self.test_channel('qq')

    def test_channel(self, channel):
        qq = channel=='qq'
        label = 'QQ' if qq else '微信'
        button = self.qq_test_button if qq else self.test_button
        feedback = self.qq_feedback if qq else self.wx_feedback
        if self.sim_event or (self.qq_test_event if qq else self.test_event):
            self.notice.set(label+'测试正在处理，请稍候。')
            return
        try:
            config = self.settings.load()
            vault = self.save_key(channel)
            token = vault.get()
            if not token:
                (self.qq_input if qq else self.token_input).focus_set()
                raise ValueError('请先填写 '+('Qmsg酱 API Key。' if qq else 'Server酱 SendKey。'))
            if not qq and self.store.daily_used()>=config['daily_limit']:
                raise ValueError('微信已达到今日发送上限，未发送测试。')
            event = self.store.reserve_test(channel,config)
        except Exception as exc:
            text = str(exc) if isinstance(exc,ValueError) else label+'密钥或记录不可用，请检查设置。'
            feedback.set(text)
            self.notice.set(text)
            return
        if qq:
            self.qq_test_event = event['id']
        else:
            self.test_event = event['id']
        button.state(['disabled'])
        feedback.set('正在发送'+label+'测试，请稍候…')
        self.notice.set(feedback.get())
        if self.smoke:
            return

        def work():
            try:
                outcome = (send_qq if qq else send_push)(token,event)
            except Exception:
                outcome = {'status':'unknown','error':label+'请求异常，未自动重发。'}
            try:
                if qq:
                    self.store.finish_qq(event['id'],outcome)
                else:
                    self.store.finish(event['id'],outcome)
                    if outcome['status']=='submitted':
                        self.store.meta('push_paused','')
            except Exception:
                self.mailbox.put((lambda _:self.test_done(qq,'测试结果保存失败，请检查数据目录。'),None))
        threading.Thread(target=work,daemon=True).start()

    def test_done(self, qq, text):
        if qq:
            self.qq_test_event = None
            self.qq_test_button.state(['!disabled'])
            self.qq_feedback.set(text)
        else:
            self.test_event = None
            self.test_button.state(['!disabled'])
            self.wx_feedback.set(text)
        self.notice.set(text)

    def test_desktop(self):
        if self.sim_event:
            self.notice.set('正在模拟开播，请等待本次测试完成。')
            return
        self.stop_preview()
        try:
            launch_desktop(self.home)
            self.notice.set('电脑提醒预览已打开，不会发送 QQ 或微信消息。')
        except Exception:
            self.notice.set('电脑提示预览启动失败，请检查设置后重试。')

    def test_fault(self):
        launch_fault(self.home, test=True)
        self.notice.set('已预览异常警告，不影响监测，不发送 QQ 或微信消息。')

    def refresh_rooms(self):
        choices = [(r['id'],r['name']) for r in self.rooms]
        if choices != self.sim_rooms:
            previous = self.sim_room.current()
            selected = self.sim_rooms[previous] if self.sim_rooms and previous>=0 else None
            self.sim_rooms = choices
            self.sim_room.configure(values=[f'{name}  ·  {rid}' for rid,name in choices])
            if choices:
                self.sim_room.current(choices.index(selected) if selected in choices else 0)
                if not self.sim_event:
                    self.sim_button.state(['!disabled'])
                    self.sim_room.state(['!disabled','readonly'])
            else:
                self.sim_room.set('请先在“直播间”页添加主播')
                self.sim_room.state(['disabled'])
                self.sim_button.state(['disabled'])
        states = self.store.states()
        live = sum(states.get(r['id'],{}).get('live')==1 for r in self.rooms)
        self.summary.set(f'{len(self.rooms)} 个直播间  ·  {live} 个在播')
        selection = self.room_tree.selection()
        ids = set()
        for room in self.rooms:
            rid = room['id']; ids.add(rid)
            s = states.get(rid,{})
            status = '直播中' if s.get('live') == 1 else '未开播' if s.get('live') == 0 else '等待首次检查'
            if s.get('error'):
                status = '连接异常，稍后重试'
            elif s.get('live') and s.get('offline_count'):
                status = '确认下播中'
            checked = time_text(s['observed_at']) if s.get('observed_at') else '—'
            values = ('  '+room['name'],rid,status,checked)
            tags = ('error',) if s.get('error') else ('live',) if s.get('live') else ()
            if self.room_tree.exists(rid): self.room_tree.item(rid,values=values,tags=tags)
            else: self.room_tree.insert('','end',iid=rid,values=values,tags=tags)
        for rid in self.room_tree.get_children():
            if rid not in ids: self.room_tree.delete(rid)
        if not selection and ids:
            self.room_tree.selection_set(self.rooms[0]['id'])

    def update_health(self):
        try:
            saved = self.settings.load()
            enabled = saved['enabled']
            status = load_json(self.home/'status.json',{})
            running = bool(enabled and self.fresh(status,20))
            if not saved['rooms']:
                short = '尚未配置'
                text = '添加主播并保存后开始监测，默认使用电脑置顶提醒。'
            elif not enabled:
                short = '已暂停'
                text = '监测已暂停 · 恢复后继续检查已保存的直播间'
            elif running:
                short = f'监测中 · {status.get("rooms",0)} 个直播间'
                text=f'监测中  ·  每 {status.get("interval",10)} 秒检查'
                guardian=load_json(self.home/'watchdog-status.json',{})
                text += '  ·  守护正常' if self.fresh(guardian,15) else '  ·  守护启动中'
                if status.get('qq_error'):
                    text += '  ·  QQ 密钥异常'
                if status.get('token_error') or status.get('token_ready') and status.get('push_paused'):
                    text += '  ·  微信推送暂停'
                elif status.get('token_ready') and status.get('daily_used',0)>=status.get('daily_limit',5):
                    text += '  ·  微信额度已用完'
            elif status.get('recovering') and time.time()-status.get('heartbeat',0)<90:
                short, text = '恢复中', '后台遇到异常，正在自动恢复监测…'
            elif self.pending_launch > time.monotonic():
                short, text = '启动中', '正在启动后台监测…'
            else:
                short, text = '监测异常', '后台未就绪或已退出，可点击“重试监测”恢复。'
        except (OSError,ValueError,TypeError,AttributeError):
            enabled, running = self.config['enabled'], False
            short, text = '状态未知', '暂时无法读取后台状态，正在重试…'
        self.health.set(text)
        set_window_icon(self.root,running)
        self.health_label.configure(fg='#147251' if running else '#905421')
        label = '暂停监测' if enabled else '恢复监测'
        if short=='尚未配置':
            label = '保存并开始监测' if self.rooms else '添加主播'
        self.retry_needed = short == '监测异常'
        self.toggle_button.configure(text='重试监测' if self.retry_needed else label)
        if self.tray:
            items = [('',short),('show','打开监测窗口'),('toggle',label)]
            if self.retry_needed:
                items.append(('retry','重试监测'))
            items += [('startup','关闭登录自启' if self.startup.get() else '开启登录自启'),
                      ('',''),('exit','退出程序（本次停止监测）')]
            self.tray.update(APP_NAME+' · '+short, running, items)
            if self.tray.visible:
                self.last_tray_ok = time.monotonic()
            elif time.monotonic()-self.last_tray_ok > 12 and self.root.state()=='withdrawn':
                self.notice.set('系统托盘暂不可用，已恢复窗口。')
                self.show_panel()

    def refresh(self):
        if self.refresh_timer:
            self.root.after_cancel(self.refresh_timer)
        self.refresh_timer = self.root.after(1500,self.refresh)
        try:
            while True:
                callback, result = self.mailbox.get_nowait(); callback(result)
        except queue.Empty:
            pass
        self.update_health()
        if not self.smoke and self.root.state()=='withdrawn' and not (self.test_event or self.qq_test_event or self.sim_event):
            return
        try:
            self.refresh_rooms()
            self.wx_usage.set(f'今日已用 {self.store.daily_used()} 次  ·  免费版每天 5 次，含测试。')
            events=self.store.events()
            self.event_map={e['id']:e for e in events}
            if self.sim_event:
                self.refresh_simulation(self.event_map.get(self.sim_event))
            for qq,key in ((False,self.test_event),(True,self.qq_test_event)):
                if not key:
                    continue
                event=self.event_map.get(key)
                if not event:
                    self.test_done(qq,'测试记录不可用，请检查推送记录。')
                    continue
                prefix='qq_' if qq else ''
                state=event[prefix+'status']
                if state in ('testing','sending','pending','retry'):
                    continue
                if qq and state=='sent':
                    text='QQ 发送成功。'+('请确认手机收到消息。' if self.qq_notify.get() else '确认收到后，打开 QQ 的“开启提醒”即可用于开播通知。')
                elif not qq and state=='submitted':
                    text='Server酱已受理，请确认手机微信收到测试消息。'
                else:
                    text=event[prefix+'error'] or STATUS_NAMES.get(state,state)
                self.test_done(qq,text)
            for e in reversed(events):
                payload=json.loads(e['payload'])
                title=('QQ 测试' if payload.get('channel')=='qq' else '微信测试') if payload.get('test') else payload['name']+' 开播'
                if payload.get('simulation'):
                    title = '模拟开播 · '+payload['name'].removeprefix('模拟开播测试 · ')
                def brief(state):
                    return '已受理' if state=='submitted' else STATUS_NAMES.get(state,state)
                values=(time_text(e['created']),title,brief(e['qq_status']),brief(e['status']),brief(e['desktop_result']))
                if self.history_tree.exists(e['id']): self.history_tree.item(e['id'],values=values)
                else: self.history_tree.insert('',0,iid=e['id'],values=values)
            for iid in self.history_tree.get_children():
                if iid not in self.event_map:self.history_tree.delete(iid)
            self.show_event()
        except Exception:
            self.health.set('暂时无法读取后台状态，正在重试…')

    def show_event(self,event=None):
        ids=self.history_tree.selection()
        if not ids or ids[0] not in self.event_map:
            return
        data=self.event_map[ids[0]]
        lines=[]
        for label,prefix in (('QQ','qq_'),('微信','')):
            status=data[prefix+'status']
            if status:
                result=data[prefix+'error'] or STATUS_NAMES.get(status,status)
                receipt=data[prefix+'receipt']
                lines.append(label+'  ·  '+result+('  ·  消息编号 '+receipt if receipt else ''))
        if data['desktop_result']:
            lines.append('电脑  ·  '+STATUS_NAMES.get(data['desktop_result'],'—'))
        self.history_detail.set('\n'.join(lines))

    def selected(self):
        values=self.room_tree.selection()
        return values[0] if values else None

    def open_selected(self):
        if self.selected():open_room(self.selected())

    def remove_room(self):
        rid=self.selected()
        if not rid:return
        if len(self.rooms)==1:
            self.notice.set('至少保留一个直播间，若暂时不用，请暂停监测。');return
        self.rooms=[r for r in self.rooms if r['id']!=rid]
        self.refresh_rooms()
        self.notice.set('列表已修改，点击“保存设置”生效。')

    def add_room(self):
        dialog=tk.Toplevel(self.root); dialog.title('添加主播');dialog.geometry('540x220');dialog.transient(self.root)
        box=ttk.Frame(dialog,padding=20);box.pack(fill='both',expand=True)
        ttk.Label(box,text='直播间链接或房间号').pack(anchor='w')
        value=tk.StringVar();entry=ttk.Entry(box,textvariable=value,width=55);entry.pack(fill='x',pady=10);entry.focus_set()
        hint=tk.StringVar(value='会自动查询主播名称，并将短房间号转换为完整房间号。')
        ttk.Label(box,textvariable=hint,wraplength=490).pack(anchor='w')
        def finished(result):
            if not dialog.winfo_exists():return
            button.state(['!disabled'])
            if isinstance(result,Exception):hint.set('查询失败，请检查房间号和网络。');return
            if result['id'] not in {r['id'] for r in self.rooms}:
                self.rooms.append(result)
            self.refresh_rooms();dialog.destroy()
            self.notice.set('主播已加入列表，点击“保存设置”开始监测。' if not self.config['rooms']
                            else '主播已加入列表，点击“保存设置”生效。')
        def submit():
            try:rid=room_id(value.get())
            except ValueError as exc:hint.set(str(exc));return
            if len(self.rooms)>=30:hint.set('最多支持 30 个直播间。');return
            button.state(['disabled']);hint.set('正在查询 B 站直播间…')
            def work():
                try:result=BiliClient().resolve(rid)
                except Exception as exc:result=exc
                self.mailbox.put((finished,result))
            threading.Thread(target=work,daemon=True).start()
        button=ttk.Button(box,text='查询并添加',command=submit);button.pack(anchor='e',pady=10)
        entry.bind('<Return>',lambda e:submit())

    def open_log(self):
        file=self.home/'monitor.log'
        if file.exists():os.startfile(file)
        else:self.notice.set('后台开始工作后会生成运行日志。')


def main():
    set_app_identity()
    parser=argparse.ArgumentParser()
    parser.add_argument('--worker',action='store_true')
    parser.add_argument('--tray',action='store_true',help='Start the controller in the notification area')
    parser.add_argument('--watchdog',action='store_true')
    parser.add_argument('--watchdog-smoke',action='store_true')
    parser.add_argument('--fault-alert',choices=['stopped','recovering','stale','unreadable'])
    parser.add_argument('--fault-test',action='store_true')
    parser.add_argument('--fault-smoke',action='store_true')
    parser.add_argument('--data-dir',type=Path,default=BASE/'data')
    parser.add_argument('--max-seconds',type=int,default=0)
    parser.add_argument('--smoke',action='store_true')
    parser.add_argument('--diagnose',action='store_true')
    parser.add_argument('--desktop-event')
    parser.add_argument('--desktop-test',action='store_true')
    parser.add_argument('--desktop-smoke',action='store_true')
    args=parser.parse_args()
    args.data_dir = args.data_dir.resolve()
    if args.fault_alert or args.fault_test or args.fault_smoke:
        from desktop import show_fault_alert
        def restart():
            settings=Settings(args.data_dir)
            config=settings.load();config['enabled']=True;settings.save(config)
            if (args.data_dir/'exit.request').exists():
                subprocess.Popen(command('--tray','--data-dir',str(args.data_dir)),cwd=BASE)
                return
            start_worker(args.data_dir)
        show_fault_alert(args.data_dir,args.fault_alert or 'stopped',restart,
                         test=args.fault_test,smoke=args.fault_smoke)
        return
    if args.watchdog or args.watchdog_smoke:
        from watchdog import run_watchdog
        run_watchdog(args.data_dir,lambda home,kind:launch_fault(home,kind,smoke=args.watchdog_smoke),args.max_seconds)
        return
    if args.desktop_event or args.desktop_test or args.desktop_smoke:
        from desktop import show_alert
        show_alert(args.data_dir,args.desktop_event,test=args.desktop_test or args.desktop_smoke,smoke=args.desktop_smoke)
        return
    if args.diagnose:
        rooms=Settings(args.data_dir).load()['rooms']
        report={'room':BiliClient().poll(rooms[0]['id']) if rooms else None,
                'token_present':Vault(args.data_dir).path.exists()}
        atomic_json(args.data_dir/'diagnosis.json',report)
        if sys.stdout: print(json.dumps(report,ensure_ascii=False,indent=2))
        return
    if args.worker:
        if not args.max_seconds:
            try:
                start_watchdog(args.data_dir)
            except OSError:
                pass  # The monitor retries guardian startup; do not stop monitoring.
        run_worker(args.data_dir,args.max_seconds);return
    try:ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:pass
    root=tk.Tk()
    root.withdraw()
    app=App(root,args.data_dir,smoke=args.smoke,hidden=args.tray)
    if app.closing:
        return
    if args.smoke:
        root.update_idletasks()
        assert len(app.room_tree.get_children())==len(app.rooms)
        assert app.auto_open.get() is False
        import tempfile
        with tempfile.TemporaryDirectory(dir=args.data_dir) as temp:
            sample=Path(temp)/'提示音测试.wav'
            sample.write_bytes(tones.wav_bytes(tones.melody('classic')))
            assert len(tones.import_clip(sample))>44
        atomic_json(args.data_dir/'ui-smoke.json',{'ok':True,'rooms':len(app.rooms),'size':[root.winfo_reqwidth(),root.winfo_reqheight()]})
        app.close_panel();return
    root.mainloop()


if __name__=='__main__':
    main()
