# Client-side decoding and rendering (PlayCtrl replacement)

Family `client_render` of `tools/sdk_families.py` (35 functions). Coverage per
name: `docs/coverage/client_render.json`.

These SDK functions do not talk to the camera: they drive PlayCtrl, the vendor
decoder/renderer, on the client (sound, snapshots of the displayed frame, draw
callbacks, Direct3D surfaces, buffers, OSD time, local display). There is no wire
form to compare. LocalCamHub decodes with the browser (live view through MediaMTX)
and with the server's local FFmpeg; the honest replacement is therefore client-side
code, classified `client_side_python_equivalent` only where it exists.

## Implemented

`camera_native_preview_client` (no device, network, SDK or file access):

* `capture_frame(ffmpeg, stream, fmt='jpeg'|'bmp', position='last'|'first')`: one
  decoded frame of an MPEG-PS stream (optional 40-byte IMKH header) as JPEG or BMP
  bytes, using the absolute path of the local `ffmpeg.exe`. For `last`, a first
  FFmpeg pass counts frames (`framecrc`, `-fps_mode passthrough`) and a second one
  selects the last frame. Input 64 MiB, output and time bounded; the image is
  fully decoded before it is returned. Analog of CapturePicture, CapturePicture_V50,
  CapturePictureBlock(_New) (live) and CapturePlaybackPictureBlock(_New) (playback
  or downloaded stream bytes).
* `capture_preview_frame(handle, ffmpeg)`: the same on the bytes retained by a
  `camera_native_preview.RealPlay` handle (last 4 MiB by default).
* `PsDemuxer`: bounded MPEG-2 PS demultiplexer used by the ES callback.

Difference from the SDK: PlayCtrl snapshots the frame it is displaying; here the
last decodable frame of the supplied bytes is taken, so the result can lag the
live picture by the decoder delay and never contains SDK overlays.

The browser live view plays camera audio with the listen toggle (`site/video.js`,
all tiles together): this is the equivalent of OpenSoundShare/CloseSoundShare.

## Not done

Exclusive sound (OpenSound/CloseSound), volume, audio mode, client-side picture
adjustment, OSD time of the displayed frame, PlayCtrl port index, buffer count,
B-frame dropping, private-data rendering, draw callbacks, surface changes and
refresh of an SDK play window, playback on the device's local video output. The
ATM/POS frame-format functions are not applicable: the cameras declare no such
capability.

## Tests

`test_native_preview_client.py`: demux across arbitrary chunk sizes, PSM stream
types, PTS/DTS, fail-closed cases; frame capture with a fake FFmpeg (argument
lists, last-frame selection, invalid outputs). A real-FFmpeg test generates a PS
with FFmpeg and runs only with `LOCALCAMHUB_TEST_REAL_FFMPEG=1` (see
`native_sd_test_support.py`); it was skipped in this run because no FFmpeg was on
the path, so real decoding of a Hikvision stream is unverified.
