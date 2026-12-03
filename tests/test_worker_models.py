# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Model settings and per-character alternatives with fake engines; no models load."""
import base64,io,json,sys,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace as O
from unittest.mock import patch
from localcamhub_app.plates import plate_worker as worker

ALPHABET='0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_'

class Image:
    def __init__(self,height=100,width=200):self.shape=(height,width,3)
    def __getitem__(self,slices):
        rows,columns=slices
        return Image((rows.stop or self.shape[0])-(rows.start or 0),(columns.stop or self.shape[1])-(columns.start or 0))

def row(*pairs):
    values=[0.0]*len(ALPHABET)
    for character,value in pairs:values[ALPHABET.index(character)]=value
    return values

def slots_for(text,pad=3):
    # Chosen character first, a lookalike second, the pad character third.
    rows=[row((character,.9),('8' if character=='B' else 'B',.06),('_',.04)) for character in text]
    return rows+[row(('_',.99),('A',.01))]*pad

def body(**extra):return {'image':base64.b64encode(b'fake-private-image').decode(),'roi':[0,0,1,1],**extra}
def detection():return O(confidence=.95,bounding_box=O(x1=10,y1=10,x2=60,y2=30))

class FakeModules(unittest.TestCase):
    def setUp(self):
        cv2=O(IMREAD_COLOR=1,IMWRITE_JPEG_QUALITY=1,imdecode=lambda *args:Image(),imencode=lambda *args:(True,b'fake-jpeg'),resize=lambda image,size:Image(size[1],size[0]))
        numpy=O(uint8=object(),frombuffer=lambda data,**kwargs:data)
        modules=patch.dict(sys.modules,{'cv2':cv2,'numpy':numpy});modules.start();self.addCleanup(modules.stop)

class Settings(unittest.TestCase):
    def test_defaults_are_the_models_used_by_the_existing_exe(self):
        with tempfile.TemporaryDirectory() as folder:
            values=worker.settings(Path(folder))
        self.assertEqual(values,{'detector':'yolo-v9-t-384-license-plates-end2end.onnx','ocr':'cct_xs_v2_global.onnx','ocr_config':'cct_xs_v2_global_plate_config.yaml','detector_threshold':.45})

    def test_worker_json_then_command_line_override_and_config_is_found(self):
        with tempfile.TemporaryDirectory() as folder:
            models=Path(folder);(models/'ocr').mkdir()
            (models/'ocr'/'european_mobile_vit_v2_ocr_config.yaml').write_text('x')
            (models/'worker.json').write_text(json.dumps({'ocr':'european_mobile_vit_v2_ocr.onnx','detector_threshold':.3}))
            values=worker.settings(models)
            self.assertEqual(values['ocr_config'],'european_mobile_vit_v2_ocr_config.yaml');self.assertEqual(values['detector_threshold'],.3)
            values=worker.settings(models,{'detector':'yolo-v9-t-640-license-plates-end2end.onnx','detector_threshold':None})
            self.assertEqual(values['detector'],'yolo-v9-t-640-license-plates-end2end.onnx');self.assertEqual(values['detector_threshold'],.3)

    def test_invalid_names_thresholds_and_keys_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            models=Path(folder)
            for overrides in ({'detector':'../x.onnx'},{'detector':'sub/x.onnx'},{'detector':'C:\\x.onnx'},{'ocr':'x.exe'},{'ocr_config':'x.onnx'},{'detector':''},
                              {'detector_threshold':0},{'detector_threshold':1},{'detector_threshold':float('nan')},{'detector_threshold':True},{'second_pass':True}):
                with self.subTest(overrides=overrides),self.assertRaises(ValueError):worker.settings(models,overrides)
            (models/'worker.json').write_text(json.dumps({'model_path':'C:/x.onnx'}))
            with self.assertRaises(ValueError):worker.settings(models)
            (models/'worker.json').write_text('[]')
            with self.assertRaises(ValueError):worker.settings(models)

class Decode(unittest.TestCase):
    def test_decode_matches_argmax_strips_trailing_pad_and_keeps_alnum_top_three(self):
        plate,maxima,slots=worker._decode_slots(slots_for('AB123CD'),ALPHABET,'_')
        self.assertEqual(plate,'AB123CD');self.assertEqual(len(maxima),10);self.assertEqual(maxima[0],.9)
        self.assertEqual(slots[1],('B',.9,[('B',.9),('8',.06),('0',0.0)]))
        self.assertTrue(all(character!='_' for _,_,top in slots for character,_ in top))

    def test_probability_ocr_falls_back_to_the_wrapped_ocr(self):
        config=O(alphabet=ALPHABET,pad_char='_')
        base=O(ocr_model=O(config=config),predict=lambda crop:O(text='FALLBACK',confidence=[.5]))
        process=O(resize_image=lambda *args,**kwargs:None)
        with patch.dict(sys.modules,{'fast_plate_ocr':O(),'fast_plate_ocr.core':O(process=process),'fast_plate_ocr.core.process':process}):
            ocr=worker.ProbabilityOCR(base)
        ocr._probabilities=lambda crop:slots_for('AB123CD')
        result=ocr.predict(Image());self.assertEqual(result.text,'AB123CD');self.assertEqual(len(result.slots),10)
        ocr._probabilities=lambda crop:(_ for _ in ()).throw(RuntimeError('private'))
        self.assertEqual(ocr.predict(Image()).text,'FALLBACK');self.assertIsNone(ocr.predict(None))

