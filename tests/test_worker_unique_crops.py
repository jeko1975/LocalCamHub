"""Independent pixel-marked image fixtures; no models or image libraries load."""
import base64
import json
import sys
from types import SimpleNamespace as O
import unittest
from unittest.mock import patch
from localcamhub_app.plates import plate_worker as worker


def pixel(x,y):return (x%251,y%251,(x+3*y)%251)
def expected(left,top,right,bottom):return bytes(channel for y in range(top,bottom) for x in range(left,right) for channel in pixel(x,y))

class Image:
    def __init__(self,rows=None,*,uniform=False):
        self.rows=tuple(tuple(row) for row in rows) if rows is not None else tuple(tuple((0,0,0) if uniform else pixel(x,y) for x in range(200)) for y in range(100))
        self.shape=(len(self.rows),len(self.rows[0]) if self.rows else 0,3)
    def __getitem__(self,index):
        rows,columns=index
        return Image(tuple(row[columns] for row in self.rows[rows]))
    def bytes(self):return bytes(channel for row in self.rows for value in row for channel in value)

def detection(box,confidence=.9):return O(confidence=confidence,bounding_box=O(**dict(zip(('x1','y1','x2','y2'),box))))
def text(confidence=.9998):return O(text='AB123CD',confidence=confidence)

class Engine:
    def __init__(self,views):
        self.views=list(views);self.detector_calls=0;self.crops=[]
        self.detector=O(predict=self.detect);self.ocr=O(predict=self.read)
    def detect(self,image):
        result=self.views[self.detector_calls];self.detector_calls+=1
        if isinstance(result,Exception):raise result
        return result
    def read(self,image):self.crops.append(image.bytes());return text()

