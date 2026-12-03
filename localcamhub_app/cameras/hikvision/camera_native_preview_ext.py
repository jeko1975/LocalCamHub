# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native preview transports and the remaining preview-family calls (no SDK).

NOT used by the application: the live view keeps using the cameras' RTSP streams through
MediaMTX and the browser. Callers own authorization and the authenticated
camera_native.Session. Every wire fact below was measured on 2026-11-27 with the original
HCNetSDK V6.1.9.4 against loopback fake devices and synthetic data
(tools/fn_preview_alarm_sdk_capture.py -> test_fn_preview_alarm_sdk_fixtures.json); no
camera answered any of it.

RealPlay_V40 transports (NET_DVR_PREVIEWINFO.dwLinkMode; byProtoType changed nothing):

* 1 UDP and 3 RTP: OPEN 0x30001 with the TCP OPEN tail. The SDK accepts only a reply
  with a 52-byte body whose bytes 50:52 hold the device UDP port (BE16; 0 -> SDK error 9,
  shorter body 9, longer 43; bytes 0:50 were not interpreted). It then sends one datagram
  ``55`` from a new local UDP port to device:port and delivers every datagram received
  on that port verbatim as NET_DVR_STREAMDATA (RTP headers are not removed in mode 3).
  The TCP connection stays open and carries heartbeat 0x30006 every 5 s; stop sends
  nothing and closes both sockets.
* 2 multicast: OPEN 0x30002 (same tail), then GET 0x110000 (network configuration, 492
  bytes) on another connection: the group is the IPv4 address at offset 340 (0.0.0.0 ->
  SDK error 160). With a 52-byte OPEN body the SDK binds bytes 46:48 as the UDP port (with
  a plain 16-byte ACK it bound an ephemeral port, which no device can know: refused here).
  Datagrams arriving on that socket are delivered verbatim. No multicast datagram was
  sent on the bench (loopback unicast to the bound port only).
* 4 RTP over RTSP: GET-like request 0x20c04 with tail 00000010 01000000 00 x 8; the reply
  body (8..60 bytes) holds the RTSP port at 4:6 (longer or empty: the SDK tried port 554
  and failed). The SDK is then an RTSP client (see ``rtsp_describe`` & co. for the exact
  request texts, User-Agent NKPlayer-1.00.00.081112, Basic credentials only after a 401,
  empty ``Authorization:Basic`` on later requests). With ``server_port`` in the SETUP
  reply it opens a data connection and sends the session number as BE32, then PLAY;
  TEARDOWN at stop. No RTP framing tried on that data connection reached any callback:
  the data plane is NOT measured, so ``rtsp_session_plan`` only builds the requests.
* 5 RTP over HTTP: refused locally by the SDK (error 17).

RealPlaySpecial(lUserID, NET_DVR_PREVIEWINFO_SPECIAL) sends the same 0x20c04 query and
DESCRIBEs the caller's sURL (credentials in the URL are kept verbatim); with an RTSP
server answering, the handle is returned after the PLAY reply. ``RealPlaySpecialSession``
rebuilds that RTSP session (requests SDK-compared byte for byte) and SetESCallBack on it
follows ``EsDelivery`` (both near the end of this module, measured on 2026-12-01).

Calls on a TCP preview handle: RealPlayPause/RealPlayRestart return TRUE, send nothing and
do NOT stop the data callback (they act on the SDK's display only); an unknown handle
fails with 12. GetNPQStat/SetNPQNotifyParam return FALSE with error 0 and send nothing.
SetRealPlaySecretKey without a play window returns -1 with error 12 (with a window TRUE,
nothing sent); SetStandardDataCallBack(Ex) fails with 12 on TCP/UDP handles.

Device calls: NET_DVR_Preview 0x30300, NET_DVR_PreviewOne 0x3030d, NET_DVR_ClosePreview
0x111424, each with one BE32 argument; status 1 -> TRUE; 0/2/23/body/closed -> 9/2/49/43/9.
NET_DVR_SpringJPEGPicture 0x11130c, tail channel BE32, 00 14 01 00, wPicSize BE16,
wPicQuality BE16, 12 zero bytes; an empty ACK returns TRUE with 0 bytes, every reply body
tried failed with 43 (no picture-carrying form found).
"""
from __future__ import annotations
import base64
import hashlib
import ipaddress
import re
import socket
import struct
import threading
import time

from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_preview as preview

LINK_UDP, LINK_MULTICAST, LINK_RTP, LINK_RTSP, LINK_HTTP = 1, 2, 3, 4, 5
OPEN_UDP = 0x30001
OPEN_MULTICAST = 0x30002
NETWORK_GET = 0x110000
NETWORK_SIZE = 492
MULTICAST_OFFSET = 340
RTSP_PORT_QUERY = 0x20c04
RTSP_PORT_QUERY_TAIL = bytes.fromhex('00000010010000000000000000000000')
UDP_REPLY_BODY = 52
UDP_PORT_OFFSET = 50
MULTICAST_PORT_OFFSET = 46
PUNCH = b'\x55'
USER_AGENT = 'NKPlayer-1.00.00.081112'
PREVIEW_COMMAND = 0x30300
PREVIEW_ONE_COMMAND = 0x3030d
CLOSE_PREVIEW_COMMAND = 0x111424
SPRING_JPEG_COMMAND = 0x11130c

SDK_ERROR_ORDER = 12
SDK_ERROR_PARAMETER = 17
SDK_ERROR_RECV = 9
SDK_ERROR_BUFFER = 43
SDK_ERROR_MULTICAST_ADDRESS = 160
ONE_SHOT_ERRORS = {0: 9, 2: 2, 23: 49}  # measured for Preview/PreviewOne/ClosePreview
MAX_DATAGRAM = 65536



def open_udp_packet(device, info, link=LINK_UDP):
    """OPEN for UDP (1), RTP (3) and multicast (2): same tail as the TCP OPEN."""
    if link not in (LINK_UDP, LINK_RTP, LINK_MULTICAST):
        raise preview.PreviewNotSent('Trasporto non disponibile.')
    return device.command(OPEN_MULTICAST if link == LINK_MULTICAST else OPEN_UDP, preview.open_tail(info))


def udp_reply_port(header, body, offset=UDP_PORT_OFFSET):
    """Device port from the measured 52-byte OPEN reply body, with the SDK's outcomes."""
    size, family, status, returned = header
    if status != 1:
        if not body and size == 16 and status in preview.MEASURED_SDK_ERRORS:
            raise preview.PreviewRefused('Richiesta rifiutata dalla telecamera.', status, preview.MEASURED_SDK_ERRORS[status])
        raise preview.PreviewUncertain('Risposta della telecamera non riconosciuta.')
    if len(body) > UDP_REPLY_BODY:
        raise preview.PreviewRefused('Risposta UDP troppo lunga.', status, SDK_ERROR_BUFFER)
    if len(body) < UDP_REPLY_BODY:
        raise preview.PreviewRefused('Risposta UDP senza porta.', status, SDK_ERROR_RECV)
    port = struct.unpack_from('!H', body, offset)[0]
    if not port:
        raise preview.PreviewRefused('Porta UDP nulla.', status, SDK_ERROR_RECV)
    return port


def multicast_group(network):
    """Multicast group of the 492-byte network GET (offset 340, little endian)."""
    if len(network) != NETWORK_SIZE or struct.unpack_from('!I', network)[0] != NETWORK_SIZE:
        raise preview.PreviewUncertain('Configurazione di rete non riconosciuta.')
    group = ipaddress.IPv4Address(bytes(network[MULTICAST_OFFSET:MULTICAST_OFFSET + 4])[::-1])
    if int(group) == 0:
        raise preview.PreviewRefused('Indirizzo multicast non configurato.', 1, SDK_ERROR_MULTICAST_ADDRESS)
    if not group.is_multicast:
        raise preview.PreviewUncertain('Indirizzo multicast non valido.')
    return str(group)


def _read_reply(wire):
    try:
        header = struct.unpack('!4I', preview._read(wire, 16))
    except preview._Closed:
        raise preview.PreviewRefused('La telecamera ha chiuso la richiesta di anteprima.', None, preview.MEASURED_SDK_ERRORS['closed']) from None
    if not 16 <= header[0] <= 16 + 4096:
        raise preview.PreviewUncertain('Risposta di anteprima non riconosciuta.')
    try:
        body = preview._read(wire, header[0] - 16) if header[0] > 16 else b''
    except preview._Closed:
        raise preview.PreviewUncertain('Risposta troncata.') from None
    return header, body


def _udp_socket(bind_address, port=0):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((bind_address, port)); sock.settimeout(.5)
    return sock


class UdpRealPlay:
    """RealPlay_V40 with dwLinkMode 1 (UDP), 3 (RTP) or 2 (multicast), as measured.

    The control/stream TCP connection is opened like the TCP preview; datagrams are
    delivered verbatim to ``callback(handle, NET_DVR_STREAMDATA, data, user)``.
    ``_udp_factory(bind_address, port)`` and ``_join(sock, group)`` are test hooks; by
    default multicast joins the group on all interfaces (IP_ADD_MEMBERSHIP).
    """
    def __init__(self, device, info, link, *, callback=None, user=None, max_seconds=300, idle_seconds=10,
                 bind_address='0.0.0.0', _udp_factory=None, _join=None, _network=None):
        if link not in (LINK_UDP, LINK_RTP, LINK_MULTICAST):
            raise preview.PreviewNotSent('Trasporto non disponibile.')
        if callback is not None and not callable(callback):
            raise preview.PreviewNotSent('Funzione di ritorno non valida.')
        self.device = device; self.info = info; self.link = link; self.callback = callback; self.user = user
        self.max_seconds = preview._limit(max_seconds, 1, preview.MAX_PREVIEW_SECONDS, 'Durata di anteprima non valida.')
        self.idle_seconds = preview._limit(idle_seconds, 1, 120, 'Attesa massima di anteprima non valida.')
        self._stop = threading.Event(); self._deadline = time.monotonic() + self.max_seconds
        self.state = 'opening'; self.error = None; self.received = 0; self.datagrams = 0; self.heartbeats = 0
        self.device_port = None; self.group = None; self.local_port = None; self.udp = None
        factory = _udp_factory or _udp_socket
        packet = open_udp_packet(device, info, link)
        try:
            self._wire = native.Wire(device.host, self._deadline, self._stop, idle=self.idle_seconds)
        except native.NativeError:
            raise preview.PreviewNotSent('Collegamento di anteprima non disponibile.') from None
        try:
            try:
                self._wire.send(packet)
            except native.NativeError:
                raise preview.PreviewUncertain('Invio della richiesta di anteprima non confermato.') from None
            header, body = _read_reply(self._wire)
            if link == LINK_MULTICAST:
                port = udp_reply_port(header, body, MULTICAST_PORT_OFFSET)
                self.group = multicast_group(_network() if _network else self._read_network())
                self.udp = factory(bind_address, port); (_join or _join_group)(self.udp, self.group)
                self.device_port = None
            else:
                self.device_port = udp_reply_port(header, body)
                self.udp = factory(bind_address, 0)
                self.udp.sendto(PUNCH, (device.host, self.device_port))
            self.local_port = self.udp.getsockname()[1]
        except BaseException:
            self._wire.close()
            if self.udp is not None:
                self.udp.close()
            self.state = 'failed'; raise
        self.state = 'playing'; self._last = time.monotonic()
        self._threads = [threading.Thread(target=self._receive, daemon=True), threading.Thread(target=self._control, daemon=True)]
        for thread in self._threads:
            thread.start()

    def _read_network(self):
        packet = self.device.command(NETWORK_GET)
        try:
            words, body = preview._exchange(self.device, packet, 5, NETWORK_SIZE)
        except preview.PreviewError:
            raise preview.PreviewUncertain('Configurazione di rete non letta.') from None
        preview._reply_status(words, b'')
        return body

    def _receive(self):
        try:
            while not self._stop.is_set():
                if time.monotonic() >= self._deadline:
                    self.state = 'deadline'; break
                if time.monotonic() - self._last > self.idle_seconds and self.datagrams:
                    self.state = 'failed'; self.error = preview.PreviewStreamError('Flusso UDP interrotto.'); break
                try:
                    data, _ = self.udp.recvfrom(MAX_DATAGRAM)
                except socket.timeout:
                    continue
                except OSError:
                    break
                self._last = time.monotonic(); self.datagrams += 1; self.received += len(data)
                if self.callback:
                    self.callback(self, preview.NET_DVR_STREAMDATA, data, self.user)
        except Exception as error:
            self.state = 'failed'; self.error = error
        finally:
            self._stop.set()

    def _control(self):
        """TCP connection kept open; heartbeat 0x30006 every 5 s from the OPEN (measured)."""
        next_beat = time.monotonic() + preview.HEARTBEAT_SECONDS
        try:
            while not self._stop.wait(.2):
                if time.monotonic() >= next_beat:
                    self._wire.send(preview.heartbeat_packet(self.device)); self.heartbeats += 1
                    next_beat = time.monotonic() + preview.HEARTBEAT_SECONDS
        except native.NativeError:
            if not self._stop.is_set():
                self.state = 'failed'; self.error = preview.PreviewStreamError('Collegamento di controllo interrotto.')
            self._stop.set()

    def stop(self, timeout=5):
        """StopRealPlay: no packet, both sockets closed."""
        if self.state == 'playing':
            self.state = 'stopped'
        self._stop.set()
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout)
        self._wire.close(); self.udp.close()
        return self.state


