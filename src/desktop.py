"""Visible local alert in a separate process; no network or push quota."""
from __future__ import annotations

import ctypes
from pathlib import Path
import threading
import time
import tkinter as tk
from win_tray import set_window_icon

from core import FileLock, Settings, Store, atomic_json, load_json, monitoring_enabled, open_room, room_id, time_text
from tones import play_sound


def show_alert(home, event_id=None, test=False, smoke=False):
    home=Path(home)
    config=Settings(home).load()
    if test:
        room=config['rooms'][0] if config['rooms'] else {'id':None,'name':'示例主播'}
        payload={'room_id':room['id'],'name':room['name'],'observed_at':time.time()}
    else:
        payload=Store(home).event_payload(event_id)
        if not payload or payload.get('test'):
            return
    rid=room_id(payload['room_id']) if payload['room_id'] is not None else None
    name=str(payload.get('name') or rid)[:80]
    try:ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:pass
    root=tk.Tk()
    set_window_icon(root)
    if smoke:root.withdraw()
    simulation=payload.get('simulation',False)
    title='模拟开播测试 · '+name if simulation else ('电脑提示测试' if test else f'{name} 开播了')
    root.title(title+' · B站开播提醒')
    root.configure(bg='#102126')
    root.attributes('-topmost',True)
    root.resizable(False,False)
    shell=tk.Frame(root,bg='#102126',padx=34,pady=28)
    shell.pack(fill='both',expand=True)
    accent='#9ee8b2'
    heading='模拟开播测试' if simulation else ('电脑提示测试' if test else '●  你关注的主播开播了')
    tk.Label(shell,text=heading,bg='#102126',fg=accent,
             font=('Microsoft YaHei UI',12,'bold')).pack(anchor='w')
    tk.Label(shell,text=name,bg='#102126',fg='#ffffff',font=('Microsoft YaHei UI',27,'bold'),
             wraplength=530,justify='left').pack(anchor='w',pady=(16,6))
    subtitle='仅用于测试提醒，主播实际状态不变' if simulation else ('这就是开播时的电脑提醒效果' if test else '现在可以进入直播间了')
    tk.Label(shell,text=subtitle,
             bg='#102126',fg='#ffffff',font=('Microsoft YaHei UI',16)).pack(anchor='w')
    detail=('仅测试电脑提示，不发送 QQ 或微信消息。' if test else
            f'检测时间 {time_text(payload["observed_at"])} · 房间 {rid}')
    tk.Label(shell,text=detail,bg='#102126',fg='#c0d0d4',font=('Microsoft YaHei UI',10),
             wraplength=530,justify='left').pack(anchor='w',pady=(14,24))
    row=tk.Frame(shell,bg='#102126');row.pack(fill='x')
    def visit():
        open_room(rid)
        root.destroy()
    primary=tk.Button(row,text='打开直播间',command=visit,bg=accent,fg='#102126',
                      activebackground='#c5f5d2',relief='flat',borderwidth=0,cursor='hand2',
                      padx=22,pady=10,font=('Microsoft YaHei UI',11,'bold'))
    if rid:
        primary.pack(side='left')
    tk.Button(row,text='知道了',command=root.destroy,bg='#28414a',fg='#ffffff',
              activebackground='#395864',activeforeground='#ffffff',relief='flat',borderwidth=0,
              cursor='hand2',padx=22,pady=10,font=('Microsoft YaHei UI',11)).pack(side='left',padx=12)
    root.bind('<Escape>',lambda event:root.destroy())
    root.update_idletasks()
    width=max(600,root.winfo_reqwidth());height=root.winfo_reqheight()
    left=max(0,(root.winfo_screenwidth()-width)//2)
    top=max(0,(root.winfo_screenheight()-height)//2)
    root.geometry(f'{width}x{height}+{left}+{top}')
    if smoke:
        atomic_json(home/'desktop-smoke.json',{'ok':True,'topmost':bool(root.attributes('-topmost')),
                    'room_id':rid,'test':test,'size':[width,height],'sound_enabled':config['desktop_sound']})
        root.destroy()
        return
    if simulation:
        root.update()
        if root.winfo_viewable() and root.attributes('-topmost'):
            Store(home).finish_desktop(event_id,'displayed')
    if config['desktop_sound']:
        threading.Thread(target=play_sound,args=(home,config),daemon=True).start()
    root.lift()
    root.mainloop()


def show_fault_alert(home, kind, restart, test=False, smoke=False):
    """Independent of the monitor and database; keep visible until acknowledged."""
    from watchdog import FAULT_TEXT, fault_kind
    home = Path(home)
    lock = FileLock(home/('fault-preview.lock' if test or smoke else 'fault-alert.lock'))
    if not lock.acquire():
        return
    root = None
    try:
        try:
            config = load_json(home/'config.json', {})
        except (OSError, ValueError):
            config = {}
        title, explanation = FAULT_TEXT.get(kind, FAULT_TEXT['unreadable'])
        try: ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception: pass
        root = tk.Tk()
        set_window_icon(root)
        if smoke: root.withdraw()
        root.title(('异常提醒测试' if test else '监测异常警告')+' · B站开播提醒')
        root.configure(bg='#321b20')
        root.attributes('-topmost', True)
        root.resizable(False, False)
        box = tk.Frame(root, bg='#321b20', padx=32, pady=26)
        box.pack(fill='both', expand=True)
        tk.Label(box, text='异常提醒预览 · 监测不会被停止' if test else '⚠  请留意：开播提醒可能中断',
                 bg='#321b20', fg='#ffc4a6', font=('Microsoft YaHei UI',12,'bold')).pack(anchor='w')
        tk.Label(box, text=title, bg='#321b20', fg='white', font=('Microsoft YaHei UI',25,'bold'),
                 wraplength=570, justify='left').pack(anchor='w',pady=(18,12))
        tk.Label(box, text=explanation, bg='#321b20', fg='#ffe1d4', font=('Microsoft YaHei UI',12),
                 wraplength=570, justify='left').pack(anchor='w')
        current = tk.StringVar(value='此窗口为测试；当前监测没有被中断。' if test else '正在核对当前状态…')
        tk.Label(box, textvariable=current, bg='#321b20', fg='#ffd0a8', font=('Microsoft YaHei UI',11),
                 wraplength=570, justify='left').pack(anchor='w',pady=(18,8))
        tk.Label(box, text=f'发现时间 {time_text()} · 仅电脑提醒，不占微信额度',
                 bg='#321b20', fg='#cfb8b8',font=('Microsoft YaHei UI',10)).pack(anchor='w',pady=(0,20))
        row = tk.Frame(box,bg='#321b20');row.pack(fill='x')
        def recover():
            try:
                restart()
                current.set('已请求恢复监测，正在等待后台重新就绪…')
            except Exception:
                current.set('恢复未成功，请打开 B站开播提醒控制面板检查。')
        if not test:
            tk.Button(row,text='恢复后台监测',command=recover,bg='#ffc4a6',fg='#321b20',
                      relief='flat',borderwidth=0,padx=20,pady=10,
                      font=('Microsoft YaHei UI',11,'bold')).pack(side='left',padx=(0,12))
        tk.Button(row,text='知道了，关闭提示',command=root.destroy,bg='#62414a',fg='white',
                  relief='flat',borderwidth=0,padx=20,pady=10,
                  font=('Microsoft YaHei UI',11)).pack(side='left')
        def refresh():
            if not test:
                try:
                    latest_config=load_json(home/'config.json',{})
                    if not monitoring_enabled(home, latest_config):
                        current.set('当前：已由用户主动停止监测。')
                    else:
                        latest=fault_kind(load_json(home/'status.json',{}),time.time())
                        current.set('当前：已恢复正常监测，可以关闭此提示。' if not latest else
                                    '当前：'+FAULT_TEXT[latest][0])
                except (OSError,ValueError,TypeError):
                    current.set('当前：仍无法读取监测状态。')
            root.after(2000,refresh)
        root.update_idletasks()
        width=max(650,root.winfo_reqwidth());height=root.winfo_reqheight()
        root.geometry(f'{width}x{height}+{max(0,(root.winfo_screenwidth()-width)//2)}+{max(0,(root.winfo_screenheight()-height)//2)}')
        if smoke:
            atomic_json(home/'fault-smoke.json',{'ok':True,'topmost':bool(root.attributes('-topmost')),
                        'kind':kind,'size':[width,height],'test':test})
            root.destroy();root=None
            return
        if config.get('desktop_sound',True):
            threading.Thread(target=play_sound,args=(home,config),daemon=True).start()
        root.lift()
        refresh()
        root.mainloop()
    except Exception:
        if smoke:
            raise
        # If Tk cannot initialize, still provide a native, topmost error dialog.
        ctypes.windll.user32.MessageBoxW(None,
            '监测状态异常，可能漏掉开播提醒。请打开 B站开播提醒，检查监测状态。',
            '异常提醒测试' if test else 'B站监测异常',0x00000010|0x00040000|0x00010000)
    finally:
        if root is not None:
            try: root.destroy()
            except tk.TclError: pass
        lock.close()
