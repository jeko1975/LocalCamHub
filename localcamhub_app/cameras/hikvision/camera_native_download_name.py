# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pure private by-name OPEN/ACK/START subset; no transport or file I/O.

Compared with NET_DVR_GetFileByName against a wholly synthetic SDK peer. This
supports only two synthetic ACK profiles and the zero-argument START serializer.
It does not implement downloading, stop, resume, ranges or media validation.
It is not wired into production or worker input.
The caller must select an opaque filename from the same camera's catalog.
"""
import re
import struct

COMMAND = 0x30101
MAX_NAME_BYTES = 32


class DownloadNameError(ValueError):
    pass


class DownloadNameRejected(DownloadNameError):
    """Recognized synthetic negative OPEN reply; reason/retry semantics unmapped."""


def parse_open_ack(frame):
    """Accept only the exact synthetic SDK-tested success or rejection shape.

    Returning True certifies this narrow packet profile, not an operational
    device handle, completed download or parity for any other ACK variant.
    """
    if type(frame) is not bytes or len(frame) not in (16,44):
        raise DownloadNameError('Risposta apertura SD non verificata.')
    header=struct.unpack('!4I',frame[:16])
    if header==(16,0x29000000,1,0) and len(frame)==16:return True
    if header==(44,0x3a000000,18,0) and frame[16:]==b'\0'*24+struct.pack('!I',40):
        raise DownloadNameRejected('Apertura SD rifiutata.')
    raise DownloadNameError('Risposta apertura SD non verificata.')


def start_request():
    """Serialize only the tested zero-input START; no offset/resume contract.

    A future transport caller must first obtain a validated successful OPEN ACK.
    This pure function sends nothing and owns no connection or handle.
    """
    return 0x30103,b'\0'*4


def request(name):
    """Return (native command, tail), with an intentionally narrow ASCII token.

    Native catalog names currently fit32 bytes. The SDK also serialized33/63/64
    bytes in synthetic tests; they remain outside this candidate's contract.
    Session.command supplies the existing authenticated framing. No byte offset,
    range or local destination is accepted or silently ignored here.
    """
    if type(name) is not bytes or not 1 <= len(name) <= MAX_NAME_BYTES:
        raise DownloadNameError('Nome filmato SD non valido.')
    if re.fullmatch(rb'[A-Za-z0-9][A-Za-z0-9_.-]*', name) is None or b'..' in name:
        raise DownloadNameError('Nome filmato SD non valido.')
    # The SDK sends exactly these bytes, no terminating NUL or fixed padding.
    return COMMAND, name
