# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Derive every application icon from the project icon in assets/brand; no external artwork is used.

Outputs: site/logo.png (web logo, favicon and desktop tray icon), the PWA icons
site/icon-192.png and site/icon-512.png, and assets/brand/localcamhub-icon.ico
for the Windows executable.
"""
from pathlib import Path
from PIL import Image
root=Path(__file__).resolve().parents[1]
source=root/'assets/brand/localcamhub-icon.png'
image=Image.open(source).convert('RGBA')
if image.size!=(512,512):image=image.resize((512,512),Image.Resampling.LANCZOS)
(root/'site').mkdir(exist_ok=True)
image.resize((128,128),Image.Resampling.LANCZOS).save(root/'site/logo.png',optimize=True)
# Icone della PWA installabile (manifest.webmanifest, schermata Home iOS/Android).
image.save(root/'site/icon-512.png',optimize=True);image.resize((192,192),Image.Resampling.LANCZOS).save(root/'site/icon-192.png',optimize=True)
image.save(root/'assets/brand/localcamhub-icon.ico',sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])
