# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""MSI authoring with fake executables/certificates and temporary extraction only."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from localcamhub_app.client import client_msi
from localcamhub_app.client import client_updates
from localcamhub_app.server import video_server as video

@unittest.skipUnless(os.name=='nt','Windows Installer authoring is Windows-only')
class Msi(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        with patch.object(video,'protect_private_key'):video.init_config('192.168.1.200',self.base)
        (self.base/'client-binary').mkdir();(self.base/'client-binary/avvia_vid.exe').write_bytes(b'MZ-fixture-client')
        self.distribution=client_updates.Distribution(self.base,{'ip':'192.168.1.200','port':9443},lambda p:None)
        self.distribution.prepare();self.assertIsNotNone(self.distribution.msi_info())
    def tearDown(self):self.temp.cleanup()
    def rows(self,query):
        import pythoncom,win32com.client
        installer=db=view=row=None;pythoncom.CoInitialize()
        try:
            installer=win32com.client.Dispatch('WindowsInstaller.Installer');db=installer.OpenDatabase(str(self.base/'client-package.msi'),0);view=db.OpenView(query);view.Execute();result=[]
            while True:
                row=view.Fetch()
                if row is None:break
                result.append([row._oleobj_.Invoke(row._oleobj_.GetIDsOfNames('StringData'),0,pythoncom.DISPATCH_PROPERTYGET,1,i) for i in range(1,row.FieldCount+1)])
            view.Close();return result
        finally:
            row=view=db=installer=None;pythoncom.CoUninitialize()
    def test_only_public_files_per_user_registration_and_no_executable_custom_actions(self):
        names={r[0].split('|')[-1] for r in self.rows('SELECT `FileName` FROM `File`')}
        self.assertEqual(names,set(client_msi.FILES));properties=dict(self.rows('SELECT `Property`,`Value` FROM `Property`'))
        self.assertNotIn('ALLUSERS',properties);self.assertNotIn('CustomAction',{r[0] for r in self.rows('SELECT `Name` FROM `_Tables`')})
        self.assertTrue(all(int(r[0])==1 for r in self.rows('SELECT `Root` FROM `Registry`')))
        self.assertIn(['NOT ALLUSERS'],self.rows('SELECT `Condition` FROM `LaunchCondition`'))
        self.assertEqual(self.distribution.public()['preferred_format'],'msi')
    def test_administrative_extraction_matches_all_four_files_without_installing_or_running_client(self):
        target=self.base/'extracted';result=subprocess.run(['msiexec.exe','/a',str(self.base/'client-package.msi'),'/qn','TARGETDIR='+str(target),'/L*v',str(self.base/'extract.log')],timeout=60)
        self.assertEqual(result.returncode,0)
        files=[p for p in target.rglob('*') if p.is_file() and p.name in client_msi.FILES];self.assertEqual(len(files),4)
        for path in files:self.assertEqual(hashlib.sha256(path.read_bytes()).digest(),hashlib.sha256((self.distribution.folder/path.name).read_bytes()).digest())
    def test_regenerated_release_changes_product_keeps_upgrade_identity_and_blocks_stale_msi(self):
        first=self.distribution.msi_info();original=first['release']
        (self.base/'client-binary/avvia_vid.exe').write_bytes(b'MZ-fixture-updated');self.distribution.prepare();second=self.distribution.msi_info()
        self.assertNotEqual(first['product_code'],second['product_code']);self.assertEqual(first['upgrade_code'],second['upgrade_code'])
        meta=self.base/'client-package.msi.json';data=json.loads(meta.read_text('utf-8'));data['release']=original;meta.write_text(json.dumps(data),encoding='utf-8')
        self.assertNotIn('msi',self.distribution.public()['formats']);self.assertEqual(self.distribution.public()['preferred_format'],'zip')
    def test_authoring_failure_preserves_zip_and_never_advertises_the_previous_msi(self):
        (self.base/'client-binary/avvia_vid.exe').write_bytes(b'MZ-fixture-failed-update')
        with patch.object(client_msi,'build',side_effect=OSError('fixture')):self.distribution.prepare()
        self.assertTrue((self.base/'client-package.zip').is_file());self.assertEqual(self.distribution.public()['formats'],{'zip':'/api/client-package.zip'})
    def test_tampered_payload_is_rejected_before_authoring(self):
        (self.distribution.folder/'avvia_vid.ini').write_text('tampered',encoding='utf-8')
        with self.assertRaises(ValueError):client_msi.build(self.distribution.folder,self.base/'bad.msi',server_id='0'*16)
        self.assertFalse((self.base/'bad.msi').exists())
