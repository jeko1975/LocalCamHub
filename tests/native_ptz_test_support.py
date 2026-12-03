# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Loopback fake PTZ camera for the native PTZ tests; never a real camera, never the DLL.

Extends native_control_test_support.FakeCamera (real camera_native.Session login over
TCP 127.0.0.1, auth word verified) with the PTZ wire commands. Reads answer from
``reads`` (command -> body), SETs listed in ``sets`` (set command -> get command) store
their body (minus the tail prefix) as the new GET body, every other PTZ command gets the
bare ACK the original SDK accepts. ``reply`` overrides one command's answer ('close'
closes the connection). All data is synthetic.
"""
from contextlib import contextmanager
import struct
import threading
import time
from localcamhub_app.cameras.hikvision.camera_native_auth import auth_word
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_ptz as ptz
from localcamhub_app.cameras.hikvision import camera_native_ptz_api as api
from localcamhub_app.cameras.hikvision import camera_native_ptz_config as config
import native_control_test_support as support

ACK = support.frame(1, 1)
OPEN_TCP, HEARTBEAT = 0x30000, 0x30006
STREAM_PACK = b'\0\0\1\xba' + bytes((0x44, 0, 4, 0, 4, 1, 0, 0, 3, 0xF8))  # synthetic PS pack header
POSITION = struct.pack('!4H', 0, 0x1750, 0x0789, 0x1100)
ACTUATIONS = {ptz.MOVE_COMMAND, ptz.SPEED_COMMAND, api.SEL_ZOOM_IN, api.TRANS_PTZ, api.GET_PTZ_CTRL, api.FOCUS_ONE_PUSH,
              api.RESET_LENS}


class PtzCamera(support.FakeCamera):
    def __init__(self, *, reads=None, sets=None, **kwargs):
        super().__init__(blobs={}, **kwargs)
        self.reads = {ptz.POSITION_GET: POSITION, **(reads or {})}
        # set command -> (get command, bytes of tail before the stored body)
        self.sets = {ptz.POSITION_SET: (ptz.POSITION_GET, 0), api.SET_PTZ_POSITION: (api.GET_PTZ_POSITION, 8), **(sets or {})}
        self.ptz = []; self.reply = {}; self.stream_log = []; self.opens = []

    def handled(self, command):
        return command in ACTUATIONS or command in self.reads or command in self.sets

    def _command(self, family, auth, command, body):
        ident = body[4:8]
        with self.lock:
            seed = self.sessions.get(ident)
        if not self.handled(command) or seed is None or not self.auth_ok(ident, seed, command, auth):
            return super()._command(family, auth, command, body)
        packet = struct.pack('!4I', 16 + len(body), family, auth, command) + body
        with self.lock:
            self.log.append((command, body[16:], True)); self.ptz.append(packet)
        if command in self.reply:
            return self.reply[command]
        if command in self.reads:
            return support.frame(0x123, 1, self.reads[command])
        if command in self.sets:
            get, skip = self.sets[command]; self.reads[get] = body[16 + skip:]
        return ACK

    def sent(self, *numbers):
        with self.lock:
            return [p for p in self.ptz if not numbers or struct.unpack_from('!I', p, 12)[0] in numbers]

    # Preview (measured form of camera_native_preview): OPEN 0x30000 gets the bare ACK, then
    # synthetic stream bytes flow while later packets on that socket are logged in
    # ``stream_log`` and answered with ``stream_reply`` (default: nothing, like the SDK
    # never reading a reply there). ``opens`` keeps the OPEN packets.
    stream_reply = b''

    def _serve(self, sock):
        sock.settimeout(10); stream = False; send_lock = threading.Lock()
        try:
            while True:
                packet = self._packet(sock)
                if packet is None:
                    return
                family, auth, command, body = packet
                raw = struct.pack('!4I', 16 + len(body), family, auth, command) + body
                if command == OPEN_TCP or stream:
                    ident = body[4:8]
                    with self.lock:
                        seed = self.sessions.get(ident)
                        valid = seed is not None and self.auth_ok(ident, seed, command, auth)
                    if command == HEARTBEAT:
                        continue
                    if command == OPEN_TCP and not stream:
                        with self.lock:
                            self.opens.append(raw)
                        if not valid:
                            sock.sendall(support.frame(1, 0)); return
                        with send_lock:
                            sock.sendall(ACK)
                        stream = True
                        threading.Thread(target=self._pump, args=(sock, send_lock), daemon=True).start(); continue
                    with self.lock:
                        self.stream_log.append((raw, valid))
                    if self.stream_reply is None:
                        return
                    if self.stream_reply:
                        with send_lock:
                            sock.sendall(self.stream_reply)
                    continue
                reply = self._login(body) if command == 0x10000 else self._command(family, auth, command, body)
                if reply == 'close':
                    return
                if reply == 'stall':
                    self.released.wait(15); return
                sock.sendall(reply)
        except OSError:
            return

    def _pump(self, sock, send_lock):
        try:
            for _ in range(1500):
                if self.released.is_set():
                    return
                with send_lock:
                    sock.sendall(STREAM_PACK)
                time.sleep(.02)
        except OSError:
            pass

    def stream_sent(self):
        with self.lock:
            return [raw for raw, valid in self.stream_log if valid]


@contextmanager
def session(**kwargs):
    """Yield (camera, authenticated camera_native.Session) on the loopback fake."""
    with PtzCamera(**kwargs) as camera:
        device = native.Session(support.ROW).login()
        try:
            yield camera, device
        finally:
            device.close()


def fields(packet):
    size, family, _, number = struct.unpack_from('!4I', packet)
    return {'command': number, 'size': size, 'family': family, 'channel_30': struct.unpack_from('!H', packet, 30)[0],
            'tail_hex': packet[32:].hex()}


def command_of(packet):
    return struct.unpack_from('!I', packet, 12)[0]


def profile_sets():
    """Fake-camera SET wiring for every SDK-measured configuration profile."""
    out = {}
    for name, found in config.PROFILES.items():
        if name.startswith('NET_DVR_SET_') and name != 'NET_DVR_SET_PTZPOS' and config.getter(name) in config.PROFILES:
            out[found.number] = (config.PROFILES[config.getter(name)].number, 4 if found.tail == 'channel' else 0)
    return out
