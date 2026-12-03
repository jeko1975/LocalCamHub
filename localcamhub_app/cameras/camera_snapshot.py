# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private SDK-free JPEG capture candidate, pinned to the authorized camera.

No cloud, redirects, environment proxy, URL userinfo or file writes.
The caller remains responsible for per-camera authorization. No HTTP route exists.
"""
from io import BytesIO
import ipaddress
import warnings
from urllib.error import URLError,HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPDigestAuthHandler,HTTPPasswordMgrWithDefaultRealm,HTTPRedirectHandler,ProxyHandler,Request,build_opener
from localcamhub_app.cameras.camera_onvif import Onvif
from localcamhub_app.cameras.sd_recordings import RecordingError,RetryableRecordingError

MAX_IMAGE=5*1024**2
MAX_PIXELS=32*1024**2

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise RecordingError('La telecamera ha richiesto una destinazione diversa: immagine rifiutata.')

def destination(url,host):
    try:
        address=ipaddress.IPv4Address(host);parsed=urlsplit(url)
        if address.is_unspecified or address.is_loopback or address.is_multicast or int(address)==0xffffffff:raise ValueError()
        if not isinstance(url,str) or len(url)>4096 or any(ord(c)<33 or ord(c)==127 for c in url):raise ValueError()
        if parsed.scheme!='http' or parsed.hostname!=str(address) or parsed.port not in (None,80) or parsed.username is not None or parsed.password is not None or parsed.fragment or not parsed.path.startswith('/'):raise ValueError()
    except (ValueError,TypeError):raise RecordingError('Indirizzo immagine esterno alla telecamera: richiesta rifiutata.') from None
    return url

def jpeg(data):
    from PIL import Image,UnidentifiedImageError
    if not data or len(data)>MAX_IMAGE or not data.startswith(b'\xff\xd8\xff'):raise RecordingError('Immagine della telecamera non valida.')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error',Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                if image.format!='JPEG' or not 1<=image.width*image.height<=MAX_PIXELS:raise ValueError()
                image.verify()
            # JPEG verify() alone does not force the entropy stream to decode.
            with Image.open(BytesIO(data)) as image:image.load()
    except (OSError,ValueError,UnidentifiedImageError,Image.DecompressionBombError,Image.DecompressionBombWarning):raise RecordingError('Immagine JPEG incompleta o non compatibile.') from None
    return data

def capture(row,lens=1,*,_device=None):
    if type(lens) is not int or not 1<=lens<=4:raise ValueError('Obiettivo non valido.')
    # Validate the camera itself before ONVIF discovery can perform any request.
    destination('http://'+str(row.get('host',''))+'/',row.get('host',''))
    device=_device or Onvif(row).discover()
    try:
        # A fixed camera can offer JPEG without a PTZConfiguration. Do not use
        # the PTZ-only profile selector or confuse substreams with extra lenses.
        profiles=device.call('media','GetProfiles');sources=[];selected=[]
        for item in profiles.findall('.//{*}Profiles'):
            token=item.get('token');source=item.findtext('{*}VideoSourceConfiguration/{*}SourceToken')
            if not token or not source or source in sources:continue
            sources.append(source);selected.append({'token':token})
        if lens>len(selected):raise RecordingError('Immagine non disponibile per questo obiettivo.')
        profile=selected[lens-1]
        tree=device.call('media','GetSnapshotUri',device.token(profile));url=destination(tree.findtext('.//{*}Uri'),row['host'])
        manager=HTTPPasswordMgrWithDefaultRealm();manager.add_password(None,url,row['username'],row['password'])
        opener=build_opener(ProxyHandler({}),NoRedirect(),HTTPDigestAuthHandler(manager))
        with opener.open(Request(url,headers={'Accept':'image/jpeg','Cache-Control':'no-cache'}),timeout=8) as response:
            if response.status!=200:raise RecordingError('Immagine della telecamera non disponibile.')
            if response.headers.get('Content-Encoding','identity').lower() not in ('identity',''):raise RecordingError('Formato immagine non compatibile.')
            data=response.read(MAX_IMAGE+1)
        return jpeg(data)
    except (HTTPError,URLError,OSError):raise RetryableRecordingError('Immagine della telecamera non disponibile: riprovare.') from None
