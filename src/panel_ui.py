"""Tk views for the monitor, notifications and delivery history."""
import tkinter as tk
from tkinter import ttk, messagebox
import webbrowser
import tones
from qmsg import HOME as QMSG_HOME

BG, WHITE, INK, MUTED, LINE = '#f3f5f8','#ffffff','#192436','#52657a','#dde4ec'
PINK, PINK_DARK, GREEN = '#d52966','#b61e52','#147251'
FONT = 'Microsoft YaHei UI'


def label(parent, text='', size=10, bold=False, color=INK, variable=None, **kwargs):
    return tk.Label(parent, text=text, textvariable=variable, font=(FONT,size,'bold' if bold else 'normal'),
                    fg=color, bg=parent.cget('bg'),bd=0,anchor='w',justify='left', **kwargs)


def button(parent,text,command,kind='Soft'):
    return ttk.Button(parent,text=text,command=command,style=kind+'.TButton',cursor='hand2')


def check(parent,text,variable,command=None):
    return ttk.Checkbutton(parent,text='  '+text,variable=variable,command=command,cursor='hand2',style='Toggle.TCheckbutton')


def row(parent):
    return tk.Frame(parent,bg=parent.cget('bg'))


def card(parent):
    edge=tk.Frame(parent,bg=LINE,padx=1,pady=1)
    edge.pack(fill='x',pady=(0,12))
    inside=tk.Frame(edge,bg=WHITE,padx=18,pady=15)
    inside.pack(fill='x')
    return inside


def scroll_page(tabs,title):
    shell=tk.Frame(tabs,bg=BG)
    tabs.add(shell,text=title)
    canvas=tk.Canvas(shell,bg=BG,highlightthickness=0,bd=0,yscrollincrement=10)
    scroll=ttk.Scrollbar(shell,orient='vertical',command=canvas.yview)
    def range_changed(first,last):
        scroll.set(first,last)
        if float(last)-float(first)<.99999:
            if not scroll.winfo_manager():
                scroll.pack(side='right',fill='y',before=canvas)
        elif scroll.winfo_manager():
            scroll.pack_forget()
    canvas.configure(yscrollcommand=range_changed)
    canvas.pack(side='left',fill='both',expand=True)
    page=tk.Frame(canvas,bg=BG)
    item=canvas.create_window((0,0),window=page,anchor='nw')
    page.bind('<Configure>',lambda e:canvas.configure(scrollregion=canvas.bbox('all')))
    canvas.bind('<Configure>',lambda e:canvas.itemconfigure(item,width=e.width))
    return page,canvas


