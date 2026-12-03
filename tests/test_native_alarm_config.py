# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Alarm/exception/RS232 configuration codecs and guarded writes. Synthetic data, no SDK."""
from contextlib import contextmanager
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_alarm_config as config


class Wire:
    def __init__(self, device):
        self.device = device
    def send(self, packet):
        self.device.sent.append(packet)
    def frame(self):
        return self.device.replies.pop(0)


class Device:
    def __init__(self, replies):
        self.replies = list(replies); self.sent = []
    def command(self, number, tail=b''):
        body = bytes(16) + tail
        return struct.pack('!4I', 16 + len(body), 0x63000000, 0, number) + body
    @contextmanager
    def wire(self):
        yield Wire(self)


def wire_struct(name, fill=0):
    g = config.GROUPS[name]; raw = bytearray([fill]) * g['wire']; struct.pack_into('!I', raw, 0, g['wire'])
    return bytes(raw)


class Codecs(unittest.TestCase):
    def test_sizes_are_enforced(self):
        for name in config.GROUPS:
            with self.assertRaises(config.ConfigCodecError):
                config.wire_to_abi(name, wire_struct(name)[:-1])
            bad = bytearray(wire_struct(name)); struct.pack_into('!I', bad, 0, 1)
            with self.assertRaises(config.ConfigCodecError):
                config.wire_to_abi(name, bytes(bad))
        with self.assertRaises(config.ConfigCodecError):
            config.group('motion')

    def test_round_trip_with_valid_values(self):
        wire = bytearray(wire_struct('alarm_in_v30')); wire[4:9] = b'Door1'; wire[44] = 0x05; wire[284] = 0x80
        struct.pack_into('!I', wire, 40, 0x0c); struct.pack_into('!H', wire, 492, 300); wire[300] = 1; wire[364] = 7
        abi = config.wire_to_abi('alarm_in_v30', bytes(wire))
        view = config.decode('alarm_in_v30', bytes(wire))
        self.assertEqual((view['name'], view['handling']['handle_names'], view['handling']['alarm_outputs']), ('Door1', ['upload_center', 'trigger_alarm_output'], [1, 3]))
        self.assertEqual((view['record_channels'], view['presets']), ([8], {1: 7}))
        self.assertEqual(struct.unpack_from('<H', abi, 620)[0], 300)
        self.assertEqual(config.abi_to_wire('alarm_in_v30', abi), bytes(wire))

    def test_sdk_bitmap_spill_is_reproduced_for_comparison(self):
        abi = bytearray(config.GROUPS['exception_v30']['abi']); struct.pack_into('<I', abi, 0, 3204); abi[9] = 0x82
        self.assertEqual(config.abi_to_wire('exception_v30', bytes(abi))[8], 0x04)

    def test_exception_and_output_views(self):
        wire = bytearray(wire_struct('exception_v30')); struct.pack_into('!I', wire, 4 + 20 * 2, 0x04); wire[8 + 20 * 2] = 1
        view = config.decode('exception_v30', bytes(wire))
        self.assertEqual(view['network_disconnected'], {'handle_type': 4, 'handle_names': ['upload_center'], 'alarm_outputs': [1]})
        out = bytearray(wire_struct('alarm_out_v30')); struct.pack_into('!I', out, 36, 7); out[40:44] = bytes((8, 0, 18, 30))
        view = config.decode('alarm_out_v30', bytes(out))
        self.assertEqual((view['delay'], view['schedule'][0][0]), ('manual', {'start': (8, 0), 'end': (18, 30)}))

    def test_rs232_ports_and_opaque_ppp(self):
        wire = bytearray(wire_struct('rs232_v30')); struct.pack_into('!I4BI', wire, 4, 9, 3, 0, 0, 0, 2)
        wire[152:160] = b'pppuser\0'; wire[184:192] = b'secret!\0'
        view = config.decode('rs232_v30', bytes(wire))
        self.assertEqual(view['ports'][0], {'port': 1, 'baud_code': 9, 'baud': 9600, 'data_bits': 8, 'stop_bits': 1, 'parity': 'none',
                                            'flow_control': 'none', 'work_mode': 'transparent_channel'})
        self.assertNotIn('secret', repr(view))
        abi = bytearray(config.wire_to_abi('rs232_v30', bytes(wire))); struct.pack_into('<I', abi, 4, 10)
        with self.assertRaises(config.ConfigCodecError):
            config.abi_to_wire('rs232_v30', bytes(abi))
        changed = config.abi_to_wire('rs232_v30', bytes(abi), preserve=bytes(wire))
        self.assertEqual((struct.unpack_from('!I', changed, 4)[0], changed[100:]), (10, bytes(wire[100:])))


class GuardedIo(unittest.TestCase):
    def test_write_needs_flags_and_valid_bitmaps(self):
        abi = config.wire_to_abi('alarm_in_v30', wire_struct('alarm_in_v30'))
        with self.assertRaises(config.ConfigCodecError):
            config.write_payload('alarm_in_v30', abi)
        bad = bytearray(abi); bad[44] = 2
        with self.assertRaises(config.ConfigCodecError):
            config.write_payload('alarm_in_v30', bytes(bad), _allow_write=True)
        rs = config.wire_to_abi('rs232_v30', wire_struct('rs232_v30'))
        with self.assertRaises(config.ConfigCodecError):
            config.write_payload('rs232_v30', rs, current_wire=wire_struct('rs232_v30'), _allow_write=True)
        command, tail = config.write_payload('alarm_in_v30', abi, 2, _allow_write=True)
        self.assertEqual((command, tail[:4], len(tail)), (0x110051, struct.pack('!I', 2), 880))
        command, tail = config.write_payload('exception_v30', config.wire_to_abi('exception_v30', wire_struct('exception_v30')), _allow_write=True)
        self.assertEqual((command, len(tail)), (0x110121, 644))

    def test_read_and_write_over_a_session(self):
        device = Device([(0x77, 1, 0, wire_struct('alarm_out_v30')), (1, 1, 0, b''), (1, 2, 0, b'')])
        data, abi = config.read(device, 'alarm_out_v30', 3)
        self.assertEqual(device.sent[0][12:16] + device.sent[0][32:], struct.pack('!II', 0x1100a0, 3))
        self.assertEqual(config.write(device, 'alarm_out_v30', abi, 3, _allow_write=True), {'acknowledged': True})
        with self.assertRaises(config.ConfigCodecError):
            config.write(device, 'alarm_out_v30', abi, 3, _allow_write=True)
        self.assertEqual(len(device.sent), 3)  # the refused SET is not retried
        refused = Device([(0x77, 13, 0, b'')])
        with self.assertRaises(config.ConfigCodecError):
            config.read(refused, 'exception_v30')
        self.assertEqual(refused.sent[0][32:], b'')


if __name__ == '__main__':
    unittest.main()