class UniqueCrops(unittest.TestCase):
    def setUp(self):
        self.image=Image()
        cv2=O(IMREAD_COLOR=1,IMWRITE_JPEG_QUALITY=1,imdecode=lambda *args:self.image,imencode=lambda suffix,image,options:(True,b'synthetic-jpeg'+image.bytes()[:20]),resize=lambda image,size:self.fail('Unexpected resize'))
        numpy=O(uint8=object(),frombuffer=lambda value,**kwargs:value)
        modules=patch.dict(sys.modules,{'cv2':cv2,'numpy':numpy});modules.start();self.addCleanup(modules.stop)
    def body(self,**extra):return {'image':base64.b64encode(b'synthetic-input').decode(),'roi':[0,0,1,1],**extra}
    def test_32_identical_baseline_crops_do_not_hide_a_distinct_tile_candidate(self):
        common=detection((90,45,110,55),.7975)
        engine=Engine([[common]*32,[detection((90,45,110,55),.8713)],[detection((50,5,70,15),.85)],[],[]]);metrics={}
        output=worker._predictions(engine,self.image,True,metrics)
        self.assertEqual(engine.crops,[expected(90,45,110,55),expected(130,5,150,15)])
        self.assertEqual(len(output),2);self.assertEqual(output[0].detection.confidence,.8713)
        self.assertEqual(engine.detector_calls,5);self.assertEqual(metrics['ocr_calls'],2)
    def test_identical_tile_promotes_known_confidence_without_losing_baseline_position(self):
        engine=Engine([[detection((90,45,110,55),.7975),detection((10,10,30,20),.7)],[detection((90,45,110,55),.8713)],[detection((50,5,70,15),.99)],[],[]])
        result=worker.recognize(engine,self.body(_historical_detail=True))
        self.assertEqual(engine.crops[:2],[expected(90,45,110,55),expected(10,10,30,20)])
        self.assertEqual(next(row['confidence'] for row in result if row['box']==[.45,.45,.55,.55]),.8713)
    def test_32_distinct_baseline_crops_remain_ahead_of_every_tile(self):
        boxes=[(5*i,1,5*i+2,3) for i in range(32)]
        engine=Engine([[detection(box,.7) for box in boxes],[],[detection((100,5,110,15),.99)],[],[]]);metrics={}
        worker._predictions(engine,self.image,True,metrics)
        self.assertEqual(engine.crops,[expected(*box) for box in boxes]);self.assertEqual(metrics['ocr_calls'],32);self.assertEqual(engine.detector_calls,5)
    def test_tile_ties_are_stable_and_exact_duplicates_use_one_ocr(self):
        engine=Engine([[],[detection((90,45,110,55),.9),detection((10,5,30,15),.9)],[detection((10,45,30,55),.9)],[],[]])
        worker._predictions(engine,self.image,True,{})
        self.assertEqual(engine.crops,[expected(90,45,110,55),expected(10,5,30,15)])
    def test_different_boxes_are_not_merged_by_iou_or_equal_uniform_pixel_values(self):
        self.image=Image(uniform=True)
        engine=Engine([[detection((10,10,30,20))],[detection((11,10,31,20))],[],[],[]])
        result=worker._predictions(engine,self.image,True,{})
        self.assertEqual(len(engine.crops),2);self.assertEqual(engine.crops[0],engine.crops[1])
        self.assertNotEqual(result[0].detection.bounding_box.x1,result[1].detection.bounding_box.x1)
    def test_roi_edge_clipping_feeds_the_exact_original_bgr_pixels_once(self):
        engine=Engine([[detection((-10,-5,20,10),.8)],[detection((0,0,20,10),.9)],[],[],[]])
        request=self.body(_historical_detail=True);request['roi']=[.2,.1,.8,.9];original=list(request['roi'])
        result=worker.recognize(engine,request)
        self.assertEqual(engine.crops,[expected(40,10,60,20)]);self.assertEqual(result[0]['box'],[.2,.1,.3,.2]);self.assertEqual(request['roi'],original)
    def test_invalid_duplicate_confidences_or_coordinates_cannot_poison_the_maximum(self):
        engine=Engine([[detection((90,45,110,55),.7975)],[detection((90,45,110,55),float('nan')),detection((float('inf'),0,20,10),.99)],[detection((10,45,30,55),.8713)],[],[]]);metrics={}
        result=worker.recognize(engine,self.body(_historical_detail=True),metrics=metrics)
        self.assertEqual(len(engine.crops),1);self.assertEqual(result[0]['confidence'],.8713)
        json.dumps({'items':result,'metrics':metrics},allow_nan=False)
    def test_invalid_ocr_confidence_is_still_rejected_after_exact_crop_dedup(self):
        engine=Engine([[detection((90,45,110,55))],[detection((90,45,110,55))],[],[],[]])
        def invalid(image):engine.crops.append(image.bytes());return text(float('nan'))
        engine.ocr.predict=invalid;metrics={}
        self.assertEqual(worker.recognize(engine,self.body(_historical_detail=True),metrics=metrics),[]);self.assertEqual(len(engine.crops),1);self.assertEqual(metrics['invalid_confidence'],1)
    def test_tile_only_ocr_failure_is_not_fatal_after_baseline_duplicates_collapse(self):
        common=detection((90,45,110,55),.8)
        engine=Engine([[common]*32,[],[detection((50,5,70,15),.9)],[],[]]);metrics={}
        def read(image):
            data=image.bytes();engine.crops.append(data)
            if data==expected(130,5,150,15):raise RuntimeError('synthetic-tile-failure')
            return text()
        engine.ocr.predict=read;result=worker._predictions(engine,self.image,True,metrics)
        self.assertEqual(len(result),1);self.assertEqual(metrics['detail_ocr_errors'],1)
        engine=Engine([[common],[common],[],[],[]]);engine.ocr.predict=lambda image:(_ for _ in ()).throw(RuntimeError('synthetic-baseline-failure'))
        with self.assertRaises(RuntimeError):worker._predictions(engine,self.image,True,{})
    def test_default_and_explicit_false_keep_original_legacy_engine_calls_and_output(self):
        calls=[];box=detection((10,12,55,28));engine=O()
        def legacy(image):calls.append(image.bytes());return [O(detection=box,ocr=text())]
        engine.predict=legacy
        a=worker.recognize(engine,self.body());b=worker.recognize(engine,self.body(_historical_detail=False))
        self.assertEqual(a,b);self.assertEqual(calls,[expected(0,0,200,100)]*2)
        self.assertEqual(set(a[0]),{'plate','confidence','box','snapshot','ocr_confidence','detector_confidence'})


if __name__=='__main__':unittest.main()
