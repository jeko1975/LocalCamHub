# Serial family: native transparent RS-232/RS-485 channel

Status on 2026-11-27: **private candidate, not wired into any production route**. Measured
with the original HCNetSDK V6.1.9.4 (Windows x64) on a loopback fake device with synthetic
data (`tools/serial_sdk_capture.py`, `test_serial_sdk_fixtures.json`). The owner's C6N, H8c
and C90 declare no serial port (`docs/camera-capability-audit.json` contains only the
`RS232workModeChange` node of BasicCapability, without port counts or RS-485), so nothing in
this family can be exercised physically on them.

| Module | Content |
| --- | --- |
| `camera_native_serial.py` | `SerialChannel` (start/send/stop), `send_to_serial_port`, `send_to_232_port`, `serialstart_v40_abi` |
| `camera_native_alarm_config.py` | `rs232_v30` codec (RS232CFG_V30 ports) |
| `tools/serial_sdk_capture.py` | capture script (`--sdk-dir`) |
| `test_native_serial.py` | loopback peers and the SDK fixture comparison |

Coverage: `docs/coverage/serial.json` (25 names: 8 `sdk_compared`, 8
`not_applicable_available_devices`, 9 `not_done`).

## Measured wire forms

| API | wire |
| --- | --- |
| `NET_DVR_SerialStart(user, 1/2, cb, user)` | new connection, control `0x30600`, tail = port type (1 RS-232, 2 RS-485) |
| `NET_DVR_SerialStart_V40(user, NET_DVR_SERIALSTART_V40 264 B, ...)` | same; `bySerialNum` is not sent |
| `NET_DVR_SerialSend(handle, channel, data)` | on the transparent connection: `(8+n, channel)` big endian + data, chunks of at most 1016 bytes (1017 bytes -> 1016 + 1) |
| `NET_DVR_SerialStop` | nothing sent; the connection is reset; a second stop fails with 12 |
| `NET_DVR_SendTo232Port(user, data)` | short connection, control `0x30601`, tail `(1, 0, data)`; > 1016 bytes: local error 17 |
| `NET_DVR_SendToSerialPort(user, type, index, data)` | control `0x30601`, tail `(type, index, data)`, no local check of type |

Reply status 0/2/13 to `0x30600` and `0x30601` fail with SDK errors 9/2/23.

## Limits

* **Receive direction (measured later, `docs/integration/fn-preview-alarm.md`):** frames
  `(BE 8+n, BE type 20) + data` reach the SDK callback whole; the V40 callback gets the serial
  type as channel. The native reader delivers exactly these and drops every other type
  (the send-form mirror tried earlier is dropped by the SDK too).
* Every send drives external equipment: `_allow_serial=True` is required; sends are never
  retried and an interrupted send is reported as uncertain.
* RS232CFG_V30: the eight port entries (baud code, data/stop bits, parity, flow control, work
  mode) are converted exactly; the PPP block (the SDK renders addresses as text and holds a
  user name and password) stays opaque and is preserved byte for byte on writes. Writes need
  `_allow_write=True` and `_allow_serial_config=True`.
* `NET_DVR_GetTransparentParam`, `SetTransparentParam`, `SetTransparentDataCallBack`: no
  public prototype found; black-box calls faulted (access violation); not implemented.
* Identifiers without codec: RS232CFG (V1, wire GET 0x20310), MAINBOARD_SERIAL (0x111a06,
  a board serial number, not a serial port), TEST_COMMAND (0x200010). RS-485 work mode/protocol,
  serial-port selection, camera-channel serial configuration and compass are classified not
  applicable because the cameras declare no such hardware.
