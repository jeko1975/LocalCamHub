# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Resolve-server queries (NET_DVR_GetDVRIPByResolveSvr(_EX), NET_DVR_GetDVRNAMEByResolveSvr).

Private candidate: no production route uses it; it does not load the vendor SDK. The wire
form was measured with the original HCNetSDK V6.1.9.4 against a loopback resolve server
with synthetic data only (tools/rest_functions_sdk_capture.py section 'resolve_server',
test_rest_functions_sdk_fixtures.json, 2026-11-27). Nothing was sent to a real server.

One TCP connection to the server the caller names, all fields little endian:

* request: LE32 total size, 8 zero bytes, command byte (1 = address by name/serial, 2 =
  name by address), then for command 1 LE32 name length + name (at most 32 bytes: longer
  names were cut to 32), LE32 serial length + serial, 4 zero bytes; for command 2 LE32 4 +
  the IPv4 address (0.0.0.0 for text that is not an IPv4 address).
* reply: LE32 total size (big endian or larger than the bytes sent -> error 9), 8 bytes
  (not checked), a status byte, 4 bytes not used, then for command 1 the IPv4 address at
  offsets 17..20 (returned as dotted text) and the LE16 port at 21..22; for command 2 the
  name from offset 17 up to its NUL or the end, at most 32 bytes. Missing bytes count as
  zero. Success status: 1 for command 1 (any other -> error 9), 3 for command 2 (any other
  -> error 29).

Not reproduced: when the binary exchange fails the SDK opens a second connection and POSTs
``/deviceService/queryDeviceInfoBySerial.do`` (XML with the serial); that reply format is
not measured, so the native side stops with error 9 instead. For a 32-byte name the SDK's
output is not NUL-terminated (it ran into adjacent memory on the bench); here the 32
bytes are returned.
"""
from __future__ import annotations
import ipaddress
import socket
import struct

COMMAND_IP_BY_NAME, COMMAND_NAME_BY_IP = 1, 2
STATUS_IP_OK, STATUS_NAME_OK = 1, 3
NAME_MAX = 32
SERIAL_MAX = 48  # longest serial sent on the bench
SDK_ERROR_RECV, SDK_ERROR_NAME, SDK_ERROR_PARAMETER = 9, 29, 17
MAX_REPLY = 4096


class ResolveError(OSError):
    def __init__(self, message, sdk_error=None):
        super().__init__(message); self.sdk_error = sdk_error


def _packet(command, body):
    payload = bytes(8) + bytes((command,)) + body
    return struct.pack('<I', 4 + len(payload)) + payload


def ip_by_name_request(name, serial):
    """Command 1 request, byte-identical to the SDK's for the same name and serial."""
    if type(name) is not bytes or type(serial) is not bytes or len(serial) > SERIAL_MAX:
        raise ResolveError('Invalid name or serial.', SDK_ERROR_PARAMETER)
    name = name[:NAME_MAX]
    return _packet(COMMAND_IP_BY_NAME, struct.pack('<I', len(name)) + name + struct.pack('<I', len(serial)) + serial + bytes(4))


def name_by_ip_request(address):
    if type(address) is not str:
        raise ResolveError('Invalid address.', SDK_ERROR_PARAMETER)
    try:
        packed = ipaddress.IPv4Address(address).packed
    except ValueError:
        packed = bytes(4)
    return _packet(COMMAND_NAME_BY_IP, struct.pack('<I', 4) + packed)


def _framed(reply):
    if type(reply) is not bytes or len(reply) < 4:
        raise ResolveError('No reply.', SDK_ERROR_RECV)
    size = struct.unpack_from('<I', reply)[0]
    if not 4 <= size <= len(reply):
        raise ResolveError('Reply size not accepted by the SDK.', SDK_ERROR_RECV)
    body = reply[:size]
    return body + bytes(max(0, 23 - len(body)))  # missing bytes count as zero


def parse_ip_by_name_reply(reply):
    """(dotted IPv4 text, port) the SDK writes to sGetIP and *dwPort."""
    body = _framed(reply)
    if body[12] != STATUS_IP_OK:
        raise ResolveError('The resolve server refused the query.', SDK_ERROR_RECV)
    return '.'.join(str(b) for b in body[17:21]), struct.unpack_from('<H', body, 21)[0]


def parse_name_by_ip_reply(reply):
    body = _framed(reply)
    if body[12] != STATUS_NAME_OK:
        raise ResolveError('The resolve server refused the query.', SDK_ERROR_NAME)
    name = body[17:struct.unpack_from('<I', reply)[0]][:NAME_MAX]
    end = name.find(b'\0')
    return name if end < 0 else name[:end]


def _exchange(server, port, packet, timeout):
    if type(server) is not str or type(port) is not int or not 0 < port < 65536:
        raise ResolveError('Invalid server.', SDK_ERROR_PARAMETER)
    try:
        with socket.create_connection((server, port), timeout=timeout) as sock:
            sock.sendall(packet)
            reply = b''
            while len(reply) < 4 or len(reply) < min(struct.unpack_from('<I', reply)[0], MAX_REPLY):
                chunk = sock.recv(MAX_REPLY - len(reply))
                if not chunk:
                    break
                reply += chunk
    except OSError:
        raise ResolveError('Resolve server not reachable or no reply.', SDK_ERROR_RECV) from None
    return reply


def get_dvr_ip_by_resolve_server(server, port, name, serial, *, timeout=5):
    """GetDVRIPByResolveSvr_EX: (IPv4 text, port). One request, never retried."""
    packet = ip_by_name_request(name, serial)
    return parse_ip_by_name_reply(_exchange(server, port, packet, timeout))


def get_dvr_name_by_resolve_server(server, port, address, *, timeout=5):
    """GetDVRNAMEByResolveSvr: the device name bytes."""
    packet = name_by_ip_request(address)
    return parse_name_by_ip_reply(_exchange(server, port, packet, timeout))
