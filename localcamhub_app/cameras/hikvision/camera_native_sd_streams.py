# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Bounded stream schemas and per-stream decoded hashes, no raw metadata.

Only MP4-copy codec families H264/HEVC/AAC are admitted, and each raw/output
pair is checked at runtime. Other streams are refused instead of silently dropped/transcoded. This is raw-to-output
preservation proof; it does not prove frames absent from the received raw file.
"""
import re,time
from localcamhub_app.cameras.hikvision.camera_native_sd_finite import finite_number
from localcamhub_app.cameras.hikvision.camera_native_sd_validation import _run_bounded,MediaValidationError
MAX_STREAMS=32
class StreamPreservationError(MediaValidationError):pass

def read_schema(binary,path,*,deadline,stop=None,check=lambda:None,timeout=20):
    finite_number(deadline,'deadline');finite_number(timeout,'schema timeout',positive=True,maximum=3600)
    command=[str(binary),'-nostdin','-hide_banner','-loglevel','error','-i',str(path),'-map','0','-c','copy','-t','0','-f','framecrc','-']
    result=_run_bounded(command,deadline=min(deadline,time.monotonic()+timeout),stop=stop,check=check,_capture_stdout=True)
    fields={}
    try:
        for line in result.stdout.decode('ascii',errors='strict').splitlines():
            if not line:continue
            if not line.startswith('#'):raise ValueError()
            match=re.fullmatch(r'#(media_type|codec_id|dimensions|sample_rate|channel_layout_name) (\d+): (.{1,64})',line)
            if not match:continue
            field,index,value=match.groups();index=int(index)
            if not 0<=index<MAX_STREAMS:raise ValueError()
            record=fields.setdefault(index,{})
            if field in record:raise ValueError()
            record[field]=value
        if not fields or set(fields)!=set(range(len(fields))):raise ValueError()
        streams=[]
        for index in range(len(fields)):
            record=fields[index];kind=record.get('media_type');codec=record.get('codec_id')
            if kind=='video' and codec in ('h264','hevc'):
                dims=re.fullmatch(r'([1-9]\d{0,4})x([1-9]\d{0,4})',record.get('dimensions',''))
                if not dims:raise ValueError()
                item=('video',codec,int(dims[1]),int(dims[2]))
            elif kind=='audio' and codec=='aac':
                rate=record.get('sample_rate','');layout=record.get('channel_layout_name','')
                if not rate.isdigit() or not 8000<=int(rate)<=192000 or layout not in ('mono','stereo'):raise ValueError()
                item=('audio',codec,int(rate),layout)
            else:raise ValueError()
            streams.append(item)
        if not any(item[0]=='video' for item in streams):raise ValueError()
        return tuple(item for kind in ('video','audio') for item in streams if item[0]==kind)
    except (ValueError,UnicodeError,KeyError):raise StreamPreservationError('Unsupported or unverified recorded stream schema.') from None

def fingerprints(binary,path,duration,*,deadline,stop=None,check=lambda:None):
    finite_number(duration,'duration',positive=True,maximum=300);finite_number(deadline,'deadline')
    bound=min(deadline,time.monotonic()+max(120,duration*6))
    command=[str(binary),'-nostdin','-hide_banner','-loglevel','error','-xerror','-err_detect','explode','-threads','2','-i',str(path),
        '-map','0:v','-map','0:a?','-threads','2','-fps_mode','passthrough','-f','streamhash','-hash','sha256','-']
    result=_run_bounded(command,deadline=bound,stop=stop,check=check,_capture_stdout=True)
    hashes=[]
    try:
        for line in result.stdout.decode('ascii',errors='strict').splitlines():
            match=re.fullmatch(r'(\d+),(v|a),SHA256=([0-9a-f]{64})',line.strip())
            if not match or int(match[1])!=len(hashes) or len(hashes)>=MAX_STREAMS:raise ValueError()
            hashes.append((match[2],match[3]))
        if not hashes or hashes[0][0]!='v':raise ValueError()
        return tuple(hashes)
    except (ValueError,UnicodeError):raise StreamPreservationError('Unverified stream fingerprint output.') from None

def compare_preservation(raw_schema,raw_hashes,output_schema,output_hashes):
    if raw_schema!=output_schema or raw_hashes!=output_hashes:
        raise StreamPreservationError('Recorded A/V streams were lost or changed; output refused.')
