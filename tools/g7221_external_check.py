# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run check of an external G.722.1 (Siren 7, 16 kbit/s) pipe program.

NOT part of the runtime package. Runs the program, through the pipe protocol of
camera_native_g7221_external, on the synthetic inputs of
test_g7221_sdk_fixtures.json and reports which encoder/decoder streams are
bit-identical to the HCNetSDK DLL. No DLL, camera, network or audio device.

    python tools/g7221_external_check.py --executable <absolute path outside the repo> [--arg ARG ...] [--json]

Exit code 0 only when every comparable stream matches.
"""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from localcamhub_app.cameras.hikvision import camera_native_g7221_external as ext  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--executable', required=True)
    parser.add_argument('--arg', action='append', default=[], help='fixed argument passed to the program')
    parser.add_argument('--fixtures', default=str(ROOT / 'tests' / 'fixtures' / 'test_g7221_sdk_fixtures.json'))
    parser.add_argument('--timeout', type=float, default=ext.DEFAULT_TIMEOUT)
    parser.add_argument('--json', action='store_true', help='print the full report as JSON')
    args = parser.parse_args(argv)
    try:
        report = ext.verify_against_sdk_fixtures(args.executable, args.fixtures, arguments=args.arg, timeout=args.timeout)
    except ext.G7221ExternalError as error:
        print('refused:', error)
        return 2
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print('program:', report['program_id'])
        for section in ('encoder', 'decoder_first_packet', 'decoder_of_encoded', 'decoder'):
            for item in report[section]:
                state = {True: 'MATCH', False: 'differs', None: 'not comparable'}[item['match']]
                detail = item.get('error') or item.get('reason') or (
                    'first differing call %s' % item['first_mismatching_call'] if item.get('first_mismatching_call') is not None else '')
                print('%-22s %-16s %-14s %s' % (section, item['name'], state, detail))
        print('matched %d of %d comparable streams; bit-exact: %s' % (report['matched'], report['checked'], report['bit_exact']))
    return 0 if report['bit_exact'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
