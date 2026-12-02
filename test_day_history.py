# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Midnight interleaving fixtures; synthetic OCR only, no hardware or real media."""
from datetime import datetime,timezone,timedelta
import unittest
import test_plate_postprocess as fixtures

class History(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.BoundaryTests.asyncSetUp
    asyncTearDown=fixtures.BoundaryTests.asyncTearDown
    clip=fixtures.BoundaryTests.clip
    count=fixtures.BoundaryTests.count
    async def test_interleaved_midnight_preserves_each_camera_confirmation(self):
        self.anchor=(datetime.now(timezone.utc)-timedelta(days=1)).replace(hour=23,minute=59,second=59,microsecond=0)
        await self.clip('a',0);await self.clip('b',0,camera='second');self.assertEqual(self.count(),0)
        await self.clip('c',1);self.assertEqual(self.count(),1)
        await self.clip('d',1,camera='second');self.assertEqual(self.count(),2)
        self.assertEqual(set(self.replay.channel_histories),{'cam-ip-first-1','cam-ip-second-1'})
    async def test_interleaved_lenses_remain_independent_but_keep_their_votes(self):
        self.replay.state['channels'].append('cam-ip-first-2');self.fixture.recognition.config['cameras']['cam-ip-first-2']={'enabled':True,'roi':[0,0,1,1]}
        await self.clip('a',0);await self.clip('b',0,lens='2');self.assertEqual(self.count(),0)
        await self.clip('c',1);self.assertEqual(self.count(),1)
        await self.clip('d',1,lens='2');self.assertEqual(self.count(),2)
    async def test_gap_backwards_and_job_change_still_reset_after_other_camera(self):
        for mode in ('gap','backwards','job','error'):
            self.replay.reset_history();before=self.count();self.anchor+=timedelta(minutes=2)
            import hashlib
            first,other,last=[hashlib.sha256((mode+suffix).encode()).hexdigest() for suffix in ('a','b','c')]
            await self.clip(first,0);await self.clip(other,0,camera='second')
            if mode=='job':self.replay.state['id']='f'*32
            if mode=='error':self.replay.reset_history()
            await self.clip(last,15 if mode=='gap' else -1 if mode=='backwards' else 1)
            self.assertEqual(self.count(),before,mode)
    async def test_cache_is_bounded_to_current_job_channels(self):
        stamp=self.anchor
        for channel in self.replay.state['channels']:
            history=self.replay.history_for(channel,'a'*64,stamp);history['_last_frame']=stamp
        self.assertLessEqual(len(self.replay.channel_histories),64)
        self.replay.state['channels']=['cam-ip-first-1']
        self.replay.history_for('cam-ip-first-1','b'*64,stamp+timedelta(seconds=1))
        self.assertEqual(set(self.replay.channel_histories),{'cam-ip-first-1'})
        with self.assertRaises(ValueError):self.replay.history_for('cam-ip-outside-1','c'*64,stamp)
