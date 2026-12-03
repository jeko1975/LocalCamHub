# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Sessione nativa per camera_control con gli stessi esiti visibili del percorso SDK.

Sostituto di camera_native_settings.session(row): stessa tupla (lib, uid, first,
count), stessa scadenza di 80 s, ma errori tradotti con camera_native_errors e
capacita' lette con camera_native_ability. Non modifica camera_native,
camera_native_auth ne' camera_native_settings: li estende. Nessuna libreria
proprietaria. camera_control lo importa come settings_session e lo apre per i gruppi di
NATIVE_DEFAULT_GROUPS (dal 2026-11-30 tutti i gruppi, su ogni obiettivo) e con
run(..., _native_settings=True); l'SDK resta solo con _native_settings=False.
"""
from contextlib import contextmanager
import time
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_ability as abilities
from localcamhub_app.cameras.hikvision import camera_native_errors as errors
from localcamhub_app.cameras.hikvision import camera_native_settings as settings
from localcamhub_app.cameras.sd_recordings import RecordingError

DEADLINE_SECONDS=80
LOGOUT_SECONDS=2

class ControlSession(native.Session):
    """Sessione nativa che sa se le credenziali sono gia' partite e chiude sempre."""
    def __init__(self,row,*,deadline=None,stop=None):
        super().__init__(row,deadline=deadline,stop=stop);self.credentials_sent=False;self._login_sends=None
    def login(self):
        self._login_sends=0
        try:return super().login()
        finally:self._login_sends=None
    @contextmanager
    def wire(self,idle=8):
        with super().wire(idle) as transport:
            if self._login_sends is not None:
                send=transport.send
                def counted(data):
                    self._login_sends+=1
                    # Prudente: anche un invio parziale del secondo pacchetto conta.
                    if self._login_sends>=2:self.credentials_sent=True
                    send(data)
                transport.send=counted
            yield transport
    def close(self):
        # Il logout ha un margine proprio: una scadenza gia' superata non deve
        # lasciare la sessione aperta sulla telecamera (l'SDK chiama sempre Logout).
        if self.session_id:self.deadline=max(self.deadline,time.monotonic()+LOGOUT_SECONDS)
        super().close()

class ControlSettings(settings.Settings):
    """Settings con lettura, capacita' e salvataggio tradotti come il percorso SDK."""
    def read(self,command,tail=b''):
        if command not in settings.READ_COMMANDS and command!=abilities.ABILITY_COMMAND:raise ValueError('Comando di lettura impostazioni non valido.')
        return abilities.exchange(self.device,command,tail,errors.ABILITY if command==abilities.ABILITY_COMMAND else errors.READ)
    def read_blob(self,group,channel):
        if group in settings.GROUPS and (type(channel) is not int or not 1<=channel<=64):
            self.blobs.pop((group,channel),None);raise errors.error(errors.INVALID_CHANNEL,errors.READ)
        try:return super().read_blob(group,channel)
        except errors.UnsupportedReply:return None  # SDK 23/17: gruppo non disponibile
    def ability(self,code,root,channel):
        return abilities.ability(self.device,code,root,channel,cache=self.capabilities)
    def write_blob(self,group,channel,current,after):
        try:return super().write_blob(group,channel,current,after)
        except RecordingError as error:
            # SET inviato senza conferma positiva riconosciuta (incerta o negativa misurata):
            # stesso testo fisso dell'SDK. Rifiuti locali e riletture diverse restano invariati.
            if getattr(error,'native_outcome',None)==errors.NOT_CONFIRMED or str(error) in errors.NATIVE_SAVE_UNCERTAIN:
                raise errors.error(errors.NOT_CONFIRMED,errors.SAVE) from None
            raise

@contextmanager
def session(row,*,_deadline_seconds=DEADLINE_SECONDS):
    """Sostituto di camera_native_settings.session per camera_control.run."""
    try:device=ControlSession(row,deadline=time.monotonic()+_deadline_seconds)
    except native.NativeError as error:raise errors.translate(error,errors.CONFIG) from None
    try:
        try:device.login()
        except native.NativeError as error:raise errors.login_error(error,credentials_sent=device.credentials_sent) from None
        try:yield ControlSettings(device),0,device.first,device.count
        except native.NativeError as error:raise errors.translate(error,errors.READ) from None
    finally:device.close()
