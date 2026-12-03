# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Safety of the owner-run capture tools (no DLL, no camera, no bench).

* a bench login refused by the SDK makes ``capture`` exit nonzero and write nothing;
* ``--sdk-log-dir`` is forwarded to every child process;
* ``generate`` never replaces the layouts/fixture/coverage with a partial journal, and
  the generated files are replaced only after all of them were written.
"""
import argparse
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import bulk_config_capture as cap  # noqa: E402
import bulk_config_std_struct as std_struct  # noqa: E402

TARGET = {'NET_DVR_GET_SYNTHETIC': {'sdk': 99999, 'family': 'config', 'direction': 'GET'}}


class CaptureTool(unittest.TestCase):
    def test_login_unavailable_exits_nonzero_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(cap, 'targets', return_value=dict(TARGET)), \
                mock.patch.object(cap, '_child', return_value={'login_unavailable': 'Bench login refused (error 1).'}):
            args = argparse.Namespace(journal=folder, only=None, redo=False, jobs=1, sdk_dir='x', sdk_log_dir=None)
            self.assertEqual(cap.capture(args), cap.EXIT_LOGIN_UNAVAILABLE)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_std_struct_login_unavailable_exits_nonzero(self):
        done = mock.Mock(returncode=0, stdout='\nRESULT ' + json.dumps({'login_unavailable': 'refused'}) + '\n')
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(std_struct, 'candidates', return_value={'NET_DVR_SET_SYNTHETIC': (99998, 4)}), \
                mock.patch('subprocess.run', return_value=done):
            args = argparse.Namespace(journal=folder, only=None, redo=False, jobs=1, sdk_dir='x', sdk_log_dir=None)
            self.assertEqual(std_struct.capture(args), cap.EXIT_LOGIN_UNAVAILABLE)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_sdk_log_dir_is_forwarded_to_children(self):
        args = argparse.Namespace(sdk_dir='sdk', sdk_log_dir='logs')
        self.assertEqual(cap.child_options(args), ['--sdk-dir', 'sdk', '--sdk-log-dir', 'logs'])
        self.assertEqual(cap.child_options(argparse.Namespace(sdk_dir='sdk', sdk_log_dir=None)), ['--sdk-dir', 'sdk'])

    def test_generate_refuses_a_partial_journal(self):
        with tempfile.TemporaryDirectory() as folder:
            outputs = [Path(folder) / name for name in ('layouts.py', 'fixture.json', 'coverage.json')]
            for path in outputs:
                path.write_text('committed', encoding='utf-8')
            journal = Path(folder) / 'journal'; journal.mkdir()
            with mock.patch.object(cap, 'targets', return_value=dict(TARGET)), \
                    mock.patch.multiple(cap, LAYOUT_MODULE=outputs[0], FIXTURE=outputs[1], COVERAGE=outputs[2]):
                args = argparse.Namespace(journal=str(journal), allow_partial=False)
                self.assertEqual(cap.generate(args), cap.EXIT_INCOMPLETE)
            self.assertEqual([path.read_text(encoding='utf-8') for path in outputs], ['committed'] * 3)

    def test_outputs_are_replaced_only_after_every_file_was_written(self):
        with tempfile.TemporaryDirectory() as folder:
            first = Path(folder) / 'first.txt'; first.write_text('old', encoding='utf-8')
            missing = Path(folder) / 'no-such-dir' / 'second.txt'
            with self.assertRaises(OSError):
                cap.write_all({first: 'new', missing: 'new'})
            self.assertEqual(first.read_text(encoding='utf-8'), 'old')
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ['first.txt'])
            cap.write_all({first: 'new'})
            self.assertEqual(first.read_text(encoding='utf-8'), 'new')


class FakeDevice:
    def __init__(self):
        self.handlers = {}

    def take(self):
        return []


def fake_bench(get):
    """A Bench whose NET_DVR_GetDVRConfig is ``get(buffer, returned)`` (no DLL)."""
    bench = cap.Bench.__new__(cap.Bench)
    bench.device = FakeDevice(); bench.uid = 0; bench.gout = cap.MAX_BODY; bench.faults = 0
    bench.returned_unset = False; bench.unwritten_holes = False
    bench.sdk = mock.Mock(last_error=lambda: 6)
    bench.get = lambda uid, number, channel, buffer, size, returned: get(buffer, returned._obj)
    bench.requests = lambda wait=.02: []
    return bench


class SecondPassHelpers(unittest.TestCase):
    def test_structure_written_without_bytes_returned_is_the_written_extent(self):
        def get(buffer, returned):
            cap.C.memmove(buffer, b'\x01\x00\x02' * 4, 12)  # 12 bytes written, zeros included
            return 1
        bench = fake_bench(get)
        ok, _error, abi, _ = bench.read(1008, 1)
        self.assertTrue(ok); self.assertEqual(abi, b'\x01\x00\x02' * 4); self.assertTrue(bench.returned_unset)

    def test_a_byte_left_unwritten_inside_the_extent_gives_no_structure(self):
        def get(buffer, returned):
            cap.C.memmove(buffer, b'\x01', 1); cap.C.memmove(cap.C.addressof(buffer) + 5, b'\x02', 1)
            return 1
        bench = fake_bench(get)
        ok, _error, abi, _ = bench.read(1008, 1)
        self.assertTrue(ok); self.assertEqual(abi, b''); self.assertTrue(bench.unwritten_holes)

    def test_bytes_returned_is_used_when_the_sdk_writes_it(self):
        def get(buffer, returned):
            cap.C.memmove(buffer, b'abcdef', 6); returned.value = 4
            return 1
        ok, _error, abi, _ = fake_bench(get).read(1, 1)
        self.assertEqual(abi, b'abcd')

    def test_variable_shape_is_the_shortest_prefix_the_view_depends_on(self):
        # Fake SDK: any length >= 4 accepted; the view is bytes 4..11 of the body, zero padded.
        bench = mock.Mock()
        bench.read = lambda number, channel, body, wire: (True, 0, (body[4:12] + bytes(8))[:8], [])
        shape = cap.variable_shape(bench, 1, 2)
        self.assertEqual((shape['result'], shape['wire_size'], shape['header']), ('accepted', 12, 'u32'))

    def test_provisional_copies_join_a_string_cut_by_a_random_nul(self):
        patterns = cap.patterns_fixed(16, 'seed', [])
        low, high, rand = patterns
        rand = bytes(rand[:6]) + b'\0' + bytes(rand[7:])  # NUL inside the string field
        outputs = [bytes(low), bytes(high), bytes(rand[:6]) + bytes(10)]
        segments = [(0, 6, 'w', 0, 1)] + [(k, 1, 'x', 0, 1) for k in range(6, 16)]
        self.assertEqual(cap.provisional_copies([low, high, rand], outputs, segments, 16), [(0, 16, 'w', 0, 1)])


class RemoteCaptureHelpers(unittest.TestCase):
    def test_item_block_and_validated_cell_tables(self):
        import bulk_config_capture as _cap  # noqa: F401  (path set above)
        import bulk_remote_capture as rcap
        self.assertEqual(rcap.item_block(b'\1\2', 1), bytes.fromhex('0000000e000003e9') + b'\0\0\0\1\1\2')
        # Byte 1 is validated (odd values rejected); cell 3 of the structure is 2 * byte 1.
        sweeps = {1: [None if v % 2 else bytes((9, 0, 0, (2 * v) & 255)) for v in range(256)]}
        segments = [(0, 1, 'c', 9, 1), (1, 2, 'c', 0, 1), (3, 1, 'c', 4, 1)]
        mapped = rcap.validated_cells(segments, sweeps, bytes((0, 2)))
        table = [s for s in mapped if s[2] == 't']
        self.assertEqual(len(table), 1); self.assertEqual(table[0][:4], [3, 1, 't', 1])
        self.assertEqual(bytes.fromhex(table[0][4])[6], 12)
        sweeps[0] = [bytes((9, 0, 0, v)) for v in range(256)]  # two validated bytes feed cell 3
        self.assertIsNone(rcap.validated_cells(segments, sweeps, bytes((0, 2))))

    def test_remote_generate_refuses_a_partial_journal(self):
        import contextlib
        import io
        import bulk_remote_capture as rcap
        with tempfile.TemporaryDirectory() as folder:
            outputs = [Path(folder) / name for name in ('layouts.py', 'fixture.json', 'coverage.json')]
            outputs[0].write_text('committed', encoding='utf-8'); outputs[1].write_text('committed', encoding='utf-8')
            outputs[2].write_text(json.dumps([{'name': 'NET_DVR_GET_A'}, {'name': 'NET_DVR_GET_B'}]), encoding='utf-8')
            before = [path.read_text(encoding='utf-8') for path in outputs]
            journal = Path(folder) / 'journal'; journal.mkdir()
            (journal / 'NET_DVR_GET_A.json').write_text(json.dumps({'name': 'NET_DVR_GET_A', 'sdk': 1, 'result': 'no_start_request'}), encoding='utf-8')
            bulk_journal = Path(folder) / 'bulk'; bulk_journal.mkdir()
            (bulk_journal / 'NET_DVR_GET_C.json').write_text(json.dumps({
                'name': 'NET_DVR_GET_C', 'sdk': 3, 'family_group': 'x', 'result': 'remote_config_request', 'direction': 'GET',
                'other_api': {'in_size': 0, 'command': 5}}), encoding='utf-8')
            with mock.patch.multiple(rcap, LAYOUT_MODULE=outputs[0], FIXTURE=outputs[1], COVERAGE=outputs[2]):
                errors = io.StringIO()
                args = argparse.Namespace(journal=str(journal), bulk_journal=str(bulk_journal), allow_partial=False)
                with contextlib.redirect_stderr(errors):
                    self.assertEqual(rcap.generate(args), cap.EXIT_INCOMPLETE)
                self.assertIn('NET_DVR_GET_B, NET_DVR_GET_C', errors.getvalue())
                self.assertEqual([path.read_text(encoding='utf-8') for path in outputs], before)
                args.allow_partial = True
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(rcap.generate(args), 0)
                self.assertEqual(json.loads(outputs[1].read_text(encoding='utf-8'))['not_captured'], ['NET_DVR_GET_B', 'NET_DVR_GET_C'])

    def test_getnext_poll_pauses_before_the_end_and_reads_structures(self):
        import ctypes
        import threading
        import bulk_remote_capture as rcap

        class Device:
            def __init__(self):
                self.handlers, self.lock, self.requests = {}, threading.Lock(), []

            def take(self):
                pass

        class Sdk:
            """GetNext fake: two 4-byte structures, then 1002 (finished)."""
            def __init__(self):
                self.queue = []

            def last_error(self):
                return 0

            def fn(self, name, argtypes, restype):
                if name == 'NET_DVR_StartRemoteConfig':
                    return lambda *args: self.queue.extend([b'abcd', b'efgh', 1002]) or 0
                if name == 'NET_DVR_StopRemoteConfig':
                    return lambda handle: 1
                def next_config(handle, out, size):
                    item = self.queue.pop(0)
                    if item == 1002:
                        return 1002
                    ctypes.memmove(out, item, size)
                    return 1000
                return next_config
        device = Device()
        remote = rcap.Remote(Sdk(), device, 0, 1, 0)
        remote.wire = 7
        data = rcap.item_block(bytes(40000))
        handle, _error, codes, structs = remote.poll([rcap.ACK, data, rcap.END], 4)
        self.assertEqual((handle, codes, structs), (0, [1000, 1000, 1002], [b'abcd', b'efgh']))
        sent = device.handlers[7](b'', device)
        self.assertEqual(sent[:2] + sent[3:], [rcap.ACK, data, rcap.END])
        self.assertAlmostEqual(sent[2], .02 + (len(rcap.ACK) + len(data) + len(rcap.END)) / 4e6)
        remote.mode, remote.struct_size = 'getnext', 4
        self.assertEqual(remote.expected(2), [1000, 1000, 1002])


if __name__ == '__main__':
    unittest.main()
