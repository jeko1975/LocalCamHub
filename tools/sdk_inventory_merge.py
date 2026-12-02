# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Merge per-family coverage files into docs/sdk-api-inventory.json.

NOT part of the runtime package. Inputs: docs/coverage/<family>.json written by the
family work (lists of {name, kind, status, evidence, module, blocker}). Rules:

* every inventory entry gets its ``family`` (tools/sdk_families.py) and a
  ``coverage`` class: verified_physical, compared_sdk, implemented,
  not_applicable, not_done;
* the stronger of the existing evidence and the new one is kept, never a weaker
  one; a replaced legacy status is preserved in ``previous_status``;
* other-device families without a coverage file are classified with a stated
  reason (see OTHER_DEVICE_REASON); nothing is called complete.

    python tools/sdk_inventory_merge.py            # rewrite the inventory
    python tools/sdk_inventory_merge.py --check    # report only
"""
import argparse
import collections
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import sdk_families as families  # noqa: E402

COVERAGE_DIR = ROOT / 'docs' / 'coverage'
RANK = families.RANK
coverage_class = families.coverage_class

# Families whose devices the owner does not have (C6N/H8c/C90 IP cameras only).
OTHER_DEVICE_REASON = {
    'nvr_storage': 'NVR/DVR storage, RAID, IP-SAN and IP-channel management: the owner has no NVR/DVR; the cameras declare SD storage only.',
    'matrix_decoder': 'Matrix, decoder, video wall, LED and screen controllers: no such device on the owner network.',
    'access_intercom': 'Access control, intercom and door-bell devices: none on the owner network.',
    'thermal': 'Thermography and fire detection: the C6N/H8c/C90 are not thermal cameras.',
    'its_traffic': 'ITS/traffic, vehicle, parking and people-counting products: none on the owner network.',
    'alarm_host': 'Alarm control panels: none on the owner network.',
    'inquest_court': 'Interrogation/court recorders: none on the owner network.',
    'card_ddraw': 'Capture cards (_Card) and DirectDraw display: not present and not used by a headless server.',
}
# Families that might apply to the cameras but are not declared: stay not_done.
UNDECLARED_REASON = {
    'vca_analytics': 'VCA/smart analytics: VcaDevAbility was not answered by the sampled cameras; support unverified, needs a read after the owner go-ahead.',
    'face_db': 'Face/snapshot databases: not declared by the sampled cameras; support unverified.',
    'other_device': 'Miscellaneous device-specific commands: not declared by the sampled cameras; support unverified.',
}


# Coverage files of the first family round (2026-11-27). Later rounds write their own
# files; at equal coverage class an entry from a later-round file replaces a first-round one
# (its evidence or measured blocker is newer), whatever the alphabetical order of the files.
FIRST_ROUND = frozenset({'ability.json', 'alarm.json', 'audio.json', 'audio_extra.json', 'config.json',
                         'maintenance.json', 'playback.json', 'preview.json', 'ptz.json', 'runtime.json',
                         'serial.json', 'session.json'})


def load_coverage():
    entries = {}
    for path in sorted(COVERAGE_DIR.glob('*.json')):
        for item in json.loads(path.read_text(encoding='utf-8')):
            key = (item['kind'], item['name'])
            if key in entries:
                old_rank = RANK[coverage_class(entries[key]['status'])]; new_rank = RANK[coverage_class(item['status'])]
                later_round = entries[key]['source'] in FIRST_ROUND and path.name not in FIRST_ROUND
                if old_rank > new_rank or (old_rank == new_rank and not later_round):
                    continue
            entries[key] = dict(item, source=path.name)
    return entries


def merge(data, coverage):
    report = collections.Counter()
    rows = [('function', item) for item in data['functions']] + [('command', item) for item in data['configuration_commands']]
    seen = set()
    for kind, item in rows:
        rules = families.FUNCTION_RULES if kind == 'function' else families.COMMAND_RULES
        family = families.classify(item['name'], rules); item['family'] = family
        current = item.get('status', 'not_audited'); current_class = coverage_class(current)
        new = coverage.get((kind, item['name'])); seen.add((kind, item['name']))
        same_class_newer = (new and current in families.LEGACY and new['status'] in families.NEW
                            and RANK[coverage_class(new['status'])] == RANK[current_class])
        if new and (RANK[coverage_class(new['status'])] > RANK[current_class] or same_class_newer):
            # Stronger evidence, or the same class with a current status and evidence in place of
            # an October legacy status (e.g. today's physical check over an older sample audit).
            if current != 'not_audited':
                item['previous_status'] = current; item['previous_evidence'] = item.get('evidence')
            item['status'] = new['status']; item['evidence'] = new.get('evidence', '')
            for field in ('module', 'blocker'):
                if new.get(field):
                    item[field] = new[field]
            report['updated'] += 1
        elif new and new.get('blocker') and current_class == 'not_done':
            # Still not done: the family work's measured blocker replaces an older or generic
            # one (e.g. "not declared by the sampled cameras").
            item['blocker'] = new['blocker']
        elif new and new.get('blocker') and current_class != 'verified_physical':
            item.setdefault('blocker', new['blocker'])
        elif not new and current == 'not_audited':
            if family in OTHER_DEVICE_REASON:
                item['status'] = 'not_applicable_available_devices'; item['evidence'] = OTHER_DEVICE_REASON[family]
                item['blocker'] = 'Needs a device of this family to implement and verify; not needed for the owner cameras.'
                report['other_device_not_applicable'] += 1
            elif family in UNDECLARED_REASON:
                item['status'] = 'not_done'; item['evidence'] = 'No native implementation.'; item['blocker'] = UNDECLARED_REASON[family]
                report['undeclared_not_done'] += 1
            else:
                item['status'] = 'not_done'; item['evidence'] = 'No native implementation.'
                item.setdefault('blocker', 'No coverage entry from the family work.')
                report['family_missing_entry'] += 1
        item['coverage'] = coverage_class(item['status'])
    unknown = sorted(set(coverage) - seen)
    data['status_counts'] = dict(collections.Counter(item['status'] for item in data['functions']))
    data['configuration_status_counts'] = dict(collections.Counter(item['status'] for item in data['configuration_commands']))
    data['coverage_counts'] = {
        'functions': dict(collections.Counter(item['coverage'] for item in data['functions'])),
        'configuration_commands': dict(collections.Counter(item['coverage'] for item in data['configuration_commands']))}
    data['full_api_equivalence_verified'] = 0
    return report, unknown


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    data = families.load(); coverage = load_coverage(); report, unknown = merge(data, coverage)
    print(dict(report)); print('coverage', data['coverage_counts'])
    if unknown:
        print('names in coverage files but not in the inventory:', unknown[:20], len(unknown))
    if not args.check:
        families.INVENTORY.write_text(json.dumps(data, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
    return 0


if __name__ == '__main__':
    sys.exit(main())
