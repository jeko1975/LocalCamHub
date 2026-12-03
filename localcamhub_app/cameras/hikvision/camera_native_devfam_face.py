# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native face / snapshot database and block-list functions (family face_db).

Thin named wrappers over camera_native_devfam (wire forms measured from the original SDK
on the loopback bench, camera_native_devfam_layouts). Structures go in and come out as
the SDK's own structure bytes. Picture payloads referenced by pointer fields are not
serialized: those fields must be zero (the measured form), anything else is refused
before sending - except DetectImage (detect_image) and the three picture reads
(picture_read), whose pictures are measured and passed as bytes. No face-capable device exists to verify any of this physically.

Access: searches and reads need nothing; adding or updating records needs
``_allow_write=True``; deleting databases, records or block-list entries needs
``_allow_destructive=True``.
"""
import struct
import threading

from localcamhub_app.cameras.hikvision import camera_native_devfam as devfam

SEARCHES = ('NET_DVR_FindDataBase', 'NET_DVR_InquireSnapDBRecord', 'NET_DVR_SearchSnapDB', 'NET_DVR_InquireFaceDBRecord',
            'NET_DVR_SearchFaceDB', 'NET_DVR_FindSnapPicture', 'NET_DVR_AdvanceFindSnapPicture', 'NET_DVR_FindBlockList')
READS = ()  # DetectImage: detect_image(); FindMatchPicture, GetFaceMatchPic, GetBlockListPicture: picture_read()
WRITES = ('NET_DVR_AddDataBase', 'NET_DVR_UpdateDataBase', 'NET_DVR_AddFaceDBRecord', 'NET_DVR_FastAddFaceDBRecord',
          'NET_DVR_UpdateFaceDBRecord', 'NET_DVR_AddBlockList', 'NET_DVR_FastAddBlockList', 'NET_DVR_UpdateBlockList')
DELETES = ('NET_DVR_DeleteDataBase', 'NET_DVR_DeleteSnapDBRecord', 'NET_DVR_DeleteFaceDBRecord', 'NET_DVR_DelBlockList')


def search(device, name, structure=None, **values):
    """Open the search and return the decoded result entries (FindNext equivalents)."""
    if name not in SEARCHES:
        raise ValueError('Ricerca sconosciuta.')
    return devfam.search(device, name, values, structure)


def open_search(device, name, structure=None, **values):
    """Only the open request and its ACK (for searches whose results are not measured)."""
    if name not in SEARCHES:
        raise ValueError('Ricerca sconosciuta.')
    return devfam.call(device, name, values, structure)


def search_progress_state(blocks, closed=False):
    """Progress the SDK reports after these device blocks ((kind, payload) in order).

    Measured on the loopback bench (tools/rest_functions_sdk_capture.py section 'db_progress',
    test_rest_functions_sdk_fixtures.json): 0 after the open; a kind-2 block sets the
    progress to its first BE32 word, unclamped (150 and 0xFFFFFFFF are reported as such,
    extra bytes ignored, a kind-2 block without a word ignored); a kind-1 block sets 100 and
    nothing changes it afterwards; kinds 0, 3, 4, 5 are ignored; the device closing the
    connection before kind 1 gives 400.
    """
    progress = 0
    for kind, payload in blocks:
        if kind == 1:
            return 100
        if kind == 2 and len(payload) >= 4:
            progress = struct.unpack_from('!I', payload)[0]
    return 400 if closed else progress


PROGRESS_FUNCTIONS = {'NET_DVR_InquireFaceDBRecord': 'NET_DVR_GetInquireFaceDBProgress', 'NET_DVR_SearchFaceDB': 'NET_DVR_GetSearchFaceDBProgress',
                      'NET_DVR_InquireSnapDBRecord': 'NET_DVR_GetInquireSnapDBProgress', 'NET_DVR_SearchSnapDB': 'NET_DVR_GetSearchSnapDBProgress'}
MAX_PROGRESS_BLOCK = 64 * 1024


class DbSearchClosed(devfam.DevfamError):
    pass


class DbSearch:
    """An open face / snapshot database inquiry or search with its progress.

    ``progress()`` plays NET_DVR_GetInquireFaceDBProgress / GetSearchFaceDBProgress /
    GetInquireSnapDBProgress / GetSearchSnapDBProgress (see ``search_progress_state``);
    ``stop()`` plays NET_DVR_StopSearchDB: the SDK resets the connection and returns TRUE,
    a second stop gives error 12 and the progress call on a stopped handle returns FALSE
    (error 0, 12 or 17 on the bench, depending on the other handles the SDK still holds). Blocks the SDK
    behaviour was not measured for (a size word below 8 or above 64 KiB) stop the reading
    and make ``progress()`` refuse instead of guessing. Results carried by other block kinds
    are not decoded (not measured).
    """
    def __init__(self, device, name, structure=None, *, idle=3600, **values):
        if name not in PROGRESS_FUNCTIONS:
            raise ValueError('Ricerca sconosciuta.')
        item = devfam.spec(name); devfam.guard(item, False, False)
        packet = devfam.request(device, name, dict(values), structure)
        self.name = name; self._blocks = []; self._closed = False; self._broken = False; self._stopped = False
        self._lock = threading.Lock(); self._opened = threading.Event(); self._error = None; self._wire = None
        self._thread = threading.Thread(target=self._run, args=(device, item, packet, idle), daemon=True)
        self._thread.start(); self._opened.wait(30)
        if self._error is not None:
            raise self._error
        if not self._opened.is_set():
            self.stop(); raise devfam.DevfamError('Nessuna risposta all\'apertura: verificare prima di riprovare.', outcome='uncertain')

    def _run(self, device, item, packet, idle):
        stage = 'connect'
        try:
            with device.wire(idle=idle) as wire:
                self._wire = wire
                stage = 'send'; wire.send(packet)
                stage = 'reply'; _family, status, _returned, body = wire.frame()
                if status != 1 or body:
                    error = devfam._status_error(item, status) if status != 1 else None
                    self._error = devfam.DevfamError('Ricerca rifiutata dal dispositivo (stato %d).' % status, outcome='acknowledged', sdk_error=error)
                    self._opened.set(); return
                stage = 'open'; self._opened.set()
                while True:
                    size, kind = struct.unpack('!2I', wire.read(8))
                    if not 8 <= size <= MAX_PROGRESS_BLOCK:
                        with self._lock:
                            self._broken = True
                        return
                    payload = wire.read(size - 8)
                    with self._lock:
                        self._blocks.append((kind, payload))
        except Exception:
            if stage == 'connect':
                self._error = devfam.CommandNotSent('Collegamento non riuscito: nessun comando inviato.')
            elif stage != 'open':
                self._error = devfam.DevfamError('Apertura interrotta: verificare prima di riprovare.', outcome='uncertain')
            with self._lock:
                self._closed = True
            self._opened.set()

    def progress(self):
        with self._lock:
            if self._stopped:  # the SDK returned FALSE with error 0, 12 or 17 (its handle table)
                raise DbSearchClosed('Ricerca gia\' chiusa.', outcome='acknowledged')
            if self._broken:
                raise devfam.NotMeasured('Blocco del dispositivo non misurato: avanzamento sconosciuto.')
            return search_progress_state(list(self._blocks), self._closed)

    def stop(self):
        with self._lock:
            if self._stopped:
                raise DbSearchClosed('Ricerca gia\' chiusa (errore SDK 12).', outcome='acknowledged', sdk_error=12)
            self._stopped = True
        if self._wire is not None:
            self._wire.abort()
        return True


# -- snapshot picture search results (NET_DVR_FindNextSnapPic) -------------------------------
# Measured on the loopback bench (section 'snap_picture' of tools/rest_functions_sdk_capture.py,
# 2026-11-30): after the FindSnapPicture / AdvanceFindSnapPicture open, block 27 carries a BE32
# count (zero only turns the final state into 1001) and 6196-byte records; a partial record is
# ignored, several blocks add up, each record is one FindNextSnapPic result (state 1000). Per
# result the SDK writes the nine BE32 words at 0..35 as little-endian DWORDs (picture ID, picture
# length, time, similarity) and copies min(length, 6144) bytes of the picture buffer at 52; bytes
# 36..51 and the rest of the buffer stay as the caller left them. No other byte of the record
# changes the copy (every header word set to 0, 1 and 0xFFFFFFFF). (The earlier "3100-byte
# entries" were half records; the "nothing written" came from a handle closed too early.)
SNAP_PICTURE_RECORD = 6196
SNAP_PICTURE_BUFFER = 6144
SNAP_PICTURE_SEARCHES = ('NET_DVR_FindSnapPicture', 'NET_DVR_AdvanceFindSnapPicture')


def snap_picture_view(record, caller=None):
    """One 6196-byte result record -> the 6196 bytes FindNextSnapPic leaves in the caller
    structure, which held ``caller`` before the call (default: zeroed)."""
    if type(record) not in (bytes, bytearray) or len(record) != SNAP_PICTURE_RECORD:
        raise ValueError('Record di ricerca foto non valido (6196 byte).')
    out = bytearray(SNAP_PICTURE_RECORD) if caller is None else bytearray(caller)
    if len(out) != SNAP_PICTURE_RECORD:
        raise ValueError('Struttura di destinazione non valida (6196 byte).')
    r = bytes(record)
    for k in range(0, 36, 4):
        out[k:k + 4] = r[k:k + 4][::-1]
    length = min(struct.unpack_from('!I', r, 4)[0], SNAP_PICTURE_BUFFER)
    out[52:52 + length] = r[52:52 + length]
    return bytes(out)


def snap_picture_records(blocks):
    """(kind, payload) blocks after the open ACK -> (result records, final FindNext state): every
    complete 6196-byte record of every block 27 (a partial one is ignored), then 1003, or 1001
    when no block 27 had a nonzero count (records are still delivered)."""
    records = []; counted = False
    for kind, payload in blocks:
        if kind != 27 or len(payload) < 4:
            continue
        counted = counted or struct.unpack_from('!I', payload)[0] != 0
        body = payload[4:]
        records += [body[k:k + SNAP_PICTURE_RECORD] for k in range(0, len(body) - SNAP_PICTURE_RECORD + 1, SNAP_PICTURE_RECORD)]
    return records, (devfam.FIND_NO_MORE if counted else devfam.FIND_NO_FILE)


def snap_picture_search(device, name, structure=None):
    """FindSnapPicture / AdvanceFindSnapPicture + FindNextSnapPic: every result as the SDK
    writes it into a zeroed structure (read only). Reply shape measured: positive ACK, block 25,
    blocks 27, block 26; anything else fails closed."""
    if name not in SNAP_PICTURE_SEARCHES:
        raise ValueError('Ricerca sconosciuta.')
    item = devfam.spec(name); devfam.guard(item, False, False)
    packet = devfam.request(device, name, {}, structure)
    blocks = []; total = 0
    try:
        with device.wire() as wire:
            wire.send(packet)
            _family, status, _returned, body = wire.frame()
            if status != 1 or body:
                error = devfam._status_error(item, status) if status != 1 else None
                raise devfam.DevfamError('Ricerca rifiutata dal dispositivo (stato %d).' % status, outcome='acknowledged', sdk_error=error)
            kind, payload = wire.block()
            if kind != 25 or payload:
                raise devfam.DevfamError('Elenco dei risultati non riconosciuto.', outcome='acknowledged')
            while True:
                kind, payload = wire.block(); total += 8 + len(payload)
                if total > devfam.MAX_SEARCH_BYTES:
                    raise devfam.DevfamError('Troppi risultati.', outcome='acknowledged')
                if kind == 26 and not payload:
                    break
                if kind != 27:
                    raise devfam.DevfamError('Elenco dei risultati non riconosciuto.', outcome='acknowledged')
                blocks.append((kind, payload))
    except devfam.native.NativeError:
        raise devfam.DevfamError('Ricerca non completata.', outcome='uncertain') from None
    records, final = snap_picture_records(blocks)
    return {'entries': [snap_picture_view(record) for record in records], 'final_state': final}


# -- NET_DVR_DetectImage / NET_DVR_DetectImage_V50 ------------------------------------------
# Measured on the loopback bench (section 'detect_image' of tools/rest_functions_sdk_capture.py,
# 2026-11-30), field by field. Request 0x115003, header bytes 30..31 zero, then a 144-byte tail
# (BE32 144 first) and the picture: the WORDs at 4 and 28 copied, two rectangles of four floats
# at 32 as BE16 thousandths with the PositionRule check, the DWORD at 64 as BE32 at 48, twenty
# floats at 68 as BE16 thousandths without a check (52..91), the DWORDs at 152 and 156 as BE32 at
# 92 and 96, the picture length (DWORD at 160) as BE32 at 100; the picture (pointer at 184, read
# for that length) follows the tail. No other byte of the 216-byte structure is read (the earlier
# "pointer at 160" was the length: a nonzero length with a NULL pointer at 184 crashes the SDK).
# A dwSize other than 216 gives error 17 with nothing sent. Reply: body with BE32 1112 first
# (another size word, or none -> error 6; the SDK reads past a body shorter than 1112 or than its
# pictures, which the native side refuses), 30 records of 36 bytes at 32 + 36 k, then the
# pictures of the records back to back (extra bytes ignored). The BE32 at 4 and 28 become the
# DWORDs at 4 and 28 of the result, each record a result record (DETECT_RESULT_LAYOUTS): picture
# length and a DWORD (BE32 -> DWORD), BE16 thousandths as floats, and the picture copied to the
# caller's buffer whose pointer is in the record; the other bytes are not written. DetectImage
# fills a 1712-byte result (records of 56, pointer at +48, record bytes 16..35 of the body
# unused); DetectImage_V50 a 2672-byte one (records of 88: eight floats, 4 bytes copied from +24, four
# more floats, pointer at +80). Status 0 / 2 / 13 / 23 -> SDK error 9 / 2 / 23 / 49.
DETECT_IMAGE_WIRE = 0x115003
DETECT_IMAGE_STRUCT = 216
DETECT_IMAGE_TAIL = 144
DETECT_IMAGE_MAX = 32 * 1024 ** 2  # the SDK sent pictures up to 32 MiB on the bench
DETECT_REPLY = 1112
DETECT_RECORDS = 30
DETECT_IMAGE_NAMES = ('NET_DVR_DetectImage', 'NET_DVR_DetectImage_V50')
# name -> (result size, record stride, picture pointer offset, fields (result offset, kind, body offset, count / length))
DETECT_RESULT_LAYOUTS = {
    'NET_DVR_DetectImage': (1712, 56, 48, ((0, 'dword', 0, 1), (4, 'dword', 4, 1), (8, 'floats', 8, 4))),
    'NET_DVR_DetectImage_V50': (2672, 88, 80, ((0, 'dword', 0, 1), (4, 'dword', 4, 1), (8, 'floats', 8, 8), (40, 'copy', 24, 4),
                                               (44, 'floats', 28, 4))),
}
DETECT_IMAGE_ERRORS = {0: 9, 2: 2, 13: 23, 23: 49}


def detect_image_wire(structure, image=b''):
    """(header bytes 30..31, tail with the picture) of DetectImage for this 216-byte structure;
    ``image`` is the picture the structure's pointer at 184 refers to (its length is the DWORD
    at 160)."""
    from localcamhub_app.cameras.hikvision import camera_native_devfam_vca as vca
    if type(structure) not in (bytes, bytearray) or len(structure) != DETECT_IMAGE_STRUCT:
        raise ValueError('Struttura DetectImage non valida (216 byte).')
    if type(image) not in (bytes, bytearray):
        raise ValueError('Immagine non valida.')
    s = bytes(structure)
    length = struct.unpack_from('<I', s, 160)[0]
    if length != len(image):
        raise ValueError('La lunghezza a 160 non corrisponde all\'immagine.')
    if length > DETECT_IMAGE_MAX:
        raise ValueError('Immagine oltre 32 MiB (non misurata).')
    if struct.unpack_from('<I', s, 0)[0] != DETECT_IMAGE_STRUCT:
        raise ValueError("dwSize diverso da 216: l'SDK rifiuta (errore 17) senza inviare.")
    tail = bytearray(DETECT_IMAGE_TAIL)
    struct.pack_into('!I', tail, 0, DETECT_IMAGE_TAIL)
    tail[4:6] = s[4:6]; tail[28:30] = s[28:30]
    tail[32:48] = vca._rectangles(struct.unpack_from('<8f', s, 32))
    struct.pack_into('!I', tail, 48, struct.unpack_from('<I', s, 64)[0])
    for k, value in enumerate(struct.unpack_from('<20f', s, 68)):
        struct.pack_into('!H', tail, 52 + 2 * k, vca._milli(value))
    struct.pack_into('!3I', tail, 92, *struct.unpack_from('<3I', s, 152))
    return b'\x00\x00', bytes(tail) + bytes(image)


def detect_image_result(body, caller=None, name='NET_DVR_DetectImage'):
    """Reply body -> (the result structure as the SDK leaves it, the pictures of the 30 records).
    ``caller`` is the result structure before the call (default zeroed; its picture pointers stay
    as they were). A body shorter than 1112 bytes or than its pictures is refused (the SDK reads
    past it)."""
    from localcamhub_app.cameras.hikvision import camera_native_devfam_vca as vca
    size, stride, _pointer, fields = DETECT_RESULT_LAYOUTS[name]
    if type(body) not in (bytes, bytearray) or len(body) < 4 or struct.unpack_from('!I', body)[0] != DETECT_REPLY:
        raise devfam.DevfamError('Risposta non riconosciuta (errore SDK 6).', outcome='acknowledged', sdk_error=6)
    if len(body) < DETECT_REPLY:
        raise devfam.DevfamError("Risposta piu' corta dei 1112 byte dichiarati.", outcome='acknowledged')
    out = bytearray(size) if caller is None else bytearray(caller)
    if len(out) != size:
        raise ValueError('Struttura di risultato non valida (%d byte).' % size)
    b = bytes(body)
    out[4:8] = b[4:8][::-1]; out[28:32] = b[28:32][::-1]
    pictures = []; at = DETECT_REPLY
    for k in range(DETECT_RECORDS):
        r, o = 32 + 36 * k, 32 + stride * k
        for target, kind, source, count in fields:
            if kind == 'dword':
                out[o + target:o + target + 4] = b[r + source:r + source + 4][::-1]
            elif kind == 'copy':
                out[o + target:o + target + count] = b[r + source:r + source + count]
            else:
                vca._milli_floats(out, o + target, b, r + source, count)
        length = struct.unpack_from('!I', b, r)[0]
        if len(b) - at < length:
            raise devfam.DevfamError("Immagini piu' corte delle lunghezze dichiarate.", outcome='acknowledged')
        pictures.append(b[at:at + length]); at += length
    return bytes(out), pictures


def detect_image(device, structure, image=b'', name='NET_DVR_DetectImage'):
    """DetectImage / DetectImage_V50 (same request and reply bytes, different result layouts):
    one request, never retried. Returns {'result': the result written into a zeroed structure (1712 bytes, V50 2672),
    'pictures': the 30 record pictures}. Read only: the device analyses the picture, nothing is
    stored."""
    if name not in DETECT_IMAGE_NAMES:
        raise ValueError('Funzione sconosciuta.')
    bytes30, tail = detect_image_wire(structure, image)
    packet = bytearray(device.command(DETECT_IMAGE_WIRE, tail))
    struct.pack_into('!I', packet, 4, devfam.FAMILY); packet[30:32] = bytes30
    try:
        _family, status, _returned, body = devfam._send_once(device, bytes(packet))
    except devfam.CommandUncertain:
        raise devfam.DevfamError('Analisi non completata.', outcome='uncertain') from None
    if status != 1:
        raise devfam.DevfamError('Analisi rifiutata dal dispositivo (stato %d).' % status, outcome='acknowledged',
                                 sdk_error=DETECT_IMAGE_ERRORS.get(status))
    result, pictures = detect_image_result(body, name=name)
    return {'result': result, 'pictures': pictures}


def read(device, name, structure=None, **values):
    if name not in READS:
        raise ValueError('Lettura sconosciuta.')
    return devfam.call(device, name, values, structure)


def write(device, name, structure=None, *, _allow_write=False, **values):
    if _allow_write is not True:
        raise devfam.OptInRequired('Scrittura: serve _allow_write=True esplicito.')
    if name not in WRITES:
        raise ValueError('Scrittura sconosciuta.')
    return devfam.call(device, name, values, structure, _allow_write=_allow_write)


def delete(device, name, structure=None, *, _allow_destructive=False, **values):
    if _allow_destructive is not True:
        raise devfam.OptInRequired('Operazione distruttiva: serve _allow_destructive=True esplicito.')
    if name not in DELETES:
        raise ValueError('Cancellazione sconosciuta.')
    return devfam.call(device, name, values, structure, _allow_destructive=_allow_destructive)


# -- FindMatchPicture / GetFaceMatchPic / GetBlockListPicture ---------------------------------
# Measured on the loopback bench (section 'face_pictures' of tools/rest_functions_sdk_capture.py,
# 2026-11-30). Requests: the forms learned and compared by tools/devfam_functions_sdk_capture.py
# (test_devfam_sdk_fixtures.json; 'c' writes a constant, 'w' copies input bytes). Replies: an ACK
# body of a fixed size whose first BE32 is that size (84 / 32 / 308), then the pictures back to
# back in the order of their length fields; the SDK writes a result structure and copies each
# picture into the caller's buffer whose pointer is in the result (found with a 1 MiB output and
# random body content; the earlier zero bodies never had the right size word).
#   FindMatchPicture: result 96 bytes, the BE32 at 4, 8, 12 and the picture length at 16 as
#     DWORDs at the same offsets, pointer at 88; another size word or an empty ACK -> error 6.
#   GetFaceMatchPic: result 48 bytes, 48 at 0, the two picture lengths (body 4 / 8) at 4 / 8,
#     pointers at 32 / 40; another size word or an empty ACK -> TRUE with both lengths 0.
#   GetBlockListPicture: result 512 bytes, 512 at 0, the BE32 at 4, then 10 records of 48 (body
#     records of 28 at 28 + 28 k): two picture lengths at +0 / +4, pointers at +32 / +40; another
#     size word or an empty ACK -> TRUE with every length 0.
# The other result bytes are not written. Status 0 / 2 / 13 / 23 -> SDK error 9 / 2 / 23 / 49. A
# body shorter than its fixed size or its pictures is refused natively (the SDK reads past it).
_PICTURE_REQUESTS = {
    'NET_DVR_FindMatchPicture': (0x115025, 'condition', 1024, {'segments': [(0, 6, 'c', 0, 1), (6, 4, 'w', 7, -1), (10, 4, 'w', 11, -1),
                                                                            (14, 4, 'w', 15, -1), (18, 64, 'c', 0, 1)], 'rules': [], 'out_size': 82}),
    'NET_DVR_GetFaceMatchPic': (0x11500d, 'condition', 36, {'segments': [(0, 5, 'c', 0, 1), (5, 1, 'c', 36, 1), (6, 4, 'w', 7, -1),
                                                                         (10, 4, 'w', 11, -1), (14, 4, 'w', 15, -1), (18, 20, 'c', 0, 1)],
                                                            'rules': [], 'out_size': 38}),
    'NET_DVR_GetBlockListPicture': (0x115005, 'channel', 4, {'segments': [(0, 2, 'c', 0, 1), (2, 4, 'w', 3, -1)], 'rules': [], 'out_size': 6}),
}
# name -> (fixed body size, result size, constant DWORD at 0 or None, DWORD copies (body offset, result offset),
#          length fields (body offset, result offset) in picture order, pointer offsets, wrong size word -> error 6)
PICTURE_RESULT_FORMS = {
    'NET_DVR_FindMatchPicture': (84, 96, None, ((4, 4), (8, 8), (12, 12)), ((16, 16),), (88,), True),
    'NET_DVR_GetFaceMatchPic': (32, 48, 48, (), ((4, 4), (8, 8)), (32, 40), False),
    'NET_DVR_GetBlockListPicture': (308, 512, 512, ((4, 4),), tuple(x for k in range(10) for x in ((28 + 28 * k, 32 + 48 * k), (32 + 28 * k, 36 + 48 * k))),
                                    tuple(x for k in range(10) for x in (64 + 48 * k, 72 + 48 * k)), False),
}
PICTURE_ERRORS = {0: 9, 2: 2, 13: 23, 23: 49}


def picture_request(name, condition=None, channel=None):
    """(header bytes 30..31, tail) of the request: ``condition`` bytes (FindMatchPicture 1024,
    GetFaceMatchPic 36 with dwSize 36) or ``channel`` (GetBlockListPicture)."""
    wire, kind, size, request = _PICTURE_REQUESTS[name]
    if kind == 'channel':
        if type(channel) is not int or not 0 <= channel <= 0xFFFFFFFF:
            raise ValueError('Canale non valido.')
        source = struct.pack('<I', channel)
    else:
        if type(condition) not in (bytes, bytearray) or len(condition) != size:
            raise ValueError('Condizione non valida (%d byte).' % size)
        if name == 'NET_DVR_GetFaceMatchPic' and struct.unpack_from('<I', condition)[0] != 36:
            raise devfam.NotMeasured('dwSize diverso da 36 (non misurato).')
        source = bytes(condition)
    out = devfam.build(request, source)
    return bytes(out[:2]), bytes(out[2:])


def picture_result(name, body, caller=None):
    """Reply body -> (the result structure as the SDK leaves it, the pictures in length-field
    order). ``caller`` is the result before the call (default zeroed; its pointers stay)."""
    size, result_size, constant, copies, lengths, _pointers, strict = PICTURE_RESULT_FORMS[name]
    out = bytearray(result_size) if caller is None else bytearray(caller)
    if len(out) != result_size:
        raise ValueError('Struttura di risultato non valida (%d byte).' % result_size)
    b = bytes(body)
    if len(b) < 4 or struct.unpack_from('!I', b)[0] != size:
        if strict:
            raise devfam.DevfamError('Risposta non riconosciuta (errore SDK 6).', outcome='acknowledged', sdk_error=6)
        if 0 < len(b) < 4:
            raise devfam.DevfamError('Risposta troppo corta (non misurata).', outcome='acknowledged')
        b = struct.pack('!I', size) + bytes(size - 4)  # measured: the SDK fills an empty result
    if len(b) < size:
        raise devfam.DevfamError("Risposta piu' corta della dimensione dichiarata.", outcome='acknowledged')
    if constant is not None:
        struct.pack_into('<I', out, 0, constant)
    for source, target in tuple(copies) + tuple(lengths):
        out[target:target + 4] = b[source:source + 4][::-1]
    pictures = []; at = size
    for source, _target in lengths:
        length = struct.unpack_from('!I', b, source)[0]
        if len(b) - at < length:
            raise devfam.DevfamError("Immagini piu' corte delle lunghezze dichiarate.", outcome='acknowledged')
        pictures.append(b[at:at + length]); at += length
    return bytes(out), pictures


def picture_read(device, name, condition=None, channel=None):
    """FindMatchPicture / GetFaceMatchPic / GetBlockListPicture: one request (read only), never
    retried. Returns {'result': the result written into a zeroed structure, 'pictures': [...]}."""
    if name not in _PICTURE_REQUESTS:
        raise ValueError('Funzione sconosciuta.')
    bytes30, tail = picture_request(name, condition, channel)
    packet = bytearray(device.command(_PICTURE_REQUESTS[name][0], tail))
    struct.pack_into('!I', packet, 4, devfam.FAMILY); packet[30:32] = bytes30
    try:
        _family, status, _returned, body = devfam._send_once(device, bytes(packet))
    except devfam.CommandUncertain:
        raise devfam.DevfamError('Lettura non completata.', outcome='uncertain') from None
    if status != 1:
        raise devfam.DevfamError('Richiesta rifiutata dal dispositivo (stato %d).' % status, outcome='acknowledged',
                                 sdk_error=PICTURE_ERRORS.get(status))
    result, pictures = picture_result(name, body)
    return {'result': result, 'pictures': pictures}


# -- face-match alarm search (NET_DVR_FindFaceMatchAlarm / FindNext / Close) --------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section
# 'face_match_alarm', 2026-11-30). The structure is (DWORD at 0, start NET_DVR_TIME at 4, end
# NET_DVR_TIME at 28); bytes from 52 on are not read. Both times are validated (year <= 65535,
# month 1..12, day valid for the month with Gregorian leap years, hour <= 24, minute and second
# <= 59) and the end must not precede the start (compared field by field); anything else -> 17
# with nothing sent - zero months / days were the earlier 17. Request 0x11500c: 0000, then the
# DWORD and the twelve time DWORDs as BE32, then 12 zero bytes. Results: ACK, blocks 27 (BE32
# count + 328-byte records whose first BE32 is 328) closed by block 26; block 25 and other kinds
# are skipped. Each record becomes a 488-byte result (face_match_view); a record whose size word
# is not 328 ends the search with 1004 / error 6. The final state is 1003, or 1001 when no block
# 27 had a nonzero count.
FACE_MATCH_WIRE = 0x11500c
FACE_MATCH_RECORD = 328
FACE_MATCH_RESULT = 488


def _leap(year):
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def face_match_time(value, name):
    if type(value) not in (tuple, list) or len(value) != 6 or any(type(v) is not int for v in value):
        raise ValueError('%s non valido: sei interi (anno, mese, giorno, ora, minuto, secondo).' % name)
    year, month, day, hour, minute, second = value
    if not (0 <= year <= 0xFFFF and 1 <= month <= 12 and 0 <= hour <= 24 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError('%s fuori intervallo (errore SDK 17).' % name)
    days = (31, 29 if _leap(year) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[month - 1]
    if not 1 <= day <= days:
        raise ValueError('%s: giorno non valido per il mese (errore SDK 17).' % name)
    return tuple(value)


def face_match_tail(word, start, end):
    """(bytes 30..31, tail) of the FindFaceMatchAlarm request, or ValueError where the SDK gives 17."""
    if type(word) is not int or not 0 <= word <= 0xFFFFFFFF:
        raise ValueError('DWORD iniziale non valida.')
    start, end = face_match_time(start, 'Inizio'), face_match_time(end, 'Fine')
    if end < start:
        raise ValueError('La fine precede l\'inizio (errore SDK 17).')
    return b'\x00\x00', struct.pack('!13I', word, *start, *end) + bytes(12)


def _ipv6_text(raw):
    """The SDK's IPv6 text (BSD / glibc inet_ntop form, measured): the first longest run of at
    least two zero words becomes '::'; when that run is words 0..5, or 0..4 with word 5 = ffff,
    the last 32 bits are written as dotted IPv4."""
    w = struct.unpack('!8H', raw)
    best = (0, 0); k = 0
    while k < 8:
        if w[k] == 0:
            j = k
            while j < 8 and w[j] == 0:
                j += 1
            if j - k >= 2 and j - k > best[1] - best[0]:
                best = (k, j)
            k = j
        else:
            k += 1
    if best == (0, 6) or (best == (0, 5) and w[5] == 0xFFFF):
        return '::' + ('ffff:' if best == (0, 5) else '') + '%d.%d.%d.%d' % tuple(raw[12:16])
    hexes = ['%x' % x for x in w]
    if best[1] > best[0]:
        return ':'.join(hexes[:best[0]]) + '::' + ':'.join(hexes[best[1]:])
    return ':'.join(hexes)


def face_match_view(record):
    """One 328-byte record -> the 488 bytes FindNextFaceMatchAlarm writes."""
    if type(record) not in (bytes, bytearray) or len(record) != FACE_MATCH_RECORD:
        raise ValueError('Record di confronto volti non valido (328 byte).')
    from localcamhub_app.cameras.hikvision import camera_native_devfam_vca as vca
    r = bytes(record); out = bytearray(FACE_MATCH_RESULT)
    struct.pack_into('<I', out, 0, FACE_MATCH_RESULT)
    struct.pack_into('<f', out, 4, vca._f32(struct.unpack_from('!H', r, 4)[0] / 1000.0))
    struct.pack_into('<3I', out, 8, *struct.unpack_from('!3I', r, 8))
    v4 = ('%d.%d.%d.%d' % tuple(r[23:19:-1])).encode('ascii'); out[20:20 + len(v4)] = v4
    v6 = _ipv6_text(r[24:40]).encode('ascii'); out[36:36 + len(v6)] = v6
    struct.pack_into('<H', out, 164, struct.unpack_from('!H', r, 44)[0])
    a, b = r[46], r[47]
    out[166] = a if a else (0 if b else 1)
    out[167] = b if b else (a if a else 1)
    struct.pack_into('<2I', out, 196, *struct.unpack_from('!2I', r, 72))
    out[204:206] = r[80:82]
    out[208:252] = r[84:128]
    struct.pack_into('<4H', out, 252, *struct.unpack_from('!4H', r, 128))
    out[264:296] = r[140:172]
    out[312] = r[176]
    out[328:360] = r[192:224]
    struct.pack_into('<I', out, 400, struct.unpack_from('!I', r, 244)[0])
    return bytes(out)


FACE_MATCH_ERRORS = {0: 9, 2: 2, 13: 23, 23: 49}


def face_match_records(blocks):
    """(kind, payload) blocks after the ACK -> (488-byte results, final FindNext state, SDK
    error): a block 27 with an L-byte body after its count yields max(1, L // 328) records
    (trailing bytes ignored); a record whose size word is not 328 stops with 1004 / 6."""
    results = []; counted = False
    for kind, payload in blocks:
        if kind != 27:
            continue
        if len(payload) < 4:
            raise devfam.DevfamError('Blocco dei risultati troppo corto (non misurato).', outcome='acknowledged')
        counted = counted or struct.unpack_from('!I', payload)[0] != 0
        body = payload[4:]
        if not body:
            continue
        if len(body) < FACE_MATCH_RECORD:
            raise devfam.DevfamError("Record piu' corto di 328 byte: l'SDK legge oltre il blocco, qui e' rifiutato.", outcome='acknowledged')
        for k in range(len(body) // FACE_MATCH_RECORD):
            record = body[FACE_MATCH_RECORD * k:FACE_MATCH_RECORD * (k + 1)]
            if struct.unpack_from('!I', record)[0] != FACE_MATCH_RECORD:
                return results, devfam.FIND_EXCEPTION, 6
            results.append(face_match_view(record))
    return results, (devfam.FIND_NO_MORE if counted else devfam.FIND_NO_FILE), None


def face_match_alarm_search(device, word, start, end):
    """FindFaceMatchAlarm + FindNextFaceMatchAlarm (read only, one request, never retried):
    {'entries': [488-byte results], 'final_state': 1003 / 1001 / 1004, 'sdk_error': 6 or None}."""
    bytes30, tail = face_match_tail(word, start, end)
    packet = bytearray(device.command(FACE_MATCH_WIRE, tail))
    struct.pack_into('!I', packet, 4, devfam.FAMILY); packet[30:32] = bytes30
    blocks = []; total = 0
    try:
        with device.wire() as wire:
            wire.send(bytes(packet))
            _family, status, _returned, body = wire.frame()
            if status != 1:
                raise devfam.DevfamError('Ricerca rifiutata dal dispositivo (stato %d).' % status, outcome='acknowledged',
                                         sdk_error=FACE_MATCH_ERRORS.get(status))
            if body:
                raise devfam.DevfamError("ACK con un corpo: l'SDK resta in attesa senza risultati, qui e' rifiutato.", outcome='acknowledged')
            while True:
                kind, payload = wire.block(); total += 8 + len(payload)
                if total > devfam.MAX_SEARCH_BYTES:
                    raise devfam.DevfamError('Troppi risultati.', outcome='acknowledged')
                if kind == 26:
                    break
                blocks.append((kind, payload))
    except devfam.native.NativeError:
        raise devfam.DevfamError('Ricerca non completata.', outcome='uncertain') from None
    entries, final, error = face_match_records(blocks)
    return {'entries': entries, 'final_state': final, 'sdk_error': error}