def _join_group(sock, group):
    request = socket.inet_aton(group) + socket.inet_aton('0.0.0.0')
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, request)


def real_play_udp(device, channel, stream='main', *, link=LINK_UDP, passback_record=0, **options):
    info = preview.PreviewInfo(channel, stream, preview.LINK_TCP, passback_record)
    return UdpRealPlay(device, info, link, **options)


# --- RTP over RTSP (dwLinkMode 4) and RealPlaySpecial: control-plane texts only -----------

def rtsp_port_query(device):
    return device.command(RTSP_PORT_QUERY, RTSP_PORT_QUERY_TAIL)


def rtsp_port(header, body):
    """RTSP port from the 0x20c04 reply: body of 8..60 bytes, port BE16 at 4:6."""
    if header[2] != 1 or not 8 <= len(body) <= 60:
        raise preview.PreviewUncertain('Porta RTSP non ricevuta.')
    port = struct.unpack_from('!H', body, 4)[0]
    if not port:
        raise preview.PreviewUncertain('Porta RTSP nulla.')
    return port


def rtsp_url(host, port, channel=1, stream='main'):
    """URL the SDK built for dwLinkMode 4 (measured for channel 1, main stream only)."""
    if (channel, stream) != (1, 'main'):
        raise preview.PreviewNotSent('Solo il canale 1 principale e stato misurato.')
    return 'rtsp://%s:%d/mpeg4/ch01/main/av_stream' % (host, port)


def _text(lines):
    return ('\r\n'.join(lines) + '\r\n\r\n').encode('latin1')


def rtsp_describe(url, cseq, credentials=None):
    """DESCRIBE exactly as the SDK sent it; Basic credentials only on the retry after 401."""
    lines = ['DESCRIBE %s RTSP/1.0' % url, 'CSeq:%d' % cseq, 'Accept:application/sdp']
    if credentials is not None:
        user, password = credentials
        lines.append('Authorization:Basic ' + base64.b64encode(('%s:%s' % (user, password)).encode()).decode())
    return _text(lines + ['User-Agent:' + USER_AGENT])


def rtsp_setup(url, control, cseq, client_ports=(20000, 20001)):
    return _text(['SETUP %s/%s RTSP/1.0' % (url, control), 'CSeq:%d' % cseq, 'Authorization:Basic ',
                  'Transport:RTP/AVP/TCP;unicast;client_port=%d-%d;ssrc=0' % client_ports, 'User-Agent:' + USER_AGENT])


def rtsp_play(url, cseq, session):
    return _text(['PLAY %s RTSP/1.0' % url, 'CSeq:%d' % cseq, 'Authorization:Basic ', 'Session:' + session,
                  'Range:npt=0.000000-0.000000', 'User-Agent:' + USER_AGENT])


def rtsp_teardown(url, cseq, session):
    """TEARDOWN as sent: note the spaces after "CSeq:" and "User-Agent:" (measured)."""
    return _text(['TEARDOWN %s RTSP/1.0' % url, 'CSeq: %d' % cseq, 'Authorization:Basic ', 'Session:' + session,
                  'User-Agent: ' + USER_AGENT])


def rtsp_data_greeting(session):
    """First bytes the SDK wrote on the RTP data connection: the session number, BE32."""
    return struct.pack('!I', int(session.split(';', 1)[0]))


