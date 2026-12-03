# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""SDK-like background keepalive: one TestDVRAlive (0x10200) every 120 s per session.

Does not import or load any proprietary SDK. Opt-in, like camera_native_session_v2.

Measured black-box on the loopback bench (2026-11-27, HCNetSDK V6.1.9.4, synthetic values,
four parallel 270 s runs plus the ``idle`` part of tools/session_lifetime_bench.py):

* a logged-in SDK session sends TestDVRAlive (empty tail, own connection) 120 s after
  login and every 120 s after that, and nothing else;
* the cadence is fixed from login: a GET at 60 s or a caller's alive at 100 s did not move
  the 120 s / 240 s beats, nor did a re-login at 120 s;
* a 151 reply makes the SDK log in again (as for any alive); a closed connection is
  ignored and the next beat follows on schedule;
* with ``camera_native_session_v2.SessionV2`` each 16-byte status-1 alive reply becomes
  the next auth seed; the session's wire does that and the re-login, so this module only
  keeps the schedule.

The first beat comes long after the ~5 s at which a C6N refused native ``...0001``
sessions, so the keepalive alone does not explain that refusal; see
docs/integration/session-lifetime.md.
"""
import threading
import time
from localcamhub_app.cameras.hikvision import camera_native as native

ALIVE_COMMAND = 0x10200
INTERVAL_SECONDS = 120


class Keepalive:
    """Background thread: one alive at ``start + k * interval`` (k = 1, 2, ...) until stopped.

    ``start`` defaults to now; pass the login instant to follow the SDK exactly.
    ``results`` keeps the last outcomes: reply status, or the exception class name.
    """

    def __init__(self, session, interval=INTERVAL_SECONDS, *, start=None, idle=8, monotonic=time.monotonic, on_result=None):
        if interval <= 0:
            raise ValueError('Intervallo di keepalive non valido.')
        self.session, self.interval, self.idle, self.monotonic = session, float(interval), idle, monotonic
        self.start_at = monotonic() if start is None else float(start)
        self.on_result = on_result; self.results = []; self.beats = 0
        self._stop = threading.Event(); self._thread = None

    def next_due(self):
        return self.start_at + (self.beats + 1) * self.interval

    def beat(self):
        """Send one alive now; returns the reply status or the exception class name."""
        try:
            with self.session.wire(idle=self.idle) as wire:
                wire.send(self.session.command(ALIVE_COMMAND)); outcome = wire.frame()[1]
        except native.NativeError as error:  # measured: the SDK ignores a failed beat
            outcome = type(error).__name__
        self.beats += 1; self.results = (self.results + [outcome])[-16:]
        if self.on_result:
            self.on_result(outcome)
        return outcome

    def _run(self):
        while not self._stop.wait(max(0.0, self.next_due() - self.monotonic())):
            if not self.session.session_id:
                return
            self.beat()

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name='native-keepalive', daemon=True); self._thread.start()
        return self

    def stop(self, timeout=5):
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def __enter__(self):
        return self.start()

    def __exit__(self, *args):
        self.stop()
