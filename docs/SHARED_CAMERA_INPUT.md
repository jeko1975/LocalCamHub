# Shared original camera input

The gateway configures one private MediaMTX source per IP-camera lens. The original RTSP stream is relayed without transcoding, so preview conversion, live plate analysis and direct recording consume a single camera RTSP session together. The preview keeps its 960-pixel limit, live OCR keeps its 1920-pixel limit, MP4 keeps its previous 1280-pixel conversion, and MKV copies the original video. Archive quota, segment rotation, camera ACLs and plate feature permissions are unchanged.

Private paths use `source-ip-*`, outside the `cam-*` namespace accepted by the HTTPS gateway. RTSP, signaling and the MediaMTX API bind only to loopback; HLS, RTMP, SRT and playback are disabled. LAN clients cannot request the private path through the gateway. Credentials remain inside the server source configuration.

The source opens on demand and stays active while any internal consumer reads it, even without a browser. The gateway recreates source and public paths after an engine restart. Recorder and OCR input fingerprints include the local RTSP address so port changes trigger reconnection. Recordings can still have reconnect gaps, and external camera applications can consume additional device sessions.

`python -W ignore -m unittest test_shared_streams` checks source sharing, consumer quality limits, recorder formats and size bounds, restart recovery and rejection of private paths before the backend. Tests use fake credentials and no physical cameras. They do not demonstrate real-world plate recognition or full SD compatibility.
