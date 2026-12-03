# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Bounded local device protocol. Does not import or load any proprietary SDK.

Protocol interoperability reference: pyezvizapi revision 605e5bad, Apache-2.0,
and read-only comparisons with owner-controlled devices. Auth helpers retain
their separate notice. No cloud fallback, redirects or discovery of destinations.
"""
from contextlib import contextmanager
from datetime import datetime,timezone
import hashlib
import hmac
import ipaddress
import logging
import socket
import struct
import sys
import time
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding,rsa
from localcamhub_app.cameras.hikvision.camera_native_auth import auth_word

log=logging.getLogger(__name__)

class NativeError(Exception):pass
class NativeRetryableError(NativeError):pass
class NativeNetworkError(NativeRetryableError):pass

# Reply status -> NET_DVR_GetLastError of the original SDK for the same reply, measured on
# the loopback bench (HCNetSDK V6.1.9.4, 2026-11-27) identically for PTZ, ability and GET.
# 99, 150-153, 200 and 1000 come back unchanged; any other status was not measured.
SDK_STATUS_ERRORS={0:9,2:2,3:1,4:2,5:13,6:6,7:4,8:15,9:16,10:16,11:20,12:19,13:23,14:11,15:18,16:22,
                   17:14,18:5,19:19,20:20,21:21,22:48,23:49,24:24,25:25,30:47,34:55}
SDK_STATUS_SAME=frozenset((99,150,151,152,153,200,1000))
SESSION_INVALID_STATUS=151
RELOGIN_STATUSES=frozenset((30,34,151))  # checked before the size word by the SDK (re-login)
# SD download blocks aligned with the SDK on the bench (tools/sd_download_bench.py, 2026-11-30): a further
# kind-19 header is written (its IMKH part) and the stream goes on; a status-1 frame is ignored; an end
# block carrying up to 16 bytes still ends the clip.
SD_SECOND_HEADER_CONTINUES=True
SDK_ACK_SHAPE_ERROR=43  # SDK error for a status-1 ACK whose size word is not 16 (0, 8, 15 measured)
ACK_FOURTH_WORDS=frozenset((0,5))  # status-1 ACKs the SDK accepts for PTZ and ability (bench)

def sdk_status_error(status):
    """SDK error code for a reply status, or None when the status was never measured."""
    if status in SDK_STATUS_ERRORS:return SDK_STATUS_ERRORS[status]
    return status if status in SDK_STATUS_SAME else None

class NativeStatusError(NativeError):
    """The camera answered with a status other than 1; ``status`` and ``sdk_error`` are numbers."""
    def __init__(self,message,status):
        super().__init__(message);self.status=int(status);self.sdk_error=sdk_status_error(self.status)

class NativeSessionInvalid(NativeStatusError,NativeRetryableError):
    """Status 151: the camera no longer accepts this session (a new login is needed)."""

class NativeAckError(NativeError):
    """Status-1 ACK of a shape the original SDK refuses (error 43): not a confirmation."""
    sdk_error=SDK_ACK_SHAPE_ERROR

class NativeIdentityError(NativeError):
    """The serial in the login reply is not the one registered for this camera row."""

SESSION_INVALID_MESSAGE='Sessione della telecamera non più valida: ripetere l\'accesso.'
IDENTITY_MESSAGE='La telecamera a questo indirizzo non è quella configurata.'

def status_error(status,message):
    if status==SESSION_INVALID_STATUS:return NativeSessionInvalid(SESSION_INVALID_MESSAGE,status)
    return NativeStatusError(message,status)

def tick_seconds():
    """Whole seconds of the clock the timed auth word follows (Windows tick counter, as the SDK)."""
    if sys.platform=='win32':
        import ctypes  # lazily: importing this module must not load any native library
        function=ctypes.windll.kernel32.GetTickCount64;function.restype=ctypes.c_uint64
        return int(function())//1000
    return int(time.monotonic())

def read_ack(wire,*,payloads=(),fourth_words=ACK_FOURTH_WORDS):
    """Read one header-only ACK the way the original SDK judges it (benches 2026-11-27),
    with the single classifier camera_native_header_reply.classify.

    Statuses 151/30/34 come first whatever the size word (151 with size 0 or 8 is error
    151); then a size word below 16 is error 43 (status 1 or 13 alike); a complete
    header-only reply with another status is a refusal with that status; with status 1
    the size word must be 16 unless the reply carries one of the exact ``payloads`` a
    caller has measured, the second word is ignored (0x77 or 151 with status 1 is a
    success) and the fourth word must be in ``fourth_words``.
    Returns (second word, fourth word, payload)."""
    from localcamhub_app.cameras.hikvision import camera_native_header_reply as header_reply  # pure module; imported late (it imports this one)
    reply=header_reply.read_reply(wire)
    if reply.status in RELOGIN_STATUSES:raise status_error(reply.status,'Comando rifiutato dalla telecamera.')
    verdict=header_reply.classify(reply,payload=bool(payloads),fourth_words=fourth_words)
    if verdict['class']==header_reply.POSITIVE and (not reply.body or reply.body in payloads):
        return reply.word1,reply.returned,reply.body
    if reply.size>=16 and reply.status!=1:raise status_error(reply.status,'Comando rifiutato dalla telecamera.')
    raise NativeAckError('Conferma della telecamera non valida.')

def serial_matches(reported,expected):
    """Login serial against the registered one: equal, or the long device serial ending with it."""
    reported=reported.strip().upper();expected=expected.strip().upper()
    return bool(expected) and (reported==expected or reported.endswith(expected))

def packed_time(value):
    return struct.pack('!6I',value.year,value.month,value.day,value.hour,value.minute,value.second)

class Wire:
    def __init__(self,host,deadline,stop=None,idle=8):
        self.deadline=deadline;self.stop=stop;self.idle=idle;self.last=time.monotonic();self.sock=None;self.on_tick=None
        self.check()
        try:self.sock=socket.create_connection((host,8000),timeout=min(5,self.remaining()));self.sock.settimeout(1)
        except OSError:raise NativeNetworkError('Collegamento SD non disponibile: riprovare.') from None
    def remaining(self):return max(.001,self.deadline-time.monotonic())
    def check(self):
        if self.stop and self.stop.is_set():raise NativeError('Scaricamento interrotto.')
        now=time.monotonic()
        if now>=self.deadline or now-self.last>self.idle:raise NativeNetworkError('Trasferimento SD in attesa della rete: riprovare.')
    def send(self,data):
        self.check()
        try:self.sock.settimeout(min(5,self.remaining()));self.sock.sendall(data);self.sock.settimeout(1)
        except OSError:raise NativeNetworkError('Invio del comando SD interrotto: riprovare.') from None
    def read(self,count):
        if not 0<=count<=1024**2:raise NativeError('Risposta SD oltre il limite previsto.')
        result=bytearray()
        while len(result)<count:
            self.check()
            if self.on_tick:self.on_tick()
            try:chunk=self.sock.recv(count-len(result))
            except socket.timeout:continue
            except OSError:raise NativeNetworkError('Lettura SD interrotta: riprovare.') from None
            if not chunk:raise NativeNetworkError('La telecamera ha chiuso il trasferimento SD: riprovare.')
            result.extend(chunk);self.last=time.monotonic()
        return bytes(result)
    def frame(self,short_ack=False):
        header=self.read(16);size,family,status,command=struct.unpack('!4I',header)
        # Size word zero is measured only for the search acknowledgement (short_ack=True in
        # files()); the SDK gives error 43 elsewhere. Statuses 151/30/34 are returned whatever
        # the size word, as the SDK checks them first (docs/integration/pyezvizapi-session.md).
        # ACKs that must match the SDK's judgement use read_ack.
        if size==0 and short_ack:return family,status,command,b''
        if not 16<=size<=1024**2:
            if status in RELOGIN_STATUSES:return family,status,command,b''
            raise NativeError('Intestazione SD non valida.')
        return family,status,command,self.read(size-16)
    def block(self):
        size,kind=struct.unpack('!2I',self.read(8))
        if not 8<=size<=1024**2:raise NativeError('Blocco SD non valido.')
        return kind,self.read(size-8)
    def close(self):
        if self.sock:
            try:self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:pass
            self.sock.close();self.sock=None
    def abort(self):
        """Close with a reset (SO_LINGER 0, no shutdown): unacknowledged bytes are dropped,
        so a request whose ACK never came is not retransmitted after the caller moved on."""
        if self.sock:
            try:self.sock.setsockopt(socket.SOL_SOCKET,socket.SO_LINGER,struct.pack('ii',1,0))
            except OSError:pass
            try:self.sock.close()
            finally:self.sock=None

class Session:
    # Auth word = fold(AES4(seed + 2*command)) + session id + whole tick seconds since the
    # second login reply (pyEzvizApi framing.py "addend = session id + delta", 57be4a4; the
    # SDK's ...0101 form adds the same elapsed term, bench 2026-11-27). False = the frozen
    # word of the October build, kept only for the physical comparison tool.
    timed_auth=True
    def __init__(self,row,*,deadline=None,stop=None):
        try:
            address=ipaddress.IPv4Address(row['host'])
            if address.is_unspecified or address.is_multicast or address.is_loopback or int(address)==0xffffffff:raise ValueError()
            self.host=str(address);self.username=row['username'].encode('utf-8');self.password=row['password'].encode('utf-8')
            if not 1<=len(self.username)<=48 or len(self.password)>256:raise ValueError()
            expected=row.get('serial') or ''
            if type(expected) is not str or len(expected)>48 or not expected.strip().isascii() or not expected.strip().isprintable():raise ValueError()
            self.expected_serial=expected.strip()
        except (KeyError,ValueError,UnicodeError,AttributeError):raise NativeError('Accesso SD non configurato correttamente.') from None
        self.deadline=deadline or time.monotonic()+180;self.stop=stop;self.session_id=None;self.key=None;self.seed=None;self.local_ip=None;self.first=1;self.count=1
        self.ticks=tick_seconds;self.login_tick=None;self.login_info=b'';self.login_serial=b'';self.logout_status=None;self.renewals=0;self.last_download=None
    @contextmanager
    def wire(self,idle=8):
        transport=Wire(self.host,self.deadline,self.stop,idle)
        try:yield transport
        finally:transport.close()
    @staticmethod
    def packet(family,command,body,auth=0):return struct.pack('!4I',16+len(body),family,auth,command)+body
    def login(self):
        # 1024-bit RSA/PKCS1v1.5 is required by this device protocol, not chosen
        # for application passwords or TLS. The ephemeral key is never persisted.
        private=rsa.generate_private_key(public_exponent=65537,key_size=1024)
        public=private.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.PKCS1)
        with self.wire() as wire:
            self.local_ip=ipaddress.IPv4Address(wire.sock.getsockname()[0]).packed[::-1]
            prefix=bytes.fromhex('05013d4b00000001')+self.local_ip+bytes.fromhex('0000000000006f00')
            wire.send(self.packet(0x5a000000,0x10000,prefix+self.username.ljust(48,b'\0')+public))
            _,_,_,body=wire.frame()
            if len(body)<192:raise NativeError('Autenticazione SD non supportata dalla telecamera.')
            try:challenge=private.decrypt(body[:128],padding.PKCS1v15()).rstrip(b'\0')
            except ValueError:raise NativeError('Autenticazione SD non valida.') from None
            if len(challenge)<16:raise NativeError('Autenticazione SD non valida.')
            digest=hashlib.sha256(self.username+body[128:192]+self.password).hexdigest().encode()
            primary=hmac.new(challenge,self.username,hashlib.md5).digest().ljust(32,b'\0')
            secondary=hmac.new(challenge,digest,hashlib.md5).digest()
            wire.send(self.packet(0x5a000000,0x10000,prefix+primary+secondary))
            seed,status,_,info=wire.frame();login_tick=self.ticks()
            if len(info)<80 or info[:4]==b'\0'*4:raise NativeError('Accesso SD rifiutato: controllare le credenziali.')
            first,count=info[54],info[53]
            self.session_id=info[:4];self.seed=seed;self.key=challenge;self.login_tick=login_tick;self.login_info=bytes(info)
        if not 1<=first<=64 or not 1<=count<=4:
            # The camera has already opened a session: release it before refusing the layout.
            self.close();raise NativeError('Obiettivi SD non supportati dalla telecamera.')
        self.first=first;self.count=count
        self.verify_identity()
        return self
    def verify_identity(self,info=None):
        """Serial of the login reply (bytes 4:52, measured layout) against the row's one.

        Without a registered serial nothing is blocked; a different serial logs the new
        session out and refuses: another device answers at the configured address."""
        if info is None:
            info=self.login_info
            if not info and getattr(self,'login_frames',None):info=self.login_frames[-1][3]
        self.login_serial=bytes(info[4:52]).split(b'\0',1)[0] if len(info)>=52 else b''
        if self.expected_serial and not serial_matches(self.login_serial.decode('ascii','replace'),self.expected_serial):
            self.close();raise NativeIdentityError(IDENTITY_MESSAGE)
        return self.login_serial
    def elapsed(self):
        """Whole tick seconds since the second login reply (0 for a session built by hand)."""
        if getattr(self,'login_tick',None) is None:return 0
        return max(0,int(self.ticks())-int(self.login_tick))
    def command(self,number,tail=b''):
        if not self.session_id:raise NativeError('Sessione SD non disponibile.')
        body=self.local_ip+self.session_id+b'\0'*8+tail
        addend=(int.from_bytes(self.session_id,'big')+(self.elapsed() if self.timed_auth else 0))&0xffffffff
        return self.packet(0x63000000,number,body,auth_word(self.session_id,self.seed,number,self.key,addend))
    def renew(self):
        """New login after status 151 on a READ only (never a SET, movement or media request).

        The old session is logged out first. SessionV2 re-logs in by itself (its own
        151/30/34 handling), so it is not renewed here. Returns True when renewed."""
        if hasattr(self,'auto_relogin') or not self.session_id or not self.password:return False
        password=self.password
        try:self.close()
        finally:self.password=password
        self.login();self.renewals+=1
        return True
    def read_config(self,number,tail=b'',*,_renewed=False):
        with self.wire() as wire:
            wire.send(self.command(number,tail));_,status,_,body=wire.frame()
        if status!=1:
            # A reply with a status other than 1 is a refusal even when it carries a body;
            # its status is kept as a number. 151: one new login and one new read.
            if status==SESSION_INVALID_STATUS and not _renewed and self.renew():return self.read_config(number,tail,_renewed=True)
            raise status_error(status,'Lettura della telecamera SD non disponibile.')
        if not body:raise NativeError('Lettura della telecamera SD non disponibile.')
        return body
    def clock(self):
        data=self.read_config(0x20500)
        if len(data)!=24:raise NativeError('Ora della telecamera SD non valida.')
        try:return datetime(*struct.unpack('!6I',data))
        except ValueError:raise NativeError('Ora della telecamera SD non valida.') from None
    def files(self,channel,start,end):
        tail=struct.pack('!9I',channel,255,255,0,0,0,0,0,0)+packed_time(start)+packed_time(end)+b'\0'*64
        result=[];begun=False;total=0
        with self.wire() as wire:
            wire.send(self.command(0x111040,tail));family,status,_,body=wire.frame(short_ack=True)
            if family!=1 or status!=1 or body:raise NativeError('Ricerca SD rifiutata dalla telecamera.')
            while True:
                kind,payload=wire.block();total+=8+len(payload)
                if total>4*1024**2:raise NativeError('Troppi filmati: scegliere un intervallo minore.')
                if kind==25 and not payload and not begun:begun=True;continue
                if kind==26 and not payload and begun:return result
                if kind!=27 or not begun or len(payload)<4:raise NativeError('Elenco SD non valido.')
                count=struct.unpack_from('!I',payload)[0]
                if not 1<=count<=10000 or len(payload)!=4+count*80:raise NativeError('Elenco SD incompleto.')
                for offset in range(4,len(payload),80):
                    item=payload[offset:offset+80];begin,finish,size=struct.unpack_from('!3I',item,32)
                    # These are local wall-clock values encoded as Unix-like words,
                    # not actual UTC instants. Convert via the server time zone later.
                    begin=datetime.fromtimestamp(begin,timezone.utc).replace(tzinfo=None)
                    finish=datetime.fromtimestamp(finish,timezone.utc).replace(tzinfo=None)
                    name=item[:32].split(b'\0',1)[0]
                    if not name or finish<begin:raise NativeError('Metadati del filmato SD non validi.')
                    result.append({'name':name,'start':begin,'end':finish,'size':size})
                if len(result)>10000:raise NativeError('Troppi filmati: scegliere un intervallo minore.')
    def download(self,channel,start,end,path,max_bytes,progress=None):
        diagnostic={'phase':'native_open','cause':'transport_error','raw_bytes':0,'block_count':0,'header_seen':False,'eof_received':False}
        self.last_download=None
        try:
            tail=struct.pack('!I',channel)+packed_time(start)+packed_time(end)+b'\0\1\0\0'+b'\0'*8
            written=0;header_seen=False;header_bytes=0;next_keepalive=time.monotonic()+2
            with self.wire(idle=90) as wire:
                wire.send(self.command(0x30102,tail));family,status,_,ack=wire.frame()
                if family==0x3a000000 and status==18 and ack==b'\0'*24+struct.pack('!I',40):
                    diagnostic['cause']='temporary_device_refusal';raise NativeRetryableError('Richiesta SD temporaneamente rifiutata dalla telecamera: riprovare.')
                if family!=0x29000000 or status!=1:diagnostic['cause']='device_refused';raise NativeError('La telecamera non consente il download SD.')
                wire.send(self.command(0x30103,b'\0'*4));diagnostic['phase']='native_receive'
                def keepalive():
                    nonlocal next_keepalive
                    if time.monotonic()>=next_keepalive:
                        wire.send(self.command(0x30109,b'\0'*4));next_keepalive=time.monotonic()+2
                wire.on_tick=keepalive
                with path.open('wb') as output:
                    while True:
                        keepalive()
                        kind,payload=wire.block();diagnostic['block_count']+=1
                        if kind==21 and not payload:diagnostic['eof_received']=True
                        if kind==19 and not header_seen:
                            if len(payload)>=16:
                                # Announced by the camera (pyEzvizApi playback.py _metadata, 57be4a4):
                                # bytes, duration in seconds, video frames, then the header size.
                                announced=struct.unpack_from('!3I',payload)
                                diagnostic.update(announced_bytes=announced[0],announced_seconds=announced[1],announced_frames=announced[2])
                            if len(payload)<20 or struct.unpack_from('!I',payload,12)[0]!=len(payload)-16 or payload[16:20]!=b'IMKH':diagnostic['cause']='invalid_header';raise NativeError('Intestazione video SD non supportata.')
                            payload=payload[16:];header_seen=True;header_bytes=len(payload);diagnostic['header_seen']=True
                        elif SD_SECOND_HEADER_CONTINUES and kind==19 and len(payload)>=20 and struct.unpack_from('!I',payload,12)[0]==len(payload)-16 and payload[16:20]==b'IMKH':
                            # A further header in the stream (H8c: a 64-byte block after every announced
                            # byte). The SDK writes its IMKH part into the file and goes on to the end
                            # block (tools/sd_download_bench.py cases second_header_*): the same here.
                            payload=payload[16:];diagnostic['second_header']=True
                        elif kind==20 and header_seen:pass
                        elif SD_SECOND_HEADER_CONTINUES and kind==1 and len(payload)==8 and header_seen and struct.unpack_from('!I',payload)[0]==1:
                            # 16-byte status-1 frame inside the stream: ignored by the SDK, nothing written
                            # (bench case status_frame_mid). Other statuses (e.g. 151) were not measured.
                            continue
                        elif kind==21 and header_seen and written>=1024 and (not payload or len(payload)<=16):
                            # The SDK ends on the end block also when it carries a few bytes (not written).
                            self.last_download=dict(diagnostic,cause='completed',seconds_since_login=self._elapsed_or_none());return written
                        else:
                            if kind==19:diagnostic['second_header']=True
                            diagnostic.update(cause='invalid_block',unexpected_kind=kind,unexpected_size=8+len(payload),seconds_since_login=self._elapsed_or_none())
                            # End cause (docs/integration/pyezvizapi-sd.md, diff 2): an end block
                            # after no or little media, or a 16-byte control frame inside the stream
                            # (kind = its second word, payload = status and fourth word).
                            if kind==21 and not payload and header_seen:diagnostic['end_cause']='empty_stream' if written<=header_bytes else 'short_stream'
                            elif kind not in (19,20,21) and len(payload)==8:diagnostic.update(end_cause='control_frame',control_status=min(struct.unpack_from('!I',payload)[0],2**16))
                            else:diagnostic['end_cause']='invalid_block'
                            raise NativeNetworkError('La telecamera non ha completato il filmato SD: riprovare.')
                        if written+len(payload)>min(max_bytes,900*1024**2):diagnostic['cause']='space_limit';raise NativeError('Filmato oltre lo spazio disponibile.')
                        output.write(payload);written+=len(payload);diagnostic['raw_bytes']=written
                        if progress:progress(written)

        except Exception as error:
            try:
                if diagnostic['cause']=='transport_error':
                    diagnostic['cause']={
                        'La telecamera ha chiuso il trasferimento SD: riprovare.':'connection_closed',
                        'Trasferimento SD in attesa della rete: riprovare.':'network_timeout',
                        'Lettura SD interrotta: riprovare.':'network_read',
                        'Invio del comando SD interrotto: riprovare.':'network_send',
                        'Intestazione SD non valida.':'invalid_frame',
                        'Blocco SD non valido.':'invalid_block',
                        'Scaricamento interrotto.':'cancelled',
                        'Filmato oltre lo spazio disponibile.':'space_limit'}.get(str(error),'transport_error' if isinstance(error,NativeError) else 'operation_error')
                if diagnostic.get('seconds_since_login') is None:diagnostic['seconds_since_login']=self._elapsed_or_none()
                if diagnostic['seconds_since_login'] is None:del diagnostic['seconds_since_login']
                error.download_diagnostic=dict(diagnostic);self.last_download=dict(diagnostic)
            except Exception:pass
            raise
    def _elapsed_or_none(self):
        try:return self.elapsed() if self.login_tick is not None else None
        except Exception:return None
    def close(self):
        if self.session_id:
            # Logout budget of its own: an expired deadline must not orphan the device session.
            self.deadline=max(self.deadline,time.monotonic()+2)
            # Nor a cancelled job: Wire.check would refuse the logout before sending it
            # (docs/integration/pyezvizapi-sd.md, diff 1). The SDK's Logout is always TRUE.
            stop,self.stop=self.stop,None;self.logout_status=None
            try:
                with self.wire(idle=1) as wire:wire.send(self.command(0x10100));_,status,_,_=wire.frame()
                # The logout reply status is recorded, never raised: the operation is over.
                self.logout_status=status
                if status!=1:log.warning('Logout nativo con stato %d: la sessione sulla telecamera potrebbe restare aperta.',status)
            except NativeError:log.warning('Logout nativo senza risposta: la sessione sulla telecamera potrebbe restare aperta.')
            finally:self.stop=stop;self.session_id=None;self.key=None;self.password=b''
    def __enter__(self):return self.login()
    def __exit__(self,*args):self.close()
