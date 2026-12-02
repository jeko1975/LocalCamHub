/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
window.lchVideoState={joined:false,publishing:false,audioMuted:true,videoMuted:true,audioTracks:0,audioChoice:false,cameraChoice:false,cameraError:null,cameraBusy:false,error:null,exitRequested:false};
const state=window.lchVideoState;
const status=document.getElementById('status');
const grid=document.getElementById('grid');
const params=new URLSearchParams(location.search);
const camera=params.get('mode')==='camera';
const streams=new Map();
let publisher,cameraStream,cameraName,selfView;
let accessAllowed=false,accessGeneration=0,accessCameraOff=false;
let placeholderTimer=null;
let cameraAttempt=0;
const meetingTimers=[];
let settings={width:640,height:480,fps:20,bitrate:800000};
let listening=false,refreshing=false;
window.ngAudioAllowed=false;window.ngAudioChoice=false;
let layout='compact';let featured=new Set();
try{layout=localStorage.getItem('lchLayout')||'compact';featured=new Set(JSON.parse(localStorage.getItem('lchFeatured')||'[]').filter(n=>/^cam-[a-z0-9_-]+$/.test(n)));}catch(e){}
if(!['compact','large'].includes(layout))layout='compact';
function fail(message){if(state.exitRequested)return;state.publishing=false;state.mediaError=message;status.textContent=message;}
function meetingStatus(){if(state.exitRequested||!accessAllowed)return;status.textContent=state.cameraError?'Sei collegato · '+state.cameraError:state.audioMuted?'Sei collegato · microfono spento':'Sei collegato · microfono acceso';}
async function getJSON(path,options={}){const r=await fetch(path,{...options,headers:{...options.headers,'X-LCH-UI-Version':window.lchUpdates?.version||''},signal:AbortSignal.timeout(10000)});if(!r.ok)throw Error('Collegamento al server: '+r.status);return r.json();}
function saveLayout(){try{localStorage.setItem('lchLayout',layout);localStorage.setItem('lchFeatured',JSON.stringify([...featured]));}catch(e){}}
function applyLayout(){
 grid.className='layout-'+layout;
 let first=true;
 for(const card of grid.children){card.classList.toggle('featured',false);card.classList.toggle('main-camera',false);}
 const layoutControl=document.getElementById('layout-select');if(layoutControl.value!==layout)layoutControl.value=layout;saveLayout();
 window.lchCameras.arrange?.(grid);
}
window.ngViewLayout={get:()=>({layout,featured:[]})};
document.addEventListener('ng-view-profile',event=>{const value=event.detail;if(!['compact','large','focus'].includes(value.layout))return;layout=value.layout==='focus'?'compact':value.layout;featured=new Set();applyLayout();});
function tile(name,self=false){
 const card=document.createElement('section');card.className='tile'+(self?' self':'');card.dataset.name=name;
 const video=document.createElement('video');video.autoplay=true;video.muted=true;video.playsInline=true;
 const header=document.createElement('div');header.className='tile-header';
 const label=document.createElement('span');label.className='name';label.textContent=name.replace(/^cam-/,'');label.title=label.textContent;
 const you=document.createElement('span');you.className='badge you';you.textContent='Tu';you.hidden=!self;
 const audio=document.createElement('span');audio.className='badge audio-on';audio.textContent='Microfono acceso';audio.hidden=true;

 const zoom=document.createElement('button');zoom.textContent='⛶';zoom.title='Ingrandisci questa telecamera a schermo intero';zoom.setAttribute('aria-label',zoom.title);zoom.onclick=()=>card.requestFullscreen();
 const consent=document.createElement('button');consent.className='consent';consent.hidden=true;consent.type='button';consent.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M11 5 6 9H3v6h3l5 4z"/><g class="audio-waves"><path d="M15.5 8.5a5 5 0 0 1 0 7M19 5a10 10 0 0 1 0 14"/></g><path class="audio-slash" d="m16 9 6 6m0-6-6 6"/></svg>';
 const retry=document.createElement('button');retry.className='retry-camera';retry.textContent='Riprova';retry.hidden=true;retry.onclick=()=>enableCamera();
 const title=document.createElement('div');title.className='tile-title';title.append(label,you,audio);const actions=document.createElement('div');actions.className='tile-actions';actions.append(zoom,consent);header.append(title,actions);card.append(video,header);if(self)card.append(retry);grid.append(card);window.lchCameras.decorate?.(card);applyLayout();return{card,video,label,audio,consent,retry};
}
class VideoConnection{
 constructor(name,mode,video,stream=null,audio=false){Object.assign(this,{name,mode,video,stream,audio,closed:false,pc:null,resource:null,timer:null});}
 async connect(){
  if(this.closed||this.connecting||state.exitRequested||!accessAllowed)return;this.connecting=true;
  const pc=this.pc=new RTCPeerConnection({iceServers:[]});
  const controller=this.controller=new AbortController();
  try{
   const received=new MediaStream();
   pc.ontrack=e=>{if(this.closed||this.pc!==pc||state.exitRequested)return;received.addTrack(e.track);this.video.srcObject=received;const receiver=e.receiver;if('playoutDelayHint' in receiver)receiver.playoutDelayHint=0.05;this.video.play().catch(()=>{});};
   pc.onconnectionstatechange=()=>{
    if(this.closed||this.pc!==pc||state.exitRequested)return;
    if(pc.connectionState==='connected')this.lastError=null;
    if(this.mode==='whip'&&pc.connectionState==='connected'){
     state.joined=true;state.publishing=true;state.videoMuted=!state.cameraChoice;state.error=null;state.mediaError=null;
     state.audioMuted=this.stream.getAudioTracks().length===0;state.audioChoice=window.ngAudioChoice;state.audioAllowed=window.ngAudioAllowed;
     meetingStatus();updateControls();
    }
    if(['disconnected','failed','closed'].includes(pc.connectionState)){if(this.mode==='whip')fail('Riconnessione del video in corso');this.restart();}
   };
   if(this.stream){
    if(this.stream.getAudioTracks().length&&!(window.ngAudioAllowed&&window.ngAudioChoice))throw Error('Audio non autorizzato');
    for(const track of this.stream.getTracks()){if(track.kind==='video')track.onended=lostCamera;pc.addTrack(track,this.stream);}
   }else{pc.addTransceiver('video',{direction:'recvonly'});if(this.audio)pc.addTransceiver('audio',{direction:'recvonly'});}
   await pc.setLocalDescription(await pc.createOffer());
   if(pc.iceGatheringState!=='complete')await new Promise((resolve,reject)=>{const finish=error=>{clearTimeout(timer);controller.signal.removeEventListener('abort',cancel);error?reject(error):resolve();};const cancel=()=>finish(new DOMException('Sessione chiusa','AbortError'));const timer=setTimeout(()=>finish(Error('Timeout collegamento video')),10000);controller.signal.addEventListener('abort',cancel,{once:true});pc.addEventListener('icegatheringstatechange',()=>{if(pc.iceGatheringState==='complete')finish();});if(controller.signal.aborted)cancel();});
   if(this.closed||this.pc!==pc||state.exitRequested)return;
   const r=await fetch('/rtc/'+encodeURIComponent(this.name)+'/'+this.mode,{method:'POST',headers:{'Content-Type':'application/sdp'},body:pc.localDescription.sdp,signal:AbortSignal.any([controller.signal,AbortSignal.timeout(30000)])});
   if(!r.ok)throw Error(this.name.startsWith('cam-ip-')&&r.status===503?await r.text():'Server video: '+r.status);
   this.resource=r.headers.get('Location');if(!this.resource||!this.resource.startsWith('/rtc/'))throw Error('Sessione video non valida');
   if(this.closed||this.pc!==pc||state.exitRequested){await this.release();return;}
   await pc.setRemoteDescription({type:'answer',sdp:await r.text()});
   if(this.stream)for(const sender of pc.getSenders())if(sender.track&&sender.track.kind==='video'){const p=sender.getParameters();for(const encoding of p.encodings){encoding.maxBitrate=settings.bitrate;encoding.maxFramerate=settings.fps;}await sender.setParameters(p);}
  }catch(e){if(!this.closed&&!state.exitRequested){this.lastError=e.message;if(this.mode==='whip')fail(e.message);this.restart();}}
  finally{this.connecting=false;}
 }
 async release(){if(this.controller)this.controller.abort();const pc=this.pc;this.pc=null;if(pc){pc.onconnectionstatechange=null;pc.ontrack=null;pc.close();}const resource=this.resource;this.resource=null;if(resource)try{await fetch(resource,{method:'DELETE',signal:AbortSignal.timeout(3000)})}catch(e){}}
 restart(){if(this.timer||this.closed)return;this.timer=setTimeout(async()=>{this.timer=null;await this.release();if(!this.closed)this.connect();},3000);}
 async close(){this.closed=true;clearTimeout(this.timer);await this.release();}
}
function updateControls(){
 if(!camera)return;
 const mic=document.getElementById('mic-control');mic.disabled=state.exitRequested||!window.ngAudioAllowed||!cameraStream;mic.classList.toggle('off',!window.ngAudioChoice);mic.classList.toggle('active',window.ngAudioChoice);
 document.getElementById('mic-label').textContent=window.ngAudioChoice?'Microfono acceso':'Microfono spento';document.getElementById('mic-slash').style.display=window.ngAudioChoice?'none':'';
 const hint=document.getElementById('audio-hint');hint.hidden=false;hint.textContent=window.ngAudioAllowed?'Il server consente l’audio · scegli tu se accendere il microfono':'Il server non consente l’audio · il microfono resta spento';
 if(selfView){selfView.audio.hidden=!window.ngAudioChoice;selfView.card.classList.toggle('camera-off',!state.cameraChoice);}
 const cam=document.getElementById('camera-control');cam.disabled=state.cameraBusy||state.exitRequested;cam.classList.toggle('off',!state.cameraChoice);cam.classList.toggle('active',state.cameraChoice);document.getElementById('camera-label').textContent=state.cameraBusy?'Avvio webcam…':state.cameraChoice?'Webcam accesa':state.cameraError?'Riprova webcam':'Webcam spenta';document.getElementById('camera-slash').style.display=state.cameraChoice?'none':'';
 if(selfView)selfView.card.dataset.cameraMessage=state.cameraBusy?'Avvio webcam…':state.cameraError?'Webcam non disponibile':'Webcam disattivata';
 if(selfView){selfView.retry.hidden=!state.cameraError||state.cameraChoice;selfView.retry.disabled=state.cameraBusy||state.exitRequested;selfView.retry.textContent=state.cameraBusy?'Avvio webcam…':'Riprova';}
}
function placeholderVideo(){
 clearInterval(placeholderTimer);const canvas=document.createElement('canvas');canvas.width=settings.width;canvas.height=settings.height;
 const ctx=canvas.getContext('2d');const draw=()=>{ctx.fillStyle='#152030';ctx.fillRect(0,0,canvas.width,canvas.height);ctx.fillStyle='#a7b0c3';ctx.textAlign='center';ctx.font='22px system-ui';ctx.fillText(state.cameraBusy?'Avvio webcam…':state.cameraError?'Webcam non disponibile':'Webcam disattivata',canvas.width/2,canvas.height/2);};
 draw();placeholderTimer=setInterval(draw,1000);return canvas.captureStream(1);
}
async function replaceVideo(replacement,enabled){
 const generation=accessGeneration,original=cameraStream;
 const tracks=replacement.getVideoTracks();if(state.exitRequested||state.updating||!accessAllowed||!original){for(const t of replacement.getTracks())t.stop();return;}
 const old=cameraStream.getVideoTracks();const sender=publisher&&publisher.pc&&publisher.pc.getSenders().find(s=>s.track&&s.track.kind==='video');
 try{if(sender)await sender.replaceTrack(tracks[0]);}catch(e){for(const t of replacement.getTracks())t.stop();throw e;}
 if(state.exitRequested||state.updating||!accessAllowed||generation!==accessGeneration||cameraStream!==original){for(const t of replacement.getTracks())t.stop();return;}
 for(const t of old){t.onended=null;cameraStream.removeTrack(t);t.stop();}for(const t of tracks){t.onended=lostCamera;cameraStream.addTrack(t);}
 if(enabled){clearInterval(placeholderTimer);placeholderTimer=null;}
 selfView.video.srcObject=cameraStream;state.cameraChoice=enabled;state.videoMuted=!enabled;updateControls();
}
function cameraMessage(error){return({NotAllowedError:'Permesso webcam negato. Puoi vedere le altre telecamere.',NotFoundError:'Nessuna webcam disponibile. Puoi vedere le altre telecamere.',NotReadableError:'Webcam occupata o non disponibile. Puoi vedere le altre telecamere.',TimeoutError:'La webcam non risponde. Puoi vedere le altre telecamere.'})[error.name]||'Webcam non disponibile. Puoi vedere le altre telecamere.';}
async function enableCamera(){
 if(state.cameraBusy||state.exitRequested||state.updating||!accessAllowed)return;accessCameraOff=false;const attempt=++cameraAttempt;state.cameraBusy=true;updateControls();let timer;
 try{
  const request=navigator.mediaDevices.getUserMedia({video:{width:{ideal:settings.width},height:{ideal:settings.height},frameRate:{ideal:settings.fps,max:settings.fps}},audio:false}).then(stream=>{if(attempt!==cameraAttempt||(state.exitRequested||state.updating||!accessAllowed)){for(const t of stream.getTracks())t.stop();throw new DOMException('Richiesta annullata','AbortError');}return stream;});
  const stream=await Promise.race([request,new Promise((_,reject)=>{timer=setTimeout(()=>{if(attempt===cameraAttempt)cameraAttempt++;reject(new DOMException('Webcam non disponibile','TimeoutError'));},15000);})]);
  if(stream.getAudioTracks().length){for(const t of stream.getTracks())t.stop();throw Error('Audio iniziale inatteso');}
  await replaceVideo(stream,true);state.cameraError=null;
 }catch(e){if(!state.exitRequested)state.cameraError=cameraMessage(e);}
 finally{clearTimeout(timer);state.cameraBusy=false;updateControls();meetingStatus();}
}
async function lostCamera(){if(state.exitRequested||!state.cameraChoice)return;state.cameraError='Webcam non disponibile. Puoi vedere le altre telecamere.';try{await replaceVideo(placeholderVideo(),false);}catch(e){}meetingStatus();}
async function publish(){
 const name=(params.get('name')||'pc').toLowerCase().replace(/[^a-z0-9_-]/g,'_').slice(0,70);
 if(!accessAllowed)return;const generation=accessGeneration;
 cameraName=window.lchAccess.current?.stream||'cam-'+name;if(!selfView)selfView=tile(cameraName,true);
 for(const id of ['mic-control','camera-control','leave-control'])document.getElementById(id).hidden=false;
 try{
  const data=await getJSON('/api/streams');settings=data.settings;
  const consent=await getJSON('/api/audio/'+cameraName);window.ngAudioAllowed=consent.allowed;state.audioAllowed=consent.allowed;
  if(state.exitRequested||state.updating||!accessAllowed||generation!==accessGeneration)return;state.error=null;cameraStream=placeholderVideo();
  selfView.video.srcObject=cameraStream;
  publisher=new VideoConnection(cameraName,'whip',selfView.video,cameraStream);updateControls();publisher.connect();const restoreOff=window.lchUpdates?.restoreCameraOff();accessCameraOff=accessCameraOff||!!restoreOff;if(!accessCameraOff)enableCamera();
 }catch(e){if(!state.exitRequested&&accessAllowed){state.error='Collegamento al server non disponibile';status.textContent=state.error;setTimeout(()=>{if(!state.exitRequested&&accessAllowed&&generation===accessGeneration)publish();},3000);}}
}
async function changeAudio(){
 if(state.exitRequested||!accessAllowed)return;const generation=accessGeneration;
 const button=document.getElementById('mic-control');button.disabled=true;
 try{
  const consent=await getJSON('/api/audio/'+cameraName);if(state.exitRequested||state.updating||!accessAllowed||generation!==accessGeneration)return;if(!consent.allowed)throw Error('Il server non consente l’audio');
  if(window.ngAudioChoice){for(const track of cameraStream.getAudioTracks()){track.stop();cameraStream.removeTrack(track);}window.ngAudioChoice=false;}
  else{window.ngAudioChoice=true;try{const mic=await navigator.mediaDevices.getUserMedia({video:false,audio:true});if(state.exitRequested||state.updating||!accessAllowed||generation!==accessGeneration){for(const t of mic.getTracks())t.stop();window.ngAudioChoice=false;return;}for(const track of mic.getAudioTracks())cameraStream.addTrack(track);}catch(e){window.ngAudioChoice=false;throw e;}}
  await publisher.close();if(state.exitRequested||state.updating||!accessAllowed||generation!==accessGeneration)return;publisher=new VideoConnection(cameraName,'whip',selfView.video,cameraStream);
  state.audioChoice=window.ngAudioChoice;state.audioMuted=!window.ngAudioChoice;state.audioTracks=cameraStream.getAudioTracks().length;updateControls();await publisher.connect();
 }catch(e){status.textContent='Microfono: '+e.message;}finally{updateControls();}
}
async function watchConsent(){
 if(!cameraName||state.exitRequested)return;
 try{
  const data=await getJSON('/api/audio/'+cameraName);
  if(state.exitRequested)return;
  const changed=['width','height','fps','bitrate'].some(k=>data.settings[k]!==settings[k]);
  if(data.allowed!==window.ngAudioAllowed||changed){if(cameraStream)for(const track of cameraStream.getAudioTracks())track.stop();location.reload();}
 }catch(e){}
}
window.ngPrepareUpdate=async()=>{
 state.updating=true;cameraAttempt++;
 for(const timer of meetingTimers)clearInterval(timer);clearInterval(placeholderTimer);
 if(cameraStream)for(const track of cameraStream.getTracks()){track.onended=null;track.stop();}
 await Promise.allSettled([...(publisher?[publisher.close()]:[]),...Array.from(streams.values(),item=>item.connection.close())]);
};
let lastCameraData=null;
async function renderStreams(data){
 const generation=accessGeneration;
 if(state.exitRequested||state.updating||!accessAllowed)return;
 window.lchCameras.update(data.items,!!data.can_configure_cameras);
 window.ngEvents.update(!!data.can_configure_cameras,data.items);
 window.ngCameraControls.update(!!data.can_configure_cameras);
 const visible=data.items.filter(entry=>window.lchCameras.visible(entry));
 if(selfView)selfView.card.hidden=!visible.some(entry=>entry.name===cameraName);
 const active=new Set(visible.filter(entry=>entry.name!==cameraName).map(entry=>entry.name));
 for(const [name,item] of streams)if(!active.has(name)){await item.connection.close();item.view.card.remove();streams.delete(name);}
 for(const entry of visible){
  if(!accessAllowed||generation!==accessGeneration)return;
  if(entry.name===cameraName)continue;
  let item=streams.get(entry.name);
  if(item&&(item.connection.audio!==entry.audio_enabled||item.connectable!==entry.connectable||item.permissions!==JSON.stringify(entry.permissions))){await item.connection.close();item.view.card.remove();streams.delete(entry.name);item=null;}
  if(!accessAllowed||generation!==accessGeneration)return;
  if(!item){
   const view=tile(entry.name);view.video.muted=!listening;
   const connection=new VideoConnection(entry.name,'whep',view.video,null,entry.audio_enabled);
   const history=document.createElement('button');history.type='button';history.textContent='◷';history.title='Registrazioni microSD e archivio sul server';history.setAttribute('aria-label','Eventi registrati · '+entry.label);history.hidden=entry.kind!=='ip'||!entry.permissions?.recordings;history.onclick=()=>window.ngEvents.open(entry.camera_id,entry.label);view.card.querySelector('.tile-actions').append(history);
   const controls=document.createElement('button');controls.type='button';controls.textContent='⚙';controls.title='Movimento e impostazioni della telecamera';controls.setAttribute('aria-label','Controlli telecamera · '+entry.label);controls.hidden=entry.kind!=='ip'||!(entry.permissions?.ptz||entry.permissions?.configure);controls.onclick=()=>window.ngCameraControls.open(entry,view.video);view.card.querySelector('.tile-actions').append(controls);
   const badge=document.createElement('span');badge.className='feed-state';badge.hidden=entry.kind!=='ip';view.card.append(badge);
   item={view,connection,badge,connectable:entry.connectable,permissions:JSON.stringify(entry.permissions)};streams.set(entry.name,item);
   if(entry.connectable)connection.connect();
  }
  item.view.label.textContent=entry.label||entry.name.replace(/^cam-/,'');item.view.label.title=item.view.label.textContent;
  item.view.card.classList.toggle('ip-camera',entry.kind==='ip');
  const connected=item.connection.pc?.connectionState==='connected';
  item.badge.hidden=entry.kind!=='ip'||connected;item.badge.textContent=entry.connectable?'Collegamento video…':entry.status||'Non disponibile';
  if(entry.kind==='ip'&&item.connection.lastError)item.badge.textContent=item.connection.lastError;
  item.view.audio.hidden=!entry.audio_enabled;
  item.view.consent.hidden=!data.can_control_audio||entry.kind==='ip';
  item.view.consent.title=entry.audio_allowed?'Disabilita audio del client':'Abilita audio del client';item.view.consent.setAttribute('aria-label',item.view.consent.title+' · '+(entry.label||entry.name));item.view.consent.setAttribute('aria-pressed',String(!!entry.audio_allowed));item.view.consent.classList.toggle('enabled',!!entry.audio_allowed);
  item.view.consent.onclick=async()=>{try{await getJSON('/api/audio/'+entry.name,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({allowed:!entry.audio_allowed})});refresh();}catch(e){status.textContent='Il consenso si modifica dal server';}};
 }
 const meetCount=data.items.filter(e=>e.kind==='meet').length,ipCount=data.items.length-meetCount;
 document.getElementById('summary').textContent=meetCount+' webcam Meet · '+ipCount+' canali IP · '+visible.length+' in questa vista';
 document.getElementById('participants-label').textContent='Telecamere ('+data.items.length+')';document.getElementById('participant-total').textContent='('+data.items.length+')';
 const list=document.getElementById('participant-list');list.replaceChildren();
 for(const entry of data.items){const li=document.createElement('li'),avatar=document.createElement('span'),label=document.createElement('span');avatar.className='avatar';avatar.textContent=(entry.label||entry.name).slice(0,2).toUpperCase();label.textContent=(entry.label||entry.name)+(entry.name===cameraName?' · Tu':'');li.append(avatar,label);list.append(li);}
 if(!camera)status.textContent=meetCount+' / 20 webcam Meet · '+ipCount+' canali IP · audio spento'+(data.camera_config_error?' · Configurazione IP da verificare':'');
 document.getElementById('empty').hidden=!!Array.from(grid.children).some(card=>!card.hidden);applyLayout();
}
async function refresh(){
 if(refreshing||state.exitRequested||!accessAllowed)return;const generation=accessGeneration;refreshing=true;
 try{const data=await getJSON('/api/streams');if(!accessAllowed||generation!==accessGeneration)return;lastCameraData=data;await queueRender();}
 catch(e){if(accessAllowed&&generation===accessGeneration)status.textContent=e.message;}finally{refreshing=false;}
}
let renderQueue=Promise.resolve();
function queueRender(){renderQueue=renderQueue.catch(()=>{}).then(()=>lastCameraData?renderStreams(lastCameraData):undefined);return renderQueue;}
document.addEventListener('lch-camera-view',()=>{queueRender();});

