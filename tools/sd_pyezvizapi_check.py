# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run, read-only microSD check for the pyEzvizApi comparison (search + one short clip).

NOT part of the runtime package, never imported by production code, never run by tests.
Only the coordinator/owner runs ``locate`` and ``clip``, one camera at a time, after an
explicit go-ahead; ``plan`` is offline. Commands sent: login (0x10000), camera clock
(0x20500), file search (0x111040), download OPEN/START/keepalive (0x30102/0x30103/0x30109)
and logout (0x10100) - every other command word is refused before sending. Nothing is
written to the camera. Prints numbers and enums only (no names, credentials, addresses).

    python tools/sd_pyezvizapi_check.py plan
    python tools/sd_pyezvizapi_check.py locate --ini <ip_cameras.ini> --camera <name> \
        [--archive-db <archive database>] [--log <gateway log> ...] --day 2026-10-24 [--day ...]
    python tools/sd_pyezvizapi_check.py clip --ini <ip_cameras.ini> --camera <name> \
        --day 2026-11-26 --seconds 10 [--edge start|tail] --work <folder outside the repo>

``locate`` re-runs the production search (native_recordings.list_events) for each day and
prints, for every archived ``incomplete_transfer`` id it can recompute, where that chunk
lies in its SD file (camera_native_sd_improvements.edge_chunk_profile). ``clip`` downloads
one window of at most 20 s through camera_native_sd_improvements.receive_by_time on the
production session, inspects the MPEG-PS framing, prints the reports and deletes the file.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, time as dtime, timedelta, timezone
import hashlib
import json
import re
from pathlib import Path
import sqlite3
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'tools'))
from localcamhub_app.cameras.hikvision import camera_native as native  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_sd_improvements as sdi  # noqa: E402
from localcamhub_app.cameras import native_recordings as recordings  # noqa: E402
from physical_read_check import load_row  # noqa: E402

ALLOWED = frozenset({0x10000, 0x20500, 0x111040, 0x30102, 0x30103, 0x30109, 0x10100, 0x10200})
# Site-specific exclusions live outside the repository, in sd_check_guards.json next to the
# --ini file: {"never": ["camera-name"], "quiet": ["camera-name", "16:55", "17:40"]}.
# Without that file every camera is refused (fail closed).
NEVER = None
QUIET = None
GUARDS_FILE = 'sd_check_guards.json'
MAX_CLIP_SECONDS = 20
UTC = timezone.utc


def load_guards(ini):
    """Read the exclusions from sd_check_guards.json next to the ini; refuse without it."""
    global NEVER, QUIET
    path = Path(ini).resolve().with_name(GUARDS_FILE)
    if not path.is_file():
        raise SystemExit(f'{GUARDS_FILE} missing next to the ini: no camera is contacted without the exclusion list.')
    data = json.loads(path.read_text(encoding='utf-8'))
    quiet = data.get('quiet') or ['', '00:00', '00:00']
    NEVER = tuple(data.get('never') or ())
    QUIET = (quiet[0], dtime.fromisoformat(quiet[1]), dtime.fromisoformat(quiet[2]))


def guard(name, now=None):
    if NEVER is None or QUIET is None:
        raise SystemExit('Exclusion list not loaded: no camera is contacted.')
    if name in NEVER:
        raise SystemExit('This camera is excluded from physical checks.')
    now = (now or datetime.now()).time()
    if name == QUIET[0] and QUIET[1] <= now <= QUIET[2]:
        raise SystemExit(f'This camera is excluded between {QUIET[1]:%H:%M} and {QUIET[2]:%H:%M}.')


@contextmanager
def read_only_commands():
    """Refuse any command word outside ALLOWED before it is serialized."""
    original = native.Session.command

    def command(self, number, tail=b''):
        if number not in ALLOWED:
            raise SystemExit('guard_refused: command 0x%x is not read-only.' % number)
        return original(self, number, tail)
    native.Session.command = command
    from localcamhub_app.cameras.hikvision import camera_native_session_v2 as v2
    original_v2 = v2.SessionV2.command

    def command_v2(self, number, tail=b''):
        if number not in ALLOWED:
            raise SystemExit('guard_refused: command 0x%x is not read-only.' % number)
        return original_v2(self, number, tail)
    v2.SessionV2.command = command_v2
    try:
        yield
    finally:
        v2.SessionV2.command = original_v2
        native.Session.command = original


def day_window(day):
    start = datetime.combine(datetime.strptime(day, '%Y-%m-%d').date(), dtime()).astimezone(UTC)
    return start, start + timedelta(days=1)


def readonly_uri(database):
    """SQLite read-only URI for a local, mapped-drive or UNC path.

    ``Path.resolve()`` turns a mapped network drive into ``\\\\host\\share\\...`` and
    ``as_uri()`` then yields ``file://host/share/...``, whose authority SQLite refuses
    ("invalid uri authority"). The drive letter is therefore kept (no resolve), and a UNC
    path is written with an empty authority and a ``//host/share`` path."""
    import os
    from urllib.parse import quote
    path = os.path.abspath(os.fspath(database)).replace('\\', '/')
    if path.startswith('//'):
        prefix = 'file://'                      # file:////host/share/... (empty authority)
    elif len(path) > 1 and path[1] == ':':
        prefix = 'file:///'                     # file:///S:/folder/db.sqlite3
    else:
        prefix = 'file://'                      # POSIX absolute path: file:///folder/db
    return prefix + quote(path, safe='/:') + '?mode=ro'


