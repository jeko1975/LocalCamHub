"""Provenance fixtures only: no media transfer, camera, OCR worker or SDK."""
from datetime import datetime,timedelta
import hashlib
import json
import unittest
import test_sd_source_links as sources


class Provenance(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=sources.Sources.asyncSetUp
    asyncTearDown=sources.Sources.asyncTearDown
    grant=sources.Sources.grant
    reset=sources.Sources.reset
    event=sources.Sources.event
    video=sources.Sources.video
    clip=sources.Sources.clip
    bind=sources.Sources.bind
    data=sources.Sources.data
    def continuous(self,number,stamp,removed=False,lens='1'):
        path=self.video(number,'test',stamp);ident=path.stem
        with self.plates.archive.database() as db:
            db.execute('INSERT INTO live_files VALUES (?,?,?)',(ident,lens,'mp4'))
            if removed:db.execute('UPDATE files SET removed=1,size=0 WHERE id=?',(ident,))
        if removed:path.unlink()
        return ident
    def explicit(self,event,file_id,stamp):
        with self.plates.database() as db:db.execute('INSERT INTO plate_recording_sources VALUES (?,?,?)',(event,file_id,stamp))
    async def test_sd_reading_is_not_relabelled_as_overlapping_continuous_video(self):
        self.reset();event,stamp=self.event(1);sd,*_=self.clip(removed=True);self.bind(sd,event,stamp)
        live=self.continuous(700,stamp)
        result=await self.data(passages=event);local=next(row for row in result['items'] if row['video_key']==live)
        self.assertEqual(local['reading_origins'],['sd']);self.assertEqual(local['video_origin'],'continuous')
        original=next(row for row in result['items'] if row['video_key']==sd)
        self.assertEqual(original['reading_origins'],['sd']);self.assertEqual(original['video_origin'],'sd')
    async def test_continuous_reading_is_not_relabelled_as_overlapping_sd_copy(self):
        self.reset();event,stamp=self.event(1);live=self.continuous(701,stamp,removed=True);self.explicit(event,live,stamp)
        sd,*_=self.clip()
        result=await self.data(passages=event);item=result['items'][0]
        self.assertEqual(item['reading_origins'],['continuous']);self.assertEqual(item['video_origin'],'sd');self.assertEqual(item['video_key'],sd)
    async def test_positive_instant_live_hash_distinguishes_frame_from_the_associated_video(self):
        self.reset();event,stamp=self.event(1);self.clip()
        minute=int(datetime.fromisoformat(stamp).timestamp())//60
        origin=hashlib.sha256(('live:cam-ip-test-1AB123CD'+str(minute)).encode()).hexdigest()
        with self.plates.database() as db:db.execute('INSERT INTO plate_sources VALUES (?,?)',(origin,event))
        item=(await self.data(passages=event))['items'][0]
        self.assertEqual(item['reading_origins'],['live']);self.assertEqual(item['video_origin'],'sd')
    async def test_unlinked_legacy_reading_stays_unknown_despite_video_at_same_time(self):
        self.reset();event,stamp=self.event(1);self.continuous(702,stamp)
        item=(await self.data(passages=event))['items'][0]
        self.assertEqual(item['reading_origins'],['unknown']);self.assertEqual(item['video_origin'],'continuous')
    async def test_legacy_continuous_hash_uses_original_ocr_after_human_correction(self):
        self.reset();event,stamp=self.event(1);live=self.continuous(703,stamp,removed=True);self.bind(live,event,stamp)
        (self.base/'plate_corrections.json').write_text(json.dumps({'version':1,'aliases':{'AB123CD':'EF456GH'}}))
        item=(await self.data(passages=event))['items'][0]
        self.assertEqual(item['reading_origins'],['continuous']);self.assertEqual(item['plate'],'EF456GH');self.assertFalse(item['video'])
    async def test_wrong_lens_and_wrong_hash_never_prove_a_continuous_origin(self):
        self.reset();event,stamp=self.event(1);live=self.continuous(704,stamp,removed=True,lens='2');self.explicit(event,live,stamp);self.bind(live,event,stamp)
        with self.plates.database() as db:db.execute('INSERT INTO plate_sources VALUES (?,?)',('f'*64,event))
        item=(await self.data(passages=event))['items'][0];self.assertEqual(item['reading_origins'],['unknown'])
    async def test_group_badge_describes_latest_reading_instead_of_older_group_or_preview(self):
        self.reset();latest,stamp=self.event(1);older,oldstamp=self.event(2,age=80)
        live=self.continuous(705,stamp,removed=True);self.explicit(latest,live,stamp)
        sd,*_=self.clip();self.bind(sd,older,oldstamp)
        item=(await self.data(group='plate'))['items'][0]
        self.assertEqual(item['id'],latest);self.assertEqual(item['reading_origins'],['continuous']);self.assertEqual(item['passages'],2)
    async def test_permissions_hide_provenance_metadata_and_revoke_direct_access(self):
        self.reset();event,stamp=self.event(1);live=self.continuous(706,stamp,removed=True);self.explicit(event,live,stamp)
        self.assertEqual((await self.data(passages=event))['items'][0]['reading_origins'],['continuous'])
        self.grant(True,{'all':['view'],'cameras':{}})
        self.assertEqual((await self.client.get('/api/plate-events',params={'passages':event})).status,403)
        self.assertEqual((await self.data(group='plate'))['items'],[])
        self.grant(False);self.assertEqual((await self.client.get('/api/plate-events')).status,403)


if __name__=='__main__':unittest.main()
