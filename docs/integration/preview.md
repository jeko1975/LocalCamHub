# Live preview, key frame and device JPEG over port 8000 (native, no SDK)

Family `preview` of `tools/sdk_families.py` (33 functions, 50 configuration
identifiers). Coverage per name: `docs/coverage/preview.json`.

**The application's live view does not use any of this.** Live video comes from
the cameras' own RTSP streams through MediaMTX and the browser (WebRTC/WHEP,
`camera_feeds.py`, `video_engine.py`, `site/video.js`), without the vendor SDK.
`camera_native_preview` is a private module: no HTTP route or worker input imports
it (a test checks this), and it never loads `HCNetSDK.dll`.

## What is implemented

| SDK API | Python | Status |
|---|---|---|
| `NET_DVR_RealPlay_V40` | `camera_native_preview.real_play(device, channel, stream, ...)` | wire compared with the SDK |
| `NET_DVR_RealPlay`, `_V30` | `real_play_v30(device, channel, link_mode, ...)` (NET_DVR_CLIENTINFO link word, bit 31 = sub stream) | loopback only |
| `NET_DVR_StopRealPlay` | `RealPlay.stop()` | compared |
| `NET_DVR_SetRealDataCallBack(Ex)` | `callback=` or `RealPlay.set_data_callback(cb, user)`; `cb(handle, data_type, bytes, user)` | compared (non-Ex) |
| `NET_DVR_SetESRealPlayCallBack` | `RealPlay.set_es_callback(cb, user)`; PES packets from `camera_native_preview_client.PsDemuxer` | loopback only |
| `NET_DVR_SaveRealData(_V30)`, `StopSaveRealData` | `RealPlay.save_real_data(path, max_bytes)`, `stop_save_real_data()` | loopback only |
| `NET_DVR_MakeKeyFrame`, `MakeKeyFrameSub` | `make_key_frame(device, channel, sub=False, _allow_control=True)` | compared |
| `NET_DVR_CaptureJPEGPicture_NEW` | `capture_jpeg(device, channel, pic_size=0xFF, pic_quality=0)` (NET_DVR_JPEGPARA) | compared |
| `NET_DVR_CaptureJPEGPicture` | `capture_jpeg_file(device, channel, path, ...)` | loopback only |

`device` is a caller-owned, authenticated `camera_native.Session`; the caller owns
per-camera authorization. Only TCP is offered (`dwLinkMode=0`).
`camera_snapshot.capture` (ONVIF/HTTP Digest JPEG) is unchanged and remains the
other JPEG path.

## Wire forms (HCNetSDK V6.1.9.4, synthetic loopback bench, 2026-11-27)

Captured with `tools/preview_sdk_capture.py --sdk-dir <SDK folder>` into
`test_preview_sdk_capture_fixtures.json`; `test_native_preview_contract.py`
compares command word, family word (0x63000000), size, tail and bytes 30:32
(always 0 here). The auth word and bytes 24:30 (the SDK puts the bench PC's MAC
there, the native client zeros) are neither recorded nor compared.

| Request | Word | Tail |
|---|---|---|
| preview OPEN, TCP | `0x30000` | channel BE32, stream type BE32 (0 main, 1 sub, 2 third), `00 <bPassbackRecord> 00 01`, 4 zero bytes |
| preview OPEN, UDP | `0x30001` | same tail; observed only, never sent by the native module |
| stream heartbeat | `0x30006` | none; sent by the SDK every ~5 s on the stream socket while data flows, none before any data |
| stop | none | StopRealPlay sends no packet and closes the stream socket (0.02 s) |
| MakeKeyFrame / Sub | `0x90100` / `0x90101` | channel BE32 |
| CaptureJPEGPicture_NEW | `0x30009` | channel BE32, wPicSize BE16, wPicQuality BE16 |

`byPreviewMode=1` made the SDK send a different request (`0x111273`); it is not
offered. `bBlocked`, `byProtoType`, `byVideoCodingType` and `byDataType` did not
change the OPEN request.

What the SDK accepted from the synthetic peer (this is **not** a camera
measurement):

* OPEN reply `(16, family, 1, 0)` with family 1 or 0x29000000; then every byte
  on the socket goes to the data callback as `NET_DVR_STREAMDATA` (2) in recv-sized
  chunks. An IMKH prefix, block-framed data and a header inside the OPEN reply
  never produced `NET_DVR_SYSHEAD` (1); a callback set later got no header replay.
* Statuses 0, 2, 23 and a closed socket made RealPlay_V40 fail with SDK errors 9,
  2, 49 and 9; key frames and JPEG behave alike for 0, 2 and close.
* JPEG: the reply body is returned verbatim, an empty `(16,1,1,0)` returns TRUE
  with 0 bytes.
* SaveRealData returned FALSE (error 0) without a play window, so the SDK file
  layout could not be observed.

## Native behaviour and limits

* The OPEN reply must be exactly 16 bytes with status 1. Statuses 0/2/23 and a
  close raise `PreviewRefused` with `sdk_error` = the measured SDK error; any
  other reply raises `PreviewUncertain`. Nothing is retried after a send.
* Stream: raw bytes delivered as `NET_DVR_STREAMDATA`, as the SDK did. If the
  stream starts with `IMKH`, the first 40 bytes are kept as `handle.header` (for
  saving, ES demux and frame capture) and still delivered to the data callback.
  Heartbeat `0x30006` every 5 s once data has arrived; idle timeout, maximum
  duration (`max_seconds`, at most 24 h) and end of stream end the reader thread
  (`state`: `stopped`, `ended`, `deadline`, `failed`).
* A failing caller callback stops the preview (`state='failed'`, `error` kept).
* `RealPlay.send_control(packet)` sends one request on the stream socket (under the
  same lock as the heartbeat) for the PTZ `*_EX(lRealHandle)` functions: measured in
  `docs/integration/ptz.md`, the SDK sends them there, returns at once and reads no
  reply; reply bytes, if any, reach the data callback like stream bytes.
* `save_real_data` writes the raw stream (header first) to a **new** file
  (exclusive create), stops at `max_bytes` (`save_truncated=True`); no format
  conversion (`trans_type` must be None).
* ES callback: PES granularity (stream id, kind, PSM stream type, PTS/DTS,
  payload); unlike `NET_DVR_PACKET_INFO_EX` there is no frame aggregation, width,
  height or frame type. Non-MPEG-2 or misaligned data fails closed.
* `capture_jpeg` requires a fully decodable JPEG (`camera_snapshot.jpeg`), stricter
  than the SDK.
* `make_key_frame` is an actuation on the encoder: it requires the private
  argument `_allow_control=True`, checked before any argument or I/O.

## Unverified

No real camera has answered any of these requests in this work: reply and stream
shapes on C6N/H8c/C90 (in particular whether a real camera sends an IMKH header
first, whether it answers heartbeats, and the key-frame/JPEG replies) need a
read-only physical check with the owner's go-ahead. Not implemented: UDP,
multicast, RTP/RTSP over port 8000, NPQ, stream decryption (SetRealPlaySecretKey),
standard-stream callbacks (the RTSP path covers standard streams), asynchronous
PreviewRequest APIs, pause/restart, zero channel (not declared by the cameras).
Of the 50 configuration identifiers only GET/SET 1040/1041 (encoding group) and
GET 1286 (`camera_native_video_input_effect`) have native code; for nine other
GETs only the SDK request word was captured (see the coverage file).
