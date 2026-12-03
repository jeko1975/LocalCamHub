# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Picture upload (NET_DVR_PicUpload, GetPicUploadState, GetPicUploadProgress).

Private candidate: no production route uses it; it does not load the vendor SDK. Measured
with the original HCNetSDK V6.1.9.4 on a loopback fake device with a synthetic JPEG-shaped
file (tools/rest_functions_sdk_capture.py section 'pic_upload',
test_rest_functions_sdk_fixtures.json, 2026-11-27). Nothing was sent to a camera.

* PicUpload(user, file name, parameter): the parameter starts with the LE32 size 80 (any
  other size -> error 17; a missing file -> 35). Request 0x11131a, 80-byte tail: BE32 80,
  parameter bytes 4..6, a zero byte, bytes 8..9, two zero bytes, the WORDs at 12 and 14
  byte-swapped, the file size BE32, bytes 16..47, the DWORD at 48 byte-reversed, bytes
  52..55, 20 zero bytes.
* After a status-1 reply (with or without a body) the SDK sends, on the same connection,
  BE32 (file size + 4) and the file. Status 0 / 2 / 13 / closed -> errors 9 / 2 / 23 / 9.
* GetPicUploadState / GetPicUploadProgress: 2 / 0 while waiting; 1 / 100 after the device
  answers the data with a status-1 or status-0 frame; 4 / 0 when the device closes the
  connection. NET_DVR_UploadClose answered error 12 for these handles; ``close()`` here only
  drops the connection.
* NET_DVR_CloseUploadHandle is the close of these handles (section 'close_upload_handle',
  2026-12-01): TRUE in every phase (waiting for the answer, after a status-1 / status-0
  answer, after the device closed), the upload connection reset at once with nothing sent;
  then the handle is gone: a second close, GetPicUploadState / Progress -> -1 / 12 and
  UploadClose -> 12. The SDK also resets the connection itself right after the device's
  answer to the data. ``close_upload_handle()`` plays it.
"""
from __future__ import annotations
import struct
import threading

from localcamhub_app.cameras.hikvision import camera_native as native

PIC_UPLOAD = 0x11131a
PARAMETER_SIZE = 80
STATE_DONE, STATE_UPLOADING, STATE_EXCEPTION = 1, 2, 4
OPEN_ERRORS = {0: 9, 2: 2, 13: 23}
SDK_ERROR_PARAMETER, SDK_ERROR_NO_FILE, SDK_ERROR_RECV, SDK_ERROR_ORDER = 17, 35, 9, 12
MAX_PICTURE = 16 * 1024 * 1024


class UploadError(native.NativeError):
    def __init__(self, message, sdk_error=None):
        super().__init__(message); self.sdk_error = sdk_error


class UploadBlocked(PermissionError):
    pass


def upload_tail(parameter, size):
    """The 80-byte 0x11131a tail the SDK sent for this parameter and file size."""
    if not isinstance(parameter, (bytes, bytearray)) or len(parameter) < PARAMETER_SIZE:
        raise UploadError('Parameter of 80 bytes required.', SDK_ERROR_PARAMETER)
    p = bytes(parameter)
    if struct.unpack_from('<I', p)[0] != PARAMETER_SIZE:
        raise UploadError('Parameter size word must be 80.', SDK_ERROR_PARAMETER)
    if type(size) is not int or not 0 < size <= MAX_PICTURE:
        raise UploadError('Invalid picture size.', SDK_ERROR_PARAMETER)
    return (struct.pack('!I', PARAMETER_SIZE) + p[4:7] + b'\0' + p[8:10] + b'\0\0' + p[13:14] + p[12:13] + p[15:16] + p[14:15]
            + struct.pack('!I', size) + p[16:48] + p[48:52][::-1] + p[52:56] + bytes(20))


class PicUpload:
    """One PicUpload handle: ``state()`` / ``progress()`` play GetPicUploadState / Progress."""
    def __init__(self, device, picture, parameter, *, _allow_write=False, idle=600):
        if _allow_write is not True:  # checked before any other argument
            raise UploadBlocked('Picture upload writes to the device: _allow_write=True required.')
        if not isinstance(picture, (bytes, bytearray)) or not picture:
            raise UploadError('No picture data (the SDK gave error 35 without a file).', SDK_ERROR_NO_FILE)
        picture = bytes(picture)
        packet = device.command(PIC_UPLOAD, upload_tail(parameter, len(picture)))
        self._state = (STATE_UPLOADING, 0); self._lock = threading.Lock(); self._opened = threading.Event()
        self._error = None; self._wire = None; self._released = False
        self._thread = threading.Thread(target=self._run, args=(device, packet, picture, idle), daemon=True)
        self._thread.start(); self._opened.wait(30)
        if self._error is not None:
            raise self._error
        if not self._opened.is_set():
            self.close(); raise UploadError('No reply to the upload request: check the device before resending.', SDK_ERROR_RECV)

    def _run(self, device, packet, picture, idle):
        stage = 'connect'
        try:
            with device.wire(idle=idle) as transport:
                self._wire = transport
                stage = 'send'; transport.send(packet)
                stage = 'reply'; _family, status, _returned, _body = transport.frame()
                if status != 1:
                    self._error = UploadError('Upload refused (status %d).' % status, OPEN_ERRORS.get(status)); self._opened.set(); return
                stage = 'open'; self._opened.set()
                transport.send(struct.pack('!I', len(picture) + 4) + picture)
                _family, status, _returned, _body = transport.frame()
                with self._lock:
                    if status in (0, 1):
                        self._state = (STATE_DONE, 100)
                    # any other answer was not measured: the state stays "uploading"
                transport.abort()  # the SDK reset the connection right after the answer
                return
        except Exception:
            if stage == 'connect':
                self._error = UploadError('Connection unavailable: nothing sent.')
            elif stage != 'open':
                self._error = UploadError('Upload request interrupted: check the device before resending.', SDK_ERROR_RECV)
            with self._lock:
                if self._state[0] != STATE_DONE:
                    self._state = (STATE_EXCEPTION, 0)
            self._opened.set()

    def _check(self):
        if self._released:
            raise UploadError('Handle chiuso da CloseUploadHandle (errore SDK 12).', SDK_ERROR_ORDER)

    def state(self):
        with self._lock:
            self._check(); return self._state[0]

    def progress(self):
        with self._lock:
            self._check(); return self._state[1]

    def close_upload_handle(self):
        """NET_DVR_CloseUploadHandle: TRUE once, the connection reset, the handle released."""
        with self._lock:
            self._check(); self._released = True
        wire = self._wire
        if wire is not None:
            wire.abort()
        return True

    def close(self):
        if self._wire is not None:
            self._wire.close()
        return True
