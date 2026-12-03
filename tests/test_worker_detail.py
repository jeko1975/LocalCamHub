# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Synthetic image/engine tests; no models, camera, SDK or production writes."""
import base64,io,json,sys,unittest
from types import SimpleNamespace as O
from unittest.mock import patch
from localcamhub_app.plates import plate_worker as worker

class Image:
    def __init__(self,height=100,width=200):self.shape=(height,width,3)
    def __getitem__(self,slices):
        rows,columns=slices
        return Image((rows.stop or self.shape[0])-(rows.start or 0),(columns.stop or self.shape[1])-(columns.start or 0))

def detection(box=(10,10,30,20),score=.9):
    return O(confidence=score,bounding_box=O(**dict(zip(('x1','y1','x2','y2'),box))))
def ocr(text='AB123CD',score=.99):return O(text=text,confidence=score)
def body(**extra):
    return {'image':base64.b64encode(b'fake-private-image').decode(),'roi':[0,0,1,1],**extra}

class DetailEngine:
    def __init__(self,views,texts=None):
        self.views=list(views);self.detector_calls=0;self.ocr_calls=0;self.texts=iter(texts) if texts else None
        self.detector=O(predict=self.detect);self.ocr=O(predict=self.read)
    def detect(self,image):
        index=self.detector_calls;self.detector_calls+=1;value=self.views[index]
        if isinstance(value,Exception):raise value
        return value
    def read(self,image):
        self.ocr_calls+=1;return ocr(next(self.texts) if self.texts else 'AB123CD')

