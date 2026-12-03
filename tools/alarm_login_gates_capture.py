# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run bench capture: which login reply bits change the alarm arming request.

NOT part of the runtime package. Loopback fake device only, synthetic login bodies, the original
SDK as a black box (tools/sdk_oracle.py). Every bit of the second login reply is set alone on
the synthetic body; for each login the tool records the request of NET_DVR_SetupAlarmChan_V41
(default SETUPALARM parameter) and of NET_DVR_AlarmSetupRequest (fresh session). For the bits
that change something, and for the unchanged login, every arming API is then recorded
(SetupAlarmChan, _V30, _V41 NULL / default / all fields, _V50 with and without subscription).

    python tools/alarm_login_gates_capture.py --sdk-dir <SDK copy outside the repo>

writes test_alarm_login_gates_fixtures.json (read by test_native_alarm.py).
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tools')]
import sdk_oracle as oracle  # noqa: E402
import fn_maintenance_sdk_capture as fm  # noqa: E402
import alarm_sdk_capture as ac  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_alarm_login_gates_fixtures.json'
XML = b'<SubscribeEvent version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema"><eventMode>all</eventMode></SubscribeEvent>'


class Calls:
    def __init__(self, sdk):
        self.sdk = sdk
        self.v1 = sdk.fn('NET_DVR_SetupAlarmChan', [oracle.I32], oracle.I32)
        self.v30 = sdk.fn('NET_DVR_SetupAlarmChan_V30', [oracle.I32], oracle.I32)
        self.v41 = sdk.fn('NET_DVR_SetupAlarmChan_V41', [oracle.I32, C.c_void_p], oracle.I32)
        self.v50 = sdk.fn('NET_DVR_SetupAlarmChan_V50', [oracle.I32, C.c_void_p, C.c_char_p, oracle.U32], oracle.I32)
        self.request = sdk.fn('NET_DVR_AlarmSetupRequest', [oracle.I32, C.c_void_p], oracle.I32)
        self.close = sdk.fn('NET_DVR_CloseAlarmChan_V30', [oracle.I32], oracle.I32)
        self.close_v1 = sdk.fn('NET_DVR_CloseAlarmChan', [oracle.I32], oracle.I32)

    def apis(self, uid):
        param = lambda size, **kw: C.create_string_buffer(ac.setup_param(size, **kw), size)
        return {'V1': lambda: self.v1(uid), 'V30': lambda: self.v30(uid), 'V41_null': lambda: self.v41(uid, None),
                'V41_default': lambda: self.v41(uid, param(20)),
                'V41_all_fields': lambda: self.v41(uid, C.create_string_buffer(ac.setup_param(20, 2, 1, 1, 1, 1, 1, 3, 63, 0x1234, 1, 7, 1), 20)),
                'V50_no_subscription': lambda: self.v50(uid, param(148, v40=1), None, 0),
                'V50_subscription': lambda: self.v50(uid, param(148, v40=1), XML, len(XML))}


def packets(device):
    return [{'command': struct.unpack_from('!I', p, 12)[0], 'size': len(p), 'tail': bytes(p[32:]).hex()} for p in device.take()]


def probe(calls, patch, every_api=False):
    """Requests of one login; None when the SDK refused the login itself."""
    device = fm.RawDevice(login=fm.CapabilityLogin(patch))
    try:
        with calls.sdk.login(device) as uid:
            out = {}
            device.take()
            ok = calls.request(uid, C.create_string_buffer(ac.setup_param(20), 256)); time.sleep(.12)
            out['AlarmSetupRequest'] = {'ok': bool(ok), 'packets': packets(device)}
            for name, call in calls.apis(uid).items():
                if not every_api and name != 'V41_default':
                    continue
                device.take(); handle = call(); time.sleep(.15)
                out[name] = {'ok': handle >= 0, 'packets': packets(device)}
                if handle >= 0:
                    (calls.close_v1 if name == 'V1' else calls.close)(handle); time.sleep(.05); device.take()
            return out
    except oracle.LoginUnavailable:
        return None
    finally:
        device.close()


def shape(result):
    return None if result is None else {k: [(p['command'], p['size'], p['tail']) for p in v['packets']] for k, v in result.items()}


def scan(calls, first, last):
    """Bits of bytes first..last that change the requests ([changed], [refused logins])."""
    reference = probe(calls, {})
    changed, refused = [], []
    for byte in range(first, last + 1):
        for bit in range(8):
            result = probe(calls, {byte: 1 << bit})
            if result is None:
                refused.append([byte, bit])
            elif shape(result) != shape(reference):
                changed.append([byte, bit])
    return changed, refused


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--sdk-dir', required=True)
    parser.add_argument('--jobs', type=int, default=4)
    parser.add_argument('--scan-range', nargs=2, type=int, help=argparse.SUPPRESS)  # child process
    args = parser.parse_args(argv)
    calls = Calls(oracle.Sdk.load(args.sdk_dir))
    size = oracle.SyntheticLogin().info_size
    if args.scan_range:
        changed, refused = scan(calls, *args.scan_range)
        print('RESULT ' + json.dumps({'changed': changed, 'refused': refused}), flush=True)
        return 0
    import subprocess
    step = -(-(size - 4) // args.jobs)
    ranges = [(first, min(first + step - 1, size - 1)) for first in range(4, size, step)]
    children = [subprocess.Popen([sys.executable, '-W', 'ignore', __file__, '--sdk-dir', args.sdk_dir, '--scan-range', str(a), str(b)],
                                 stdout=subprocess.PIPE, text=True) for a, b in ranges]
    changed, refused = [], []
    for child in children:
        out, _ = child.communicate()
        marker = [line for line in out.splitlines() if line.startswith('RESULT ')]
        if child.returncode or not marker:
            raise SystemExit('scan child failed: nothing written')
        part = json.loads(marker[-1][7:]); changed += part['changed']; refused += part['refused']
    print('changed', changed, 'refused', refused, flush=True)
    rows = {'reference': probe(calls, {}, every_api=True)}
    for byte, bit in changed:
        rows['%d.%d' % (byte, bit)] = probe(calls, {byte: 1 << bit}, every_api=True)
    data = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'loopback_peer_only': True, 'synthetic_only': True,
            'login_body_size': size, 'changed_bits': changed, 'login_refused_bits': refused, 'rows': rows}
    FIXTURE.write_text(json.dumps(data, indent=1, sort_keys=True) + '\n', encoding='utf-8', newline='\n')
    print('written', FIXTURE.name, 'changed', changed, 'refused', refused)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
