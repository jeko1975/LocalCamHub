# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
from pathlib import Path
base=Path(SPECPATH)
a=Analysis([str(base/'localcamhub_app/plates/plate_worker.py')],pathex=[str(base)],binaries=[],datas=[],hiddenimports=[],hookspath=[],hooksconfig={},runtime_hooks=[],excludes=['torch','torchvision','torchaudio','tensorflow','transformers','scipy','sklearn','matplotlib','pandas','numba','llvmlite','pyarrow','IPython','jedi','notebook','tkinter','PyQt5','PyQt6','PySide2','PySide6','pythonnet','clr','clr_loader','psutil','setuptools','cffi','pycparser'],noarchive=False,optimize=0)
required_ocr_modules={'fast_alpr','fast_plate_ocr','open_image_models','onnxruntime','numpy','cv2'}
collected_ocr_modules={entry[0] for entry in a.pure}
# OpenCV's hook collects its loader as package data and the extension as a binary.
collected_ocr_modules.update(entry[0].replace(chr(92),'/').split('/',1)[0] for entry in [*a.datas,*a.binaries])
missing_ocr_modules=required_ocr_modules-collected_ocr_modules
if missing_ocr_modules:raise SystemExit('Dipendenze OCR mancanti: '+', '.join(sorted(missing_ocr_modules)))
pyz=PYZ(a.pure)
exe=EXE(pyz,a.scripts,[],exclude_binaries=True,name='plate_worker',debug=False,bootloader_ignore_signals=False,strip=False,upx=False,console=True)
coll=COLLECT(exe,a.binaries,a.datas,strip=False,upx=False,name='plate-worker')
