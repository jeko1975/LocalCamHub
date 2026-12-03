# SPDX-License-Identifier: Apache-2.0
"""Command auth word of the SDK's ``...0101`` login form; no vendor SDK or vendor code.

The MAC mask term is adapted from RenierM26/pyEzvizApi, pyezvizapi/hcnetsdk.py,
revision 06d7783509da10ced86cd04c1ae842a996b08070 (Apache-2.0,
``_hcnetsdk_command_port_auth_mask``). The four-round transform is the one already in
``camera_native_auth`` (revision 605e5bad of the same file). See
third_party/pyezvizapi/NOTICE and LICENSE for attribution and terms.

Everything else here was measured black-box on the loopback bench (2026-11-27,
HCNetSDK V6.1.9.4, synthetic login values, no camera, no disassembly): with its own
``...0101`` login the SDK sends, for every control request,

    auth = fold(AES4(seed + 2 * command + mask(session, mac), challenge[:16]))
           + base + elapsed                                   (mod 2**32)

* ``mac`` is the 6-byte client MAC the SDK also writes in the login prefix and in
  header bytes 24:30 of every request;
* ``base`` is the second header word of the FIRST login reply (the word before the
  0x01000063 status); the second reply's header words do not enter the word;
* ``elapsed`` is whole seconds of the Windows tick counter (GetTickCount64 // 1000)
  since the second login reply, so the word grows by one per tick-second;
* ``seed`` is 0 after every login and becomes the second header word of each 16-byte
  status-1 reply to TestDVRAlive (0x10200); replies to GET/SET requests, bodies and
  other statuses leave it unchanged; the session id is not added (it only enters the mask).

Matched with zero residual over 3 challenges, 14 session ids, 7 command words of both
control families, alive-reply words 0..0x80000000, timings 0-8 s and base values
including wrap-around.
"""

from localcamhub_app.cameras.hikvision.camera_native_auth import _hcnetsdk_command_port_four_round_aes

MAC_LENGTH = 6


def auth_mask(session_word, mac):
    """pyEzvizApi's mask term: sum of mac[i] AND the session byte at a 5-bit stride."""
    if len(mac) != MAC_LENGTH:
        raise ValueError('Invalid device authentication context')
    return sum(mac[index] & ((session_word >> (5 * index)) & 0xFF) for index in range(MAC_LENGTH))


def sdk_auth_word(session_id, command, key, mac, base, elapsed, seed=0):
    """Auth word of one control request in the ``...0101`` session form (see module docstring)."""
    if len(session_id) != 4 or len(key) < 16 or int(elapsed) < 0:
        raise ValueError('Invalid device authentication context')
    session_word = int.from_bytes(session_id, 'big')
    word = (int(seed) + 2 * int(command) + auth_mask(session_word, mac)) & 0xFFFFFFFF
    transformed = _hcnetsdk_command_port_four_round_aes(word.to_bytes(4, 'little') + b'\0' * 12, key[:16])
    folded = bytes(transformed[i] ^ transformed[i + 4] ^ transformed[i + 8] ^ transformed[i + 12] for i in range(4))
    return (int.from_bytes(folded, 'little') + int(base) + int(elapsed)) & 0xFFFFFFFF
