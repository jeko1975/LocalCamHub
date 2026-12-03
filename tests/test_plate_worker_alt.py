# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Test dell'adattatore plate_worker_alt con motori finti: nessun modello, nessuna immagine reale."""
import base64
import json
import unittest

from localcamhub_app.plates import plate_worker_alt as alt


class FakeImage:
    """Immagine finta: solo forma e ritaglio, come serve al protocollo."""
    def __init__(self, height, width, origin=(0, 0)):
        self.shape = (height, width, 3)
        self.origin = origin

    def __getitem__(self, key):
        rows, cols = key
        top, bottom, _ = rows.indices(self.shape[0])
        left, right, _ = cols.indices(self.shape[1])
        return FakeImage(max(0, bottom - top), max(0, right - left), (self.origin[0] + top, self.origin[1] + left))


class FakeDetector:
    def __init__(self, boxes):
        self.boxes = boxes
        self.calls = []

    def predict(self, image):
        self.calls.append(image.shape[:2])
        oy, ox = image.origin
        h, w = image.shape[:2]
        found = []
        for score, (x1, y1, x2, y2) in self.boxes:  # coordinate assolute del fotogramma
            if x1 >= ox and y1 >= oy and x2 <= ox + w and y2 <= oy + h:
                found.append((score, (x1 - ox, y1 - oy, x2 - ox, y2 - oy)))
        return found


class FakeRecognizer:
    def __init__(self, result):
        self.result = result
        self.crops = []

    def predict(self, crop):
        self.crops.append((crop.origin, crop.shape[:2]))
        return self.result


SIZES = {b'img': (100, 200), b'hr': (200, 400), b'bad': (150, 400), b'small': (50, 100)}


class FakeEngine(alt.Engine):
    def __init__(self, detector, recognizer, score='ocr'):
        super().__init__(detector, recognizer, score)

    def decode(self, raw):
        return FakeImage(*SIZES[raw]) if raw in SIZES else None

    def snapshot(self, plate):
        return 'S%dx%d' % plate.shape[:2]


def body(**extra):
    data = {'image': base64.b64encode(b'img').decode(), 'roi': [0, 0, 1, 1]}
    data.update(extra)
    return data


SEVEN = ('AB123CD', [.9] * 7, [[[c, .9], ['8', .05], ['0', .01]] for c in 'AB123CD'])


class DecodeTests(unittest.TestCase):
    def test_slots_drop_pad_and_keep_top3(self):
        alphabet = 'AB8_'
        rows = [[.7, .1, .15, .05], [.1, .2, .6, .1], [0, 0, .01, .99]]
        text, probs, alts = alt.decode_slots(rows, alphabet)
        self.assertEqual(text, 'A8')
        self.assertEqual(probs, [.7, .6])
        self.assertEqual(alts[0], [['A', .7], ['8', .15], ['B', .1]])
        self.assertEqual(len(alts[1]), 3)

    def test_ctc_collapses_runs_and_merges_case(self):
        labels = ['<blank>', 'a', 'A', 'B', '1', ' ']
        rows = [
            [.1, .5, .3, .05, .05, 0],   # 'a'+'A' -> A (0.8)
            [.1, .6, .2, .05, .05, 0],   # stesso simbolo: non ripetuto
            [.9, .02, .02, .03, .03, 0],  # blank
            [.1, .05, .05, .7, .1, 0],   # B
            [.8, .05, .05, .05, .05, 0],  # blank
            [.1, .05, .05, .1, .7, 0],   # 1
        ]
        text, probs, alts = alt.decode_ctc(rows, labels)
        self.assertEqual(text, 'AB1')
        self.assertEqual(probs[0], .8)
        self.assertEqual(alts[0][0], ['A', .8])
        self.assertTrue(all(len(a) <= 3 for a in alts))
        self.assertEqual(len(probs), len(text))

    def test_ctc_repeated_character_needs_blank(self):
        labels = ['<blank>', '7']
        rows = [[.1, .9], [.9, .1], [.1, .9], [.2, .8]]
        self.assertEqual(alt.decode_ctc(rows, labels)[0], '77')

    def test_merge_boxes_and_views(self):
        kept = alt.merge_boxes([(.5, (0, 0, 10, 10)), (.9, (1, 1, 10, 10)), (.4, (50, 50, 60, 60))])
        self.assertEqual([k[0] for k in kept], [.9, .4])
        self.assertEqual(len(alt.views(100, 50, False)), 1)
        self.assertEqual(alt.views(100, 50, True)[-1], (40, 20, 100, 50))
        ratio, left, top, nw, nh = alt.letterbox_geometry(1080, 1920, 640)
        self.assertEqual((nw, nh, left), (640, 360, 0))
        self.assertEqual(top, 140)


