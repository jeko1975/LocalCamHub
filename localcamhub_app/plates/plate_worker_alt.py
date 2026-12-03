# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Worker targhe alternativo: detector e OCR ONNX componibili, stesso protocollo pipe JSON di plate_worker.py.

Non sostituisce plate_worker.py: e' un adattatore separato per provare in produzione le
combinazioni valutate in docs/PLATE_ALPR_ALTERNATIVES.md. Dipende solo da onnxruntime,
OpenCV e NumPy (niente torch, niente fast-alpr). I modelli restano fuori dal repository.

Layout di --models (tutti i file obbligatori sono verificati all'avvio):
  alt_engine.json  {"detector": {"kind": "yolo_v9_e2e"|"ultralytics", "file": ..., "size": 384|640, "conf": 0.45},
                    "ocr": {"kind": "slots"|"ctc", "file": ..., "alphabet": ... | "dict": ..., "height": 48,
                            "max_width": 320, "pad": "_", "width": 128},
                    "score": "ocr"|"min"}
I percorsi in alt_engine.json sono relativi a --models.

Richiesta: come plate_worker.py (image, roi, _historical_detail, _debug_metrics) piu' il campo
opzionale image_hr: lo stesso fotogramma a piena risoluzione. Il detector lavora su image,
l'OCR e la miniatura sul ritaglio corrispondente di image_hr (sulle telecamere 4K e' la
differenza maggiore misurata, vedi docs/PLATE_ALPR_ALTERNATIVES.md).

