# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Lettura targhe locale: worker opzionale, modelli esterni, protocollo solo immagini."""
import argparse
import base64
import json
import math
import re
import sys
from pathlib import Path


# Defaults equal the models shipped so far: an exe started with only --models
# and no worker.json behaves exactly as before.
DEFAULTS={'detector':'yolo-v9-t-384-license-plates-end2end.onnx','ocr':'cct_xs_v2_global.onnx','ocr_config':None,'detector_threshold':.45}
SETTINGS_FILE='worker.json'
_ALNUM=re.compile('[A-Z0-9]')
MAX_IMAGE=3*1024**2
# Optional native-resolution copy of the same frame (4K cameras): OCR and the
# plate thumbnail read the box from it, the detector keeps the reduced image.
MAX_IMAGE_HR=8*1024**2
MAX_LINE=16*1024**2

def _model_name(value,suffixes):
    # Plain file names inside plate-models/<kind>/ only: no paths, no traversal.
    if not isinstance(value,str) or not value or value!=Path(value).name or value in ('.','..') or Path(value).suffix.lower() not in suffixes:raise ValueError('Nome modello non valido.')
    return value

def settings(models,overrides=None):
    """Model names and detector threshold: defaults < plate-models/worker.json < command line."""
    values=dict(DEFAULTS);models=Path(models);file=models/SETTINGS_FILE
    if file.is_file():
        data=json.loads(file.read_text(encoding='utf-8'))
        if not isinstance(data,dict) or set(data)-set(DEFAULTS):raise ValueError('worker.json non valido.')
        values.update(data)
    overrides=overrides or {}
    if set(overrides)-set(DEFAULTS):raise ValueError('Opzione worker non valida.')
    values.update({key:value for key,value in overrides.items() if value is not None})
    values['detector']=_model_name(values['detector'],('.onnx',));values['ocr']=_model_name(values['ocr'],('.onnx',))
    if values['ocr_config'] is None:
        stem=Path(values['ocr']).stem;names=(stem+'_plate_config.yaml',stem+'_config.yaml')
        values['ocr_config']=next((name for name in names if (models/'ocr'/name).is_file()),names[0])
    values['ocr_config']=_model_name(values['ocr_config'],('.yaml','.yml'))
    threshold=values['detector_threshold']
    if type(threshold) not in (int,float) or not math.isfinite(threshold) or not 0<threshold<1:raise ValueError('Soglia detector non valida.')
    values['detector_threshold']=float(threshold)
    return values

def _decode_slots(probabilities,alphabet,pad_char):
    """Per-slot decoding identical to fast-plate-ocr (argmax, trailing pad removed),
    keeping the top alternatives that DefaultOCR.predict discards."""
    text=[];maxima=[];slots=[]
    for row in probabilities:
        row=[float(value) for value in row]
        order=sorted(range(len(row)),key=lambda index:-row[index])
        text.append(alphabet[order[0]]);maxima.append(row[order[0]])
        slots.append((alphabet[order[0]],row[order[0]],[(alphabet[index],row[index]) for index in order if _ALNUM.fullmatch(alphabet[index].upper())][:3]))
    plate=''.join(text)
    if pad_char:plate=plate.rstrip(pad_char)
    return plate,maxima,slots

class ProbabilityOCR:
    """Drop-in for fast_alpr DefaultOCR: same text and confidence list, plus `slots`.
    Any failure on the probability path falls back to the wrapped OCR unchanged."""
    def __init__(self,base):
        self.base=base;self.recognizer=base.ocr_model;self.config=self.recognizer.config
        from fast_plate_ocr.core.process import resize_image
        self._resize=resize_image
    def _probabilities(self,crop):
        import cv2
        import numpy as np
        config=self.config
        mode=config.image_color_mode
        image=cv2.cvtColor(crop,cv2.COLOR_BGR2GRAY) if mode=='grayscale' else cv2.cvtColor(crop,cv2.COLOR_BGR2RGB) if mode=='rgb' else crop
        frame=self._resize(image,config.img_height,config.img_width,image_color_mode=config.image_color_mode,keep_aspect_ratio=config.keep_aspect_ratio,interpolation_method=config.interpolation,padding_color=config.padding_color)
        output=self.recognizer.model.run([self.recognizer.plate_output_name],{'input':np.expand_dims(frame,0).astype(np.uint8)})[0]
        return output.reshape((-1,config.max_plate_slots,len(config.alphabet)))[0]
    def predict(self,crop):
        if crop is None:return None
        from types import SimpleNamespace as Object
        try:
            plate,maxima,slots=_decode_slots(self._probabilities(crop),self.config.alphabet,self.config.pad_char)
            return Object(text=plate,confidence=maxima,region=None,region_confidence=None,slots=slots)
        except Exception:return self.base.predict(crop)

