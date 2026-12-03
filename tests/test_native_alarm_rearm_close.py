# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_alarm_listen.ReArmingAlarmChannel: close() wins over a re-arm in flight.
Fake channels only: no socket, no camera, no DLL."""
import threading
import unittest
from localcamhub_app.cameras.hikvision import camera_native_alarm as alarm
from localcamhub_app.cameras.hikvision import camera_native_alarm_listen as listen


class FakeChannel:
    def __init__(self, gate=None, armed=None):
        self.gate = gate; self.armed = armed; self.is_open = False; self.closed = False; self.thread = None

    def open(self):
        if self.armed is not None:
            self.armed.set()
        if self.gate is not None:
            self.gate.wait(5)
        self.is_open = True
        return self

    def close(self):
        self.is_open = False; self.closed = True


class Rearming(listen.ReArmingAlarmChannel):
    def __init__(self, channels, **kwargs):
        super().__init__(object(), None, _allow_arming=True, **kwargs)
        self.queue = list(channels); self.made = []

    def _new(self):
        channel = self.queue.pop(0); self.made.append(channel); return channel


class CloseDuringRearm(unittest.TestCase):
    def test_channel_armed_after_close_is_closed_and_not_rearmed_again(self):
        gate, armed = threading.Event(), threading.Event()
        first, second = FakeChannel(), FakeChannel(gate, armed)
        kinds = []
        rearm = Rearming([first, second, FakeChannel()], exception_callback=kinds.append, _sleep=lambda s: None)
        rearm.open()
        first.is_open = False                       # the first channel ends: re-arm starts
        self.assertTrue(armed.wait(5))              # the watcher is inside second.open()
        closer = threading.Thread(target=rearm.close); closer.start()
        self.assertTrue(rearm.stop.wait(5))         # close() has decided
        gate.set()                                  # the re-arm now completes, after close()
        closer.join(5); rearm.thread.join(5)
        self.assertFalse(closer.is_alive()); self.assertFalse(rearm.thread.is_alive())
        self.assertTrue(second.closed); self.assertFalse(second.is_open)
        self.assertEqual(len(rearm.made), 2)        # no further re-arm after close()
        self.assertEqual(rearm.rearms, 0); self.assertEqual(rearm.discarded, 1)
        self.assertNotIn(listen.EXCEPTION_ALARM_RECONNECT_SUCCESS, kinds)
        self.assertIsNot(rearm.channel, second)

    def test_failed_rearm_after_close_stops_without_sleeping(self):
        gate, armed = threading.Event(), threading.Event()

        class Refused(FakeChannel):
            def open(self):
                armed.set(); gate.wait(5); raise alarm.AlarmError('refused')
        first = FakeChannel(); sleeps = []
        rearm = Rearming([first, Refused(), FakeChannel()], _sleep=sleeps.append)
        rearm.open(); first.is_open = False
        self.assertTrue(armed.wait(5))
        closer = threading.Thread(target=rearm.close); closer.start()
        self.assertTrue(rearm.stop.wait(5)); gate.set()
        closer.join(5); rearm.thread.join(5)
        self.assertFalse(rearm.thread.is_alive())
        self.assertEqual(sleeps, []); self.assertEqual(len(rearm.made), 2)

    def test_open_after_close_is_refused(self):
        rearm = Rearming([FakeChannel()])
        rearm.close()
        with self.assertRaises(alarm.AlarmError):
            rearm.open()
        self.assertEqual(rearm.made, [])


if __name__ == '__main__':
    unittest.main()
