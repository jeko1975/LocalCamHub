# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Source-tree hygiene check. Complements, but does not replace, a secret audit."""
from pathlib import Path
import base64,re,subprocess,sys
ROOT=Path(__file__).resolve().parents[1]
PRIVATE=re.compile(base64.b64decode('KD9pKWRhdmFudGlpbmdiY3xkYXZhbnRpcG9ydGJjfGNhcGFubm9uZXRlbGF8XGJsYXRlcmFsZVsxMl1cYnxtb3N0cmFiY3xlenZpei0xOTItMTY4LXx2aWRlb3NlcnZlcnxcYlthLXpdOlxcezEsMn1udnJcXHxkZXBsb3lfYWdlbnR8cHlpX2J1aWxkfG5ld2dhcmRlbnxweWx1Y2F8XGJbYS16XTpcXHsxLDJ9cHlcXHwxOTJcLjE2OFwuMTc4XC58bG9jYWxjYW1odWItZGV2').decode())
def main():
    result=subprocess.run(['git','ls-files','-z'],cwd=ROOT,capture_output=True)
    files=[ROOT/p for p in result.stdout.decode().split('\0') if p] if result.returncode==0 else [p for p in ROOT.rglob('*') if p.is_file() and not any(part in {'.git','.venv','__pycache__','data','build','dist'} for part in p.relative_to(ROOT).parts)]
    bad=[]
    for path in files:
        rel=path.relative_to(ROOT).as_posix()
        if path.suffix.lower() in {'.msi','.exe','.dll','.key','.pem','.crt','.mp4','.mkv','.onnx','.zip','.dav','.sqlite3','.db'} or path.suffix.lower()=='.ini' or path.name.startswith(('server_browser.json','plate_corrections.json','plate_diagnostics.json','plate_backfill_status.json','plate_backfill_request','plate_backfill_retry-','desktop_recovery','client-package.msi.json','push_vapid.json','push_subscriptions.json')) or rel.startswith(('data/','sdk/','recordings/','event-cache/','client-binary/','client-package/','plate-models/','plate-worker/')) and rel!='plate-models/worker.json.example':bad.append(rel+': runtime/private file')
        if path.suffix.lower() not in {'.py','.js','.css','.html','.md','.toml','.yml','.example','.txt','.json'}:continue
        value=path.read_text(encoding='utf-8-sig')
        if re.search(r'^-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----',value,re.M):bad.append(rel+': embedded private key')
        if re.search(r'(?i)[a-z]:\\(?:users|scripts|dropbox)\\',value):bad.append(rel+': absolute environment path')
        # Readiness review 2026-12-02: development folders and LAN, server drives, site camera
        # names and internal project names must not reach the public tree. The list is encoded
        # so that this file does not publish the names it rejects.
        found=PRIVATE.search(value)
        if found:bad.append(rel+': private reference at character '+str(found.start()))
    if bad:print('\n'.join(bad));return 1
    print(f'Source-tree hygiene: {len(files)} files checked; no forbidden runtime files or known corporate identifiers.')
    return 0
if __name__=='__main__':raise SystemExit(main())
