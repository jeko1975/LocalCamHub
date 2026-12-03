"""JPEG candidate authorization boundaries and decode checks; no real cameras."""
from contextlib import contextmanager
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock,patch
from urllib.error import URLError
from xml.etree import ElementTree as ET
import unittest
from PIL import Image
from localcamhub_app.cameras import camera_snapshot as snapshot
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras import sd_recordings_sdk  # the DLL loader lives here; sd_recordings only re-exports it

ROW={'host':'192.0.2.20','username':'fixture','password':'fixture-only'}
URL='http://192.0.2.20/onvif-http/snapshot?Profile_1'
def jpeg():
    output=BytesIO();Image.new('RGB',(16,16),(20,40,60)).save(output,format='JPEG');return output.getvalue()
def device(url=URL):
    mock=Mock();mock.profile.return_value={'token':'profile-1'};mock.token.return_value='<t:ProfileToken>profile-1</t:ProfileToken>'
    profiles=ET.fromstring('<Response><Profiles token="profile-1"><VideoSourceConfiguration><SourceToken>source-1</SourceToken></VideoSourceConfiguration></Profiles></Response>')
    uri=ET.fromstring('<Response><Uri>'+url.replace('&','&amp;')+'</Uri></Response>')
    mock.call.side_effect=lambda service,method,*args:profiles if method=='GetProfiles' else uri
    return mock
@contextmanager
def response(data,headers=None,status=200):yield SimpleNamespace(status=status,headers=headers or {},read=Mock(return_value=data))

class Policy(unittest.TestCase):
    def test_only_exact_camera_http_destination_is_accepted(self):
        self.assertEqual(snapshot.destination(URL,ROW['host']),URL)
        invalid=['https://192.0.2.20/a','http://192.0.2.21/a','http://192.0.2.20:81/a','http://192.0.2.20@192.0.2.21/a',
                 'http://u:p@192.0.2.20/a','http://@192.0.2.20/a','file:///a','http://192.0.2.20/a#fragment','http://192.0.2.20/a\nX','http://192.0.2.20/'+('a'*4096),None]
        for url in invalid:
            with self.subTest(url=url),self.assertRaises(sd.RecordingError):snapshot.destination(url,ROW['host'])
        for host in ('127.0.0.1','0.0.0.0','224.0.0.1','255.255.255.255','fixture.invalid'):
            with self.assertRaises(sd.RecordingError):snapshot.destination('http://'+host+'/',host)
    def test_invalid_camera_and_lens_fail_before_discovery(self):
        with patch.object(snapshot,'Onvif') as onvif:
            for lens in (True,0,5):
                with self.assertRaises(ValueError):snapshot.capture(ROW,lens)
            with self.assertRaises(sd.RecordingError):snapshot.capture({**ROW,'host':'127.0.0.1'})
            onvif.assert_not_called()
    def test_redirect_handler_does_not_follow_any_location(self):
        with self.assertRaises(sd.RecordingError):snapshot.NoRedirect().redirect_request(None,None,None,None,None,None)
    def test_camera_supplied_foreign_uri_never_reaches_http_opener(self):
        with patch.object(snapshot,'build_opener') as build,self.assertRaises(sd.RecordingError):snapshot.capture(ROW,_device=device('http://192.0.2.21/private'))
        build.assert_not_called()

class Decode(unittest.TestCase):
    def test_jpeg_is_fully_decoded_in_memory_and_rejects_truncation(self):
        raw=jpeg();self.assertEqual(snapshot.jpeg(raw),raw)
        for data in (b'',b'not JPEG',raw[:len(raw)//2],b'\xff\xd8\xff'+b'x'*(snapshot.MAX_IMAGE+1)):
            with self.assertRaises(sd.RecordingError):snapshot.jpeg(data)
    def test_camera_image_pixel_limit_is_checked_before_decode(self):
        image=Mock();image.format='JPEG';image.width=snapshot.MAX_PIXELS+1;image.height=1;image.__enter__=Mock(return_value=image);image.__exit__=Mock(return_value=False)
        with patch.object(Image,'open',return_value=image),self.assertRaises(sd.RecordingError):snapshot.jpeg(b'\xff\xd8\xfffixture')
        image.load.assert_not_called()

class Capture(unittest.TestCase):
    def test_capture_uses_digest_no_proxy_no_redirect_and_no_sdk(self):
        raw=jpeg();camera=device();opener=Mock();opener.open.return_value=response(raw)
        with patch.object(snapshot,'build_opener',return_value=opener) as build,patch.object(sd_recordings_sdk,'library',side_effect=AssertionError('SDK loaded')):
            result=snapshot.capture(ROW,1,_device=camera)
        self.assertEqual(result,raw);camera.profile.assert_not_called();self.assertEqual(camera.call.call_args.args[0:2],('media','GetSnapshotUri'))
        handlers=build.call_args.args;self.assertTrue(any(isinstance(h,snapshot.HTTPDigestAuthHandler) for h in handlers))
        self.assertEqual(next(h for h in handlers if isinstance(h,snapshot.ProxyHandler)).proxies,{})
        self.assertTrue(any(isinstance(h,snapshot.NoRedirect) for h in handlers));self.assertEqual(opener.open.call_args.kwargs['timeout'],8)
        self.assertEqual(opener.open.call_args.args[0].full_url,URL)
    def test_transport_failure_does_not_reveal_uri_or_credentials(self):
        opener=Mock();opener.open.side_effect=URLError('sensitive fixture context')
        with patch.object(snapshot,'build_opener',return_value=opener),self.assertRaises(sd.RetryableRecordingError) as raised:snapshot.capture(ROW,_device=device())
        self.assertNotIn('sensitive',str(raised.exception));self.assertNotIn(URL,str(raised.exception))
    def test_fixed_camera_substreams_do_not_count_as_additional_lenses(self):
        camera=device();profiles=ET.fromstring('<Response>'+''.join('<Profiles token="'+token+'"><VideoSourceConfiguration><SourceToken>'+source+'</SourceToken></VideoSourceConfiguration></Profiles>' for token,source in [('a-main','a'),('a-sub','a'),('b-main','b')])+'</Response>')
        uri=ET.fromstring('<Response><Uri>'+URL+'</Uri></Response>');camera.call.side_effect=lambda service,method,*args:profiles if method=='GetProfiles' else uri
        opener=Mock();opener.open.return_value=response(jpeg())
        with patch.object(snapshot,'build_opener',return_value=opener):snapshot.capture(ROW,2,_device=camera)
        camera.token.assert_called_once_with({'token':'b-main'})
        with patch.object(snapshot,'build_opener') as build,self.assertRaises(sd.RecordingError):snapshot.capture(ROW,3,_device=camera)
        build.assert_not_called()
    def test_response_body_is_bounded_and_encoded_body_is_rejected(self):
        for headers,status in (({'Content-Encoding':'gzip'},200),({},503)):
            opener=Mock();opener.open.return_value=response(jpeg(),headers,status)
            with patch.object(snapshot,'build_opener',return_value=opener),self.assertRaises(sd.RecordingError):snapshot.capture(ROW,_device=device())
        stream=SimpleNamespace(status=200,headers={},read=Mock(return_value=jpeg()))
        @contextmanager
        def open_response():yield stream
        opener=Mock();opener.open.return_value=open_response()
        with patch.object(snapshot,'build_opener',return_value=opener):snapshot.capture(ROW,_device=device())
        stream.read.assert_called_once_with(snapshot.MAX_IMAGE+1)

if __name__=='__main__':unittest.main()
