# Family `audio` (complement): sound-card talk, prompt transfer, real-time AAC, audio configuration

Status: **private building blocks, not selected in production**; no controller, HTTP
route or worker uses them. This page completes `docs/integration/audio.md` (codecs,
callback-mode talk, AudioCtrl); statuses are in `docs/coverage/audio_extra.json`
(same format as `audio.json`; `tools/sdk_inventory_merge.py` keeps the higher status).

Everything was measured on HCNetSDK V6.1.9.4 Windows x64 against the loopback fake
device of `tools/sdk_oracle.py` (127.0.0.1 only, synthetic login). No camera was
contacted and nothing was played on a camera. Physical behaviour is unverified.

| Capture tool | Fixture | Content |
| --- | --- | --- |
| `tools/voicecom_sdk_capture.py` | `test_voicecom_sdk_fixtures.json` | StartVoiceCom(_V30), SetVoiceDataCallBack, client volume, ClientAudioStart/Stop |
| `tools/audio_transfer_sdk_capture.py` | `test_audio_transfer_sdk_fixtures.json` | upload/download data phase, progress, stop |
| `tools/audio_config_sdk_capture.py` | `test_audio_config_sdk_capture_fixtures.json` | the 26 AUDIO/VOICE GET/SET identifiers |

**Microphone rule.** StartVoiceCom(_V30) and ClientAudioStart(_V30) open the PC sound
card. The capture keeps only sizes, timing, 4-byte packet prefixes and ADTS header
fields (format metadata) of what the SDK captured and sent; samples are dropped as
soon as they are measured (`audio_content_stored: false`, checked by
`test_native_voicecom`). The fake device pushes synthetic audio only (silence, or a
500 Hz tone at amplitude 48/32767 for G.711).

## Sound-card talk: `camera_native_voicecom`

The sound card is replaced by an `AudioDevice` supplied by the caller:

```python
class AudioDevice:
    def open(self, sample_rate): ...      # 8000 (G.711) or 16000 (AAC), mono PCM16LE
    def read_pcm(self, size): ...         # bytes to send; b'' = none yet; None = input ended
    def write_pcm(self, pcm): ...         # decoded device audio
    def set_volume(self, volume): ...     # optional, 0..0xFFFF
    def close(self): ...
```

`MemoryAudioDevice` (buffers, bounded output) and `WaveFileAudioDevice` (stdlib
`wave`) are bundled. No sound-card library is a runtime dependency; a server can
bridge a browser (WebRTC/WebAudio) or any other source by implementing the five
methods. No optional sound-card adapter was written.

```python
session = VoiceCom(device, channel=1, audio=MemoryAudioDevice(pcm), callback=cb,
                   need_pcm_callback=False, _allow_audio_output=True,
                   aac_encoder=None, aac_decoder=None)   # AAC: camera_native_aac_stream objects
session.start()                    # GET 0x110044 + 0x111030 (legacy=True: 0x30500)
session.set_client_volume(0x7FFF)  # -> AudioDevice.set_volume
set_voice_data_callback(session, True, other_cb)   # NET_DVR_SetVoiceDataCallBack
session.run(seconds)               # real-time send + receive, then StopVoiceCom
```

Measured SDK behaviour and the native equivalent:

