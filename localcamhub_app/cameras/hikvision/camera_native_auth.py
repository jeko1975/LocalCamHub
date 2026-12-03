# SPDX-License-Identifier: Apache-2.0
"""Device command authentication; no vendor SDK or vendor code.

AES helpers adapted from RenierM26/pyEzvizApi, hcnetsdk.py, revision
605e5bad78b073984cf466b9f2ca6d9e5beb7ba8 (Apache-2.0).
Changes: narrow standalone module, generic validation errors, no SDK/media APIs.
2026-11-27: ``timed_addend``/``word_elapsed`` re-implement the rule "addend = session id +
seconds since login" of pyEzvizApi streaming/local/hcnetsdk/protocol_types/framing.py
(``addend_delta``) at revision 57be4a4 (no code copied; checked against the SDK on the bench).
See third_party/pyezvizapi/NOTICE and LICENSE for attribution and terms.
"""

_AES_SBOX = bytes.fromhex(
    "637c777bf26b6fc53001672bfed7ab76ca82c97dfa5947f0add4a2af9ca472c0"
    "b7fd9326363ff7cc34a5e5f171d8311504c723c31896059a071280e2eb27b275"
    "09832c1a1b6e5aa0523bd6b329e32f8453d100ed20fcb15b6acbbe394a4c58cf"
    "d0efaafb434d338545f9027f503c9fa851a3408f929d38f5bcb6da2110fff3d2"
    "cd0c13ec5f974417c4a77e3d645d197360814fdc222a908846eeb814de5e0bdb"
    "e0323a0a4906245cc2d3ac629195e479e7c8376d8dd54ea96c56f4ea657aae08"
    "ba78252e1ca6b4c6e8dd741f4bbd8b8a703eb5664803f60e613557b986c11d9e"
    "e1f8981169d98e949b1e87e9ce5528df8ca1890dbfe6426841992d0fb054bb16"
)
_AES_RCON = (1, 2, 4, 8)
HCNETSDK_COMMAND_PORT_AUTH_KEY_LENGTH = 16

def _hcnetsdk_command_port_four_round_aes(block: bytes, key: bytes) -> bytes:
    """Encrypt one 16-byte block with the SDK's four-round AES-128 variant."""
    if len(block) != 16:
        raise ValueError("HCNetSDK command-port auth block must be 16 bytes")
    if len(key) != HCNETSDK_COMMAND_PORT_AUTH_KEY_LENGTH:
        raise ValueError("HCNetSDK command-port auth key must be 16 bytes")

    round_keys = _hcnetsdk_aes128_round_keys(key, rounds=4)
    state = _hcnetsdk_aes_add_round_key(block, round_keys[0])
    for round_index in range(1, 4):
        state = _hcnetsdk_aes_sub_bytes(state)
        state = _hcnetsdk_aes_shift_rows(state)
        state = _hcnetsdk_aes_mix_columns(state)
        state = _hcnetsdk_aes_add_round_key(state, round_keys[round_index])
    state = _hcnetsdk_aes_sub_bytes(state)
    state = _hcnetsdk_aes_shift_rows(state)
    return _hcnetsdk_aes_add_round_key(state, round_keys[4])

def _hcnetsdk_aes128_round_keys(key: bytes, *, rounds: int) -> tuple[bytes, ...]:
    """Return AES-128 round keys, truncated to the native command-auth rounds."""
    words = [list(key[index : index + 4]) for index in range(0, 16, 4)]
    while len(words) < 4 * (rounds + 1):
        word = words[-1][:]
        if len(words) % 4 == 0:
            word = word[1:] + word[:1]
            word = [_AES_SBOX[item] for item in word]
            word[0] ^= _AES_RCON[(len(words) // 4) - 1]
        words.append([left ^ right for left, right in zip(words[-4], word, strict=True)])
    expanded = bytes(item for word in words for item in word)
    return tuple(
        expanded[index : index + 16]
        for index in range(0, 16 * (rounds + 1), 16)
    )

def _hcnetsdk_aes_add_round_key(state: bytes, round_key: bytes) -> bytes:
    return bytes(left ^ right for left, right in zip(state, round_key, strict=True))

def _hcnetsdk_aes_sub_bytes(state: bytes) -> bytes:
    return bytes(_AES_SBOX[item] for item in state)

def _hcnetsdk_aes_shift_rows(state: bytes) -> bytes:
    return bytes(
        (
            state[0],
            state[5],
            state[10],
            state[15],
            state[4],
            state[9],
            state[14],
            state[3],
            state[8],
            state[13],
            state[2],
            state[7],
            state[12],
            state[1],
            state[6],
            state[11],
        )
    )

def _hcnetsdk_aes_xtime(value: int) -> int:
    shifted = value << 1
    if value & 0x80:
        shifted ^= 0x1B
    return shifted & 0xFF

def _hcnetsdk_aes_mix_columns(state: bytes) -> bytes:
    mixed = bytearray()
    for column_index in range(0, 16, 4):
        column = state[column_index : column_index + 4]
        doubled = [_hcnetsdk_aes_xtime(item) for item in column]
        mixed.extend(
            (
                doubled[0] ^ column[3] ^ column[2] ^ doubled[1] ^ column[1],
                doubled[1] ^ column[0] ^ column[3] ^ doubled[2] ^ column[2],
                doubled[2] ^ column[1] ^ column[0] ^ doubled[3] ^ column[3],
                doubled[3] ^ column[2] ^ column[1] ^ doubled[0] ^ column[0],
            )
        )
    return bytes(mixed)

def auth_word(session_id, seed, command, key, addend=None):
    """Protocol-mandated four-round transform, not a password-storage primitive."""
    if len(session_id) != 4 or len(key) < 16:
        raise ValueError('Invalid device authentication context')
    word=(int(seed)+2*int(command)) & 0xffffffff
    transformed=_hcnetsdk_command_port_four_round_aes(word.to_bytes(4,'little')+b'\0'*12,key[:16])
    folded=bytes(transformed[i]^transformed[i+4]^transformed[i+8]^transformed[i+12] for i in range(4))
    return (int.from_bytes(folded,'little')+(int.from_bytes(session_id,'big') if addend is None else addend)) & 0xffffffff

def timed_addend(session_id, elapsed):
    """Addend of the timed word: session id + whole seconds since the second login reply.

    Same rule as pyEzvizApi's command templates (framing.py, ``addend_delta``, revision
    57be4a4): the camera checks the word against its own clock, so a word frozen at login
    is refused (status 151) once the camera's tolerance has passed."""
    if len(session_id) != 4 or int(elapsed) < 0:
        raise ValueError('Invalid device authentication context')
    return (int.from_bytes(session_id, 'big') + int(elapsed)) & 0xffffffff

def word_elapsed(auth, session_id, seed, command, key):
    """Seconds encoded in a received auth word (mod 2**32): what a device - or a test fake -
    compares with its own clock. 0 is the frozen word of the October native build."""
    return (int(auth) - auth_word(session_id, seed, command, key, 0) - int.from_bytes(session_id, 'big')) & 0xffffffff
