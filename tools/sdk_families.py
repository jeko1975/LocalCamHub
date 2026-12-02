# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Family assignment for the HCNetSDK V6.1.9.4 inventory (docs/sdk-api-inventory.json).

NOT part of the runtime package. It groups the 815 exported NET_DVR functions and the
GET/SET configuration identifiers into work families, assigns a priority from what the
owner's cameras declare (docs/camera-capability-audit.json) and prints a coverage table.

    python tools/sdk_families.py table        # markdown table per family
    python tools/sdk_families.py check        # every name has exactly one family
    python tools/sdk_families.py list FAMILY  # names of one family

Rules are ordered regular expressions on the name without the NET_DVR_ prefix: the
first match wins. They are an editorial grouping, not a claim about the SDK contract.
"""
import argparse
import collections
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
INVENTORY = ROOT / 'docs' / 'sdk-api-inventory.json'

# Family key -> (title, priority). Priority 1 = declared by the owner's cameras
# (BasicCapability/PTZAbility/RecordAbility/EventAbility of all samples), 2 = generic
# protocol machinery the camera families need, 3 = other device families.
FAMILIES = {
    'runtime': ('Runtime locale SDK (init, timeout, log, errori, versione)', 2),
    'session': ('Sessione, login, logout, keepalive', 1),
    'config': ('Configurazione generica GET/SET e connessioni lunghe', 1),
    'ability': ('Capability / ability', 1),
    'stdxml': ('Tunnel STDXML / ISAPI', 1),
    'ptz': ('PTZ, preset, cruise, track', 1),
    'playback': ('Ricerca file, playback, download, lock', 1),
    'preview': ('Anteprima / stream, callback dati, snapshot', 1),
    'client_render': ('Rendering e decodifica lato client (PlayCtrl, DirectDraw, suono)', 2),
    'audio': ('Audio, voce, talk, codec G.711/G.722/G.726', 1),
    'alarm': ('Allarmi, eventi, ascolto, callback messaggi', 1),
    'maintenance': ('Manutenzione: ora, rete, utenti, log, disco, upgrade, reboot, file', 1),
    'serial': ('Seriale trasparente RS-232/485', 2),
    'nvr_storage': ('NVR/DVR: RAID, array, dischi IP-SAN, canali IP', 3),
    'matrix_decoder': ('Matrici, decoder, videowall, schermi', 3),
    'access_intercom': ('Controllo accessi, citofoni, campanelli', 3),
    'thermal': ('Termografia e antincendio', 3),
    'its_traffic': ('ITS, traffico, veicoli, parcheggi', 3),
    'alarm_host': ('Centrali d\'allarme', 3),
    'face_db': ('Banche dati volti / snapshot / liste', 3),
    'vca_analytics': ('Analisi video VCA / smart', 3),
    'inquest_court': ('Registrazione interrogatori / tribunale', 3),
    'card_ddraw': ('Schede di cattura (_Card) e DirectDraw', 3),
    'other_device': ('Altri dispositivi (LED, GPS, SMS, cloud, misc.)', 3),
}

FUNCTION_RULES = [
    ('card_ddraw', r'_Card$|_Card_V30$|DDraw|^GetCardLastError|^GetChanHandle_Card|^GetSerialNum_Card'),
    ('inquest_court', r'^Inquest'),
    ('matrix_decoder', r'^Matrix|^AddMatrix|^DelMatrix|^ModMatrixInfo|^GetSingleMatrixInfo|^GetUnitedMatrixInfo|^Dec|^StartDecode|^StopDecode|^GetDecInfo|^SetDecInfo|^GetDecTransPort|^SetDecTransPort|^GetDecoderState|^GetDecCurLinkStatus|^StartDecSpecialCon|^StopDecSpecialCon|^Screen|^GetScreen|^SetScreenRelation|^GetAllValidWinInfo|^GetMonitorListInfo|^GetCameraListInfo|^GetTrunkListInfo|^GetCodeSplitterAssociate|^SetCodeSplitterAssociate|^GetInputSignalList|^AddNetSignal|^StartPassiveTransCode|^StopPassiveTransCode|^TransCodeInputData|^GetPassiveTransChanNum|^GetPlanList|^PicViewRequest|^SetPicViewDataCallBack|^SetPicViewResponseCallBack|^StartScreenPic|^StopScreenPic|^StartPicPreview|^ChangeWndResolution|^TextShowCtrl|^GetDevList|^GetDeviceTypeList|^GetDeviceProtoList|^GetIPCProtoList'),
    ('alarm_host', r'^AlarmHost|^BypassAlarmChan|^UnBypassAlarmChan|^SetAlarmHostOut|^GetAlarmDeviceUser|^SetAlarmDeviceUser|^GetKeyboardUser|^SetKeyboardUser|^GetOperateUser|^SetOperateUser|^FindAlarmHostLog|^FindNextAlarmHostLog|^GetBatteryVoltage|^SetAirCondition|^ControlGateway'),
    ('face_db', r'FaceDB|SnapDB|BlockList|DataBase|^FindFaceMatchAlarm|^FindNextFaceMatchAlarm|^GetFaceMatchPic|^FindSnapPicture|^FindNextSnapPic|^FindSnapPicClose|^AdvanceFindSnapPicture|^FindMatchPicture|^SearchNextInfo|^StopSearchDB|^DetectImage'),
    ('access_intercom', r'^DoorBellControl'),
    ('its_traffic', r'^GetVehicleGpsInfo|^ContinuousShoot|^ManualSnap|^FindPDCInfo|^FindNextPDCInfo|^FindPDCClose|^ResetCounter|^GetTrackMode|^SetTrackMode|^GetScaleCFG|^SetScaleCFG|^GetATMPortCFG|^SetATMPortCFG|^GetAtm|^SetAtm'),
    ('thermal', r'^CorrectDeadPixel|^ShutterCompensation|^GetHistoricData|^ClearHistoricData'),
    ('vca_analytics', r'^GetVCA|^SetVCA|^GetVcaDevWorkState|^GetBehaviorParamKey|^SetBehaviorParamKey|^GetPositionRule|^SetPositionRule|^GetPositionLimitAngle|^SetPositionLimitAngle|^GetPatrolLimitAngle|^SetPatrolLimitAngle|^GetPatrolTrack|^SetPatrolTrack|^GetSceneMode|^SetSceneMode|^VerifyCalibration|^VcalibUpgrade|^AlgoDebug|^SmartSearchPicture|^FindNextSmartPicture|^CloseSmartSearchPicture|^GetPictureModel|^FindBackgroundPic'),
    ('nvr_storage', r'Array|^CreateVD|^DelVD|^RepairVD|^GetVDList|^GetPDList|^ScanRaidStart|^RaidFastConfig|^RaidPullDiskStart|^FastConfigProcess|^CloseFastConfig|^ExpandDisk|^GetExpandProgress|^CloseExpandHandle|^SetSpareDisk|^FindIpSanDirectory|^FindNextDirectory|^FindDirectoryClose|^AddDVR|^DelDVR|^SetAccessCameraInfo|^GetDiskList|^FindFile_PCNVR|^FindNextFile_PCNVR|^FindClose_PCNVR|^PlayBackByTime_PCNVR|^GetMobileDevStatus|^SetPushModeParam|^GetGlobalNum'),
    ('serial', r'^Serial|^SendTo232Port|^SendToSerialPort|^SetTransparentDataCallBack|^GetTransparentParam|^SetTransparentParam'),
    ('other_device', r'Ezviz|^SendSms|^GetSms|^GetT1TestStatus|^SendT1TestData|^StartT1Test|^StopTT1Test|^GetDialParam|^SetDialParam|^ClickKey|^LockPanel|^UnLockPanel|^StartPanelKey|^StopPanelKey|^PicUpload|^GetPicUploadProgress|^GetPicUploadState|^PicControl|^GetPicture|^GetBMPByTime|^ZeroTurnOver|^GetAddrInfoByServer|^GetDVRIPByResolveSvr|^GetDVRNAMEByResolveSvr|^StartRecvNakedDataListen|^StopRecvNakedDataListen|^SetNakedDataRecvCallBack|^StartServer|^StopServer|^SetRegisterCallBack|^AudioPreview|^GetLinkAddr'),
    ('runtime', r'^Init$|^Cleanup$|^SetConnectTime$|^SetReconnect$|^SetRecvTimeOut$|^GetLastError|^GetErrorMsg$|^GetSDK(Version|BuildVersion|State|Ability|LocalCfg|LocalConfig)$|^SetSDK(LocalCfg|LocalConfig|InitCfg|SecretKey)$|^SetLog|^LoadAllCom$|^LoadAdditionalLib$|^SetValidIP|^GetLocalIP|^SetNetworkEnvironment$|^ReleaseSDKMemPool$|^SetExceptionCallBack_V30$|^IsSupport$|^SetDevXmlLen$|^SetSimAbilityPath$|^(Set|Get)OverlayFontPath$|^EnableRelogon$|^SetDVRMessage$|^SetShowMode$|^SetCapturePictureMode$|^SetDspErrMsg'),
    ('session', r'^Login|^Logout|^TestDVRAlive$|^ActivateDevice$'),
    ('stdxml', r'^STDXMLConfig|^SDKChannelToISAPI$'),
    ('ability', r'^GetDeviceAbility$|^GetSTDAbility$'),
    ('config', r'^(Get|Set)DVRConfig$|^(Get|Set)DeviceConfig|^RemoteControl$|^(Get|Set)STDConfig$|^STDControl$|^StartRemoteConfig$|^StopRemoteConfig$|^GetNextRemoteConfig$|^SendRemoteConfig$|^SendWithRecvRemoteConfig$|^GetRemoteConfigState$|^CloseLongCfgHandle$|^GetDeviceStatus$|^CustomConfig$|^(Get|Set)RtspConfig$|^(Get|Set)VideoEffect$|^GetAlarmSubscribe$|^SetAlarmSubscribe$|^CommandDevice$|^GetUpnpNatState$'),
    ('ptz', r'PTZ|Ptz|^FocusOnePush$|^ResetLens$|^GetPTZProtocol'),
    ('alarm', r'AlarmChan|MessCallBack|MessageCallBack|^StartListen|^StopListen|^(Get|Set)AlarmOut|^AlarmSetupRequest$|^SetAlarmSetupResponseCallBack$|^AlarmJoinedRecord$'),
    ('audio', r'Voice|^ClientAudio|^AudioCtrl$|G711|G722|G726|^GetCurrentAudioCompress|^StartUploadAudio$|^StartDownloadAudio$|^StopAudioOperate$|^GetAudioProgress$'),
    ('client_render', r'^OpenSound|^CloseSound|^Volume$|^SetAudioMode$|^CapturePicture|^CapturePlaybackPictureBlock|^RigisterDrawFun|^RigisterPlayBackDrawFun|SurfaceChanged$|^RefreshPlay$|^SetPlayerBufNumber$|^ThrowBFrame$|^ClientGet|^ClientSet|^RenderPrivateData|^GetRealPlayerIndex$|^GetPlayBackPlayerIndex$|^GetRealPlayOsdTime$|^GetPlayBackOsdTime$|LocDisplay|^StopLocDisplayPlay$'),
    ('preview', r'^RealPlay|^StopRealPlay$|^SetRealDataCallBack|^SetStandardDataCallBack|^SaveRealData|^StopSaveRealData$|^MakeKeyFrame|^ZeroMakeKeyFrame$|^ZeroStartPlay$|^ZeroStopPlay$|^SetESRealPlayCallBack$|^SetESCallBack$|^PreviewRequest$|^SetPreviewResponseCallBack$|^ClosePreview$|^Preview$|^PreviewOne$|^SetRealPlaySecretKey$|^GetNPQStat$|^SetNPQNotifyParam$|^CaptureJPEGPicture|^SpringJPEGPicture$|^GetDDrawDeviceTotalNums$'),
    ('playback', r'^FindFile|^FindNextFile|^FindClose|^GetFileBy|^StopGetFile$|^GetDownloadPos$|^PlayBack|^StopPlayBack|^GetPlayBackPos$|^ClosePlayBack$|^PlaybackRequest$|^SetPlaybackResponseCallBack$|^PlaybackGetNPQStat$|^PlaybackSetNPQNotifyParam$|^SetPlayDataCallBack|^SetPlayBackESCallBack$|^SetPlayBackSecretKey$|^Lock(File|Stream)|^Unlock(File|Stream)|RecordLabel$|^FindNextLabel$|^StopFindLabel$|^FindNextEvent|^SmartSearch|^StopSearch$|^InquiryRecordTimeSpan$|^UpdateRecordIndex$|^Backup|^StopBackup$|^GetBackupProgress$|^FindPicture$|^FindNextPicture|^CloseFindPicture$'),
    ('maintenance', r'^RebootDVR$|^ShutDownDVR$|^RestoreConfig$|^SaveConfig$|^FormatDisk|^GetFormatProgress$|^CloseFormatHandle$|Upgrade|^GetUpgrade|^FindDVRLog|^FindNextLog|^FindLogClose|^GetDVRWorkState|^StartDVRRecord$|^StopDVRRecord$|^StartManualRecord$|^StopManualRecord$|^GetSadpInfoList$|^UpdateSadpInfo$|^Upload|^GetUpload|^StartUploadFile$|^StopUploadFile$|^CloseUploadHandle$|^GetConfigFile|^SetConfigFile|^StartDownload|^StopDownload|^DownloadControl$|^GetDownload(State|StateInfo|FileProgress|FileState)$|^DownloadLogo$|^LogoSwitch$|^StartEmailTest$|^StopEmailTest$|^GetEmailTestProgress$|^StartNetworkFlowTest$|^StopNetworkFlowTest$|^StartGetDevState$|^StopGetDevState$'),
]

COMMAND_RULES = [
    ('thermal', r'THERM|FIRE|SMOKE|BLACKBODY|BODYTEMP|TEMPERATURE|MANUALTHERM|DEADPIXEL|BAREDATA'),
    ('access_intercom', r'ACS|CARD|DOOR|FINGERPRINT|ELEVATOR|VIS_|CALL|INDOOR|OUTDOOR|LOCK|AUDIO_CALL|ANTI_SNEAK|MULTI_CARD|GROUP_CFG|WEEK_PLAN|HOLIDAY|VERIFY|FACE_PARAM|ALLOWLIST|INTERCOM|SAFETYCABIN|ENTRANCE|PASSNUM|PERSON_STATISTICS'),
    ('its_traffic', r'VEHICLE|PARKING|TRAFFIC|TPS|PLATE|ITS|LANE|ITC|ETC|TOLL|EPOLICE|CARPORT|RADAR|SNAPCFG|VIOLATION|GATE|BARRIER|SHIPS|PDC|PERSONDENSITY|PERSONQUEUE|STUDENTS|GPS'),
    ('alarm_host', r'ALARMHOST|SENSOR|ZONE|SUBSYSTEM|WIRELESS|KEYBOARD|SIREN|REPEATER|ALARMCENTER|CENTER|PHONE|GPRS|NETWORKALARM|SAFETY|EXDEVICE|EXTERNAL'),
    ('matrix_decoder', r'MATRIX|DEC|WALL|SCREEN|MONITOR|WIN|LED|MCU|DISPLAY|VIDEOOUT|VGA|OUTPUT|SIGNAL|BASEMAP|SCENE|SPLIT|UNITEDMATRIX|TRUNK|CODESPLITTER|MULTISCREEN|PLAN|LCD|CONFERENCE|TERMINAL|SUBWND|BV|VS_|TVSCREEN'),
    ('nvr_storage', r'IPPARACFG|IPC_|IPCHAN|IPDEVICE|IPALARM|RAID|ARRAY|ISCSI|NAS|NFS|IPSAN|STORAGEDETECTION|DISK|HDGROUP|ZEROCHAN|CHAN_|CHANNEL|STREAM_SRC|STREAM_RECORD|STREAM_INFO|STREAM_MEDIA|PREVIEWCFG|AUX_VIDEO|LOCAL_|NVR|DVR_|MB|FIBER|OPTICAL|ANALOG|VIDEOWALL'),
    ('face_db', r'FACE|BLOCKLIST|BLACKLIST|HUMAN|FACELIB|FACECONTRAST|FACESNAP|SNAPDB|FACEDB|PICTURE_LIB|FDLIB'),
    ('vca_analytics', r'VCA|LOITERING|RAPIDMOVE|ATTENDED|UNATTENDED|GROUPDETECTION|HFPD|VQD|REGION|TRAVERSE|FIELD|LINE|AUDIOEXCEPTION|DEFOCUS|SCENECHANGE|BEHAVIOR|SMART|IVMS|EAGLE|SLAVECAMERA|TRACK|PARKING|LEAVE|RUN|HIGH|STICK|PRINT|PEOPLE|FALL|VIOLENT|CROWD|POSTURE|FRAMES|DETECTION|RULE|CALIB|HEATMAP|COUNTING|PEDESTRIAN|SAFETY_HELMET|INTRUSION'),
    ('inquest_court', r'INQUEST|TRIAL|COURT'),
    ('ptz', r'PTZ|PRESET|CRUISE|PATROL|POSITION|LIMIT|FOCUS|ZOOM|LENS|PARK|AUXILIARY|WIPER|DECODERCFG|ROTATE|POWEROFFMEMCFG'),
    ('audio', r'AUDIO|VOICE|TALK|SOUND|SPEAKER|MIC'),
    ('alarm', r'ALARMIN|ALARMOUT|EXCEPTION|EVENT|MOTION|HIDEALARM|VILOST|PIR|ALARM|LINKAGE|TRIGGER|SCHED|ARM|DEFENCE|AUXALARM'),
    ('playback', r'RECORD|PLAYBACK|BACKUP|LABEL|LOCK|STORAGE|QUOTA|CAPTURE|JPEG|PICTURE|PIC_'),
    ('maintenance', r'TIME|NTP|ZONEANDDST|DST|NET|IP|WIFI|WLAN|AP_|DDNS|UPNP|PPPOE|EMAIL|FTP|SNMP|HTTP|RTSP|SADP|ONVIF|USER|PASSWORD|SECURITY|LOG|HDCFG|DEVICECFG|DEVICE|UPGRADE|REBOOT|RESTORE|SERVER|PORT|CLOUD|EZVIZ|GBT28181|SIP|ISUP|EHOME|PLATFORM|CERT|SSL|DNS|MTU|BONDING|LINK|QOS|MULTICAST|MAC|802|FILTER|PORTMAP|ROUTE|GPRS|DIAL|SMS|MODEM|3G|4G|SIM'),
    ('preview', r'COMPRESS|STREAM|VIDEO|ENCODE|ROI|SVC|SMARTCODEC|H265|BITRATE|RESOLUTION'),
    ('config', r'PICCFG|SHOWSTRING|OSD|CCDPARAM|IMAGE|ISP|DEFOG|WDR|BLC|IR|DAYNIGHT|EXPOSURE|GAIN|WHITEBALANCE|DENOISE|CORRIDOR|MIRROR|DEVICEPARAM|EFFECT|COLOR|SUPPLEMENT|LIGHT|PRIVACY|MASK|SNAP|INPUT|ABILITY|CFG|PARAM|INFO|STATUS|STATE'),
    ('serial', r'RS232|RS485|SERIAL|TRANSPARENT|COM'),
]

RANK = {'not_done': 0, 'not_applicable': 1, 'implemented': 2, 'compared_sdk': 3, 'verified_physical': 4}

# Explicit classes for the statuses written before 2026-11-27 (see SDK_COVERAGE.md history).
LEGACY = {
    'not_audited': 'not_done',
    'partial_semantic_equivalent': 'implemented',
    'codec_lifecycle_reference_examined': 'implemented',
    'serializer_candidate_physical_unverified': 'compared_sdk',
    'native_voice_send_loopback_only': 'compared_sdk',
    'native_g711_codec_samples_verified': 'compared_sdk',
    'camera_jpeg_candidate_partial_semantics': 'implemented',
    'native_audio_read_selected_fields_verified': 'verified_physical',
    'candidate_read_subset_verified': 'verified_physical',
    'private_transport_AV_validation_synthetic_only': 'compared_sdk',
    'native_stdxml_services_read_subset_verified': 'verified_physical',
    'candidate_guarded_write_loopback_verified_physical_write_unverified': 'implemented',
    'candidate_matches_sdk_physical_telemetry_unverified': 'compared_sdk',
    'candidate_read_verified_samples': 'verified_physical',
    'candidate_serializer_matches_sdk_no_physical_effect_verified': 'compared_sdk',
    'candidate_serializer_verified_physical_write_unverified': 'compared_sdk',
    # 23 selected fields only, no SET transport, no full contract: not a full SDK comparison.
    'pure_preparation_selected_fields_verified': 'implemented',
}
NEW = {
    'implemented_loopback': 'implemented',
    'client_side_python_equivalent': 'implemented',
    'sdk_compared': 'compared_sdk',
    'physically_verified': 'verified_physical',
    'not_applicable_available_devices': 'not_applicable',
    'not_done': 'not_done',
}

def coverage_class(status):
    if status in NEW:
        return NEW[status]
    if status in LEGACY:
        return LEGACY[status]
    raise SystemExit('Unknown status %r: add it to LEGACY or NEW explicitly.' % status)



status_class = coverage_class


# Camera-relevant identifiers that the token rules below would misplace.
COMMAND_OVERRIDES = {
    'ZONEANDDST': 'maintenance', 'HTTPS_CFG': 'maintenance', 'STORAGE_SERVER_SWITCH': 'maintenance',
    'FOCUSMODECFG': 'config', 'AEMODECFG': 'config', 'PRESETCFG': 'ptz', 'LIMITCFG': 'ptz',
    'DECODERCFG': 'ptz', 'DECODERCFG_V30': 'ptz', 'DECODERCFG_V40': 'ptz',
    'TRAVERSE_PLANE_DETECTION': 'vca_analytics', 'SCENECHANGE_DETECTIONCFG': 'vca_analytics',
    'SAFETY_HELMET_TRIGGER': 'vca_analytics', 'SAFETY_HELMET_SCHEDULE': 'vca_analytics',
    'SAFETY_HELMET_SCHEDULE_CAPABILITIES': 'vca_analytics', 'FACESNAPCFG': 'face_db',
    'TRIAL_MICROPHONE_STATUS': 'inquest_court', 'ALARMHOST_NETCFG': 'alarm_host', 'ALARMHOST_NETCFG_V50': 'alarm_host',
    'ALARMCENTER_NETCFG': 'alarm_host', 'ALARMDIALMODECFG': 'alarm_host',
    'RESOLUTION_SWITCH': 'preview', 'RESOLUTION_SWITCH_CAPABILITIES': 'preview', 'PREVIEW_SWITCH_CFG': 'preview',
}


def classify(name, rules):
    short = name[8:] if name.startswith('NET_DVR_') else name
    if rules is COMMAND_RULES:
        bare = re.sub(r'^(GET|SET)_', '', short)
        if bare in COMMAND_OVERRIDES:
            return COMMAND_OVERRIDES[bare]
        for family, pattern in rules:
            # Command tokens: an alternative must start at a token boundary, so that
            # e.g. ETC does not match NETCFG and TPS does not match HTTPS.
            if re.search(r'(?:^|_)(?:%s)' % pattern, bare):
                return family
        return 'other_device'
    for family, pattern in rules:
        if re.search(pattern, short):
            return family
    return 'other_device'


def load():
    return json.loads(INVENTORY.read_text(encoding='utf-8'))


def assignments(data):
    rows = []
    for item in data['functions']:
        rows.append(('function', item['name'], item.get('family') or classify(item['name'], FUNCTION_RULES), item.get('status')))
    for item in data['configuration_commands']:
        rows.append(('command', item['name'], item.get('family') or classify(item['name'], COMMAND_RULES), item.get('status')))
    return rows


def table(data):
    counts = collections.defaultdict(collections.Counter)
    for kind, _, family, status in assignments(data):
        counts[(family, kind)][status_class(status)] += 1
        counts[(family, kind)]['total'] += 1
    lines = ['| Famiglia | Priorita | Tipo | Totale | Implementate | Confrontate con SDK | Verificate fisicamente | Non applicabili | Da fare |',
             '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |']
    for family, (title, priority) in sorted(FAMILIES.items(), key=lambda item: (item[1][1], item[0])):
        for kind in ('function', 'command'):
            c = counts.get((family, kind))
            if not c:
                continue
            lines.append('| %s (`%s`) | %d | %s | %d | %d | %d | %d | %d | %d |' % (
                title, family, priority, 'funzioni' if kind == 'function' else 'comandi GET/SET', c['total'],
                c['implemented'] + c['compared_sdk'] + c['verified_physical'], c['compared_sdk'] + c['verified_physical'],
                c['verified_physical'], c['not_applicable'], c['not_done']))
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    sub.add_parser('table'); sub.add_parser('check')
    one = sub.add_parser('list'); one.add_argument('family')
    args = parser.parse_args(); data = load(); rows = assignments(data)
    if args.mode == 'table':
        print(table(data))
    elif args.mode == 'check':
        unknown = sorted({family for _, _, family, _ in rows} - set(FAMILIES))
        print('rows', len(rows), 'unknown families', unknown)
        return 1 if unknown else 0
    else:
        for kind, name, family, status in rows:
            if family == args.family:
                print(kind, name, status)
    return 0


if __name__ == '__main__':
    sys.exit(main())
