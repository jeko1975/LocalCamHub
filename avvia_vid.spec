# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
base = Path(SPECPATH)
a = Analysis(
    [str(base / 'avvia_vid.py')], pathex=[str(base)],
    binaries=[], datas=[(str(base/'site/logo.png'),'assets')],
    hiddenimports=[
        'localcamhub_app.client.avvia_vid',
        'localcamhub_app.client.avvia_vid_update',
        'localcamhub_app.shared.video_certificate',
        'localcamhub_app.client.client_auth',
        'localcamhub_app.client.client_updates',
        'pystray._win32', 'PIL.Image', 'win32com.shell.shell', 'win32com.shell.shellcon',
    ],
    hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=['torch','torchvision','torchaudio','transformers','tokenizers','sentencepiece',
              'huggingface_hub','hf_xet','safetensors','datasets','tensorflow','cv2','scipy',
              'sklearn','numba','llvmlite','pyarrow','onnxruntime','rembg','rapidocr',
              'matplotlib','pygame','sympy','networkx','psycopg','IPython','jedi','notebook',
              'psutil','pywinauto','pygetwindow','numpy','PyQt5','PyQt6','PySide2','PySide6','tkinter'],
    noarchive=False, optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(pyz,a.scripts,a.binaries,a.datas,[],name='avvia_vid',debug=False,icon=str(base/'assets/brand/localcamhub-icon.ico'),
          bootloader_ignore_signals=False,strip=False,upx=False,console=False,
          disable_windowed_traceback=False)
