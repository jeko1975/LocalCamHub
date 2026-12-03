# Copyright (C) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run READ-ONLY probe of the LAN alternatives to the HCNetSDK paths that fail.

NOT part of the package, never imported by production code, never run against a camera
by the test suite (loopback fakes only). Run it only after the owner's explicit
go-ahead, one camera at a time, outside critical hours, from a test PC with the source
checkout (procedure: docs/integration/beyond-sdk.md). Native path only: the vendor DLL
is not loaded. Credentials come from the owner's camera ini and are never printed,
logged or written.

    python tools/ezviz_alternatives_check.py plan
    python tools/ezviz_alternatives_check.py run --ini <ip_cameras.ini> --camera <name>
        --captures <folder outside the repo> [--pause 1.5] [--only isapi,config]
    python tools/ezviz_alternatives_check.py summarize --captures <folder>
        --date 2026-12-01 --audit docs/ezviz-alternatives-audit-<date>.json

Safe by construction:

* every step comes from the closed tables of camera_native_ezviz_isapi.ENDPOINTS
  (GET through the 0x117000 tunnel) and camera_native_alt_reads.ALTERNATIVES (config
  GETs); nothing else can run;
* ``socket.create_connection`` is wrapped in this process: only port 8000; every packet
  must carry the login/logout word, an allowlisted config GET word, or the tunnel GET
  word with exactly one of the precomputed request tails; anything else is refused
  before a byte leaves. The allowlist is checked at import against every known SET,
  control, PTZ, talk, playback and tunnel-write word: an overlap aborts the tool;
* one request per step, no retry, a pause of at least 1 s between requests; the run
  stops if the control sample (servicesSwitch) does not answer, after two consecutive
  steps without a reply, or on any guard refusal;
* output: outcome classes, sizes, element/key NAMES and lens-equality flags only. No
  values, raw bytes, digests, addresses, serials or camera names inside the report;
  the report file lives under --captures, which must be outside the repository.
