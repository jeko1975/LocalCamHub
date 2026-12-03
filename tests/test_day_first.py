# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Calendar/cursor fixtures only: no cameras, SD or subprocesses."""
import unittest
from datetime import datetime,timedelta,timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo
from localcamhub_app.server import camera_archive
import test_plate_backfill as fixture

class Calendar(unittest.TestCase):
    def test_calendar_dst_boundaries_are_not_fixed_24_hours(self):
        # Emulate server local conversion deterministically, without changing OS TZ.
        zone=ZoneInfo('Europe/Rome')
        class Local(datetime):
            def astimezone(self,tz=None):return super().astimezone(zone if tz is None else tz)
        for month,day,hours in ((3,29,23),(10,25,25)):
            start=Local(2026,month,day,tzinfo=zone);end=start+timedelta(days=1)
            # combine returns naive; reinterpret through actual date's local zone.
            class Server(Local):
                def astimezone(self,tz=None):
                    value=self.replace(tzinfo=zone) if self.tzinfo is None else self
                    return datetime.astimezone(value,zone if tz is None else tz)
            with patch.object(camera_archive,'datetime',Server):windows=list(camera_archive.calendar_windows(Server.fromisoformat(start.isoformat()),Server.fromisoformat(end.isoformat())))
            self.assertEqual(len(windows),1);self.assertEqual((windows[0][1]-windows[0][0]).total_seconds(),hours*3600)

class Order(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixture.Replay.asyncSetUp
    asyncTearDown=fixture.Replay.asyncTearDown
    def run_cycle(self,*,failed=None,manual=True):
        self.scans=[];owner=self
        class Device:
            def __init__(self,row):self.row=row
            def discover(self):return self
            def list_events(self,start,end):
                owner.scans.append((self.row['label'],start,end))
                if self.row['label']==failed:raise ValueError('fixture scan')
                return []
        self.archive.provider.Device=Device
        start=datetime(2026,10,17,12,tzinfo=timezone.utc);end=datetime(2026,10,20,10,tzinfo=timezone.utc)
        self.archive.rows=lambda:{key:value for key,value in self.rows.items() if key!='disabled'}
        args={'cameras':{'first','second'},'start_at':start,'end_at':end} if manual else {}
        if not manual:self.archive.config.update(enabled=True,initial_days=1,sd_cameras=None)
        self.assertTrue(self.archive.cycle('fixture-job',**args));return start,end
    async def test_day_first_clips_edges_and_keeps_one_cycle(self):
        self.run_cycle();self.assertEqual([row[0] for row in self.scans],['first','second']*4)
        for first,second in zip(self.scans[::2],self.scans[1::2]):self.assertEqual(first[1:],second[1:])
        self.assertEqual(self.scans[0][1],datetime(2026,10,17,12,tzinfo=timezone.utc));self.assertEqual(self.scans[-1][2],datetime(2026,10,20,10,tzinfo=timezone.utc))
        with self.archive.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM slots').fetchone()[0],1)
        self.assertFalse(self.archive.state['running']);self.assertTrue(self.archive.transfer.acquire(False));self.archive.transfer.release()
    async def test_independent_cursors_skip_completed_days_without_regression(self):
        previous=datetime(2026,10,19,tzinfo=timezone.utc)
        with self.archive.database() as db:db.execute('INSERT INTO meta VALUES (?,?)',('replay_cursor:fixture-job:first',previous.isoformat()))
        self.run_cycle()
        self.assertEqual([row[0] for row in self.scans[:2]],['second','second'])
        self.assertTrue(all(start>=previous for camera,start,end in self.scans if camera=='first'))
        scans=list(self.scans);self.run_cycle();self.assertEqual(self.scans,[]);self.assertTrue(scans)
    async def test_camera_failure_does_not_block_other_camera_same_day(self):
        self.run_cycle(failed='first');self.assertEqual([row[0] for row in self.scans],['first','second']*4)
        self.assertEqual(self.archive.state['errors'],4)
    async def test_nonmanual_remains_camera_first(self):
        self.run_cycle(manual=False);names=[row[0] for row in self.scans]
        self.assertTrue(names);self.assertEqual(names,sorted(names))
