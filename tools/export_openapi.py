# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Rigenera docs/openapi-v1.json dalla descrizione delle rotte in api_v1.py."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from localcamhub_app.server import api_v1  # noqa: E402


def main():
    target = ROOT / 'docs' / 'openapi-v1.json'
    target.write_text(json.dumps(api_v1.openapi(), indent=2, ensure_ascii=False) + '\n', encoding='utf-8', newline='\n')
    print('Scritto', target.relative_to(ROOT).as_posix())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