document.getElementById('mic-control').onclick=changeAudio;
async function changeCamera(){
 if(!cameraStream||state.exitRequested)return;if(!state.cameraChoice){await enableCamera();return;}
 try{accessCameraOff=true;state.cameraError=null;await replaceVideo(placeholderVideo(),false);meetingStatus();}catch(e){status.textContent='Webcam non disponibile';}
}
document.getElementById('camera-control').onclick=changeCamera;
document.getElementById('speaker-control').onclick=()=>{listening=!listening;for(const item of streams.values()){item.view.video.muted=!listening;item.view.video.play().catch(()=>{});}const button=document.getElementById('speaker-control');button.classList.toggle('off',!listening);button.classList.toggle('active',listening);document.getElementById('speaker-label').textContent=listening?'Ascolto acceso':'Ascolto spento';document.getElementById('speaker-slash').style.display=listening?'none':'';};
function toggleParticipants(){const pane=document.getElementById('participants');pane.hidden=!pane.hidden;document.getElementById('meeting').classList.toggle('with-participants',!pane.hidden);}
document.getElementById('participants-control').onclick=toggleParticipants;document.getElementById('close-participants').onclick=toggleParticipants;
document.getElementById('fullscreen-control').onclick=()=>document.fullscreenElement?document.exitFullscreen():document.documentElement.requestFullscreen();
document.getElementById('layout-select').onchange=e=>{layout=e.target.value;if(layout==='focus'&&!featured.size&&grid.firstElementChild)featured.add(grid.firstElementChild.dataset.name);applyLayout();};
document.getElementById('leave-control').onclick=async()=>{if(state.exitRequested)return;state.exitRequested=true;state.joined=false;state.publishing=false;state.error=null;cameraAttempt++;for(const timer of meetingTimers)clearInterval(timer);clearInterval(placeholderTimer);if(cameraStream)for(const track of cameraStream.getTracks()){track.onended=null;track.stop();}status.textContent='Ti sei scollegato da LocalCamHub';history.replaceState(null,'',location.pathname+location.search+'#lch-left');for(const id of ['mic-control','camera-control','leave-control'])document.getElementById(id).disabled=true;await Promise.allSettled([...(publisher?[publisher.close()]:[]),...Array.from(streams.values(),item=>item.connection.close())]);};
const started=Date.now();meetingTimers.push(setInterval(()=>{const seconds=Math.floor((Date.now()-started)/1000);document.getElementById('clock').textContent=String(Math.floor(seconds/60)).padStart(2,'0')+':'+String(seconds%60).padStart(2,'0');},1000));
async function accessChanged(value){
 if(state.joined)accessCameraOff=!state.cameraChoice&&!state.cameraBusy;
 accessAllowed=value.state==='allowed';state.accessConnectingAt=accessAllowed?Date.now():0;state.accessState=value.state;state.error=null;accessGeneration++;
 document.dispatchEvent(new Event('ng-access-change'));
 cameraAttempt++;state.cameraBusy=false;
 if(cameraStream)for(const track of cameraStream.getTracks()){track.onended=null;track.stop();}
 clearInterval(placeholderTimer);placeholderTimer=null;
 await Promise.allSettled([...(publisher?[publisher.close()]:[]),...Array.from(streams.values(),item=>item.connection.close())]);
 publisher=null;cameraStream=null;selfView=null;streams.clear();grid.replaceChildren();lastCameraData=null;state.joined=false;state.publishing=false;state.cameraChoice=false;state.audioChoice=false;state.videoMuted=true;state.audioMuted=true;window.ngAudioChoice=false;
 for(const id of ['mic-control','camera-control'])document.getElementById(id).hidden=true;document.getElementById('leave-control').hidden=!camera;
 if(accessAllowed&&!state.exitRequested&&!state.updating){if(camera)publish();refresh();}
 else{status.textContent=window.lchAccess.message(value.state);document.getElementById('summary').textContent='Accesso alle telecamere sospeso';document.getElementById('empty').hidden=true;document.getElementById('participant-list').replaceChildren();document.getElementById('participant-total').textContent='(0)';document.getElementById('participants-label').textContent='Telecamere (0)';}
}
window.lchAccess.start(accessChanged);
meetingTimers.push(setInterval(watchConsent,3000));meetingTimers.push(setInterval(refresh,5000));
meetingTimers.push(setInterval(async()=>{if(!publisher||!publisher.pc)return;try{for(const report of (await publisher.pc.getStats()).values())if(report.type==='outbound-rtp'&&report.kind==='video'){state.framesSent=report.framesSent||0;state.bytesSent=report.bytesSent||0;state.width=report.frameWidth;state.height=report.frameHeight;state.fps=report.framesPerSecond;}state.audioTracks=cameraStream.getAudioTracks().length;}catch(e){}},3000));
addEventListener('beforeunload',()=>{clearInterval(placeholderTimer);if(publisher)publisher.close();for(const item of streams.values())item.connection.close();if(cameraStream)for(const t of cameraStream.getTracks())t.stop();});
