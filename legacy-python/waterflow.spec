# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Water Flow (Windows, onedir build).

Run via:  pyinstaller --noconfirm waterflow.spec     (or scripts/build.ps1)
Output:   dist/WaterFlow/WaterFlow.exe

Notes:
* ``llama-cpp-python`` must be the CUDA-enabled build (see README) —
  PyInstaller bundles whatever wheel is installed in the build venv.
* Model ``.gguf`` files are deliberately NOT bundled; users drop them
  into the models folder (or onto the orb) at first run.
"""

import os

block_cipher = None

ICON = "assets/WaterFlow.ico" if os.path.exists("assets/WaterFlow.ico") else None

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=[("config.json", ".")],
    hiddenimports=[
        "llama_cpp",
        "llama_cpp.llama_chat_format",
        "psutil",
        "qtawesome",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tests", "pytest", "_pytest"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="WaterFlow",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="WaterFlow",
)