def rtsp_session_plan(url, session, control='trackID=1', client_ports=(20000, 20001)):
    """The request sequence of a measured SDK RTSP session (DESCRIBE..TEARDOWN). The
    RTP data plane was never delivered by the SDK on the bench, so no transport is run."""
    return [rtsp_describe(url, 0), rtsp_setup(url, control, 1, client_ports), rtsp_play(url, 2, session), rtsp_teardown(url, 3, session)]


def real_play_rtsp(*_, **__):
    raise preview.PreviewNotSent('RTP su RTSP: piano dati non misurato, usare il percorso RTSP/MediaMTX.')


def real_play_http(*_, **__):
    raise preview.PreviewError('RTP su HTTP rifiutato localmente dall SDK (errore 17).')


# --- handle-level calls --------------------------------------------------------------------

class HandleError(preview.PreviewError):
    def __init__(self, message, sdk_error):
        super().__init__(message); self.sdk_error = sdk_error


def _handle(handle):
    if not isinstance(handle, (preview.RealPlay, UdpRealPlay)):
        raise HandleError('Handle di anteprima non valido.', SDK_ERROR_ORDER)
    return handle


def real_play_pause(handle):
    """RealPlayPause: display-only in the SDK; the data callback keeps receiving (measured)."""
    _handle(handle).display_paused = True
    return True


def real_play_restart(handle, play_window=None):
    _handle(handle).display_paused = False
    return True


def get_npq_stat(handle):
    """Measured on TCP handles: FALSE with error 0, nothing sent (no NPQ link here)."""
    _handle(handle)
    return False


def set_npq_notify_param(handle, param=None):
    _handle(handle)
    return False


def set_real_play_secret_key(handle, key_type, key):
    """Without a play window the SDK returned -1 with error 12; there is no window here."""
    _handle(handle)
    raise HandleError('Nessuna finestra di riproduzione: chiave non applicabile.', SDK_ERROR_ORDER)


def set_standard_data_callback(handle, callback, user=None):
    """Measured on TCP/UDP handles: FALSE with error 12."""
    _handle(handle)
    raise HandleError('Flusso standard non disponibile su questo handle.', SDK_ERROR_ORDER)


class PreviewResponseCallbacks:
    """SetPreviewResponseCallBack: the SDK returned TRUE for any argument and sent nothing."""
    def __init__(self):
        self.callback = None

    def set(self, *args):
        self.callback = args or None
        return True


def preview_request(device, value, request):
    """NET_DVR_PreviewRequest(lUserID, value, request, five output buffers): the 0x30000
    packet as the SDK serialized it on the bench (camera_native_devfam layouts, compared by
    tools/devfam_functions_sdk_capture.py; the 4-byte client tick is written natively).
    What flows on the connection after the ACK was not measured: the packet is only built,
    nothing is sent here. Inputs outside the measured form are refused (NotMeasured)."""
    from localcamhub_app.cameras.hikvision import camera_native_devfam as devfam
    return devfam.request(device, 'NET_DVR_PreviewRequest', {'value': value}, request)


def send_preview_request(device, value, request, *, _allow_control=False):
    """NET_DVR_PreviewRequest sent once (camera_native_devfam.passive_request): on the bench
    the SDK returned TRUE on the empty ACK and reset the connection at once; no media
    follows on it. Returns {'accepted': True, 'token': <client tick the SDK writes at
    offset 148 of its first output buffer>}."""
    from localcamhub_app.cameras.hikvision import camera_native_devfam as devfam
    return devfam.passive_request(device, 'NET_DVR_PreviewRequest', {'value': value}, request, _allow_control=_allow_control)


# --- one-shot device calls -----------------------------------------------------------------

def _one_shot_status(words, body):
    size, family, status, returned = words
    if status == 1 and not body:
        return True
    if status == 1:
        raise preview.PreviewRefused('Risposta con dati non accettata.', status, SDK_ERROR_BUFFER)
    if not body and status in ONE_SHOT_ERRORS:
        raise preview.PreviewRefused('Richiesta rifiutata dalla telecamera.', status, ONE_SHOT_ERRORS[status])
    raise preview.PreviewUncertain('Risposta non riconosciuta.')


def value_tail(value):
    if type(value) is not int:
        raise preview.PreviewNotSent('Valore non valido.')
    return struct.pack('!I', value & 0xffffffff)


def _device_call(device, command, value, timeout_seconds, _allow_control):
    if _allow_control is not True:
        raise preview.PreviewBlocked('Comando di uscita locale bloccato senza _allow_control=True.')
    packet = device.command(command, value_tail(value))
    words, body = preview._exchange(device, packet, timeout_seconds, 64)
    return _one_shot_status(words, body)


def preview_local(device, value, *, timeout_seconds=5, _allow_control=False):
    """NET_DVR_Preview: 0x30300 + BE32 value (device local output; semantics not documented)."""
    return _device_call(device, PREVIEW_COMMAND, value, timeout_seconds, _allow_control)


def preview_one(device, value, *, timeout_seconds=5, _allow_control=False):
    """NET_DVR_PreviewOne: 0x3030d + BE32 value."""
    return _device_call(device, PREVIEW_ONE_COMMAND, value, timeout_seconds, _allow_control)


def close_preview(device, value, *, timeout_seconds=5, _allow_control=False):
    """NET_DVR_ClosePreview: 0x111424 + BE32 value."""
    return _device_call(device, CLOSE_PREVIEW_COMMAND, value, timeout_seconds, _allow_control)


def spring_jpeg_tail(channel, pic_size=0xFF, pic_quality=0):
    if type(channel) is not int or not 0 <= channel <= 0xFFFFFFFF:
        raise preview.PreviewNotSent('Canale non valido.')
    if type(pic_size) is not int or not 0 <= pic_size <= 0xFFFF or type(pic_quality) is not int or not 0 <= pic_quality <= 0xFFFF:
        raise preview.PreviewNotSent('Parametri JPEG non validi.')
    return struct.pack('!IBBBBHH', channel, 0x00, 0x14, 0x01, 0x00, pic_size, pic_quality) + bytes(12)


def spring_jpeg_picture(device, channel, pic_size=0xFF, pic_quality=0, *, timeout_seconds=8):
    """NET_DVR_SpringJPEGPicture: the measured outcomes only. An empty ACK gives b'' (the
    SDK returned TRUE with 0 bytes); a reply body fails with 43 (no picture form found)."""
    packet = device.command(SPRING_JPEG_COMMAND, spring_jpeg_tail(channel, pic_size, pic_quality))
    words, body = preview._exchange(device, packet, timeout_seconds, preview.MAX_JPEG_BYTES)
    _one_shot_status(words, body)
    return b''


# --- handle-level calls on native handles (no play window) ---------------------------------
# Measured on the bench (tools/rest_functions_sdk_capture.py section 'handle_calls',
# test_rest_functions_sdk_fixtures.json, 2026-11-27) on TCP and UDP preview handles and a
# playback handle opened without a play window (the only mode the native side has) and on
# an unknown handle; none of these calls sends anything to the device. Values are
# (SDK return value, SDK error); a NULL structure pointer gives (0, 17) for the NPQ calls.
HANDLE_CALLS = {
    'NET_DVR_SetRealPlaySecretKey': {'preview': (-1, 12), 'playback': (-1, 12), None: (-1, 12)},
    'NET_DVR_SetPlayBackSecretKey': {'preview': (-1, 12), 'playback': (0, 0), None: (-1, 12)},
    'NET_DVR_PlaybackGetNPQStat': {'preview': (0, 12), 'playback': (0, 0), None: (0, 12)},
    'NET_DVR_PlaybackSetNPQNotifyParam': {'preview': (0, 12), 'playback': (0, 17), None: (0, 12)},
    'NET_DVR_SetStandardDataCallBack': {'preview': (0, 12), 'playback': (0, 12), None: (0, 12)},
    'NET_DVR_SetStandardDataCallBackEx': {'preview': (0, 12), 'playback': (0, 12), None: (0, 12)},
    'NET_DVR_SetTransparentDataCallBack': {'preview': (1, 0), 'playback': (0, 12), None: (0, 12)},
}
NPQ_CALLS = frozenset({'NET_DVR_PlaybackGetNPQStat', 'NET_DVR_PlaybackSetNPQNotifyParam'})
HANDLE_KINDS = ('preview', 'playback', None)


