# Native stream handling: ideas from pyEzvizApi (PR #287, #309)

Status 2026-11-27. Nothing here is hooked to a server route or worker: the live view keeps
the cameras' own RTSP through MediaMTX, and the microSD path keeps its current code. The
new modules are pure Python, bounded, and fail closed on any shape they do not know.

## What was studied

pyEzvizApi (RenierM26/pyEzvizApi, Apache-2.0), read as text, no code run:

| Source | Commit | What it is |
| --- | --- | --- |
| PR #287 "Add stream golden fixtures and conformance documentation" | merge 346d17c3 | synthetic `mpeg_ps_h264.hex` (61 bytes) and `x80_idmx_hevc.hex` (69 bytes) fixtures with pinned SHA-256, cross-source packet conformance tests |
| PR #309 "Fix native LAN protocol port and clear AV timing/audio" | merge e8dd87ca | IDMX remux keeps RTP timing, RFC 3640 AAC only when descriptor-backed and correctly framed, repeated RTP timestamps refused for new pictures |
| `pyezvizapi/streaming/media/mpegps.py` | 57be4a4f | MPEG-PS complete-prefix walker, marker-checked pack/PTS, PTS span with 33-bit wrap, SD framing validation with a `$kih\x04\x03\x02\x01` trailer |
| `pyezvizapi/streaming/media/header.py` | 57be4a4f | 40-byte IMKH v1.1 layout and codec codes |
| `pyezvizapi/streaming/media/native_ps.py`, `remux.py` | 57be4a4f | bounded incremental PS transform (with AES video-NAL decryption) and the FFmpeg MPEG-TS remux process |
| `pyezvizapi/streaming/local/packets.py`, `payloads.py` | 57be4a4f | IDMX/RTP records: LE u32 length, SSRC sentinel `55 66 77 88`, optional `0x0D` shim |

Their stream sources are EZVIZ cloud (VTM), the EZVIZ local ECDH stream and their own
HCNetSDK-port session; IDMX appears on the X80 local path. Ours are the port-8000 preview
(IMKH + MPEG-PS as received), the microSD transfer (block 19 = 16-byte prefix + IMKH,
blocks 20 = media, 21 = end) and the cameras' standard RTSP.

## Idea -> source -> our module -> evidence

| Idea | pyEzvizApi | Our module | Evidence |
| --- | --- | --- | --- |
| Release only complete PS packets; partial tail stays buffered | `mpegps.py` `mpeg_ps_complete_prefix_length` @57be4a4f | `camera_native_stream_remux.walk` / `complete_prefix_length` / `PsParser` | every truncation of the full-syntax fixture ends on a packet boundary; byte-by-byte feeding gives the same frames |
| Marker-checked MPEG-2 pack and PTS/DTS | `mpegps.py` `_is_mpeg2_pack_header`, `_mpeg_ps_packet_pts` | `packet_end`, `parse_pes` | refusal tests (bad markers, DTS without PTS, MPEG-1 PES) |
| Zero-length (unbounded) video PES bounded by the next complete packet | `mpegps.py` `_next_unbounded_video_pes_boundary` | `allow_unbounded_video=True` (default refused) | `ps_unbounded_video` fixture |
| PTS span with wrap, ambiguity -> None | `mpeg_ps_video_pts_span_seconds` | `pts_span_seconds` | unit tests |
| Whole finite stream framing check (optional vendor trailer) | `validate_sd_playback_framing` | `validate_complete_ps(vendor_trailer=...)` | unit tests; the trailer is NOT observed on our cameras, never applied by default |
| IMKH v1.1 fields | `header.py` | `camera_native_stream_header.parse_imkh` (Apache-2.0 module) | matches the synthetic header of `tools/fn_preview_alarm_sdk_capture.py`; version != 0x101 refused |
| IDMX length-prefixed RTP records | `packets.py`, `payloads.py`, `x80_idmx_hevc.hex` | `iter_idmx_records` (strict, no sentinel scan), `camera_native_rtp.idmx_access_units` | upstream SHA-256 and expected Annex-B reproduced |
| Golden fixtures with pinned digests | PR #287 | `test_stream_remux_fixtures.json` (their two fixtures + ours) | `test_native_stream_remux`, `test_native_rtp` |
| AAC from RTP only when descriptor-backed and framed | PR #309 | `Rfc3640AacDepacketizer` (AAC-hbr 13/3 only, no fragments, no guessing) | golden + refusal tests |
| Do not invent picture cadence; keep RTP timestamps | PR #309 | `RtpToPs` (PTS = extended RTP timestamp) | wrap test |

