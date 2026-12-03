# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private staged by-name transport subset. No production dispatcher imports it.

The 19/20/21 framing and zero-input START were accepted by the reference SDK
against a wholly synthetic peer. This adapter is deliberately stricter than the
SDK: empty streams and repeated headers are refused. A returned receipt certifies
protocol termination only. The caller must validate decoded media and duration
before publishing/indexing the raw output. Real by-name recordings are unverified.
"""
from dataclasses import dataclass
from pathlib import Path
import struct
from localcamhub_app.cameras.hikvision.camera_native import NativeError, NativeNetworkError
from localcamhub_app.cameras.hikvision.camera_native_download_name import request, parse_open_ack, start_request

MAX_BYTES=900*1024**2
MAX_BLOCKS=1_000_000

@dataclass(frozen=True)
class TransferReceipt:
    bytes_written:int
    protocol_end_received:bool=True
    media_validated:bool=False


def download_by_name(session,name,path,max_bytes,progress=None):
    """Receive one narrow by-name stream into a NEW raw staging file.

    ``session`` is an existing authorized native Session; its deadline, idle and
    stop checks govern every send/read. Filename must come from that session's
    own catalog, a caller responsibility. Never accepts a remote address, offset,
    resume range, speed request, destination overwrite or production opt-in flag.
    Cancellation closes the transfer connection. No STOP packet is invented.
    """
    command,tail=request(name)
    if type(max_bytes) is not int or not 1024<=max_bytes<=MAX_BYTES:
        raise NativeError('Limite del filmato SD non valido.')
    target=Path(path);created=False;written=0;header_seen=False
    try:
        with session.wire(idle=90) as wire:
            wire.send(session.command(command,tail))
            # OPEN uses control framing. Preserve the original size word so the
            # exact integrated ACK parser cannot normalize an unknown profile.
            header=wire.read(16);size=struct.unpack_from('!I',header)[0]
            if size not in (16,44):raise NativeError('Risposta apertura SD non verificata.')
            parse_open_ack(header+wire.read(size-16))
            # Exclusive creation prevents overwriting any existing raw/media file.
            with target.open('xb') as output:
                created=True
                wire.send(session.command(*start_request()))
                for _ in range(MAX_BLOCKS):
                    kind,payload=wire.block()
                    if kind==19 and not header_seen:
                        if len(payload)<20 or struct.unpack_from('!I',payload,12)[0]!=len(payload)-16 or payload[16:20]!=b'IMKH':
                            raise NativeError('Intestazione video SD non supportata.')
                        payload=payload[16:];header_seen=True
                    elif kind==20 and header_seen:
                        pass
                    elif kind==21 and not payload and header_seen and written>=1024:
                        wire.check()
                        return TransferReceipt(written)
                    else:
                        raise NativeNetworkError('Filmato SD incompleto o formato non verificato.')
                    if written+len(payload)>max_bytes:
                        raise NativeError('Filmato oltre lo spazio disponibile.')
                    output.write(payload);written+=len(payload)
                    if progress:progress(written)
                raise NativeError('Troppi blocchi nel filmato SD.')
    except BaseException:
        if created:target.unlink(missing_ok=True)
        raise