| Item | SDK on the bench | Native |
| --- | --- | --- |
| wire of StartVoiceCom_V30 | identical to StartVoiceCom_MR_V30: GET 0x110044 tail BE32 ch-1 + `01` + 31 zeros, then 0x111030 tail BE32 ch-1 on a new connection (channels 1 and 2) | reuses `VoiceTalk` (same bytes) |
| wire of StartVoiceCom (V1) | GET with channel 1, then 0x30500 with 4 zero bytes | `legacy=True` |
| G.711 mu/A send | BE32 1 + 160 codes per 20 ms (8.2-8.4 kB/s incl. prefixes), in bursts of ~6 packets every 120-140 ms | two packets per 40 ms frame, paced in real time |
| AAC send (GET 7/1) | BE32 length + ADTS (LC, 16 kHz, mono, no CRC, 1 raw block), ~15.6 frames/s, ~4 kB/s, first frame 13 bytes | frames from `AACStreamEncoder`, same framing (`camera_native_aac.send_packet`) |
| G.726 (GET 6/5) | StartVoiceCom_V30 sends GET and 0x111030, then returns -1, error 610 | refused with `sdk_error` 610 |
| SDK-G.722 (GET 0/1) | ~4 kB/s, first unit starts with BE32 1, other framing not resolved | refused (no native codec in this module) |
| callback, bNeedCBNoEncData 0 | flag 0: each sent 160-byte payload (AAC: each ADTS frame); flag 1: each received payload unchanged | same |
| callback, bNeedCBNoEncData 1 | flag 0: captured PCM in sound-card buffers of 1188..1920 bytes; flag 1: 640 PCM bytes per two received blocks, identical to `camera_native_audio.decode_frame` | flag 0: the PCM frame read from the AudioDevice (640 bytes); flag 1: same 640 bytes |
| device audio playback | decoded and played on the PC | decoded and written to `AudioDevice.write_pcm` (V1/legacy: not played, see below) |
| SetVoiceDataCallBack | public prototype `BOOL (LONG lVoiceComHandle, BOOL bNeedCBNoEncData, fVoiceDataCallBack, void*)`; TRUE; later data to the new callback; on MR_V30 handles the data stays encoded; unknown handle FALSE/error 12 | `set_voice_data_callback` (VoiceCom and VoiceTalk) |
| SetVoiceComClientVolume | TRUE on a V30 sound-card handle | forwarded to `AudioDevice.set_volume`; callback-mode handles unchanged (FALSE, error 0) |
| StopVoiceCom | connection closed, no packet | `stop()`; `run()` ends with it |

Local capture (`ClientAudio`): ClientAudioStart_V30 returned TRUE, also when called
again while running; ClientAudioStop before any start FALSE/error 12. Its callback got
13..576-byte buffers (~200/s) whose format was not identified (not plain PCM despite
the public documentation); the native callback gets PCM frames. The broadcast use of
this capture (`AddDVR`/`DelDVR`) belongs to the not-applicable `nvr_storage` family.

## Prompt upload/download: `camera_native_audio_files`

```python
transfer = start_upload(device, 6, wav_bytes, _allow_write=True)   # replaces a camera prompt
transfer.run()          # {'sent_bytes', 'progress': 100, 'device_confirmation': None, 'end'}
transfer = start_download(device, 6, max_bytes=...)
transfer.run()          # {'data', 'end', 'complete_confirmed': False}
transfer.progress(); transfer.stop()
```

| Item | SDK on the bench |
| --- | --- |
| upload start | 0x111249 tail (unchanged, see audio.md), 16-byte ACK |
| upload data | nothing until the device sends a block `BE32 size, BE32 kind 3` (8 bytes, or 12 with a 4-byte payload); for each one the SDK sends `BE32 (4 + n)` + the next n <= 1024 bytes of the whole file (RIFF header included); any other kind or a 16-byte frame ends the transfer (progress kept) |
| download data | blocks `BE32 size, BE32 kind 20, payload` appended to the file in order; another kind before data leaves the file empty; kind 21 after data ignored |
| GetAudioProgress | upload `floor(100 * sent / size)`; download 0 (no total-size source found: kinds 0..40, ACK body, ACK header words tried); -1/error 12 after stop or unknown handle |
| StopAudioOperate | closes the connection without a packet; TRUE once, then FALSE/error 12 |

Not identified: a device completion message for uploads and an end-of-file message
for downloads. The native upload stops after the last chunk; the native download ends
on a non-data block or a closed connection and reports `complete_confirmed=False`.

## Real-time AAC: `camera_native_aac_stream`

One persistent local FFmpeg per direction (absolute path, pipes only,
`-protocol_whitelist pipe`, probing and buffering disabled, `-flush_packets 1`):

* `AACStreamEncoder.write_pcm(pcm16le_16k_mono)` -> `read_frame()` / `drain()` return
  complete validated ADTS frames (form accepted by `camera_native_aac`);
* `AACStreamDecoder.write_frame(adts)` -> `read_pcm()` / `drain()`;
* writer and reader threads, bounded queues (overflow stops the stream with an error,
  no silent growth), bounded writes, read timeouts; `close()` ends stdin, collects the
  tail frames for up to 3 s, then kills the process;