class ProtocolTests(unittest.TestCase):
    def test_item_has_agreed_optional_fields(self):
        engine = FakeEngine(FakeDetector([(.6, (20, 10, 60, 30))]), FakeRecognizer(SEVEN))
        items = alt.recognize(engine, body())
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item['plate'], 'AB123CD')
        self.assertEqual(item['confidence'], .9)  # predefinito: confidenza OCR
        self.assertEqual(item['detector_confidence'], .6)
        self.assertEqual(item['ocr_confidence'], .9)
        self.assertEqual(item['min_char_prob'], .9)
        self.assertEqual(item['box'], [.1, .1, .3, .3])
        self.assertEqual(item['snapshot'], 'S20x40')
        self.assertEqual(len(item['char_probs']), 7)
        self.assertEqual(len(item['alternatives']), 7)
        self.assertEqual(item['alternatives'][0][0], ['A', .9])

    def test_min_score_matches_original_worker(self):
        engine = FakeEngine(FakeDetector([(.6, (20, 10, 60, 30))]), FakeRecognizer(SEVEN), score='min')
        self.assertEqual(alt.recognize(engine, body())[0]['confidence'], .6)
        with self.assertRaises(ValueError):
            alt.Engine(None, None, 'max')

    def test_high_resolution_frame_feeds_ocr_and_snapshot(self):
        recognizer = FakeRecognizer(SEVEN)
        engine = FakeEngine(FakeDetector([(.7, (20, 10, 60, 30))]), recognizer)
        items = alt.recognize(engine, body(image_hr=base64.b64encode(b'hr').decode()))
        self.assertEqual(recognizer.crops, [((20, 40), (40, 80))])  # stessa zona, coordinate x2
        self.assertEqual(items[0]['box'], [.1, .1, .3, .3])  # box sempre normalizzato
        self.assertEqual(items[0]['snapshot'], 'S40x80')

    def test_incoherent_high_resolution_frame_is_rejected(self):
        engine = FakeEngine(FakeDetector([(.7, (20, 10, 60, 30))]), FakeRecognizer(SEVEN))
        for value in (b'bad', b'small', b'other'):
            line = json.dumps(body(image_hr=base64.b64encode(value).decode()))
            self.assertEqual(alt.handle(engine, line), {'error': 'Analisi non disponibile.'})

    def test_roi_offsets_boxes(self):
        engine = FakeEngine(FakeDetector([(.9, (110, 60, 150, 80)), (.9, (10, 10, 50, 30))]), FakeRecognizer(SEVEN))
        items = alt.recognize(engine, body(roi=[.5, .5, 1, 1]))
        self.assertEqual(len(items), 1)  # la targa fuori zona non viene vista
        self.assertEqual(items[0]['box'], [.55, .6, .75, .8])

    def test_short_text_is_dropped(self):
        engine = FakeEngine(FakeDetector([(.9, (20, 10, 60, 30))]), FakeRecognizer(('AB1', [.9] * 3, [[]] * 3)))
        self.assertEqual(alt.recognize(engine, body()), [])

    def test_detail_uses_five_views_and_deduplicates(self):
        detector = FakeDetector([(.9, (10, 10, 50, 30))])
        engine = FakeEngine(detector, FakeRecognizer(SEVEN))
        metrics = {}
        items = alt.recognize(engine, body(_historical_detail=True), metrics=metrics)
        self.assertEqual(metrics['detector_calls'], 5)
        self.assertEqual(len(detector.calls), 5)
        self.assertEqual(len(items), 1)

    def test_invalid_requests_give_generic_error(self):
        engine = FakeEngine(FakeDetector([]), FakeRecognizer(SEVEN))
        for line in ('not json', json.dumps(body(roi=[.5, 0, .4, 1])), json.dumps(body(_debug_metrics='yes')),
                     json.dumps({'image': base64.b64encode(b'other').decode()})):
            self.assertEqual(alt.handle(engine, line), {'error': 'Analisi non disponibile.'})

    def test_debug_metrics_are_returned(self):
        engine = FakeEngine(FakeDetector([(.9, (20, 10, 60, 30))]), FakeRecognizer(SEVEN))
        result = alt.handle(engine, json.dumps(body(_debug_metrics=True)))
        self.assertEqual(result['metrics'], {'detector_calls': 1, 'ocr_calls': 1})
        self.assertEqual(result['items'][0]['plate'], 'AB123CD')


if __name__ == '__main__':
    unittest.main()