def handle_call(name, handle_kind, *, null_structure=False):
    """(return value, SDK error) the SDK gave for ``name`` on a handle of this kind:
    'preview' (native TCP or UDP preview), 'playback' (native playback) or None (no such
    handle). Secret keys: the same answer for every key type 0..3, key length and NULL key
    tried (no stream decryption exists natively). NPQ: no structure is ever written."""
    table = HANDLE_CALLS.get(name)
    if table is None or handle_kind not in HANDLE_KINDS:
        raise HandleError('Chiamata o tipo di handle non misurati.', SDK_ERROR_PARAMETER)
    if null_structure and name in NPQ_CALLS:
        return (0, SDK_ERROR_PARAMETER)
    return table[handle_kind]


def set_transparent_data_callback(handle, callback, user=None):
    """NET_DVR_SetTransparentDataCallBack on a native preview handle: on the bench the SDK
    returned TRUE on TCP and UDP preview handles and then called ``callback(handle, 2,
    buffer, length, user)`` with every received byte, the IMKH header included, as data
    type 2 (NET_DVR_STREAMDATA), from the moment it was set; FALSE with error 12 on playback
    and unknown handles. Here the same delivery goes through the handle's data callback.
    Returns (return value, SDK error)."""
    if callback is not None and not callable(callback):
        raise HandleError('Funzione di ritorno non valida.', SDK_ERROR_PARAMETER)
    if isinstance(handle, preview.RealPlay):
        handle.set_data_callback(callback, user)
        return (1, 0)
    if isinstance(handle, UdpRealPlay):
        handle.callback, handle.user = callback, user
        return (1, 0)
    return HANDLE_CALLS['NET_DVR_SetTransparentDataCallBack'][None]


# -- NET_DVR_GetLinkAddr ------------------------------------------------------------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section 'link_addr',
# test_rest_functions_sdk_fixtures.json; fake device on 127.0.0.2, SDK on 127.0.0.1):
# GetLinkAddr(handle, kind, output) with kind 1 on a preview handle or kind 2 on a playback
# handle writes the LOCAL IPv4 address of that link as text plus one NUL at the start of
# the output (the rest untouched) and returns TRUE; the other kind on the handle, an unknown
# or stopped handle -> 12; kinds 0 and 4 or a NULL output -> 17. Kind 3 corrupted the SDK
# heap on the bench (not reproduced). Natively the link is the transport's own socket.
LINK_KIND_PREVIEW, LINK_KIND_PLAYBACK = 1, 2


def link_address(connection, kind, expected_kind):
    """What GetLinkAddr writes for ``connection`` (a socket or an object with ``.sock``)
    opened as a link of ``expected_kind`` (1 preview, 2 playback)."""
    if kind not in (LINK_KIND_PREVIEW, LINK_KIND_PLAYBACK) or expected_kind not in (LINK_KIND_PREVIEW, LINK_KIND_PLAYBACK):
        raise HandleError('Tipo di collegamento non valido (errore SDK 17).', SDK_ERROR_PARAMETER)
    sock = connection if isinstance(connection, socket.socket) else getattr(connection, 'sock', None)
    if kind != expected_kind or not isinstance(sock, socket.socket) or sock.fileno() < 0:
        raise HandleError('Collegamento non aperto (errore SDK 12).', SDK_ERROR_ORDER)
    try:
        address = sock.getsockname()[0]
    except OSError:
        raise HandleError('Collegamento non aperto (errore SDK 12).', SDK_ERROR_ORDER) from None
    if sock.family != socket.AF_INET:
        raise HandleError('Solo IPv4 misurato.', None)
    return address.encode('ascii') + b'\0'


# -- NET_DVR_SetESCallBack delivery on a RealPlaySpecial handle ---------------------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section 'es_callback',
# test_rest_functions_sdk_fixtures.json; RTSP fake under tools/loopback_netguard.py, no
# camera): RealPlaySpecial runs DESCRIBE / SETUP (interleaved=0-1) / PLAY; the SDP carries
# a=Media_header:MEDIAINFO=<40-byte IMKH>; the data is $-interleaved RTP on the control
# connection, ONE complete MPEG-PS pack per RTP packet (a pack split over several RTP
# packets delivered nothing). SetESCallBack(handle, cb, user) then calls
# cb(handle, type, buffer, size, user) with these rules, reproduced byte for byte:
# * on registration: type 0 with the 40-byte IMKH header;
# * packs received BEFORE registration are dropped (not buffered);
# * pack i is delivered when pack i+1 arrives; the last pack is never delivered (not by a
#   wait of 3 s, TEARDOWN or stop);
# * a video pack (PES 0xE0 only) gives ONE callback whose data is, for every start-code
#   unit u of the pack (pack header, system header, PSM, each PES, in order), the
#   concatenation of the payloads of the PES at or after u: one PES alone comes twice,
#   with a PSM before it three times, k PES give all + all + parts[1:] + ... + parts[k-1:];
#   its type comes from the first slice (NAL 1 or 5, after SEI/SPS/PPS/AUD) of the
#   concatenated payload: slice_type 0/5 -> 3, 2/7 -> 1, any other value -> 2; no slice
#   -> 2 (NAL types 0..31 alone measured);
# * an audio pack (one PES 0xC0) gives two callbacks of type 0x0A with the payload once;
#   when that PES has no PTS the SDK skipped its first ES_AUDIO_SKIP_NO_PTS (252) bytes,
#   and delivered nothing at all for a payload of 252 bytes or less.
# Everything outside those shapes (other stream ids, PES header forms, PSM / system header
# contents, mixed or multi-PES audio packs, 3-byte start codes, emulation prevention in
# the slice header, other IMKH formats) was not measured and is refused (EsShapeError).
ES_HEADER, ES_FRAME_I, ES_FRAME_B, ES_FRAME_P, ES_AUDIO = 0, 1, 2, 3, 0x0A
ES_MEDIA_HEADER_SIZE = 40
ES_VIDEO_ID, ES_AUDIO_ID = 0xE0, 0xC0
ES_AUDIO_SKIP_NO_PTS = 252
ES_SYSTEM_HEADER = bytes.fromhex('000001bb000c80000104e1ffe0e080c0c008')
ES_STREAM_MAP = bytes.fromhex('000001bc0012e0ff000000081be0000090c0000000000000')
_ES_START = b'\0\0\0\1'


class EsShapeError(preview.PreviewError):
    """A stream shape whose ES delivery was not measured: nothing is delivered for it."""


def es_media_header(header):
    """The IMKH header of the SDP Media_header (40 bytes): system format 2 (MPEG-PS) and
    video format 1 (H.264) are the only ones measured."""
    header = bytes(header)
    if len(header) != ES_MEDIA_HEADER_SIZE or header[:4] != b'IMKH' or header[8:10] != b'\2\0' or header[10:12] != b'\1\0':
        raise EsShapeError('Intestazione IMKH non misurata.')
    return header


def _ue(data, bit):
    zeros = 0
    while True:
        if bit >= len(data) * 8:
            raise EsShapeError('Intestazione di slice troncata.')
        if (data[bit >> 3] >> (7 - (bit & 7))) & 1:
            break
        zeros += 1; bit += 1
        if zeros > 31:
            raise EsShapeError('Intestazione di slice non valida.')
    bit += 1; value = 0
    for _ in range(zeros):
        if bit >= len(data) * 8:
            raise EsShapeError('Intestazione di slice troncata.')
        value = (value << 1) | ((data[bit >> 3] >> (7 - (bit & 7))) & 1); bit += 1
    return (1 << zeros) - 1 + value, bit


def es_frame_type(es):
    """Type the SDK gave a video frame (H.264 Annex B with 4-byte start codes)."""
    es = bytes(es)
    if not es.startswith(_ES_START):
        raise EsShapeError('Il frame non inizia con 00 00 00 01.')
    nals = es.split(_ES_START)[1:]
    if any(b'\0\0\1' in nal for nal in nals):
        raise EsShapeError('Codice di inizio a 3 byte non misurato.')
    for nal in nals:
        if not nal:
            raise EsShapeError('Unita NAL vuota.')
        kind = nal[0] & 0x1F
        if kind in (1, 5):
            header = nal[1:12]
            if b'\0\0' in header:
                raise EsShapeError('Prevenzione di emulazione nella slice non misurata.')
            _first_mb, bit = _ue(header, 0)
            slice_type, _ = _ue(header, bit)
            return ES_FRAME_P if slice_type in (0, 5) else ES_FRAME_I if slice_type in (2, 7) else ES_FRAME_B
        if kind not in (6, 7, 8, 9) and len(nals) > 1:
            raise EsShapeError('Unita NAL %d prima della slice non misurata.' % kind)
    return ES_FRAME_B


