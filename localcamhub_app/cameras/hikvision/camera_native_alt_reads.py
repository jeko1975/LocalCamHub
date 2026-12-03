# Copyright (C) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private alternative HCNetSDK GETs for gaps the SDK path leaves on the owner's cameras.

Not enabled in production, not reachable from HTTP routes or workers, no DLL. Each row
of ``ALTERNATIVES`` is a GET whose request form the original SDK V6.1.9.4 emitted on
the loopback bench (``camera_native_config_table``) and which the 2026-11-27 physical
read check did NOT try. Several have no measured reply size, so the generic engine
(``camera_native_config.get_config``) refuses them; ``shape_read`` sends the same
request and reports only the reply SHAPE (status, size, size-word check). The payload
stays inside the returned object (``repr=False``) for private callers; the owner tool
saves only outcome classes and channel-equality flags, never bytes or digests.

Examples of what the shape tells:

* GET_RECORDCFG (108, wire 0x20220): legacy record configuration, a different wire
  command from GET1004/1008 (both 0x110020, refused by the C90);
* GET1067 on header channel 1 and 2: already equal SDK vs native on the C90, but nobody
  compared lens 1 with lens 2; ``compare_channels`` tells whether the header channel
  really selects the second lens;
* GET_CCDPARAMCFG_EX / GET_ISP_CAMERAPARAMCFG (same wire 0x111096, family 0x63000102,
  header channel): the SDK's extended image GETs, reply size never measured.

