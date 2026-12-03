# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run capture of NET_DVR_STDXMLConfig(_Conv) on a loopback fake device.

NOT part of the runtime package and never imported by it. The original SDK logs in
to tools/sdk_oracle.FakeDevice (synthetic login, 127.0.0.1 only); every request is
answered by the fake and never reaches a camera, so PUT/POST/DELETE serializations
can be recorded safely. Output: test_stdxml_sdk_fixtures.json with

* the 0x117000 tail for GET/PUT/POST/DELETE requests, with and without body, with
  and without the trailing CRLF, and with byForceEncrpt=1;
* how replies (descriptor prefix variants, XML/JSON, error statuses, small output
  buffer) end up in the output/status buffers and in the return value.

    python tools/stdxml_sdk_capture.py --sdk-dir <folder with HCNetSDK.dll>
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
from pathlib import Path
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_stdxml_sdk_fixtures.json'
I32, U32, P = C.c_int32, C.c_uint32, C.c_void_p
STDXML = 0x117000
XML = b'<?xml version="1.0" encoding="UTF-8"?><DeviceInfo version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema"><model>SYN-1</model></DeviceInfo>'
STATUS_XML = b'<?xml version="1.0" encoding="UTF-8"?><ResponseStatus version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema"><requestURL>/ISAPI/System/deviceInfo</requestURL><statusCode>4</statusCode><statusString>Invalid Operation</statusString><subStatusCode>notSupport</subStatusCode></ResponseStatus>'
JSON = b'{"servicesSwitch":{"hiksdk":1,"web":0,"rtsp":1}}'
REQUESTS = [
    ('get_device_info', b'GET /ISAPI/System/deviceInfo\r\n', b''),
    ('get_device_info_no_crlf', b'GET /ISAPI/System/deviceInfo', b''),
    ('get_capabilities', b'GET /ISAPI/System/capabilities\r\n', b''),
    ('get_streaming_channel', b'GET /ISAPI/Streaming/channels/101\r\n', b''),
    ('get_image_channel', b'GET /ISAPI/Image/channels/1\r\n', b''),
    ('get_event_triggers', b'GET /ISAPI/Event/triggers\r\n', b''),
    ('get_storage', b'GET /ISAPI/ContentMgmt/Storage\r\n', b''),
    ('get_json_query', b'GET /ISAPI/EZVIZ/IPC/System/servicesSwitch?format=json\r\n', b''),
    ('put_with_body', b'PUT /ISAPI/Image/channels/1/color\r\n', b'<Color version="2.0"><brightnessLevel>50</brightnessLevel></Color>'),
    ('post_with_body', b'POST /ISAPI/Synthetic/test\r\n', b'{"synthetic":1}'),
    ('delete_no_body', b'DELETE /ISAPI/Synthetic/test/1\r\n', b''),
    ('put_no_body', b'PUT /ISAPI/Synthetic/test\r\n', b''),
    ('lowercase_get', b'get /ISAPI/System/deviceInfo\r\n', b''),
]


def descriptor(payload, fmt=1, reserved=0):
    return struct.pack('<3I', 12 + len(payload), reserved, fmt)


REPLIES = {
    'xml_fmt1': oracle.frame(7, 1, descriptor(XML) + XML),
    'xml_fmt0': oracle.frame(7, 1, descriptor(XML, 0) + XML),
    'xml_zero_prefix': oracle.frame(7, 1, bytes(12) + XML),
    'xml_no_prefix': oracle.frame(7, 1, XML),
    'json_fmt1': oracle.frame(7, 1, descriptor(JSON) + JSON),
    'status_xml_fmt1': oracle.frame(7, 1, descriptor(STATUS_XML) + STATUS_XML),
    'empty_descriptor': oracle.frame(7, 1, descriptor(b'')),
    'empty': oracle.frame(7, 1),
    'wire_status13': oracle.frame(0, 13), 'wire_status2': oracle.frame(0, 2), 'wire_status23': oracle.frame(0, 23),
    'returned_nonzero': oracle.frame(7, 1, descriptor(XML) + XML, 3),
}


