# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Administrative plate-history deletion with previews and post-commit JPEG GC."""
from datetime import date, datetime, timedelta, timezone
import asyncio
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time


class Changed(ValueError):
    pass


class Denied(PermissionError):
    pass


def cutoff(through, localize=None):
    if not isinstance(through, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', through):
        raise ValueError('Scegliere una data valida.')
    try:
        day = date.fromisoformat(through)
        boundary = datetime.combine(day + timedelta(days=1), datetime.min.time())
    except (OverflowError, ValueError):
        raise ValueError('Scegliere una data valida.') from None
    # Convert each naive local calendar boundary separately through the server OS,
    # rather than applying today's fixed UTC offset to a different date.
    try:
        return (localize(boundary) if localize else boundary.astimezone(timezone.utc)).isoformat(timespec='seconds')
    except (OSError, OverflowError, ValueError):
        raise ValueError('Scegliere una data valida.') from None


class PlateHistory:
    def __init__(self, recognition):
        self.recognition = recognition
        self.tokens = {}
        with recognition.database() as db:
            db.execute('CREATE TABLE IF NOT EXISTS plate_frames (id TEXT PRIMARY KEY,image TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS plate_purge_gc (path TEXT PRIMARY KEY,directory_hash TEXT NOT NULL)')

    def image_path(self, ident):
        if not ident:
            return None
        if not isinstance(ident, str) or not re.fullmatch('[a-f0-9]{64}', ident):
            raise ValueError('Riferimento immagine non valido.')
        archive = self.recognition.archive
        if archive is None:
            raise OSError('Archivio immagini non disponibile.')
        with archive.database() as db:
            row = db.execute('SELECT path,removed FROM files WHERE id=?', (ident,)).fetchone()
        if not row or row[1]:
            return None
        if not row[0].endswith('.jpg'):
            raise ValueError('Riferimento immagine non valido.')
        root = Path(archive.config['directory'])
        if not stat.S_ISDIR(root.stat().st_mode):
            raise OSError('Archivio immagini non disponibile.')
        path = archive.owned_path(root, row[0])
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(mode):
            raise OSError('Immagine non leggibile.')
        return path

    def rows(self, through, missing_screenshots):
        boundary = cutoff(through)
        if type(missing_screenshots) is not bool:
            raise ValueError('Filtro immagini non valido.')
        with self.recognition.database() as db:
            rows = db.execute('SELECT p.id,p.time,COALESCE(m.image,\'\'),COALESCE(f.image,\'\') FROM plates p LEFT JOIN plate_media m ON m.id=p.id LEFT JOIN plate_frames f ON f.id=p.id WHERE julianday(p.time)<julianday(?) ORDER BY p.id', (boundary,)).fetchmany(100001)
        if len(rows) > 100000:
            raise ValueError('Storico oltre il limite: scegliere una data precedente.')
        if not missing_screenshots:
            return rows
        return [row for row in rows if self.image_path(row[2]) is None and self.image_path(row[3]) is None]

    @staticmethod
    def fingerprint(rows):
        return hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest()

    def preview(self, through, missing_screenshots=False, actor='', authorize=None):
        with self.recognition.config_lock:
            if authorize is not None and not authorize():raise Denied('Accesso amministratore revocato.')
            rows = self.rows(through, missing_screenshots)
            if authorize is not None and not authorize():raise Denied('Accesso amministratore revocato.')
            now = time.monotonic()
            self.tokens = {key: value for key, value in self.tokens.items() if value['expires'] > now}
            if len(self.tokens) >= 16:
                self.tokens.pop(next(iter(self.tokens)))
            token = secrets.token_urlsafe(32)
            self.tokens[token] = dict(through=through, missing=missing_screenshots, actor=actor,
                                      fingerprint=self.fingerprint(rows), expires=now + 300)
            return {'count': len(rows), 'through': through, 'timezone': 'server', 'cutoff_utc': cutoff(through),
                    'token': token, 'expires_in': 300}

    def delete(self, token, actor='', authorize=None):
        with self.recognition.config_lock:
            if authorize is not None and not authorize():raise Denied('Accesso amministratore revocato.')
            proof = self.tokens.get(token) if isinstance(token, str) else None
            if not proof or proof['expires'] <= time.monotonic() or proof['actor'] != actor:
                raise Changed('Anteprima scaduta: ripetere il controllo.')
            self.tokens.pop(token)
            rows = self.rows(proof['through'], proof['missing'])
            if self.fingerprint(rows) != proof['fingerprint']:
                raise Changed('Lo storico e cambiato: ripetere l’anteprima.')
            return self.delete_rows(rows, authorize=authorize)

    def sweep_missing(self, through, *, preview=True):
        # Local maintenance method only: this is not an HTTP authentication gate.
        with self.recognition.config_lock:
            rows = self.rows(through, True)
            if preview:
                return {'count': len(rows), 'through': through, 'timezone': 'server', 'cutoff_utc': cutoff(through)}
            return self.delete_rows(rows)

    def delete_rows(self, rows, authorize=None, reset_observations=True):
        """Commit deletion + durable JPEG GC intents atomically, then unlink originals."""
        recognition = self.recognition
        archive = recognition.archive
        with recognition.config_lock:
            if authorize is not None and not authorize():raise Denied('Accesso amministratore revocato.')
            with recognition.database() as db:
                db.execute('BEGIN IMMEDIATE')
                ids = [row[0] for row in rows]
                if not ids:
                    return {'deleted': 0, 'media_removed': 0, 'media_errors': 0}
                db.execute('CREATE TEMP TABLE selected_plates (id TEXT PRIMARY KEY)')
                db.executemany('INSERT INTO selected_plates VALUES (?)', ((ident,) for ident in ids))
                media = db.execute("SELECT image FROM plate_media WHERE id IN (SELECT id FROM selected_plates) UNION SELECT image FROM plate_frames WHERE id IN (SELECT id FROM selected_plates)").fetchall()
                media = [row[0] for row in media if row[0]]
                retained = {row[0] for row in db.execute("SELECT image FROM plate_media WHERE id NOT IN (SELECT id FROM selected_plates) UNION SELECT image FROM plate_frames WHERE id NOT IN (SELECT id FROM selected_plates)")}
                candidates = set(media) - retained
                for ident in candidates:
                    path = self.image_path(ident)
                    if path is None:
                        continue
                    root = Path(archive.config['directory']).resolve()
                    relative = path.resolve().relative_to(root).as_posix()
                    directory_hash = hashlib.sha256(str(root).encode()).hexdigest()
                    db.execute('INSERT OR IGNORE INTO plate_purge_gc VALUES (?,?)', (relative, directory_hash))
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plate_recording_sources'").fetchone():
                    db.execute('DELETE FROM plate_recording_sources WHERE event IN (SELECT id FROM selected_plates)')
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plate_stays'").fetchone():
                    db.execute('DELETE FROM plate_stays WHERE event IN (SELECT id FROM selected_plates)')
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plate_decodings'").fetchone():
                    db.execute('DELETE FROM plate_decodings WHERE id IN (SELECT id FROM selected_plates)')
                for table, column in (('plate_sources','event'),('plate_media','id'),('plate_frames','id'),('plates','id')):
                    db.execute('DELETE FROM '+table+' WHERE '+column+' IN (SELECT id FROM selected_plates)')
                # A crash before commit leaves every original image untouched.
                # A crash after commit leaves durable GC intents for deleted rows.
                if authorize is not None and not authorize():raise Denied('Accesso amministratore revocato.')
                db.commit()
            removed, errors = self.collect_media()
            if reset_observations:
                recognition.observed.clear()
                recognition.saved.clear()
                getattr(recognition, 'consensus', {}).clear()
            with recognition.database() as db:
                pending = db.execute('SELECT COUNT(*) FROM plate_purge_gc').fetchone()[0]
            return {'deleted': len(rows), 'media_removed': removed, 'media_errors': errors, 'media_pending': pending}

    def collect_media(self):
        archive = self.recognition.archive
        if archive is None or not archive.config['directory']:
            return 0, 0
        root = Path(archive.config['directory']).resolve()
        expected = hashlib.sha256(str(root).encode()).hexdigest()
        with self.recognition.database() as db:
            rows = db.execute('SELECT path FROM plate_purge_gc WHERE directory_hash=? LIMIT 128', (expected,)).fetchall()
        if not rows:
            return 0, 0
        removed = errors = 0
        with self.recognition.config_lock, archive.config_lock, archive.storage_lock:
            for relative, in rows:
                match = re.fullmatch(r'([a-z0-9_-]+/\d{8}/)([a-f0-9]{64})\.jpg', relative)
                if not match:
                    errors += 1
                    continue
                try:
                    path = archive.owned_path(root, relative)
                    with self.recognition.database() as db:
                        referenced = db.execute('SELECT 1 FROM plate_media WHERE image=? UNION ALL SELECT 1 FROM plate_frames WHERE image=? LIMIT 1', (match[2], match[2])).fetchone()
                        if referenced:
                            db.execute('DELETE FROM plate_purge_gc WHERE path=? AND directory_hash=?', (relative, expected))
                            continue
                    path.unlink(missing_ok=True)
                    with archive.database() as inventory:
                        inventory.execute("UPDATE files SET removed=1,size=0 WHERE id=? AND path LIKE '%.jpg'", (match[2],))
                    with self.recognition.database() as db:
                        db.execute('DELETE FROM plate_purge_gc WHERE path=? AND directory_hash=?', (relative, expected))
                    removed += 1
                except (OSError, ValueError, sqlite3.Error):
                    errors += 1
        return removed, errors

    async def collect_media_async(self):
        # Do not abandon a physical unlink thread during service cancellation.
        task = asyncio.create_task(asyncio.to_thread(self.collect_media))
        cancelled = None
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as error:
                cancelled = cancelled or error
            except BaseException:
                break
        if cancelled is not None:
            try:task.result()
            except BaseException:pass
            raise cancelled
        return task.result()