def failed_ids(database=None, logs=(), camera=None, reason='incomplete_transfer'):
    """Archive ids of failed downloads: manual replays are in ``replay_failures`` of the
    archive database (read-only open); periodic ones only in the gateway log lines
    ``archive_download_failed camera=<key> id=<id> ... reason=<reason>``."""
    found = set()
    if database:
        db = sqlite3.connect(readonly_uri(database), uri=True)
        try:
            found |= {row[0] for row in db.execute('SELECT id FROM replay_failures WHERE reason=?', (reason,))}
        finally:
            db.close()                          # `with` only commits; it does not close
    pattern = re.compile(r'archive_download_failed camera=(\S+) id=([0-9a-f]{64}) .*reason=(\w+)')
    for log in logs:
        with open(log, encoding='utf-8', errors='replace') as source:
            for line in source:
                match = pattern.search(line)
                if match and match.group(3) == reason and (camera is None or match.group(1) == camera):
                    found.add(match.group(2))
    return found


def locate(args):
    load_guards(args.ini); name, row = load_row(args.ini, args.camera); guard(name)
    key = args.archive_key or name; wanted = failed_ids(args.archive_db, args.log or (), key)
    print('failed ids in the ledger:', len(wanted))
    found = []
    with read_only_commands():
        for day in args.day:
            start, end = day_window(day)
            events = recordings.list_events(row, start, end)
            for event in events:
                if hashlib.sha256((key + event['id']).encode()).hexdigest() in wanted:
                    found.append({'day': day, **sdi.edge_chunk_profile(event)})
            time.sleep(args.pause)
    for item in found:
        print(json.dumps(item, sort_keys=True))
    print('located %d of %d (others: other days, other cameras or overwritten on the card)' % (len(found), len(wanted)))


def clip(args):
    load_guards(args.ini); name, row = load_row(args.ini, args.camera); guard(name)
    if not 1 <= args.seconds <= MAX_CLIP_SECONDS:
        raise SystemExit('Clip length must be 1..%d s.' % MAX_CLIP_SECONDS)
    start, end = day_window(args.day)
    with read_only_commands():
        events = recordings.list_events(row, start, end)
        print('search: %d chunks' % len(events))
        if not events:
            return 1
        event = events[len(events) // 2]
        if args.edge == 'tail':
            event = next((e for e in events if e['end'] == e['native_end']), event)
            window_end = recordings.instant(event['end']); window_start = window_end - timedelta(seconds=args.seconds)
        else:
            window_start = recordings.instant(event['start']); window_end = window_start + timedelta(seconds=args.seconds)
        time.sleep(args.pause)
        work = Path(args.work).resolve()
        if ROOT in work.parents or work == ROOT:
            raise SystemExit('Work folder must be outside the repository.')
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as folder:
            target = Path(folder) / 'clip.raw'; outcome = {}
            device = recordings.Session(row, deadline=time.monotonic() + 120)
            device.login()
            try:
                delta = recordings.skew(device)
                report = sdi.receive_by_time(device, int(event['channel']), (window_start + delta).astimezone(),
                                             (window_end + delta).astimezone(), target, 200 * 1024 ** 2)
                outcome['transfer'] = report.diagnostic()
                ps = sdi.inspect_program_stream(target, offset=report.header.header_size)
                outcome['program_stream'] = ps.diagnostic()
                outcome['coverage'] = sdi.coverage(ps, float(args.seconds))
            except native.NativeError as error:
                outcome['error_class'] = type(error).__name__
                outcome['transfer'] = getattr(error, 'sd_transfer_report', None)
                outcome['download_diagnostic'] = getattr(error, 'download_diagnostic', None)
            finally:
                outcome['logout'] = sdi.close_releasing(device).__dict__
                outcome['login_serial_known'] = sdi.login_serial(device) is not None
                target.unlink(missing_ok=True)
            outcome['edge'] = args.edge; outcome['seconds'] = args.seconds
            outcome['chunk'] = sdi.edge_chunk_profile(event)
        print(json.dumps(outcome, sort_keys=True, default=str))
        print('clip file deleted')
    return 0


def plan(_args):
    print(__doc__)
    print('Steps: 1) locate on the target camera for the days of the 8 failures (search only);\n'
          '2) clip --seconds 10 on one camera (middle of a chunk); 3) only if 2) is complete:\n'
          'clip --edge tail --seconds 2 on the same camera (short chunk at a file end).\n'
          'Stop at the first error, unreachable camera or guard_refused.')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    sub.add_parser('plan')
    for mode in ('locate', 'clip'):
        p = sub.add_parser(mode)
        p.add_argument('--ini', required=True); p.add_argument('--camera', required=True)
        p.add_argument('--pause', type=float, default=1.5)
        if mode == 'locate':
            p.add_argument('--archive-db'); p.add_argument('--log', action='append', help='gateway log file(s) with archive_download_failed lines')
            p.add_argument('--day', action='append', required=True)
            p.add_argument('--archive-key', help='archive camera key when it differs from the ini section name')
        else:
            p.add_argument('--day', required=True); p.add_argument('--seconds', type=int, default=10)
            p.add_argument('--edge', choices=('start', 'tail'), default='start'); p.add_argument('--work', required=True)
    args = parser.parse_args(argv)
    return {'plan': plan, 'locate': locate, 'clip': clip}[args.mode](args) or 0


if __name__ == '__main__':
    raise SystemExit(main())