def setup_styles(root):
    style=ttk.Style(root)
    style.theme_use('clam')
    style.configure('.',font=(FONT,10),foreground=INK,background=WHITE)
    style.configure('TCheckbutton',background=WHITE,foreground=INK,padding=(0,3))
    style.map('TCheckbutton',background=[('active',WHITE)])
    def switch(on):
        r=max(9,round(root.winfo_fpixels('1i')*.09))
        image=tk.PhotoImage(master=root,width=4*r,height=2*r)
        for y in range(2*r):
            line=[]
            for x in range(4*r):
                u,v=x+.5,y+.5-r
                rail=(u-min(3*r,max(r,u)))**2+v*v<=r*r
                knob=(u-(3*r if on else r))**2+v*v<=(r-2)**2
                line.append((GREEN if on else '#9aaabc') if rail and not knob else WHITE)
            image.put('{'+' '.join(line)+'}',to=(0,y))
        return image
    root.switch_images=(switch(False),switch(True))
    off,on=root.switch_images
    style.element_create('Toggle.indicator','image',off,('selected',on),sticky='w')
    style.layout('Toggle.TCheckbutton',[('Checkbutton.padding',{'sticky':'nswe','children':[
        ('Toggle.indicator',{'side':'left','sticky':'w'}),
        ('Checkbutton.focus',{'side':'left','sticky':'w','children':[('Checkbutton.label',{'sticky':'nswe'})]})]})])
    for key,base,hover,fg,border in [('Primary',PINK,PINK_DARK,WHITE,PINK),('Soft',WHITE,'#edf2f8',INK,'#cdd7e2'),
                                    ('Dark','#27374c','#3a5067',WHITE,'#27374c'),('Link',WHITE,'#f7f9fb',PINK,WHITE)]:
        sty=key+'.TButton'
        style.configure(sty,background=base,foreground=fg,bordercolor=border,lightcolor=base,darkcolor=base,
                        focusthickness=0,relief='flat',padding=(12,6),width=0)
        for attr in ['background','lightcolor','darkcolor']:
            style.map(sty,**{attr:[('disabled','#edf1f6'),('active',hover)]})
        style.map(sty,foreground=[('disabled',MUTED)],bordercolor=[('active',hover)])
    for name in ('TEntry','TSpinbox','TCombobox'):
        style.configure(name,padding=5,fieldbackground=WHITE,bordercolor='#c8d3df',lightcolor=WHITE,darkcolor=WHITE)
        style.map(name,bordercolor=[('focus',PINK)])
    style.map('TCombobox',fieldbackground=[('readonly',WHITE)],foreground=[('readonly',INK)],
              selectbackground=[('readonly',WHITE)],selectforeground=[('readonly',INK)])
    style.configure('Treeview',font=(FONT,10),rowheight=max(36,round(root.winfo_fpixels('1i')*.35)),
                    background=WHITE,fieldbackground=WHITE,foreground=INK,borderwidth=0,bordercolor=WHITE)
    style.map('Treeview',background=[('selected','#fce8f0')],foreground=[('selected','#8c1d46')])
    style.configure('Treeview.Heading',background='#eef2f7',foreground=MUTED,relief='flat',borderwidth=0,
                    padding=(8,8),font=(FONT,9,'bold'))
    style.map('Treeview.Heading',background=[('active','#e7edf5')])
    style.configure('Vertical.TScrollbar',arrowsize=12,background='#c0cbd8',troughcolor=BG,
                    bordercolor=BG,arrowcolor=MUTED)
    style.configure('Pages.TNotebook',background=BG,borderwidth=0,tabmargins=0)
    style.layout('Pages.TNotebook',[('Notebook.padding',{'sticky':'nswe'})])
    style.layout('Pages.TNotebook.Tab',[])


