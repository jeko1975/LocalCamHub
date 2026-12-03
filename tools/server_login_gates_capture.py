# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run bench capture: does any login reply bit change the SDK calls the server uses?

NOT part of the runtime package. Loopback fake device only, synthetic login bodies and replies,
the original SDK as a black box (tools/sdk_oracle.py). The calls are those of
docs/SERVER_SDK_SURFACE.md:

* GetDVRConfig / SetDVRConfig of the panel groups: 1067/1068 (channels 1 and 2), 1002/1003,
  1040/1041, 3237/3238, 1004/1005 (the SET structure is camera_native_settings.view of the
  scripted GET reply, the same for every login);
* GetDeviceAbility types 1, 8, 9 and 14 (inputs as camera_native_ability / _network build them);
* FindFile_V30 and _V40, FindNextFile, FindClose (tools/playback_sdk_capture.py search script);
* GetFileByTime_V40 (OPEN 0x30102) and PlayBackControl_V40 START (same script);
* the guided-add probe: GET_DEVICECFG_V40 (1100, 0x1110c2), GET_HDCFG_V40 (6122, 0x111050) and
  STDXML ``services`` (0x117000).

For every login the requests (command, family, size, header channel, tail) and the SDK results
(return value, error, output bytes, search results, downloaded file) are recorded. Every bit of
the second login reply (bytes 4..info_size-1) is set alone on the synthetic body; workers are
restarted every few bytes (the SDK fails after about a thousand connections in one process).

    python tools/server_login_gates_capture.py --sdk-dir <SDK copy outside the repo> [--jobs 8]