class XmlInput(C.Structure):
    _fields_ = [('size', U32), ('url', P), ('url_len', U32), ('body', P), ('body_len', U32), ('timeout', U32),
                ('encrypt', C.c_ubyte), ('reserved', C.c_ubyte * 31)]


class XmlOutput(C.Structure):
    _fields_ = [('size', U32), ('out', P), ('out_size', U32), ('returned', U32), ('status', P), ('status_size', U32),
                ('reserved', C.c_ubyte * 32)]


def call(sdk, fn, uid, url, body=b'', encrypt=0, out_size=4096, status_size=1024):
    # NUL-terminated: the SDK reads the URL as a C string (an unterminated buffer leaked bytes).
    url_buffer = C.create_string_buffer(url); body_buffer = C.create_string_buffer(body, len(body)) if body else None
    out = C.create_string_buffer(out_size); status = C.create_string_buffer(status_size)
    request = XmlInput(C.sizeof(XmlInput), C.cast(url_buffer, P), len(url), C.cast(body_buffer, P) if body else None,
                       len(body), 3000, encrypt)
    reply = XmlOutput(C.sizeof(XmlOutput), C.cast(out, P), out_size, 0, C.cast(status, P), status_size)
    ok = fn(uid, C.byref(request), C.byref(reply))
    return {'result': ok, 'error': sdk.last_error(), 'returned_size': reply.returned,
            'out_hex': out.raw[:reply.returned if 0 < reply.returned <= out_size else 0].hex(),
            'out_nonzero_upto': len(out.raw.rstrip(b'\0')), 'status_text': status.raw.split(b'\0', 1)[0].decode('latin-1')}


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    oracle.add_bench_arguments(parser)
    parser.add_argument('--output', default=str(FIXTURE))
    return parser


def _capture_main(argv=None):
    args = build_parser().parse_args(argv)
    reply = {'value': REPLIES['xml_fmt1']}
    handlers = {STDXML: lambda packet, device: reply['value']}
    data = {'source': 'original HCNetSDK, loopback fake device only, synthetic values',
            'input_struct_size': C.sizeof(XmlInput), 'output_struct_size': C.sizeof(XmlOutput)}
    with oracle.bench(args, handlers) as (sdk, device, uid):
        data['dll_sha256'] = sdk.dll_sha256
        functions = {name: sdk.fn(name, [I32, P, P], I32) for name in ('NET_DVR_STDXMLConfig', 'NET_DVR_STDXMLConfig_Conv')}
        requests = {}
        for name, fn in functions.items():
            for label, url, body in REQUESTS:
                for encrypt in ((0, 1) if label == 'get_device_info' else (0,)):
                    device.take()
                    outcome = call(sdk, fn, uid, url, body, encrypt); time.sleep(.05)
                    packets = [p for p in device.take() if struct.unpack_from('!I', p, 12)[0] != oracle.LOGIN]
                    key = '%s/%s%s' % (name, label, '/encrypt' if encrypt else '')
                    requests[key] = {'url': url.decode(), 'body': body.decode(), 'result': outcome['result'], 'error': outcome['error'],
                                     'packets': [{'command': hex(oracle.request_fields(p)['command']), 'channel_be16': oracle.request_fields(p)['channel_be16'],
                                                  'tail_hex': oracle.request_fields(p)['tail'].hex()} for p in packets]}
        data['requests'] = requests
        replies = {}
        fn = functions['NET_DVR_STDXMLConfig']
        for name, value in REPLIES.items():
            reply['value'] = value
            for out_size in (4096, 16):
                replies['%s/out%d' % (name, out_size)] = call(sdk, fn, uid, b'GET /ISAPI/System/deviceInfo\r\n', out_size=out_size)
        data['replies'] = replies
        data['xml_text'] = XML.decode(); data['status_xml_text'] = STATUS_XML.decode(); data['json_text'] = JSON.decode()
    cio.write_json_atomic(args.output, data, indent=1, sort_keys=True)
    print('written', args.output)
    return 0



def main(argv=None):
    try:
        return _capture_main(argv)
    except oracle.LoginUnavailable as error:  # nothing has been written yet
        return cio.login_failed(error)


if __name__ == '__main__':
    raise SystemExit(main())
