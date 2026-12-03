# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Header-only replies of the device command port: ACK, measured rejection, short ACK.

The single reply-header classifier of the native code (2026-11-27): camera_native.read_ack,
and through it the PTZ and ability ACK paths, judge replies with ``classify``. The duplicate
camera_native_reply_header.py was merged into this module (its session-bench rows are in
test_native_header_reply.py). Ideas checked from pyEzvizApi
(Apache-2.0, re-implemented, no code copied): the exact PTZ ACK (16, 1, 1, 0) of
PR #457 (merge f24b74191a4bfcfc7e92c09c29abe8703f53dee5), and ``allow_short_ack=False``
plus ``capabilities_error`` for a header-only rejection of PR #304 (commit
a72e4be2da8985a918c27c8fc24906cfaa63be32). Every rule below comes from the original
HCNetSDK V6.1.9.4 on the loopback bench instead (tools/pyezvizapi_ptz_ack_capture.py ->
test_pyezvizapi_ptz_ack_fixtures.json), measured identically for
PTZControlWithSpeed_Other (0x30203), GetDeviceAbility (0x11000) and GetDVRConfig 1040
(0x110040):

* the status word (third header word) alone decides; the second word is ignored by the
  SDK (0x77 or 151 there with status 1 is a success). pyEzvizApi's rejection rule
  "second word == status" is stricter than the SDK and is reported only as a hint;
* a size word below 16 (0, 8, 15) fails with error 43 for status 1 and status 13 alike
  (session bench, tools/session_socket_bench.py ``short_replies``); only statuses 30, 34
  and 151 are checked before the size (re-login, then their own error). The only short
  ACK accepted is the measured search ACK of 0x111040 (size word 0,
  ``camera_native.Wire.frame(short_ack=True)`` in ``Session.files``);
* a complete 16-byte header-only reply with status != 1 is a rejection; ``SDK_ERRORS``
  maps the status to NET_DVR_GetLastError. Statuses 30, 34 and 151 make the SDK log in
  again and resend the request (three sends in all) before it reports the error;
* a nonzero fourth word with status 1 is accepted by the SDK (5 measured for PTZ and
  ability: ``fourth_words``); a 4-byte payload after a status-1 header fails PTZ with 43
  and is accepted by GetDeviceAbility; GET time (0x20500) and GET1040 fail with 6 on an
  empty status-1 reply.

