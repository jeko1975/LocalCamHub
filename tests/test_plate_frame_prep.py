# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Test della pre-elaborazione fotogrammi con sole immagini sintetiche."""
from io import BytesIO
import unittest

from PIL import Image, ImageDraw, ImageFilter

from localcamhub_app.plates import plate_frame_prep as prep


def scene(width=1920, height=1080, light=200, plate=(900, 600, 990, 620)):
    """Fondo uniforme con un rettangolo chiaro a strisce scure (una 'targa' finta)."""
    image = Image.new('RGB', (width, height), (light // 3, light // 3, light // 3))
    draw = ImageDraw.Draw(image)
    draw.rectangle(plate, fill=(light, light, light))
    for x in range(plate[0] + 4, plate[2] - 4, 8):
        draw.rectangle((x, plate[1] + 4, x + 3, plate[3] - 4), fill=(10, 10, 10))
    return image


def norm(box, size):
    return [box[0] / size[0], box[1] / size[1], box[2] / size[0], box[3] / size[1]]


class OptionsTest(unittest.TestCase):
    def test_defaults_leave_pipeline_unchanged(self):
        options = prep.PrepOptions()
        self.assertFalse(options.active)
        self.assertEqual(prep.second_pass_candidates([{'box': [.1, .1, .2, .2], 'confidence': .5}], options), [])
        image = scene(light=40)
        self.assertIs(prep.enhance(image, options.enhance), image)

    def test_invalid_options_rejected(self):
        for bad in ({'enhance': 'magic'}, {'target_width': 10}, {'margin_x': -1}, {'second_pass': 1},
                    {'max_upscale': float('nan')}, {'second_pass_max_crops': 99}):
            with self.assertRaises(ValueError):
                prep.PrepOptions(**bad)


class CropTest(unittest.TestCase):
    def test_region_contains_box_with_margin_and_stays_inside(self):
        size = (1920, 1080)
        box = norm((900, 600, 990, 620), size)
        left, top, right, bottom = prep.context_region(box, size, margin_x=.5, margin_y=1, aspect=2)
        self.assertLessEqual(left, 900 - 45 + 1)
        self.assertGreaterEqual(right, 990 + 45 - 1)
        self.assertLess(top, 600)
        self.assertGreater(bottom, 620)
        self.assertGreaterEqual((right - left) / (bottom - top), 1.0)
        self.assertLessEqual((right - left) / (bottom - top), 2.05)
        # Box sul bordo: la regione e' spostata dentro il fotogramma, non tagliata a meta'.
        edge = prep.context_region([0.97, 0.95, 1.0, 1.0], size)
        self.assertEqual(edge[2], 1920)
        self.assertEqual(edge[3], 1080)
        self.assertGreater(edge[2] - edge[0], 0.03 * 1920)

    def test_crop_upscales_and_maps_box_back(self):
        image = scene()
        box = norm((900, 600, 990, 620), image.size)
        options = prep.PrepOptions(second_pass=True, target_width=640, max_upscale=8)
        crop, mapping = prep.crop_for_ocr(image, box, options)
        self.assertEqual(crop.width, 640)
        # Il box della targa ritrovato nel ritaglio torna alle coordinate originali.
        inner = [(900 - mapping.left) / mapping.width, (600 - mapping.top) / mapping.height,
                 (990 - mapping.left) / mapping.width, (620 - mapping.top) / mapping.height]
        back = mapping.to_source(inner)
        for got, want in zip(back, box):
            self.assertAlmostEqual(got, want, places=6)

    def test_upscale_is_capped(self):
        image = scene()
        box = norm((900, 600, 990, 620), image.size)
        crop, mapping = prep.crop_for_ocr(image, box, prep.PrepOptions(target_width=4000, max_upscale=2))
        self.assertEqual(crop.width, mapping.width * 2)

    def test_normalized_box_applies_to_full_resolution_frame(self):
        small = scene()
        large = scene(3840, 2160, plate=(1800, 1200, 1980, 1240))
        box = norm((900, 600, 990, 620), small.size)
        _, low = prep.crop_for_ocr(small, box)
        _, high = prep.crop_for_ocr(large, box)
        self.assertAlmostEqual(high.width, low.width * 2, delta=2)
        self.assertAlmostEqual(high.left, low.left * 2, delta=2)

    def test_invalid_boxes_rejected(self):
        for box in ([.5, .5, .4, .6], [0, 0, 1.2, 1], [0, 0, float('nan'), 1], 'x', [0, 0, 1]):
            with self.assertRaises(ValueError):
                prep.context_region(box, (100, 100))


class SecondPassTest(unittest.TestCase):
    def test_candidates_filtered_deduplicated_and_capped(self):
        items = [
            {'box': [.10, .10, .20, .15], 'confidence': .5},
            {'box': [.10, .10, .20, .15], 'confidence': .6},   # stesso box: una sola chiamata
            {'box': [.50, .50, .70, .60], 'confidence': .4},   # piu' grande: primo
            {'box': [.30, .30, .31, .31], 'confidence': .95},  # gia' sopra soglia
            {'box': 'rotto', 'confidence': .1},
            {'box': [.80, .80, .85, .82], 'confidence': .3},
        ]
        options = prep.PrepOptions(second_pass=True, second_pass_below=.9, second_pass_max_crops=2)
        self.assertEqual(prep.second_pass_candidates(items, options), [2, 0])

    def test_merge_prefers_higher_confidence_and_maps_box(self):
        first = [{'plate': 'AB123CD', 'confidence': .55, 'box': [.4, .4, .5, .45]}]
        mapping = prep.CropMapping(left=100, top=50, width=200, height=100, source_width=1000, source_height=500)
        better = [{'plate': 'AB123CE', 'confidence': .9, 'box': [.25, .25, .75, .75]}]
        merged = prep.merge_second_pass(first, 0, better, mapping)
        self.assertEqual(merged['plate'], 'AB123CE')
        self.assertTrue(merged['second_pass'])
        self.assertEqual(merged['box'], [0.15, 0.15, 0.25, 0.25])
        worse = [{'plate': 'XX', 'confidence': .3, 'box': [.1, .1, .2, .2]}, {'confidence': 2}, 'x']
        self.assertEqual(prep.merge_second_pass(first, 0, worse, mapping), first[0])
        self.assertEqual(first[0]['plate'], 'AB123CD')


class FullResolutionFlowTest(unittest.TestCase):
    def test_split_and_requests_use_native_pixels(self):
        full = scene(3840, 2160, plate=(1800, 1200, 1980, 1240))
        first_jpeg, decoded = prep.split_frame(prep.encode(full), 1920)
        self.assertEqual(prep.decode(first_jpeg).size, (1920, 1080))
        self.assertEqual(decoded.size, (3840, 2160))
        # Il worker ha trovato il box sul fotogramma ridotto: stesso box normalizzato.
        items = [{'plate': 'AB123CD', 'confidence': .7, 'box': norm((900, 600, 990, 620), (1920, 1080))},
                 {'plate': 'ZZ999ZZ', 'confidence': .95, 'box': [.1, .1, .2, .15]}]
        requests = prep.second_pass_requests(decoded, items, prep.RECOMMENDED)
        self.assertEqual([index for index, _, _ in requests], [0])
        index, jpeg, mapping = requests[0]
        self.assertEqual(mapping.source_width, 3840)
        self.assertLessEqual(mapping.left, 1800)
        self.assertGreaterEqual(mapping.left + mapping.width, 1980)
        self.assertEqual(prep.decode(jpeg).width, min(640, mapping.width * 4))
        self.assertEqual(prep.second_pass_requests(decoded, items, prep.PrepOptions()), [])

    def test_small_frame_is_passed_through(self):
        data = prep.encode(scene(1280, 720, plate=(600, 400, 660, 414)))
        first_jpeg, decoded = prep.split_frame(data, 1920)
        self.assertIs(first_jpeg, data)
        self.assertEqual(decoded.size, (1280, 720))

    def test_recommended_settings_are_valid_and_active(self):
        self.assertTrue(prep.RECOMMENDED.active)
        self.assertEqual(prep.RECOMMENDED.enhance, 'off')
        self.assertFalse(prep.RECOMMENDED.best_frame)


class EnhanceTest(unittest.TestCase):
    def test_auto_only_on_dark_or_flat_scenes(self):
        bright = Image.new('RGB', (64, 32))
        bright.putdata([(0, 0, 0) if (x // 4) % 2 else (255, 255, 255) for y in range(32) for x in range(64)])
        self.assertFalse(prep.needs_enhance(bright))
        self.assertIs(prep.enhance(bright, 'auto'), bright)
        dark = scene(320, 180, light=60, plate=(100, 80, 220, 110))
        self.assertTrue(prep.needs_enhance(dark))
        enhanced = prep.enhance(dark, 'auto')
        before = prep.luma_stats(dark)
        after = prep.luma_stats(enhanced)
        self.assertGreater(after[2] - after[1], before[2] - before[1])
        self.assertGreater(after[0], before[0])
        with self.assertRaises(ValueError):
            prep.enhance(dark, 'boh')


class FrameChoiceTest(unittest.TestCase):
    def test_sharpness_prefers_focused_image(self):
        image = scene(320, 180, plate=(100, 80, 220, 110))
        blurred = image.filter(ImageFilter.GaussianBlur(3))
        box = norm((100, 80, 220, 110), image.size)
        self.assertGreater(prep.sharpness(image, box), prep.sharpness(blurred, box) * 2)
        items = [{'box': box}]
        self.assertGreater(prep.frame_quality(image, items), prep.frame_quality(blurred, items))
        self.assertEqual(prep.frame_quality(image, [{'box': None}]), 0.0)

    def test_best_in_windows(self):
        samples = [(0.0, 1, 'a'), (0.33, 5, 'b'), (0.66, 5, 'c'), (1.0, 0, 'd'), (2.4, 3, 'e')]
        # Finestra 0: b e c pari, vince il piu' vicino al centro (0.5): b (0.17) contro c (0.16) -> c.
        self.assertEqual(prep.best_in_windows(samples, 1.0), ['c', 'd', 'e'])
        with self.assertRaises(ValueError):
            prep.best_in_windows(samples, 0)
        with self.assertRaises(ValueError):
            prep.best_in_windows([(-1, 0, 'x')])


class CodecTest(unittest.TestCase):
    def test_roundtrip_downscale_and_limits(self):
        image = scene(3840, 2160, plate=(1800, 1200, 1980, 1240))
        small = prep.downscale(image, 1920)
        self.assertEqual(small.size, (1920, 1080))
        self.assertIs(prep.downscale(small, 1920), small)
        data = prep.encode(small)
        self.assertTrue(data.startswith(b'\xff\xd8'))
        self.assertLessEqual(len(data), prep.MAX_JPEG_BYTES)
        self.assertEqual(prep.decode(data).size, (1920, 1080))
        with self.assertRaises(ValueError):
            prep.encode(Image.new('RGB', (4097, 10)))
        with self.assertRaises(ValueError):
            prep.decode(b'')
        buffer = BytesIO()
        Image.new('L', (8, 8)).save(buffer, 'PNG')
        self.assertEqual(prep.decode(buffer.getvalue()).mode, 'RGB')


if __name__ == '__main__':
    unittest.main()