GETs whose names suggest secrets (``camera_native_config.SENSITIVE_NAMES``) are refused;
SET words are never emitted. One request per call, no retry. ``shape_read`` reads the
reply header through ``session.wire()``: with a ``camera_native_session_v2.SessionV2``
that connection is re-login aware, so a status 151/30/34 reply (session refused, request
not executed) makes the session log in again and resend that one GET, as the SDK does.
"""
from dataclasses import dataclass, field
import hashlib
import struct
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_config as cfg

MAX_SHAPE_REPLY = 256 * 1024


@dataclass(frozen=True)
class Alternative:
    key: str
    sdk: int
    lenses: tuple        # lenses to try (1, 2); (None,) = command without channel selector.
                         # The caller maps lens n to channel session.first + n - 1.
    gap: str
    rationale: str


ALTERNATIVES = tuple(Alternative(*row) for row in (
    ('record_legacy', 108, (1, 2), 'c90_recording',
     'GET_RECORDCFG: wire 0x20220 (268 bytes), not the 0x110020 refused by the C90'),
    ('ccd_lens_select', 1067, (1, 2), 'c90_lens2_image',
     'GET_CCDPARAMCFG with header channel 2: does the reply differ from channel 1?'),
    ('ccd_ex', 3368, (1, 2), 'c90_lens2_image',
     'GET_CCDPARAMCFG_EX: family 0x63000102, header channel, size unmeasured'),
    ('isp_camera', 3255, (1, 2), 'c90_lens2_image',
     'GET_ISP_CAMERAPARAMCFG: same wire as _EX, size unmeasured'),
    ('preset_name', 3383, (1,), 'ptz', 'GET_PRESET_NAME: preset table without moving'),
    ('preset_num', 3226, (1,), 'ptz', 'GET_PRESET_NUM: preset count, size unmeasured'),
    ('ptz_ctrl_info', 1715, (1,), 'ptz', 'GET_PTZ_CTRL_INFO: PTZ control state, size unmeasured'),
    ('motion_track', 3228, (1,), 'vca', 'GET_MOTION_TRACK_CFG: auto-tracking (H8c/C6N pan-tilt)'),
    ('vca_ctrl', 165, (None,), 'vca', 'GET_VCA_CTRLCFG: VCA control (148 bytes)'),
    ('rule_cfg', 153, (1,), 'vca', 'GET_RULECFG: VCA rules (1740 bytes)'),
    ('track_cfg', 161, (1,), 'vca', 'GET_TRACK_CFG: VCA tracking (132 bytes)'),
))
BY_KEY = {item.key: item for item in ALTERNATIVES}
SDK_COMMANDS = frozenset(item.sdk for item in ALTERNATIVES)


def channel_of(session, lens):
    """Channel number of a lens from the login layout (first channel, lens count)."""
    if lens is None:
        return None
    if type(lens) is not int or not 1 <= lens <= session.count:
        raise cfg.InputPolicyError('Lens not exposed by this camera.')
    return session.first + lens - 1


def _check_table():
    set_wires = {entry.wire for (kind, _), entry in cfg.COMMANDS.items() if kind == 'SET'}
    for item in ALTERNATIVES:
        entry = cfg.lookup(item.sdk, 'GET')
        if entry.sensitive or entry.wire in set_wires:
            raise RuntimeError('Alternative GET table includes a sensitive or SET word.')
        for lens in item.lenses:
            cfg.tail_bytes(entry, lens)
    if len(BY_KEY) != len(ALTERNATIVES):
        raise RuntimeError('Duplicate alternative GET key.')


_check_table()


def wires():
    """Wire command words this module can send (used by the owner tool's guard)."""
    return frozenset(cfg.lookup(item.sdk, 'GET').wire for item in ALTERNATIVES)


@dataclass(frozen=True)
class Shape:
    sdk: int
    channel: object
    outcome: str                 # answered | refused_status13 | refused_status | no_reply_closed | no_reply_silent | oversize
    status: int = None
    size: int = 0                # payload bytes after the 16-byte header
    size_measured: bool = False  # size among those the SDK accepted on the bench
    size_word_ok: bool = None    # payload starts with its own size where the SDK checks it
    payload: bytes = field(default=b'', repr=False)

    @property
    def digest(self):
        return hashlib.sha256(self.payload).hexdigest() if self.outcome == 'answered' else None

    def public(self):
        """Outcome classes only: no bytes, no digest."""
        return {'sdk': self.sdk, 'channel': self.channel, 'outcome': self.outcome, 'status': self.status,
                'size': self.size, 'size_measured': self.size_measured, 'size_word_ok': self.size_word_ok}


def request(session, sdk_command, channel):
    """Authenticated request bytes, through the generic engine's SDK-measured framing."""
    if sdk_command not in SDK_COMMANDS:
        raise cfg.UnknownCommand('Not an alternative GET of this module: refused.')
    entry = cfg.lookup(sdk_command, 'GET')
    return entry, cfg.build_request(session, entry, channel)


def shape_read(session, sdk_command, channel=None):
    """One GET; classify the reply shape. Network errors become no_reply classes."""
    entry, packet = request(session, sdk_command, channel)
    try:
        with session.wire() as wire:
            wire.send(packet)
            size, _word2, status, returned = struct.unpack('!4I', wire.read(16))
            if size in (0, 16):
                body = b''
            elif not 16 < size <= 16 + MAX_SHAPE_REPLY:
                return Shape(sdk_command, channel, 'oversize', status, max(size - 16, 0))
            else:
                body = wire.read(size - 16)
    except native.NativeNetworkError as error:
        closed = str(error) in ('La telecamera ha chiuso il trasferimento SD: riprovare.',
                                'Lettura SD interrotta: riprovare.')
        return Shape(sdk_command, channel, 'no_reply_closed' if closed else 'no_reply_silent')
    if status == 13 and not body:
        return Shape(sdk_command, channel, 'refused_status13', status)
    if status != 1 or returned != 0 or not body:
        return Shape(sdk_command, channel, 'refused_status', status, len(body))
    return Shape(sdk_command, channel, 'answered', status, len(body), entry.size_ok(len(body)),
                 entry.word_ok(body) if entry.size_word else None, body)


def compare_channels(first, second, first_again):
    """Lens selector verdict from three shapes (channel A, channel B, channel A again).

    'volatile' when A changes between its two reads (nothing can be concluded),
    'differs' when B differs from both A reads, 'same' when B equals A, otherwise the
    first non-answered outcome."""
    for shape in (first, second, first_again):
        if shape.outcome != 'answered':
            return shape.outcome
    if first.payload != first_again.payload:
        return 'volatile'
    return 'same' if second.payload == first.payload else 'differs'