def build(panel):
    p=panel
    root=p.root
    root.title('B站开播提醒')
    width=min(max(920,round(root.winfo_fpixels('1i')*8.8)),root.winfo_screenwidth()-36)
    height=min(max(750,round(root.winfo_fpixels('1i')*7.35)),root.winfo_screenheight()-110)
    left=(root.winfo_screenwidth()-width)//2
    top=max(0,(root.winfo_screenheight()-height-70)//2)
    root.geometry(f'{width}x{height}+{left}+{top}')
    root.minsize(min(width,790),min(height,520))
    root.configure(bg=BG)
    setup_styles(root)
    p.interval=tk.StringVar(value=str(p.config['interval']))
    p.daily_limit=tk.StringVar(value=str(p.config['daily_limit']))
    for key in ('auto_open','notify_existing','wechat_notify','qq_notify','desktop_notify','desktop_sound'):
        setattr(p,key,tk.BooleanVar(value=p.config[key]))
    p.startup=tk.BooleanVar(value=False)
    p.notice=tk.StringVar(value='点 × 隐藏到托盘，单击托盘图标可重新打开。')
    topbox=tk.Frame(root,bg=WHITE,padx=24)
    topbox.pack(fill='x')
    header=row(topbox)
    header.pack(fill='x',pady=(18,12))
    logo=tk.Canvas(header,width=42,height=42,highlightthickness=0,bg=WHITE)
    logo.pack(side='left',padx=(0,12))
    for x,y in [(11,11),(31,11),(11,31),(31,31)]:
        logo.create_oval(x-10,y-10,x+10,y+10,fill='#e63676',outline='')
    for rect in [(10,1,32,41),(1,10,41,32)]:
        logo.create_rectangle(*rect,fill='#e63676',outline='')
    for x,h in ((12,5),(21,11),(30,7)):
        logo.create_line(x,21-h,x,21+h,fill=WHITE,width=5,capstyle='round')
    p.toggle_button=button(header,'暂停监测',p.toggle_or_retry,'Dark')
    p.toggle_button.pack(side='right')
    head=row(header)
    head.pack(side='left',fill='x',expand=True)
    label(head,'B站开播提醒',16,True).pack(anchor='w')
    p.health=tk.StringVar(value='正在读取监测状态…')
    p.health_label=label(head,variable=p.health,size=9,color=GREEN,wraplength=width-250)
    p.health_label.pack(anchor='w',pady=(3,0))
    head.bind('<Configure>',lambda e:p.health_label.configure(wraplength=max(300,e.width-12)))
    nav=row(topbox)
    nav.pack(fill='x')
    tk.Frame(root,bg=LINE,height=1).pack(fill='x')
    footer=tk.Frame(root,bg=WHITE,padx=24,pady=12)
    footer.pack(side='bottom',fill='x')
    tk.Frame(root,bg=LINE,height=1).pack(side='bottom',fill='x')
    button(footer,'保存设置',p.save_settings,'Primary').pack(side='right')
    button(footer,'隐藏到托盘',p.close_panel).pack(side='right',padx=10)
    p.footer_text=label(footer,variable=p.notice,size=9,color=MUTED,wraplength=width-320)
    p.footer_text.pack(side='left',fill='x',expand=True)
    footer.bind('<Configure>',lambda e:p.footer_text.configure(wraplength=max(240,e.width-285)))
    p.tabs=tabs=ttk.Notebook(root,style='Pages.TNotebook',takefocus=False)
    tabs.pack(fill='both',expand=True,padx=23,pady=(16,4))
    main,p.canvas=scroll_page(tabs,'直播间')
    history=tk.Frame(tabs,bg=WHITE,padx=18,pady=14)
    tabs.add(history,text='推送记录')
    alerts,p.alert_canvas=scroll_page(tabs,'提醒设置')
    p.pages={0:p.canvas,2:p.alert_canvas}
    sections={}
    for index,title in ((0,'直播间'),(2,'提醒设置'),(1,'推送记录')):
        wrap=row(nav)
        wrap.pack(side='left',padx=(0,30))
        nav_btn=tk.Button(wrap,text=title,command=lambda i=index:tabs.select(i),cursor='hand2',
                          font=(FONT,11,'bold'),bg=WHITE,activebackground=WHITE,activeforeground=PINK,
                          bd=0,relief='flat',padx=2,pady=8,highlightthickness=0)
        nav_btn.pack()
        bar=tk.Frame(wrap,height=3)
        bar.pack(fill='x')
        sections[index]=(nav_btn,bar)
    def show_tab(event=None):
        selected=tabs.index('current')
        for index,(nav_btn,bar) in sections.items():
            nav_btn.configure(fg=PINK if selected==index else MUTED)
            bar.configure(bg=PINK if selected==index else WHITE)
    tabs.bind('<<NotebookTabChanged>>',show_tab)
    show_tab()
    build_rooms(p,main)
    build_alerts(p,alerts)
    build_history(p,history)
    p.bind_wheel(root)


def build_rooms(p,parent):
    rooms=card(parent)
    toolbar=row(rooms)
    toolbar.pack(fill='x',pady=(0,12))
    label(toolbar,'监测列表',12,True).pack(side='left')
    p.summary=tk.StringVar()
    label(toolbar,variable=p.summary,size=9,color=MUTED).pack(side='left',padx=13)
    button(toolbar,'＋ 添加主播',p.add_room,'Primary').pack(side='right')
    button(toolbar,'打开直播间',p.open_selected).pack(side='right',padx=8)
    button(toolbar,'移除',p.remove_room).pack(side='right')
    room_box=row(rooms)
    room_box.pack(fill='x')
    tree=p.room_tree=ttk.Treeview(room_box,columns=('name','id','live','checked'),show='headings',height=5,selectmode='browse')
    for col,title,width in [('name','主播',210),('id','房间号',125),('live','直播状态',140),('checked','最近检查（北京时间）',200)]:
        tree.heading(col,text=title,anchor='w')
        tree.column(col,width=width,anchor='w')
    p.add_scrollbar(room_box,tree)
    tree.tag_configure('live',foreground=GREEN,font=(FONT,10,'bold'))
    tree.tag_configure('error',foreground='#a24915')
    tree.bind('<Double-1>',lambda e:p.open_selected() if tree.identify_row(e.y) else None)
    tree.bind('<Return>',lambda e:p.open_selected())
    options=card(parent)
    line=row(options)
    line.pack(fill='x',pady=(0,9))
    label(line,'监测选项',12,True).pack(side='left')
    check(line,'登录 Windows 后自动启动到托盘',p.startup,p.change_startup).pack(side='right')
    timing=row(options)
    timing.pack(fill='x',pady=(1,8))
    label(timing,'检查间隔').pack(side='left')
    p.interval_input=ttk.Spinbox(timing,from_=5,to=300,textvariable=p.interval,width=5)
    p.interval_input.pack(side='left',padx=10)
    label(timing,'秒',color=MUTED).pack(side='left')
    label(timing,'建议 10 秒',size=9,color=MUTED).pack(side='left',padx=14)
    check(options,'开播时自动打开直播间',p.auto_open).pack(anchor='w')
    check(options,'首次加入监测时，主播已经开播也提醒一次',p.notify_existing).pack(anchor='w',pady=(3,0))
    def fit_rooms(event):
        row_height=int(ttk.Style(p.root).lookup('Treeview','rowheight'))
        room_rows=(event.height-options.master.winfo_reqheight()-toolbar.winfo_reqheight()-108)//row_height
        rows=max(4,min(30,room_rows))
        if int(tree['height'])!=rows:
            tree.configure(height=rows)
    p.canvas.bind('<Configure>',fit_rooms,add='+')


def build_alerts(p,parent):
    p.qq_token,p.token=tk.StringVar(),tk.StringVar()
    p.qq_ready,p.token_ready=tk.StringVar(),tk.StringVar()
    p.qq_feedback,p.wx_feedback=tk.StringVar(),tk.StringVar()
    p.update_key_labels()
    def channel(title,service,variable,channel_key):
        box=card(parent)
        titlebar=row(box)
        titlebar.pack(fill='x')
        label(titlebar,title,12,True).pack(side='left')
        label(titlebar,service,9,color=MUTED).pack(side='left',padx=12)
        check(titlebar,'开启提醒',variable,lambda:p.change_channel(channel_key)).pack(side='right')
        return box
    def credentials(box,title,var,url,link):
        line=row(box)
        line.pack(fill='x',pady=(10,5))
        label(line,title,width=9).pack(side='left')
        button(line,link,lambda:webbrowser.open(url)).pack(side='right',padx=(10,0))
        if url==QMSG_HOME:
            button(line,'配置步骤',lambda:messagebox.showinfo('QQ 私聊提醒',
                '1. 点击“打开 Qmsg酱”，用 QQ 登录控制台。\n\n'
                '2. 用 QQ 扫描控制台里的二维码，添加指定机器人为好友。'
                '按官网提示，将控制台中的 API Key 私聊发给这个机器人完成绑定。\n\n'
                '3. 回到本页粘贴同一把 API Key，点击“测试 QQ”。密钥会加密保存在本机。\n\n'
                '4. 确认 QQ 收到测试消息后，打开 QQ 区域的“开启提醒”。\n\n'
                '不要把密钥发到群里或贴进聊天截图。QQ 通知不含网址和房间号。',parent=p.root),'Link').pack(side='right')
        entry=ttk.Entry(line,textvariable=var,show='●',width=24)
        entry.pack(side='left',fill='x',expand=True)
        return entry
    def actions(box,caption,command,result):
        line=row(box)
        line.pack(fill='x',pady=(9,0))
        test=button(line,caption,command,'Dark')
        test.pack(side='left')
        hint=label(line,variable=result,size=9,color=MUTED,wraplength=570)
        hint.pack(side='left',fill='x',expand=True,padx=(12,0))
        line.bind('<Configure>',lambda e:hint.configure(wraplength=max(210,e.width-test.winfo_reqwidth()-20)))
        return test
    box=card(parent)
    line=row(box)
    line.pack(fill='x')
    label(line,'模拟开播',12,True).pack(side='left',padx=(0,18))
    p.sim_button=button(line,'一键测试',p.simulate_live,'Primary')
    p.sim_button.pack(side='right',padx=(16,0))
    p.sim_room=ttk.Combobox(line,state='readonly',font=(FONT,10),width=24)
    p.sim_room.pack(side='left',fill='x',expand=True)
    info=row(box)
    info.pack(fill='x',pady=(9,0))
    button(info,'提示音设置 ↓',lambda:p.alert_canvas.yview_moveto(1),'Link').pack(side='right')
    details=row(info)
    details.pack(side='left',fill='x',expand=True)
    p.sim_feedback=tk.StringVar()
    p.describe_simulation()
    results=label(details,variable=p.sim_feedback,size=10,bold=True,color=INK,wraplength=550)
    results.pack(anchor='w')
    details.bind('<Configure>',lambda e:results.configure(wraplength=max(250,e.width-5)))
    label(details,'只测试已开启的渠道。QQ 和微信每发送一条各占 1 次额度。',size=9,color=MUTED).pack(anchor='w',pady=(5,0))
    box=channel('QQ 私聊','Qmsg酱 3.0',p.qq_notify,'qq')
    p.qq_input=credentials(box,'API Key',p.qq_token,QMSG_HOME,'打开 Qmsg酱')
    label(box,variable=p.qq_ready,size=9,color=GREEN).pack(anchor='w')
    p.qq_test_button=actions(box,'测试 QQ',p.test_qq,p.qq_feedback)
    p.qq_feedback.set('测试会保存输入的密钥，只向绑定的 QQ 发送一条消息。')
    box=channel('微信服务号','Server酱 Turbo',p.wechat_notify,'wechat')
    p.token_input=credentials(box,'SendKey',p.token,'https://sct.ftqq.com/sendkey','获取 SendKey')
    label(box,variable=p.token_ready,size=9,color=GREEN).pack(anchor='w')
    quota=row(box)
    quota.pack(fill='x',pady=(8,0))
    label(quota,'每日上限',width=9).pack(side='left')
    ttk.Spinbox(quota,from_=1,to=1000,textvariable=p.daily_limit,width=5).pack(side='left')
    p.wx_usage=tk.StringVar(value='免费版每天 5 次，测试也会计入。')
    label(quota,variable=p.wx_usage,size=9,color=MUTED).pack(side='left',padx=12)
    p.test_button=actions(box,'测试微信',p.test_push,p.wx_feedback)
    p.wx_feedback.set('测试会使用 1 次微信额度，不发送 QQ 消息。')
    box=channel('电脑置顶提醒','本机弹窗',p.desktop_notify,'desktop')
    line=row(box)
    line.pack(fill='x',pady=(13,0))
    check(line,'播放提示音',p.desktop_sound,p.change_sound).pack(side='left',padx=(0,16))
    p.tone_box=ttk.Combobox(line,state='readonly',values=list(tones.TONES.values()),font=(FONT,10),width=12)
    p.tone_box.pack(side='left')
    p.tone_box.bind('<<ComboboxSelected>>',lambda event:p.save_tone())
    label(line,'音量',color=MUTED).pack(side='left',padx=(16,7))
    p.volume_box=ttk.Combobox(line,state='readonly',values=[str(i)+'%' for i in range(10,101,10)],font=(FONT,10),width=6)
    p.volume_box.pack(side='left')
    p.volume_box.bind('<<ComboboxSelected>>',lambda event:p.save_tone())
    button(line,'导入音频',p.pick_tone).pack(side='right')
    p.preview_button=button(line,'试听',p.preview_tone)
    p.preview_button.pack(side='right',padx=(6,8))
    p.tone_info=tk.StringVar()
    p.sync_tone()
    label(box,variable=p.tone_info,size=9,color=MUTED).pack(anchor='w',pady=(7,12))
    tk.Frame(box,bg=LINE,height=1).pack(fill='x')
    line=row(box)
    line.pack(fill='x',pady=(12,0))
    button(line,'测试电脑弹窗',p.test_desktop,'Dark').pack(side='left')
    button(line,'预览异常警告',p.test_fault).pack(side='right')


def build_history(p,parent):
    line=row(parent)
    line.pack(fill='x',pady=(0,12))
    label(line,'最近记录',12,True).pack(side='left')
    button(line,'打开运行日志',p.open_log).pack(side='right')
    p.history_detail=tk.StringVar(value='选择记录，查看各渠道的发送结果。')
    detail=label(parent,variable=p.history_detail,size=9,color=MUTED,wraplength=700)
    detail.pack(side='bottom',fill='x',pady=(12,2))
    parent.bind('<Configure>',lambda e:detail.configure(wraplength=max(260,e.width-45)))
    box=row(parent)
    box.pack(fill='both',expand=True)
    tree=p.history_tree=ttk.Treeview(box,columns=('time','name','qq','wx','desktop'),show='headings',selectmode='browse')
    for col,title,width in [('time','检测时间',142),('name','事件',170),('qq','QQ',114),('wx','微信',114),('desktop','电脑',88)]:
        tree.heading(col,text=title,anchor='w')
        tree.column(col,width=width,anchor='w')
    p.add_scrollbar(box,tree)
    tree.bind('<<TreeviewSelect>>',p.show_event)
    p.event_map={}