"""
import argparse
import configparser
from datetime import datetime
import json
from pathlib import Path
import socket
import struct
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from localcamhub_app.cameras.hikvision import camera_native as native  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_alt_reads as alt  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_config as cfg  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_ezviz_isapi as ezviz  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_stdxml as stdxml  # noqa: E402

LOGIN, LOGOUT = 0x10000, 0x10100
TUNNEL_GET = stdxml.METHOD_COMMANDS['GET']
TAILS = ezviz.known_tails()
CONFIG_WORDS = alt.wires()
ALLOWED = frozenset({LOGIN, LOGOUT, TUNNEL_GET} | CONFIG_WORDS)
DENIED = frozenset({entry.wire for (kind, _), entry in cfg.COMMANDS.items() if kind == 'SET'}
                   | {stdxml.METHOD_COMMANDS[m] for m in ('PUT', 'POST', 'DELETE')}
                   | {0x30200, 0x30203, 0x30290, 0x30291, 0x30601, 0x113003, 0x113004, 0x100090,   # PTZ actuation
                      0x30700, 0x30800, 0x30900, 0x30A00, 0x30C00, 0x30D00, 0x30D01,              # maintenance controls
                      0x30000, 0x30001, 0x30006,                                                  # preview
                      0x30101, 0x30102, 0x30103, 0x30105, 0x30107, 0x30108, 0x30109, 0x30112,    # playback/download
                      0x30113, 0x30120, 0x30122, 0x116108, 0x111020, 0x117100, 0x10200})          # lock, arming, activation, alive
if ALLOWED & DENIED:
    raise SystemExit('Read allowlist overlaps a known write/control word: refusing to run.')
MIN_PAUSE = 1.0
FAMILIES = (('C6N', 'C6N'), ('H8C', 'H8c'), ('C90', 'C90'))


class GuardRefused(RuntimeError):
    """A packet outside the read allowlist was refused before sending. Deliberately not a
    NativeError/OSError: no transport or probe handler can turn it into an outcome class."""


def _packets(data):
    out, offset = [], 0
    while offset < len(data):
        if len(data) - offset < 16:
            return None
        size = struct.unpack_from('!I', data, offset)[0]
        if size < 16 or offset + size > len(data):
            return None
        out.append(bytes(data[offset:offset + size])); offset += size
    return out


def check_packet(packet):
    """Raise GuardRefused unless the packet is an allowlisted read."""
    command = struct.unpack_from('!I', packet, 12)[0]
    if command not in ALLOWED:
        raise GuardRefused('Command 0x%x refused by the read-only guard.' % command)
    if command == TUNNEL_GET and packet[32:] not in TAILS:
        raise GuardRefused('ISAPI request outside the probe allowlist refused.')
    return command


class _GuardedSocket:
    def __init__(self, real, sent):
        self._real, self._sent = real, sent

    def sendall(self, data, *args):
        packets = _packets(bytes(data))
        if not packets:
            raise GuardRefused('Packet shape refused by the read-only guard.')
        commands = [check_packet(packet) for packet in packets]
        self._sent.extend(commands)
        return self._real.sendall(data, *args)

    def send(self, data, *args):
        self.sendall(data)
        return len(data)

    def __getattr__(self, name):
        return getattr(self._real, name)


class Guard:
    """Wraps the socket factory current at entry (so loopback test patches stay inside)."""
    def __init__(self):
        self.sent = []; self.lock = threading.Lock(); self._upstream = None

    def __enter__(self):
        self._upstream = socket.create_connection

        def connect(address, *args, **kwargs):
            if tuple(address)[1] != 8000:
                raise GuardRefused('Only port 8000 is allowed by the read-only guard.')
            return _GuardedSocket(self._upstream(address, *args, **kwargs), self.sent)
        socket.create_connection = connect
        return self

    def __exit__(self, *exc):
        socket.create_connection = self._upstream


# ------------------------------------------------------------------ plan
def plan(lens_count=2, only=None):
    """Ordered steps; lens-2 steps only on two-lens cameras. Control sample first."""
    kinds = set(only or ('isapi', 'config'))
    steps = []
    if 'isapi' in kinds:
        for item in ezviz.ENDPOINTS:
            if item.lens <= lens_count:
                steps.append(('isapi', item.name, item.lens))
    if 'config' in kinds:
        for item in alt.ALTERNATIVES:
            lenses = [lens for lens in item.lenses if lens is None or lens <= lens_count]
            steps.append(('config', item.key, tuple(lenses)))
    if steps and steps[0][:2] != ('isapi', 'services_switch') and 'isapi' in kinds:
        raise RuntimeError('Control sample must come first.')
    return steps


def family_of(model):
    text = str(model or '').upper().replace('-', '')
    for token, label in FAMILIES:
        if token in text:
            return label
    return 'other'


# ------------------------------------------------------------------ run
class Stop(Exception):
    pass


def _config_step(session, item, lenses, pause):
    shapes = {}
    order = list(lenses)
    if len(lenses) == 2:
        order = [lenses[0], lenses[1], lenses[0]]   # A, B, A again: volatile bytes told apart
    for index, lens in enumerate(order):
        if index:
            pause()
        shapes.setdefault(lens, []).append(alt.shape_read(session, item.sdk, alt.channel_of(session, lens)))
    result = {'kind': 'config', 'name': item.key, 'gap': item.gap, 'sdk_command': item.sdk,
              'shapes': [shape.public() | {'lens': lens} for lens, items in shapes.items() for shape in items]}
    if len(lenses) == 2:
        result['lens_verdict'] = alt.compare_channels(shapes[lenses[0]][0], shapes[lenses[1]][0], shapes[lenses[0]][1])
    return result


def run_checks(session, steps, *, pause_seconds=MIN_PAUSE, sleep=time.sleep, echo=print, results=None):
    """Execute the steps on an authenticated session; results are appended to ``results``
    (kept when a Stop interrupts the run) and returned."""
    if pause_seconds < MIN_PAUSE:
        raise ValueError('pause below 1 s refused')
    results = [] if results is None else results; silent = 0

    def pause():
        sleep(pause_seconds)
    for index, (kind, name, lens) in enumerate(steps):
        if index:
            pause()
        if kind == 'isapi':
            result = {'kind': 'isapi', 'lens': lens} | ezviz.probe(session, name)
            line = result['outcome']
            no_reply = result['outcome'] == 'no_reply'
        else:
            result = _config_step(session, alt.BY_KEY[name], lens, pause)
            line = result.get('lens_verdict') or result['shapes'][0]['outcome']
            no_reply = all(shape['outcome'].startswith('no_reply') for shape in result['shapes'])
        results.append(result)
        echo('%s %s: %s' % (kind, name, line))
        if kind == 'isapi' and name == 'services_switch' and result['outcome'] != 'answered_json':
            raise Stop('Control sample did not answer: tunnel not usable, nothing can be concluded.')
        silent = silent + 1 if no_reply else 0
        if silent >= 2:
            raise Stop('Two consecutive steps without a reply: stopped.')
    return results


def load_row(ini, name):
    parser = configparser.ConfigParser(interpolation=None)
    with Path(ini).open(encoding='utf-8-sig') as source:
        parser.read_file(source)
    section = name if name.startswith('camera:') else 'camera:' + name
    if section not in parser:
        raise SystemExit('Camera not found in the ini.')
    data = parser[section]
    row = {key: str(data.get(key, '')).strip() for key in ('host', 'username', 'model')}
    row['password'] = str(data.get('password', ''))
    if not row['host'] or not row['username'] or not row['password']:
        raise SystemExit('Camera without address or credentials in the ini.')
    return section[7:], row


def probe_camera(row, *, pause_seconds=MIN_PAUSE, only=None, sleep=time.sleep, echo=print):
    """Login, run the plan inside the guard, logout. Returns the report (no identity)."""
    report = {'tool': 'tools/ezviz_alternatives_check.py', 'family': family_of(row.get('model')),
              'started': datetime.now().isoformat(timespec='seconds'), 'results': [], 'result': 'incomplete'}
    with Guard() as guard:
        session = native.Session(row)
        try:
            session.login()
        except native.NativeError:
            report['result'] = 'login_failed'
            return report
        try:
            report['lens_count'] = session.count
            try:
                run_checks(session, plan(session.count, only), pause_seconds=pause_seconds,
                           sleep=sleep, echo=echo, results=report['results'])
                report['result'] = 'complete'
            except Stop as stop:
                report['result'] = 'stopped'; report['stop_reason'] = str(stop)
            except GuardRefused:
                report['result'] = 'guard_refused'
                raise
        finally:
            session.close()
        report['commands_sent'] = sorted({hex(word) for word in guard.sent})
    return report


def _outside_repo(path):
    resolved = Path(path).resolve()
    return resolved != ROOT and ROOT not in resolved.parents


def summarize(captures, date, audit):
    """Merge the day's reports into a per-family audit: outcome classes only."""
    folder = Path(captures) / ('ezviz_alternatives_' + date.replace('-', ''))
    models = {}
    for path in sorted(folder.glob('report_*.json')):
        report = json.loads(path.read_text(encoding='utf-8'))
        entry = models.setdefault(report['family'], {'runs': 0, 'results': {}})
        entry['runs'] += 1
        for result in report['results']:
            key = '%s %s%s' % (result['kind'], result['name'], ' lens%s' % result['lens'] if result.get('lens') else '')
            outcome = result.get('lens_verdict') or result.get('outcome') or result['shapes'][0]['outcome']
            names = result.get('keys') or result.get('children') or []
            entry['results'][key] = {'outcome': outcome, 'names': names[:32], 'gap': result['gap']}
    document = {'date': date, 'tool': 'tools/ezviz_alternatives_check.py', 'raw_data': 'none recorded',
                'scope': 'read-only LAN alternatives probe, native path only, owner go-ahead', 'models': models}
    Path(audit).write_text(json.dumps(document, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    return document


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('action', choices=('plan', 'run', 'summarize'))
    parser.add_argument('--ini'); parser.add_argument('--camera'); parser.add_argument('--captures')
    parser.add_argument('--pause', type=float, default=1.5); parser.add_argument('--only')
    parser.add_argument('--date'); parser.add_argument('--audit')
    args = parser.parse_args(argv)
    only = tuple(args.only.split(',')) if args.only else None
    if only and set(only) - {'isapi', 'config'}:
        parser.error('--only accepts isapi,config')
    if args.action == 'plan':
        for step in plan(2, only):
            print(*step)
        return 0
    if not args.captures or not _outside_repo(args.captures):
        parser.error('--captures must be a folder outside the repository')
    if args.action == 'summarize':
        if not (args.date and args.audit):
            parser.error('summarize needs --date and --audit')
        summarize(args.captures, args.date, args.audit)
        return 0
    if not (args.ini and args.camera):
        parser.error('run needs --ini and --camera')
    if args.pause < MIN_PAUSE:
        parser.error('pause below 1 s refused')
    _, row = load_row(args.ini, args.camera)
    report = probe_camera(row, pause_seconds=args.pause, only=only)
    folder = Path(args.captures) / ('ezviz_alternatives_' + datetime.now().strftime('%Y%m%d'))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ('report_%s_%s.json' % (report['family'], datetime.now().strftime('%H%M%S')))
    path.write_text(json.dumps(report, indent=1, sort_keys=True), encoding='utf-8')
    print('report:', path.name, 'result:', report['result'])
    return 0 if report['result'] == 'complete' else 1


if __name__ == '__main__':
    raise SystemExit(main())