* `PacedPCM`: bounded jitter buffer for playback (drops the oldest audio, counted).

Latency is the FFmpeg AAC encoder delay (1024-sample priming + one frame) plus pipe
scheduling. Tests use a fake FFmpeg process; the real-FFmpeg test runs only with
`LOCALCAMHUB_TEST_FFMPEG=<path to ffmpeg.exe>` (it was skipped here: no FFmpeg on the
capture PC). AAC frames are not byte-comparable with the SDK's own encoder.

## AUDIO/VOICE configuration identifiers: `camera_native_audio_config`

Method of `tools/maintenance_sdk_capture.py` (its survey functions are reused); the
reply size of each GET is first taken from `camera_native_config_table` and re-checked
(sizes with a BE16 word never show the generic 6/43 boundary). Layouts are generated
into `camera_native_audio_config_layouts.py`. `read(device, sdk, channel)` returns the
SDK-structure bytes; `write(device, sdk, channel, abi, _allow_write=True)` sends one SET
in the SDK serialization (gate checked first, one send, only a status-1 payload-free ACK
is success). Request form of all: family 0x63000002, channel at header bytes 30:32 and
as BE32 tail prefix.

| SDK | Name | Wire | Size (word) | Status |
| ---: | --- | --- | --- | --- |
| 1322 / 1321 | AUDIOCHAN_CFG | 0x210013 / 0x210012 | 56 (BE32) -> 176 | compared; SET parses the IPv4/IPv6 text fields (sha256 equal on 3 seeds), non-canonical text refused |
| 3385 | GET_AUDIO_NAME | 0x113415 | any 0..364 | compared: the SDK returns TRUE with 0 bytes, buffer untouched; error 43 from 365 |
| 6326 / 6327 | AUDIO_ACTIVATION_CFG | 0x116182 / 0x116183 | 288 (BE32) | compared (the SDK also accepted 287/289: native accepts 288 only) |
| 6351 / 6352 | MIX_AUDIOIN_CFG | 0x116186 / 0x116187 | 96 (BE16) | compared |
| 6353 / 6354 | MIX_AUDIOOUT_CFG | 0x116188 / 0x116189 | 80 (BE16) | compared |
| 6355 / 6356 | AUDIOIN_VOLUME_CFG | 0x116168 / 0x11616a | 52 (BE16) | compared |
| 6359 / 6360 | AUDIO_DIACRITICAL_CFG | 0x11616f / 0x116170 | 68 (BE16) | compared |
| 6369 / 6370 | AUDIOOUT_VOLUME_CFG | 0x11616b / 0x11616c | 52 (BE16) | compared |
| 9118 / 9119 | VIDEO_AUDIOIN_CFG | 0x116309 / 0x116310 | 40 (BE16) | compared |
| 2219, 2220, 3674, 6396, 6398 | VOICE_PROMPTION_CFG(_CAP), VOICEBROADCAST_CAPABILITIES, AUDIO_EFFECTIVE_CFG(_CAP) | - | - | not done: GetDVRConfig refuses them locally (error 17, nothing sent) |
| 2221, 3384, 3675, 6397 | SET VOICE_PROMPTION, AUDIO_NAME, VOICEBROADCAST, AUDIO_EFFECTIVE | - | - | not done: SetDVRConfig refuses every dwSize up to 65520 (error 17) |

The refused ones need another SDK entry point (GetDeviceConfig/STDConfig with an
undocumented condition structure) or ISAPI.

## Still not done in this complement

* `NET_DVR_VoiceRequest`, `NET_DVR_SetVoiceResponseCallBack`: no public prototype
  (their open.hikvision.com definition pages answer 404; public searches give nothing);
  without the signature they cannot be called on the bench.
* StartVoiceCom (V1) does not play device audio natively (legacy receive form
  unexplained); SDK-G.722 sound-card talk (codec owned by the G.722 work); G.726
  sound-card talk is refused by the SDK itself.
* No completion/end message identified for prompt upload/download; download size.
* The 9 configuration identifiers above; no physical read or write of any of them.