def _es_pts(field):
    if field[0] & 0xF1 != 0x21 or not field[2] & field[4] & 1:
        raise EsShapeError('PTS non misurato.')
    return ((field[0] >> 1) & 7) << 30 | field[1] << 22 | (field[2] >> 1) << 15 | field[3] << 7 | field[4] >> 1


def es_pack_units(pack):
    """The start-code units of one MPEG-PS pack, in order, as (kind, data, PTS):
    ('pack', b'', None), ('header', unit bytes, None) for a system header or PSM,
    (stream id, payload, PTS or None) for a PES."""
    pack = bytes(pack)
    if len(pack) < 14 or pack[:4] != b'\0\0\1\xba' or pack[4] & 0xC4 != 0x44:
        raise EsShapeError('Pacchetto PS non misurato.')
    stuffing = pack[13] & 7
    pos = 14 + stuffing
    if len(pack) < pos or pack[14:pos] != b'\xff' * stuffing:
        raise EsShapeError('Riempimento del pacchetto non misurato.')
    units = [('pack', b'', None)]
    while pos < len(pack):
        if len(pack) < pos + 6 or pack[pos:pos + 3] != b'\0\0\1':
            raise EsShapeError('Unita PS troncata.')
        code = pack[pos + 3]
        end = pos + 6 + struct.unpack_from('!H', pack, pos + 4)[0]
        if end > len(pack):
            raise EsShapeError('Unita PS oltre la fine del pacchetto.')
        unit = pack[pos:end]
        if code in (0xBB, 0xBC):
            if unit not in (ES_SYSTEM_HEADER, ES_STREAM_MAP):
                raise EsShapeError('Intestazione di sistema o mappa non misurata.')
            units.append(('header', unit, None))
        elif code in (ES_VIDEO_ID, ES_AUDIO_ID):
            if len(unit) < 9 or unit[6] != 0x80 or (unit[7], unit[8]) not in ((0x00, 0), (0x80, 5)):
                raise EsShapeError('Intestazione PES non misurata.')
            payload = unit[9 + unit[8]:]
            if not payload:
                raise EsShapeError('PES vuoto.')
            units.append((code, payload, _es_pts(unit[9:14]) if unit[7] == 0x80 else None))
        else:
            raise EsShapeError('Flusso 0x%02X non misurato.' % code)
        pos = end
    return units


def es_pack_deliveries(pack):
    """[(type, data), ...] the SDK delivers for one complete pack (when the next arrives)."""
    units = es_pack_units(pack)
    ids = [kind for kind, _, _ in units if kind in (ES_VIDEO_ID, ES_AUDIO_ID)]
    if ids and all(kind == ES_VIDEO_ID for kind in ids):
        payloads = [(index, data) for index, (kind, data, _) in enumerate(units) if kind == ES_VIDEO_ID]
        delivered = b''.join(b''.join(data for at, data in payloads if at >= index) for index in range(len(units)))
        return [(es_frame_type(b''.join(data for _, data in payloads)), delivered)]
    if ids == [ES_AUDIO_ID]:
        payload, has_pts = next((data, pts) for kind, data, pts in units if kind == ES_AUDIO_ID)
        if has_pts is None:
            payload = payload[ES_AUDIO_SKIP_NO_PTS:]
        return [(ES_AUDIO, payload), (ES_AUDIO, payload)] if payload else []
    raise EsShapeError('Combinazione di flussi nel pacchetto non misurata.')


class EsDelivery:
    """SetESCallBack on a RealPlaySpecial session: feed each RTP payload (one PS pack) in
    arrival order; ``register`` and ``feed`` return the callbacks the SDK made at that
    moment, as (type, data). After an EsShapeError the session delivers nothing more."""

    def __init__(self, media_header):
        self.header = es_media_header(media_header)
        self.registered = False
        self.pending = None
        self.broken = False

    def register(self):
        self.registered = True
        return [(ES_HEADER, self.header)]

    def feed(self, pack):
        if self.broken:
            raise EsShapeError('Consegna ES interrotta da una forma non misurata.')
        try:
            current = es_pack_deliveries(pack)
        except EsShapeError:
            self.broken = True
            raise
        if not self.registered:
            return []
        out, self.pending = self.pending or [], current
        return out


# -- RealPlaySpecial data callback: the SDK's own MPEG-PS re-multiplexing ----------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section 'ps_mux',
# test_rest_functions_sdk_fixtures.json; RTSP fake under tools/loopback_netguard.py, no
# camera). The data callback of RealPlaySpecial receives, from the first pack that
# carries a program stream map (PSM) before its PES (earlier packs are dropped):
# * type 1: the IMKH of the SDP rewritten: version 03 01, video format 00 01, the rest
#   (bytes 6..9 and 12..39) copied;
# * type 2 blocks, one unit late (a unit is delivered when the next one starts; the last
#   is held). A video unit is every PES with the same PTS (or none) as its first; an audio
#   unit likewise. A video unit gives: a pack header (SCR = PTS, mux rate 0, 6 stuffing
#   bytes ff ff + a BE32 counter), followed in the same block by the SDK's own PSM for an
#   I frame; then one PES per NAL unit (4-byte start code kept), cut in pieces of exactly
#   5120 bytes when longer; an audio unit gives one PES 0xC0 and no pack header.
# * PES header: flags 0x8c (0x84 for a B frame; alignment bit clear on a continuation
#   piece), PTS only on the first PES of the unit, then stuffing: at least 2 bytes, up to
#   a total PES size multiple of 4: ff ... and a last byte f8 | 4 if more PES of the unit
#   follow | piece bits (00 whole NAL, 01 first, 11 middle, 10 last piece).
# * PTS and SCR are the input PTS truncated to milliseconds (floor(pts / 90) * 90).
# * counter: the number of video units since the start for an I or P frame, 0 for a B
#   frame (frame type from the first slice: slice_type 2/7 I, 0/5 P, 1/6 B).
# * PSM: fixed layout with three variable parts: the HK descriptor time (local wall clock
#   in whole seconds at the first I frame, plus the PTS distance from it in ms), the
#   picture size of the SPS of that frame (16 x macroblocks, 0 x 0 without an SPS) and
#   the audio channels / sample rate / bit rate of the IMKH ((value << 2) | 3, 24 bits).
# Other shapes (slice types 3/4/8/9 or above 9, frames without a slice, a PSM after a PES,
# audio without a first PTS, other SPS forms, sizes over PS_MUX_MAX_PACK) were not
# measured: PsMuxShapeError.
PS_MUX_HEADER, PS_MUX_DATA = 1, 2
PS_MUX_PIECE = 5120
PS_MUX_MAX_PACK = 18100  # 18000-byte NAL packs measured; a 20000-byte one stopped the SDK delivery
_PS_MUX_MAP_HEAD = bytes.fromhex('000001bc005ae0ff0024400e484b0000')
_PS_MUX_MAP_MIDDLE = bytes.fromhex('ffffff4112') + bytes(18) + bytes.fromhex('002c1be00010420e0000a021')
_PS_MUX_MAP_VIDEO_TAIL = bytes.fromhex('021c3f001c2190c0000c430a0000')
_PS_MUX_MAP_TAIL = bytes.fromhex('ffbdbd0000bfbf000000000000')


class PsMuxShapeError(EsShapeError):
    """A stream shape whose re-multiplexing by the SDK was not measured."""


def ps_mux_media_header(header):
    """Type 1 of the data callback: the SDP IMKH as the SDK rewrote it."""
    header = es_media_header(header)
    return b'IMKH\x03\x01' + header[6:10] + b'\x00\x01' + header[12:]


def _ps_mux_ms(pts):
    return pts // 90


def _ps_mux_pts(value, prefix=0x21):
    return bytes([prefix | (((value >> 30) & 7) << 1), (value >> 22) & 0xFF, (((value >> 15) & 0x7F) << 1) | 1,
                  (value >> 7) & 0xFF, ((value & 0x7F) << 1) | 1])


def ps_mux_pack_header(pts_ms, counter):
    base = pts_ms * 90
    scr = bytes([0x44 | (((base >> 30) & 7) << 3) | ((base >> 28) & 3), (base >> 20) & 0xFF,
                 (((base >> 15) & 0x1F) << 3) | 4 | ((base >> 13) & 3), (base >> 5) & 0xFF, ((base & 0x1F) << 3) | 4, 0x01])
    return b'\0\0\1\xba' + scr + b'\x00\x00\x03\xfe\xff\xff' + struct.pack('!I', counter & 0xFFFFFFFF)


