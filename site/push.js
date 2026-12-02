/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
// Notifiche sul telefono (Web Push): iscrizione con consenso esplicito, regole per utente,
// pagina dell'evento aperta dal tocco sulla notifica. Indipendente dal resto della UI.
window.lchPush=(()=>{
 const RENEW_CACHE='lch-push',RENEW_KEY='/lch-push-renew';
 const DAYS=['Lu','Ma','Me','Gi','Ve','Sa','Do'];
 const KIND_LABELS={motion:'Movimento',plate:'Targa riconosciuta',camera_offline:'Telecamera non raggiungibile',camera_online:'Telecamera di nuovo raggiungibile',sd_error:'Errore copia microSD',recording_error:'Registrazione continua sospesa',disk_low:'Disco archivio quasi pieno',test:'Notifica di prova'};
 const el=(tag,text,attrs)=>{const n=document.createElement(tag);if(text!==undefined&&text!==null)n.textContent=text;for(const [k,v] of Object.entries(attrs||{}))n[k]=v;return n;};
 const supported=()=>'serviceWorker' in navigator&&'PushManager' in window&&'Notification' in window;
 const standalone=()=>!!(window.matchMedia?.('(display-mode: standalone)')?.matches||navigator.standalone);
 const ios=()=>/iPhone|iPad|iPod/.test(navigator.userAgent||'')||navigator.platform==='MacIntel'&&navigator.maxTouchPoints>1;
 let state=null,subscription=null,registration=null,eventInfo=null,caInfo=null;
 async function api(path,body){
  const response=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{}),credentials:'same-origin',signal:AbortSignal.timeout(15000)});
  if(!response.ok)throw Error((await response.text()).slice(0,300)||'Richiesta non riuscita');
  return response.json();
 }
 function decodeKey(value){
  const padded=(value+'='.repeat((4-value.length%4)%4)).replace(/-/g,'+').replace(/_/g,'/');
  return Uint8Array.from(atob(padded),c=>c.charCodeAt(0));
 }
 // --- finestra ----------------------------------------------------------
 const dialog=el('dialog',undefined,{className:'camera-dialog',id:'push-dialog'});
 const header=el('header');header.append(el('h2','Notifiche sul telefono'));
 const close=el('button','Chiudi ×',{type:'button',id:'push-close'});close.onclick=()=>dialog.close();header.append(close);
 const eventBox=el('section',undefined,{id:'push-event',hidden:true});
 const intro=el('p','Ricevi su questo telefono o browser gli eventi delle telecamere che puoi vedere. Le regole valgono solo per questo dispositivo e si possono cambiare o revocare in qualsiasi momento.');
 const status=el('p','',{id:'push-status',role:'status'});status.setAttribute('aria-live','polite');
 const help=el('p','',{id:'push-help'});
 const caBox=el('section',undefined,{id:'push-certificate',hidden:true});
 const labelInput=el('input',undefined,{id:'push-label',maxLength:60,placeholder:'Es. Telefono di Mario'});
 const consent=el('input',undefined,{type:'checkbox',id:'push-consent'});
 const consentLabel=el('label',undefined,{className:'camera-form-check'});consentLabel.append(consent,' Acconsento a ricevere notifiche degli eventi su questo dispositivo. Il contenuto passa cifrato dal servizio push del browser (Google, Apple o Mozilla).');
 const enable=el('button','Attiva le notifiche',{type:'button',id:'push-enable',className:'primary'});
 const disable=el('button','Disattiva su questo dispositivo',{type:'button',id:'push-disable',hidden:true});
 const testButton=el('button','Invia una notifica di prova',{type:'button',id:'push-test',hidden:true});
 const form=el('form',undefined,{id:'push-rules'});
 const save=el('button','Salva regole',{type:'submit',className:'primary'});
 const message=el('p','',{id:'push-message',role:'status'});
 const labelRow=el('label','Nome del dispositivo');labelRow.append(labelInput);
 const actions=el('div',undefined,{className:'camera-form-actions'});actions.append(enable,disable,testButton);
 dialog.append(header,eventBox,intro,status,help,caBox,labelRow,consentLabel,actions,form,message);
 document.body.append(dialog);
 function check(name,text,checked){const box=el('input',undefined,{type:'checkbox',name,checked:!!checked});const label=el('label',undefined,{className:'camera-form-check'});label.append(box,' '+text);return {box,label};}
 function timeInput(name,value){return el('input',undefined,{type:'time',name,value:value||'00:00',required:true});}
 // --- regole ------------------------------------------------------------
 function renderRules(rules){
  form.replaceChildren();
  const cams=el('fieldset');cams.append(el('legend','Telecamere'));
  const all=check('cam-all','Tutte quelle che posso vedere',rules.cameras.length===1&&rules.cameras[0]==='*');cams.append(all.label);
  const list=el('div',undefined,{className:'live-camera-list',id:'push-cameras'});
  for(const camera of state.cameras){const item=check('cam',camera.label,rules.cameras.includes(camera.id));item.box.value=camera.id;item.box.disabled=all.box.checked;list.append(item.label);}
  all.box.onchange=()=>{for(const box of list.querySelectorAll('input'))box.disabled=all.box.checked;};
  cams.append(list);
  const events=el('fieldset');events.append(el('legend','Eventi'));
  const motion=check('motion','Movimento',rules.events.motion.enabled);events.append(motion.label);
  const window0=rules.events.motion.windows[0];
  const onlyWindow=check('motion-window','Solo nella fascia oraria',!!window0);
  const windowRow=el('div',undefined,{className:'push-window'});
  windowRow.append(timeInput('motion-start',window0?.start||'08:00'),' – ',timeInput('motion-end',window0?.end||'18:00'));
  for(const [index,day] of DAYS.entries()){const box=check('motion-day',day,window0?window0.days.includes(index):index<5);box.box.value=String(index);windowRow.append(box.label);}
  events.append(onlyWindow.label,windowRow);
  const plateCameras=state.cameras.some(c=>c.plates);
  const plate=check('plate','Targa riconosciuta',rules.events.plate.enabled);plate.label.hidden=!plateCameras;events.append(plate.label);
  const plateMode=el('select',undefined,{name:'plate-mode'});plateMode.append(el('option','tutte le targhe',{value:'all'}),el('option','solo le targhe di interesse',{value:'list'}));plateMode.value=rules.events.plate.mode;
  const plateList=el('textarea',undefined,{name:'plate-list',rows:2,placeholder:'AB123CD, EF456GH'});plateList.value=rules.events.plate.plates.join(', ');
  const plateRow=el('div');plateRow.hidden=!plateCameras;plateRow.append(plateMode,plateList);events.append(plateRow);
  const status=check('camera_status','Telecamera non raggiungibile o di nuovo raggiungibile',rules.events.camera_status.enabled);events.append(status.label);
  const archive=check('archive_error','Errori di archivio, microSD o registrazione continua',rules.events.archive_error.enabled);
  const disk=check('disk_low','Disco dell’archivio quasi pieno',rules.events.disk_low.enabled);
  archive.label.hidden=disk.label.hidden=!state.manager;events.append(archive.label,disk.label);
  const quietSet=el('fieldset');quietSet.append(el('legend','Silenzio notturno'));
  const quiet=check('quiet','Nessuna notifica dalle',rules.quiet.enabled);
  quiet.label.append(' ',timeInput('quiet-start',rules.quiet.start),' alle ',timeInput('quiet-end',rules.quiet.end));
  quietSet.append(quiet.label);
  const other=el('fieldset');other.append(el('legend','Raggruppamento e contenuto'));
  const debounce=el('input',undefined,{type:'number',name:'debounce',min:0,max:240,value:String(rules.debounce_minutes),required:true});
  const debounceLabel=el('label','Al massimo una notifica per telecamera ogni (minuti) ');debounceLabel.append(debounce);
  const preview=check('preview','Mostra un’anteprima piccola (scaricata dal gateway, solo in rete locale)',rules.preview);
  const plateText=check('plate_text','Mostra il testo della targa nella notifica (dato personale: compare sulla schermata di blocco)',rules.plate_text);plateText.label.hidden=!plateCameras;
  other.append(debounceLabel,preview.label,plateText.label);
  form.append(cams,events,quietSet,other,el('p','Gli orari seguono l’orologio del server (ora: '+(state.server_time||'?')+').'),save);
 }
 function readRules(){
  const value=name=>form.querySelector('[name="'+name+'"]');
  const checked=name=>!!value(name)?.checked;
  const cameras=checked('cam-all')?['*']:[...form.querySelectorAll('input[name="cam"]')].filter(b=>b.checked).map(b=>b.value);
  if(!cameras.length)throw Error('Scegli almeno una telecamera.');
  const days=[...form.querySelectorAll('input[name="motion-day"]')].filter(b=>b.checked).map(b=>Number(b.value));
  const windows=checked('motion-window')?[{days,start:value('motion-start').value,end:value('motion-end').value}]:[];
  const plates=value('plate-list').value.split(/[,;\n]+/).map(v=>v.trim()).filter(Boolean);
  return {cameras,events:{motion:{enabled:checked('motion'),windows},plate:{enabled:checked('plate'),mode:value('plate-mode').value,plates},
   camera_status:{enabled:checked('camera_status')},archive_error:{enabled:checked('archive_error')},disk_low:{enabled:checked('disk_low')}},
   quiet:{enabled:checked('quiet'),start:value('quiet-start').value,end:value('quiet-end').value},
   debounce_minutes:Number(value('debounce').value),preview:checked('preview'),plate_text:checked('plate_text')};
 }
 // --- certificato per i telefoni (CA locale) ------------------------------
 const onPhonePort=()=>!!caInfo?.available&&String(location.port||'')===String(caInfo.port);
 function renderCa(){
  caBox.replaceChildren();
  // Sull'indirizzo dei telefoni, gia' attendibile, i passi non servono piu'.
  caBox.hidden=!caInfo?.available||onPhonePort()&&window.isSecureContext;
  if(caBox.hidden)return;
  const link=(id,text,href)=>el('a',text,{id,href});
  const steps=el('ol');
  const first=el('li','Scarica il certificato della CA locale: ');first.append(link('push-ca-download','LocalCamHub-CA.crt',caInfo.download));
  const second=el('li','Controlla che l’impronta SHA-256 sia uguale a quella mostrata sul server: ');second.append(el('code',caInfo.sha256,{id:'push-ca-fingerprint'}));
  const third=el('li',ios()?'iPhone e iPad: Impostazioni › Profilo scaricato › Installa. Poi Impostazioni › Generali › Info › Impostazioni certificati e attiva l’attendibilità totale per la CA LocalCamHub.':'Android: Impostazioni › Sicurezza › Crittografia e credenziali › Installa un certificato › Certificato CA, poi scegli il file scaricato (i nomi dei menu cambiano un po’ tra produttori).',{id:'push-ca-steps'});
  const fourth=el('li','Apri l’indirizzo per i telefoni: ');fourth.append(link('push-ca-url',caInfo.url,caInfo.url));
  if(ios())fourth.append(' e da lì aggiungi LocalCamHub alla schermata Home.');
  steps.append(first,second,third,fourth);
  caBox.append(el('h3','Certificato per i telefoni'),el('p','Si installa una sola volta. La CA firma solo indirizzi della rete locale di LocalCamHub; il certificato del gateway si rinnova da solo.'),steps);
 }
 async function loadCa(){
  try{const response=await fetch('/api/phone-ca',{credentials:'same-origin',signal:AbortSignal.timeout(15000)});caInfo=response.ok?await response.json():null;}catch(e){caInfo=null;}
  renderCa();
 }
 // --- stato del dispositivo ---------------------------------------------
 function explain(){
  if(!window.isSecureContext)return caInfo?.available?'Il certificato del gateway non è ancora attendibile su questo dispositivo: segui i passi qui sotto.':'Serve HTTPS con un certificato considerato attendibile da questo dispositivo. Chiedi all’amministratore di preparare la CA locale per i telefoni.';
  if(!supported())return ios()&&!standalone()?'Su iPhone e iPad: apri il menu Condividi, scegli “Aggiungi alla schermata Home”, poi apri LocalCamHub dall’icona e torna qui (serve iOS 16.4 o successivo).':'Questo browser non supporta le notifiche push.';
  if(Notification.permission==='denied')return 'Le notifiche sono bloccate nelle impostazioni del browser per questo sito.';
  return '';
 }
 function render(){
  const current=state?.current;
  const problem=state&&!state.available?state.problem||'Notifiche disattivate sul server.':'';
  const reason=explain();
  help.textContent=reason||problem;
  status.textContent=current?'Attive su questo dispositivo · servizio '+current.service:'Non attive su questo dispositivo.';
  enable.hidden=!!current;disable.hidden=testButton.hidden=!current;
  enable.disabled=!!reason||!!problem;consentLabel.hidden=!!current;
  if(current)labelInput.value=current.label;
  renderRules(current?current.rules:state.defaults);
 }
 async function storeRenew(info){try{const store=await caches.open(RENEW_CACHE);await store.put(RENEW_KEY,new Response(JSON.stringify(info),{headers:{'Content-Type':'application/json'}}));}catch(e){}}
 async function clearRenew(){try{const store=await caches.open(RENEW_CACHE);await store.delete(RENEW_KEY);}catch(e){}}
 async function refresh(){
  subscription=null;
  if(supported()){try{registration=await navigator.serviceWorker.getRegistration('/');subscription=registration?await registration.pushManager.getSubscription():null;}catch(e){subscription=null;}}
  state=await api('/api/push/state',{endpoint:subscription?.endpoint||null});
  render();
 }
 async function open(){
  message.textContent='';
  if(!dialog.open)dialog.showModal();
  await loadCa();
  try{await refresh();}catch(e){status.textContent=e.message;form.replaceChildren();}
 }
 enable.onclick=async()=>{
  message.textContent='';
  if(!consent.checked){message.textContent='Spunta il consenso per attivare le notifiche.';return;}
  let rules;try{rules=readRules();}catch(e){message.textContent=e.message;return;}
  try{
   // Prima azione del gesto: Safari concede il permesso solo in risposta diretta al tocco.
   const permission=await Notification.requestPermission();
   if(permission!=='granted'){message.textContent='Permesso non concesso: nessuna iscrizione creata.';return;}
   registration=registration||await navigator.serviceWorker.register('/sw.js',{scope:'/'});
   await navigator.serviceWorker.ready;
   subscription=await registration.pushManager.getSubscription()||await registration.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:decodeKey(state.public_key)});
   const result=await api('/api/push/subscribe',{subscription:subscription.toJSON(),label:labelInput.value,rules,consent:true});
   await storeRenew({public_key:state.public_key,endpoint:subscription.endpoint,token:result.renew_token});
   message.textContent='Notifiche attivate.';
   await refresh();
  }catch(e){message.textContent=e.message||'Attivazione non riuscita.';}
 };
 disable.onclick=async()=>{
  message.textContent='';
  try{
   if(state?.current)await api('/api/push/unsubscribe',{id:state.current.id});
   if(subscription)await subscription.unsubscribe();
   await clearRenew();message.textContent='Notifiche disattivate su questo dispositivo.';await refresh();
  }catch(e){message.textContent=e.message;}
 };
 testButton.onclick=async()=>{message.textContent='';try{await api('/api/push/test',{id:state.current.id});message.textContent='Prova inviata: dovrebbe arrivare entro pochi secondi.';}catch(e){message.textContent=e.message;}};
 form.onsubmit=async event=>{
  event.preventDefault();message.textContent='';
  if(!state?.current){message.textContent='Attiva prima le notifiche: le regole si salvano con l’iscrizione.';return;}
  try{const rules=readRules();await api('/api/push/rules',{id:state.current.id,rules,label:labelInput.value});message.textContent='Regole salvate.';await refresh();}catch(e){message.textContent=e.message;}
 };
 // --- pagina dell'evento (tocco sulla notifica) ---------------------------
 function parseHash(hash){
  if(typeof hash!=='string'||!/^#lch-push(?:&|$)/.test(hash))return null;
  const params=new URLSearchParams(hash.slice(1).replace(/^lch-push&?/,''));
  const kind=params.get('k')||'',camera=params.get('c')||'',ts=params.get('t')||'',label=params.get('l')||'',event=params.get('e')||'';
  if(!/^[a-z_]{1,40}$/.test(kind)||camera&&!/^(?:ip:[a-z0-9_-]{1,48}|meet:cam-[a-z0-9_-]{1,80})$/.test(camera)||event&&!/^[a-f0-9]{32}$/.test(event))return null;
  return {kind,camera,ts,label:label.slice(0,120),event};
 }
 function showEvent(info){
  eventInfo=info;eventBox.replaceChildren();eventBox.hidden=!info;
  if(!info)return;
  const when=Number.isFinite(Date.parse(info.ts))?new Date(info.ts).toLocaleString('it-IT'):'';
  eventBox.append(el('h3',(KIND_LABELS[info.kind]||'Evento')+(info.label?' · '+info.label:'')),el('p',when?'Ora dell’evento: '+when:''));
  const row=el('div',undefined,{className:'camera-form-actions'});
  if(info.camera.startsWith('ip:')&&info.kind!=='test'){
   const recordings=el('button','Apri gli eventi registrati',{type:'button',id:'push-open-recordings'});
   recordings.onclick=()=>{dialog.close();window.ngEvents?.open?.(info.camera.slice(3),info.label||info.camera.slice(3));};
   row.append(recordings);
  }
  if(info.kind==='plate'){
   const plates=el('button','Apri le targhe riconosciute',{type:'button',id:'push-open-plates'});
   plates.onclick=()=>{dialog.close();document.getElementById('plate-history-open')?.click();};
   row.append(plates);
  }
  eventBox.append(row,el('p','Il video si apre solo se il gateway è raggiungibile da questo dispositivo (rete locale o VPN).'));
 }
 function handleHash(){
  const info=parseHash(location.hash);
  if(!info)return false;
  history.replaceState(null,'',location.pathname+location.search);
  showEvent(info);open();return true;
 }
 // --- avvio ---------------------------------------------------------------
 const list=document.getElementById('functions-list');
 const button=el('button','Notifiche sul telefono',{type:'button',id:'push-open'});
 button.onclick=()=>{showEvent(null);open();};
 list?.append(button);
 if(supported())navigator.serviceWorker.register('/sw.js',{scope:'/'}).then(r=>{registration=r;}).catch(()=>{help.textContent='Service worker non registrato: il certificato del gateway non è attendibile su questo dispositivo.';});
 if(supported())navigator.serviceWorker.addEventListener?.('message',event=>{if(event.data?.type==='lch-push-open'){try{const url=new URL(event.data.url);if(url.origin===location.origin)location.hash=url.hash;}catch(e){}}});
 window.addEventListener('hashchange',handleHash);
 handleHash();
 return {open,parseHash,readRules,handleHash,decodeKey,get state(){return state;},get ca(){return caInfo;}};
})();
