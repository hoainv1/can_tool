# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for CAN Tool.
Build command (from the project root, the folder that holds main.py):
    python -m PyInstaller spec/can_tool.spec --noconfirm
"""

import os
from PyInstaller.utils.hooks import collect_all, copy_metadata

block_cipher = None

# This file lives in spec/. PyInstaller resolves relative paths against the spec file's folder (some
# of them against the current directory), so every path below is built from the project root instead.
ROOT = os.path.abspath(os.path.join(SPECPATH, '..'))

# Collect all modules, data files, and binaries from python-can.
# This is required because python-can discovers interfaces via pkg_resources
# entry points, which PyInstaller does not bundle automatically.
_can_datas, _can_binaries, _can_hiddenimports = collect_all('can')

# Filter out platform-specific / missing-dependency CAN interfaces to avoid
# build errors and warnings on Windows.
_can_iface_exclude = {
    'can.interfaces.socketcan',   # Linux-only (socket.CMSG_SPACE not on Windows)
    'can.interfaces.usb2can',     # requires pythoncom / pywin32
    'can.interfaces.vector',      # requires vxlapi (Vector XL driver)
    'can.interfaces.systec',      # requires usbcan32.dll (SYSTEC driver)
}
_can_hiddenimports = [
    m for m in _can_hiddenimports
    if not any(m == exc or m.startswith(exc + '.') for exc in _can_iface_exclude)
]

# numpy — collect_all works fine and picks up the .pyd/.dll files
_np_datas, _np_binaries, _np_hiddenimports = collect_all('numpy')

# python-ics (ICS ValueCAN / neoVI backend)
_ics_datas, _ics_binaries, _ics_hiddenimports = collect_all('ics')

a = Analysis(
    [os.path.join(ROOT, 'main.py')],
    pathex=[ROOT],
    binaries=[
        *_can_binaries,
        *_np_binaries,
        *_ics_binaries,
    ],
    datas=[
        # Include the icon folder so the window icon loads at runtime
        (os.path.join(ROOT, 'icon'), 'icon'),
        # python-can package data + distribution metadata (entry points)
        *_can_datas,
        *copy_metadata('python-can'),
        # numpy data files
        *_np_datas,
        # python-ics data files
        *_ics_datas,
    ],
    hiddenimports=[
        # python-can interface backends
        *_can_hiddenimports,
        'can',
        'can.interfaces',
        'can.interfaces.neovi',
        'can.interfaces.ics_neovi',
        'can.interfaces.pcan',
        'can.interfaces.kvaser',
        'can.interfaces.ixxat',
        'can.interfaces.slcan',
        'can.interfaces.virtual',
        # python-ics (ICS ValueCAN / neoVI)
        *_ics_hiddenimports,
        'ics',
        'filelock',
        # cantools
        'cantools',
        'cantools.database',
        # numpy
        *_np_hiddenimports,
        'numpy',
        'numpy.core',
    ],
    # hooks/ overrides hook-pyqtgraph.py to avoid PyInstaller 6 subprocess crash
    hookspath=[os.path.join(ROOT, 'hooks')],
    hooksconfig={},
    runtime_hooks=[os.path.join(ROOT, 'hooks', 'rthook_exceptlog.py')],
    excludes=[
        'tkinter', 'matplotlib', 'scipy', 'IPython', 'jupyter',
        'PIL', 'cv2', 'wx',
        # Platform-specific / missing-dependency CAN interfaces
        'can.interfaces.socketcan', 'can.interfaces.usb2can',
        'can.interfaces.vector', 'can.interfaces.systec',
        'pythoncom', 'win32com',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='CAN_Tool',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    # runtime_tmpdir: using None (system temp) because PyInstaller 6 / Python 3.14
    # crashes when a custom path with %LOCALAPPDATA% is specified (bootloader bug).
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(ROOT, 'icon', 'canoe_icon.png'),
    onefile=True,
)