def _sps_size(nal):
    """(width, height) of an H.264 SPS NAL (header byte included): 16 x macroblocks."""
    data = bytearray(); zeros = 0
    for byte in nal[1:]:
        if zeros >= 2 and byte == 3:
            zeros = 0; continue
        data.append(byte); zeros = zeros + 1 if byte == 0 else 0
    data = bytes(data)
    profile = data[0]; bit = 24
    _, bit = _ue(data, bit)  # seq_parameter_set_id
    if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
        chroma, bit = _ue(data, bit)
        if chroma == 3:
            bit += 1
        _, bit = _ue(data, bit); _, bit = _ue(data, bit)
        bit += 1  # qpprime_y_zero_transform_bypass_flag
        if (data[bit >> 3] >> (7 - (bit & 7))) & 1:
            raise PsMuxShapeError('SPS con matrici di quantizzazione non misurata.')
        bit += 1
    elif profile not in (66, 77, 88):
        raise PsMuxShapeError('Profilo SPS non misurato.')
    _, bit = _ue(data, bit)  # log2_max_frame_num_minus4
    poc_type, bit = _ue(data, bit)
    if poc_type == 0:
        _, bit = _ue(data, bit)
    elif poc_type != 2:
        raise PsMuxShapeError('SPS con pic_order_cnt_type 1 non misurata.')
    _, bit = _ue(data, bit)  # max_num_ref_frames
    bit += 1  # gaps_in_frame_num_value_allowed_flag
    width, bit = _ue(data, bit)
    height, bit = _ue(data, bit)
    if not (data[bit >> 3] >> (7 - (bit & 7))) & 1:
        raise PsMuxShapeError('SPS interlacciata non misurata.')
    return (width + 1) * 16, (height + 1) * 16


def ps_mux_time(seconds, offset_ms):
    """The 7 time bytes of the HK descriptor: local time ``seconds`` (a time.struct_time
    or epoch seconds) plus ``offset_ms``."""
    whole = (seconds if isinstance(seconds, (int, float)) else time.mktime(seconds)) + offset_ms // 1000
    moment = time.localtime(int(whole)); ms = offset_ms % 1000
    if not 2000 <= moment.tm_year < 2032:
        raise PsMuxShapeError('Anno fuori dal campo misurato.')
    bits = '000' + format(moment.tm_year - 2000, '05b') + format(moment.tm_mon, '04b') + format(moment.tm_mday, '05b')
    bits += format(moment.tm_hour, '05b') + format(moment.tm_min, '06b') + format(moment.tm_sec, '06b') + '1' + format(ms, '010b')
    bits = bits.ljust(56, '0')
    return int(bits, 2).to_bytes(7, 'big')


def ps_mux_map(header, size, time_bytes):
    """The SDK's PSM for an I frame. ``header`` is the SDP IMKH."""
    channels = header[14]
    rate, bitrate = struct.unpack_from('<II', header, 16)
    if channels > 2 or rate >= 1 << 22 or bitrate >= 1 << 22:
        raise PsMuxShapeError('Parametri audio dell IMKH non misurati.')
    audio = bytes([0xFE if channels == 1 else 0xFF]) + ((rate << 2) | 3).to_bytes(3, 'big') + ((bitrate << 2) | 3).to_bytes(3, 'big')
    return (_PS_MUX_MAP_HEAD + time_bytes + _PS_MUX_MAP_MIDDLE + struct.pack('!HH', *size) + _PS_MUX_MAP_VIDEO_TAIL
            + audio + _PS_MUX_MAP_TAIL)


def _ps_mux_pes(stream_id, payload, flags, pts_ms, more, piece):
    stuffing = 2
    while (9 + (5 if pts_ms is not None else 0) + stuffing + len(payload)) % 4:
        stuffing += 1
    header = bytes([flags, 0x80 if pts_ms is not None else 0x00, stuffing + (5 if pts_ms is not None else 0)])
    header += (_ps_mux_pts(pts_ms * 90) if pts_ms is not None else b'') + b'\xff' * (stuffing - 1) + bytes([0xF8 | (4 if more else 0) | piece])
    return b'\0\0\1' + bytes([stream_id]) + struct.pack('!H', len(header) + len(payload)) + header + payload


def _ps_mux_pieces(stream_id, nals, flags, pts_ms):
    """PES blocks of one unit: one per NAL (or payload), cut at PS_MUX_PIECE bytes."""
    out = []; first = True
    for index, nal in enumerate(nals):
        last_nal = index == len(nals) - 1
        head = 9 + (5 if first and pts_ms is not None else 0) + 2
        if head + len(nal) <= PS_MUX_PIECE:
            out.append(_ps_mux_pes(stream_id, nal, flags, pts_ms if first else None, not last_nal, 0)); first = False
            continue
        pos = 0; kind = 1
        while pos < len(nal):
            head = 9 + (5 if first and pts_ms is not None else 0) + 2
            take = PS_MUX_PIECE - head
            if len(nal) - pos <= take:
                kind = 2
            chunk = nal[pos:pos + take]; pos += len(chunk)
            more = kind != 2 or not last_nal
            out.append(_ps_mux_pes(stream_id, chunk, flags if kind == 1 else flags & ~0x04, pts_ms if first else None, more, kind))
            first = False; kind = 3
    return out


class PsMux:
    """The data callback of RealPlaySpecial: feed the PS packs in arrival order; ``feed``
    returns the (type, data) callbacks the SDK made at that moment. ``clock`` gives the
    local wall-clock seconds used for the PSM time (time.time by default)."""

    def __init__(self, media_header, clock=time.time):
        self.media_header = es_media_header(media_header); self.clock = clock
        self.started = False; self.unit = None; self.units = 0; self.first_i = None; self.broken = False

    def _video_type(self, es):
        if not es.startswith(_ES_START):
            raise PsMuxShapeError('Il frame non inizia con 00 00 00 01.')
        nals = es.split(_ES_START)[1:]
        if any(not nal or b'\0\0\1' in nal for nal in nals):
            raise PsMuxShapeError('NAL vuota o codice di inizio a 3 byte.')
        for nal in nals:
            if nal[0] & 0x1F in (1, 5):
                header = nal[1:12]
                if b'\0\0' in header:
                    raise PsMuxShapeError('Prevenzione di emulazione nella slice non misurata.')
                _, bit = _ue(header, 0); slice_type, _ = _ue(header, bit)
                kind = {2: 'I', 7: 'I', 0: 'P', 5: 'P', 1: 'B', 6: 'B'}.get(slice_type)
                if kind is None:
                    raise PsMuxShapeError('Tipo di slice %d non misurato.' % slice_type)
                return kind, nals
            if nal[0] & 0x1F not in (6, 7, 8, 9):
                raise PsMuxShapeError('Unita NAL non misurata prima della slice.')
        raise PsMuxShapeError('Frame senza slice non misurato.')

    def _emit(self, unit):
        kind, pts, payload = unit
        if kind == ES_AUDIO_ID:
            return [(PS_MUX_DATA, block) for block in _ps_mux_pieces(ES_AUDIO_ID, [payload], 0x8C, _ps_mux_ms(pts))]
        frame_type, nals = self._video_type(payload)
        self.units += 1
        ms = _ps_mux_ms(pts)
        head = ps_mux_pack_header(ms, 0 if frame_type == 'B' else self.units)
        if frame_type == 'I':
            if self.first_i is None:
                self.first_i = (int(self.clock()), ms)
            sps = [nal for nal in nals if nal[0] & 0x1F == 7]
            size = _sps_size(sps[0]) if sps else (0, 0)
            head += ps_mux_map(self.media_header, size, ps_mux_time(self.first_i[0], ms - self.first_i[1]))
        flags = 0x84 if frame_type == 'B' else 0x8C
        return [(PS_MUX_DATA, head)] + [(PS_MUX_DATA, block) for block in _ps_mux_pieces(ES_VIDEO_ID, [_ES_START + nal for nal in nals], flags, ms)]

    def feed(self, pack):
        if self.broken:
            raise PsMuxShapeError('Rimultiplexaggio interrotto da una forma non misurata.')
        try:
            return self._feed(pack)
        except EsShapeError:
            self.broken = True
            raise

    def _feed(self, pack):
        if len(pack) > PS_MUX_MAX_PACK:
            raise PsMuxShapeError('Pacchetto oltre la dimensione misurata.')
        units = es_pack_units(pack)
        out = []
        if not self.started:
            maps = [index for index, (kind, data, _) in enumerate(units) if kind == 'header' and data == ES_STREAM_MAP]
            if not maps:
                return []
            if any(kind in (ES_VIDEO_ID, ES_AUDIO_ID) for kind, _, _ in units[:maps[0]]):
                raise PsMuxShapeError('Mappa dopo un PES non misurata.')
            self.started = True; out.append((PS_MUX_HEADER, ps_mux_media_header(self.media_header)))
        for kind, data, pts in units:
            if kind not in (ES_VIDEO_ID, ES_AUDIO_ID):
                continue
            if self.unit is not None and self.unit[0] == kind and (pts is None or pts == self.unit[1]):
                self.unit = (kind, self.unit[1], self.unit[2] + data); continue
            if pts is None:
                raise PsMuxShapeError('PES senza PTS che non continua un unita.')
            if self.unit is not None:
                out += self._emit(self.unit)
            self.unit = (kind, pts, data)
        return out

