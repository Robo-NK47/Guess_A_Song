# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for Guess a SONG!

import os
import flet
import flet_web

_flet_dir = os.path.dirname(flet.__file__)
_flet_web_dir = os.path.dirname(flet_web.__file__)
_flet_web_web = (os.path.join(_flet_web_dir, "web"), "flet_web/web")
_flet_icons = (
    (os.path.join(_flet_dir, "controls", "material", "icons.json"), "flet/controls/material"),
    (os.path.join(_flet_dir, "controls", "cupertino", "cupertino_icons.json"), "flet/controls/cupertino"),
)

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[_flet_web_web] + list(_flet_icons),
    hiddenimports=[
        'flet',
        'flet_web',
        'flet_web.version',
        'pygame',
        'pydub',
        'yt_dlp',
        'demucs',
        'demucs.pretrained',
        'demucs.apply',
        'demucs.audio',
        'torch',
        'torchaudio',
        'numpy',
        'scipy',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='Guess a SONG!',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,  # Set to False for release; True shows traceback for Internal Server Error
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
