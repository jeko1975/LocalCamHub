# microSD download: SDK and native on the same stream (bench, 2026-11-30)

`tools/sd_download_bench.py` serves one scripted media stream per case from a loopback fake
device to the production SDK download (`sd_recordings_sdk.download_raw`, original HCNetSDK
V6.1.9.4) and to the production native download (`native_recordings.download_raw`, SessionV2).
Only the login port / camera clock (SDK) and the TCP connect of the synthetic host (native) are
replaced. Fixture `test_sd_download_bench_fixtures.json`, tests `test_sd_download_bench.py`.
Synthetic stream: 40-byte IMKH header + 8 data blocks of 2048 bytes (16424 bytes in all).

## SDK model

- `GetDownloadPos` becomes 100 on the end block (kind 21, also when it carries bytes, which are
  not written) and 200 when the connection is closed or stays silent (about 35 s) without it;
  `download_raw` then fails ("Trasferimento SD interrotto"). The announced size (first word of
  the header block) changes nothing: twice, half or zero gave the same complete file.
- A further kind-19 header (64 bytes: 8-byte block header, 16-byte prefix, 40-byte IMKH),
  wherever it comes, has its IMKH part written into the file and the stream goes on.
- A 16-byte status frame inside the stream (kind 1, 8 bytes) is ignored.
- Long pauses (5 s, 20 s, a block every 1.5 s) are waited for; no minimum size (40 and 540
  bytes accepted).
- Keepalive 0x30109: the SDK sent one every 5 s (5, 10, 15 s... whatever the heartbeat call of
  `download_raw` every 2 s), the native download every 2 s while it waits; the bench device does
  not require either, so the different period truncated nothing here.

## Production failure (H8c, cycles of 2026-11-29)

Four clips received every announced byte plus the header, then a 64-byte kind-19 block
instead of the end block: the native download stopped there (`invalid_block`, kind 19, size
64, `second_header`). The SDK writes that header's IMKH and continues, so the clip ends with
the next end block. The native fix (`camera_native.Session.download`, diff handed to the
coordinator, flag `SD_SECOND_HEADER_CONTINUES`) does the same, ignores the status frame and
accepts an end block with up to 16 bytes: the native file is then byte-identical to the SDK
file in every case where the SDK succeeds, except the native 1024-byte floor (kept).

## Cases

| case | SDK | SDK bytes | native before the fix |
|---|---|---|---|
| complete: whole stream, end block | ok (100) | 16424 | ok |
| pause_5s: 5 s pause mid stream | ok (100) | 16424 | ok |
| pause_20s: 20 s pause mid stream | ok (100) | 16424 | ok |
| slow_blocks: one block every 1.5 s | ok (100) | 16424 | ok |
| no_end_close: all data, no end block, device closes | error (200) | 16424 | error: connection_closed |
| no_end_silent: all data, no end block, connection left open | error (200) | 16424 | error: network_timeout |
| close_mid: device closes after 3 of 8 blocks | error (200) | 6184 | error: connection_closed |
| announced_double: announced size twice the real one | ok (100) | 16424 | ok |
| announced_half: announced size half the real one | ok (100) | 16424 | ok |
| announced_zero: announced size 0 | ok (100) | 16424 | ok |
| sd_file_short: end block after 2 of 8 blocks (file ends before the request) | ok (100) | 4136 | ok |
| tiny_clip: 500 data bytes then the end block | ok (100) | 540 | error: invalid_block / short_stream |
| status_frame_mid: 16-byte status frame inside the stream | ok (100) | 16424 | error: invalid_block / control_frame |
| end_with_payload: end block carrying 4 bytes | ok (100) | 16424 | error: invalid_block / invalid_block |
| header_only: header then the end block | ok (100) | 40 | error: invalid_block / empty_stream |
| second_header_then_silent: all data, a second 64-byte header, then nothing | error (200) | 16464 | error: invalid_block / invalid_block |
| second_header_then_end: all data, a second 64-byte header, then the end block | ok (100) | 16464 | error: invalid_block / invalid_block |
| second_header_then_close: all data, a second 64-byte header, then close | error (200) | 16464 | error: invalid_block / invalid_block |
| second_header_then_data: all data, a second header, two more data blocks, end block | ok (100) | 20560 | error: invalid_block / invalid_block |
| second_header_mid: a second 64-byte header after 3 of 8 blocks | ok (100) | 16464 | error: invalid_block / invalid_block |
