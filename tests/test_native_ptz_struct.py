# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""PTZ structure codecs: sizes, byte order, strict validation. No SDK, no network."""
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_ptz as ptz
from localcamhub_app.cameras.hikvision import camera_native_ptz_struct as layouts


class Sizes(unittest.TestCase):
    def test_documented_structure_sizes(self):
        expected = {'NET_DVR_PTZPOS': 8, 'NET_DVR_PTZSCOPE': 12, 'NET_DVR_POINT_FRAME': 20, 'NET_DVR_CRUISE_POINT': 4,
                    'NET_DVR_CRUISE_RET': 128, 'NET_DVR_CRUISE_PARA': 148, 'NET_DVR_PTZ_PROTOCOL': 20, 'NET_DVR_PTZCFG': 4016,
                    'NET_DVR_PRESET_NAME': 104, 'NET_DVR_PTZ_PARKACTION_CFG': 144, 'NET_DVR_PTZ_POSITION': 84}
        self.assertEqual({name: layout.size for name, layout in layouts.LAYOUTS.items()}, expected)

    def test_sized_structures_refuse_a_different_dwsize(self):
        for layout in (layouts.CRUISE_PARA, layouts.PTZCFG, layouts.PRESET_NAME, layouts.PARKACTION):
            raw = bytearray(layout.size); struct.pack_into('<I', raw, 0, layout.size + 4)
            with self.assertRaises(layouts.StructError):
                layout.decode(bytes(raw))
            with self.assertRaises(layouts.StructError):
                layout.decode(bytes(layout.size - 1))


class ByteOrder(unittest.TestCase):
    def test_ptzpos_wire_equals_the_sdk_compared_legacy_set_body(self):
        values = {'wAction': 5, 'wPanPos': 0x1750, 'wTiltPos': 0x0789, 'wZoomPos': 0x1100}
        wire = layouts.PTZPOS.to_wire(layouts.PTZPOS.encode(values))
        self.assertEqual(wire, ptz.position_payload(5, 1750, 789, 1100)[1])
        self.assertEqual(layouts.position_view(values), {'wPanPos': 1750, 'wTiltPos': 789, 'wZoomPos': 1100})

    def test_round_trip_swaps_only_multibyte_fields(self):
        values = layouts.blank(layouts.PRESET_NAME)
        values.update(wPresetNum=0x0102, byName=b'GATE'.ljust(32, b'\0'), wPanPos=0x1234)
        abi = layouts.PRESET_NAME.encode(values); wire = layouts.PRESET_NAME.to_wire(abi)
        self.assertEqual(wire[:8], bytes.fromhex('0000006801020000')); self.assertEqual(wire[8:12], b'GATE')
        self.assertEqual(wire[40:42], b'\x12\x34'); self.assertEqual(layouts.PRESET_NAME.from_wire(wire), abi)

    def test_nested_and_signed_fields(self):
        frame = {'xTop': -1, 'yTop': 2, 'xBottom': 3, 'yBottom': 4, 'bCounter': 5}
        wire = layouts.POINT_FRAME.to_wire(layouts.POINT_FRAME.encode(frame))
        self.assertEqual(wire[:4], b'\xff\xff\xff\xff'); self.assertEqual(wire[16:], b'\0\0\0\5')
        values = layouts.blank(layouts.PTZ_POSITION); values['struPtzPos']['wPanPos'] = 0x0102
        self.assertEqual(layouts.PTZ_POSITION.to_wire(layouts.PTZ_POSITION.encode(values))[38:40], b'\1\2')


class Validation(unittest.TestCase):
    def test_encode_requires_exact_fields_and_types(self):
        values = layouts.blank(layouts.PTZSCOPE)
        for broken in ({**values, 'extra': 1}, {k: v for k, v in values.items() if k != 'wPanPosMin'},
                       {**values, 'wPanPosMin': True}, {**values, 'wPanPosMin': 70000}):
            with self.assertRaises(layouts.StructError):
                layouts.PTZSCOPE.encode(broken)

    def test_semantic_checks(self):
        good = {'xTop': 10, 'yTop': 20, 'xBottom': 100, 'yBottom': 120, 'bCounter': 0}
        self.assertEqual(layouts.check_point_frame(good), good)
        for change in ({'xTop': 256}, {'xTop': -1}, {'xBottom': 10}):
            with self.assertRaises(layouts.StructError):
                layouts.check_point_frame({**good, **change})
        name = layouts.blank(layouts.PRESET_NAME); name.update(wPresetNum=1, byName=b'A'.ljust(32, b'\0'))
        layouts.check_preset_name(name)
        for change in ({'wPresetNum': 0}, {'byName': bytes(32)}, {'byName': b'A\0B'.ljust(32, b'\0')}, {'byRes': b'\1' + bytes(57)}):
            with self.assertRaises(layouts.StructError):
                layouts.check_preset_name({**name, **change})
        park = layouts.blank(layouts.PARKACTION); layouts.check_parkaction(park)
        with self.assertRaises(layouts.StructError):
            layouts.check_parkaction({**park, 'wActionType': 9})

    def test_bcd(self):
        self.assertEqual(layouts.bcd(0x3599), 3599); self.assertEqual(layouts.to_bcd(3599), 0x3599)
        for value in (0x1A00, -1, 0x10000, True):
            with self.assertRaises(layouts.StructError):
                layouts.bcd(value)
        with self.assertRaises(layouts.StructError):
            layouts.to_bcd(10000)


if __name__ == '__main__':
    unittest.main()
