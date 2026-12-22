"""Independent local watchdog: no network, secrets, or push quota."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import time

from core import FileLock, atomic_json, load_json, monitoring_enabled

FAULT_TEXT = {
    'stopped': ('后台监测已停止', '监测进程已经退出，可能漏掉新的开播提醒。'),
    'recovering': ('后台监测发生异常', '程序正在尝试自动恢复，这段时间可能漏掉开播提醒。'),
    'stale': ('暂时无法确认监测正常', '监测状态超过 30 秒没有更新，可能卡住或无法写入状态文件。'),
    'unreadable': ('无法读取监测状态', '连续无法读取本机设置或状态，请打开控制面板检查。'),
}


def process_alive(pid):
    """Return None if access is denied; never mistake denied access for a dead PID."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE only
    if not handle:
        return False if ctypes.get_last_error() == 87 else None
    try:
        result = kernel.WaitForSingleObject(handle, 0)
        return True if result == 258 else False if result == 0 else None
    finally:
        kernel.CloseHandle(handle)


def fault_kind(status, now, alive=process_alive):
    if not isinstance(status, dict):
        return 'unreadable'
    heartbeat = status.get('heartbeat', 0)
    if not isinstance(heartbeat, (float, int)):
        return 'unreadable'
    pid = status.get('pid')
    if pid and alive(pid) is False:
        return 'stopped'
    if not heartbeat or now-heartbeat > 30 or heartbeat-now > 30:
        return 'stale'
    if status.get('recovering'):
        return 'recovering'
    return '' if status.get('running') else 'stopped'


class FaultGate:
    """Startup grace, two-sample confirmation, one alert until stable recovery."""
    def __init__(self, born):
        self.ready_at = born+15
        self.bad_since = None
        self.good_since = None
        self.alerted = False

    def observe(self, kind, now):
        if not kind:
            self.bad_since = None
            if self.good_since is None:
                self.good_since = now
            if now-self.good_since >= 10:
                self.alerted = False
            return False
        self.good_since = None
        if now < self.ready_at:
            return False
        if self.bad_since is None:
            self.bad_since = now
        return not self.alerted and now-self.bad_since >= 3


def run_watchdog(home, launch_alert, max_seconds=0):
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    lock = FileLock(home/'watchdog.lock')
    if not lock.acquire():
        return
    log = logging.getLogger('watchdog')
    log.setLevel(logging.INFO)
    handler = None
    born = time.monotonic()
    gate = FaultGate(born)
    alert_process = None
    last_launch = float('-inf')
    last_warning = float('-inf')
    try:
        try:
            handler = RotatingFileHandler(home/'watchdog.log', maxBytes=200_000, backupCount=1, encoding='utf-8')
            handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
            log.addHandler(handler)
        except OSError:
            pass  # Disk trouble must not disable the independent warning window.
        log.info('独立异常守护已启动 pid=%s', os.getpid())
        while not max_seconds or time.monotonic()-born < max_seconds:
            now = time.monotonic()
            try:
                config = load_json(home/'config.json')
                if not isinstance(config, dict) or 'enabled' not in config:
                    raise ValueError('Missing settings')
                if not monitoring_enabled(home, config):
                    log.info('用户已停止监测，守护正常退出，不弹异常提示。')
                    return
                kind = fault_kind(load_json(home/'status.json', {}), time.time())
            except (OSError, ValueError, TypeError):
                kind = 'unreadable'
            if alert_process is not None:
                result = alert_process.poll()
                if result is not None:
                    if result != 0:
                        gate.alerted = False
                    alert_process = None
            if gate.observe(kind, now) and now-last_launch >= 30:
                last_launch = now
                try:
                    alert_process = launch_alert(home, kind)
                    gate.alerted = True
                    log.warning('已请求电脑异常提示 kind=%s', kind)
                except OSError as exc:
                    log.error('异常提示启动失败 type=%s', type(exc).__name__)
            try:
                atomic_json(home/'watchdog-status.json', {
                    'running':True, 'pid':os.getpid(), 'heartbeat':time.time(),
                    'fault':kind, 'alerted':gate.alerted})
            except OSError as exc:
                if now-last_warning >= 60:
                    log.warning('守护状态写入失败，仍继续检查 type=%s',type(exc).__name__)
                    last_warning = now
            time.sleep(3)
    finally:
        try:
            atomic_json(home/'watchdog-status.json', {'running':False,'pid':os.getpid(),'heartbeat':time.time()})
        except OSError:
            pass
        lock.close()
        if handler is not None:
            log.removeHandler(handler)
            handler.close()
