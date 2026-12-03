"""Synthetic disk/catalog fixtures only; no cameras, SDK, media or network."""
import asyncio
from copy import deepcopy
from contextlib import closing
import importlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE=Path(os.environ.get('ARCHIVE_TEST_SOURCE',Path(__file__).resolve().parents[1]))
sys.path.append(str(SOURCE))
from localcamhub_app.server import camera_archive
from localcamhub_app.server import archive_maintenance as maintenance


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        self.archive=camera_archive.Archive(self.base,lambda:{})
        self.archive.save({'directory':str(self.base/'archive'),'live_format':'mkv','max_gb':50,'live_max_gb':50})
        self.root=self.archive.prepare_directory(self.archive.config)
        self.helper=maintenance.Maintenance(self.archive,self.base)
        self.request=self.base/'plate_backfill_request.json';self.serial=0
    def tearDown(self):self.archive.close();self.temp.cleanup()
    def add(self,*,live=True,format='mp4',removed=0,periodic=False,relative=None):
        self.serial+=1;ident=f'{self.serial:064x}'
        relative=relative or 'fixture/20261026/'+ident+'.'+format
        path=self.root/relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'synthetic-file')
        with self.archive.database() as db:
            db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,?)',(ident,'fixture','2026-10-26T10:00:00Z','2026-10-26T10:01:00Z',relative,path.stat().st_size,removed))
            if live:db.execute('INSERT INTO live_files VALUES (?,?,?)',(ident,'1',format))
            if periodic:db.execute('INSERT INTO periodic_sd_files VALUES (?,?)',(ident,'1'))
        return ident,path
    def row(self,ident):
        with self.archive.database() as db:return db.execute('SELECT removed,size FROM files WHERE id=?',(ident,)).fetchone()
    def command(self,**extra):
        self.request.write_text(json.dumps({'schema':1,'action':maintenance.ACTION,'id':'a'*32,**extra}),encoding='utf-8')
    def test_deletes_only_catalogued_continuous_mp4_and_preserves_sd_mkv_jpeg_foreign(self):
        live,path=self.add();sd,sdpath=self.add(live=False,periodic=True)
        mkv,mkvpath=self.add(format='mkv');jpg,jpgpath=self.add(format='jpg',live=False)
        cross,crosspath=self.add(periodic=True)
        foreign=self.root/'foreign.mp4';foreign.write_bytes(b'foreign')
        config=deepcopy(self.archive.config)
        with self.archive.database() as db:
            db.execute("INSERT INTO meta VALUES ('cursor:fixture','fixture-cursor')")
            db.execute("INSERT INTO slots VALUES ('fixture-slot')")
            db.execute("INSERT INTO replay_failures VALUES ('fixture-slot','fixture-id','fixture-reason')")
        sdlease=self.archive.acquire_read_lease(sd)
        self.helper.start('a'*32)
        self.assertTrue(path.exists());self.assertEqual(self.row(live)[0],1)
        status=self.helper.sweep();self.assertFalse(path.exists());self.assertEqual(status['deleted'],1)
        for preserved in (sdpath,mkvpath,jpgpath,crosspath,foreign):self.assertTrue(preserved.is_file())
        self.assertEqual(self.archive.config,config);self.assertEqual(self.archive.read_leases[sdlease],sd)
        with self.archive.database() as db:
            self.assertEqual(db.execute('SELECT * FROM meta').fetchall(),[('cursor:fixture','fixture-cursor')])
            self.assertEqual(db.execute('SELECT * FROM slots').fetchall(),[('fixture-slot',)])
            self.assertEqual(db.execute('SELECT * FROM replay_failures').fetchall(),[('fixture-slot','fixture-id','fixture-reason')])
    def test_tombstone_revokes_live_lookup_but_unlink_waits_for_all_readers(self):
        ident,path=self.add();lease=self.archive.acquire_read_lease(ident)
        self.archive.readers.add(ident);self.assertIsNotNone(self.archive.motion_file(ident))
        self.helper.start('a'*32);self.assertIsNone(self.archive.motion_file(ident))
        self.assertEqual(self.helper.sweep()['pending'],1);self.assertTrue(path.exists())
        self.archive.release_read_lease(lease);self.assertTrue(path.exists())
        self.assertEqual(self.helper.sweep()['pending'],1)
        self.archive.readers.remove(ident);self.assertEqual(self.helper.sweep()['deleted'],1)
        self.assertFalse(path.exists())
    def test_intent_is_committed_before_any_unlink_and_retries_across_restart(self):
        ident,path=self.add();self.helper.start('a'*32)
        original=Path.unlink
        def deny(target,*args,**kwargs):
            if target==path:
                with closing(sqlite3.connect(self.archive.db_path)) as independent:
                    self.assertEqual(independent.execute('SELECT removed FROM files WHERE id=?',(ident,)).fetchone()[0],1)
                    self.assertEqual(independent.execute('SELECT state FROM continuous_mp4_purge_files WHERE id=?',(ident,)).fetchone()[0],'pending')
                raise PermissionError('synthetic-lock')
            return original(target,*args,**kwargs)
        with patch.object(Path,'unlink',deny):status=self.helper.sweep()
        self.assertEqual(status['error_classes'],{'PermissionError':1});self.assertTrue(path.exists())
        restarted=maintenance.Maintenance(self.archive,self.base)
        self.assertEqual(restarted.sweep()['deleted'],1);self.assertFalse(path.exists())
    def test_same_request_id_is_once_only_and_missing_files_finish_after_crash(self):
        first,path=self.add();self.helper.start('a'*32)
        # Simulate crash after durable intent and unlink, before ACK in SQLite.
        path.unlink();second,secondpath=self.add()
        self.helper.start('a'*32);self.assertEqual(self.row(second)[0],0)
        self.assertEqual(self.helper.sweep()['deleted'],1);self.assertTrue(secondpath.exists())
        self.helper.start('b'*32);self.assertEqual(self.helper.sweep()['deleted'],2)
    def test_snapshot_requires_mkv_but_preserves_active_new_mkv_reservation_and_partial(self):
        ident,path=self.add();self.archive.config['live_format']='mp4'
        with self.assertRaises(ValueError):self.helper.start('a'*32)
        self.assertEqual(self.row(ident)[0],0);self.assertTrue(path.exists())
        self.archive.config['live_format']='mkv';self.archive.reservations['synthetic']=10
        self.archive.reservation_kinds['synthetic']='live'
        partial=self.root/'fixture'/'20261026'/('e'*64+'.part');partial.write_bytes(b'original-in-progress')
        self.command();self.helper.poll(self.request)
        self.assertFalse(self.request.exists());self.assertFalse(path.exists())
        self.assertEqual(self.archive.reservations['synthetic'],10);self.assertEqual(self.archive.reservation_kinds['synthetic'],'live')
        self.assertTrue(partial.is_file());self.archive.release_space('synthetic')
    def test_catalog_mismatch_and_replaced_catalog_are_never_deleted(self):
        ident,path=self.add(relative='fixture/20261026/'+'f'*64+'.mp4')
        self.helper.start('a'*32);self.assertEqual(self.helper.sweep()['rejected'],1)
        self.assertEqual(self.row(ident)[0],0);self.assertTrue(path.exists())
        ident,path=self.add();self.helper.start('b'*32)
        with self.archive.database() as db:db.execute("UPDATE live_files SET format='mkv' WHERE id=?",(ident,))
        status=self.helper.sweep();self.assertEqual(status['blocked'],1);self.assertTrue(path.exists())
    def test_bound_and_directory_change_fail_closed(self):
        paths=[self.add()[1] for _ in range(maintenance.BATCH+2)]
        self.helper.start('a'*32);status=self.helper.sweep()
        self.assertEqual(status['deleted'],maintenance.BATCH);self.assertEqual(status['pending'],2)
        other=self.base/'other';other.mkdir();self.archive.config['directory']=str(other)
        self.assertEqual(self.helper.sweep()['pending'],2)
        self.assertEqual(sum(path.exists() for path in paths),2)
        self.archive.config['directory']=str(self.root);self.assertEqual(self.helper.sweep()['pending'],0)
    def test_private_request_is_strict_and_leaves_original_start_retry_untouched(self):
        ident,path=self.add()
        for action in ('start','retry_failed','pause','resume'):
            raw=json.dumps({'schema':1,'action':action,'id':'a'*32,'days':7})
            self.request.write_text(raw);self.assertFalse(self.helper.consume_request(self.request));self.assertEqual(self.request.read_text(),raw)
        for extra in ({'path':'not-accepted'},{'schema':True},{'id':'../unsafe'}):
            self.command(**extra);self.assertTrue(self.helper.consume_request(self.request));self.assertFalse(self.request.exists())
        self.assertEqual(self.row(ident)[0],0);self.assertTrue(path.exists())
        self.assertEqual(len(list(self.base.glob('*.json'))),1)
    def test_report_has_only_aggregate_counts_and_error_classes(self):
        ident,path=self.add();self.command();self.helper.poll(self.request)
        raw=self.helper.status_path.read_text();value=json.loads(raw)
        self.assertEqual(value['deleted'],1);self.assertNotIn(ident,raw);self.assertNotIn(str(path),raw)
        self.assertEqual(set(value),{'schema','action','jobs','selected','rejected','deleted','pending','blocked','error_classes'})


class Watcher(unittest.IsolatedAsyncioTestCase):
    async def test_watcher_finishes_thread_before_cancellation_returns(self):
        import threading
        started=threading.Event();release=threading.Event();finished=threading.Event()
        helper=maintenance.Maintenance(None,Path('.'))
        def poll(_):started.set();release.wait(2);finished.set()
        helper.poll=poll
        task=asyncio.create_task(helper.watch(Path('synthetic-request'),lambda:False))
        self.assertTrue(await asyncio.to_thread(started.wait,2));task.cancel()
        await asyncio.sleep(.02);self.assertFalse(task.done());release.set()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertTrue(finished.is_set())


if __name__=='__main__':unittest.main()
