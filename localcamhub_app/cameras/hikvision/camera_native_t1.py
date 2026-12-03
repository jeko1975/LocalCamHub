# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Factory T1 test session (NET_DVR_StartT1Test / GetT1TestStatus / SendT1TestData / StopTT1Test).

Private candidate: no production route uses it; it does not load the vendor SDK. Measured
with the original HCNetSDK V6.1.9.4 on a loopback fake device with synthetic data only
(tools/rest_functions_sdk_capture.py section 't1_test', test_rest_functions_sdk_fixtures.json,
2026-11-27). Nothing was sent to a camera.

* StartT1Test(user): 0x118000 with no tail. A reply with status 1 (empty or with a body)
  opens the session and the SDK keeps the connection open; status 0 / 2 / 13 and a closed
  connection give SDK errors 9 / 2 / 23 / 9.
* GetT1TestStatus: 2 while the session runs; 3 once the device sends a BE32 size word
  below 5 or closes the connection. Frames that start with a BE32 size word of 5 or more
  (size counting the word itself) are consumed and leave the status at 2; their content
  never changed it on the bench, so it is not interpreted here.
* SendT1TestData(handle, buffer, length): TRUE for a non-empty buffer, error 17 for length
  0, and NOTHING is sent on the wire (measured): the native side sends nothing either.
* StopTT1Test: closes the connection, TRUE once, then error 12 (also for status/send).

What the device does during a T1 test (and any status other than 2 / 3) is not measured.
"""
from __future__ import annotations
import struct
import threading

from localcamhub_app.cameras.hikvision import camera_native as native

T1_START = 0x118000
STATUS_RUNNING, STATUS_EXCEPTION = 2, 3
OPEN_ERRORS = {0: 9, 2: 2, 13: 23}
SDK_ERROR_ORDER, SDK_ERROR_PARAMETER, SDK_ERROR_RECV = 12, 17, 9
MAX_FRAME = 1 << 20


class T1Error(native.NativeError):
    def __init__(self, message, sdk_error=None):
        super().__init__(message); self.sdk_error = sdk_error


class T1Blocked(PermissionError):
    pass


class T1Test:
    """One T1 test session on a native device (``device.command`` / ``device.wire``)."""
    def __init__(self, device, *, _allow_control=False, idle=24 * 3600):
        if _allow_control is not True:  # checked before any other argument
            raise T1Blocked('T1 factory test acts on the device: _allow_control=True required.')
        self.state = STATUS_RUNNING; self._stopped = False; self._wire = None; self._error = None
        self._lock = threading.Lock(); self._opened = threading.Event()
        packet = device.command(T1_START, b'')
        self._thread = threading.Thread(target=self._run, args=(device, packet, idle), daemon=True)
        self._thread.start(); self._opened.wait(30)
        if self._error is not None:
            raise self._error
        if not self._opened.is_set():
            self.stop(); raise T1Error('No reply to StartT1Test: check the device before resending.', SDK_ERROR_RECV)

    def _run(self, device, packet, idle):
        stage = 'connect'
        try:
            with device.wire(idle=idle) as transport:
                self._wire = transport
                stage = 'send'; transport.send(packet)
                stage = 'reply'; _family, status, _returned, _body = transport.frame()
                if status != 1:
                    self._error = T1Error('StartT1Test refused (status %d).' % status, OPEN_ERRORS.get(status))
                    self._opened.set(); return
                stage = 'open'; self._opened.set()
                while True:
                    size = struct.unpack('!I', transport.read(4))[0]
                    if size < 5:
                        break
                    if size > MAX_FRAME:
                        break  # fail closed: the SDK's handling of huge frames is not measured
                    transport.read(size - 4)
        except Exception:
            if stage == 'connect':
                self._error = T1Error('Connection unavailable: nothing sent.')
            elif stage != 'open':
                self._error = T1Error('StartT1Test interrupted: check the device before resending.', SDK_ERROR_RECV)
        with self._lock:
            self.state = STATUS_EXCEPTION
        self._opened.set()

    def status(self):
        if self._stopped:
            raise T1Error('T1 handle closed.', SDK_ERROR_ORDER)
        with self._lock:
            return self.state

    def send(self, data):
        """SendT1TestData: TRUE for non-empty data; nothing is sent (as measured)."""
        if self._stopped:
            raise T1Error('T1 handle closed.', SDK_ERROR_ORDER)
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise T1Error('Empty T1 test data.', SDK_ERROR_PARAMETER)
        return True

    def stop(self):
        if self._stopped:
            raise T1Error('T1 handle already closed.', SDK_ERROR_ORDER)
        self._stopped = True
        if self._wire is not None:
            self._wire.close()
        return True
