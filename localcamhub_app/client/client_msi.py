# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Author a per-user Windows MSI with the four verified, public client files.

Uses Windows Installer automation and the Windows cabinet tool. No downloaded
compiler, vendor SDK, executable custom action, elevation, or client enrollment.
"""
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

FILES=('avvia_vid.exe','avvia_vid.ini','video-server.crt','avvia_vid.release.json')
AUTHORING_VERSION=1
NAMESPACE=uuid.UUID('2d83d324-50ab-4ee4-abfa-c92688b3436d')

TABLES={
 'Signature':'Signature CHAR(72) NOT NULL, FileName CHAR(255) NOT NULL, MinVersion CHAR(20), MaxVersion CHAR(20), MinSize LONG, MaxSize LONG, MinDate LONG, MaxDate LONG, Languages CHAR(255) PRIMARY KEY Signature',
 'AppSearch':'Property CHAR(72) NOT NULL, Signature_ CHAR(72) NOT NULL PRIMARY KEY Property, Signature_',
 'RegLocator':'Signature_ CHAR(72) NOT NULL, Root SHORT NOT NULL, Key CHAR(255) NOT NULL, Name CHAR(255), Type SHORT PRIMARY KEY Signature_',
 'Property':'Property CHAR(72) NOT NULL, Value CHAR(0) LOCALIZABLE PRIMARY KEY Property',
 'Directory':'Directory CHAR(72) NOT NULL, Directory_Parent CHAR(72), DefaultDir CHAR(255) NOT NULL LOCALIZABLE PRIMARY KEY Directory',
 'Component':'Component CHAR(72) NOT NULL, ComponentId CHAR(38), Directory_ CHAR(72) NOT NULL, Attributes SHORT NOT NULL, Condition CHAR(255), KeyPath CHAR(72) PRIMARY KEY Component',
 'Feature':'Feature CHAR(38) NOT NULL, Feature_Parent CHAR(38), Title CHAR(64) LOCALIZABLE, Description CHAR(255) LOCALIZABLE, Display SHORT, Level SHORT NOT NULL, Directory_ CHAR(72), Attributes SHORT NOT NULL PRIMARY KEY Feature',
 'FeatureComponents':'Feature_ CHAR(38) NOT NULL, Component_ CHAR(72) NOT NULL PRIMARY KEY Feature_, Component_',
 'File':'File CHAR(72) NOT NULL, Component_ CHAR(72) NOT NULL, FileName CHAR(255) NOT NULL LOCALIZABLE, FileSize LONG NOT NULL, Version CHAR(72), Language CHAR(20), Attributes SHORT, Sequence SHORT NOT NULL PRIMARY KEY File',
 'Media':'DiskId SHORT NOT NULL, LastSequence LONG NOT NULL, DiskPrompt CHAR(64) LOCALIZABLE, Cabinet CHAR(255), VolumeLabel CHAR(32), Source CHAR(72) PRIMARY KEY DiskId',
 'Registry':'Registry CHAR(72) NOT NULL, Root SHORT NOT NULL, Key CHAR(255) NOT NULL LOCALIZABLE, Name CHAR(255) LOCALIZABLE, Value CHAR(0) LOCALIZABLE, Component_ CHAR(72) NOT NULL PRIMARY KEY Registry',
 'Shortcut':'Shortcut CHAR(72) NOT NULL, Directory_ CHAR(72) NOT NULL, Name CHAR(128) NOT NULL LOCALIZABLE, Component_ CHAR(72) NOT NULL, Target CHAR(72) NOT NULL, Arguments CHAR(255) LOCALIZABLE, Description CHAR(255) LOCALIZABLE, Hotkey SHORT, Icon_ CHAR(72), IconIndex SHORT, ShowCmd SHORT, WkDir CHAR(72) PRIMARY KEY Shortcut',
 'RemoveFile':'FileKey CHAR(72) NOT NULL, Component_ CHAR(72) NOT NULL, FileName CHAR(255) LOCALIZABLE, DirProperty CHAR(72) NOT NULL, InstallMode SHORT NOT NULL PRIMARY KEY FileKey',
 'Upgrade':'UpgradeCode CHAR(38) NOT NULL, VersionMin CHAR(20), VersionMax CHAR(20), Language CHAR(255), Attributes LONG NOT NULL, Remove CHAR(255), ActionProperty CHAR(72) NOT NULL PRIMARY KEY UpgradeCode, VersionMin, VersionMax, Language, Attributes',
 'LaunchCondition':'Condition CHAR(255) NOT NULL, Description CHAR(255) NOT NULL LOCALIZABLE PRIMARY KEY Condition',
 'InstallExecuteSequence':'Action CHAR(72) NOT NULL, Condition CHAR(255), Sequence SHORT PRIMARY KEY Action',
 'InstallUISequence':'Action CHAR(72) NOT NULL, Condition CHAR(255), Sequence SHORT PRIMARY KEY Action',
 'AdminExecuteSequence':'Action CHAR(72) NOT NULL, Condition CHAR(255), Sequence SHORT PRIMARY KEY Action',
 'AdminUISequence':'Action CHAR(72) NOT NULL, Condition CHAR(255), Sequence SHORT PRIMARY KEY Action',
}

def _guid(value):return '{'+str(uuid.uuid5(NAMESPACE,value)).upper()+'}'

def build(package,output,*,name='LocalCamHub',vendor='LocalCamHub',server_id):
    if os.name!='nt':raise OSError('La creazione MSI richiede Windows.')
    if not isinstance(name,str) or not 1<=len(name)<=80 or any(ord(c)<32 for c in name):raise ValueError('Nome MSI non valido.')
    if not re.fullmatch('[A-Za-z0-9_-]{1,32}',vendor) or not re.fullmatch('[a-f0-9]{16}',server_id):raise ValueError('Identita MSI non valida.')
    package=Path(package).resolve();output=Path(output).resolve()
    if output.exists():raise ValueError('La destinazione MSI deve essere nuova.')
    for filename in FILES:
        path=package/filename
        if path.is_symlink() or not path.is_file() or any(c in str(path) for c in '\r\n"'):raise ValueError('Pacchetto MSI non valido.')
    hashes={n:hashlib.sha256((package/n).read_bytes()).hexdigest() for n in FILES}
    manifest=json.loads((package/FILES[-1]).read_text('utf-8-sig'))
    if manifest.get('schema')!=1 or manifest.get('files')!={n:hashes[n] for n in FILES[:-1]}:raise ValueError('Pacchetto MSI incompleto.')
    identity=vendor+':'+server_id;release=hashlib.sha256(json.dumps([name,hashes],sort_keys=True).encode()).hexdigest()
    product=_guid(identity+':msi-v'+str(AUTHORING_VERSION)+':'+release);upgrade=_guid(identity);component=_guid(identity+':files')
    today=date.today();version=f'1.{today.year-2000}.{today.month*100+today.day}'
    # MSI short names are explicit; the cabinet stores file identifiers, not paths.
    names=['CLIENT.EXE|avvia_vid.exe','CLIENT.INI|avvia_vid.ini','SERVER.CRT|video-server.crt','RELEASE.JSN|avvia_vid.release.json']
    keys=['ClientExe','ClientIni','ServerCert','ClientManifest']
    system=Path(os.environ['SystemRoot'])/'System32';makecab=system/'makecab.exe'
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize();installer=db=summary=record=view=None
    try:
        with tempfile.TemporaryDirectory(prefix='client_msi_',dir=output.parent) as folder:
            temp=Path(folder);ddf=temp/'files.ddf';cab=temp/'payload.cab'
            recipe=['.OPTION EXPLICIT','.Set Cabinet=ON','.Set Compress=ON','.Set CompressionType=MSZIP','.Set MaxDiskSize=0','.Set CabinetNameTemplate=payload.cab',f'.Set DiskDirectoryTemplate="{temp}"']
            recipe += [f'"{package/n}" {key}' for n,key in zip(FILES,keys)]
            ddf.write_text('\r\n'.join(recipe)+'\r\n',encoding='utf-8-sig')
            result=subprocess.run([str(makecab),'/F',str(ddf)],cwd=temp,capture_output=True,timeout=180,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            if result.returncode or not cab.is_file():raise OSError('Creazione cabinet MSI non riuscita.')
            installer=win32com.client.Dispatch('WindowsInstaller.Installer');db=installer.OpenDatabase(str(output),3)
            def sql(query):

                try:action=db.OpenView(query)
                except Exception as error:raise ValueError('Invalid MSI table statement: '+query) from error
                try:action.Execute()
                finally:action.Close()
            def insert(table,*values):
                columns=[v.strip().split()[0] for v in TABLES[table].split(' PRIMARY KEY ')[0].split(',')]
                row=installer.CreateRecord(len(values))
                for index,value in enumerate(values,1):
                    if value is not None:
                        prop='IntegerData' if isinstance(value,int) else 'StringData'
                        row._oleobj_.Invoke(row._oleobj_.GetIDsOfNames(prop),0,pythoncom.DISPATCH_PROPERTYPUT,0,index,value)
                action=db.OpenView('INSERT INTO `'+table+'` ('+','.join('`'+v+'`' for v in columns)+') VALUES ('+','.join('?' for v in values)+')')
                try:action.Execute(row)
                finally:action.Close()

            for table,columns in TABLES.items():
                columns=re.sub(r'(^|, |PRIMARY KEY )([A-Za-z_]+)',lambda m:m[1]+'`'+m[2]+'`',columns)
                sql('CREATE TABLE `'+table+'` ('+columns+')')
            for key,value in {'ProductName':name+' Client','ProductCode':product,'UpgradeCode':upgrade,'ProductVersion':version,'ProductLanguage':'1040','Manufacturer':name,'INSTALLLEVEL':'1','ARPNOMODIFY':'1','SecureCustomProperties':'PREVIOUSVERSIONS;NEWERVERSIONS'}.items():insert('Property',key,value)
            for row in [('TARGETDIR',None,'SourceDir'),('LocalAppDataFolder','TARGETDIR','.'),('VendorFolder','LocalAppDataFolder',vendor),('ClientFolder','VendorFolder','avvia_vid'),('PackagesFolder','ClientFolder','packages'),('INSTALLDIR','PackagesFolder',server_id),('ProgramMenuFolder','TARGETDIR','.'),('StartupFolder','TARGETDIR','.')]:insert('Directory',*row)
            insert('Component','ClientFiles',component,'INSTALLDIR',260,None,'ClientKey')
            insert('Registry','ClientKey',1,'Software\\'+vendor+'\\ClientPackages\\'+server_id,'Installed',release,'ClientFiles')
            registry_key='Software\\'+vendor+'\\ClientPackages\\'+server_id
            insert('Registry','InstallPath',1,registry_key,'InstallDir','[INSTALLDIR]','ClientFiles')
            insert('AppSearch','INSTALLDIR','InstallDirectorySearch')
            insert('RegLocator','InstallDirectorySearch',1,registry_key,'InstallDir',18)
            insert('Feature','Files',None,name[:55]+' Client','Client LAN gia configurato',1,1,'INSTALLDIR',0);insert('FeatureComponents','Files','ClientFiles')
            insert('Feature','Shortcuts','Files','Collegamenti','Menu Start e avvio automatico',2,1,None,0)
            insert('Component','ClientLinks',_guid(identity+':links'),'ProgramMenuFolder',260,None,'LinksKey')
            insert('Registry','LinksKey',1,'Software\\'+vendor+'\\ClientPackages\\'+server_id,'Shortcuts',release,'ClientLinks')
            insert('FeatureComponents','Shortcuts','ClientLinks')
            for index,(filename,key,longname) in enumerate(zip(FILES,keys,names),1):insert('File',key,'ClientFiles',longname,(package/filename).stat().st_size,None,None,512,index)
            insert('Media',1,len(FILES),None,'#payload.cab',None,None)
            shortname=re.sub(r'[<>:"/\\|?*]','_',name).strip(' .')+' Client'
            insert('Shortcut','MenuShortcut','ProgramMenuFolder','CLIENT.LNK|'+shortname,'ClientLinks','[#ClientExe]',None,name+' Client',None,None,None,1,'INSTALLDIR')
            insert('Shortcut','StartupShortcut','StartupFolder','AVVIAVID.LNK|avvia_vid','ClientLinks','[#ClientExe]','--startup-delay 120',name+' Client',None,None,None,7,'INSTALLDIR')
            insert('RemoveFile','InstallDirectory','ClientFiles',None,'INSTALLDIR',2)
            insert('Upgrade',upgrade,None,version,None,512,None,'PREVIOUSVERSIONS');insert('Upgrade',upgrade,version,None,None,2,None,'NEWERVERSIONS')
            insert('LaunchCondition','NOT ALLUSERS','Questo client si installa soltanto per l utente corrente.');insert('LaunchCondition','NOT NEWERVERSIONS','E gia installata una versione piu recente.')
            actions=[('AppSearch',50),('FindRelatedProducts',25),('LaunchConditions',100),('CostInitialize',800),('FileCost',900),('CostFinalize',1000),('MigrateFeatureStates',1200),('InstallValidate',1400),('InstallInitialize',1500),('RemoveExistingProducts',1550),('ProcessComponents',1600),('UnpublishFeatures',1800),('RemoveRegistryValues',2600),('RemoveShortcuts',3200),('RemoveFiles',3500),('RemoveFolders',3600),('CreateFolders',3700),('InstallFiles',4000),('CreateShortcuts',4500),('WriteRegistryValues',5000),('RegisterUser',6000),('RegisterProduct',6100),('PublishFeatures',6300),('PublishProduct',6400),('InstallFinalize',6600)]
            for action,order in actions:insert('InstallExecuteSequence',action,'PREVIOUSVERSIONS' if action=='RemoveExistingProducts' else 'NOT INSTALLDIR' if action=='AppSearch' else None,order)
            for action,order in [('AppSearch',50),('FindRelatedProducts',25),('LaunchConditions',100),('CostInitialize',800),('FileCost',900),('CostFinalize',1000),('ExecuteAction',1300)]:insert('InstallUISequence',action,'NOT INSTALLDIR' if action=='AppSearch' else None,order)
            for action,order in [('CostInitialize',800),('FileCost',900),('CostFinalize',1000),('InstallValidate',1400),('InstallInitialize',1500),('InstallAdminPackage',3900),('InstallFiles',4000),('InstallFinalize',6600)]:insert('AdminExecuteSequence',action,None,order)
            for action,order in [('CostInitialize',800),('FileCost',900),('CostFinalize',1000),('ExecuteAction',1300)]:insert('AdminUISequence',action,None,order)
            record=installer.CreateRecord(2);record._oleobj_.Invoke(record._oleobj_.GetIDsOfNames('StringData'),0,pythoncom.DISPATCH_PROPERTYPUT,0,1,'payload.cab');record.SetStream(2,str(cab))
            view=db.OpenView('INSERT INTO `_Streams` (`Name`,`Data`) VALUES (?,?)');view.Execute(record);view.Close();view=None;record=None
            summary=win32com.client.Dispatch(db._oleobj_.Invoke(db._oleobj_.GetIDsOfNames('SummaryInformation'),0,pythoncom.DISPATCH_PROPERTYGET,1,20))
            for key,value in {1:1252,2:'Installation Database',3:name+' Client',4:name,7:'x64;1040',9:'{'+str(uuid.uuid4()).upper()+'}',14:500,15:10,19:2}.items():summary._oleobj_.Invoke(summary._oleobj_.GetIDsOfNames('Property'),0,pythoncom.DISPATCH_PROPERTYPUT,0,key,value)
            summary.Persist();db.Commit()
        # Windows Installer compacts the database when its last handle closes.
        summary=record=view=db=installer=None
        return {'authoring_version':AUTHORING_VERSION,'product_code':product,'upgrade_code':upgrade,'version':version,'sha256':hashlib.sha256(output.read_bytes()).hexdigest(),'size':output.stat().st_size}
    except Exception:
        summary=record=view=db=installer=None
        try:output.unlink(missing_ok=True)
        except OSError:pass
        raise
    finally:
        summary=record=view=db=installer=None
        pythoncom.CoUninitialize()