# -- NET_DVR_RealPlaySpecial: native RTSP session (interleaved TCP) ----------------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section 'rtsp_special',
# test_rest_functions_sdk_fixtures.json; RTSP fake under tools/loopback_netguard.py, no
# camera), link modes 0 and 4 identical:
# * the 0x20c04 query goes to the device first; its reply (port, a closed connection) is
#   ignored: the RTSP connection goes to the host and port of sURL (554 when absent);
# * DESCRIBE sURL without Authorization; on any other status than 200 it is sent again
#   with credentials of the login: Digest when the 401 carries a Digest challenge
#   (username, realm, nonce, uri = sURL, response = MD5(HA1:nonce:MD5(method:sURL)); qop,
#   opaque, algorithm=MD5 ignored), Basic otherwise; a second failure ends RealPlaySpecial
#   with that status as SDK error (401 and 404 measured); no server -> 7;
# * one SETUP per m= line, to sURL + '/' + its a=control taken verbatim (even an absolute
#   URL or after a trailing slash), Transport interleaved 0-1, 2-3, ..., ssrc=0, the
#   Session of the first reply repeated from the second SETUP on; Content-Base ignored;
# * PLAY with Range:npt=0.000000-0.000000, then HEARTBEAT every 5 s, TEARDOWN at stop;
#   requests after the DESCRIBE carry "Authorization:Basic " (empty) without credentials;
# * CSeq counts from 0 over every request; the texts are rebuilt byte for byte below;
# * SETUP answered with 454 -> SDK error 427, PLAY with 454 -> 436, no TEARDOWN then;
# * the data callback given to RealPlaySpecial receives the SDK's own re-multiplexed
#   MPEG-PS from the first pack carrying a PSM: reproduced by PsMux (see there);
# * the interleaved channel 0 RTP payloads feed EsDelivery (SetESCallBack).
SPECIAL_HEARTBEAT_SECONDS = 5.0
SPECIAL_DEFAULT_PORT = 554
SPECIAL_LINK_MODES = (0, 4)
SPECIAL_ERROR_CONNECT = 7
SPECIAL_MEASURED_FAILURES = (401, 404)
SPECIAL_ERROR_SETUP, SPECIAL_ERROR_PLAY = 427, 436  # measured with a 454 reply
SPECIAL_RANGE = 'Range:npt=0.000000-0.000000'
_SPECIAL_MAX_REPLY = 65536


class SpecialError(preview.PreviewError):
    def __init__(self, message, sdk_error=None):
        super().__init__(message); self.sdk_error = sdk_error


def special_target(url):
    """(host, port) RealPlaySpecial connects to for ``url`` (rtsp://[user:pass@]host[:port]/...)."""
    if not isinstance(url, str) or not url.startswith('rtsp://') or any(c in url for c in ' \r\n\0'):
        raise SpecialError('URL RTSP non valido.', SDK_ERROR_PARAMETER)
    authority = url[7:].split('/', 1)[0].rsplit('@', 1)[-1]
    host, _, port = authority.partition(':')
    if not host or (port and (not port.isdigit() or not 0 < int(port) < 65536)):
        raise SpecialError('URL RTSP non valido.', SDK_ERROR_PARAMETER)
    return host, int(port) if port else SPECIAL_DEFAULT_PORT


def special_authorization(auth, method, url):
    """The Authorization line of a request after the DESCRIBE: auth None (no credentials
    asked), ('basic', user, password) or ('digest', user, password, realm, nonce)."""
    if auth is None:
        return 'Authorization:Basic '
    if auth[0] == 'basic':
        return 'Authorization:Basic ' + base64.b64encode(auth[1] + b':' + auth[2]).decode('ascii')
    _, user, password, realm, nonce = auth
    md5 = lambda data: hashlib.md5(data).hexdigest()
    ha1 = md5(user + b':' + realm.encode('latin1') + b':' + password)
    response = md5(('%s:%s:%s' % (ha1, nonce, md5(('%s:%s' % (method, url)).encode('latin1')))).encode('latin1'))
    return 'Authorization: Digest username="%s", realm="%s", nonce="%s", uri="%s", response="%s"' % (
        user.decode('latin1'), realm, nonce, url, response)


def special_request(method, url, cseq, auth=None, *, session=None, transport=None, target=None, first_describe=False):
    """One RealPlaySpecial request exactly as the SDK sent it."""
    authorization = None if first_describe else special_authorization(auth, method, url)
    if method == 'DESCRIBE':
        lines = ['DESCRIBE %s RTSP/1.0' % url, 'CSeq:%d' % cseq, 'Accept:application/sdp'] + ([authorization] if authorization else [])
        lines.append('User-Agent:' + USER_AGENT)
    elif method == 'SETUP':
        lines = ['SETUP %s RTSP/1.0' % target, 'CSeq:%d' % cseq, authorization] + (['Session:' + session] if session else [])
        lines += ['Transport:' + transport, 'User-Agent:' + USER_AGENT]
    elif method == 'PLAY':
        lines = ['PLAY %s RTSP/1.0' % url, 'CSeq:%d' % cseq, authorization, 'Session:' + session, SPECIAL_RANGE, 'User-Agent:' + USER_AGENT]
    elif method == 'HEARTBEAT':
        lines = ['HEARTBEAT %s RTSP/1.0' % url, 'CSeq:%d' % cseq, authorization, 'Session:' + session, 'User-Agent:' + USER_AGENT]
    elif method == 'TEARDOWN':
        lines = ['TEARDOWN %s RTSP/1.0' % url, 'CSeq: %d' % cseq, authorization, 'Session:' + session, 'User-Agent: ' + USER_AGENT]
    else:
        raise SpecialError('Metodo RTSP non misurato.')
    return _text(lines)


def special_challenge(headers):
    """The credentials form the SDK answered a failed DESCRIBE with: ('digest', realm,
    nonce) for a Digest challenge, ('basic',) otherwise (also without any challenge)."""
    values = [value for name, value in headers if name == 'www-authenticate']
    digest = [value for value in values if value.lower().startswith('digest ')]
    if not digest:
        return ('basic',)
    fields = dict((k.lower(), v) for k, v in re.findall(r'(\w+)\s*=\s*"([^"]*)"', digest[0]))
    algorithm = re.search(r'(?i)algorithm\s*=\s*"?([\w-]+)', digest[0])
    if 'realm' not in fields or 'nonce' not in fields or (algorithm and algorithm.group(1).upper() != 'MD5'):
        raise SpecialError('Sfida Digest non misurata.')
    return ('digest', fields['realm'], fields['nonce'])


def special_sdp(body):
    """(controls of the m= lines in order, IMKH media header) from the DESCRIBE body."""
    text = body.decode('latin1'); controls = []; header = None; in_media = False
    for line in text.replace('\r\n', '\n').split('\n'):
        if line.startswith('m='):
            controls.append(None); in_media = True
        elif line.startswith('a=control:') and in_media:
            if controls[-1] is not None:
                raise SpecialError('SDP con due controlli per traccia.')
            controls[-1] = line[10:]
        elif line.startswith('a=Media_header:MEDIAINFO='):
            value = line[25:].rstrip(';')
            try:
                header = bytes.fromhex(value)
            except ValueError:
                raise SpecialError('Intestazione MEDIAINFO non valida.') from None
    if not controls or None in controls or header is None:
        raise SpecialError('SDP non misurato (tracce, controlli o MEDIAINFO mancanti).')
    return controls, es_media_header(header)


