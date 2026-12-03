# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Gate delle scritture native: le apply protette si raggiungono solo da camera_native_settings,
e questo solo da camera_control.save_group dentro camera_control.run. La via di ogni gruppo la
decide il codice: NATIVE_DEFAULT_GROUPS (decisioni del proprietario del 2026-11-27 e del
2026-11-30: tutti i gruppi, su ogni obiettivo) o l'argomento Python privato _native_settings
degli strumenti di prova (False = via SDK); dal 2026-12-02 anche hikvision_backend="sdk" di
server.json, scelto all'avvio (camera_backend, test_hikvision_backend.py). Nessuna rotta HTTP o
campo di richiesta la cambia.

Sostituisce i vecchi test "non agganciato" dei singoli gruppi: l'aggancio esiste, quindi si
verifica il cancello invece dell'assenza. Solo telecamere finte in loopback e SDK finto.
"""
import ast
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from localcamhub_app.cameras import camera_control as control
from localcamhub_app.cameras.hikvision import camera_native_settings as settings
from native_control_test_support import ROW,FakeCamera,FakeSDK,no_vendor_sdk
from runtime_test_support import RUNTIME_SOURCES, imports_in, module_name

HERE=Path(__file__).resolve().parents[1]
APPLY={'image':'camera_native_ccdparamcfg_set','osd':'camera_native_piccfg_set','motion':'camera_native_piccfg_set',
       'encoding':'camera_native_compresscfg_set','speaker':'camera_native_audioout_volume_set','recording':'camera_native_recordcfg_set'}
MODULES=frozenset(APPLY.values())
# Moduli che condividono il codice di una apply (normalizzatori ACK, ingresso audio sulla stessa
# transazione), lo strumento di confronto SDK del proprietario e il supporto dei test.
PHYSICAL_TOOL='tools/native_physical_check.py'
COMPANIONS=frozenset({'camera_native_ccdparamcfg_contract.py','camera_native_piccfg_contract.py','camera_native_compresscfg_contract.py',
    'camera_native_audioout_volume_contract.py','camera_native_audio_input_set.py','camera_native_audio_input_contract.py',
    'camera_native_recordcfg_contract.py','tools/recordcfg_sdk_capture.py','native_control_test_support.py','native_sd_test_support.py',
    # Cattura del banco del proprietario (GET1004 -> SET1005 con l'SDK originale), mai importata dal runtime.
    'tools/recordcfg_path_capture.py',
    PHYSICAL_TOOL})
# Lo strumento di prova fisica del proprietario (mai importato, mai eseguito dalla suite) usa solo gli
# encoder puri delle apply per il confronto con l'SDK e scrive solo tramite run(..., _native_settings=True).
# Rotte, server e worker: chi esegue camera_control.run in produzione e chi risponde via HTTP.
ENTRY_POINTS=('camera_routes','recording_routes','access_routes','video_server','video_engine','sd_recordings',
              'native_recordings','stream_recordings','motion_recording','camera_archive','camera_control')

def sources():
    for path in sorted((*RUNTIME_SOURCES, *(HERE/'tools').glob('*.py'))):
        name=path.name if path in RUNTIME_SOURCES else path.relative_to(HERE).as_posix()
        if not path.name.startswith('test_'):yield name,ast.parse(path.read_text(encoding='utf-8-sig'))

def calls(tree):
    return [node for node in ast.walk(tree) if isinstance(node,ast.Call)]

class StaticGate(unittest.TestCase):
    def test_only_native_settings_imports_the_apply_modules(self):
        importers={}
        for name,tree in sources():
            for module in set(imports_in(tree))&MODULES:importers.setdefault(module,set()).add(name)
        for module in MODULES:
            with self.subTest(module=module):
                outside=importers.get(module,set())-{module+'.py'}-COMPANIONS
                self.assertEqual(outside,{'camera_native_settings.py'})

    def test_private_write_argument_is_passed_only_by_native_settings(self):
        passing=set()
        for name,tree in sources():
            if any(k.arg=='_allow_write' and isinstance(k.value,ast.Constant) and k.value.value is True for c in calls(tree) for k in c.keywords):passing.add(name)
        # Le apply dell'altoparlante e dell'ingresso audio passano il permesso alla transazione condivisa interna.
        self.assertEqual(passing-{'camera_native_audioout_volume_set.py','camera_native_audio_input_set.py'},{'camera_native_settings.py'})

    def test_write_blob_is_called_only_by_save_group_and_native_session_argument_is_never_passed(self):
        writers=set();selectors=set()
        for name,tree in sources():
            for call in calls(tree):
                if isinstance(call.func,ast.Attribute) and call.func.attr=='write_blob':writers.add(name)
                if any(k.arg=='_native_settings' for k in call.keywords):selectors.add(name)
        # camera_native_control_session chiama solo super().write_blob da ControlSettings.write_blob.
        self.assertEqual(writers,{'camera_control.py','camera_native_control_session.py'})
        # Solo lo strumento di prova fisica del proprietario seleziona il percorso nativo.
        self.assertEqual(selectors,{PHYSICAL_TOOL})
        tree=ast.parse(Path(control.__file__).read_text(encoding='utf-8-sig'))
        functions={node.name:node for node in ast.walk(tree) if isinstance(node,ast.FunctionDef)}
        writing=[name for name,function in functions.items() if any(isinstance(c.func,ast.Attribute) and c.func.attr=='write_blob' for c in calls(function))]
        self.assertEqual(writing,['save_group'])
        # None: via per gruppo (NATIVE_DEFAULT_GROUPS); True/False: tutto nativo o tutto SDK, solo da Python.
        self.assertEqual(functions['run'].args.kwonlyargs[0].arg,'_native_settings');self.assertIsNone(functions['run'].args.kw_defaults[0].value)

    def test_native_default_groups_is_a_code_constant_never_derived_from_a_request(self):
        tree=ast.parse(Path(control.__file__).read_text(encoding='utf-8-sig'))
        assigned=[node for node in ast.walk(tree) if isinstance(node,(ast.Assign,ast.AugAssign,ast.AnnAssign))
                  and any(isinstance(t,ast.Name) and t.id=='NATIVE_DEFAULT_GROUPS' for t in (node.targets if isinstance(node,ast.Assign) else [node.target]))]
        self.assertEqual(len(assigned),1);self.assertIn(assigned[0],tree.body)
        value=assigned[0].value
        # frozenset(GROUPS): GROUPS e' il dizionario di codice dei gruppi del pannello, assegnato una
        # sola volta a livello di modulo (2026-11-30: tutti i gruppi nativi).
        self.assertTrue(isinstance(value,ast.Call) and isinstance(value.func,ast.Name) and value.func.id=='frozenset' and len(value.args)==1
                        and isinstance(value.args[0],ast.Name) and value.args[0].id=='GROUPS')
        groups=[node for node in tree.body if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='GROUPS' for t in node.targets)]
        self.assertEqual(len(groups),1);self.assertIsInstance(groups[0].value,ast.Dict)
        self.assertEqual(control.NATIVE_DEFAULT_GROUPS,frozenset({'image','osd','motion','encoding','speaker','recording'}))
        functions={node.name:node for node in ast.walk(tree) if isinstance(node,ast.FunctionDef)}
        # La via dipende solo dal gruppo, dall'obiettivo e dall'argomento privato: mai da altri campi della richiesta.
        self.assertEqual([a.arg for a in functions['settings_path'].args.args],['key','lens','native_settings'])
        self.assertFalse({n.id for n in ast.walk(functions['settings_path']) if isinstance(n,ast.Name)}&{'request','row'})
        path_calls=[c for c in calls(functions['run']) if isinstance(c.func,ast.Name) and c.func.id=='settings_path']
        self.assertEqual(len(path_calls),2)
        for call in path_calls:
            self.assertEqual([ast.unparse(a) for a in call.args[1:]],['lens','_native_settings'])
        # Le sole sessioni di impostazioni passano da _settings_session, con la via calcolata.
        opened={c.func.id for name in ('run','_settings_session') for c in calls(functions[name]) if isinstance(c.func,ast.Name)}
        self.assertIn('settings_session',opened)
        self.assertEqual([ast.unparse(c) for c in calls(functions['run']) if ast.unparse(c.func) in ('settings_session','sd.session')],[])
        users={name for name,tree in sources() if any(isinstance(n,(ast.Name,ast.Attribute)) and getattr(n,'id',getattr(n,'attr',None))=='NATIVE_DEFAULT_GROUPS' for n in ast.walk(tree))}
        self.assertEqual(users,{'camera_control.py'})

    def test_relrec_confirmation_reaches_only_the_save_group_check(self):
        # Protezione osd/motion: il campo di conferma arriva solo a save_group come booleano esatto e non
        # entra nella scelta della via, nelle sessioni o nelle scritture (nessun permesso in piu').
        tree=ast.parse(Path(control.__file__).read_text(encoding='utf-8-sig'))
        functions={node.name:node for node in ast.walk(tree) if isinstance(node,ast.FunctionDef)}
        def mentions(node):return any(isinstance(n,ast.Constant) and n.value=='confirm_relrec_loss' or isinstance(n,(ast.Name,ast.arg)) and getattr(n,'id',getattr(n,'arg',None))=='confirm_relrec_loss'
                                      or isinstance(n,ast.keyword) and n.arg=='confirm_relrec_loss' for n in ast.walk(node))
        self.assertEqual({name for name,function in functions.items() if mentions(function)},{'run','save_group'})
        self.assertEqual([a.arg for a in functions['save_group'].args.kwonlyargs],['model','confirm_relrec_loss'])
        passed=[k for c in calls(functions['run']) if isinstance(c.func,ast.Name) and c.func.id=='save_group' for k in c.keywords if k.arg=='confirm_relrec_loss']
        self.assertEqual([ast.unparse(k.value) for k in passed],["request.get('confirm_relrec_loss') is True"])
        for name in ('settings_path','_settings_session','signatures','group_state','read_blob'):self.assertFalse(mentions(functions[name]),name)
        # Nessun altro modulo legge il campo, tranne la rotta che lo valida e lo inoltra.
        users={name for name,tree in sources() if any(isinstance(n,ast.Constant) and n.value=='confirm_relrec_loss' for n in ast.walk(tree))}
        self.assertEqual(users,{'camera_control.py','camera_routes.py'})

    def test_physical_tool_is_never_imported_and_never_collected_by_the_suite(self):
        importers={name for name,tree in sources() if any('native_physical_check' in module for module in imports_in(tree))}
        self.assertEqual(importers,set())
        tool=HERE/PHYSICAL_TOOL;self.assertFalse(tool.name.startswith('test_'));self.assertFalse((HERE/'tools'/'__init__.py').exists())
        tree=ast.parse(tool.read_text(encoding='utf-8-sig'))
        self.assertFalse(any(k.arg=='_allow_write' for c in calls(tree) for k in c.keywords))
        self.assertFalse(any(isinstance(c.func,ast.Attribute) and c.func.attr in ('apply','write_blob') for c in calls(tree)))

    def test_every_settings_group_has_its_own_guarded_writer(self):
        self.assertEqual(set(settings.WRITERS),set(settings.GROUPS));self.assertEqual(set(settings.GROUPS),set(control.GROUPS))
        self.assertFalse(hasattr(settings.Settings,'_write_generic'));self.assertFalse(hasattr(settings.Settings,'payload'))

class DynamicGate(unittest.TestCase):
    def test_routes_and_workers_import_no_apply_module(self):
        script=('import json,sys\nimport '+','.join(map(module_name,ENTRY_POINTS))+'\n'
                'print("RESULT:"+json.dumps(sorted(m.rsplit(".",1)[-1] for m in sys.modules if m.startswith("localcamhub_app.cameras.hikvision.camera_native"))))')
        process=subprocess.run([sys.executable,'-c',script],cwd=str(HERE),capture_output=True,timeout=120)
        line=next((l for l in process.stdout.decode('utf-8','replace').splitlines() if l.startswith('RESULT:')),None)
        self.assertIsNotNone(line,process.stderr.decode('utf-8','replace')[-2000:])
        self.assertEqual(set(json.loads(line[7:]))&MODULES,set())

    def test_default_run_reaches_the_native_apply_only_for_native_default_groups(self):
        # Default con campi di richiesta che provano a cambiare la via: la scelta non cambia.
        import importlib
        cases={'image':('brightness',51),'osd':('date_x',600),'motion':('sensitivity',60),'encoding':('main_bitrate',4096),'speaker':('volume',65),'recording':('pre',5)}
        extras=({},{'_native_settings':True,'_allow_write':True},{'_native_settings':False,'native':True,'path':'native','NATIVE_DEFAULT_GROUPS':[]},
                {'confirm_relrec_loss':True,'_native_settings':True})
        for group,(key,value) in cases.items():
            for extra in extras:
                spies={module:patch.object(importlib.import_module(module_name(module)),'apply',wraps=importlib.import_module(module_name(module)).apply) for module in MODULES}
                mocks={module:spy.start() for module,spy in spies.items()};fake=FakeSDK()
                try:
                    with self.subTest(group=group,extra=sorted(extra)),FakeCamera() as camera,fake.installed():
                        revision=next(g['revision'] for g in control.run(dict(ROW),{'action':'read','lens':1,**extra})['groups'] if g['key']==group)
                        saved=control.run(dict(ROW),{'action':'save','lens':1,'group':group,'revision':revision,'changes':{key:value},**extra})
                        native=group in control.NATIVE_DEFAULT_GROUPS
                        self.assertTrue(saved['verified']);self.assertEqual((len(camera.sets),len(fake.saved)),(1,0) if native else (0,1))
                        self.assertEqual({module:mock.call_count for module,mock in mocks.items()},{module:int(native and module==APPLY[group]) for module in MODULES})
                finally:
                    for spy in spies.values():spy.stop()

    def test_relrec_confirmation_does_not_change_the_path_of_osd_or_motion(self):
        # La conferma della C6N 1Q5WFL vale solo per quella richiesta: non sposta la via (nativa per
        # default dal 2026-11-30) e la apply nativa e' raggiunta una sola volta.
        import importlib
        for group,(key,value) in {'osd':('date_x',600),'motion':('sensitivity',60)}.items():
            spy=patch.object(importlib.import_module(module_name(APPLY[group])),'apply',wraps=importlib.import_module(module_name(APPLY[group])).apply)
            mock=spy.start();fake=FakeSDK();row=dict(ROW,model='CS-C6N-R200-1Q5WFL')
            try:
                with self.subTest(group=group),FakeCamera() as camera,fake.installed():
                    revision=next(g['revision'] for g in control.run(dict(row),{'action':'read','lens':1})['groups'] if g['key']==group)
                    saved=control.run(dict(row),{'action':'save','lens':1,'group':group,'revision':revision,'changes':{key:value},'confirm_relrec_loss':True})
                    self.assertTrue(saved['verified']);self.assertEqual((len(camera.sets),fake.logins,fake.writes),(1,0,[]))
                    self.assertEqual(mock.call_count,1)
            finally:spy.stop()

    def test_image_on_a_later_lens_reaches_the_native_apply_for_that_lens(self):
        # 2026-11-30: GET1067/SET1068 con il canale nella testata, come l'SDK; nessuna via SDK.
        import importlib
        spy=patch.object(importlib.import_module(module_name(APPLY['image'])),'apply',wraps=importlib.import_module(module_name(APPLY['image'])).apply)
        mock=spy.start();fake=FakeSDK(model='C90')
        try:
            with FakeCamera(model='C90') as camera,fake.installed():
                revision=next(g['revision'] for g in control.run(dict(ROW),{'action':'read','lens':2})['groups'] if g['key']=='image')
                saved=control.run(dict(ROW),{'action':'save','lens':2,'group':'image','revision':revision,'changes':{'brightness':51}})
        finally:spy.stop()
        self.assertTrue(saved['verified']);self.assertEqual(len(camera.sets),1);self.assertEqual((fake.logins,fake.writes),(0,[]))
        self.assertEqual(mock.call_count,1);self.assertEqual(mock.call_args.args[1],mock.call_args.args[0].first+1)

    def test_native_run_reaches_exactly_the_group_apply_once(self):
        import importlib
        cases={'image':('brightness',51),'osd':('date_x',600),'motion':('sensitivity',60),'encoding':('main_bitrate',4096),'speaker':('volume',65),'recording':('pre',5)}
        for group,(key,value) in cases.items():
            spies={module:patch.object(importlib.import_module(module_name(module)),'apply',wraps=importlib.import_module(module_name(module)).apply) for module in MODULES}
            mocks={module:spy.start() for module,spy in spies.items()}
            try:
                with self.subTest(group=group),FakeCamera() as camera,no_vendor_sdk():
                    revision=next(g['revision'] for g in control.run(dict(ROW),{'action':'read','lens':1},_native_settings=True)['groups'] if g['key']==group)
                    saved=control.run(dict(ROW),{'action':'save','lens':1,'group':group,'revision':revision,'changes':{key:value}},_native_settings=True)
                    self.assertTrue(saved['verified']);self.assertEqual(len(camera.sets),1)
                    self.assertEqual({module:mock.call_count for module,mock in mocks.items()},{module:int(module==APPLY[group]) for module in MODULES})
                    self.assertIs(mocks[APPLY[group]].call_args.kwargs['_allow_write'],True)
            finally:
                for spy in spies.values():spy.stop()

if __name__=='__main__':unittest.main()