def load(models,options=None):
    import onnxruntime as ort
    from open_image_models import create_detector
    from fast_alpr import ALPR
    options=options or settings(models)
    session=ort.SessionOptions();session.intra_op_num_threads=1;session.inter_op_num_threads=1
    detector=models/'detector'/options['detector']
    ocr=models/'ocr'/options['ocr'];config=models/'ocr'/options['ocr_config']
    if not all(p.is_file() for p in (detector,ocr,config)):raise ValueError('Modelli locali assenti.')
    engine=create_detector(detector,backend='yolo_v9',class_labels=['License Plate'],conf_thresh=options['detector_threshold'],providers=['CPUExecutionProvider'],sess_options=session)
    alpr=ALPR(detector=engine,ocr_model=None,ocr_model_path=ocr,ocr_config_path=config,ocr_device='cpu',ocr_providers=['CPUExecutionProvider'],ocr_sess_options=session)
    try:alpr.ocr=ProbabilityOCR(alpr.ocr)
    except Exception:pass
    return alpr



def _private_flag(body,key):
    value=body.get(key,False)
    if type(value) is not bool:raise ValueError('Opzione privata non valida.')
    return value

def _iou(first,second):
    a=first['box'];b=second['box']
    intersection=max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
    union=(a[2]-a[0])*(a[3]-a[1])+(b[2]-b[0])*(b[3]-b[1])-intersection
    return intersection/union if union>0 else 0

def _high_resolution(body,image):
    """Lazy loader of the optional `image_hr`: (native image, scale) or None.

    The size bound is checked before any inference; the 4K decode happens only
    when the detector proposed at least one box, so frames without candidates
    cost the same as before."""
    if 'image_hr' not in body:return None
    value=body['image_hr']
    if not isinstance(value,str):raise ValueError('Immagine non valida.')
    raw=base64.b64decode(value,validate=True)
    if len(raw)>MAX_IMAGE_HR:raise ValueError('Immagine troppo grande.')
    height,width=image.shape[:2];cache=[]
    def load():
        if not cache:
            import cv2
            import numpy as np
            full=cv2.imdecode(np.frombuffer(raw,dtype=np.uint8),cv2.IMREAD_COLOR)
            if full is None or full.shape[0]>4096 or full.shape[1]>4096:raise ValueError('Immagine non valida.')
            scale=full.shape[1]/width
            # Same framing only: an unrelated or cropped frame would misplace every box.
            if scale<1 or abs(full.shape[0]/height-scale)>.01*scale+1/height:raise ValueError('Fotogramma ad alta risoluzione non coerente.')
            cache.append((full,scale))
        return cache[0]
    return load

def _native_crop(native,x1,y1,x2,y2):
    """Box in reduced-image pixels -> the same window in the native frame."""
    full,scale=native()
    height,width=full.shape[:2]
    return full[max(0,int(y1*scale)):min(height,math.ceil(y2*scale)),max(0,int(x1*scale)):min(width,math.ceil(x2*scale))]