Not taken: AES decryption of video NALs (no encrypted stream on our cameras, and keys
would be device secrets), sentinel-scanning resynchronisation of IDMX, FFmpeg concat
timelines for AAC, their success criteria (`bool(output)`). FFmpeg stays optional and
outside these modules.

## New modules

* `camera_native_stream_remux.py`: PS packet bounds (pack, system header, PSM, PES
  C0-EF/BD, padding, private 2, end code), PES with PTS/DTS, PSM with CRC-32/MPEG-2
  (reported, not enforced), `FrameAssembler` (access units, frame type, public
  `NET_DVR_PACKET_INFO_EX.dwPacketType` number), `demux_frames`/`to_elementary`, `PsMuxer`.
* `camera_native_stream_header.py` (Apache-2.0, derived): IMKH parse/build, IDMX records.
* `camera_native_rtp.py`: RFC 3550 header, RFC 2326 interleaved reader, sequence tracker,
  RFC 6184 / 7798 depacketizers, RFC 3640 AAC-hbr + ADTS, PS-over-RTP, IDMX access units,
  `RtpToPs`.
* `tools/stream_sdk_capture.py`: the bench (loopback fakes, synthetic input).

Limits: 4 MiB parse buffer, 8 MiB frame/access unit, 4 MiB fragmented NAL, 256 KiB
interleaved buffer; HEVC B/P slice type is not derived (needs the PPS), H.264 STAP-B,
MTAP, FU-B and H.265 PACI/DONL are refused.

## Bench (original SDK, loopback, synthetic only)

`python tools/stream_sdk_capture.py --sdk-dir <SDK folder>` -> `test_stream_sdk_fixtures.json`
(HCNetSDK V6.1.9.4, synthetic login).

* TCP preview with IMKH + synthetic H.264/G.711 PS, with the pyEzvizApi PS fixture and
  without IMKH: the real-data callback got the sent bytes verbatim (type 2 only, in recv
  chunks). Remuxing those exact chunks gives the same frames as the whole stream and as
  the chunks `camera_native_preview.RealPlay` delivers on the loopback fake camera.
* `SetESRealPlayCallBack`: TRUE, error 0, but **no** ES record in any case, also with a
  hidden play window (`hPlayWnd`). The frame aggregation is therefore not SDK-compared.
* RTP over RTSP (`dwLinkMode 4`, SETUP with `server_port`): `SetStandardDataCallBack` and
  `...Ex` return TRUE on this handle (error 12 on TCP/UDP handles, earlier bench); the SDK
  completes DESCRIBE/SETUP/PLAY/TEARDOWN and sends the session number BE32 on the data
  connection, but **nothing** reached the standard or the real-data callback for 14
  variants: interleaved `$`, BE16 and BE32 length prefixes, bare RTP, UDP datagrams to the
  SETUP `client_port`; PS-in-RTP (MP2P and H264 rtpmap) and RFC 6184 H.264; with and
  without echoing the greeting. The RTSP data plane of the SDK remains unmeasured; the
  RTP the bench offered decodes here into the frames of the PS it came from.

## Coverage

`docs/coverage/pyezvizapi_stream.json`: SetESRealPlayCallBack implemented_loopback (frame
level added), SetPlayBackESCallBack client-side equivalent, SetStandardDataCallBack(Ex)
not_done (bench facts updated), SaveRealData_V30 unchanged class. Counts unchanged.

## Read-only physical procedure (coordinator only)

One camera at a time, never `c6n-a`, never `plate-a` 16:55-17:40.
Nothing is written to the camera; no bytes are kept on disk.

