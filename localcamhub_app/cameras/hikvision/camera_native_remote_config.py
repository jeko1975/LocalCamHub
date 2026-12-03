# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Long-connection configuration model (NET_DVR_StartRemoteConfig family).

Covers StartRemoteConfig, GetNextRemoteConfig, SendRemoteConfig,
SendWithRecvRemoteConfig, StopRemoteConfig, GetRemoteConfigState and
CloseLongCfgHandle as a bounded state machine over one dedicated connection of
`camera_native.Session`. No DLL, no camera_control/sd_recordings import.

Wire basis: the only long connection measured in this repository is the microSD
search (`camera_native.Session.files`, 0x111040): a 16-byte ACK (16, 1, 1, 0)
followed by 8-byte-headed blocks (BE32 size including the 8 bytes, BE32 kind):
25 = begin, 27 = data, 26 = end. A `LongConnection` descriptor states the start
command and block kinds of one form. `LONG_CONNECTIONS` maps SDK dwCommand values to
descriptors and is EMPTY: no StartRemoteConfig command has a measured wire form,
so `start_remote_config` refuses every SDK command. `open_long_connection` takes
an explicit descriptor (used by the loopback tests and by future measured forms).

Return values follow the public SDK documentation (open.hikvision.com,
NET_DVR_GetNextRemoteConfig / NET_DVR_GetRemoteConfigState pages): 1000 success,
1001 need wait, 1002 finish, 1003 failed; state 1000 success, 1001 processing,
1002 failed. They describe this model's states; no device status is mapped to them
beyond the measured begin/data/end kinds.