class WorkerDetail(unittest.TestCase):
    def setUp(self):
        # Shape-only image doubles keep the regression suite dependency-free.
        cv2=O(IMREAD_COLOR=1,IMWRITE_JPEG_QUALITY=1,imdecode=lambda *args:Image(),imencode=lambda *args:(True,b'fake-private-jpeg'),resize=lambda image,size:Image(size[1],size[0]))
        numpy=O(uint8=object(),frombuffer=lambda data,**kwargs:data)
        self.modules=patch.dict(sys.modules,{'cv2':cv2,'numpy':numpy});self.modules.start();self.addCleanup(self.modules.stop)

    def test_legacy_default_and_explicit_false_keep_one_alpr_call(self):
        calls=[];engine=O(predict=lambda image:(calls.append(image.shape) or [O(detection=detection(),ocr=ocr())]))
        a=worker.recognize(engine,body());b=worker.recognize(engine,body(_historical_detail=False))
        self.assertEqual(len(calls),2);self.assertEqual(a,b);self.assertEqual(len(a),1)
        self.assertEqual(set(a[0]),{'plate','confidence','box','snapshot','ocr_confidence','detector_confidence'})

    def test_private_flags_are_strict_boolean_before_inference(self):
        engine=O(predict=lambda image:self.fail('Unexpected inference'))
        for key in ('_historical_detail','_debug_metrics'):
            for value in (None,0,1,'true',[],{}):
                with self.subTest(key=key,value=value),self.assertRaises(ValueError):worker.recognize(engine,body(**{key:value}))

    def test_tile_box_maps_back_to_full_image_without_overriding_roi(self):
        engine=DetailEngine([[],[],[],[],[detection((12,8,32,18))]])
        request=body(_historical_detail=True);request['roi']=[.2,.1,.8,.9];original=request['roi'][:]
        items=worker.recognize(engine,request)
        self.assertEqual(engine.detector_calls,5);self.assertEqual(engine.ocr_calls,1)
        self.assertEqual(items[0]['box'],[.5,.5,.6,.6]);self.assertEqual(request['roi'],original)

    def test_same_text_overlapping_full_tile_boxes_keep_best_confidence(self):
        engine=DetailEngine([[detection((60,40,80,50),.7)],[],[],[],[detection((12,8,32,18),.95)]])
        request=body(_historical_detail=True);request['roi']=[.2,.1,.8,.9]
        result=worker.recognize(engine,request)
        self.assertEqual(len(result),1);self.assertEqual(result[0]['confidence'],.95)

    def test_different_text_or_nonoverlapping_boxes_are_not_merged(self):
        # Different pixel windows remain distinct; OCR is a function of its
        # input shape here, rather than returning conflicting text for the same
        # exact pixels on successive calls.
        engine=DetailEngine([[detection((60,40,80,50),.7)],[],[],[],[detection((12,8,31,18),.95)]])
        engine.ocr.predict=lambda image:ocr('AB123CD' if image.shape[1]==20 else 'ZX987YT')
        request=body(_historical_detail=True);request['roi']=[.2,.1,.8,.9]
        self.assertEqual(len(worker.recognize(engine,request)),2)
        engine=DetailEngine([[detection((10,10,30,20)),detection((100,70,120,80))],[],[],[],[]])
        self.assertEqual(len(worker.recognize(engine,body(_historical_detail=True))),2)

    def test_five_detection_calls_and_global_32_ocr_crop_budget(self):
        view=[detection((i,1,i+2,3),.7) for i in range(32)]
        engine=DetailEngine([view]*5);metrics={}
        worker.recognize(engine,body(_historical_detail=True),metrics=metrics)
        self.assertEqual(engine.detector_calls,5);self.assertEqual(engine.ocr_calls,32)
        self.assertEqual(metrics['ocr_calls'],32)

    def test_tile_failures_preserve_full_frame_fallback_and_safe_metrics(self):
        engine=DetailEngine([[detection()],RuntimeError('private'),RuntimeError('private'),RuntimeError('private'),RuntimeError('private')]);metrics={}
        result=worker.recognize(engine,body(_historical_detail=True),metrics=metrics)
        self.assertEqual(len(result),1);self.assertEqual(metrics['detail_pass_errors'],4);self.assertEqual(metrics['detector_calls'],5)
        encoded=json.dumps(metrics);self.assertNotIn('private',encoded);self.assertNotIn('AB123CD',encoded);self.assertNotIn('snapshot',encoded)
        self.assertEqual(metrics['detector']['count'],1);self.assertEqual(metrics['ocr']['count'],1)

    def test_legacy_full_proposals_cannot_be_evicted_by_crowded_tiles(self):
        # All 32 baseline windows are distinct and remain ahead of a crowded
        # detail view. Repeated copies of one window no longer test this cap.
        baseline=[detection((i*3,1,i*3+2,3),.7) for i in range(32)]
        crowded=[detection((i*3,10,i*3+2,12),.99) for i in range(32)]
        engine=DetailEngine([baseline]+[crowded]*4)
        result=worker.recognize(engine,body(_historical_detail=True))
        self.assertEqual(engine.ocr_calls,32);self.assertEqual(result[0]['confidence'],.7)

    def test_malformed_tile_or_failed_tile_ocr_cannot_erase_full_fallback(self):
        engine=DetailEngine([[detection()],[],[],[],[O(confidence='invalid',bounding_box=None)]])
        self.assertEqual(len(worker.recognize(engine,body(_historical_detail=True))),1)
        engine=DetailEngine([[detection()],[],[],[],[detection()]])
        def read(image):
            engine.ocr_calls+=1
            if engine.ocr_calls==2:raise RuntimeError('private')
            return ocr()
        engine.ocr.predict=read;metrics={}
        self.assertEqual(len(worker.recognize(engine,body(_historical_detail=True),metrics=metrics)),1)
        self.assertEqual(metrics['detail_ocr_errors'],1)

    def test_frame_input_bound_precedes_inference_and_detail_is_not_implicit(self):
        engine=O(predict=lambda image:self.fail('Unexpected inference'))
        request={'image':base64.b64encode(b'x'*(3*1024**2+1)).decode(),'_historical_detail':True}
        with self.assertRaises(ValueError):worker.recognize(engine,request)

    def test_legacy_and_detail_full_roi_feed_identical_clipped_pixels_to_ocr(self):
        # Matches ALPR.predict: clipped bbox crop followed by the same OCR API.
        captured=[]
        def read(image):captured.append(image.shape);return ocr()
        detector=detection((10,12,55,28))
        def legacy(image):
            b=detector.bounding_box
            cropped=image[max(b.y1,0):min(b.y2,image.shape[0]),max(b.x1,0):min(b.x2,image.shape[1])]
            return [O(detection=detector,ocr=read(cropped))]
        request=body();request['roi']=[.2,.1,.8,.9]
        before=worker.recognize(O(predict=legacy),request)
        engine=DetailEngine([[detector],[],[],[],[]]);engine.ocr.predict=read
        after=worker.recognize(engine,{**request,'_historical_detail':True})
        self.assertEqual(captured,[(16,45,3),(16,45,3)]);self.assertEqual(before,after)

    def test_nan_infinity_and_out_of_range_confidence_never_reach_items(self):
        for bad in (float('nan'),float('inf'),float('-inf'),-1,2):
            for component in ('detector','ocr'):
                detection_value=detection(score=bad if component=='detector' else .95)
                text_value=ocr(score=bad if component=='ocr' else .95)
                engine=O(predict=lambda image:[O(detection=detection_value,ocr=text_value)]);metrics={}
                with self.subTest(component=component,bad=bad):
                    self.assertEqual(worker.recognize(engine,body(),metrics=metrics),[])
                    self.assertEqual(metrics['invalid_confidence'],1)
                    self.assertNotIn('NaN',json.dumps(metrics,allow_nan=False))

    def test_nonfinite_boxes_never_reach_snapshot_or_items(self):
        for value in (float('nan'),float('inf')):
            engine=O(predict=lambda image:[O(detection=detection((value,0,40,20)),ocr=ocr())]);metrics={}
            self.assertEqual(worker.recognize(engine,body(),metrics=metrics),[])
            self.assertEqual(metrics['invalid_boxes'],1)

    def test_private_ready_capabilities_and_legacy_response_are_backwards_compatible(self):
        output=io.StringIO();engine=O(predict=lambda image:[])
        with patch.object(worker,'load',return_value=engine),patch.object(sys,'argv',['worker','--models','fixture']),patch.object(sys,'stdin',io.StringIO(json.dumps(body())+'\n')),patch.object(sys,'stdout',output):
            worker.main()
        ready,result=[json.loads(line) for line in output.getvalue().splitlines()]
        self.assertIs(ready['ready'],True);self.assertIs(ready['capabilities']['_historical_detail'],True)
        self.assertIs(ready['capabilities']['_debug_metrics'],True);self.assertEqual(result,{'items':[]})

if __name__=='__main__':unittest.main()
