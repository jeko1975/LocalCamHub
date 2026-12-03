"""Independent invariants for frozen engine; synthetic DB and mocked OCR only."""
import asyncio
from datetime import datetime,timedelta,timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from localcamhub_app.plates import plate_live_postprocess as live
from localcamhub_app.plates import plate_secondpass
import test_plate_live_postprocess as fixtures

class Review(unittest.IsolatedAsyncioTestCase):
    setUp=fixtures.LivePostprocessTests.setUp
    asyncTearDown=fixtures.LivePostprocessTests.asyncTearDown
    item=fixtures.LivePostprocessTests.item
    queue=fixtures.LivePostprocessTests.queue
    rows=fixtures.LivePostprocessTests.rows

    async def test_frame_at_or_after_metadata_end_cannot_be_recorded_or_certified(self):
        item=self.queue()
        async def outside(engine,path):
            yield 65,b'synthetic-jpeg'  # inventory interval is60s
        with patch.object(fixtures.Engine,'decode',outside):
            try:
                with self.assertRaises(ValueError):await self.service.process(item)
            finally:self.service.release(item);self.service.queue.task_done()
        self.assertFalse(self.recognition.calls)
        self.assertFalse(self.rows('plate_live_ocr_done'))

    async def test_file_longer_than_catalog_certifies_without_recording_extra_frames(self):
        # Real SD clips: FFmpeg decodes 1-8 frames more than the catalog seconds.
        # Before the fix the frame at t=60 of a 60 s catalog entry failed the item.
        item=self.queue()
        async def longer(engine,path):
            for second in range(68):yield second,b'synthetic-jpeg'
        with patch.object(fixtures.Engine,'decode',longer):
            try:await self.service.process(item)
            finally:self.service.release(item);self.service.queue.task_done()
        self.assertEqual(len(self.recognition.calls),60)
        self.assertEqual(self.service.stats['frames_beyond_catalog'],8);self.assertEqual(self.service.stats['frames'],60)
        self.assertEqual(len(self.rows('plate_live_ocr_done')),1)

    async def test_file_far_beyond_catalog_is_still_an_error(self):
        item=self.queue()
        async def unrelated(engine,path):
            yield 0,b'synthetic-jpeg'
            yield 60+live.CATALOG_TOLERANCE.total_seconds(),b'synthetic-jpeg'
        with patch.object(fixtures.Engine,'decode',unrelated):
            try:
                with self.assertRaises(ValueError):await self.service.process(item)
            finally:self.service.release(item);self.service.queue.task_done()
        self.assertFalse(self.rows('plate_live_ocr_done'))

    async def test_late_live_result_deduplicates_prior_postprocess_passage(self):
        from localcamhub_app.plates.plate_recognition import Recognition
        real=Recognition(self.temp.name,lambda:[],lambda path:None,self.recognition.archive)
        real.config=self.recognition.config;real.config_revision=0
        name='cam-ip-fixture-1';stamp=(datetime.now(timezone.utc)-timedelta(seconds=5)).isoformat(timespec='seconds')
        spec=plate_secondpass.AnalysisSpec.from_config(name,real.config,requested_profile=plate_secondpass.DETAIL,capabilities={'_historical_detail':True})
        history={'source':'a'*64,'analysis_pass':spec.pass_token,'live_postprocess':True,'live_config_revision':0}
        items=[{'plate':'AB123CD','confidence':.95,'box':[.1,.2,.3,.4]}]
        try:
            real.record(name,items,stamp,history);real.record(name,items,stamp,history)
            with real.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],1)
            real.record(name,items,stamp);real.record(name,items,stamp)
            with real.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],1)
        finally:real.job.close()


    async def test_worker_without_detail_support_is_not_silently_certified(self):
        item=self.queue()
        def legacy(engine,name,config):
            return plate_secondpass.AnalysisSpec.from_config(name,config,requested_profile=plate_secondpass.LEGACY,capabilities={})
        with patch.object(fixtures.Engine,'analysis_spec',legacy):
            try:
                with self.assertRaises(ValueError):await self.service.process(item)
            finally:self.service.release(item);self.service.queue.task_done()
        self.assertFalse(self.recognition.calls);self.assertFalse(self.rows('plate_live_ocr_done'))

if __name__=='__main__':unittest.main()