writes test_server_login_gates_fixtures.json (read by test_server_login_gates.py).
"""
from __future__ import annotations
import argparse
import concurrent.futures
import ctypes as C
import hashlib
import json
import random
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tools')]
import sdk_oracle as oracle  # noqa: E402
import fn_maintenance_sdk_capture as fm  # noqa: E402
import playback_sdk_capture as pb  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_settings as settings  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_ability as ability_codec  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_stdxml as stdxml  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_server_login_gates_fixtures.json'
I32, U32, P = oracle.I32, oracle.U32, C.c_void_p
OUT = 1 << 16
# panel group -> (GET number, SET number, channels)
PANEL = {'image': (1067, 1068, (1, 2)), 'osd': (1002, 1003, (1,)), 'encoding': (1040, 1041, (1,)),
         'speaker': (3237, 3238, (1,)), 'recording': (1004, 1005, (1,))}
ABILITIES = ((1, None), (8, 'AudioVideoCompressInfo'), (9, 'CAMERAPARA'), (14, 'VideoPicAbility'))
PROBE_GETS = {'GET_DEVICECFG_V40': (1100, 0x1110c2, 180), 'GET_HDCFG_V40': (6122, 0x111050, 4760)}
SERVICES_JSON = b'{"ServicesSwitch":{"synthetic":true}}'


def sized_body(size, seed):
    """Synthetic reply body: BE32 size word, then small values (0..3)."""
    rng = random.Random('server-gates:%d:%d' % (size, seed))
    return struct.pack('!I', size) + bytes(rng.randrange(0, 4) for _ in range(size - 4))


def panel_body(group):
    body = bytearray(sized_body(settings.GROUPS[group][2], 1))
    if group == 'speaker':
        body[:4] = struct.pack('!HH', len(body), 0)  # the speaker reply has a BE16 size word
    return bytes(body)


def ability_input(code, root):
    if root is None:
        return b''
    return ability_codec.request(code, root, 1)[4:]


class XmlInput(C.Structure):
    _fields_ = [('size', U32), ('url', P), ('url_len', U32), ('body', P), ('body_len', U32), ('timeout', U32),
                ('encrypt', C.c_ubyte), ('reserved', C.c_ubyte * 31)]


class XmlOutput(C.Structure):
    _fields_ = [('size', U32), ('out', P), ('out_size', U32), ('returned', U32), ('status', P), ('status_size', U32),
                ('reserved', C.c_ubyte * 32)]


def requests(device):
    out = []
    for packet in device.take():
        command = struct.unpack_from('!I', packet, 12)[0]
        if command in (oracle.LOGIN, oracle.LOGOUT):
            continue
        out.append([command, struct.unpack_from('!I', packet, 4)[0], len(packet), struct.unpack_from('!H', packet, 30)[0],
                    hashlib.sha256(packet[32:]).hexdigest()])
    return out


def sha(data):
    return hashlib.sha256(bytes(data)).hexdigest()


def probe(sdk, patch, workdir):
    """Every server call under one login; None when the SDK refused the login itself."""
    device = fm.RawDevice(login=fm.CapabilityLogin(patch))
    get = sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, P, U32, C.POINTER(U32)], I32)
    put = sdk.fn('NET_DVR_SetDVRConfig', [I32, U32, I32, P, U32], I32)
    ability = sdk.fn('NET_DVR_GetDeviceAbility', [I32, U32, P, U32, P, U32], I32)
    xml = sdk.fn('NET_DVR_STDXMLConfig', [I32, P, P], I32)
    out = {}
    try:
        with sdk.login(device) as uid:
            device.take()

            def record(name, ok, extra=None):
                out[name] = dict({'ok': int(ok), 'error': 0 if ok else sdk.last_error()}, **(extra or {}))
                time.sleep(.05); out[name]['requests'] = requests(device)

            for group, (get_number, set_number, channels) in PANEL.items():
                wire_get, wire_set = settings.GROUPS[group][:2]
                body = panel_body(group)
                device.handlers.clear(); device.handlers[wire_get] = lambda p, d, body=body: oracle.frame(1, 1, body)
                device.handlers[wire_set] = lambda p, d: oracle.frame(1, 1)
                abi = settings.view(group, body)
                for channel in channels:
                    buffer = C.create_string_buffer(OUT); returned = U32(0xFFFFFFFF)
                    ok = get(uid, get_number, channel, buffer, len(abi), C.byref(returned))
                    record('GET%d_ch%d' % (get_number, channel), ok,
                           {'returned': returned.value, 'output_sha256': sha(buffer.raw[:len(abi)]) if ok else None})
                    data = C.create_string_buffer(abi, len(abi))
                    record('SET%d_ch%d' % (set_number, channel), put(uid, set_number, channel, data, len(abi)))
            for code, root in ABILITIES:
                text = b'<%s version="2.0"><a>1</a></%s>' % ((root or 'BasicCapability').encode(), (root or 'BasicCapability').encode())
                device.handlers.clear(); device.handlers[ability_codec.ABILITY_COMMAND] = lambda p, d, t=text: oracle.frame(0x4d2, 1, t)
                payload = ability_input(code, root)
                buffer = C.create_string_buffer(OUT)
                ok = ability(uid, code, C.create_string_buffer(payload) if payload else None, len(payload), buffer, OUT)
                record('ability%d' % code, ok, {'output_sha256': sha(buffer.raw.rstrip(b'\0')) if ok else None})
            for name, (number, wire, size) in PROBE_GETS.items():
                body = sized_body(size, 2)
                device.handlers.clear(); device.handlers[wire] = lambda p, d, body=body: oracle.frame(1, 1, body)
                buffer = C.create_string_buffer(OUT); returned = U32(0xFFFFFFFF)
                ok = get(uid, number, 0xFFFFFFFF, buffer, OUT, C.byref(returned))
                record(name, ok, {'returned': returned.value, 'output_sha256': sha(buffer.raw[:returned.value]) if ok and returned.value <= OUT else None})
            device.handlers.clear(); device.handlers[stdxml.COMMAND] = lambda p, d: fm.tunnel(SERVICES_JSON)
            url = stdxml._REQUESTS['services'].rstrip(b'\r\n')
            url_buffer = C.create_string_buffer(url); out_buffer = C.create_string_buffer(OUT); status = C.create_string_buffer(4096)
            request = XmlInput(C.sizeof(XmlInput), C.cast(url_buffer, P), len(url), None, 0, 5000, 0)
            reply = XmlOutput(C.sizeof(XmlOutput), C.cast(out_buffer, P), OUT, 0, C.cast(status, P), 4096)
            ok = xml(uid, C.byref(request), C.byref(reply))
            record('stdxml_services', ok, {'returned': reply.returned, 'output_sha256': sha(out_buffer.raw[:reply.returned]) if ok else None})
            capture = pb.Capture(sdk, device, uid, workdir)
            device.handlers.clear(); device.take()
            for name, call in (('FindFile_V30', lambda: capture.find_v30('v30')), ('FindFile_V40', lambda: capture.find_v40('v40'))):
                call(); case = capture.cases[-1]
                out[name] = {'handle_valid': case['result'] >= 0, 'error': case['sdk_error'], 'results': case['results'],
                             'requests': [[int(r['command'], 16), int(r['family'], 16), r['size'], r['channel_be16'], sha(bytes.fromhex(r['tail_hex']))]
                                          for r in case['requests']]}
            by_v40 = sdk.fn('NET_DVR_GetFileByTime_V40', [I32, C.c_char_p, P], I32)

            def opener(path):
                cond = pb.PlayCond(1); cond.start, cond.end = pb.t(pb.START), pb.t(pb.END)
                return by_v40(uid, path, C.byref(cond))
            capture.download('get_by_time_v40', 'NET_DVR_GetFileByTime_V40', opener, {'channel': 1})
            case = capture.cases[-1]
            out['GetFileByTime_V40'] = {'handle_valid': case['result'] >= 0, 'error': case['sdk_error'],
                                        'start_ok': case.get('start_ok'), 'file_sha256': case.get('file_sha256'),
                                        'requests': [[int(r['command'], 16), int(r['family'], 16), r['size'], r['channel_be16'],
                                                      sha(bytes.fromhex(r['tail_hex']))] for r in case['requests']]}
        return out
    except oracle.LoginUnavailable:
        return None
    finally:
        device.close()


IMAGE_FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_image_channel_tail_fixtures.json'
IMAGE_CHANNELS = (1, 2, 3, 4, 13, 33)


def image_structures():
    """Six synthetic 152-byte GET1067 reply bodies (BE32 size word; small values or random)."""
    out = []
    for seed in range(6):
        rng = random.Random('img653:%d' % seed)
        body = bytearray(rng.randbytes(152) if seed % 2 else bytes(rng.randrange(0, 4) for _ in range(152)))
        struct.pack_into('!I', body, 0, 152)
        out.append(bytes(body))
    return out


def image_form(sdk):
    """GET1067 / SET1068 on every IMAGE_CHANNELS channel and image_structures() body, with login
    byte 65 bit 3 clear and set: requests (command, family, size, header channel, tail hex) and
    the SDK structure the GET returns (the SET sends that structure back)."""
    get = sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, P, U32, C.POINTER(U32)], I32)
    put = sdk.fn('NET_DVR_SetDVRConfig', [I32, U32, I32, P, U32], I32)
    rows = {}
    for label, patch in (('plain', {}), ('channel_tail', {65: 0x08})):
        device = fm.RawDevice(login=fm.CapabilityLogin(patch))
        cases = []
        try:
            with sdk.login(device) as uid:
                for index, body in enumerate(image_structures()):
                    device.handlers.clear()
                    device.handlers[0x111096] = lambda p, d, body=body: oracle.frame(1, 1, body)
                    device.handlers[0x111095] = lambda p, d: oracle.frame(1, 1)
                    for channel in IMAGE_CHANNELS:
                        device.take()
                        buffer = C.create_string_buffer(4096); returned = U32(0)
                        ok = get(uid, 1067, channel, buffer, 152, C.byref(returned)); time.sleep(.02)
                        get_requests = device.take(); abi = buffer.raw[:152]
                        ok_set = put(uid, 1068, channel, C.create_string_buffer(abi, 152), 152); time.sleep(.02)
                        describe = lambda packets: [[struct.unpack_from('!I', p, 12)[0], struct.unpack_from('!I', p, 4)[0], len(p),
                                                     struct.unpack_from('!H', p, 30)[0], bytes(p[32:]).hex()] for p in packets]
                        cases.append({'structure': index, 'channel': channel, 'get_ok': bool(ok), 'set_ok': bool(ok_set),
                                      'reply': body.hex(), 'sdk_structure': abi.hex(), 'get': describe(get_requests), 'set': describe(device.take())})
        finally:
            device.close()
        rows[label] = cases
    return rows


DISKS_FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_disks_login_form_fixtures.json'


def disks_bodies():
    """Six synthetic 4760-byte GET_HDCFG_V40 replies (BE32 size, disk count, disk slots)."""
    out = []
    for seed in range(6):
        rng = random.Random('hd:%d' % seed)
        raw = bytearray(rng.randbytes(4760) if seed >= 3 else bytes(4760))
        struct.pack_into('!I', raw, 0, 4760)
        count = [1, 2, 0, 1, 3, 33][seed]
        struct.pack_into('!I', raw, 4, count)
        for slot in range(count):
            struct.pack_into('!4I', raw, 8 + slot * 144, slot + 1, rng.randrange(1, 1 << 20), rng.randrange(0, 1 << 20), rng.choice([0, 1, 2, 6, 14]))
        out.append(bytes(raw))
    return out


def disks_form(sdk):
    """GET_HDCFG_V40 with login byte 64 bit 4 clear (0x111050) and set (0x116119): requests for
    lChannel 0xFFFFFFFF, 0, 1, 2 and the structure the SDK returns for each disks_bodies() reply;
    then the accepted reply lengths of 0x116119 (0..12 KiB, none/BE32 size word)."""
    get = sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, P, U32, C.POINTER(U32)], I32)
    rows = {}
    for label, patch, wire in (('plain', {}, 0x111050), ('gated', {64: 0x10}, 0x116119)):
        device = fm.RawDevice(login=fm.CapabilityLogin(patch)); cases = []
        try:
            with sdk.login(device) as uid:
                for index, body in enumerate(disks_bodies()):
                    device.handlers.clear(); device.handlers[wire] = lambda p, d, b=body: oracle.frame(1, 1, b)
                    for channel in (0xFFFFFFFF, 0, 1, 2):
                        device.take()
                        buffer = C.create_string_buffer(OUT); returned = U32(0xFFFFFFFF)
                        ok = get(uid, 6122, channel, buffer, OUT, C.byref(returned)); time.sleep(.02)
                        cases.append({'body': index, 'channel': channel, 'ok': bool(ok), 'returned': returned.value,
                                      'sdk_structure_sha256': sha(buffer.raw[:returned.value]) if ok else None,
                                      'requests': [[struct.unpack_from('!I', p, 12)[0], struct.unpack_from('!I', p, 4)[0], len(p),
                                                    struct.unpack_from('!H', p, 30)[0], bytes(p[32:]).hex()] for p in device.take()]})
                if label == 'gated':
                    accepted = []
                    for size in list(range(0, 1024, 4)) + list(range(1024, 12288, 8)):
                        for header in ('none', 'be32'):
                            body = bytearray(bytes(random.Random(size).randrange(0, 4) for _ in range(size)))
                            if header == 'be32' and size >= 4:
                                struct.pack_into('!I', body, 0, size)
                            device.handlers.clear(); device.handlers[wire] = lambda p, d, b=bytes(body): oracle.frame(1, 1, b)
                            buffer = C.create_string_buffer(OUT); returned = U32(0)
                            if get(uid, 6122, 0xFFFFFFFF, buffer, OUT, C.byref(returned)):
                                accepted.append([size, header])
                            device.take()
                    rows['gated_accepted_lengths'] = accepted
        finally:
            device.close()
        rows[label] = cases
    return rows


def scan(sdk, first, last, workdir, reference):
    changed, refused = {}, []
    for byte in range(first, last + 1):
        for bit in range(8):
            result = probe(sdk, {byte: 1 << bit}, workdir)
            if result is None:
                refused.append([byte, bit]); continue
            calls = sorted(name for name in reference if result.get(name) != reference[name])
            if calls:
                changed['%d.%d' % (byte, bit)] = {'calls': calls, 'result': {name: result.get(name) for name in calls}}
    return changed, refused


def child(args):
    sdk = oracle.Sdk.load(args.sdk_dir)
    with tempfile.TemporaryDirectory() as work:
        reference = json.loads(Path(args.reference).read_text(encoding='utf-8'))
        changed, refused = scan(sdk, args.scan_range[0], args.scan_range[1], work, reference)
    print('RESULT ' + json.dumps({'changed': changed, 'refused': refused}), flush=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--sdk-dir', required=True)
    parser.add_argument('--jobs', type=int, default=8)
    parser.add_argument('--bytes-per-child', type=int, default=3)
    parser.add_argument('--reference-only', action='store_true')
    parser.add_argument('--image-form', action='store_true', help='write test_image_channel_tail_fixtures.json only')
    parser.add_argument('--disks-form', action='store_true', help='write test_disks_login_form_fixtures.json only')
    parser.add_argument('--scan-range', nargs=2, type=int, help=argparse.SUPPRESS)
    parser.add_argument('--reference', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.scan_range:
        return child(args)
    sdk = oracle.Sdk.load(args.sdk_dir)
    size = oracle.SyntheticLogin().info_size
    if args.image_form:
        data = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'loopback_peer_only': True, 'synthetic_only': True,
                'login_gate': [65, 0x08], 'channels': list(IMAGE_CHANNELS), 'rows': image_form(sdk)}
        IMAGE_FIXTURE.write_text(json.dumps(data, indent=1, sort_keys=True) + '\n', encoding='utf-8', newline='\n')
        print('written', IMAGE_FIXTURE.name)
        return 0
    if args.disks_form:
        data = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'loopback_peer_only': True, 'synthetic_only': True,
                'login_gate': [64, 0x10], 'bodies_sha256': [sha(body) for body in disks_bodies()], 'rows': disks_form(sdk)}
        DISKS_FIXTURE.write_text(json.dumps(data, indent=1, sort_keys=True) + '\n', encoding='utf-8', newline='\n')
        print('written', DISKS_FIXTURE.name)
        return 0
    with tempfile.TemporaryDirectory() as work:
        reference = probe(sdk, {}, work)
        again = probe(sdk, {}, work)
    unstable = sorted(name for name in reference if reference[name] != again.get(name))
    if args.reference_only or unstable:
        print(json.dumps({'reference': reference, 'unstable': unstable}, indent=1)[:20000])
        if unstable:
            raise SystemExit('reference not reproducible for %s: nothing written' % unstable)
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        ref_path = Path(tmp) / 'reference.json'
        ref_path.write_text(json.dumps(reference), encoding='utf-8')
        ranges = [(first, min(first + args.bytes_per_child - 1, size - 1)) for first in range(4, size, args.bytes_per_child)]

        def run(span):
            done = subprocess.run([sys.executable, '-W', 'ignore', __file__, '--sdk-dir', args.sdk_dir, '--scan-range', str(span[0]), str(span[1]),
                                   '--reference', str(ref_path)], capture_output=True, text=True, timeout=3600)
            marker = [line for line in done.stdout.splitlines() if line.startswith('RESULT ')]
            if done.returncode or not marker:
                raise SystemExit('scan child %s failed: %s' % (span, done.stderr[-400:]))
            return json.loads(marker[-1][7:])
        changed, refused = {}, []
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            for span, part in zip(ranges, pool.map(run, ranges)):
                changed.update(part['changed']); refused += part['refused']
                print('bytes %d..%d: changed %s' % (span[0], span[1], sorted(part['changed'])), flush=True)
    data = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'loopback_peer_only': True, 'synthetic_only': True, 'login_body_size': size,
            'calls': sorted(reference), 'reference': reference, 'changed_bits': changed, 'login_refused_bits': sorted(refused)}
    FIXTURE.write_text(json.dumps(data, indent=1, sort_keys=True) + '\n', encoding='utf-8', newline='\n')
    print('written', FIXTURE.name, 'changed', sorted(changed), 'refused', sorted(refused))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
