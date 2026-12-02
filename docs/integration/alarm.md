# Alarm family: native arming, alarm messages, callbacks, listen mode, alarm outputs

Status on 2026-11-27: **private candidate, not wired into any production route**. Every wire
fact below was measured with the original HCNetSDK V6.1.9.4 (Windows x64) logged in to a
loopback fake device (`tools/sdk_oracle.py` synthetic login) with synthetic inputs only.
Nothing was sent to a camera. Arming and alarm outputs must not be used on the owner's
cameras without a separate go-ahead; the physical behaviour of the cameras is unverified.

| Module | Content |
| --- | --- |
| `camera_native_alarm.py` | arming channel, frame reader, alarm decoders, `MessageCallbacks`, `AlarmListener`/`ListenRegistry`, alarm output GET/SET, `session_class()` |
| `camera_native_alarm_config.py` | ALARMINCFG_V30, ALARMOUTCFG_V30, EXCEPTIONCFG_V30 and RS232CFG_V30 (ports) codecs, guarded writes |
| `tools/alarm_sdk_capture.py` | capture script (`--sdk-dir`, optional `--with-idle`), writes `test_alarm_sdk_fixtures.json` |
| `test_native_alarm.py`, `test_native_alarm_config.py` | loopback fake peers, no SDK |
| `test_native_alarm_sdk_contract.py` | byte comparison with the SDK fixtures |

Coverage per identifier: `docs/coverage/alarm.json` (123 names: 17 `sdk_compared`,
4 `implemented_loopback`, 1 `client_side_python_equivalent`, 29 `not_applicable_available_devices`,
72 `not_done`).

## Arming (`NET_DVR_SetupAlarmChan`, `_V30`, `_V41`, `_V50`; `NET_DVR_CloseAlarmChan`, `_V30`)

* Every version opens a new TCP connection to port 8000 and sends control command
  `0x111020` with **no tail** (32-byte packet: header, client IPv4 reversed, session id, 8 bytes).
  The `NET_DVR_SETUPALARM_PARAM` fields (all combinations tried, including level, V40 format,
  deploy type, task number) and the `_V50` SubscribeEvent XML were **not transmitted** to the
  synthetic device. `setup_param_abi()` still serializes the 20/148-byte ABI.
* **The login reply decides the form** (2026-11-30, `tools/alarm_login_gates_capture.py`:
  every bit of the second login reply set alone, fixture `test_alarm_login_gates_fixtures.json`):
  - byte 64 bit 2 set: `0x111020` with a 20-byte tail (BE32 20, then the SETUPALARM fields);
  - byte 100 bit 5 set: `0x111021` with a 156-byte tail (274 with the V50 subscription XML
    appended), for every version.

  Those tails were not measured field by field, so the native arming refuses such a login before
  any I/O (`ArmingNotMeasured`, `ARM_LOGIN_GATES`); it needs `session.login_info`.
  `NET_DVR_AlarmSetupRequest` switches to `0x111021` with byte 100 bit 4, and with byte 86
  bit 7 its 32-byte tail is transformed (a 16-byte block repeated; the same bit transforms the
  SET tails). Both are refused natively too (`SETUP_REQUEST_LOGIN_GATES`). StartListen has no session, so the
  login cannot change it.
* Reply: a 16-byte header (a 24-byte reply with 8 zero bytes is also accepted). Status 1 arms,
  whatever the family word. Status 0, 2, 13 fail with SDK errors 9, 2, 23; a closed or silent
  connection fails with 10 (`ARM_REPLY_ERRORS`). Other statuses fail with no SDK code.
* Close sends nothing: the connection is closed.
* The SDK never writes on the armed connection. After about 35 s without any frame it closes
  the connection and arms again on a new one (`--with-idle`: 35.1 s). The native channel
  detects the same idle time but does **not** re-arm by itself (`closed_reason`).