def _predictions(engine,crop,detail,metrics,native=None,origin=(0,0)):
    # Legacy keeps the existing ALPR API and exactly one predict call.
    if not detail and native is None:
        if metrics is not None:metrics['legacy_alpr_calls']=1
        return engine.predict(crop)[:32]
    # Only the private historical caller opts in. OCR has a global 32-crop
    # budget; five ALPR.predict calls would perform OCR before that bound.
    # With `image_hr` the single legacy view uses the same split path, so that
    # OCR can read the native pixels of each box.
    if not hasattr(engine,'detector') or not hasattr(engine,'ocr'):
        raise ValueError('Motore storico dettagliato non disponibile.')
    from types import SimpleNamespace as Object
    height,width=crop.shape[:2];baseline=[];detail_proposals=[]
    views=[(0,0,width,height)]
    for x,y in ((0,0),(.4,0),(0,.4),(.4,.4)) if detail else ():
        views.append((round(x*width),round(y*height),min(width,round((x+.6)*width)),min(height,round((y+.6)*height))))
    for index,(left,top,right,bottom) in enumerate(views):
        if metrics is not None:metrics['detector_calls']=metrics.get('detector_calls',0)+1
        try:detections=engine.detector.predict(crop[top:bottom,left:right])[:32]
        except Exception:
            if index==0:raise
            if metrics is not None:metrics['detail_pass_errors']=metrics.get('detail_pass_errors',0)+1
            continue
        for detection in detections:
            try:
                box=detection.bounding_box
                confidence=float(detection.confidence)
                if not math.isfinite(confidence) or not 0<=confidence<=1:continue
                # Clip to the tile first, then map into the entire configured ROI.
                x1=max(left,min(right,int(box.x1)+left));y1=max(top,min(bottom,int(box.y1)+top))
                x2=max(left,min(right,int(box.x2)+left));y2=max(top,min(bottom,int(box.y2)+top))
            except (AttributeError,TypeError,ValueError,OverflowError):
                if metrics is not None:metrics['invalid_detector_proposals']=metrics.get('invalid_detector_proposals',0)+1
                continue
            if x2<=x1 or y2<=y1:continue
            (baseline if index==0 else detail_proposals).append((confidence,(x1,y1,x2,y2)))
    result=[]
    # Preserve every unique full-ROI crop before spending the remaining
    # crop budget on detail. Crowded tiles cannot evict baseline windows.
    # Equal integer windows in this same BGR ROI are the exact same OCR
    # input. Keep baseline positions, but retain the strongest detector vote
    # from every view of that window before allocating the OCR-call budget.
    confidence_by_box={};baseline_boxes=[];detail_boxes=[]
    for proposals,order in ((baseline,baseline_boxes),(detail_proposals,detail_boxes)):
        for confidence,box in proposals:
            if box not in confidence_by_box:
                order.append(box);confidence_by_box[box]=confidence
            else:confidence_by_box[box]=max(confidence_by_box[box],confidence)
    selected_boxes=baseline_boxes+sorted(detail_boxes,key=confidence_by_box.__getitem__,reverse=True)[:max(0,32-len(baseline_boxes))]
    selected=[(confidence_by_box[box],box) for box in selected_boxes]
    for index,(confidence,(x1,y1,x2,y2)) in enumerate(selected):
        if metrics is not None:metrics['ocr_calls']=metrics.get('ocr_calls',0)+1
        # An invalid native frame is a caller error: it fails the request, it is
        # never downgraded to a silent per-crop OCR error.
        if native is None:pixels=crop[y1:y2,x1:x2]
        else:
            pixels=_native_crop(native,x1+origin[0],y1+origin[1],x2+origin[0],y2+origin[1])
            if metrics is not None:metrics['native_ocr_calls']=metrics.get('native_ocr_calls',0)+1
        try:ocr=engine.ocr.predict(pixels)
        except Exception:
            if index<len(baseline_boxes):raise
            if metrics is not None:metrics['detail_ocr_errors']=metrics.get('detail_ocr_errors',0)+1
            continue
        result.append(Object(detection=Object(confidence=confidence,bounding_box=Object(x1=x1,y1=y1,x2=x2,y2=y2)),ocr=ocr))
    return result

def _confidence_metrics(metrics,detector,ocr):
    if metrics is None:return
    for name,value in (('detector',detector),('ocr',ocr)):
        if not math.isfinite(value):
            metrics['nonfinite_confidence']=metrics.get('nonfinite_confidence',0)+1
            continue
        group=metrics.setdefault(name,{'count':0,'minimum':1.0,'maximum':0.0,'sum':0.0,'below_0_8':0})
        group['count']+=1;group['minimum']=min(group['minimum'],value);group['maximum']=max(group['maximum'],value)
        group['sum']=round(group['sum']+value,6);group['below_0_8']+=int(value<.8)

def _character_detail(ocr,text):
    """Optional per-character fields; {} when the OCR gives no usable slot data.
    alternatives[i] = up to 3 [character, probability] (A-Z/0-9 only, decreasing),
    char_probs[i] = probability of the chosen character text[i]."""
    slots=getattr(ocr,'slots',None)
    if not isinstance(slots,(list,tuple)):return {}
    try:
        kept=[slot for slot in slots if _ALNUM.fullmatch(str(slot[0]).upper())]
        if ''.join(str(slot[0]).upper() for slot in kept)!=text:return {}
        alternatives=[];char_probs=[]
        for chosen,probability,top in kept:
            values=[float(probability)]+[float(value) for _,value in top]
            if not all(math.isfinite(value) and 0<=value<=1 for value in values):return {}
            char_probs.append(round(float(probability),4))
            alternatives.append([[str(character).upper(),round(float(value),4)] for character,value in top[:3]])
        return {'char_probs':char_probs,'alternatives':alternatives}
    except (TypeError,ValueError,IndexError,OverflowError):return {}

