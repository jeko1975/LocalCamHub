# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Build the project's own neutral camera icon; no external artwork is used."""
from pathlib import Path
from PIL import Image,ImageDraw
root=Path(__file__).resolve().parents[1]
svg='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128"><rect width="128" height="128" rx="28" fill="#142438"/><rect x="19" y="36" width="72" height="58" rx="13" fill="#6bd0ba"/><circle cx="55" cy="65" r="18" fill="#142438"/><circle cx="55" cy="65" r="10" fill="#87b8ff"/><path d="M94 51l20-11v50L94 79z" fill="#87b8ff"/></svg>'
(root/'assets').mkdir(exist_ok=True);(root/'assets/logo.svg').write_text(svg,encoding='utf-8')
image=Image.new('RGBA',(512,512));draw=ImageDraw.Draw(image)
draw.rounded_rectangle((0,0,511,511),radius=112,fill='#142438')
draw.rounded_rectangle((76,144,364,376),radius=52,fill='#6bd0ba')
draw.ellipse((148,188,292,332),fill='#142438');draw.ellipse((180,220,260,300),fill='#87b8ff')
draw.polygon([(376,204),(456,160),(456,360),(376,316)],fill='#87b8ff')
(root/'site').mkdir(exist_ok=True);image.resize((128,128),Image.Resampling.LANCZOS).save(root/'site/logo.png')
# Icone della PWA installabile (manifest.webmanifest, schermata Home iOS/Android).
image.save(root/'site/icon-512.png');image.resize((192,192),Image.Resampling.LANCZOS).save(root/'site/icon-192.png')
