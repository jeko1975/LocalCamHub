# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native settings codec, preserving the original wire bytes and field revisions.

The ABI-shaped view is private compatibility data for the existing UI schema.
It is not sent to the camera. Writes go through the guarded apply of each group
(Settings.write_blob); update() stays a pure reference patch of the wire blob.
"""
from contextlib import contextmanager
import hashlib
import struct
import time
from xml.etree import ElementTree as ET
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.sd_recordings import RecordingError,RetryableRecordingError

GROUPS={'image':(0x111096,0x111095,152,False),'osd':(0x110010,0x110011,1968,True),'motion':(0x110010,0x110011,1968,True),
        'encoding':(0x110040,0x110041,116,True),'speaker':(0x113026,0x113027,68,True),'recording':(0x110020,0x110021,508,True)}
READ_COMMANDS=frozenset(value[0] for value in GROUPS.values())

def group_channel(group,channel):
    if group not in GROUPS or type(channel) is not int or not 1<=channel<=64:
        raise ValueError('Richiesta impostazioni non valida.')

def stream_view(value):
    if value not in (0,1,2,3):raise RecordingError('Tipo di flusso non supportato: nessuna modifica eseguita.')
    return {0:1,1:0,2:2,3:1}[value]

def stream_wire(value):
    if value not in (0,1,2):raise RecordingError('Tipo di flusso non supportato: nessuna modifica eseguita.')
    return {0:1,1:3,2:2}[value]

def view(group,data):
    if group not in GROUPS or not isinstance(data,(bytes,bytearray)) or len(data)!=GROUPS[group][2]:raise RecordingError('Versione dei parametri non compatibile: nessuna modifica eseguita.')
    output=bytearray(7752 if group in ('osd','motion') else data)
    if group in ('osd','motion'):
        output[:112]=data[:112]
        for source,target,fmt in ((104,104,'I'),(108,108,'H'),(110,110,'H'),(1932,7676,'I'),(1936,7680,'H'),(1938,7682,'H')):
            struct.pack_into('<'+fmt,output,target,struct.unpack_from('!'+fmt,data,source)[0])
        output[7684:7688]=data[1940:1944]
        for row in range(64):
            for col in range(96):output[768+row*96+col]=(data[608+row*12+col//8]>>(col%8))&1
        output[6912:6915]=data[1376:1379];output[7016:7240]=data[1400:1624]
    else:
        swaps=[(32,'I')] if group=='image' else [(4,'I'),(484,'I'),(488,'I')]+[(8+day*4,'H') for day in range(7)] if group=='recording' else []
        if group=='encoding':
            swaps=[(base+delta,fmt) for base in (4,32,60,88) for delta,fmt in ((4,'I'),(8,'I'),(12,'H'))]
            for base in (4,32,60,88):output[base]=stream_view(data[base])
        for offset,fmt in swaps:struct.pack_into('<'+fmt,output,offset,struct.unpack_from('!'+fmt,data,offset)[0])
    struct.pack_into('<I',output,0,len(output))
    return bytes(output)

def update(group,wire,before,after,fields):
    """Return a SET payload; no transport or credential access in this function."""
    from localcamhub_app.cameras import camera_control as control
    if before!=view(group,wire) or not isinstance(after,(bytes,bytearray)) or len(after)!=len(before):
        raise RecordingError('Revisione dei parametri non valida: nessuna modifica eseguita.')
    result=bytearray(wire)
    if group=='encoding':
        # The device's GET zero means default composite, while SET uses 3.
        for base in (4,32,60,88):result[base]=stream_wire(before[base])
    for field in fields:
        if control.decode(before,field)==control.decode(after,field):continue
        offset=field['_offset'];fmt=field['_format']
        if fmt=='grid':
            for row in range(field['rows']):
                for col in range(field['columns']):
                    pos=608+row*12+col//8;mask=1<<(col%8)
                    result[pos]=(result[pos]|mask) if after[offset+row*96+col] else (result[pos]&~mask)
            continue
        if fmt=='schedule':
            length=7*8*field.get('_stride',4);target=1400 if group=='motion' else offset
            result[target:target+length]=after[offset:offset+length];continue
        target=offset
        if group=='osd' and offset>=7676:target=offset-5744
        if group=='motion':target=offset-5536
        if fmt=='text':result[target:target+32]=after[offset:offset+32];continue
        fmt='I' if fmt=='bitrate' else fmt;value=struct.unpack_from('<'+fmt,after,offset)[0]
        if group=='encoding' and offset in (4,32,60,88):value=stream_wire(value)
        struct.pack_into('!'+fmt,result,target,value)
    return bytes(result)

class Settings:
    native_protocol=True
    def __init__(self,device):self.device=device;self.blobs={};self.capabilities={}
    def snapshot(self,lens=1):
        from localcamhub_app.cameras.camera_snapshot import capture
        return capture({"host":self.device.host,"username":self.device.username.decode("utf-8"),"password":self.device.password.decode("utf-8")},lens)
    def ptz(self,*,_allow_motion=False):
        from localcamhub_app.cameras.hikvision.camera_native_ptz import PTZ
        return PTZ(self.device,_allow_motion=_allow_motion)
    def diagnostics(self):
        from localcamhub_app.cameras.hikvision.camera_native_diagnostics import Diagnostics
        return Diagnostics(self.device)
    def network(self):
        from localcamhub_app.cameras.hikvision.camera_native_network import Network
        return Network(self.device)
    def read(self,command,tail=b''):
        if command not in READ_COMMANDS and command!=0x11000:raise ValueError('Comando di lettura impostazioni non valido.')
        with self.device.wire() as wire:
            packet=self.device.command(command,tail);packet=packet[:4]+struct.pack('!I',0x63000002)+packet[8:]
            wire.send(packet);family,status,returned,data=wire.frame()
        # The second reply word varies with the payload; it is not a command
        # family. Never compare it with a value captured from one configuration.
        if status!=1 or returned!=0:
            raise RecordingError('Risposta impostazioni non confermata: rileggere prima di salvare.')
        return data
    def read_blob(self,group,channel):
        group_channel(group,channel)
        # A failed refresh must never leave an old revision eligible for SET.
        self.blobs.pop((group,channel),None)
        number,_,size,channel_tail=GROUPS[group]
        from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as ccdparam
        if group=='image' and (channel!=self.device.first or ccdparam.channel_tail_form(self.device)):
            # GET1067 per obiettivo: canale nella testata (byte 30:32), come l'SDK (banco
            # 2026-11-30, test_ccdparamcfg_channel_sdk_fixtures.json). Il primo obiettivo resta
            # sul percorso verificato fisicamente; senza questo ramo un obiettivo successivo
            # leggerebbe i valori del primo. Con il bit 3 del byte 65 del login l'SDK manda
            # il canale anche in coda (camera_native_ccdparamcfg.IMAGE_LOGIN_GATE): stessa via.
            data=ccdparam.read_raw(self.device,channel)
        else:data=self.read(number,struct.pack('!I',channel) if channel_tail else b'')
        if not data:return None
        if group=='encoding':
            from localcamhub_app.cameras.hikvision import camera_native_compresscfg_v30 as compresscfg_v30
            try:result=compresscfg_v30.sdk_view(data)
            except compresscfg_v30.CompressionConfigError:raise RecordingError('Versione dei parametri non compatibile: nessuna modifica eseguita.') from None
        else:result=view(group,data)
        self.blobs[(group,channel)]=bytes(data);return result
    def revision(self,group,channel):return hashlib.sha256(self.blobs[(group,channel)]).hexdigest()
    def ability(self,code,root,channel):
        key=(code,root,channel)
        if key in self.capabilities:return self.capabilities[key]
        if root=='AudioVideoCompressInfo':content=f'<AudioChannelNumber>{channel}</AudioChannelNumber><VoiceTalkChannelNumber>{channel}</VoiceTalkChannelNumber><VideoChannelNumber>{channel}</VideoChannelNumber>'
        else:
            tag='ChannelNumber' if root=='CAMERAPARA' else 'channelNO';content=f'<{tag}>{channel}</{tag}>'
        request=f'<{root} version="2.0">{content}</{root}>'.encode();data=self.read(0x11000,struct.pack('!I',code)+request)
        try:
            start=data.find(b'<')
            if len(data)>1024**2 or start<0 or b'<!' in data:raise ValueError()
            tree=ET.fromstring(data[start:].split(b'\0',1)[0])
            if tree.tag!=root:raise ValueError()
        except (ValueError,ET.ParseError):tree=ET.Element('unavailable')
        self.capabilities[key]=tree;return tree
    def checked_original(self,group,channel,current):
        """Wire bytes of the last GET, only if the UI revision still matches them."""
        group_channel(group,channel)
        original=self.blobs.get((group,channel))
        if original is None or current.get('key')!=group or current.get('revision')!=hashlib.sha256(original).hexdigest():
            raise RecordingError('Impostazioni da rileggere prima del salvataggio.')
        return original
    def write_blob(self,group,channel,current,after):
        """One guarded SET through the group's own apply (docs/integration/<group>.md).

        Each apply checks the revision with a fresh GET, sends one measured SET,
        accepts only measured ACK forms, rereads and restores at most once. A
        failed write can already have reached the camera: it is never retried.
        This is the only caller of the apply functions, and its only caller is
        camera_control.save_group, which gets a native Settings object only from
        camera_control.run: by default for the groups of NATIVE_DEFAULT_GROUPS, or for
        every group with the private _native_settings=True (test_native_write_gate).
        There is no generic SET path any more.
        """
        group_channel(group,channel)
        return getattr(self,WRITERS[group])(group,channel,current,after)
    @staticmethod
    def _guarded(module,call,*,policy,unconfirmed):
        try:return call()
        except module.PhysicalWriteBlocked:raise
        except policy as error:raise save_error(error,policy=True) from None
        except (RecordingError,ValueError,RuntimeError,OSError,native.NativeError) as error:
            raise save_error(error,unconfirmed=unconfirmed(error)) from None
    def _write_image(self,group,channel,current,after):
        from localcamhub_app.cameras import camera_control as control
        from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as reader
        from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg_set as ccd
        original=self.checked_original(group,channel,current)
        changes={f['_offset']:control.decode(after,f) for f in current['fields'] if control.decode(current['_raw'],f)!=control.decode(after,f)}
        # Once a SET is attempted, only a fresh GET can establish a new revision.
        self.blobs.pop((group,channel),None)
        self._guarded(ccd,lambda:ccd.apply(self.device,channel,original,current['revision'],changes,_allow_write=True),
            policy=(ccd.InputPolicyError,reader.CCDParamError),
            unconfirmed=lambda error:isinstance(error,ccd.WriteOutcomeError) and error.outcome.get('status') in ('write_uncertain','write_rejected'))
    def _write_picture(self,group,channel,current,after):
        from localcamhub_app.cameras.hikvision import camera_native_piccfg_set as picture
        from localcamhub_app.cameras.hikvision import camera_native_piccfg_v30 as picture_v30
        original=self.checked_original(group,channel,current)
        # osd and motion share the same wire blob: both revisions become stale.
        for key in ('osd','motion'):self.blobs.pop((key,channel),None)
        self._guarded(picture,lambda:picture.apply(self.device,channel,group,original,current['revision'],current['_raw'],bytes(after),_allow_write=True),
            policy=(picture.InputPolicyError,picture_v30.PictureConfigError),unconfirmed=lambda error:isinstance(error,(picture.UncertainOutcome,picture.CameraRejected)))
    def _write_encoding(self,group,channel,current,after):
        from localcamhub_app.cameras.hikvision import camera_native_compresscfg_set as compresscfg
        from localcamhub_app.cameras.hikvision import camera_native_compresscfg_v30 as compresscfg_v30
        original=self.checked_original(group,channel,current)
        self.blobs.pop((group,channel),None)
        self._guarded(compresscfg,lambda:compresscfg.apply(self.device,channel,original,bytes(after),revision=current['revision'],_allow_write=True),
            policy=(compresscfg.InputPolicyError,compresscfg_v30.CompressionConfigError),
            unconfirmed=lambda error:isinstance(error,compresscfg.WriteRejected) or isinstance(error,compresscfg.WriteUncertain) and (error.outcome.get('set') or {}).get('state')!='acknowledged')
    def _write_speaker(self,group,channel,current,after):
        from localcamhub_app.cameras.hikvision import camera_native_audioout_volume_set as speaker
        original=self.checked_original(group,channel,current)
        if current.get('_raw')!=view('speaker',original):raise RecordingError('Impostazioni da rileggere prima del salvataggio.')
        raw=current['_raw']
        # The schema exposes only the volume byte: any other difference is not a panel edit.
        if not isinstance(after,(bytes,bytearray)) or len(after)!=68 or after[:4]!=raw[:4] or after[5:]!=raw[5:]:
            raise RecordingError('Revisione dei parametri non valida: nessuna modifica eseguita.')
        self.blobs.pop((group,channel),None)
        self._guarded(speaker,lambda:speaker.apply(self.device,channel,original,current['revision'],{'volume':after[4]},_allow_write=True),
            policy=speaker.InputPolicyError,unconfirmed=lambda error:isinstance(error,speaker.WriteUncertain) and not (error.outcome.get('ack') or {}).get('positive_ACK'))
    def _write_recording(self,group,channel,current,after):
        from localcamhub_app.cameras.hikvision import camera_native_recordcfg_set as recording
        from localcamhub_app.cameras.hikvision import camera_native_recordcfg_v30 as recording_v30
        original=self.checked_original(group,channel,current)
        changes=recording.changes_from_view(original,current['_raw'],after)
        self.blobs.pop((group,channel),None)
        self._guarded(recording,lambda:recording.apply(self.device,channel,original,current['revision'],changes,_allow_write=True),
            policy=(recording.InputPolicyError,recording_v30.RecordConfigError),
            unconfirmed=lambda error:isinstance(error,recording.WriteRejected) or isinstance(error,recording.WriteUncertain) and (error.outcome.get('ack') or {}).get('result')!='accepted')

# Every settings group has its own guarded writer; see Settings.write_blob.
WRITERS={'image':'_write_image','osd':'_write_picture','motion':'_write_picture','encoding':'_write_encoding',
         'speaker':'_write_speaker','recording':'_write_recording'}
NOT_CONFIRMED='not_confirmed'  # same tag as camera_native_errors.NOT_CONFIRMED
POLICY_REFUSAL='Versione dei parametri non compatibile: nessuna modifica eseguita.'

def save_error(error,*,policy=False,unconfirmed=False):
    """Plain, never retryable RecordingError for a guarded native write.

    `native_outcome='not_confirmed'` marks a SET that was sent without a
    recognised positive ACK (uncertain or measured negative): the SDK path shows
    its fixed "rejected save" text for that case. Local policy refusals of the
    apply modules carry partly English internal texts, so only their Italian
    "nothing changed" messages are shown as they are.
    """
    message=str(error)
    if policy and not message.endswith(('nessuna modifica eseguita.','nessuna modifica inviata.')):message=POLICY_REFUSAL
    result=RecordingError(message)
    if unconfirmed:result.native_outcome=NOT_CONFIRMED
    return result

@contextmanager
def session(row):
    try:
        with native.Session(row,deadline=time.monotonic()+80) as device:yield Settings(device),0,device.first,device.count
    except native.NativeNetworkError as error:raise RetryableRecordingError(str(error)) from None
    except native.NativeError as error:raise RecordingError(str(error)) from None
