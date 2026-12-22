# -*- mode: python ; coding: utf-8 -*-
# python -m PyInstaller BiliLiveMonitor.spec
from pathlib import Path
base = Path(SPECPATH)
a = Analysis(
    [str(base/'app.py')],
    pathex=[str(base)],
    hiddenimports=['_cffi_backend'],
    datas=[(str(base/file), '.') for file in ('monitor.ico', 'paused.ico')],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True,
    name='BiliLiveMonitor', console=False, icon=str(base/'monitor.ico'),
    strip=False, upx=False,
)
coll = COLLECT(
    exe, a.binaries, a.datas,
    strip=False, upx=False, name='BiliLiveMonitor',
)

