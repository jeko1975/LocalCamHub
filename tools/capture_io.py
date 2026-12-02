# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Shared output rules of the bench capture tools (never imported by the runtime package).

* a fixture or generated module is written only after a complete capture, to a temporary
  file in the same folder and then moved over the old one with ``os.replace``: an
  interrupted run never leaves a half-written or partial fixture behind;
* a capture whose bench login failed exits with ``LOGIN_FAILED`` (nonzero) and writes
  nothing.
"""
import json
import os
from pathlib import Path
import sys
import tempfile

LOGIN_FAILED = 2


def write_text_atomic(path, text):
    """Write ``text`` (UTF-8, LF line ends) to ``path`` via a temporary file + os.replace."""
    path = Path(path)
    handle, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(handle, 'wb') as output:
            output.write(text.encode('utf-8'))
            output.flush(); os.fsync(output.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return path


def write_json_atomic(path, data, **dumps):
    """json.dumps(data, **dumps) + newline, written atomically."""
    return write_text_atomic(path, json.dumps(data, **dumps) + '\n')


def write_partial_json(path, data, reason, **dumps):
    """A deliberately partial capture (cases skipped on request) is written only to a NEW
    file: an existing fixture is never replaced by fewer cases. Returns True if written."""
    if Path(path).exists():
        print('Partial capture (%s) NOT written over the existing %s; pass a new --out.' % (reason, path), file=sys.stderr)
        return False
    write_json_atomic(path, data, **dumps)
    return True


def login_failed(error):
    """Report a refused bench login and return the nonzero exit code; nothing is written."""
    print('NOT CAPTURED (bench login failed, nothing written):', error, file=sys.stderr)
    return LOGIN_FAILED
