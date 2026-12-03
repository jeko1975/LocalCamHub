# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Portable generated-media/fake-peer support; never a camera/network client.

LoopbackCamera is a synthetic device listening only on 127.0.0.1; the client side
is redirected to it solely for the documentation-range ROW host (192.0.2.55).

Real FFmpeg tests opt in with LOCALCAMHUB_TEST_REAL_FFMPEG=1. Set
LOCALCAMHUB_TEST_FFMPEG to the executable, or put ffmpeg on PATH. All media
is generated in the operating-system temporary directory and never played.
"""
from pathlib import Path
from datetime import datetime,timedelta,timezone
from fractions import Fraction
import atexit,hashlib,hmac,importlib.util,os,shutil,socket,struct,subprocess,tempfile,threading,time,unittest,unittest.mock
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras import native_recordings as provider
from localcamhub_app.cameras.hikvision.camera_native_sd_by_time import ScopedWire

WINDOWS=os.name=='nt'
HAS_JOBS=WINDOWS and importlib.util.find_spec('win32job') is not None
MEDIA_REQUESTED=os.environ.get('LOCALCAMHUB_TEST_REAL_FFMPEG')=='1'
_candidate=os.environ.get('LOCALCAMHUB_TEST_FFMPEG') or shutil.which('ffmpeg')
BINARY=str(_candidate) if _candidate else 'ffmpeg-not-configured'
MEDIA_AVAILABLE=MEDIA_REQUESTED and HAS_JOBS and bool(_candidate)
MEDIA_REASON='Optional generated-media tests require Windows/PyWin32, LOCALCAMHUB_TEST_REAL_FFMPEG=1 and FFmpeg on PATH or LOCALCAMHUB_TEST_FFMPEG.'
media_tests=unittest.skipUnless(MEDIA_AVAILABLE,MEDIA_REASON)
windows_tests=unittest.skipUnless(WINDOWS,'Windows file semantics; no other server platform support is claimed.')
process_tests=unittest.skipUnless(HAS_JOBS,'Windows/PyWin32 process-job tests.')
ROW={'provider':'hikvision','host':'192.0.2.55','username':'synthetic','password':'synthetic-only'}
SYSTEM=b'IMKH'+bytes(36)
ACK=struct.pack('!4I',16,0x29000000,1,0)

class FixtureMismatch(AssertionError):pass
def decode_evidence(binary,path):
    """Small known-fixture oracle only, not a generic media completeness test."""
    p=subprocess.run([str(binary),'-nostdin','-hide_banner','-loglevel','error','-xerror','-err_detect','explode','-i',str(path),'-map','0:v:0','-an','-fps_mode','passthrough','-f','framehash','-hash','sha256','-'],capture_output=True,timeout=30,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if p.returncode or len(p.stdout)>1024**2:raise FixtureMismatch('Known synthetic fixture did not decode.')
    rows=[];timebase=None
    for line in p.stdout.decode('ascii').splitlines():
        if line.startswith('#tb 0:'):timebase=Fraction(line.split(':',1)[1].strip())
        elif line and not line.startswith('#'):
            fields=[x.strip() for x in line.split(',')]
            if len(fields)!=6 or len(rows)>=10000:raise FixtureMismatch('Unexpected fixture frame data.')
            rows.append((int(fields[2]),int(fields[3]),fields[5]))
    if not rows or timebase is None:raise FixtureMismatch('No synthetic frames.')
    pts=[float(x[0]*timebase) for x in rows]
    return {'decoded_frames':len(rows),'decoded_span_s':pts[-1]-pts[0]+float(rows[-1][1]*timebase),'timestamps_s':pts,'frame_hashes':[x[2] for x in rows]}
def exact_fixture_check(evidence,expected_frames,expected_timestamps):
    if evidence['decoded_frames']!=expected_frames or len(evidence['timestamps_s'])!=len(expected_timestamps) or any(abs(a-b)>.00001 for a,b in zip(evidence['timestamps_s'],expected_timestamps)):
        raise FixtureMismatch('Known synthetic source frames/timestamps differ.')

class _Fixtures:
    def __init__(self):
        if not MEDIA_AVAILABLE:raise unittest.SkipTest(MEDIA_REASON)
        self.temp=tempfile.TemporaryDirectory(prefix='native-sd-synthetic-');self.directory=Path(self.temp.name)
        atexit.register(self.temp.cleanup)
    def run(self,args):
        p=subprocess.run([BINARY,'-nostdin','-hide_banner','-loglevel','error',*args],capture_output=True,timeout=30,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if p.returncode:raise AssertionError('Configured FFmpeg failed to generate the required synthetic codec fixture.')
    def av(self):
        out=self.directory/'av-complete.ts'
        if out.exists():return
        self.run(['-f','lavfi','-i','testsrc2=size=160x96:rate=10:duration=8','-f','lavfi','-i','sine=frequency=997:sample_rate=48000:duration=8','-f','lavfi','-i','sine=frequency=211:sample_rate=48000:duration=8','-map','0:v:0','-map','1:a:0','-map','2:a:0','-c:v','libx264','-threads','1','-preset','ultrafast','-tune','zerolatency','-bf','0','-g','10','-pix_fmt','yuv420p','-c:a','aac','-b:a','64k','-muxdelay','0','-f','mpegts','-y',str(out)])
        data=out.read_bytes();(self.directory/'av-truncated.ts').write_bytes(data[:len(data)//2])
        for name,pid in [('av-corrupt-video.ts',0x100),('av-corrupt-audio.ts',0x101),('av-corrupt-second-audio.ts',0x102)]:
            changed=bytearray(data);count=0
            for offset in range((len(data)//3//188)*188,(len(data)*2//3//188)*188,188):
                if changed[offset]!=0x47:raise AssertionError('Unexpected synthetic TS packet')
                if ((changed[offset+1]&31)<<8)|changed[offset+2]!=pid:continue
                mode=(changed[offset+3]>>4)&3
                if mode not in (1,3):continue
                start=offset+4
                if mode==3:start+=1+changed[start]
                if changed[offset+1]&0x40:start+=24
                if start<offset+188:changed[start:offset+188]=b'\xff'*(offset+188-start);count+=1
            if not count:raise AssertionError('Synthetic stream PID absent')
            (self.directory/name).write_bytes(changed)
        damaged=bytearray(data);count=0
        for marker in (b'\0\0\1\x65',b'\0\0\1\x41'):
            offset=len(data)//3
            while True:
                found=data.find(marker,offset,len(data)*2//3)
                if found<0:break
                if found%188+12<188:damaged[found+4:found+12]=bytes(8);count+=1
                offset=found+4
        if not count:raise AssertionError('Synthetic H264 slices absent')
        (self.directory/'av-damaged-video.ts').write_bytes(damaged)
    def get(self,name):
        path=self.directory/name
        if path.exists():return path
        if name.startswith('av-'):self.av()
        elif name in ('complete.ts','missing-frames.ts'):
            base=['-f','lavfi','-i','testsrc2=size=160x96:rate=10:duration=8','-an']
            if name=='missing-frames.ts':base+=['-vf',"select='not(eq(mod(n,5),0))'",'-fps_mode','passthrough']
            self.run(base+['-c:v','libx264','-threads','1','-preset','ultrafast','-tune','zerolatency','-bf','0','-g','10','-pix_fmt','yuv420p','-muxdelay','0','-f','mpegts','-y',str(path)])
        elif name=='two-video-two-audio.ts':
            self.av();self.run(['-i',str(self.directory/'av-complete.ts'),'-f','lavfi','-i','testsrc2=size=112x80:rate=5:duration=3','-map','0:v:0','-map','1:v:0','-map','0:a:0','-map','0:a:1','-t','3','-c:v','libx264','-threads','1','-preset','ultrafast','-tune','zerolatency','-bf','0','-g','10','-pix_fmt','yuv420p','-c:a','copy','-muxdelay','0','-f','mpegts','-y',str(path)])
        elif name=='unsupported-mp2.ts':
            self.av();self.run(['-i',str(self.directory/'av-complete.ts'),'-map','0:v:0','-map','0:a:0','-c:v','copy','-c:a','mp2','-t','3','-muxdelay','0','-f','mpegts','-y',str(path)])
        else:raise AssertionError('Unknown synthetic fixture')
        if not path.exists():raise AssertionError('Synthetic fixture was not generated')
        return path
_FIXTURES=None
def fixture_path(name):
    global _FIXTURES
    if _FIXTURES is None:_FIXTURES=_Fixtures()
    return _FIXTURES.get(name)
def fixture(name):return fixture_path(name).read_bytes()


def frame(family,status,body=b'',command=0):return struct.pack('!4I',16+len(body),family,status,command)+body

def block(kind,payload=b''):return struct.pack('!2I',8+len(payload),kind)+payload

def event(data,duration=8,channel=1,*,start='2026-01-01T00:00:00Z',tail=0):
    begin=provider.instant(start);end=begin+timedelta(seconds=duration);name=b'synthetic01.mp4'
    e={'channel':channel,'start':provider.stamp(begin),'end':provider.stamp(end),'native_start':provider.stamp(begin),
       'native_end':provider.stamp(end+timedelta(seconds=tail)),'native_size':len(data)+40,'native_name':name,'token':'NativeRecording_'+str(channel)}
    e['id']=hashlib.sha256(name+str(channel).encode()+provider.stamp(end).encode()).hexdigest();return e

class Peer:
    """No network socket; fake auth responses are kept in memory, never saved."""
    def __init__(self,data,records,*,eof=True,delay=0,on_receive=None):
        self.source=data;self.record=records;self.eof=eof;self.delay=delay;self.on_receive=on_receive
        self.data=bytearray();self.closed=False;self.media=False;self.login_step=0
        records['peers'].append(self)
    def getsockname(self):return '192.0.2.99',32000
    def settimeout(self,value):pass
    def sendall(self,packet):
        command=struct.unpack_from('!I',packet,12)[0];self.record['commands'].append(command)
        if command==0x10000:
            if self.login_step==0:
                public=serialization.load_der_public_key(packet[84:]);encrypted=public.encrypt(b'0123456789abcdef',padding.PKCS1v15())
                self.data.extend(frame(1,1,encrypted+b'synthetic-salt'.ljust(64,b'\0')));self.login_step=1
            else:
                info=bytearray(80);info[:4]=b'\1\2\3\4';info[53]=2;info[54]=1
                self.data.extend(frame(12345678,1,info))
        elif command==0x20500:
            now=datetime.now();self.data.extend(frame(5,1,struct.pack('!6I',now.year,now.month,now.day,now.hour,now.minute,now.second)))
        elif command==0x30102:
            tail=packet[32:];self.record['ranges'].append((struct.unpack_from('!I',tail)[0],struct.unpack_from('!6I',tail,4),struct.unpack_from('!6I',tail,28)))
            self.data.extend(frame(0x29000000,1))
        elif command==0x30103:
            self.media=True;self.data.extend(block(19,struct.pack('!4I',0,0,0,len(SYSTEM))+SYSTEM))
            for offset in range(0,len(self.source),4096):self.data.extend(block(20,self.source[offset:offset+4096]))
            if self.eof:self.data.extend(block(21))
        elif command==0x30109:pass
        elif command==0x10100:self.data.extend(frame(1,1))
        else:raise AssertionError('Synthetic peer refuses unexpected command')
    def recv(self,count):
        if self.media:
            if self.delay:time.sleep(self.delay)
            if self.on_receive:self.on_receive()
        count=min(count,997,len(self.data));result=bytes(self.data[:count]);del self.data[:count];return result
    def shutdown(self,how):pass
    def close(self):self.closed=True

def wire_factory(data,records,**options):
    class FakeWire(ScopedWire):
        def __init__(self,host,deadline,stop=None,idle=8,*,_access_check):
            self._access_check=_access_check;self.deadline=deadline;self.stop=stop;self.idle=idle;self.last=time.monotonic();self.on_tick=None;self.sock=None
            self.check();self.sock=Peer(data,records,**options)
    return FakeWire
class Socket:
    def __init__(self,data,fragment=7):self.data=bytearray(data);self.sent=[];self.closed=False;self.fragment=fragment
    def recv(self,count):
        count=min(count,self.fragment,len(self.data));result=bytes(self.data[:count]);del self.data[:count];return result
    def sendall(self,data):self.sent.append(data)
    def settimeout(self,_):pass
    def shutdown(self,_):pass
    def close(self):self.closed=True

def wall_words(value):
    """Local wall-clock datetime -> Unix-like words used by the SD catalog."""
    return int(value.replace(tzinfo=timezone.utc).timestamp())

def catalog_entry(name,start,end,size):
    return name.ljust(32,b'\0')+struct.pack('!3I',wall_words(start),wall_words(end),size)+bytes(36)

class LoopbackCamera:
    """Synthetic SD device on 127.0.0.1 only, spoken to over a real TCP socket.

    camera_native.Session refuses loopback addresses, so redirect() maps exactly
    (ROW host, 8000) to this listener and fails on any other destination. Files are
    {channel:[(name,local_start,local_end,size)]} with naive local wall-clock
    times; media is the raw stream returned after the IMKH header.
    """
    def __init__(self,files=None,media=b'',*,first=1,count=2,clock_offset=timedelta(0),password=None,
                 search='ok',open_reply='ok',media_mode='eof',on_media=None,host=None):
        self.files=files or {};self.media=media;self.first=first;self.count=count;self.clock_offset=clock_offset
        self.password=(ROW['password'] if password is None else password).encode('utf-8')
        self.search=search;self.open_reply=open_reply;self.media_mode=media_mode;self.on_media=on_media
        self.host=host or ROW['host'];self.records={'commands':[],'searches':[],'ranges':[],'keepalives':0,'connections':0,'errors':[]}
        self.lock=threading.Lock();self.threads=[];self.server=None;self.port=None
    def __enter__(self):
        self.server=socket.socket(socket.AF_INET,socket.SOCK_STREAM);self.server.bind(('127.0.0.1',0));self.server.listen(8)
        self.port=self.server.getsockname()[1];self.server.settimeout(.2);self.running=True
        thread=threading.Thread(target=self._accept,daemon=True);thread.start();self.threads.append(thread)
        original=socket.create_connection
        def connect(address,timeout=None,*args,**kwargs):
            if tuple(address)!=(self.host,8000):raise AssertionError('Synthetic device refuses an unexpected destination.')
            with self.lock:self.records['connections']+=1
            return original(('127.0.0.1',self.port),timeout)
        self._patch=unittest.mock.patch.object(native.socket,'create_connection',connect);self._patch.start()
        return self
    def __exit__(self,*args):
        self._patch.stop();self.running=False;self.server.close()
        for thread in self.threads:thread.join(5)
    def _accept(self):
        while self.running:
            try:connection,_=self.server.accept()
            except socket.timeout:continue
            except OSError:return
            thread=threading.Thread(target=self._serve,args=(connection,),daemon=True);thread.start()
            with self.lock:self.threads.append(thread)
    @staticmethod
    def _exact(connection,count):
        data=bytearray()
        while len(data)<count:
            chunk=connection.recv(count-len(data))
            if not chunk:return None
            data.extend(chunk)
        return bytes(data)
    def _serve(self,connection):
        state={}
        try:
            connection.settimeout(30)
            while True:
                header=self._exact(connection,16)
                if header is None:return
                size,_,_,command=struct.unpack('!4I',header)
                body=self._exact(connection,size-16) if size>16 else b''
                if body is None:return
                with self.lock:self.records['commands'].append(command)
                if not self._reply(connection,command,body,state):return
        except OSError:return
        except Exception as error:
            with self.lock:self.records['errors'].append(type(error).__name__)
        finally:connection.close()
    def _reply(self,connection,command,body,state):
        if command==0x10000:
            if 'challenge' not in state:
                state['user']=body[20:68].rstrip(b'\0');state['challenge']=b'0123456789abcdef';state['salt']=b'synthetic-salt'.ljust(64,b'\0')
                public=serialization.load_der_public_key(body[68:])
                connection.sendall(frame(1,1,public.encrypt(state['challenge'],padding.PKCS1v15())+state['salt']))
            else:
                digest=hashlib.sha256(state['user']+state['salt']+self.password).hexdigest().encode()
                proof=hmac.new(state['challenge'],state['user'],hashlib.md5).digest().ljust(32,b'\0')+hmac.new(state['challenge'],digest,hashlib.md5).digest()
                info=bytearray(80)
                if body[20:68]==proof:info[:4]=b'\1\2\3\4';info[53]=self.count;info[54]=self.first
                connection.sendall(frame(12345678,1,bytes(info)))
        elif command==0x20500:
            now=datetime.now()+self.clock_offset
            connection.sendall(frame(5,1,struct.pack('!6I',now.year,now.month,now.day,now.hour,now.minute,now.second)))
        elif command==0x111040:
            tail=body[16:];words=struct.unpack_from('!9I',tail);start=datetime(*struct.unpack_from('!6I',tail,36));end=datetime(*struct.unpack_from('!6I',tail,60))
            with self.lock:self.records['searches'].append((words,start,end))
            if self.search=='refused':connection.sendall(frame(1,0));return True
            connection.sendall(struct.pack('!4I',0,1,1,0)+block(25))
            entries=[catalog_entry(*item) for item in self.files.get(words[0],()) if item[1]<end and item[2]>start]
            if entries:connection.sendall(block(27,struct.pack('!I',len(entries))+b''.join(entries)))
            connection.sendall(block(26))
        elif command==0x30102:
            tail=body[16:]
            with self.lock:self.records['ranges'].append((struct.unpack_from('!I',tail)[0],datetime(*struct.unpack_from('!6I',tail,4)),datetime(*struct.unpack_from('!6I',tail,28))))
            if self.open_reply=='busy':connection.sendall(frame(0x3a000000,18,bytes(24)+struct.pack('!I',40)))
            elif self.open_reply=='denied':connection.sendall(frame(0x3a000000,18,bytes(24)+struct.pack('!I',41)))
            else:connection.sendall(frame(0x29000000,1))
        elif command==0x30103:
            connection.sendall(block(19,struct.pack('!4I',0,0,0,len(SYSTEM))+SYSTEM))
            data=self.media if self.media_mode=='eof' else self.media[:len(self.media)//2]
            for offset in range(0,len(data),4096):connection.sendall(block(20,data[offset:offset+4096]))
            if self.on_media:self.on_media()
            if self.media_mode=='eof':connection.sendall(block(21))
            elif self.media_mode=='drop':return False
            # 'stall': keep the connection open and silent until the client gives up.
        elif command==0x30109:
            with self.lock:self.records['keepalives']+=1
        elif command==0x10100:connection.sendall(frame(1,1))
        else:raise AssertionError('Synthetic device refuses an unexpected command.')
        return True

def session(stop=None):
    value=native.Session({'host':'192.0.2.55','username':'synthetic','password':'synthetic-only'},stop=stop)
    value.session_id=b'\1\2\3\4';value.key=b'0123456789abcdef';value.seed=12345678;value.local_ip=b'\12\2\0\300'
    return value
class NameSession(native.Session):
    def __init__(self,data,*,stop=None):
        super().__init__(ROW,deadline=time.monotonic()+1800,stop=stop)
        self.session_id=b'\1\2\3\4';self.key=b'0123456789abcdef';self.seed=12345678;self.local_ip=b'\1\2\3\4'
        self.data=data;self.sockets=[]
    def login(self):raise AssertionError('Already authorized synthetic session')
    def wire(self,idle=8):
        from contextlib import contextmanager
        @contextmanager
        def opened():
            media=frame(0x29000000,1)+block(19,struct.pack('!4I',0,0,0,len(SYSTEM))+SYSTEM)
            for offset in range(0,len(self.data),4096):media+=block(20,self.data[offset:offset+4096])
            media+=block(21)
            wire=object.__new__(native.Wire);wire.deadline=self.deadline;wire.stop=self.stop;wire.idle=idle;wire.last=time.monotonic();wire.on_tick=None
            wire.sock=Socket(media,fragment=997);self.sockets.append(wire.sock)
            try:yield wire
            finally:wire.close()
        return opened()
