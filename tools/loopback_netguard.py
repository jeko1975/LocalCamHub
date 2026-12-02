# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Loopback-only network guard for bench captures that make the SDK open its own sockets.

NOT part of the runtime package and never imported by it. Windows only. ``install()``
overwrites the first 12 bytes of these Windows exports in the current process with a jump
to a Python callback (the SDK DLL itself is neither read nor patched):

* ws2_32: socket, WSASocketA/W, bind, connect, WSAConnect, sendto, WSASendTo, getaddrinfo,
  GetAddrInfoW, GetAddrInfoExA/W, gethostbyname, WSAConnectByNameA/W;
* dnsapi: DnsQuery_A/W/UTF8, DnsQueryEx; winhttp: WinHttpOpen, WinHttpConnect;
  wininet: InternetOpenA/W.

Every call is recorded in ``CALLS``. Nothing leaves the machine:

* ``connect``/``sendto`` pass only towards 127.0.0.1 (``REDIRECT`` may move a loopback port
  to another loopback port, e.g. the SDK's fixed HTTP port 80 to a bench listener); every
  other destination, IPv6 included, fails with WSAENETUNREACH;
* ``bind`` puts every IPv4 socket on 127.0.0.1 (the requested port kept; the requested address
  recorded) and refuses IPv6 binds, so listeners the SDK opens are not reachable from the LAN;
* name lookups never reach DNS: the literal 127.0.0.1 passes, any other name either fails
  (WSAHOST_NOT_FOUND) or, with ``FAKE_DNS`` set, is answered as 127.0.0.1 locally;
* WSAConnect, WSASendTo, the Ex lookups, DnsQuery*, WinHTTP and WinINet always fail.

A real export is called by restoring its bytes for the duration of the call under a lock
(``_real``): bench processes only, one SDK call at a time.
"""
from __future__ import annotations
import ctypes as C
import struct
import sys
import threading

CALLS = []
REDIRECT = {}      # loopback port -> loopback port
FAKE_DNS = {'on': False}
_LOCK = threading.RLock()
_ORIGINAL = {}
_KEEP = []
_INSTALLED = []
U64, I32, U32, VP = C.c_uint64, C.c_int32, C.c_uint32, C.c_void_p
LOOPBACK = '127.0.0.1'


def _record(*item):
    with _LOCK:
        CALLS.append(item)


def _ansi(pointer):
    return C.string_at(pointer)[:200] if pointer else None


def _wide(pointer):
    return C.wstring_at(pointer)[:200] if pointer else None


def _ipv4(pointer, size):
    """(host, port) of an AF_INET sockaddr, else None."""
    if not pointer or size < 8:
        return None
    raw = C.string_at(pointer, 8)
    if struct.unpack_from('<H', raw)[0] != 2:
        return None
    return '%d.%d.%d.%d' % tuple(raw[4:8]), struct.unpack_from('!H', raw, 2)[0]


def _jump(target):
    return bytes([0x48, 0xB8]) + struct.pack('<Q', target) + bytes([0xFF, 0xE0])  # mov rax, imm64; jmp rax


def _write(address, code):
    kernel = C.WinDLL('kernel32', use_last_error=True)
    kernel.VirtualProtect.argtypes = [VP, C.c_size_t, U32, C.POINTER(U32)]
    kernel.FlushInstructionCache.argtypes = [VP, VP, C.c_size_t]
    kernel.GetCurrentProcess.restype = VP
    old = U32()
    if not kernel.VirtualProtect(address, len(code), 0x40, C.byref(old)):
        raise OSError('VirtualProtect failed (%d)' % C.get_last_error())
    C.memmove(address, code, len(code))
    kernel.VirtualProtect(address, len(code), old.value, C.byref(old))
    kernel.FlushInstructionCache(kernel.GetCurrentProcess(), address, len(code))


def _real(name, *args):
    address, original, patch, restype, argtypes = _ORIGINAL[name]
    with _LOCK:
        _write(address, original)
        try:
            return C.WINFUNCTYPE(restype, *argtypes)(address)(*args)
        finally:
            _write(address, patch)


def _wsa_error(code):
    C.WinDLL('ws2_32').WSASetLastError(code)


def _socket(name, *args):
    _record(name, *args[:3])
    return _real(name, *args)


def _connect(sock, pointer, size):
    target = _ipv4(pointer, size); _record('connect', target)
    if target and target[0] == LOOPBACK:
        port = REDIRECT.get(target[1], target[1])
        moved = C.create_string_buffer(C.string_at(pointer, size), size); struct.pack_into('!H', moved, 2, port); _KEEP.append(moved)
        return _real('connect', sock, C.addressof(moved), size)
    _wsa_error(10051); return -1


def _bind(sock, pointer, size):
    target = _ipv4(pointer, size); _record('bind', target)
    if target is None:
        _wsa_error(10049); return -1
    moved = C.create_string_buffer(C.string_at(pointer, size), size); moved[4:8] = bytes([127, 0, 0, 1]); _KEEP.append(moved)
    return _real('bind', sock, C.addressof(moved), size)


def _sendto(sock, data, size, flags, pointer, length):
    target = _ipv4(pointer, length); _record('sendto', target, C.string_at(data, min(size, 4096)) if data else b'')
    if target and target[0] == LOOPBACK:
        moved = C.create_string_buffer(C.string_at(pointer, length), length)
        struct.pack_into('!H', moved, 2, REDIRECT.get(target[1], target[1])); _KEEP.append(moved)
        return _real('sendto', sock, data, size, flags, C.addressof(moved), length)
    _wsa_error(10051); return -1


def _lookup(name, host, *args):
    _record(name, host)
    if host in (LOOPBACK, LOOPBACK.encode()) or FAKE_DNS['on']:
        literal = C.create_string_buffer(LOOPBACK.encode()) if name == 'getaddrinfo' else C.create_unicode_buffer(LOOPBACK)
        _KEEP.append(literal)
        return _real(name, C.addressof(literal), *args[1:])
    return 11001


def _refuse(name, value, *detail):
    _record(name, *detail)
    return value


HOOKS = [
    ('ws2_32', 'socket', U64, [I32, I32, I32], lambda a, b, c: _socket('socket', a, b, c)),
    ('ws2_32', 'WSASocketA', U64, [I32, I32, I32, VP, U32, U32], lambda *a: _socket('WSASocketA', *a)),
    ('ws2_32', 'WSASocketW', U64, [I32, I32, I32, VP, U32, U32], lambda *a: _socket('WSASocketW', *a)),
    ('ws2_32', 'bind', I32, [U64, VP, I32], _bind),
    ('ws2_32', 'connect', I32, [U64, VP, I32], _connect),
    ('ws2_32', 'WSAConnect', I32, [U64, VP, I32, VP, VP, VP, VP], lambda s, p, n, *r: (_wsa_error(10051), _refuse('WSAConnect', -1, _ipv4(p, n)))[1]),
    ('ws2_32', 'sendto', I32, [U64, VP, I32, I32, VP, I32], _sendto),
    ('ws2_32', 'WSASendTo', I32, [U64, VP, U32, VP, U32, VP, I32, VP, VP], lambda *a: (_wsa_error(10051), _refuse('WSASendTo', -1, _ipv4(a[5], a[6])))[1]),
    ('ws2_32', 'getaddrinfo', I32, [VP, VP, VP, VP], lambda n, s, h, r: _lookup('getaddrinfo', _ansi(n), n, s, h, r)),
    ('ws2_32', 'GetAddrInfoW', I32, [VP, VP, VP, VP], lambda n, s, h, r: _lookup('GetAddrInfoW', _wide(n), n, s, h, r)),
    ('ws2_32', 'GetAddrInfoExW', I32, [VP, VP, U32, VP, VP, VP, VP, VP, VP, VP], lambda n, *r: _refuse('GetAddrInfoExW', 11001, _wide(n))),
    ('ws2_32', 'GetAddrInfoExA', I32, [VP, VP, U32, VP, VP, VP, VP, VP, VP, VP], lambda n, *r: _refuse('GetAddrInfoExA', 11001, _ansi(n))),
    ('ws2_32', 'gethostbyname', VP, [VP], lambda n: (_wsa_error(11001), _refuse('gethostbyname', None, _ansi(n)))[1]),
    ('ws2_32', 'WSAConnectByNameA', I32, [U64, VP, VP, VP, VP, VP, VP, VP, VP], lambda s, n, *r: _refuse('WSAConnectByNameA', 0, _ansi(n))),
    ('ws2_32', 'WSAConnectByNameW', I32, [U64, VP, VP, VP, VP, VP, VP, VP, VP], lambda s, n, *r: _refuse('WSAConnectByNameW', 0, _wide(n))),
    ('dnsapi', 'DnsQuery_A', I32, [VP, U32, U32, VP, VP, VP], lambda n, *r: _refuse('DnsQuery_A', 9003, _ansi(n))),
    ('dnsapi', 'DnsQuery_W', I32, [VP, U32, U32, VP, VP, VP], lambda n, *r: _refuse('DnsQuery_W', 9003, _wide(n))),
    ('dnsapi', 'DnsQuery_UTF8', I32, [VP, U32, U32, VP, VP, VP], lambda n, *r: _refuse('DnsQuery_UTF8', 9003, _ansi(n))),
    ('dnsapi', 'DnsQueryEx', I32, [VP, VP, VP], lambda *r: _refuse('DnsQueryEx', 9003)),
    ('winhttp', 'WinHttpOpen', VP, [VP, U32, VP, VP, U32], lambda *r: _refuse('WinHttpOpen', None)),
    ('winhttp', 'WinHttpConnect', VP, [VP, VP, U32, U32], lambda h, n, *r: _refuse('WinHttpConnect', None, _wide(n))),
    ('wininet', 'InternetOpenA', VP, [VP, U32, VP, VP, U32], lambda *r: _refuse('InternetOpenA', None)),
    ('wininet', 'InternetOpenW', VP, [VP, U32, VP, VP, U32], lambda *r: _refuse('InternetOpenW', None)),
]


def install():
    """Hook every export above (once per process); returns the hooked names."""
    if sys.platform != 'win32':
        raise SystemExit('loopback_netguard is Windows only.')
    if _INSTALLED:
        return list(_INSTALLED)
    kernel = C.WinDLL('kernel32')
    kernel.GetProcAddress.argtypes = [VP, C.c_char_p]; kernel.GetProcAddress.restype = VP
    for library, name, restype, argtypes, function in HOOKS:
        module = C.WinDLL(library)
        address = kernel.GetProcAddress(module._handle, name.encode())
        if not address:
            continue
        callback = C.WINFUNCTYPE(restype, *argtypes)(function); _KEEP.append((module, callback))
        patch = _jump(C.cast(callback, VP).value)
        _ORIGINAL[name] = (address, C.string_at(address, len(patch)), patch, restype, argtypes)
        _write(address, patch)
        _INSTALLED.append(name)
    selftest()
    return list(_INSTALLED)


def selftest():
    """'localhost' must not resolve and 127.0.0.2 must not be reachable through the hooks. Both
    probes stay on this machine even if a hook were missing (local name, loopback address)."""
    import socket
    before = len(CALLS); saved = FAKE_DNS['on']; FAKE_DNS['on'] = False
    try:
        try:
            socket.getaddrinfo('localhost', 80); looked_up = True
        except OSError:
            looked_up = False
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM); probe.settimeout(2)
        try:
            probe.connect(('127.0.0.2', 9)); connected = True
        except OSError:
            connected = False
        finally:
            probe.close()
    finally:
        FAKE_DNS['on'] = saved
    seen = CALLS[before:]; del CALLS[before:]
    if looked_up or connected or ('connect', ('127.0.0.2', 9)) not in seen or ('getaddrinfo', b'localhost') not in seen:
        raise SystemExit('loopback_netguard self-test failed: refusing to run the capture.')
