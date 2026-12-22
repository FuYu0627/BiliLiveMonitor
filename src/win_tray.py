"""Notification area integration. Tk's Windows message pump owns this window."""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
from collections import deque
import hashlib
import os
from pathlib import Path
import time

ASSETS = Path(__file__).resolve().parent
WM_ICON = 0x8001
WM_SHOW = 0x8002
WM_LBUTTONUP, WM_RBUTTONUP = 0x202, 0x205
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 1, 2, 4
WNDPROC = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)


class WindowClass(c.Structure):
    _fields_ = [('style', w.UINT), ('proc', WNDPROC), ('cls_extra', c.c_int),
                ('wnd_extra', c.c_int), ('instance', w.HINSTANCE), ('icon', w.HICON),
                ('cursor', w.HANDLE), ('background', w.HBRUSH), ('menu', w.LPCWSTR),
                ('name', w.LPCWSTR)]


class NotifyIconData(c.Structure):
    _fields_ = [('size', w.DWORD), ('hwnd', w.HWND), ('uid', w.UINT),
                ('flags', w.UINT), ('message', w.UINT), ('icon', w.HICON),
                ('tip', w.WCHAR*128), ('state', w.DWORD), ('mask', w.DWORD),
                ('info', w.WCHAR*256), ('version', w.UINT), ('title', w.WCHAR*64),
                ('info_flags', w.DWORD), ('guid', c.c_byte*16), ('balloon_icon', w.HICON)]