* Arming changes device state: `AlarmChannel(..., _allow_arming=True)` is required before any
  argument is used. The arming request is sent once and never retried.

## Pushed frames and the SDK callback arguments

Frame: 4-byte big-endian total size (header included) + 4-byte big-endian wire type + payload.
Wire type 2 is the heartbeat (any frame keeps the connection alive; type 2 is handled without
callback or log line). Unknown types are dropped by the SDK and by the native reader.

| Wire type | lCommand | minimum payload | SDK `pAlarmInfo` | conversion |
| --- | --- | --- | --- | --- |
| 20 | `COMM_ALARM` 0x1100 | 24 | `NET_DVR_ALARMINFO` 216 | type, then 5 big-endian 32-bit bitmaps (inputs, outputs[4], record channels[16], channels[16], disks[16]) expanded to DWORD arrays; input number = lowest set bit |
| 104 | `COMM_ALARM_V30` 0x4000 | 100 | `NET_DVR_ALARMINFO_V30` 268 | type; bitmaps LSB first per byte: inputs at 4 (only the first 160 bits are read), outputs at 36 (96), record channels at 52 (64), channels at 68 (64), disks at 84 (33); input number = lowest set bit |
| 130 | `COMM_ALARM_ALARMHOST` 0x1105 | 132 | 676 bytes | type, 512 input bits at 4 expanded to bytes; bytes 68..131 ignored by the SDK |
| 147 | `COMM_ALARM_V40` 0x4007 | 396 + data | `NET_DVR_ALARMINFO_V40` 160 (x64) | see below |

COMM_ALARM_V40: wire 0..12 = type and `NET_DVR_TIME_EX` (year big endian), union at 12..140,
time-difference bytes at 140..143, then the variable data. In the SDK buffer the union starts
at 16, the time-difference bytes at 144, `pAlarmData` is the pointer at 152. Types 0/23 (IO)
use three counts (input, trigger outputs, trigger record channels) and consume 4 bytes per
listed output/channel; types 1/4/5 (disks) and 2/3/6/9/10/13/15/19/28 (channels) consume 4
bytes per entry, channel types add `dwPicLen` picture bytes after the list (pointer
`pDataBuff` at 32); type 17 copies sub-type and end time; all other measured types 0..40
carry no data except type 32, which consumes data of an unmeasured shape and is refused
natively. A shorter payload makes the SDK report lCommand 0x7fff with an error text; the
native reader does not imitate that message and counts the frame as `short`. Longer payloads
are accepted and the excess is ignored (as the SDK does).

`decode_alarm()` returns `AlarmMessage(command, buffer, decoded, alarm_data)`: `buffer` is
byte-identical to the SDK `pAlarmInfo` except pointer fields (zero); `alarm_data` is what the
SDK places behind `pAlarmData` (little-endian DWORDs, then picture bytes). All 40 push cases
of the fixture (random and boundary payloads) match.

`NET_DVR_ALARMER` (372 bytes) built by `Alarmer.abi()` is identical to the SDK's for the
measured case: valid flags user id, serial, link port, device IP; socket IP empty.
`session_class()` returns a `camera_native.Session` subclass that keeps the login serial.

## Message callbacks

`MessageCallbacks` mirrors `NET_DVR_SetDVRMessageCallBack_V30/_V31` (one global slot) and
`_V50` (slots 0..15; other indexes: error 17). Measured: once a V50 slot is set, the global
V31 callback is no longer called and every V50 slot receives the alarm. Callbacks get the SDK
argument shape `(lCommand, Alarmer, buffer, length, user)`; exceptions are counted and do not
stop the reader. Legacy shapes (`SetDVRMessCallBack`, `_EX`, `_NEW`, `SetDVRMessageCallBack`,
`_V51`) are not implemented.

## Listen mode (`NET_DVR_StartListen`, `_V30`; `NET_DVR_StopListen`, `_V30`)

