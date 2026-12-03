# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native-resolution OCR (image_hr), OCR-based scoring and engine fingerprint.

Synthetic images and fake engines only: no models, camera, SDK or production data."""
import asyncio
import base64
from datetime import datetime,timedelta,timezone
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace as O
from unittest.mock import patch

from PIL import Image as PILImage

from localcamhub_app.plates import plate_backfill
from localcamhub_app.plates import plate_frame_prep
from localcamhub_app.plates import plate_recognition
from localcamhub_app.plates import plate_secondpass
from localcamhub_app.plates import plate_worker as worker
import test_plate_backfill as replay_fixtures


class Image:
    """Shape-only image double; remembers its offset inside the decoded frame."""
    def __init__(self,height,width,kind,top=0,left=0):self.shape=(height,width,3);self.kind=kind;self.top=top;self.left=left
    def __getitem__(self,slices):
        rows,columns=slices
        r0=rows.start or 0;r1=min(self.shape[0],rows.stop if rows.stop is not None else self.shape[0])
        c0=columns.start or 0;c1=min(self.shape[1],columns.stop if columns.stop is not None else self.shape[1])
        return Image(max(0,r1-r0),max(0,c1-c0),self.kind,self.top+r0,self.left+c0)


def detection(box,score=.5):
    return O(confidence=score,bounding_box=O(**dict(zip(('x1','y1','x2','y2'),box))))


class Engine:
    def __init__(self,views):
        self.views=list(views);self.seen=[];self.read=[]
        self.detector=O(predict=self.detect);self.ocr=O(predict=self.ocr_predict)
    def detect(self,image):
        self.seen.append(image.kind);return self.views[len(self.seen)-1]
    def ocr_predict(self,pixels):
        self.read.append((pixels.kind,pixels.left,pixels.top,pixels.shape[1],pixels.shape[0]))
        return O(text='AB123CD',confidence=[.99]*7)
    def predict(self,image):raise AssertionError('legacy ALPR path used with image_hr')


def body(**extra):
    return {'image':base64.b64encode(b'small').decode(),'roi':[0,0,1,1],**extra}


class NativeWorker(unittest.TestCase):
    def setUp(self):
        self.decoded=[]
        def imdecode(data,flag):
            data=bytes(data);self.decoded.append(data)
            if data==b'small':return Image(1080,1920,'small')
            if data==b'native':return Image(2160,3840,'native')
            if data==b'other':return Image(1000,3840,'native')
            return None
        cv2=O(IMREAD_COLOR=1,IMWRITE_JPEG_QUALITY=1,imdecode=imdecode,imencode=lambda ext,image,*args:(True,b'thumb-'+image.kind.encode()),resize=lambda image,size:Image(size[1],size[0],image.kind))
        numpy=O(uint8=object(),frombuffer=lambda data,**kwargs:data)
        self.modules=patch.dict(sys.modules,{'cv2':cv2,'numpy':numpy});self.modules.start();self.addCleanup(self.modules.stop)

    def test_detector_on_reduced_image_ocr_and_thumbnail_on_native_window(self):
        engine=Engine([[detection((100,200,160,220))]]);metrics={}
        items=worker.recognize(engine,body(image_hr=base64.b64encode(b'native').decode()),metrics=metrics)
        self.assertEqual(engine.seen,['small'])
        self.assertEqual(engine.read,[('native',200,400,120,40)])
        self.assertEqual(items[0]['box'],[100/1920,200/1080,160/1920,220/1080])
        self.assertEqual(base64.b64decode(items[0]['snapshot']),b'thumb-native')
        self.assertEqual((metrics['detector_calls'],metrics['ocr_calls'],metrics['native_ocr_calls']),(1,1,1))
        self.assertNotIn('legacy_alpr_calls',metrics)

    def test_detail_mode_keeps_five_views_and_maps_tiles_to_native_pixels(self):
        engine=Engine([[],[],[],[],[detection((10,20,40,30))]])
        roi_body=body(image_hr=base64.b64encode(b'native').decode(),_historical_detail=True,roi=[.5,0,1,1])
        items=worker.recognize(engine,roi_body)
        self.assertEqual(engine.seen,['small']*5)
        # Tile (.4,.4) of the ROI starts at x=round(.4*960), y=round(.4*1080) inside the ROI at x=960.
        left=960+round(.4*960)+10;top=round(.4*1080)+20
        self.assertEqual(engine.read,[('native',left*2,top*2,60,20)]);self.assertEqual(len(items),1)

    def test_native_frame_is_decoded_only_when_there_is_a_box(self):
        engine=Engine([[]])
        self.assertEqual(worker.recognize(engine,body(image_hr=base64.b64encode(b'native').decode())),[])
        self.assertEqual(self.decoded,[b'small'])

    def test_oversized_or_inconsistent_native_frame_fails_the_request(self):
        engine=Engine([[detection((1,1,30,10))]])
        with self.assertRaises(ValueError):worker.recognize(engine,body(image_hr=base64.b64encode(b'x'*(worker.MAX_IMAGE_HR+1)).decode()))
        with self.assertRaises(ValueError):worker.recognize(engine,body(image_hr=base64.b64encode(b'other').decode()))
        with self.assertRaises(ValueError):worker.recognize(Engine([[detection((1,1,30,10))]]),body(image_hr=7))
        self.assertEqual(engine.read,[])

    def test_without_image_hr_the_legacy_alpr_call_is_unchanged(self):
        calls=[]
        engine=O(predict=lambda image:calls.append(image.kind) or [O(detection=detection((1,1,30,10),.9),ocr=O(text='AB123CD',confidence=.99))])
        items=worker.recognize(engine,body())
        self.assertEqual(calls,['small']);self.assertEqual(items[0]['confidence'],.9)

    def test_ready_line_declares_image_hr_and_accepts_long_lines(self):
        import io
        output=io.StringIO();engine=Engine([[]])
        line=json.dumps(body(image_hr='A'*(6*1024**2)))+'\n'
        with patch.object(worker,'load',return_value=engine),patch.object(worker,'settings',return_value=dict(worker.DEFAULTS,ocr_config='x.yaml')),patch.object(sys,'argv',['worker','--models','fixture']),patch.object(sys,'stdin',io.StringIO(line)),patch.object(sys,'stdout',output):
            worker.main()
        ready,result=[json.loads(row) for row in output.getvalue().splitlines()]
        self.assertIs(ready['capabilities']['image_hr'],True)
        # Over the former 5 MB line limit: accepted, nothing detected, native frame never decoded.
        self.assertEqual(result,{'items':[]});self.assertEqual(self.decoded,[b'small'])


def jpeg(width,height,quality=90):
    buffer=BytesIO();PILImage.new('RGB',(width,height),(120,130,140)).save(buffer,'JPEG',quality=quality);return buffer.getvalue()


class NativePair(unittest.TestCase):
    def test_4k_frame_becomes_1920_reduced_plus_untouched_native(self):
        native=jpeg(3840,2160);small,hr=plate_frame_prep.native_pair(native)
        self.assertEqual(hr,native)
        with PILImage.open(BytesIO(small)) as image:self.assertEqual(image.size,(1920,1080))

    def test_small_source_is_sent_once_and_oversized_native_is_dropped(self):
        frame=jpeg(1280,720);self.assertEqual(plate_frame_prep.native_pair(frame),(frame,None))
        small,hr=plate_frame_prep.native_pair(jpeg(4608,2592))
        self.assertIsNone(hr)
        with PILImage.open(BytesIO(small)) as image:self.assertEqual(image.size,(1920,1080))
        with self.assertRaises(ValueError):plate_frame_prep.native_pair(b'not a jpeg')

    def test_frame_body_saves_the_reduced_copy_and_adds_image_hr_only_when_native(self):
        native=jpeg(3840,2160)
        request,saved=plate_backfill.frame_body(native,(0,0,1,1),native=True,detail=True,debug=True)
        self.assertEqual(base64.b64decode(request['image_hr']),native);self.assertEqual(base64.b64decode(request['image']),saved)
        self.assertTrue(request['_historical_detail']);self.assertTrue(request['_debug_metrics'])
        with PILImage.open(BytesIO(saved)) as image:self.assertEqual(image.width,1920)
        small=jpeg(1920,1080);request,saved=plate_backfill.frame_body(small,[0,0,1,1],native=False)
        self.assertEqual(set(request),{'image','roi'});self.assertEqual(saved,small)
        with self.assertRaises(ValueError):plate_backfill.frame_body(b'\xff\xd8'+b'x'*(3*1024**2),[0,0,1,1],native=False)


READY={'ready':True,'capabilities':{'_historical_detail':True,'_debug_metrics':True,'alternatives':True,'image_hr':True},'engine':{'detector':'det.onnx','ocr':'ocr.onnx','ocr_config':'ocr.yaml','detector_threshold':.45}}


class Fingerprint(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.models=Path(self.temp.name)
        for kind,name in (('detector','det.onnx'),('ocr','ocr.onnx'),('ocr','ocr.yaml')):
            (self.models/kind).mkdir(exist_ok=True);(self.models/kind/name).write_bytes(name.encode())
        self.caps=plate_backfill.worker_capabilities(READY)

    def test_old_worker_keeps_the_historical_hash(self):
        self.assertEqual(plate_backfill.engine_fingerprint(self.models,{'ready':True},{}),'')
        config={'cameras':{'cam-ip-x-1':{'enabled':True,'roi':[0,0,1,1]}},'interval':1,'confidence':.8,'confirmations':2}
        old=plate_secondpass.AnalysisSpec.from_config('cam-ip-x-1',config,requested_profile=plate_secondpass.DETAIL,capabilities={'_historical_detail':True})
        self.assertEqual(old.parameters_hash,plate_secondpass.AnalysisSpec('cam-ip-x-1',plate_secondpass.DETAIL,1,.8,2,(0,0,1,1)).parameters_hash)
        new=plate_secondpass.AnalysisSpec.from_config('cam-ip-x-1',config,requested_profile=plate_secondpass.DETAIL,capabilities={'_historical_detail':True},engine=plate_backfill.engine_fingerprint(self.models,READY,self.caps))
        self.assertNotEqual(old.parameters_hash,new.parameters_hash)
        plate_secondpass.validate_pass_config(new.pass_token,'cam-ip-x-1',config,new.engine)
        with self.assertRaises(ValueError):plate_secondpass.validate_pass_config(new.pass_token,'cam-ip-x-1',config)
        with self.assertRaises(ValueError):plate_secondpass.AnalysisSpec('cam-ip-x-1',plate_secondpass.DETAIL,1,.8,2,(0,0,1,1),'not-hex')

    def test_models_worker_json_and_pipeline_change_the_fingerprint(self):
        first=plate_backfill.engine_fingerprint(self.models,READY,self.caps);self.assertRegex(first,'^[a-f0-9]{64}$')
        self.assertEqual(first,plate_backfill.engine_fingerprint(self.models,READY,self.caps))
        (self.models/'worker.json').write_text('{"ocr":"ocr.onnx"}',encoding='utf-8')
        second=plate_backfill.engine_fingerprint(self.models,READY,self.caps);self.assertNotEqual(first,second)
        (self.models/'ocr'/'ocr.onnx').write_bytes(b'retrained weights')
        third=plate_backfill.engine_fingerprint(self.models,READY,self.caps);self.assertNotEqual(second,third)
        other=dict(READY,engine=dict(READY['engine'],detector_threshold=.5))
        self.assertNotEqual(third,plate_backfill.engine_fingerprint(self.models,other,self.caps))
        reduced={key:value for key,value in self.caps.items() if key!='image_hr'}
        self.assertNotEqual(third,plate_backfill.engine_fingerprint(self.models,READY,reduced))
        traversal=dict(READY,engine=dict(READY['engine'],ocr='..\\ocr.onnx'))
        self.assertEqual(plate_backfill.engine_fingerprint(self.models,traversal,reduced),'')


class Reanalysis(unittest.IsolatedAsyncioTestCase):
    """A video certified by another engine is analysed again by the manual recovery."""
    asyncSetUp=replay_fixtures.Replay.asyncSetUp
    asyncTearDown=replay_fixtures.Replay.asyncTearDown
    def use_engine(self,engine,caps=None):
        original=self.replay.worker
        async def worker():
            await original();self.replay.worker_capabilities=dict(caps or {'_historical_detail':True,'_debug_metrics':True});self.replay.worker_engine=engine
            read=self.replay.process.stdout.readline
            async def readline():
                data=json.loads(await read());data['metrics']={'detector_calls':5};return json.dumps(data).encode()
            self.replay.process.stdout.readline=readline
        self.replay.worker=worker
    async def run_once(self):
        self.replay.start(7);await self.replay.execute();return self.replay.state['frames']
    async def test_engine_change_reanalyses_once_and_old_worker_never_does(self):
        self.use_engine('')
        self.assertEqual(await self.run_once(),4)
        self.assertEqual(await self.run_once(),0)
        self.use_engine('a'*64)
        self.assertEqual(await self.run_once(),4)
        self.assertEqual(await self.run_once(),0)
        with self.recognition.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_replay_versions').fetchone()[0],4)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],2)
        self.assertEqual(self.recognition.metrics.get('historical_engine_reanalysis:cam-ip-first-1'),1)

    async def test_native_worker_starts_before_ffmpeg_and_drops_the_scale_filter(self):
        calls=[];self.replay.decode=plate_backfill.Backfill.decode.__get__(self.replay)
        async def worker():
            calls.append('worker');self.replay.worker_capabilities={'_historical_detail':True,'image_hr':True}
            self.replay.process=O(returncode=None)
        self.replay.worker=worker
        class Output:
            async def read(self,size):raise asyncio.CancelledError()
        async def start(*args,**kwargs):
            calls.append(args);return O(pid=1,stdout=Output(),returncode=None)
        self.replay.start(7)
        with patch.object(plate_backfill.asyncio,'create_subprocess_exec',side_effect=start),patch.object(self.replay.job,'assign'),patch.object(plate_backfill,'stop_process',side_effect=lambda process:asyncio.sleep(0)):
            with self.assertRaises(asyncio.CancelledError):await self.replay._process_file('d'*64,'first',self.event,Path('fixture.mp4'))
        self.assertEqual(calls[0],'worker');args=calls[1]
        self.assertEqual(args[args.index('-vf')+1],'fps=1/1');self.assertTrue(self.replay.decoder_native)


class Scoring(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.service=plate_recognition.Recognition(self.temp.name,lambda:{},lambda path:None)
        self.addCleanup(self.service.job.close)
        self.service.config=plate_recognition.normalize({'cameras':{'cam-ip-x-1':{'enabled':True,'roi':[0,0,1,1]}},'plate_format':'it_standard','decision':'exact'})
        self.stamp=datetime.now(timezone.utc)-timedelta(hours=1)
    def feed(self,item,frames=2):
        return self.sequence([item]*frames)
    def sequence(self,items):
        history={'source':'c'*64}
        for second,item in enumerate(items):
            self.service.record('cam-ip-x-1',[item],(self.stamp+timedelta(seconds=second)).isoformat(),history)
        with self.service.database() as db:return sorted(db.execute('SELECT plate,confidence FROM plates').fetchall())
    def reading(self,text,weak=.95):
        return {'plate':text,'confidence':.5,'box':[.1,.1,.2,.2],'ocr_confidence':.97,'detector_confidence':.5,'char_probs':[.99]*6+[weak]}
    def test_auto_votes_ocr_readings_and_never_saves_a_variant_of_the_same_vehicle(self):
        frames=[self.reading('AB123CD'),self.reading('AB123CH'),self.reading('AB123CD'),self.reading('AB123CH'),self.reading('AB123CD')]
        self.assertEqual(len(self.sequence(frames)),2)  # exact: right text and its variant
        self.service.config['decision']='auto';self.service.observed.clear()
        with self.service.database() as db:db.execute('DELETE FROM plates');db.execute('DELETE FROM plate_sources')
        frames=[self.reading('AB123CD',.99)]*4+[self.reading('AB123CH',.99)]
        self.assertEqual([row[0] for row in self.sequence(frames)],['AB123CD'])
        self.assertGreater(self.service.metrics.get('historical_consensus_observations:cam-ip-x-1',0),0)
    def test_auto_keeps_the_exact_criterion_for_an_older_worker(self):
        self.service.config['decision']='auto'
        self.assertEqual(self.feed({'plate':'AB123CD','confidence':.85,'box':[.1,.1,.2,.2]}),[('AB123CD',.85)])
        self.assertNotIn('historical_consensus_observations:cam-ip-x-1',self.service.metrics)
    def test_low_detector_no_longer_blocks_a_clear_ocr_reading(self):
        item={'plate':'AB123CD','confidence':.52,'box':[.1,.1,.2,.2],'ocr_confidence':.97,'detector_confidence':.52,'char_probs':[.99,.98,.97,.99,.99,.9,.95]}
        self.assertEqual(self.feed(item),[('AB123CD',.97)])
        self.assertEqual(self.service.metrics['historical_accepted_ocr_score:cam-ip-x-1'],2)
    def test_weakest_character_below_the_calibrated_bound_is_rejected(self):
        item={'plate':'AB123CD','confidence':.52,'box':[.1,.1,.2,.2],'ocr_confidence':.97,'detector_confidence':.52,'char_probs':[.99,.98,.97,.99,.99,plate_recognition.MIN_CHAR_PROB-.01,.95]}
        self.assertEqual(self.feed(item),[])
        self.assertEqual(self.service.metrics['historical_rejected_weak_character:cam-ip-x-1'],2)
    def test_reading_without_ocr_fields_keeps_the_legacy_min_score(self):
        self.assertEqual(self.feed({'plate':'AB123CD','confidence':.52,'box':[.1,.1,.2,.2]}),[])
        self.assertEqual(self.service.metrics['historical_rejected_confidence:cam-ip-x-1'],2)
        broken={'plate':'AB123CD','confidence':.52,'box':[.1,.1,.2,.2],'ocr_confidence':.97,'char_probs':[.99]*6}
        self.assertEqual(plate_recognition.reading_score(broken,'AB123CD'),(.52,None))
        self.assertEqual(plate_recognition.reading_score({'confidence':.9,'ocr_confidence':float('nan'),'char_probs':[1]*7},'AB123CD'),(.9,None))


if __name__=='__main__':unittest.main()
