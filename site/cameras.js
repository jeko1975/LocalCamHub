/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
// Solo suggerimenti identificativi: il contenuto QR e le foto non lasciano il browser.
// Eccezione esplicita e documentata: il codice di verifica di un'etichetta EZVIZ/Hikvision
// viene restituito a parte (verification_code), mai inserito da solo come password.
window.ngCameraEnrollment=(()=>{
 function localIPv4(value){
  if(typeof value!=='string'||!/^\d{1,3}(\.\d{1,3}){3}$/.test(value))return '';
  const n=value.split('.').map(Number);if(n.some((v,i)=>v>255||String(v)!==value.split('.')[i]))return '';
  return n[0]===10||n[0]===172&&n[1]>=16&&n[1]<=31||n[0]===192&&n[1]===168?value:'';
 }
 function text(value,max=100){return typeof value==='string'&&value.length<=max&&!/[\x00-\x1f\x7f]/.test(value)?value.trim():'';}
 const WIFI_QR='QR di configurazione Wi-Fi: contiene la password della rete, non l’account della telecamera. Non viene usato.';
 // Etichetta EZVIZ/Hikvision: righe o parole con dominio, seriale breve di 9 caratteri,
 // codice di verifica di 6 lettere maiuscole e modello. L'ordine non è documentato.
 function deviceLabel(raw){
  if(typeof raw!=='string'||raw.length>512||/[<>{}"'\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(raw))return null;
  const tokens=raw.split(/[\s,;]+/).filter(Boolean);if(tokens.length<2||tokens.length>8)return null;
  let serial='',code='',model='',other=0;
  for(const token of tokens){
   if(/^(?:https?:\/\/)?(?:[\w-]+\.)+(?:com|cn|net|eu)(?:\/\S*)?$/i.test(token))continue;
   if(/^(?:CS|DS)-[A-Z0-9][A-Z0-9-]{2,40}$/i.test(token)&&!model){model=token.toUpperCase();continue;}
   if(/^[A-Z]{6}$/.test(token)&&!code){code=token;continue;}
   if(/^[A-Z0-9]{9}$/i.test(token)&&/\d{6}$/.test(token)&&!serial){serial=token.toUpperCase();continue;}
   other++;
  }
  if(!serial||other>1)return null;
  const result={serial};if(model)result.model=model;if(code)result.verification_code=code;
  if(model.startsWith('CS-'))result.manufacturer='EZVIZ';else if(model.startsWith('DS-'))result.manufacturer='Hikvision';
  result.provider='hikvision';return result;
 }
 // Seriale lungo SADP = modello + data + codici + seriale breve; il breve termina all'ultima cifra.
 function matchSerial(items,serial){
  if(typeof serial!=='string'||!/^[A-Z0-9]{9}$/.test(serial)||!Array.isArray(items))return [];
  return items.filter(item=>typeof item?.serial==='string'&&item.serial.toUpperCase().replace(/[^0-9]+$/,'').endsWith(serial));
 }
 function qrHints(raw){
  if(typeof raw!=='string'||raw.length>4096)throw Error('Il QR non contiene dati identificativi utilizzabili. Usa la ricerca nella rete locale.');
  if(/^WIFI:/i.test(raw.trim()))throw Error(WIFI_QR);
  const device=deviceLabel(raw);if(device)return device;
  let data={},url;
  try{const item=JSON.parse(raw);if(item&&typeof item==='object'&&!Array.isArray(item))data=item.device&&typeof item.device==='object'&&!Array.isArray(item.device)?item.device:item;}catch(e){
   try{url=new URL(raw);if(['http:','https:','rtsp:'].includes(url.protocol))data={host:url.hostname,model:url.searchParams.get('model')||'',manufacturer:/(^|\.)(tapo|tp-link)\.com$/i.test(url.hostname)?'TP-Link':''};}catch(e){data={host:raw};}
  }
  const model=text(data.model||data.deviceModel||data.model_name,100),manufacturer=text(data.manufacturer||data.brand,100);
  const host=localIPv4(data.host||data.ip||data.ipAddress||data.ip_address),label=text(data.label||data.name,100);
  const tapo=/tapo/i.test(model+' '+manufacturer)||/tp[- ]?link/i.test(manufacturer)&&/^C\d{3}/i.test(model);
  const result={};if(host)result.host=host;if(model)result.model=model;if(manufacturer)result.manufacturer=manufacturer;if(label)result.label=label;if(tapo)result.provider='tapo';
  if(url?.protocol==='rtsp:'&&host){
   if(url.port){const port=Number(url.port);if(!Number.isInteger(port)||port<1||port>65535)throw Error('Porta video nel QR non valida.');result.port=String(port);}
   if(/^\/(?:stream[1267]|ch[12]\/main)$/.test(url.pathname))result.paths=url.pathname;
   try{const username=decodeURIComponent(url.username),password=decodeURIComponent(url.password);if(username&&password&&username.length<=256&&password.length<=256&&!/[\x00-\x1f\x7f]/.test(username+password)){result.username=username;result.password=password;}}catch(e){}
  }
  if(!host&&!model)throw Error('Il QR non contiene un indirizzo locale o un modello riconoscibile. Usa la ricerca nella rete locale.');
  return result;
 }
 let decoder;
 async function localDecoder(){
  if(typeof window.jsQR==='function')return window.jsQR;
  if(!decoder)decoder=new Promise((resolve,reject)=>{const script=document.createElement('script');script.src='/jsqr.js';script.onload=()=>typeof window.jsQR==='function'?resolve(window.jsQR):reject(Error('Lettore QR non disponibile.'));script.onerror=()=>{decoder=null;reject(Error('Lettore QR non disponibile. Verifica il collegamento al server.'));};document.head.append(script);});
  return decoder;
 }
 async function bitmap(file){
  if(typeof createImageBitmap==='function')try{return await createImageBitmap(file);}catch(e){}
  return new Promise((resolve,reject)=>{const source=URL.createObjectURL(file),image=new Image();image.onload=()=>{URL.revokeObjectURL(source);resolve(image);};image.onerror=()=>{URL.revokeObjectURL(source);reject(Error('Immagine non leggibile. Scegli una foto PNG, JPEG o WebP.'));};image.src=source;});
 }
 async function decodePhoto(file){
  if(!file||file.size>8*1024*1024||!['image/jpeg','image/png','image/webp'].includes(file.type))throw Error('Scegli una foto PNG, JPEG o WebP fino a 8 MB.');
  let image;
  try{
   image=await bitmap(file);const width=image.width||image.naturalWidth,height=image.height||image.naturalHeight;
   if(!width||!height||width*height>48000000)throw Error('Immagine troppo grande. Ritaglia la zona con il QR e riprova.');
   if(typeof BarcodeDetector==='function')try{const codes=await new BarcodeDetector({formats:['qr_code']}).detect(image);if(codes.length>1)throw Error('Inquadra un solo QR nella foto.');if(codes.length===1)return qrHints(codes[0].rawValue);}catch(e){if(e.message==='Inquadra un solo QR nella foto.')throw e;}
   const read=await localDecoder(),canvas=document.createElement('canvas'),scale=Math.min(1,2048/Math.max(width,height));canvas.width=Math.max(1,Math.round(width*scale));canvas.height=Math.max(1,Math.round(height*scale));
   const context=canvas.getContext('2d',{willReadFrequently:true});if(!context)throw Error('Lettura delle immagini non disponibile in questo browser.');context.drawImage(image,0,0,canvas.width,canvas.height);
   const pixels=context.getImageData(0,0,canvas.width,canvas.height),code=read(pixels.data,pixels.width,pixels.height,{inversionAttempts:'attemptBoth'});canvas.width=canvas.height=0;
   if(!code)throw Error('QR non trovato. Ritaglia la zona con il QR oppure usa la ricerca nella rete locale.');return qrHints(code.data);
  }finally{image?.close?.();}
 }
 return {localIPv4,qrHints,decodePhoto,deviceLabel,matchSerial};
})();

// Le preferenze di visualizzazione contengono solo gli identificativi dei canali.
window.lchCameras = (() => {
 let selected = new Set(), tab = 'all', entries = [], canConfigure = false;
 try { selected = new Set(JSON.parse(localStorage.getItem('lchCameraSelection') || '[]')); tab = localStorage.getItem('lchCameraTab') || 'all'; } catch(e) {}
 if (!['all','meet','ip','custom'].includes(tab)) tab = 'all';
 const validName=n=>typeof n==='string'&&/^cam-[a-z0-9_-]{1,100}$/.test(n);
 function normalizePanel(value){
  if(!value||!Array.isArray(value.groups)||value.groups.length>32)throw Error('Gruppi non validi');
  const ids=new Set();let total=0;
  const groups=value.groups.map(g=>{
   if(!g||typeof g.id!=='string'||!/^[a-z0-9_-]{1,40}$/.test(g.id)||ids.has(g.id)||typeof g.name!=='string'||!g.name.trim()||g.name.length>80||/[\x00-\x1f]/.test(g.name)||!Array.isArray(g.cameras)||g.cameras.length>512)throw Error('Gruppo non valido');
   ids.add(g.id);const names=new Set();
   return {id:g.id,name:g.name.trim(),cameras:g.cameras.map(c=>{if(!c||!validName(c.name)||names.has(c.name)||![1,2,4].includes(c.size)||++total>512)throw Error('Riquadro non valido');names.add(c.name);return {name:c.name,size:c.size};})};
  });
  return {groups,active:groups.some(g=>g.id===value.active)?value.active:groups[0]?.id||''};
 }
 function normalizeTabs(value){if(!value||typeof value!=='object'||Array.isArray(value)||Object.keys(value).some(k=>!['all','meet','ip'].includes(k)))throw Error('Viste non valide');const result={all:[],meet:[],ip:[]};for(const key of Object.keys(result)){const cameras=value[key]||[];result[key]=normalizePanel({groups:[{id:key,name:key,cameras}],active:key}).groups[0].cameras;}return result;}
 let tabFrames={all:[],meet:[],ip:[]};try{const saved=localStorage.getItem('lchTabFrames');if(saved)tabFrames=normalizeTabs(JSON.parse(saved));}catch(e){}
 let panel={groups:[],active:''};
 try{const saved=localStorage.getItem('lchPanel');if(saved)panel=normalizePanel(JSON.parse(saved));}catch(e){}
 function migrateSelection(){if(!panel.groups.length&&selected.size){panel={active:'default',groups:[{id:'default',name:'Gruppo 1',cameras:[...selected].filter(validName).slice(0,512).map(name=>({name,size:1}))}]};}}
 migrateSelection();
 function current(){return panel.groups.find(g=>g.id===panel.active);}
 function selectCurrent(){selected=new Set(current()?.cameras.map(c=>c.name)||[]);}
 selectCurrent();if(panel.groups.length)tab='custom';
 const tabs = document.getElementById('camera-tabs');
 let dragMode=false;const reorderButton=document.createElement('button');reorderButton.type='button';reorderButton.id='camera-reorder';reorderButton.textContent='↕ Riordina';reorderButton.setAttribute('aria-pressed','false');reorderButton.title='Attiva la modalità trascinamento';tabs.append(reorderButton);
 function setDragMode(value){dragMode=!!value;reorderButton.setAttribute('aria-pressed',String(dragMode));reorderButton.textContent=dragMode?'✓ Termina riordino':'↕ Riordina';reorderButton.title=dragMode?'Disattiva la modalità trascinamento':'Attiva la modalità trascinamento';document.dispatchEvent(new Event('lch-camera-view'));}
 reorderButton.onclick=()=>setDragMode(!dragMode);
 const selector = document.getElementById('camera-selection');
 const pickList = document.getElementById('camera-pick-list');
 const message = document.getElementById('camera-message');
 const form = document.getElementById('ip-camera-form');
 const dialog = document.getElementById('camera-config');
 let editing = '', records = [], pickGroup='meet';
 const groupsBar=document.createElement('nav');groupsBar.className='panel-groups';groupsBar.setAttribute('aria-label','Gruppi del mio pannello');selector.before(groupsBar);
 const groupTools=document.createElement('div');groupTools.className='panel-group-tools';groupTools.id='panel-group-tools';groupTools.setAttribute('role','group');groupTools.setAttribute('aria-label','Gestione dei gruppi');selector.before(groupTools);
 const groupTitle=document.createElement('strong');groupTitle.textContent='Gestione gruppi';groupTools.append(groupTitle);
 const customButton=[...tabs.querySelectorAll('[data-tab]')].find(b=>b.dataset.tab==='custom');
 function changed(){selectCurrent();store();update(entries,canConfigure);document.dispatchEvent(new Event('lch-camera-view'));}
 function groupAction(label,fn){const b=document.createElement('button');b.type='button';b.textContent=label;b.onclick=fn;groupTools.append(b);return b;}
 groupAction('Nuovo gruppo',()=>{const name=prompt('Nome del nuovo gruppo');if(!name?.trim()||name.length>80||/[\x00-\x1f]/.test(name)||panel.groups.length>=32)return;const id='g'+Date.now().toString(36)+Math.random().toString(36).slice(2,7);panel.groups.push({id,name:name.trim(),cameras:[]});panel.active=id;switchTab('custom');changed();});
 groupAction('Rinomina gruppo',()=>{const g=current();if(!g)return;const name=prompt('Nome del gruppo',g.name);if(name?.trim()&&name.length<=80&&!/[\x00-\x1f]/.test(name)){g.name=name.trim();changed();}});
 groupAction('Elimina gruppo',()=>{const g=current();if(!g||!confirm('Eliminare il gruppo '+g.name+'? Le telecamere restano configurate.'))return;panel.groups=panel.groups.filter(v=>v!==g);panel.active=panel.groups[0]?.id||'';changed();});
 function ensureGroup(){if(!current()){panel={active:'default',groups:[{id:'default',name:'Gruppo 1',cameras:[]}]};}return current();}
 function choose(name,on){const g=on?ensureGroup():current();if(!g)return;if(on&&!g.cameras.some(c=>c.name===name))g.cameras.push({name,size:1});if(!on)g.cameras=g.cameras.filter(c=>c.name!==name);}
 function move(name,before='',target=panel.active){const from=current(),to=panel.groups.find(g=>g.id===target);if(!from||!to||!from.cameras.some(c=>c.name===name)||name===before)return;const item=from.cameras.find(c=>c.name===name);from.cameras=from.cameras.filter(c=>c.name!==name);to.cameras=to.cameras.filter(c=>c.name!==name);const index=to.cameras.findIndex(c=>c.name===before);to.cameras.splice(index<0?to.cameras.length:index,0,item);changed();}
 function frameItems(){return tab==='custom'?(current()?.cameras||[]):tabFrames[tab];}
 function moveFrame(name,before=''){if(tab==='custom'){move(name,before);return;}const frames=frameItems(),index=frames.findIndex(c=>c.name===name);if(index<0||name===before)return;const [item]=frames.splice(index,1),target=frames.findIndex(c=>c.name===before);frames.splice(target<0?frames.length:target,0,item);store();document.dispatchEvent(new Event('lch-camera-view'));}
 function size(name,value){const item=frameItems().find(c=>c.name===name);if(item&&[1,2,4].includes(value)){item.size=value;store();document.dispatchEvent(new Event('lch-camera-view'));}}
 const pickNav=document.createElement('nav');pickNav.className='camera-tabs';pickNav.setAttribute('role','tablist');pickNav.setAttribute('aria-label','Categorie da visualizzare');pickList.before(pickNav);
 for(const [kind,label] of [['meet','Meet'],['ip','Telecamere IP']]){const b=document.createElement('button');b.type='button';b.textContent=label;b.setAttribute('role','tab');b.onclick=()=>{pickGroup=kind;update(entries,canConfigure);};b.dataset.kind=kind;pickNav.append(b);}

 function store() { try { localStorage.setItem('lchCameraTab',tab); localStorage.setItem('lchCameraSelection',JSON.stringify([...selected]));localStorage.setItem('lchPanel',JSON.stringify(panel));localStorage.setItem('lchTabFrames',JSON.stringify(tabFrames)); } catch(e) {} }
 function visible(entry) { return tab === 'all' || tab === 'custom' && selected.has(entry.name) || entry.kind === tab; }
 function switchTab(value) {
  tab=value; store(); selector.hidden=tab!=='custom';
  groupsBar.hidden=tab!=='custom';groupTools.hidden=tab!=='custom';
  if(panel.groups.length&&customButton)tabs.prepend(customButton);
  for (const button of tabs.querySelectorAll('[data-tab]')) { const active=button.dataset.tab===tab; button.setAttribute('aria-selected',String(active)); button.classList.toggle('active',active); button.tabIndex=active?0:-1; }
  document.dispatchEvent(new Event('lch-camera-view'));
 }
 tabs.onclick=e=>{ const button=e.target.closest('[data-tab]'); if(button)switchTab(button.dataset.tab); };
 tabs.onkeydown=e=>{ if(!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return; e.preventDefault(); const buttons=[...tabs.querySelectorAll('[data-tab]')]; let i=buttons.findIndex(b=>b.dataset.tab===tab); i=e.key==='Home'?0:e.key==='End'?buttons.length-1:(i+(e.key==='ArrowRight'?1:-1)+buttons.length)%buttons.length; switchTab(buttons[i].dataset.tab); buttons[i].focus(); };
 function update(items,canEdit) {
  entries=items;canConfigure=canEdit;for(const key of ['all','meet','ip'])for(const entry of items.filter(e=>key==='all'||e.kind===key)){if(tabFrames[key].length<512&&!tabFrames[key].some(c=>c.name===entry.name))tabFrames[key].push({name:entry.name,size:1});}
  groupsBar.replaceChildren();groupsBar.hidden=tab!=='custom';groupTools.hidden=tab!=='custom';
  for(const g of panel.groups){const b=document.createElement('button');b.type='button';b.textContent=g.name;b.className=g.id===panel.active?'active':'';b.setAttribute('aria-pressed',String(g.id===panel.active));b.onclick=()=>{panel.active=g.id;changed();};b.ondragover=e=>{if(dragMode&&tab==='custom')e.preventDefault();};b.ondrop=e=>{if(!dragMode)return;e.preventDefault();move(e.dataTransfer.getData('text/plain'),'',g.id);};groupsBar.append(b);}
  if(panel.groups.length&&customButton)tabs.prepend(customButton);
  document.getElementById('camera-config-open').title=canEdit?'Aggiungi o modifica telecamere IP':'La configurazione si apre sul server';
  const focus=pickList.contains(document.activeElement)?document.activeElement.value:null;
  pickList.replaceChildren();
  for(const b of pickNav.children){b.setAttribute('aria-selected',String(b.dataset.kind===pickGroup));b.classList.toggle('active',b.dataset.kind===pickGroup);}
  for(const entry of entries.filter(e=>e.kind===pickGroup)){
   const label=document.createElement('label'),input=document.createElement('input'),text=document.createElement('span');
   input.type='checkbox';input.value=entry.name;input.checked=selected.has(entry.name);
   input.onchange=()=>{choose(entry.name,input.checked);changed();};
   text.textContent=entry.label+(entry.kind==='ip'?' · IP':' · Meet');label.append(input,text);pickList.append(label);
   if(focus===entry.name)input.focus();
  }
  document.getElementById('camera-selection-count').textContent=entries.filter(e=>selected.has(e.name)).length+' selezionate';
 }
 document.getElementById('camera-pick-all').onclick=()=>{for(const entry of entries.filter(e=>e.kind===pickGroup))choose(entry.name,true);changed();};
 document.getElementById('camera-pick-none').onclick=()=>{for(const entry of entries.filter(e=>e.kind===pickGroup))choose(entry.name,false);changed();};
 async function api(method,path,body,timeout=45000) {
  const response=await fetch(path,{method,headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined,signal:AbortSignal.timeout(timeout)});
  if(!response.ok)throw Error(await response.text());return response.json();
 }
 const enrollment=document.createElement('section');enrollment.className='camera-enrollment';enrollment.setAttribute('aria-label','Aggiunta guidata della telecamera');
 const enrollmentTitle=document.createElement('strong');enrollmentTitle.textContent='Trova una telecamera';
 const enrollmentActions=document.createElement('div');enrollmentActions.className='camera-form-actions';
 const discoverButton=document.createElement('button'),tcpButton=document.createElement('button'),cancelDiscovery=document.createElement('button'),qrButton=document.createElement('button'),photo=document.createElement('input');
 for(const b of [discoverButton,tcpButton,cancelDiscovery,qrButton])b.type='button';
 discoverButton.textContent='⌕ Cerca nella rete locale';tcpButton.textContent='Ricerca estesa';tcpButton.hidden=true;cancelDiscovery.textContent='Interrompi ricerca';cancelDiscovery.hidden=true;qrButton.textContent='▣ Leggi foto QR';
 photo.type='file';photo.accept='image/png,image/jpeg,image/webp';photo.hidden=true;
 const enrollmentMessage=document.createElement('p'),discoveryList=document.createElement('div'),accountHelp=document.createElement('p');enrollmentMessage.setAttribute('role','status');enrollmentMessage.setAttribute('aria-live','polite');discoveryList.className='camera-discovery-list';
 accountHelp.textContent='Seleziona una telecamera e inserisci il suo account locale. Puoi anche compilare i campi manualmente. La foto QR viene letta solo su questo PC.';
 const qualityLabel=document.createElement('label'),quality=document.createElement('select');qualityLabel.className='camera-stream-choice wide';qualityLabel.textContent='Qualità del video';qualityLabel.hidden=true;
 // Tapo: /stream1 alta e /stream2 ridotta; sul secondo obiettivo dei modelli doppi /stream6 e /stream7.
 const TAPO_MAIN={'/stream2':'/stream1','/stream7':'/stream6'},TAPO_SUB={'/stream1':'/stream2','/stream6':'/stream7'};
 function tapoQuality(paths){const list=paths.split(',').map(p=>p.trim()).filter(Boolean);if(list.length&&list.every(p=>p in TAPO_SUB))return '/stream1';if(list.length&&list.every(p=>p in TAPO_MAIN))return '/stream2';return 'custom';}
 function withTapoQuality(paths,value){const map=value==='/stream2'?TAPO_SUB:TAPO_MAIN;return paths.split(',').map(p=>p.trim()).filter(Boolean).map(p=>map[p]||p).join(', ');}
 for(const [value,label] of [['/stream1','Alta qualità (stream1)'],['/stream2','Qualità ridotta (stream2) · consigliata con molte telecamere in Wi-Fi'],['custom','Personalizzata · vedi Percorso video']]){const option=document.createElement('option');option.value=value;option.textContent=label;option.disabled=value==='custom';quality.append(option);}qualityLabel.append(quality);
 quality.onchange=()=>{if(quality.value==='custom')return;field('paths').value=withTapoQuality(field('paths').value||'/stream1',quality.value);};
 field('paths').addEventListener('input',()=>{quality.value=tapoQuality(field('paths').value);});
 enrollmentActions.append(discoverButton,tcpButton,cancelDiscovery,qrButton,photo);enrollment.append(enrollmentTitle,enrollmentActions,enrollmentMessage,discoveryList,accountHelp);form.prepend(enrollment);
 // Next to "Percorso video" in the camera grid (fallback: the enrollment box, e.g. without closest()).
 const pathsLabel=field('paths').closest?.('label');if(pathsLabel?.after)pathsLabel.after(qualityLabel);else enrollment.append(qualityLabel);
 let enrollmentGeneration=0,discoveryRunning=false,openCount=0;
 // Aggiunta guidata: la password e il codice del QR restano solo in queste variabili e nei campi,
 // mai in localStorage; si cancellano chiudendo, annullando o dopo il salvataggio.
 let discovered=[],wizardRow=null,wizardResult=null,qrCode='',autoRunning=false,autoGeneration=0;
 function element(tag,text,className){const node=document.createElement(tag);if(text!==undefined)node.textContent=text;if(className)node.className=className;return node;}
 function button(text,fn){const node=element('button',text);node.type='button';node.onclick=fn;return node;}
 const wizard=element('section',undefined,'camera-wizard');wizard.hidden=true;wizard.setAttribute('aria-label','Aggiunta guidata della telecamera');
 const wizardTitle=element('strong'),wizardIntro=element('p'),wizardFields=element('div',undefined,'camera-form-grid');
 function wizardInput(text,type){const label=element('label',text),input=element('input');input.type=type;input.autocomplete=type==='password'?'new-password':'off';input.maxLength=type==='password'?256:48;label.append(input);wizardFields.append(label);return input;}
 const wizardUser=wizardInput('Utente dell’account locale','text'),wizardPassword=wizardInput('Password dell’account locale','password');
 const qrOffer=element('div',undefined,'camera-wizard-qr'),qrOfferText=element('p');qrOffer.hidden=true;
 const qrUse=button('Usa il codice di verifica come password',()=>{if(!qrCode)return;if(!wizardUser.value)wizardUser.value='admin';wizardPassword.value=qrCode;qrOfferText.textContent='Codice di verifica inserito come password, solo in questo modulo. Premi Rileva configurazione: nulla viene salvato senza la tua conferma.';qrUse.hidden=true;});
 qrOffer.append(qrOfferText,qrUse);
 const wizardMessage=element('p');wizardMessage.setAttribute('role','status');wizardMessage.setAttribute('aria-live','polite');
 const summary=element('div',undefined,'camera-wizard-summary');summary.hidden=true;
 const detectButton=button('Rileva configurazione',()=>detect()),wizardQr=button('▣ Leggi foto QR',()=>photo.click()),wizardCancel=button('Annulla',()=>closeWizard('Aggiunta guidata annullata. Nessun dato salvato.'));
 const wizardActions=element('div',undefined,'camera-form-actions');wizardActions.append(detectButton,wizardQr,wizardCancel);
 wizard.append(wizardTitle,wizardIntro,wizardFields,qrOffer,wizardActions,wizardMessage,summary);enrollment.append(wizard);
 function forget(){wizardPassword.value='';qrCode='';qrOffer.hidden=true;wizardResult=null;summary.replaceChildren();summary.hidden=true;}
 function closeWizard(text=''){
  if(autoRunning){autoRunning=false;api('POST','/api/ip-cameras/autoconfigure',{action:'cancel'}).catch(()=>{});}
  ++autoGeneration;forget();wizardRow=null;wizard.hidden=true;wizardMessage.textContent='';if(text)enrollmentMessage.textContent=text;
 }
 function offerCode(code){
  qrCode=/^[A-Z]{6}$/.test(code||'')?code:'';qrOffer.hidden=!qrCode;qrUse.hidden=!qrCode;
  qrOfferText.textContent='Il QR contiene il codice di verifica della telecamera. Sulle EZVIZ è spesso la password predefinita dell’account locale admin, se non è stata cambiata. Vuoi provarlo?';
 }
 function openWizard(row,options={}){
  const host=window.ngCameraEnrollment.localIPv4(row?.host);if(!host){enrollmentMessage.textContent='Indirizzo non utilizzabile. Inserisci i dati manualmente.';return;}
  closeWizard();const existing=records.find(r=>r.host===host);wizardRow={...row,host};
  wizardTitle.textContent='Aggiunta guidata · '+(row.model||row.label||'Telecamera')+' · '+host;
  wizardUser.value=existing?.username||(row.provider==='tapo'?'':'admin');
  wizardPassword.placeholder=existing?.has_password?'Lascia vuoto per usare la password salvata':'Password';
  wizardIntro.textContent=row.provider==='tapo'?'Inserisci l’Account telecamera creato nell’app Tapo (Impostazioni → Impostazioni avanzate → Account telecamera). Non usare il TP-Link ID. Il server rileva da solo modello, porte, flussi e funzioni.':
   (existing?'Telecamera già configurata: il rilevamento è un’anteprima e non cambia nulla finché non confermi. ':'')+'Inserisci l’account locale della telecamera (di solito admin). Su EZVIZ, se non l’hai cambiata, la password è il codice di verifica di 6 lettere sull’etichetta: puoi leggerlo dalla foto del QR. Il server rileva da solo modello, porte, obiettivi, flussi e funzioni.';
  offerCode(options.code);wizard.hidden=false;wizardMessage.textContent='';
  if(row.activated===false){wizardMessage.textContent='Questa telecamera non è ancora attivata: completa l’attivazione con l’app del produttore, poi ripeti la ricerca.';detectButton.disabled=true;}else detectButton.disabled=false;
  (wizardUser.value?wizardPassword:wizardUser).focus();
 }
 const PROVIDERS={hikvision:'EZVIZ / Hikvision',tapo:'TP-Link Tapo',generic:'Altra telecamera IP'};
 function chosenPaths(result,quality){return result.streams.map(s=>quality==='sub'&&s.sub_ok||!s.main_ok?s.sub:s.main).join(', ');}
 function features(caps){
  const sd={present:'microSD presente',supported:'microSD supportata, scheda non rilevata',problem:'microSD da controllare',absent:'microSD assente',unknown:'microSD non dichiarata'}[caps.microsd]||'microSD non dichiarata';
  const say=(value,yes,no)=>value==='yes'?yes:value==='no'?no:yes+' non dichiarato';
  return [sd,say(caps.ptz,'PTZ','senza PTZ'),say(caps.motion,'rilevamento movimento','senza rilevamento movimento'),say(caps.audio,'audio','senza audio')].join(' · ');
 }
 function renderSummary(result){
  summary.replaceChildren();const proposal=result.proposal,previews=element('div',undefined,'camera-wizard-previews');
  for(const shot of (result.snapshots||[]).slice(0,4)){
   if(typeof shot?.image!=='string'||!/^data:image\/jpeg;base64,[A-Za-z0-9+/=]+$/.test(shot.image))continue;
   const figure=element('figure'),image=element('img'),caption=element('figcaption','Obiettivo '+shot.lens);image.src=shot.image;image.alt='Anteprima obiettivo '+shot.lens;figure.append(image,caption);previews.append(figure);
  }
  if(!previews.children.length)previews.append(element('p','Anteprima non disponibile; il flusso video è stato comunque verificato.'));
  const facts=element('dl');
  const fact=(term,value)=>{facts.append(element('dt',term),element('dd',value));};
  fact('Modello',[result.device.manufacturer,result.device.model].filter(Boolean).join(' ')||'Non rilevato');
  fact('Tipo',PROVIDERS[proposal.provider]||proposal.provider);if(result.device.firmware)fact('Firmware',result.device.firmware);
  fact('Obiettivi',String(result.device.lenses));fact('Porte','Video RTSP '+proposal.port+' · funzioni ONVIF '+proposal.onvif_port);
  for(const s of result.streams)fact('Obiettivo '+s.lens,'Principale '+s.main+(s.main_ok?' ✓':' ✗')+(s.sub?' · secondario '+s.sub+(s.sub_ok?' ✓':' ✗'):'')+(s.codecs.length?' · '+s.codecs.join(', '):''));
  fact('Funzioni dichiarate',features(result.capabilities));
  fact('Verifiche',result.checks.map(c=>c.name+': '+(c.ok?'sì':'no')).join(' · '));
  const nameLabel=element('label','Nome'),name=element('input');name.maxLength=100;name.value=proposal.label;nameLabel.append(name);
  const qualityLabel=element('label','Flusso da mostrare'),choice=element('select');
  for(const [value,text] of [['sub','Qualità ridotta · flusso secondario, consigliato per la griglia'],['main','Alta qualità · flusso principale']]){
   if(value==='sub'&&!result.streams.every(s=>s.sub_ok))continue;const option=element('option',text);option.value=value;choice.append(option);
  }
  choice.value=result.quality;qualityLabel.append(choice);
  const fields=element('div',undefined,'camera-form-grid');fields.append(nameLabel,qualityLabel);
  const note=element('p','Le funzioni sono quelle dichiarate dalla telecamera: la disponibilità reale si verifica nell’uso. Nulla è stato salvato finora.');
  const confirm=button('Conferma e salva',()=>save(result,name.value.trim(),choice.value)),manual=button('Modifica nei campi',()=>toForm(result,name.value.trim(),choice.value));confirm.className='primary';
  const actions=element('div',undefined,'camera-form-actions');actions.append(confirm,manual,button('Annulla',()=>closeWizard('Aggiunta guidata annullata. Nessun dato salvato.')));
  summary.append(element('strong','Riepilogo da confermare'),previews,facts,fields,note,actions);summary.hidden=false;
 }
 function values(result,label,quality){
  const proposal=result.proposal,existing=records.find(r=>r.id===result.existing);
  return {id:existing?.id||'',label:label||proposal.label,host:proposal.host,port:proposal.port,username:wizardUser.value||proposal.username,password:wizardPassword.value,
          paths:chosenPaths(result,quality),model:proposal.model,note:existing?.note||proposal.note,mode:existing?.mode||proposal.mode,provider:proposal.provider,onvif_port:proposal.onvif_port,
          enabled:existing?existing.enabled:true,clear_password:false};
 }
 async function save(result,label,quality){
  if(!label){wizardMessage.textContent='Inserisci un nome per la telecamera.';return;}
  const body=values(result,label,quality);wizardMessage.textContent='Salvataggio in corso…';
  try{const saved=await api('POST','/api/ip-cameras',body);body.password='';closeWizard();await reload();edit(records.find(r=>r.id===saved.id));message.textContent='Telecamera salvata con l’aggiunta guidata. Il collegamento si aggiorna entro pochi secondi.';document.dispatchEvent(new Event('lch-camera-view'));}
  catch(e){body.password='';wizardMessage.textContent='Salvataggio non riuscito. '+e.message;}
 }
 function toForm(result,label,quality){
  const body=values(result,label,quality),existing=records.find(r=>r.id===body.id);edit(existing||null);
  for(const key of ['label','host','port','username','paths','model','note','mode','provider','onvif_port'])field(key).value=body[key];
  field('password').value=body.password;field('enabled').checked=body.enabled;providerHelp();closeWizard();
  enrollmentMessage.textContent='Dati rilevati copiati nei campi: modificali se serve, poi premi Salva telecamera.';field('label').focus();
 }
 async function detect(){
  if(!wizardRow||autoRunning)return;const existing=records.find(r=>r.host===wizardRow.host);
  if(!wizardUser.value.trim()||!wizardPassword.value&&!existing?.has_password){wizardMessage.textContent='Inserisci utente e password dell’account locale, oppure leggi la foto del QR.';(wizardUser.value?wizardPassword:wizardUser).focus();return;}
  const generation=++autoGeneration;autoRunning=true;detectButton.disabled=true;summary.hidden=true;wizardMessage.textContent='Rilevamento in corso: accesso, flussi video e anteprima. Richiede fino a un minuto…';
  const body={host:wizardRow.host,username:wizardUser.value.trim(),password:wizardPassword.value,id:existing?.id||'',provider:['hikvision','tapo'].includes(wizardRow.provider)?wizardRow.provider:''};
  if(Array.isArray(wizardRow.protocols)&&wizardRow.protocols.includes('onvif')&&/^\d{1,5}$/.test(wizardRow.onvif_port||''))body.onvif_port=wizardRow.onvif_port;
  if(wizardRow.label&&wizardRow.label!==wizardRow.model)body.label=wizardRow.label;
  try{
   const result=await api('POST','/api/ip-cameras/autoconfigure',body,90000);if(generation!==autoGeneration)return;
   if(result.state==='ready'){wizardResult=result;wizardMessage.textContent=result.message;renderSummary(result);}
   else{wizardMessage.textContent=result.message||'Rilevamento non riuscito.';if(['credentials','interrupted'].includes(result.kind))wizardPassword.focus();}
  }catch(e){if(generation===autoGeneration)wizardMessage.textContent=e.name==='TimeoutError'?'Il rilevamento richiede troppo tempo. Riprova o inserisci i dati manualmente.':'Rilevamento non riuscito. '+e.message;}
  finally{body.password='';if(generation===autoGeneration){autoRunning=false;detectButton.disabled=false;}}
 }
 function providerHelp(){const tapo=field('provider').value==='tapo';qualityLabel.hidden=!tapo;quality.value=tapoQuality(field('paths').value);accountHelp.textContent=tapo?'Tapo: nell’app apri Impostazioni → Impostazioni avanzate → Account telecamera. Usa questo account locale, diverso dal TP-Link ID. La registrazione diretta è disponibile; microSD, movimento e impostazioni dipendono dalle funzioni supportate dal modello.':'Seleziona una telecamera e inserisci il suo account locale. Puoi anche compilare i campi manualmente. La foto QR viene letta solo su questo PC.';field('username').required=tapo;field('password').required=tapo&&!editing;}
 field('provider').onchange=()=>{const tapo=field('provider').value==='tapo';field('onvif_port').value=tapo?'2020':'80';if(tapo&&(!editing||field('paths').value==='/ch1/main'))field('paths').value='/stream1';providerHelp();};
 function fillDiscovered(row){
  const host=window.ngCameraEnrollment.localIPv4(row.host);if(!host){enrollmentMessage.textContent='Indirizzo non utilizzabile. Inserisci i dati manualmente.';return;}
  const existing=records.find(r=>r.host===host);if(existing){edit(existing);enrollmentMessage.textContent='Telecamera già configurata: puoi aggiornare i dati senza creare un duplicato.';return;}
  edit(null);field('host').value=host;field('label').value=row.label||row.model||'Telecamera '+host;field('model').value=row.model||'';field('provider').value=['hikvision','tapo','generic'].includes(row.provider)?row.provider:'generic';field('port').value=row.port||'554';field('onvif_port').value=row.onvif_port||(row.provider==='tapo'?'2020':'80');field('paths').value=row.paths||(row.provider==='tapo'?'/stream1':'/ch1/main');providerHelp();enrollmentMessage.textContent='Telecamera selezionata. Inserisci l’account locale, poi premi Prova collegamento e Salva telecamera.';field('username').focus();
 }
 function renderDiscovered(rows){
  discovered=Array.isArray(rows)?rows.slice(0,256):[];discoveryList.replaceChildren();if(!discovered.length)return;
  const table=document.createElement('table'),head=document.createElement('thead'),header=document.createElement('tr'),body=document.createElement('tbody');
  for(const text of ['Indirizzo IP','Telecamera','Dettagli','Collegamento','Azione']){const cell=document.createElement('th');cell.scope='col';cell.textContent=text;header.append(cell);}head.append(header);table.append(head,body);
  for(const row of discovered){
   if(!window.ngCameraEnrollment.localIPv4(row.host))continue;
   const tr=document.createElement('tr'),ip=document.createElement('td'),description=document.createElement('td'),details=document.createElement('td'),protocol=document.createElement('td'),action=document.createElement('td'),button=document.createElement('button');
   ip.textContent=row.host;description.textContent=row.model||row.label||'Telecamera';protocol.textContent=(Array.isArray(row.protocols)?row.protocols.filter(v=>['onvif','rtsp','sadp'].includes(v)).map(v=>v.toUpperCase()):[]).join(' · ')||'Da verificare';
   details.textContent=[typeof row.mac==='string'&&/^[0-9A-F:]{17}$/.test(row.mac)?'MAC '+row.mac:'',Number.isInteger(row.lenses)&&row.lenses>1?row.lenses+' obiettivi':'',typeof row.firmware==='string'?row.firmware.slice(0,48):''].filter(Boolean).join(' · ')||'—';
   const configured=row.configured||records.some(r=>r.host===row.host);if(configured){const badge=document.createElement('span');badge.className='camera-configured-badge';badge.textContent='Già configurata';description.append(badge);}
   if(row.activated===false){const badge=document.createElement('span');badge.className='camera-configured-badge';badge.textContent='Da attivare con l’app del produttore';description.append(badge);}
   const guided=document.createElement('button');guided.type='button';guided.textContent=configured?'Rileva di nuovo (anteprima)':'Configura automaticamente';guided.onclick=()=>openWizard(row);
   button.type='button';button.textContent=configured?'Apri configurazione':'Seleziona';button.onclick=()=>{closeWizard();fillDiscovered(row);};action.append(guided,button);tr.append(ip,description,details,protocol,action);body.append(tr);
  }
  discoveryList.append(table);
 }
 async function discover(tcp=false){
  if(discoveryRunning)return;const generation=++enrollmentGeneration;discoveryRunning=true;discoverButton.disabled=tcpButton.disabled=qrButton.disabled=true;cancelDiscovery.hidden=false;enrollmentMessage.textContent=tcp?'Ricerca estesa nella rete locale in corso…':'Ricerca delle telecamere nella rete locale in corso…';
  try{const result=await api('POST','/api/ip-cameras/discover',tcp?{tcp_scan:true}:{});if(generation!==enrollmentGeneration)return;renderDiscovered(result.items||[]);enrollmentMessage.textContent=result.message||((result.items||[]).length+' telecamere trovate. Seleziona quella da aggiungere.');if(result.truncated)enrollmentMessage.textContent+=' Sono mostrati i primi risultati.';tcpButton.hidden=false;}
  catch(e){if(generation===enrollmentGeneration){enrollmentMessage.textContent=e.name==='TimeoutError'?'La ricerca richiede troppo tempo. Riprova o inserisci i dati manualmente.':'Ricerca non completata. '+e.message;tcpButton.hidden=false;}}
  finally{if(generation===enrollmentGeneration){discoveryRunning=false;discoverButton.disabled=tcpButton.disabled=qrButton.disabled=false;cancelDiscovery.hidden=true;}}
 }
 async function stopDiscovery(){if(!discoveryRunning)return;++enrollmentGeneration;discoveryRunning=false;cancelDiscovery.hidden=true;discoverButton.disabled=tcpButton.disabled=qrButton.disabled=false;enrollmentMessage.textContent='Ricerca interrotta.';try{await api('POST','/api/ip-cameras/discover',{action:'cancel'});}catch(e){enrollmentMessage.textContent='Richiesta di arresto inviata; la ricerca termina comunque entro pochi secondi.';}}
 async function useLabel(hint){
  // Etichetta EZVIZ/Hikvision: abbina il seriale ai risultati SADP, cercando se serve.
  const opened=openCount,find=()=>window.ngCameraEnrollment.matchSerial(discovered,hint.serial);
  if(wizardRow&&find().some(row=>row.host===wizardRow.host)){offerCode(hint.verification_code);wizardMessage.textContent=hint.verification_code?'QR letto sul PC: codice di verifica disponibile.':'QR letto: il seriale corrisponde, ma non contiene il codice di verifica.';return;}
  let matches=find();
  if(!matches.length&&!discoveryRunning){enrollmentMessage.textContent='Seriale letto dal QR. Ricerca della telecamera nella rete locale…';await discover();if(opened!==openCount)return;matches=find();}
  if(matches.length===1){openWizard(matches[0],{code:hint.verification_code});enrollmentMessage.textContent='Telecamera abbinata al seriale del QR.';return;}
  enrollmentMessage.textContent=matches.length?'Più telecamere corrispondono al seriale del QR: scegli quella giusta dall’elenco.':'Nessuna telecamera con il seriale del QR nella rete del server. Controlla che sia accesa e collegata alla stessa rete, poi ripeti la ricerca o inserisci l’indirizzo IP.';
  if(!matches.length&&hint.model&&!wizardRow){field('model').value=hint.model;}
 }
 discoverButton.onclick=()=>discover();tcpButton.onclick=()=>discover(true);cancelDiscovery.onclick=stopDiscovery;qrButton.onclick=()=>photo.click();
 photo.onchange=async()=>{
  const file=photo.files?.[0];photo.value='';if(!file)return;
  const generation=++enrollmentGeneration;qrButton.disabled=true;enrollmentMessage.textContent='Lettura della foto sul PC in corso…';
  try{
   const hint=await window.ngCameraEnrollment.decodePhoto(file);if(generation!==enrollmentGeneration)return;
   if(hint.serial){await useLabel(hint);return;}
   const existing=hint.host?records.find(record=>record.host===hint.host):null;edit(existing);
   for(const key of ['host','model','label','port','paths'])if(hint[key])field(key).value=hint[key];
   if(existing){if(hint.provider)field('provider').value=hint.provider;}
   else{field('label').value=hint.label||hint.model||'';field('provider').value=hint.provider||'generic';field('provider').onchange();if(hint.paths)field('paths').value=hint.paths;}
   if(hint.username&&hint.password){field('username').value=hint.username;field('password').value=hint.password;}
   providerHelp();
   enrollmentMessage.textContent=existing?'Telecamera già configurata: dati del QR preparati per l’aggiornamento. Controlla i campi, prova il collegamento e premi Salva telecamera.':hint.password?'Indirizzo e account del collegamento video letti dal QR. Premi Prova collegamento per verificarli prima di salvare.':hint.host?'Dati del QR inseriti. Verifica la telecamera e inserisci il suo account locale.':'Modello letto dal QR. Cerca la telecamera nella rete locale o inserisci il suo indirizzo IP. Il QR non sostituisce l’account locale.';
   field(hint.host?'username':'host').focus();
  }catch(e){if(generation===enrollmentGeneration)enrollmentMessage.textContent=e.message;}
  finally{qrButton.disabled=false;}
 };
 dialog.addEventListener('close',()=>{++openCount;closeWizard();discovered=[];++enrollmentGeneration;photo.value='';discoveryList.replaceChildren();enrollmentMessage.textContent='';if(discoveryRunning)stopDiscovery();});

 function field(name){return form.elements.namedItem(name);}
 function edit(record) {
  editing=record?.id||'';form.reset();
  const defaults={port:'554',paths:'/ch1/main',mode:'compatible',provider:'hikvision',onvif_port:'80'};
  for(const key of ['label','host','port','username','paths','model','note','mode','provider','onvif_port'])field(key).value=record?.[key]||defaults[key]||'';
  field('enabled').checked=record?record.enabled:true;field('password').value='';
  field('password').placeholder=record?.has_password?'Già salvata · lascia vuoto per mantenerla':'Password della telecamera';
  document.getElementById('ip-camera-remove').hidden=!editing;message.textContent='';providerHelp();field('label').focus();
 }
 function payload(){return {id:editing,...Object.fromEntries(['label','host','port','username','password','paths','model','note','mode','provider','onvif_port'].map(k=>[k,field(k).value])),enabled:field('enabled').checked,clear_password:field('clear_password').checked};}
 async function reload() {
  records=(await api('GET','/api/ip-cameras')).items;
  const list=document.getElementById('ip-camera-list');list.replaceChildren();
  for(const record of records){const button=document.createElement('button');button.type='button';button.textContent=record.label+' · '+(record.host||'IP da inserire')+(!record.enabled?' · disabilitata':!record.has_password?' · password mancante':'');button.onclick=()=>edit(record);list.append(button);}
 }
 document.getElementById('camera-config-open').onclick=async()=>{
  dialog.showModal();enrollmentMessage.textContent='';discoveryList.replaceChildren();form.hidden=!canConfigure;document.getElementById('ip-camera-sidebar').hidden=!canConfigure;
  document.getElementById('camera-config-access').hidden=canConfigure;
  if(canConfigure)try{await reload();edit(null);}catch(e){message.textContent=e.message;}
 };
 document.getElementById('camera-config-close').onclick=()=>dialog.close();
 dialog.addEventListener('close',()=>{field('password').value='';});
 document.getElementById('ip-camera-new').onclick=()=>edit(null);
 // Account Tapo comune: una sola utenza per più telecamere Tapo già configurate. Il server prova
 // una telecamera alla volta e si ferma al primo rifiuto; la password resta solo in questo campo.
 const shared=element('section',undefined,'camera-wizard');shared.hidden=true;shared.setAttribute('aria-label','Account Tapo comune');
 const sharedIntro=element('p','Usa lo stesso Account telecamera creato nell’app Tapo (Impostazioni → Impostazioni avanzate → Account telecamera) su più telecamere, non il TP-Link ID. Il server prova una telecamera alla volta e si ferma al primo rifiuto, per non bloccare gli account. L’account viene salvato solo dove la telecamera lo accetta.');
 const sharedFields=element('div',undefined,'camera-form-grid');
 function sharedInput(text,type,max){const label=element('label',text),input=element('input');input.type=type;input.autocomplete=type==='password'?'new-password':'off';input.maxLength=max;label.append(input);sharedFields.append(label);return input;}
 const sharedUser=sharedInput('Utente dell’Account telecamera','text',48),sharedPassword=sharedInput('Password dell’Account telecamera','password',256);
 const sharedBox=element('fieldset',undefined,'shared-cameras'),sharedList=element('div',undefined,'live-camera-list'),sharedEnable=element('input'),sharedEnableLabel=element('label',undefined,'camera-form-check');
 sharedEnable.type='checkbox';sharedEnable.checked=sharedEnable.defaultChecked=true;sharedEnableLabel.append(sharedEnable,element('span','Attiva la visualizzazione delle telecamere confermate'));
 const sharedMessage=element('p'),sharedResults=element('div',undefined,'camera-wizard-summary');sharedMessage.setAttribute('role','status');sharedMessage.setAttribute('aria-live','polite');
 sharedBox.append(element('legend','Telecamere a cui applicarlo'),sharedList);
 let sharedChecks=new Map(),sharedRunning=false,sharedEmailWarned='';
 function renderShared(){
  const tapo=records.filter(record=>record.provider==='tapo'&&record.host);const previous=sharedChecks;sharedChecks=new Map();sharedList.replaceChildren();
  if(!tapo.length){sharedList.append(element('p','Nessuna telecamera Tapo configurata: aggiungile prima con Cerca nella rete locale.'));return;}
  for(const record of tapo){
   const label=element('label'),box=element('input');box.type='checkbox';
   box.checked=box.defaultChecked=previous.has(record.id)?previous.get(record.id).checked:!record.has_password;
   label.append(box,element('span',record.label+(record.has_password?' · account salvato':'')));label.title=record.host;sharedChecks.set(record.id,box);sharedList.append(label);
  }
 }
 const sharedApply=button('Applica e verifica',async()=>{
  if(sharedRunning)return;const ids=[...sharedChecks].filter(([,box])=>box.checked).map(([id])=>id);
  if(!sharedUser.value||!sharedPassword.value){sharedMessage.textContent='Inserisci utente e password dell’Account telecamera.';return;}
  if(!ids.length){sharedMessage.textContent='Scegli almeno una telecamera Tapo.';return;}
  // Un'email è quasi sempre il TP-Link ID: le telecamere lo rifiutano e ogni rifiuto avvicina il blocco.
  if(sharedUser.value.includes('@')&&sharedEmailWarned!==sharedUser.value){sharedEmailWarned=sharedUser.value;sharedMessage.textContent='L’utente sembra un indirizzo email, cioè il TP-Link ID: le telecamere non lo accettano. Usa l’Account telecamera (app Tapo → Impostazioni → Impostazioni avanzate → Account telecamera). Se è davvero l’utente locale, premi di nuovo Applica e verifica.';return;}
  sharedRunning=true;sharedApply.disabled=true;sharedResults.replaceChildren();sharedMessage.textContent='Verifica in corso su '+ids.length+' telecamere, una alla volta…';
  try{
   const result=await api('POST','/api/ip-cameras/shared-account',{username:sharedUser.value,password:sharedPassword.value,ids,enable:sharedEnable.checked},Math.max(45000,ids.length*12000));
   sharedPassword.value='';sharedMessage.textContent=result.message;
   for(const item of result.items||[])sharedResults.append(element('p',(['ok','ok_enabled'].includes(item.status)?'✓ ':item.status==='paths'?'• ':'✗ ')+item.label+' · '+item.host+': '+item.message));
   await reload();document.dispatchEvent(new Event('lch-camera-view'));
  }catch(e){sharedMessage.textContent=e.name==='TimeoutError'?'La verifica ha superato il tempo disponibile: ricarica l’elenco per vedere cosa è stato salvato.':e.message;}
  finally{sharedRunning=false;sharedApply.disabled=false;}
 });
 const sharedClose=button('Chiudi',()=>{shared.hidden=true;sharedPassword.value='';sharedResults.replaceChildren();sharedMessage.textContent='';});
 const sharedActions=element('div',undefined,'camera-form-actions');sharedActions.append(sharedApply,sharedClose);
 shared.append(element('strong','Account Tapo comune'),sharedIntro,sharedFields,sharedBox,sharedEnableLabel,sharedActions,sharedMessage,sharedResults);enrollment.append(shared);
 const sharedOpen=button('Account Tapo comune',()=>{renderShared();shared.hidden=false;sharedMessage.textContent='';sharedResults.replaceChildren();sharedUser.focus();});
 document.getElementById('ip-camera-sidebar').prepend(sharedOpen);
 dialog.addEventListener('close',()=>{sharedPassword.value='';shared.hidden=true;});
 async function busy(action){const buttons=[...form.querySelectorAll('button')];buttons.forEach(b=>b.disabled=true);try{await action();}catch(e){message.textContent=e.name==='TimeoutError'?'La prova ha superato il tempo disponibile.':e.message;}finally{buttons.forEach(b=>b.disabled=false);}}
 document.getElementById('ip-camera-test').onclick=()=>{if(!form.reportValidity())return;busy(async()=>{message.textContent='Prova di collegamento in corso…';const result=await api('POST','/api/ip-cameras/test',payload());message.textContent=result.message;});};
 form.onsubmit=e=>{e.preventDefault();busy(async()=>{const result=await api('POST','/api/ip-cameras',payload());field('password').value='';await reload();edit(records.find(r=>r.id===result.id));message.textContent='Salvata sul server. Il collegamento si aggiorna entro pochi secondi.';document.dispatchEvent(new Event('lch-camera-view'));});};
 document.getElementById('ip-camera-remove').onclick=()=>busy(async()=>{await api('DELETE','/api/ip-cameras',{id:editing});await reload();edit(null);message.textContent='Telecamera rimossa dalla configurazione.';document.dispatchEvent(new Event('lch-camera-view'));});
 const profileButton=document.createElement('button');profileButton.type='button';profileButton.id='view-profiles-open';profileButton.textContent='Profili di vista';document.querySelector('.camera-tools').prepend(profileButton);
 const profileDialog=document.createElement('dialog');profileDialog.className='camera-dialog';profileDialog.id='view-profiles';
 const head=document.createElement('header'),title=document.createElement('h2'),close=document.createElement('button');title.textContent='Profili di vista';close.type='button';close.textContent='Chiudi ×';close.onclick=()=>profileDialog.close();head.append(title,close);
 const intro=document.createElement('p');intro.textContent='Carica su questo PC una vista salvata sul server. Saranno mostrate soltanto le telecamere a cui hai accesso.';
 function profileField(text,input){const label=document.createElement('label');label.textContent=text;label.append(input);return label;}
 const choices=document.createElement('select'),name=document.createElement('input'),profileMessage=document.createElement('p'),actions=document.createElement('div'),editActions=document.createElement('div'),fields=document.createElement('div');fields.className=editActions.className='camera-form-grid';actions.style.margin='16px 0';name.maxLength=80;profileMessage.setAttribute('role','status');let profileState=null;
 choices.setAttribute('aria-label','Profilo di vista salvato');fields.append(profileField('Profilo di vista salvato',choices));editActions.append(profileField('Nome del profilo',name));
 function action(text,fn,parent=actions){const b=document.createElement('button');b.type='button';b.textContent=text;b.onclick=async()=>{b.disabled=true;try{await fn();}catch(e){profileMessage.textContent=e.message;}finally{b.disabled=false;}};parent.append(b);}
 async function readProfiles(){profileState=await api('GET','/api/access/profiles');choices.replaceChildren();for(const item of [{id:'',name:'Scegli una vista'},...profileState.profiles]){const o=document.createElement('option');o.value=item.id;o.textContent=item.name;choices.append(o);}editActions.hidden=!profileState.can_manage;}
 function chosenProfile(){const item=profileState.profiles.find(p=>p.id===choices.value);if(!item)throw Error('Scegli un profilo di vista.');return item;}
 choices.onchange=()=>{name.value=profileState.profiles.find(p=>p.id===choices.value)?.name||'';};
 function applyView(value){tabFrames=normalizeTabs(value.tabs||{});selected=new Set(value.selected);panel=value.panel?normalizePanel(value.panel):{groups:[],active:''};migrateSelection();selectCurrent();switchTab(value.tab);update(entries,canConfigure);document.dispatchEvent(new CustomEvent('ng-view-profile',{detail:value}));}
 let assignmentRevision='',pendingAssignment=null;
 try{assignmentRevision=localStorage.getItem('lchAppliedViewRevision')||'';}catch(e){}
 function rememberAssignment(value){assignmentRevision=value;try{localStorage.setItem('lchAppliedViewRevision',value);}catch(e){}}
 function applyAssignment(){if(!pendingAssignment||document.querySelector('dialog[open]'))return;const assignment=pendingAssignment;applyView(assignment.value);rememberAssignment(assignment.revision);pendingAssignment=null;}
 function syncAssignment(assignment,temporary=false){if(!assignment){pendingAssignment=null;if(!temporary)rememberAssignment('');return;}if(assignment.revision===assignmentRevision){pendingAssignment=null;return;}pendingAssignment=assignment;applyAssignment();}
 document.addEventListener('close',applyAssignment,true);
 action('Carica su questo PC',()=>{applyView(chosenProfile().value);profileDialog.close();});
 async function saveProfile(id=''){const layout=window.ngViewLayout?.get()||{layout:'compact',featured:[]};const revision=(await api('GET','/api/access/profiles')).revision;const savedName=name.value.trim();await api('POST','/api/access/profiles',{action:'profile',id,kind:'view',name:savedName,value:{tab,selected:[...new Set(panel.groups.flatMap(g=>g.cameras.map(c=>c.name)))],panel,tabs:tabFrames,...layout},revision});await readProfiles();choices.value=profileState.profiles.find(p=>p.name===savedName)?.id||'';name.value=savedName;profileMessage.textContent='Vista salvata sul server e disponibile sugli altri PC.';}
 action('Salva la vista attuale come nuovo profilo',()=>saveProfile(),editActions);action('Aggiorna profilo scelto',()=>saveProfile(chosenProfile().id),editActions);
 action('Elimina profilo',async()=>{const item=chosenProfile();if(!confirm('Eliminare questo profilo condiviso? Le viste già caricate resteranno attive.'))return;await api('POST','/api/access/profiles',{action:'profile_delete',id:item.id,revision:(await api('GET','/api/access/profiles')).revision});await readProfiles();name.value='';profileMessage.textContent='Profilo eliminato.';},editActions);
 profileDialog.append(head,intro,fields,actions,editActions,profileMessage);document.body.append(profileDialog);profileButton.onclick=async()=>{profileDialog.showModal();profileMessage.textContent='Caricamento…';try{await readProfiles();profileMessage.textContent=profileState.profiles.length?'':'Nessun profilo di vista salvato. Un amministratore può salvare la vista attuale.';}catch(e){profileMessage.textContent=e.message;editActions.hidden=true;}};
 switchTab(tab);
 function decorate(card){const name=card.dataset.name;card.ondragstart=e=>{if(!dragMode||e.target.closest('button,select,input,a')){e.preventDefault();return;}e.dataTransfer.setData('text/plain',name);e.dataTransfer.effectAllowed='move';};card.ondragover=e=>{if(dragMode)e.preventDefault();};card.ondrop=e=>{if(!dragMode)return;e.preventDefault();moveFrame(e.dataTransfer.getData('text/plain'),name);};const sizes=document.createElement('select');sizes.className='panel-size';sizes.setAttribute('aria-label','Dimensione del riquadro');for(const n of [1,2,4]){const o=document.createElement('option');o.value=String(n);o.textContent=n+'×';sizes.append(o);}sizes.onchange=()=>size(name,Number(sizes.value));card.querySelector('.tile-actions').append(sizes);}
 function arrange(grid){
  const frames=frameItems();
  for(const card of grid.children)if(!card.hidden&&validName(card.dataset.name)&&frames.length<512&&!frames.some(c=>c.name===card.dataset.name))frames.push({name:card.dataset.name,size:1});
  grid.classList.toggle('custom-panel',true);
  const order=new Map(frames.map((c,i)=>[c.name,i]));
  // Keep cards attached during refresh: reparenting closes a focused native select.
  const sorted=[...grid.children].sort((a,b)=>(order.get(a.dataset.name)??999)-(order.get(b.dataset.name)??999));
  for(let i=0;i<sorted.length;i++)if(grid.children[i]!==sorted[i])grid.insertBefore(sorted[i],grid.children[i]);
  for(const card of grid.children){
   const item=frames.find(c=>c.name===card.dataset.name);
   for(const n of [2,4])card.classList.toggle('panel-size-'+n,item?.size===n);
   card.draggable=dragMode;card.classList.toggle('drag-enabled',dragMode);
   const sizeControl=card.querySelector('.panel-size');
   if(sizeControl){sizeControl.hidden=false;const value=String(item?.size||1);if(sizeControl.value!==value)sizeControl.value=value;}
  }
 }
 return {visible,update,syncAssignment,decorate,arrange,move,moveFrame,setDragMode,get dragMode(){return dragMode;},size,applyView,normalizePanel,normalizeTabs,get tabs(){return JSON.parse(JSON.stringify(tabFrames));},get panel(){return JSON.parse(JSON.stringify(panel));},get tab(){return tab;}};
})();


// Menu delle funzioni: cassetto da sinistra, con puntina opzionale per lasciarlo fisso.
(() => {
 const panel=document.getElementById('functions-panel');
 if(!panel?.hasAttribute?.('data-functions-panel'))return;
 const toggle=document.getElementById('functions-toggle'),pin=document.getElementById('functions-pin'),close=document.getElementById('functions-close'),list=document.getElementById('functions-list');
 const wide=matchMedia('(min-width:900px)');let pinned=false,opened=false,menuDialog=null;
 try{pinned=localStorage.getItem('ngMeetFunctionsPinned')==='1';}catch(e){}
 const docked=()=>pinned&&wide.matches;
 function position(){const header=document.querySelector('.topbar');document.documentElement.style.setProperty('--functions-top',Math.ceil(header.getBoundingClientRect().height)+'px');}
 function render(){
  const fixed=docked(),shown=opened||fixed;panel.hidden=!shown;panel.classList.toggle('pinned',fixed);document.body.classList.toggle('functions-pinned',fixed);
  toggle.setAttribute('aria-expanded',String(shown));toggle.title=shown?'Nascondi menu funzioni':'Mostra menu funzioni';toggle.setAttribute('aria-label',toggle.title);
  pin.setAttribute('aria-pressed',String(pinned));pin.title=pinned?'Sblocca menu':'Fissa menu a sinistra';pin.setAttribute('aria-label',pin.title);pin.disabled=!wide.matches&&!pinned;position();
 }
 function remember(){try{localStorage.setItem('ngMeetFunctionsPinned',pinned?'1':'0');}catch(e){}}
 function hide(returnFocus=false,unpin=false){opened=false;if(unpin){pinned=false;remember();}render();if(returnFocus)toggle.focus();}
 toggle.onclick=()=>{if(!panel.hidden){hide(false,true);return;}opened=true;render();list.querySelector('button:not([hidden]):not(:disabled)')?.focus();};
 close.onclick=()=>hide(true,true);
 pin.onclick=()=>{pinned=!pinned;opened=true;remember();render();};
 list.addEventListener('click',event=>{if(event.target.closest('button')&&!docked()){menuDialog=document.querySelector('dialog[open]');hide();}});
 document.addEventListener('pointerdown',event=>{if(!panel.hidden&&!docked()&&!panel.contains(event.target)&&!toggle.contains(event.target))hide();});
 document.addEventListener('keydown',event=>{if(event.key==='Escape'&&!panel.hidden&&!docked()){event.preventDefault();hide(true);}});
 document.addEventListener('close',event=>{if(event.target===menuDialog){menuDialog=null;queueMicrotask(()=>{if(panel.hidden&&!document.querySelector('dialog[open]'))toggle.focus();});}},true);
 wide.addEventListener('change',()=>{opened=false;render();});addEventListener('resize',position);
 if(typeof ResizeObserver!=='undefined')new ResizeObserver(position).observe(document.querySelector('.topbar'));
 render();
})();