``classify`` returns ``positive`` only for the exact form both the bench and the
pyEzvizApi C6N capture show, (16, w, 1, 0) without payload (``word1`` can require
w == 1, the form real cameras send). Anything not measured is ``uncertain``: the caller
must not retry an uncertain send (except a stop) and must re-read state.
"""
from collections import namedtuple
import struct
from localcamhub_app.cameras.hikvision import camera_native as native

HEADER = 16
MAX_BODY = 1024 ** 2
SHORT_ACK_ERROR = 43
POSITIVE, REJECTED, UNCERTAIN = 'positive', 'rejected', 'uncertain'
# Device status -> SDK error, measured on the bench (word1 1, size 16, fourth word 0).
# One table for the whole native code: camera_native.SDK_STATUS_ERRORS (+ the statuses the
# SDK reports unchanged).
SDK_ERRORS = {**native.SDK_STATUS_ERRORS, **{status: status for status in native.SDK_STATUS_SAME}}
RELOGIN_STATUSES = frozenset({30, 34, 151})
MEASURED_COMMANDS = frozenset({0x30203, 0x11000, 0x110040, 0x20500})
SHORT_ACK_COMMANDS = frozenset({0x111040})  # measured physically: search ACK with size word 0
EMPTY_REPLY_ERRORS = {0x110040: 6, 0x20500: 6}  # GETs that need their body (both benches)

Reply = namedtuple('Reply', 'size word1 status returned body')


def parse(raw):
    """Reply from raw bytes (header + body as received)."""
    if type(raw) is not bytes or len(raw) < HEADER:
        raise ValueError('Intestazione di risposta incompleta.')
    size, word1, status, returned = struct.unpack_from('!4I', raw)
    return Reply(size, word1, status, returned, raw[HEADER:size] if size > HEADER else b'')


def read_reply(wire, limit=MAX_BODY):
    """Read one reply keeping its size word (``Wire.frame`` hides size 0).

    A short size word (< 16) leaves nothing more to read. Test doubles that only
    provide ``frame()`` are read through it (size then counts as 16 + body).
    """
    read = getattr(wire, 'read', None)
    if read is None:
        word1, status, returned, body = wire.frame()
        return Reply(HEADER + len(body), word1, status, returned, body)
    size, word1, status, returned = struct.unpack('!4I', read(HEADER))
    if size > HEADER + limit:
        raise native.NativeError('Risposta oltre il limite previsto.')
    return Reply(size, word1, status, returned, read(size - HEADER) if size > HEADER else b'')


def pyezvizapi_rejection(reply):
    """pyEzvizApi's capability-rejection rule (PR #304): complete header-only reply with
    second word == status not in (0, 1). Only a cross-check hint, never a decision."""
    return reply.size == HEADER and not reply.body and reply.word1 == reply.status and reply.status not in (0, 1)


def short_size_error(status):
    """SDK error of a reply whose size word is below 16: re-login statuses first, else 43."""
    return SDK_ERRORS[status] if status in RELOGIN_STATUSES else SHORT_ACK_ERROR


def rejection_code(reply):
    """Raw device status of a complete header-only refusal (pyEzvizApi ``capabilities_error``),
    or None; never set for short headers or replies with data."""
    return reply.status if reply.size == HEADER and not reply.body and reply.status != 1 else None


def classify(reply, *, word1=None, payload=False, body_size=None, fourth_words=(0,), short_ack=False):
    """Classify one reply. ``word1``: required second word for ``positive`` (None: any,
    as the SDK). ``payload``: False (control ACK: data makes the reply uncertain, PTZ
    fails with 43 in the SDK), True (data optional, GetDeviceAbility) or 'required'
    (GET: a header-only ACK is uncertain, GetDVRConfig 1040 fails with 6 in the SDK).
    ``body_size``: the only data length accepted (e.g. 116 for GET1040); otherwise the
    caller validates the data itself. ``fourth_words``: fourth header words accepted with
    status 1 (the SDK also accepts 5). ``short_ack``: the request has a measured size-0 ACK."""
    if payload not in (False, True, 'required'):
        raise ValueError('payload must be False, True or "required"')
    if not isinstance(reply, Reply):
        raise TypeError('Reply required')
    result = {'class': UNCERTAIN, 'reason': None, 'device_status': reply.status, 'sdk_error': None,
              'sdk_relogin': reply.status in RELOGIN_STATUSES, 'pyezvizapi_rejection': pyezvizapi_rejection(reply)}
    if reply.size < HEADER:
        if short_ack and reply.size == 0 and reply.status == 1 and reply.returned in fourth_words:
            result.update({'class': POSITIVE, 'reason': 'measured_short_ack', 'sdk_error': 0})
            return result
        result.update(reason='short_ack', sdk_error=short_size_error(reply.status))
        return result
    if reply.status != 1:
        if reply.size != HEADER or reply.body:
            result['reason'] = 'rejection_with_payload_unmeasured'
        elif reply.status in SDK_ERRORS:
            result.update({'class': REJECTED, 'reason': 'measured_status', 'sdk_error': SDK_ERRORS[reply.status]})
        else:
            result['reason'] = 'unmeasured_status'
        return result
    if reply.returned not in fourth_words:
        result['reason'] = 'nonzero_fourth_word'
    elif word1 is not None and reply.word1 != word1:
        result['reason'] = 'second_word_unmeasured'
    elif reply.body and not payload:
        result['reason'] = 'unexpected_payload'
    elif not reply.body and payload == 'required':
        result['reason'] = 'missing_payload'
    elif reply.body and body_size is not None and len(reply.body) != body_size:
        result['reason'] = 'payload_size_unmeasured'
    elif reply.size != HEADER + len(reply.body):
        result['reason'] = 'size_mismatch'
    else:
        result.update({'class': POSITIVE, 'reason': 'measured_ack' if not reply.body else 'measured_data', 'sdk_error': 0})
    return result


def sdk_outcome(reply, command):
    """What the original SDK returned for this reply on the bench: (ok, error), or None
    when the reply shape or the command was not measured. ``command`` is the wire command."""
    if command not in MEASURED_COMMANDS:
        return None
    if reply.size < HEADER:
        return (0, short_size_error(reply.status))
    if reply.status != 1:
        return (0, SDK_ERRORS[reply.status]) if reply.size == HEADER and not reply.body and reply.status in SDK_ERRORS else None
    if reply.size == HEADER and not reply.body:
        return (0, EMPTY_REPLY_ERRORS[command]) if command in EMPTY_REPLY_ERRORS else (1, 0)
    if command == 0x30203:
        return (0, SHORT_ACK_ERROR)
    if command == 0x11000:
        return (1, 0)  # the body is copied to the caller's buffer
    if command == 0x110040 and len(reply.body) == 4:
        return (0, 6)  # measured with a 4-byte body only (the structure is 116 bytes)
    return None