```python
import time, camera_native as native, camera_native_preview as preview
import camera_native_stream_header as h, camera_native_stream_remux as r
device = native.Session(<row from ip_cameras.ini>, deadline=time.monotonic() + 60).login()
handle = preview.real_play(device, 1, 'sub', max_seconds=12, retain_bytes=8 * 1024 ** 2)
handle.wait(15); data = handle.retained()                            # memory only (IMKH + media)
info = h.parse_imkh(handle.header) if handle.header else None        # may raise: report it
view = data[40:] if data[:4] == b'IMKH' else data
parser = r.PsParser(max_buffer=len(view) + 1); assembler = r.FrameAssembler(); frames = []
for pes in parser.feed(view):                                        # may raise: report it
    frames += assembler.feed(pes)
frames += assembler.flush()   # a live cut leaves one partial packet in parser.buffer: expected
print(info, parser.skipped, len(parser.buffer), parser.psm, len(frames),
      sorted({(f.kind, f.codec, f.frame_type) for f in frames}, key=str),
      r.pts_span_seconds([f.pts for f in frames if f.kind == 'video' and f.pts is not None]))
```

Report only: IMKH version/system format/codec codes, whether the PS parses strictly or
needs `allow_unbounded_video`, PSM `crc_ok`, frame kinds/types and PTS span. For the
microSD media (a finite stream), `r.demux_frames(media)` and `r.validate_complete_ps(media)`
on the bytes after the block-19 header of an already authorised read-only download, in
memory. If the strict parse refuses a zero-length video PES, repeat with
`allow_unbounded_video=True` and report both outcomes.

## Proposed integration (not applied: files owned by another session)

`camera_native_preview.py`, frame-level ES on request (the PsDemuxer `EsPacket` is
accepted by `FrameAssembler`, tested in `test_native_stream_sdk_contract`):

```diff
@@ class RealPlay: __init__
-        self._data = (callback, user) if callback else None; self._es = None; self._demuxer = None
+        self._data = (callback, user) if callback else None; self._es = None; self._demuxer = None; self._frames = None
@@ def set_es_callback
-    def set_es_callback(self, callback, user=None):
+    def set_es_callback(self, callback, user=None, *, frames=False):
         """callback(handle, EsPacket, user) per PES packet of the received MPEG-PS; None removes it.
-        The 40-byte IMKH prefix, when present, is skipped before demuxing."""
+        The 40-byte IMKH prefix, when present, is skipped before demuxing. frames=True delivers
+        camera_native_stream_remux.EsFrame access units instead (NET_DVR_PACKET_INFO_EX-like)."""
         from camera_native_preview_client import PsDemuxer
+        import camera_native_stream_remux as remux
         if callback is not None and not callable(callback):
             raise PreviewNotSent('Funzione di ritorno non valida.')
         with self._lock:
             self._es = (callback, user) if callback else None
             self._demuxer = PsDemuxer() if callback else None
+            self._frames = remux.FrameAssembler() if callback and frames else None
@@ def _deliver
             if media and self._es:
                 callback, user = self._es
                 for packet in self._demuxer.feed(media):
-                    callback(self, packet, user)
+                    if self._frames is None:
+                        callback(self, packet, user)
+                    else:
+                        for frame in self._frames.feed(packet):
+                            callback(self, frame, user)
```

`camera_native_render_client.py`, the same option for playback:

```diff
-def es_adapter(callback, user=None, *, handle=None):
+def es_adapter(callback, user=None, *, handle=None, frames=False):
@@
     demuxer = client.PsDemuxer()
+    assembler = None
+    if frames:
+        import camera_native_stream_remux as remux
+        assembler = remux.FrameAssembler()
     def on_data(data_type, payload):
         if data_type == 1 or payload[:4] == b'IMKH':
             return
         for packet in demuxer.feed(payload):
-            callback(handle, packet, user)
+            for item in ([packet] if assembler is None else assembler.feed(packet)):
+                callback(handle, item, user)
     return on_data
```

`camera_native_preview_ext.py`: keep `real_play_rtsp` refusing; only if a future bench
finds the SDK's data-plane framing, add a reader that feeds `camera_native_rtp`.

`pyproject.toml` (not edited): add `camera_native_stream_remux`, `camera_native_stream_header`
and `camera_native_rtp` to `py-modules` if these modules must ship in the package.