Ogni lettura restituisce i campi del worker originale (plate, confidence, box, snapshot) piu'
i campi opzionali concordati: char_probs[i] (probabilita' del carattere scelto) e
alternatives[i] (fino a 3 coppie [carattere, probabilita'], solo A-Z/0-9, decrescenti), e
detector_confidence, ocr_confidence, min_char_prob. Con score="ocr" (predefinito) confidence e'
la confidenza OCR; con score="min" e' min(detector, OCR) come in plate_worker.py.
"""
import argparse
import base64
import json
import math
import re
import sys
from pathlib import Path

ALNUM = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'
MAX_IMAGE = 3 * 1024 ** 2
MAX_IMAGE_HR = 6 * 1024 ** 2
MAX_LINE = 12 * 1024 ** 2
MAX_ITEMS = 32


# ---------------------------------------------------------------- decodifica pura (testabile)

def _top(dist, k=3):
    return [[c, round(float(p), 4)] for c, p in sorted(dist.items(), key=lambda kv: (-kv[1], kv[0]))[:k]]


def decode_slots(probabilities, alphabet, pad='_'):
    """Decodifica a slot fissi (fast-plate-ocr): argmax per slot, i pad vengono scartati."""
    text, char_probs, alternatives = '', [], []
    for row in probabilities:
        row = [float(v) for v in row]
        best = max(range(len(row)), key=row.__getitem__)
        char = alphabet[best]
        if char == pad:
            continue
        if char.upper() not in ALNUM:
            continue
        text += char.upper()
        char_probs.append(round(row[best], 4))
        alternatives.append(_top({c.upper(): row[i] for i, c in enumerate(alphabet) if c.upper() in ALNUM and len(c) == 1}))
    return text, char_probs, alternatives


def decode_ctc(probabilities, labels):
    """Decodifica CTC greedy (indice 0 = blank). Per ogni carattere emesso usa il passo di picco
    della sua sequenza; maiuscole e minuscole della stessa lettera vengono sommate."""
    groups = {}
    for i, label in enumerate(labels):
        up = str(label).upper()
        if i and len(up) == 1 and up in ALNUM:
            groups.setdefault(up, []).append(i)
    rows = [[float(v) for v in row] for row in probabilities]
    best = [max(range(len(r)), key=r.__getitem__) for r in rows]
    text, char_probs, alternatives = '', [], []
    t = 0
    while t < len(best):
        index = best[t]
        end = t
        while end + 1 < len(best) and best[end + 1] == index:
            end += 1
        if index:
            peak = max(range(t, end + 1), key=lambda s: rows[s][index])
            char = str(labels[index]).upper()
            if len(char) == 1 and char in ALNUM:
                dist = {c: sum(rows[peak][i] for i in ids) for c, ids in groups.items()}
                text += char
                char_probs.append(round(min(1.0, dist[char]), 4))
                alternatives.append(_top({c: min(1.0, p) for c, p in dist.items()}))
        t = end + 1
    return text, char_probs, alternatives


def letterbox_geometry(height, width, size):
    ratio = min(size / height, size / width)
    new_h, new_w = round(height * ratio), round(width * ratio)
    return ratio, (size - new_w) // 2, (size - new_h) // 2, new_w, new_h


def _iou(a, b):
    inter = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0


def merge_boxes(proposals, threshold=0.4, limit=MAX_ITEMS):
    """NMS semplice su (confidenza, (x1,y1,x2,y2)); stabile a parita' di confidenza."""
    kept = []
    for confidence, box in sorted(proposals, key=lambda p: -p[0]):
        if all(_iou(box, other) < threshold for _, other in kept):
            kept.append((confidence, box))
        if len(kept) >= limit:
            break
    return kept


def views(width, height, detail):
    """Intero fotogramma e, in modalita' storica, quattro riquadri al 60% (come plate_worker.py)."""
    result = [(0, 0, width, height)]
    if detail:
        for fx, fy in ((0, 0), (.4, 0), (0, .4), (.4, .4)):
            result.append((round(fx * width), round(fy * height),
                           min(width, round((fx + .6) * width)), min(height, round((fy + .6) * height))))
    return result


# ---------------------------------------------------------------- motori ONNX

class _Session:
    def __init__(self, path):
        import onnxruntime as ort
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(path), sess_options=options, providers=['CPUExecutionProvider'])
        self.input = self.session.get_inputs()[0].name

    def run(self, tensor):
        return self.session.run(None, {self.input: tensor})


class Detector:
    def __init__(self, path, kind, size, conf):
        if kind not in ('yolo_v9_e2e', 'ultralytics'):
            raise ValueError('Detector non supportato.')
        self.model = _Session(path)
        self.kind, self.size, self.conf = kind, int(size), float(conf)

    def predict(self, image):
        import cv2
        import numpy as np
        h, w = image.shape[:2]
        ratio, left, top, new_w, new_h = letterbox_geometry(h, w, self.size)
        canvas = np.full((self.size, self.size, 3), 114, np.uint8)
        canvas[top:top + new_h, left:left + new_w] = cv2.resize(image, (new_w, new_h))
        tensor = canvas[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0
        output = self.model.run(tensor)[0]
        boxes = []
        if self.kind == 'yolo_v9_e2e':
            rows = [(float(r[6]), float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in output]
        else:
            data = output[0]
            rows = [(float(s), float(cx - bw / 2), float(cy - bh / 2), float(cx + bw / 2), float(cy + bh / 2))
                    for cx, cy, bw, bh, s in data.T if s >= self.conf]
        for score, x1, y1, x2, y2 in rows:
            if not math.isfinite(score) or not self.conf <= score <= 1:
                continue
            boxes.append((score, ((x1 - left) / ratio, (y1 - top) / ratio, (x2 - left) / ratio, (y2 - top) / ratio)))
        return merge_boxes(boxes, 0.5)


class Recognizer:
    def __init__(self, path, kind, alphabet=None, labels=None, height=48, max_width=320, width=128, pad='_'):
        if kind not in ('slots', 'ctc'):
            raise ValueError('OCR non supportato.')
        self.model = _Session(path)
        self.kind, self.alphabet, self.labels, self.pad = kind, alphabet, labels, pad
        self.height, self.max_width, self.width = int(height), int(max_width), int(width)

    def predict(self, crop):
        import cv2
        import numpy as np
        if self.kind == 'slots':
            tensor = cv2.resize(crop, (self.width, self.height))[:, :, ::-1][None].copy()
            return decode_slots(self.model.run(tensor)[0][0], self.alphabet, self.pad)
        h, w = crop.shape[:2]
        new_w = max(16, min(self.max_width, math.ceil(self.height * w / max(1, h))))
        x = cv2.resize(crop, (new_w, self.height)).astype(np.float32)
        tensor = ((x / 255.0 - .5) / .5).transpose(2, 0, 1)[None]
        return decode_ctc(self.model.run(tensor)[0][0], self.labels)


class Engine:
    """Detector + OCR; decodifica e miniatura stanno qui per poterle sostituire nei test."""
    def __init__(self, detector, recognizer, score='ocr'):
        if score not in ('ocr', 'min'):
            raise ValueError('Regola di confidenza non valida.')
        self.detector, self.recognizer, self.score = detector, recognizer, score

    @staticmethod
    def decode(raw):
        import cv2
        import numpy as np
        return cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)

    @staticmethod
    def snapshot(plate):
        import cv2
        if plate.shape[1] > 800:
            plate = cv2.resize(plate, (800, max(1, round(plate.shape[0] * 800 / plate.shape[1]))))
        ok, jpeg = cv2.imencode('.jpg', plate, [cv2.IMWRITE_JPEG_QUALITY, 90])
        return base64.b64encode(jpeg).decode() if ok and len(jpeg) <= 512 * 1024 else ''


def load(models):
    models = Path(models)
    spec = json.loads((models / 'alt_engine.json').read_text(encoding='utf-8'))
    det, ocr = spec['detector'], spec['ocr']
    det_path, ocr_path = models / det['file'], models / ocr['file']
    if not det_path.is_file() or not ocr_path.is_file():
        raise ValueError('Modelli locali assenti.')
    detector = Detector(det_path, det['kind'], det.get('size', 640), det.get('conf', .45))
    if ocr['kind'] == 'ctc':
        chars = [line.rstrip('\r\n') for line in (models / ocr['dict']).read_text(encoding='utf-8').splitlines()]
        recognizer = Recognizer(ocr_path, 'ctc', labels=['<blank>'] + chars + [' '],
                                height=ocr.get('height', 48), max_width=ocr.get('max_width', 320))
    else:
        recognizer = Recognizer(ocr_path, 'slots', alphabet=ocr['alphabet'], height=ocr.get('height', 64),
                                width=ocr.get('width', 128), pad=ocr.get('pad', '_'))
    return Engine(detector, recognizer, spec.get('score', 'ocr'))


# ---------------------------------------------------------------- protocollo

def _private_flag(body, key):
    value = body.get(key, False)
    if type(value) is not bool:
        raise ValueError('Opzione privata non valida.')
    return value


def _decode(engine, value, limit):
    raw = base64.b64decode(value, validate=True)
    if len(raw) > limit:
        raise ValueError('Immagine troppo grande.')
    image = engine.decode(raw)
    if image is None or image.shape[0] > 4096 or image.shape[1] > 4096:
        raise ValueError('Immagine non valida.')
    return image


def _high_resolution(engine, body, image):
    """Fotogramma opzionale a piena risoluzione (stessa inquadratura): il detector lavora
    sull'immagine ridotta, l'OCR e la miniatura sul ritaglio corrispondente in alta risoluzione."""
    if 'image_hr' not in body:
        return image, 1.0
    full = _decode(engine, body['image_hr'], MAX_IMAGE_HR)
    h, w = image.shape[:2]
    fh, fw = full.shape[:2]
    scale = fw / w
    if scale < 1 or abs(fh / h - scale) > .01 * scale + 1 / h:
        raise ValueError('Fotogramma ad alta risoluzione non coerente.')
    return full, scale


def recognize(engine, body, *, metrics=None):
    detail = _private_flag(body, '_historical_detail')
    _private_flag(body, '_debug_metrics')
    image = _decode(engine, body['image'], MAX_IMAGE)
    full, scale = _high_resolution(engine, body, image)
    h, w = image.shape[:2]
    x1, y1, x2, y2 = body.get('roi', [0, 0, 1, 1])
    if not 0 <= x1 < x2 <= 1 or not 0 <= y1 < y2 <= 1:
        raise ValueError('Zona non valida.')
    left, top = int(x1 * w), int(y1 * h)
    crop = image[top:max(top + 1, int(y2 * h)), left:max(left + 1, int(x2 * w))]
    ch, cw = crop.shape[:2]
    proposals = []
    for vl, vt, vr, vb in views(cw, ch, detail):
        if metrics is not None:
            metrics['detector_calls'] = metrics.get('detector_calls', 0) + 1
        for score, (bx1, by1, bx2, by2) in engine.detector.predict(crop[vt:vb, vl:vr]):
            box = (max(vl, bx1 + vl), max(vt, by1 + vt), min(vr, bx2 + vl), min(vb, by2 + vt))
            if box[2] - box[0] >= 4 and box[3] - box[1] >= 2:
                proposals.append((score, box))
    items = []
    for score, (bx1, by1, bx2, by2) in merge_boxes(proposals, 0.4):
        px1, py1 = max(0, int(bx1 + left)), max(0, int(by1 + top))
        px2, py2 = min(w, int(math.ceil(bx2 + left))), min(h, int(math.ceil(by2 + top)))
        if px2 <= px1 or py2 <= py1:
            continue
        if metrics is not None:
            metrics['ocr_calls'] = metrics.get('ocr_calls', 0) + 1
        fh, fw = full.shape[:2]
        plate = full[max(0, int(py1 * scale)):min(fh, int(math.ceil(py2 * scale))),
                     max(0, int(px1 * scale)):min(fw, int(math.ceil(px2 * scale)))]
        text, char_probs, alternatives = engine.recognizer.predict(plate)
        if not 5 <= len(text) <= 12 or len(char_probs) != len(text):
            continue
        ocr_conf = sum(char_probs) / len(char_probs)
        detector_conf = float(score)
        # La confidenza del detector misura "e' una targa", non "la lettura e' giusta": con
        # score="min" si torna al comportamento di plate_worker.py (min dei due).
        confidence = min(detector_conf, ocr_conf) if engine.score == 'min' else ocr_conf
        if not all(math.isfinite(v) and 0 <= v <= 1 for v in (confidence, detector_conf)):
            continue
        items.append({'plate': text, 'confidence': round(confidence, 4), 'box': [px1 / w, py1 / h, px2 / w, py2 / h],
                      'snapshot': engine.snapshot(plate), 'char_probs': char_probs, 'alternatives': alternatives,
                      'detector_confidence': round(detector_conf, 4), 'ocr_confidence': round(ocr_conf, 4),
                      'min_char_prob': min(char_probs)})
    if detail:
        unique = []
        for item in sorted(items, key=lambda v: v['confidence'], reverse=True):
            if not any(item['plate'] == old['plate'] and _iou(item['box'], old['box']) >= .5 for old in unique):
                unique.append(item)
        items = unique
    return items


def handle(engine, line):
    try:
        if len(line) > MAX_LINE:
            raise ValueError()
        body = json.loads(line)
        debug = _private_flag(body, '_debug_metrics')
        metrics = {} if debug else None
        result = {'items': recognize(engine, body, metrics=metrics)}
        if debug:
            result['metrics'] = metrics
    except Exception:
        result = {'error': 'Analisi non disponibile.'}
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--models', type=Path, required=True)
    args = parser.parse_args()
    engine = load(args.models)
    print(json.dumps({'ready': True, 'capabilities': {'_historical_detail': True, '_debug_metrics': True,
                                                      'alternatives': True, 'image_hr': True}}), flush=True)
    for line in sys.stdin:
        print(json.dumps(handle(engine, line)), flush=True)


if __name__ == '__main__':
    main()