Read-only by default: a descriptor that sends data after the start, or whose start
carries a write, needs `_allow_write=True`. Nothing is ever retried.
"""
from contextlib import ExitStack
from dataclasses import dataclass
import socket
import struct
import threading
import time

from localcamhub_app.cameras.hikvision import camera_native_config as config

NEXT_SUCCESS = 1000
NEXT_NEED_WAIT = 1001
NEXT_FINISH = 1002
NEXT_FAILED = 1003
STATE_SUCCESS = 1000
STATE_PROCESSING = 1001
STATE_FAILED = 1002

MAX_HANDLES = 16
MAX_BLOCK = 1024 ** 2
DEFAULT_POLL = .5
MAX_WAITS = 120

# Model states and the only allowed transitions.
STARTED, FINISHED, FAILED, STOPPED = 'started', 'finished', 'failed', 'stopped'
TRANSITIONS = {STARTED: {STARTED, FINISHED, FAILED, STOPPED}, FINISHED: {STOPPED},
               FAILED: {STOPPED}, STOPPED: frozenset()}


class RemoteConfigError(Exception):
    """Base class of the long-connection model."""


class InvalidHandle(RemoteConfigError, LookupError):
    """Unknown or already released handle."""


class InvalidState(RemoteConfigError):
    """Operation not allowed in the current state."""


class BufferTooSmall(RemoteConfigError, ValueError):
    """The pending item does not fit: it is kept for the next call (SDK error 43 not asserted)."""


@dataclass(frozen=True)
class LongConnection:
    name: str
    wire_start: int
    family: int = config.CONTROL_FAMILY
    begin_kind: int = 25
    data_kind: int = 27
    end_kind: int = 26
    send_kind: int = None        # block kind for SendRemoteConfig data; None = no sends
    start_writes: bool = False   # True when the start request itself changes the device
    max_items: int = 10000
    max_bytes: int = 4 * 1024 ** 2
    max_input: int = 4096
    evidence: tuple = ()


# SDK dwCommand -> LongConnection. Empty on purpose: see the module docstring.
LONG_CONNECTIONS = {}


class RemoteConfig:
    """One long connection. Use through the handle functions below."""

    def __init__(self, session, descriptor, *, poll=DEFAULT_POLL, max_waits=MAX_WAITS):
        if not isinstance(descriptor, LongConnection):
            raise TypeError('LongConnection descriptor required.')
        if type(poll) not in (int, float) or not 0 < poll <= 10 or type(max_waits) is not int or not 1 <= max_waits <= 10000:
            raise config.InputPolicyError('Poll interval or wait bound outside the policy.')
        self.session, self.descriptor, self.poll, self.max_waits = session, descriptor, poll, max_waits
        self.state = None; self.items = 0; self.bytes = 0; self.waits = 0; self.begun = False
        self.pending = None; self.buffer = bytearray(); self._stack = None; self._wire = None
        self.lock = threading.Lock(); self.ack = None

    # -- state machine
    def _move(self, state):
        if self.state is not None and state not in TRANSITIONS[self.state]:
            raise InvalidState('Transition %s -> %s refused.' % (self.state, state))
        self.state = state
        if state in (FAILED, FINISHED, STOPPED):
            self._close()

    def _close(self):
        stack, self._stack, self._wire = self._stack, None, None
        if stack is not None:
            try:
                stack.close()
            except Exception:
                pass

    # -- start
    def start(self, in_buffer, ack_timeout):
        packet = config.frame_request(self.session.command(self.descriptor.wire_start),
                                      _entry(self.descriptor), None, in_buffer)
        stack = ExitStack()
        try:
            wire = stack.enter_context(self.session.wire(idle=max(8, self.poll * self.max_waits + 8)))
        except Exception:
            stack.close(); raise
        self._stack, self._wire = stack, wire
        self.state = STARTED
        try:
            wire.send(packet)
        except Exception:
            self._move(FAILED); raise
        frame, completion = config._receive(wire, ack_timeout)
        self.ack = config.classify_ack(frame, completion)
        if self.ack['class'] != config.POSITIVE:
            self._move(FAILED)
        return self.ack

    # -- receive
    def _fill(self, count):
        """Read until the buffer holds `count` bytes; False on a poll without progress."""
        sock = self._wire.sock
        end = time.monotonic() + self.poll
        progressed = False
        while len(self.buffer) < count:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return progressed and len(self.buffer) >= count
            stop = getattr(self.session, 'stop', None)
            if stop is not None and stop.is_set():
                raise InvalidState('Cancelled.')
            try:
                sock.settimeout(min(.25, remaining)); chunk = sock.recv(count - len(self.buffer))
            except socket.timeout:
                continue
            if not chunk:
                raise EOFError()
            self.buffer.extend(chunk); progressed = True
        return True

    def _block(self):
        """(kind, payload) or None when no complete block arrived within the poll."""
        if not self._fill(8):
            return None
        size, kind = struct.unpack_from('!2I', self.buffer)
        if not 8 <= size <= MAX_BLOCK:
            raise ValueError('block size')
        if not self._fill(size):
            return None
        payload = bytes(self.buffer[8:size]); del self.buffer[:size]
        return kind, payload

    def get_next(self, out_size):
        if type(out_size) is not int or out_size < 0:
            raise config.InputPolicyError('Output buffer size required.')
        if self.state == FINISHED:
            return NEXT_FINISH, b''
        if self.state != STARTED:
            return NEXT_FAILED, b''
        if self.pending is None:
            try:
                block = self._block()
            except (OSError, EOFError, ValueError, InvalidState):
                self._move(FAILED); return NEXT_FAILED, b''
            if block is None:
                self.waits += 1
                if self.waits > self.max_waits:
                    self._move(FAILED); return NEXT_FAILED, b''
                return NEXT_NEED_WAIT, b''
            self.waits = 0
            kind, payload = block
            d = self.descriptor
            if kind == d.begin_kind and not payload and not self.begun:
                self.begun = True
                return self.get_next(out_size)
            if kind == d.end_kind and not payload and self.begun:
                self._move(FINISHED); return NEXT_FINISH, b''
            if kind != d.data_kind or not self.begun:
                self._move(FAILED); return NEXT_FAILED, b''
            self.items += 1; self.bytes += 8 + len(payload)
            if self.items > d.max_items or self.bytes > d.max_bytes:
                self._move(FAILED); return NEXT_FAILED, b''
            self.pending = payload
        if len(self.pending) > out_size:
            raise BufferTooSmall('Item of %d bytes does not fit in %d.' % (len(self.pending), out_size))
        payload, self.pending = self.pending, None
        return NEXT_SUCCESS, payload

    # -- send
    def send(self, data):
        d = self.descriptor
        if d.send_kind is None:
            raise InvalidState('This long connection accepts no data.')
        if self.state != STARTED:
            raise InvalidState('Long connection not started.')
        if type(data) is not bytes or len(data) > d.max_input:
            raise config.InputPolicyError('Send data outside the policy.')
        try:
            self._wire.send(struct.pack('!2I', 8 + len(data), d.send_kind) + data)
        except Exception:
            # The bytes may have left: never resend, the handle is failed.
            self._move(FAILED); raise

    def state_code(self):
        return {STARTED: STATE_PROCESSING, FINISHED: STATE_SUCCESS}.get(self.state, STATE_FAILED)

    def stop(self):
        if self.state != STOPPED:
            self._move(STOPPED)


def _entry(descriptor):
    return config.Entry(0, descriptor.name, 'LONG', descriptor.wire_start, descriptor.family, config.TAIL_NONE,
                        evidence=descriptor.evidence)


_handles = {}
_lock = threading.Lock()
_next = [0]


def _register(remote):
    with _lock:
        if len(_handles) >= MAX_HANDLES:
            raise RemoteConfigError('Too many open long connections.')
        _next[0] += 1; _handles[_next[0]] = remote
        return _next[0]


def _handle(handle):
    with _lock:
        remote = _handles.get(handle) if type(handle) is int else None
    if remote is None:
        raise InvalidHandle('Unknown long-connection handle.')
    return remote


def open_long_connection(session, descriptor, in_buffer=b'', *, ack_timeout=config.DEFAULT_ACK_TIMEOUT,
                         poll=DEFAULT_POLL, max_waits=MAX_WAITS, _allow_write=False):
    """Open one long connection for an explicit descriptor. Returns a handle (int).

    A failed start (negative or unmeasured ACK) still returns a handle in the
    failed state, so GetRemoteConfigState reports it; it is never restarted.
    """
    if not isinstance(descriptor, LongConnection):
        raise TypeError('LongConnection descriptor required.')
    if (descriptor.start_writes or descriptor.send_kind is not None) and _allow_write is not True:
        raise config.WriteBlocked('This long connection writes: _allow_write=True required.')
    if type(in_buffer) is not bytes or len(in_buffer) > descriptor.max_input:
        raise config.InputPolicyError('Start input outside the policy.')
    if type(ack_timeout) not in (int, float) or not 0 < ack_timeout <= config.MAX_ACK_TIMEOUT:
        raise config.InputPolicyError('ACK timeout outside 0..30 s.')
    remote = RemoteConfig(session, descriptor, poll=poll, max_waits=max_waits)
    handle = _register(remote)
    try:
        with remote.lock:
            remote.start(in_buffer, ack_timeout)
    except Exception:
        with _lock:
            _handles.pop(handle, None)
        remote._close()
        raise
    return handle


def start_remote_config(session, sdk_command, in_buffer=b'', **options):
    """NET_DVR_StartRemoteConfig: only SDK commands with a measured descriptor."""
    descriptor = LONG_CONNECTIONS.get(sdk_command) if type(sdk_command) is int else None
    if descriptor is None:
        raise config.UnknownCommand('No measured long-connection form for this SDK command: refused.')
    return open_long_connection(session, descriptor, in_buffer, **options)


def get_next_remote_config(handle, out_size):
    """NET_DVR_GetNextRemoteConfig: (status 1000..1003, item bytes)."""
    remote = _handle(handle)
    with remote.lock:
        return remote.get_next(out_size)


def send_remote_config(handle, data, *, _allow_write=False):
    """NET_DVR_SendRemoteConfig: one data block, never resent."""
    if _allow_write is not True:
        raise config.WriteBlocked('SendRemoteConfig is blocked.')
    remote = _handle(handle)
    with remote.lock:
        remote.send(data)
    return True


def send_with_recv_remote_config(handle, data, out_size, *, _allow_write=False):
    """NET_DVR_SendWithRecvRemoteConfig: one block out, then one GetNext step."""
    if _allow_write is not True:
        raise config.WriteBlocked('SendWithRecvRemoteConfig is blocked.')
    remote = _handle(handle)
    with remote.lock:
        remote.send(data)
        return remote.get_next(out_size)


def get_remote_config_state(handle):
    """NET_DVR_GetRemoteConfigState: 1000 success, 1001 processing, 1002 failed."""
    remote = _handle(handle)
    with remote.lock:
        return remote.state_code()


def stop_remote_config(handle):
    """NET_DVR_StopRemoteConfig: close the connection and release the handle."""
    with _lock:
        remote = _handles.pop(handle, None) if type(handle) is int else None
    if remote is None:
        raise InvalidHandle('Unknown long-connection handle.')
    with remote.lock:
        remote.stop()
    return True


def close_long_cfg_handle(handle):
    """NET_DVR_CloseLongCfgHandle: same release as StopRemoteConfig in this model.

    The SDK documents it for other long handles (RAID scan, GPS...); those
    functions are not implemented here, so only this module's handles exist.
    """
    return stop_remote_config(handle)


def open_handles():
    with _lock:
        return len(_handles)