`AlarmListener` binds one explicit local address (unspecified/multicast refused), accepts only
authorised source addresses, limits connections, frame size and idle time. `ListenRegistry`
reproduces the measured result codes: V30 second listener on the same port 17, unknown handle
17, stopped handle 12; V1 start twice 12, stop without listener 12.
The push form was measured later (little-endian size, selector word, 124-byte header,
records; see `docs/integration/fn-preview-alarm.md`): `camera_native_alarm_listen.PushListener`
and `PushListenRegistry` parse it. The plain `AlarmListener` here still closes authorised
connections unless `_allow_unmeasured_push_form=True` (old loopback-only candidate).

## Alarm outputs

| API | wire | reply | native |
| --- | --- | --- | --- |
| `NET_DVR_GetAlarmOut_V30` | `0x111010`, no tail | body <= 16 bytes, bits LSB first -> `Output[96]`; longer: error 43 | `get_alarm_out_v30()` |
| `NET_DVR_GetAlarmOut` | `0x30402`, no tail | body <= 4 bytes, big-endian word padded with zeros -> `Output[4]`; longer: 43 | `get_alarm_out()` |
| `NET_DVR_SetAlarmOut` | `0x30401`, tail `(port, state)` big endian | status 1 | `set_alarm_out(..., _allow_write=True)` |

Statuses 0/2/13 give 9/2/23 for GET and SET. The SDK forwards any port/state without local
checks; the native SET accepts only states 0/1 and ports 0..95, 0xff, 0xff00 and reports
`physical_output_verified: False`. It is control-class and never retried.

## Configuration (`camera_native_alarm_config.py`)

| group | SDK GET/SET | wire GET/SET | ABI / wire size | tail |
| --- | --- | --- | --- | --- |
| `alarm_in_v30` | 1024/1025 | 0x110050/0x110051 | 1020 / 876 | channel |
| `alarm_out_v30` | 1026/1027 | 0x1100a0/0x1100a1 | 280 / 280 | channel |
| `exception_v30` | 1034/1035 | 0x110120/0x110121 | 3204 / 644 | none |
| `rs232_v30` (serial family) | 1036/1037 | 0x110060/0x110061 | 492 / 240 | none |

Conversions were derived from byte sweeps and checked on 8 random structures per direction:
integers swap to big endian, 0/1 byte arrays pack into LSB-first bitmaps (the SDK computes
`OR(value << bit) & 0xff`, so non-0/1 values spill; `abi_to_wire` reproduces it, guarded writes
reject it), reserved tails are dropped and zero-filled on GET. `GET_EXCEPTIONCFG_V40` (6177) and
`GET_ALARMINCFG_V40` (6181) use the same wire words as the V30 ones, but their ABI conversion
is not measured. Writes need `_allow_write=True`; one send, success only on status 1.

## Not done / blockers for DLL removal in this family

* Listen selectors without native conversion; the 0x7fff error message (push form and automatic
  re-arming: `camera_native_alarm_listen`).
* Arming parameters/subscription: never transmitted in this bench, so devices that need them
  (face/ANPR/VCA subscriptions) are unmeasured. An exploratory sweep of wire types 0..1023
  reached about 120 lCommand values (VCA, ITS, thermal, access control...); only the four above
  are parsed natively, the others are not delivered (counted as `unknown_type`).
* 72 identifiers without codec: wire GET words are recorded in the fixture (`get_words`) where
  `NET_DVR_GetDVRConfig` sends one; 36 GET identifiers of this family (some classified not
  applicable) are refused locally by GetDVRConfig (error 17) and need the
  GetDeviceConfig/STDConfig families; 2058 and 9316 need an input structure.
* `AlarmSetupRequest`, `SetAlarmSetupResponseCallBack`, `AlarmJoinedRecord`, legacy and V51
  callback setters: measured later, see `docs/integration/fn-preview-alarm.md`.
* No physical verification on any camera.