class RealPlaySpecialSession:
    """Native RealPlaySpecial handle: the RTSP session over one TCP connection. ``data``
    is the RealPlaySpecial data callback: data(handle, type, block, user) with the PsMux
    output (``clock`` gives the wall-clock seconds of the PSM time).
    ``set_es_callback(callback, user)`` is SetESCallBack: callback(handle, type, data, user).
    ``_connect_address`` replaces the connection target only (loopback bench)."""

    def __init__(self, url, credentials, data=None, user=None, *, heartbeat_seconds=SPECIAL_HEARTBEAT_SECONDS,
                 timeout_seconds=10, idle_seconds=30, clock=time.time, _connect_address=None):
        if data is not None and not callable(data):
            raise SpecialError('Funzione di ritorno non valida.', SDK_ERROR_PARAMETER)
        self.clock = clock; self.mux = None
        self.url = url; self.target = special_target(url)
        user_name, password = credentials
        self.credentials = (bytes(user_name), bytes(password))
        self.data, self.user = data, user
        self.heartbeat_seconds = heartbeat_seconds; self.idle_seconds = idle_seconds
        self.cseq = 0; self.auth = None; self.session = None; self.delivery = None
        self._es = None; self._lock = threading.RLock(); self._send_lock = threading.Lock(); self._stop = threading.Event()
        self.state = 'opening'; self.error = None; self.sent = []; self._buffer = b''
        try:
            self.sock = socket.create_connection(_connect_address or self.target, timeout=timeout_seconds)
        except OSError:
            raise SpecialError('Server RTSP non raggiungibile.', SPECIAL_ERROR_CONNECT) from None
        try:
            self._open()
        except BaseException:
            self.sock.close(); self.state = 'failed'
            raise
        self.state = 'playing'
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._heartbeat, daemon=True).start()

    # -- requests and replies
    def _send(self, method, **fields):
        with self._send_lock:
            data = special_request(method, self.url, self.cseq, self.auth, session=self.session, **fields)
            self.cseq += 1; self.sent.append(data)
            self.sock.sendall(data)

    def _read_reply(self):
        while b'\r\n\r\n' not in self._buffer:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise SpecialError('Il server RTSP ha chiuso la connessione.')
            self._buffer += chunk
            if len(self._buffer) > _SPECIAL_MAX_REPLY:
                raise SpecialError('Risposta RTSP oltre il limite.')
        head, self._buffer = self._buffer.split(b'\r\n\r\n', 1)
        lines = head.decode('latin1').split('\r\n')
        parts = lines[0].split(' ', 2)
        if len(parts) < 2 or parts[0] != 'RTSP/1.0' or not parts[1].isdigit():
            raise SpecialError('Risposta RTSP non valida.')
        headers = [(name.strip().lower(), value.strip()) for name, _, value in (line.partition(':') for line in lines[1:])]
        length = next((int(value) for name, value in headers if name == 'content-length' and value.isdigit()), 0)
        if length > _SPECIAL_MAX_REPLY:
            raise SpecialError('Risposta RTSP oltre il limite.')
        while len(self._buffer) < length:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise SpecialError('Risposta RTSP troncata.')
            self._buffer += chunk
        body, self._buffer = self._buffer[:length], self._buffer[length:]
        return int(parts[1]), headers, body

    def _open(self):
        self._send('DESCRIBE', first_describe=True)
        status, headers, body = self._read_reply()
        if status != 200:
            challenge = special_challenge(headers)
            user, password = self.credentials
            self.auth = ('basic', user, password) if challenge[0] == 'basic' else ('digest', user, password) + challenge[1:]
            self._send('DESCRIBE')
            status, headers, body = self._read_reply()
            if status != 200:
                raise SpecialError('DESCRIBE rifiutato (%d).' % status, status if status in SPECIAL_MEASURED_FAILURES else None)
        controls, header = special_sdp(body)
        self.delivery = EsDelivery(header)
        if self.data is not None:
            self.mux = PsMux(header, self.clock)
        for index, control in enumerate(controls):
            self._send('SETUP', target='%s/%s' % (self.url, control),
                       transport='RTP/AVP/TCP;unicast;interleaved=%d-%d;ssrc=0' % (2 * index, 2 * index + 1))
            status, headers, _ = self._read_reply()
            if status != 200:
                raise SpecialError('SETUP rifiutato (%d).' % status, SPECIAL_ERROR_SETUP if status == 454 else None)
            if self.session is None:
                self.session = next((value for name, value in headers if name == 'session'), None)
                if not self.session:
                    raise SpecialError('SETUP senza Session.')
        self._send('PLAY')
        status, _, _ = self._read_reply()
        if status != 200:
            raise SpecialError('PLAY rifiutato (%d).' % status, SPECIAL_ERROR_PLAY if status == 454 else None)

    # -- data plane
    def _deliver(self, items):
        es = self._es
        if es:
            callback, user = es
            for kind, data in items:
                callback(self, kind, data, user)

    def _frame(self, channel, packet):
        if channel != 0:
            raise EsShapeError('Dati sul canale interleaved %d non misurati.' % channel)
        if len(packet) < 12 or packet[0] & 0xF0 != 0x80 or packet[0] & 0x0F:
            raise EsShapeError('Intestazione RTP non misurata.')
        with self._lock:
            items = self.delivery.feed(packet[12:])
            blocks = self.mux.feed(packet[12:]) if self.mux is not None else []
        for kind, block in blocks:
            self.data(self, kind, block, self.user)
        self._deliver(items)

    def _reader(self):
        self.sock.settimeout(1.0); idle_since = time.monotonic()
        try:
            while not self._stop.is_set():
                while True:
                    if self._buffer[:1] == b'$' and len(self._buffer) >= 4:
                        size = struct.unpack_from('!H', self._buffer, 2)[0]
                        if len(self._buffer) < 4 + size:
                            break
                        channel, packet = self._buffer[1], self._buffer[4:4 + size]
                        self._buffer = self._buffer[4 + size:]
                        self._frame(channel, packet)
                    elif self._buffer.startswith(b'RTSP/1.0') and b'\r\n\r\n' in self._buffer:
                        self._read_reply()  # HEARTBEAT / TEARDOWN answers: nothing to deliver
                    elif self._buffer and not (b'$'.startswith(self._buffer[:1]) or b'RTSP/1.0'.startswith(self._buffer[:8])):
                        raise SpecialError('Dati interleaved non validi.')
                    else:
                        break
                try:
                    chunk = self.sock.recv(65536)
                except socket.timeout:
                    if time.monotonic() - idle_since > self.idle_seconds:
                        raise SpecialError('Nessun dato dal server RTSP.')
                    continue
                if not chunk:
                    raise SpecialError('Il server RTSP ha chiuso la connessione.')
                idle_since = time.monotonic(); self._buffer += chunk
        except (OSError, preview.PreviewError) as failure:
            if not self._stop.is_set():
                self.error = failure; self.state = 'failed'; self._stop.set()

    def _heartbeat(self):
        while not self._stop.wait(self.heartbeat_seconds):
            try:
                self._send('HEARTBEAT')
            except OSError:
                return

    # -- handle calls
    def set_es_callback(self, callback, user=None):
        """SetESCallBack: the IMKH header now as type 0, then each pack when the next one
        arrives (EsDelivery). Packs received before this call are not delivered."""
        if not callable(callback):
            raise SpecialError('Funzione di ritorno non valida.', SDK_ERROR_PARAMETER)
        with self._lock:
            self._es = (callback, user)
            items = self.delivery.register()
        self._deliver(items)
        return True

    def stop(self):
        """StopRealPlay: TEARDOWN, then the connection is closed without waiting."""
        if self.state == 'stopped':
            return
        self._stop.set()
        try:
            self._send('TEARDOWN')
        except OSError:
            pass
        finally:
            self.sock.close(); self.state = 'stopped'


def real_play_special(device, url, data=None, user=None, *, link_mode=0, **options):
    """NET_DVR_RealPlaySpecial(lUserID, {sURL, dwLinkMode}, data callback, user): the
    0x20c04 query to the device (reply ignored, as by the SDK), then the native RTSP
    session on sURL with the login credentials; ``data`` receives the PsMux blocks."""
    if link_mode not in SPECIAL_LINK_MODES:
        raise SpecialError('Modo di collegamento non misurato.', SDK_ERROR_PARAMETER)
    special_target(url)
    try:
        preview._exchange(device, rtsp_port_query(device), 5, 60)
    except preview.PreviewError:
        pass
    return RealPlaySpecialSession(url, (device.username, device.password), data, user, **options)