def recognize(engine,body,*,metrics=None):
    import cv2
    import numpy as np
    detail=_private_flag(body,'_historical_detail')
    _private_flag(body,'_debug_metrics')
    raw=base64.b64decode(body['image'],validate=True)
    if len(raw)>MAX_IMAGE:raise ValueError('Immagine troppo grande.')
    if 'image_hr' in body and (not isinstance(body['image_hr'],str) or len(body['image_hr'])>MAX_IMAGE_HR*4//3+4):raise ValueError('Immagine troppo grande.')
    image=cv2.imdecode(np.frombuffer(raw,dtype=np.uint8),cv2.IMREAD_COLOR)
    if image is None or image.shape[0]>4096 or image.shape[1]>4096:raise ValueError('Immagine non valida.')
    native=_high_resolution(body,image)
    h,w=image.shape[:2];roi=body.get('roi',[0,0,1,1]);x1,y1,x2,y2=roi
    if not 0<=x1<x2<=1 or not 0<=y1<y2<=1:raise ValueError('Zona non valida.')
    left,top=int(x1*w),int(y1*h);crop=image[top:max(top+1,int(y2*h)),left:max(left+1,int(x2*w))]
    items=[]
    for item in _predictions(engine,crop,detail,metrics,native,(left,top)):
        if not item.ocr:continue
        text=re.sub('[^A-Z0-9]','',item.ocr.text.upper())
        if not 5<=len(text)<=12:continue
        try:
            confidence=item.ocr.confidence
            if isinstance(confidence,list):confidence=sum(confidence)/len(confidence) if confidence else 0
            detector_confidence=float(item.detection.confidence);confidence=float(confidence)
            if not all(math.isfinite(value) and 0<=value<=1 for value in (detector_confidence,confidence)):raise ValueError()
        except (TypeError,ValueError,OverflowError):
            if metrics is not None:metrics['invalid_confidence']=metrics.get('invalid_confidence',0)+1
            continue
        box=item.detection.bounding_box
        score=min(confidence,detector_confidence)
        _confidence_metrics(metrics,detector_confidence,confidence)
        try:x1,y1,x2,y2=max(0,int(box.x1+left)),max(0,int(box.y1+top)),min(w,int(box.x2+left)),min(h,int(box.y2+top))
        except (TypeError,ValueError,OverflowError):
            if metrics is not None:metrics['invalid_boxes']=metrics.get('invalid_boxes',0)+1
            continue
        if x2<=x1 or y2<=y1:continue
        # The thumbnail shows the pixels the OCR read: native when available.
        plate=image[y1:y2,x1:x2] if native is None else _native_crop(native,x1,y1,x2,y2)
        if plate.shape[1]>800:plate=cv2.resize(plate,(800,max(1,round(plate.shape[0]*800/plate.shape[1]))))
        ok,jpeg=cv2.imencode('.jpg',plate,[cv2.IMWRITE_JPEG_QUALITY,90])
        snapshot=base64.b64encode(jpeg).decode() if ok and len(jpeg)<=512*1024 else ''
        # 'confidence' keeps the legacy min(OCR, detector) score the server filters on;
        # the two components are optional extras for newer decision logic.
        row={'plate':text,'confidence':round(score,4),'box':[x1/w,y1/h,x2/w,y2/h],'snapshot':snapshot,'ocr_confidence':round(confidence,4),'detector_confidence':round(detector_confidence,4)}
        row.update(_character_detail(item.ocr,text))
        items.append(row)
    if detail:
        unique=[]
        for item in sorted(items,key=lambda value:value['confidence'],reverse=True):
            if not any(item['plate']==old['plate'] and _iou(item,old)>=.5 for old in unique):unique.append(item)
        items=unique
    return items


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--models',type=Path,required=True)
    # Optional overrides of plate-models/worker.json; the server passes only --models.
    parser.add_argument('--detector');parser.add_argument('--ocr');parser.add_argument('--ocr-config',dest='ocr_config')
    parser.add_argument('--detector-threshold',dest='detector_threshold',type=float)
    args=parser.parse_args()
    options=settings(args.models,{key:getattr(args,key) for key in DEFAULTS})
    engine=load(args.models,options)
    alternatives=isinstance(getattr(engine,'ocr',None),ProbabilityOCR)
    print(json.dumps({'ready':True,'capabilities':{'_historical_detail':True,'_debug_metrics':True,'alternatives':alternatives,'image_hr':True},'engine':{key:options[key] for key in DEFAULTS}}),flush=True)
    for line in sys.stdin:
        try:
            if len(line)>MAX_LINE:raise ValueError()
            body=json.loads(line);debug=_private_flag(body,'_debug_metrics');metrics={} if debug else None
            result={'items':recognize(engine,body,metrics=metrics)}
            if debug:result['metrics']=metrics
        except Exception:result={'error':'Analisi non disponibile.'}
        print(json.dumps(result),flush=True)


if __name__=='__main__':main()