class Alternatives(FakeModules):
    def engine(self,ocr):return O(predict=lambda image:[O(detection=detection(),ocr=ocr)])

    def test_reading_carries_alternatives_and_char_probs_per_position(self):
        plate,maxima,slots=worker._decode_slots(slots_for('AB123CD'),ALPHABET,'_')
        item=worker.recognize(self.engine(O(text=plate,confidence=maxima,slots=slots)),body())[0]
        self.assertEqual(item['plate'],'AB123CD');self.assertEqual(len(item['alternatives']),7);self.assertEqual(item['char_probs'],[.9]*7)
        self.assertEqual(item['alternatives'][1],[['B',.9],['8',.06],['0',0.0]])
        for position in item['alternatives']:
            self.assertLessEqual(len(position),3)
            self.assertEqual([value for _,value in position],sorted((value for _,value in position),reverse=True))
            self.assertTrue(all(isinstance(character,str) and len(character)==1 and isinstance(value,float) for character,value in position))
        # Unchanged legacy score: min(mean of every OCR slot, detector confidence).
        self.assertEqual(item['confidence'],round(sum(maxima)/len(maxima),4))
        self.assertEqual((item['ocr_confidence'],item['detector_confidence']),(round(sum(maxima)/len(maxima),4),.95))
        weak=worker.recognize(O(predict=lambda image:[O(detection=O(confidence=.41,bounding_box=detection().bounding_box),ocr=O(text=plate,confidence=maxima))]),body())[0]
        self.assertEqual((weak['confidence'],weak['detector_confidence']),(.41,.41));self.assertGreater(weak['ocr_confidence'],.9)
        json.dumps(item,allow_nan=False)

    def test_inner_separators_are_skipped_so_positions_follow_the_text(self):
        rows=slots_for('AB')+[row(('_',.7),('1',.2))]+slots_for('123CD',0)
        plate,maxima,slots=worker._decode_slots(rows,ALPHABET,'_')
        item=worker.recognize(self.engine(O(text=plate,confidence=maxima,slots=slots)),body())[0]
        self.assertEqual(item['plate'],'AB123CD');self.assertEqual(len(item['alternatives']),7);self.assertEqual(len(item['char_probs']),7)

    def test_missing_mismatched_or_invalid_slots_leave_the_legacy_item(self):
        plate,maxima,slots=worker._decode_slots(slots_for('AB123CD'),ALPHABET,'_')
        bad=[(slots[0][0],float('nan'),slots[0][2])]+slots[1:]
        for ocr in (O(text=plate,confidence=maxima),O(text=plate,confidence=maxima,slots=slots[1:]),O(text=plate,confidence=maxima,slots=bad),O(text=plate,confidence=maxima,slots='x')):
            with self.subTest(ocr=ocr):
                item=worker.recognize(self.engine(ocr),body())[0]
                self.assertEqual(set(item),{'plate','confidence','box','snapshot','ocr_confidence','detector_confidence'})

class Ready(unittest.TestCase):
    def run_main(self,*arguments,engine=None):
        output=io.StringIO();captured={}
        def load(models,options):captured.update(options);return engine or O(predict=lambda image:[])
        with tempfile.TemporaryDirectory() as folder,patch.object(worker,'load',side_effect=load),patch.object(sys,'argv',['worker','--models',folder,*arguments]),patch.object(sys,'stdin',io.StringIO('')),patch.object(sys,'stdout',output):
            worker.main()
        return json.loads(output.getvalue().splitlines()[0]),captured

    def test_ready_line_reports_engine_and_keeps_private_capabilities(self):
        ready,options=self.run_main()
        self.assertIs(ready['capabilities']['_historical_detail'],True);self.assertIs(ready['capabilities']['alternatives'],False)
        self.assertEqual(ready['engine']['detector_threshold'],.45);self.assertEqual(options['ocr'],'cct_xs_v2_global.onnx')

    def test_command_line_options_reach_the_loader(self):
        ready,options=self.run_main('--detector','yolo-v9-t-640-license-plates-end2end.onnx','--detector-threshold','0.3','--ocr','cct_s_v2_global.onnx')
        self.assertEqual(options['detector'],'yolo-v9-t-640-license-plates-end2end.onnx');self.assertEqual(options['detector_threshold'],.3)
        self.assertEqual(options['ocr_config'],'cct_s_v2_global_plate_config.yaml')
        self.assertEqual(ready['engine'],options)

if __name__=='__main__':unittest.main()