def api(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.argtypes, fn.restype = args, result
    return fn


user = c.WinDLL('user32', use_last_error=True)
kernel = c.WinDLL('kernel32', use_last_error=True)
shell = c.WinDLL('shell32', use_last_error=True)
module = api(kernel, 'GetModuleHandleW', w.HMODULE, w.LPCWSTR)(None)
notify = api(shell, 'Shell_NotifyIconW', w.BOOL, w.DWORD, c.POINTER(NotifyIconData))
register = api(user, 'RegisterClassW', w.ATOM, c.POINTER(WindowClass))
unregister = api(user, 'UnregisterClassW', w.BOOL, w.LPCWSTR, w.HINSTANCE)
create_window = api(user, 'CreateWindowExW', w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR,
                    w.DWORD, c.c_int, c.c_int, c.c_int, c.c_int,
                    w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID)
destroy_window = api(user, 'DestroyWindow', w.BOOL, w.HWND)
default_proc = api(user, 'DefWindowProcW', c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
find_window = api(user, 'FindWindowW', w.HWND, w.LPCWSTR, w.LPCWSTR)
post = api(user, 'PostMessageW', w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
foreground = api(user, 'SetForegroundWindow', w.BOOL, w.HWND)
taskbar_created = api(user, 'RegisterWindowMessageW', w.UINT, w.LPCWSTR)('TaskbarCreated')
load_image = api(user, 'LoadImageW', w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT,
                 c.c_int, c.c_int, w.UINT)
destroy_icon = api(user, 'DestroyIcon', w.BOOL, w.HICON)
create_menu = api(user, 'CreatePopupMenu', w.HMENU)
append_menu = api(user, 'AppendMenuW', w.BOOL, w.HMENU, w.UINT, c.c_size_t, w.LPCWSTR)
destroy_menu = api(user, 'DestroyMenu', w.BOOL, w.HMENU)
track_menu = api(user, 'TrackPopupMenu', w.UINT, w.HMENU, w.UINT, c.c_int, c.c_int,
                 c.c_int, w.HWND, w.LPVOID)
cursor_pos = api(user, 'GetCursorPos', w.BOOL, c.POINTER(w.POINT))

def set_app_identity():
    # Prevent a packaged Tk window from inheriting the Python taskbar identity.
    api(shell,'SetCurrentProcessExplicitAppUserModelID',c.c_long,w.LPCWSTR)('BiliLiveMonitor.Desktop')


def set_window_icon(root, active=True):
    import tkinter as tk
    name = 'monitor' if active else 'paused'
    if getattr(root,'_monitor_icon',None)==name:
        return
    file = str(ASSETS/(name+'.ico'))
    try:
        root.iconbitmap(default=file)
        root.iconbitmap(file)
        root._monitor_icon = name
    except tk.TclError:
        pass


def class_name(home):
    path = os.path.normcase(str(Path(home).resolve()))
    return 'BiliLiveMonitor.Tray.' + hashlib.sha256(path.encode()).hexdigest()[:24]


def request_panel(home):
    # A fast second launch can beat creation of the first instance's window.
    name = class_name(home)
    for _ in range(30):
        hwnd = find_window(name, None)
        if hwnd and post(hwnd, WM_SHOW, 0, 0):
            return True
        time.sleep(.1)
    return False


class Tray:
    """Consume callbacks on the Tk timer, outside the native window procedure."""
    def __init__(self, home):
        self.actions = deque()
        self.items = []
        self.visible = False
        self.hwnd = None
        self.icons = {}
        self.name = class_name(home)
        self.proc = WNDPROC(self._dispatch)
        wc = WindowClass(proc=self.proc, instance=module, name=self.name)
        if not register(c.byref(wc)):
            raise c.WinError(c.get_last_error())
        try:
            # This invisible top-level window also receives Explorer restart broadcasts.
            self.hwnd = create_window(0, self.name, '', 0, 0, 0, 0, 0, None, None, module, None)
            if not self.hwnd:
                raise c.WinError(c.get_last_error())
            wpx, hpx = user.GetSystemMetrics(49), user.GetSystemMetrics(50)
            for name in ('monitor', 'paused'):
                icon = load_image(None, str(ASSETS/(name+'.ico')), 1, wpx, hpx, 0x10)
                if not icon:
                    raise c.WinError(c.get_last_error())
                self.icons[name] = icon
            self.data = NotifyIconData(size=c.sizeof(NotifyIconData), hwnd=self.hwnd, uid=1,
                                       flags=NIF_MESSAGE | NIF_ICON | NIF_TIP, message=WM_ICON)
        except Exception:
            self.close()
            raise

    def update(self, tip, active, items):
        self.items = items
        icon = self.icons['monitor' if active else 'paused']
        if self.visible and self.data.tip == tip and self.data.icon == icon:
            return
        self.data.tip, self.data.icon = tip[:127], icon
        if self.visible and notify(NIM_MODIFY, c.byref(self.data)):
            return
        self.visible = bool(notify(NIM_ADD, c.byref(self.data)) or
                            notify(NIM_MODIFY, c.byref(self.data)))

    def _dispatch(self, hwnd, msg, wp, lp):
        if msg == WM_SHOW or (msg == WM_ICON and lp == WM_LBUTTONUP):
            self.actions.append('show')
        elif msg == WM_ICON and lp == WM_RBUTTONUP:
            self._popup(hwnd)
        elif msg == taskbar_created:
            # The next timer tick re-adds the icon, retrying if the shell isn't ready.
            self.visible = False
        elif msg == 0x10:  # Only the controller may destroy this helper window.
            return 0
        else:
            return default_proc(hwnd, msg, wp, lp)
        return 0

    def _popup(self, hwnd):
        menu = create_menu()
        if not menu:
            return
        try:
            for i, (key, label) in enumerate(self.items, 1):
                append_menu(menu, 0x800 if not label else 0 if key else 1, i, label)
            pos = w.POINT()
            cursor_pos(c.byref(pos))
            foreground(hwnd)
            # TPM_RETURNCMD | TPM_NONOTIFY | TPM_RIGHTBUTTON
            index = track_menu(menu, 0x182, pos.x, pos.y, 0, hwnd, None)
            post(hwnd, 0, 0, 0)
            if 1 <= index <= len(self.items):
                self.actions.append(self.items[index-1][0])
        finally:
            destroy_menu(menu)

    def close(self):
        if self.hwnd:
            if self.visible:
                notify(NIM_DELETE, c.byref(self.data))
            self.visible = False
            destroy_window(self.hwnd)
            self.hwnd = None
        for icon in self.icons.values():
            destroy_icon(icon)
        self.icons.clear()
        unregister(self.name, module)

