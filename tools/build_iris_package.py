# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Build the stand-alone IrisOpenVideoLib tree from this repository.

Owner decision 2026-12-02: the camera library is published on its own under Apache-2.0,
as the package `iris`, copied from the `camera_native_*` modules here. LocalCamHub keeps
its own copies until the migration in docs/LIBRARY_ARCHITECTURE.md moves the callers.

    python tools/build_iris_package.py OUT_DIR

OUT_DIR must not exist or be empty: the script never deletes anything. The copy drops the
optional vendor SDK adapter (ctypes calls, `sd_recordings`, `camera_backend`): the library
speaks the camera protocols in Python only. Tests that need LocalCamHub application modules,
the SDK adapter or `tools/` are left out; the others run with `python -m unittest discover -s tests`.
"""
import argparse
import ast
from pathlib import Path
import re
import shutil
import sys

ROOT = Path(__file__).resolve().parent.parent
APP_PACKAGE = 'localcamhub_app'
APP_DIR = ROOT / APP_PACKAGE
CAMERAS_DIR = APP_DIR / 'cameras'
TEST_DIR = ROOT / 'tests'
FIXTURE_DIR = TEST_DIR / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
from check_public_tree import PRIVATE  # noqa: E402  same encoded list as the public tree check
GPL = 'LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception'


def target_of(stem):
    """Package path of a library module, or None when it stays in the application."""
    if stem == 'camera_native':
        return 'iris.hikvision.native'
    if stem.startswith('camera_native_'):
        return 'iris.hikvision.' + stem[len('camera_native_'):]
    return {'camera_onvif': 'iris.onvif.device', 'camera_snapshot': 'iris.onvif.snapshot',
            'camera_discovery': 'iris.discovery', 'camera_control': 'iris.hikvision.settings_groups',
            'sd_recordings': 'iris.core.errors'}.get(stem)


def library_sources():
    paths = sorted((CAMERAS_DIR / 'hikvision').glob('camera_native*.py'))
    paths.extend(CAMERAS_DIR / f'{name}.py' for name in ('camera_onvif', 'camera_snapshot', 'camera_discovery'))
    return {path.stem: path for path in paths}


def app_modules():
    """Map dotted LocalCamHub module names to the stems used for export rules."""
    return {'.'.join(path.relative_to(ROOT).with_suffix('').parts): path.stem
            for path in APP_DIR.rglob('*.py') if path.stem != '__init__'}


def app_references(source, module_names):
    """Normalize absolute LocalCamHub imports and string references for export."""
    package_ref = rf'{APP_PACKAGE}\b(?:\.\w+)*'

    def from_module(match):
        name = module_names.get(match[2])
        return f'{match[1]}from {name} import' if name else match[0]

    source = re.sub(rf'^([ \t]*)from ({package_ref}) import\b', from_module, source, flags=re.M)

    def from_package(match):
        name = module_names.get(f'{match[2]}.{match[3]}')
        return f'{match[1]}import {name}{match[4] or ""}' if name else match[0]

    source = re.sub(rf'^([ \t]*)from ({package_ref}) import (\w+)( as \w+)?(?=[ \t]*(?:#.*)?$)',
                    from_package, source, flags=re.M)

    def quoted(match):
        dotted = match[2]
        if not dotted.endswith('.py'):
            module = dotted
            while '.' in module:
                if module in module_names:
                    return match[1] + module_names[module] + dotted[len(module):]
                module = module.rsplit('.', 1)[0]
        return match[0]

    return re.sub(rf"""(['"])({package_ref})(?=['"])""", quoted, source)


def rewrite(source, module_names):
    """Point imports and dotted string references at the package."""
    source = app_references(source, module_names)

    def module(match):
        indent, name, alias = match.group(1), match.group(2), match.group(3)
        target = target_of(name)
        if not target:
            return match.group(0)
        package, leaf = target.rsplit('.', 1)
        return f'{indent}from {package} import {leaf} as {alias or name}'
    source = re.sub(r'^([ \t]*)import (camera_native\w*|camera_onvif|camera_snapshot|camera_discovery|camera_control|sd_recordings)'
                    r'(?: as (\w+))?(?=[ \t]*(?:#.*)?$)', module, source, flags=re.M)

    def from_import(match):
        target = target_of(match.group(2))
        return f'{match.group(1)}from {target} import' if target else match.group(0)
    source = re.sub(r'^([ \t]*)from (camera_native\w*|camera_onvif|camera_snapshot|camera_discovery|camera_control|sd_recordings) import',
                    from_import, source, flags=re.M)

    def quoted(match):
        quote, name, tail = match.group(1), match.group(2), match.group(3)
        target = target_of(name)
        return f'{quote}{target}{tail}' if target and tail != '.py' else match.group(0)
    source = re.sub(r"""(['"])(camera_native\w*|camera_onvif|camera_snapshot|camera_discovery|camera_control|sd_recordings)(\.py|['".])""",
                    quoted, source)
    imports = set(re.findall(r'^[ \t]*(?:import|from) (\w+)', source, flags=re.M))
    remaining = imports & ({APP_PACKAGE} | set(module_names.values()))
    if remaining:
        raise SystemExit(f'LocalCamHub dependencies left in export: {", ".join(sorted(remaining))}')
    return source


def relicense(source, name):
    if GPL not in source:
        if 'SPDX-License-Identifier' not in source[:400]:
            source = '# SPDX-License-Identifier: Apache-2.0\n' + source
        return source
    lines = source.split('\n')
    for index, line in enumerate(lines[:5]):
        if GPL not in line:
            continue
        if line.startswith('# SPDX-License-Identifier:'):
            lines[index] = '# SPDX-License-Identifier: Apache-2.0'
        elif line.startswith('# Copyright'):
            lines[index] = '# Copyright (C) 2026 IrisOpenVideoLib contributors; SPDX-License-Identifier: Apache-2.0'
        else:
            raise SystemExit(f'{name}: unexpected license line {line!r}')
        lines[:5] = [re.sub(r'^# Copyright \([cC]\) 2026 LocalCamHub contributors$', '# Copyright (C) 2026 IrisOpenVideoLib contributors', l)
                     for l in lines[:5]]
        source = '\n'.join(lines)
        if GPL in source:
            raise SystemExit(f'{name}: the GPL identifier appears again after the header')
        return source
    raise SystemExit(f'{name}: license header not in the first lines')


ERRORS = '''# Copyright (C) 2026 IrisOpenVideoLib contributors; SPDX-License-Identifier: Apache-2.0
"""Errors shared by every driver.

RecordingError: the camera refused or the reply was not one of the measured shapes;
nothing is retried. RetryableRecordingError: the operation did not reach the camera or
the camera said to try again later; the caller may retry.
"""


class RecordingError(RuntimeError):
    pass


class RetryableRecordingError(RecordingError):
    pass
'''


def settings_groups(module_names):
    """camera_control without the SDK adapter: schema, encode/decode, native group state and save."""
    source = app_references((CAMERAS_DIR / 'camera_control.py').read_text(encoding='utf-8'), module_names)
    tree = ast.parse(source)
    lines = source.split('\n')
    drop = {'signatures', 'settings_path', '_settings_session', 'run'}
    spans = [(n.lineno - 1, n.end_lineno) for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in drop]
    for start, end in sorted(spans, reverse=True):
        del lines[start:end]
    source = '\n'.join(lines)
    replacements = [
        ('"""Parametri locali Python: schema per modello, scritture parziali e verifica riletta."""',
         '"""Settings groups of the Hikvision/EZVIZ driver: schema per model, partial writes and read-back check.\n\n'
         'Works on a native settings session (iris.hikvision.control_session.session). Copied from\n'
         'LocalCamHub camera_control without the optional vendor SDK adapter."""'),
        ('import ctypes as C\n', ''),
        ('import camera_backend\n', ''),
        ('import sd_recordings as sd\n', 'from iris.core import errors as sd\n'),
        ('from camera_onvif import Onvif\n', ''),
        ('# Native settings session with SDK-equivalent messages: per-group default (NATIVE_DEFAULT_GROUPS)\n'
         '# and run(..., _native_settings=True) for the owner\'s test tools.\n'
         'from camera_native_control_session import session as settings_session\n', ''),
    ]
    for old, new in replacements:
        if old not in source:
            raise SystemExit(f'camera_control.py changed: {old[:60]!r} not found')
        source = source.replace(old, new, 1)
    native_only = [
        (r'(def read_blob\(lib,uid,group,channel\):\n    if getattr\(lib,"native_protocol",False\):return lib.read_blob\(group,channel\)\n)(?:    .*\n)+?(?=\n)',
         r'\1    raise sd.RecordingError("Only native settings sessions are supported.")\n'),
        (r'(def ability\(lib,uid,code,root,channel\):\n    if getattr\(lib,"native_protocol",False\):return lib.ability\(code,root,channel\)\n)(?:    .*\n)+?(?=\n)',
         r'\1    raise sd.RecordingError("Only native settings sessions are supported.")\n'),
        (r"        if native:lib.write_blob\(key,channel,current,bytes\(raw\)\)\n        else:\n            buf=.*\n            if not lib.NET_DVR_SetDVRConfig.*\n",
         "        if not native:raise sd.RecordingError('Only native settings sessions are supported.')\n        lib.write_blob(key,channel,current,bytes(raw))\n"),
    ]
    for pattern, replacement in native_only:
        source, count = re.subn(pattern, replacement, source, count=1)
        if count != 1:
            raise SystemExit(f'camera_control.py changed: {pattern[:50]!r} not matched')
    if 'NET_DVR' in source or re.search(r'\bC\.', source):
        raise SystemExit('settings_groups still contains SDK calls')
    return relicense(source, 'camera_control.py')


LOCALCAMHUB = 'https://github.com/jeko1975/LocalCamHub'

PYPROJECT = '''[build-system]
requires = ["setuptools>=77"]
build-backend = "setuptools.build_meta"

[project]
name = "irisopenvideolib"
version = "0.1.0"
description = "Open multi-brand IP camera library: discovery, live, PTZ, settings, microSD, events and audio on your LAN, no vendor SDK"
license = "Apache-2.0"
license-files = ["LICENSE", "NOTICE", "third_party/pyezvizapi/LICENSE", "third_party/pyezvizapi/NOTICE"]
readme = "README.md"
requires-python = ">=3.12"
dependencies = ["cryptography>=42"]

[project.optional-dependencies]
snapshot = ["Pillow>=10"]
test = ["Pillow>=10", "tzdata"]

[project.urls]
Source = "https://github.com/jeko1975/IrisOpenVideoLib"
Application = "https://github.com/jeko1975/LocalCamHub"

[tool.setuptools.packages.find]
include = ["iris*"]
'''

NOTICE = '''IrisOpenVideoLib
Copyright (C) 2026 IrisOpenVideoLib contributors

Licensed under the Apache License, Version 2.0 (see LICENSE).

The code was first developed inside LocalCamHub (https://github.com/jeko1975/LocalCamHub),
where the same modules are distributed under that project's license. Its rightsholders
released this copy under Apache-2.0 on 2026-12-02.

Portions are adapted from pyEzvizApi (Apache-2.0); see third_party/pyezvizapi/NOTICE.
No vendor SDK, header, library, key, credential or camera recording is included.
Brand names are used only to state compatibility.
'''

GITIGNORE = '__pycache__/\n*.egg-info/\nbuild/\ndist/\n.venv/\n'


def readme():
    text = (ROOT / 'iris' / 'README.md').read_text(encoding='utf-8').replace('\r\n', '\n')
    status_start = text.index('> **Status:')
    status_end = text.index('\n\n', status_start)
    text = text[:status_start] + ('> **Status: pre-release (0.1).** The code was extracted from\n'
                                  f'> [LocalCamHub]({LOCALCAMHUB}), where it runs today. Interfaces may\n'
                                  '> still change before 1.0; messages are partly in Italian.') + text[status_end:]
    arch_start = text.index('The layout above is the target.')
    arch_end = text.index('\n\n', arch_start)
    text = text[:arch_start] + (
        'Today the package contains `iris/core` (errors), `iris/hikvision` (native protocol,\n'
        'ISAPI over the native tunnel, settings groups), `iris/onvif` (device, media, PTZ and\n'
        'snapshot) and `iris/discovery`. `rtsp/` and `tapo/` follow. The migration plan is in\n'
        f'[LIBRARY_ARCHITECTURE.md]({LOCALCAMHUB}/blob/main/docs/LIBRARY_ARCHITECTURE.md).') + text[arch_end:]
    lic_start = text.index('## License\n')
    lic_end = text.index('\nIrisOpenVideoLib is an independent project', lic_start)
    text = text[:lic_start] + (
        '## Development\n\n'
        '```\npip install -e .[test]\npython -m unittest discover -s tests\n```\n\n'
        'Tests use fake devices and recorded replies only; they never contact a camera.\n\n'
        '## License\n\n'
        'Apache License 2.0: see [LICENSE](LICENSE) and [NOTICE](NOTICE). Some helpers are\n'
        'adapted from pyEzvizApi (Apache-2.0); attribution in\n'
        '[third_party/pyezvizapi/NOTICE](third_party/pyezvizapi/NOTICE).\n') + text[lic_end:]
    if '](../' in text:
        raise SystemExit('README still links outside the library')
    return text


# Tests that exercise the SDK adapter, the application, capture tools or the source files
# of LocalCamHub stay there.
BLOCKED = re.compile(r"""['"]tools['"]|sd_recordings_sdk|sdk_error|['"]library['"]|settings_session|signatures|settings_path"""
                     r"""|native_recordings|['"]docs['"]|camera_native\w*\.py|__file__\)\.read_text|with_suffix\(['"]\.py"""
                     r"""|['"]session['"]|errors=['"]replace['"]|native_(?:control|ptz|sd)_test_support""")


def test_candidates(library, module_names):
    support = {p.stem for p in TEST_DIR.glob('*test_support.py')}
    local = {APP_PACKAGE, *module_names.values()}
    local.update(p.stem for p in TEST_DIR.glob('*.py'))
    chosen = {}
    for path in sorted(TEST_DIR.glob('test_*.py')):
        text = app_references(path.read_text(encoding='utf-8'), module_names)
        tree = ast.parse(text)
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {a.name.split('.')[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split('.')[0])
        names |= set(re.findall(r"import_module\(['\"](\w+)", text))
        names &= local
        if not names & set(library) or BLOCKED.search(text):
            continue
        chosen[path.stem] = names
    # Keep a test only when every local module it needs is in the library, a support module
    # or another kept test (fixed point).
    changed = True
    while changed:
        changed = False
        for stem, names in list(chosen.items()):
            ok = all(n in library or n == stem or n in chosen or n in support or n in ('camera_control', 'sd_recordings') for n in names)
            if not ok:
                del chosen[stem]
                changed = True
    blocked_support = {n for n in support if BLOCKED.search((TEST_DIR / f'{n}.py').read_text(encoding='utf-8'))}
    changed = True
    while changed:
        changed = False
        for stem, names in list(chosen.items()):
            if names & blocked_support or any(n in chosen and n != stem and n not in chosen for n in names):
                del chosen[stem]
                changed = True
        for stem, names in list(chosen.items()):
            if any(n.startswith('test_') and n != stem and n not in chosen for n in names):
                del chosen[stem]
                changed = True
    used_support = {n for names in chosen.values() for n in names if n in support}
    return sorted(chosen), sorted(used_support)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('out', type=Path)
    parser.add_argument('--skip-tests', action='append', default=[], help='test module to leave out (repeatable)')
    args = parser.parse_args(argv)
    out = args.out.resolve()
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f'{out} is not empty: choose a new folder')
    if ROOT in out.parents or out == ROOT:
        raise SystemExit('the output must be outside this repository')
    library = library_sources()
    module_names = app_modules()
    files = {}
    for stem, path in library.items():
        target = target_of(stem)
        text = path.read_text(encoding='utf-8')
        if stem == 'camera_native_g7221_external':
            app_root = 'ROOT = Path(__file__).resolve().parents[3]\n'
            if app_root not in text:
                raise SystemExit(f'{path.name}: application root expression changed')
            text = text.replace(app_root, 'ROOT = Path(__file__).resolve().parents[2]\n', 1)
        files[Path(*target.split('.')).with_suffix('.py')] = relicense(rewrite(text, module_names), stem)
    files[Path('iris/hikvision/settings_groups.py')] = rewrite(settings_groups(module_names), module_names)
    files[Path('iris/core/errors.py')] = ERRORS
    for package in ('iris', 'iris/core', 'iris/hikvision', 'iris/onvif'):
        files[Path(package) / '__init__.py'] = '# SPDX-License-Identifier: Apache-2.0\n' + (
            '"""IrisOpenVideoLib: open multi-brand IP camera library."""\n__version__ = "0.1.0"\n' if package == 'iris' else '')
    tests, support = test_candidates(set(library), module_names)
    tests = [t for t in tests if t not in args.skip_tests]
    fixtures = set()
    for stem in tests + support:
        text = (TEST_DIR / f'{stem}.py').read_text(encoding='utf-8')
        names = re.findall(r"['\"](?:fixtures/)?([\w.-]+\.(?:json|hex|bin))['\"]", text)
        fixtures.update(name for name in names if (FIXTURE_DIR / name).is_file())
        files[Path('tests') / f'{stem}.py'] = relicense(rewrite(text, module_names), stem)
    binary = {Path('tests/fixtures') / name: (FIXTURE_DIR / name).read_bytes() for name in sorted(fixtures)}
    files[Path('README.md')] = readme()
    files[Path('pyproject.toml')] = PYPROJECT
    files[Path('NOTICE')] = NOTICE
    files[Path('.gitignore')] = GITIGNORE
    # Same line-ending rules as here: digest-checked fixtures must keep their exact bytes.
    files[Path('.gitattributes')] = (ROOT / '.gitattributes').read_text(encoding='utf-8')
    for rel, text in files.items():
        if PRIVATE.search(text):
            raise SystemExit(f'{rel}: private reference left in the copy')
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8', newline='\n')
    for rel, data in binary.items():
        if PRIVATE.search(data.decode('utf-8', errors='replace')):
            raise SystemExit(f'{rel}: private reference left in the copy')
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_bytes(data)
    for src, dst in (('third_party/pyezvizapi/LICENSE', 'LICENSE'), ('third_party/pyezvizapi/LICENSE', 'third_party/pyezvizapi/LICENSE')):
        (out / dst).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / src, out / dst)
    notice = (ROOT / 'third_party/pyezvizapi/NOTICE').read_text(encoding='utf-8')
    for stem in library:
        target = target_of(stem)
        notice = re.sub(rf'\b{stem}\.py\b', target.replace('.', '/') + '.py', notice)
    (out / 'third_party/pyezvizapi/NOTICE').write_text(notice, encoding='utf-8', newline='\n')
    print(f'{len(library)} modules, {len(tests)} test modules, {len(support)} support modules, {len(fixtures)} fixtures -> {out}')
    print('tests:', ' '.join(tests))


if __name__ == '__main__':
    main(sys.argv[1:])
