/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
window.ngCameraControls=(()=>{
 const dialog=document.createElement('dialog');dialog.id='device-control';dialog.className='camera-dialog';
 dialog.innerHTML='<header><h2 id="device-title">Controlli telecamera</h2><button type="button" id="device-close" aria-label="Chiudi controlli telecamera">Chiudi ×</button></header><div class="device-top"><label>Obiettivo <select id="device-lens" aria-label="Obiettivo da configurare"></select></label><button type="button" id="device-refresh">Rileggi dalla telecamera</button><span id="device-model"></span></div><p id="device-message" role="status" aria-live="polite"></p><div class="device-layout"><aside><video id="device-preview" autoplay playsinline muted></video><section id="device-ptz"><h3>Movimento</h3><p id="device-ptz-message">Verifica movimento in corso…</p><div id="device-pad" hidden><div class="device-directions"></div><div class="device-zoom"></div><label>Velocità <select id="device-speed"><option value="0.2">Lenta</option><option value="0.45" selected>Normale</option><option value="0.8">Veloce</option></select></label><label>Ampiezza del passo <select id="device-step"><option value="0.15">Piccola</option><option value="0.3" selected>Media</option><option value="0.5">Grande</option></select></label><p>Ogni pressione esegue un breve movimento e poi si arresta.</p></div><div id="device-presets" hidden><h3>Posizioni memorizzate</h3><select id="device-preset-list" aria-label="Posizione memorizzata"></select><div class="camera-form-actions"><button type="button" id="device-preset-go">Vai alla posizione</button><button type="button" id="device-home" hidden>Posizione iniziale</button></div><div id="device-preset-edit"><input id="device-preset-name" placeholder="Nome nuova posizione" maxlength="64" aria-label="Nome nuova posizione"><button type="button" id="device-preset-save">Memorizza posizione attuale</button><button type="button" id="device-preset-remove">Elimina posizione selezionata</button></div></div></section></aside><section><p id="device-access" hidden>La configurazione interna non è abilitata per questo accesso.</p><nav id="device-tabs" aria-label="Impostazioni interne"></nav><div id="device-groups"></div><p class="device-note">Le opzioni vengono lette dalla telecamera. Le funzioni riservate all’app o al cloud EZVIZ possono non essere disponibili in rete locale.</p><p id="device-unavailable"></p></section></div>';
 document.body.append(dialog);
 const $=id=>document.getElementById(id),message=$('device-message'),ptzMessage=$('device-ptz-message'),lens=$('device-lens'),preview=$('device-preview'),groups=$('device-groups'),tabs=$('device-tabs');
 let internalSettings=true,isAdmin=false,canEdit=false,canMove=false,lensCount=1,camera='',generation=0,dirty=false,moving=false,loading=false,active='',sourceVideo=null;
 const forms=new Map();
 const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
 async function api(path,body){const r=await fetch(path,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined,signal:AbortSignal.timeout(12000)});if(!r.ok)throw Error(await r.text());return r.json();}
 async function command(body,current=generation){
  if(['read','save'].includes(body.action)&&!internalSettings)throw Error('Impostazioni interne non disponibili per questa telecamera.');
  let job=await api('/api/ip-control/'+encodeURIComponent(camera),{...body,lens:Number(lens.value)});
  while(['queued','running'].includes(job.state)){await sleep(500);if(current!==generation||!dialog.open)throw Error('Pannello chiuso');job=await api('/api/ip-control-jobs/'+job.id);}
  if(job.state!=='ready')throw Error(job.message||'Comando non completato');return job.result;
 }
 function button(text,action){const b=document.createElement('button');b.type='button';b.textContent=text;b.onclick=action;return b;}
 function selectGroup(key){active=key;for(const [k,item] of forms){item.form.hidden=k!==key;item.tab.setAttribute('aria-current',String(k===key));}}
 function changed(){dirty=[...forms.values()].some(item=>item.dirty);if(dirty)message.textContent='Modifiche da salvare · usa Salva nella scheda modificata';}
 function inputFor(field){
  let input,get;
  if(field.type==='grid'){
   input=document.createElement('div');input.className='device-area';const tools=document.createElement('div'),cells=document.createElement('div');cells.className='device-area-grid';cells.style.gridTemplateColumns='repeat('+field.columns+',1fr)';const values=field.value.map(row=>row.slice());
   const refresh=()=>[...cells.children].forEach((cell,i)=>cell.setAttribute('aria-pressed',String(values[Math.floor(i/field.columns)][i%field.columns])));
   const all=value=>{values.forEach(row=>row.fill(value));refresh();input.dispatchEvent(new Event('change',{bubbles:true}));};tools.append(button('Seleziona tutte',()=>all(true)),button('Svuota selezione',()=>all(false)));input.append(tools,cells);
   values.forEach((row,y)=>row.forEach((value,x)=>{const cell=button('',()=>{values[y][x]=!values[y][x];refresh();input.dispatchEvent(new Event('change',{bubbles:true}));});cell.setAttribute('aria-label','Zona '+(y+1)+', '+(x+1));cells.append(cell);}));refresh();get=()=>values;
  }else if(field.type==='schedule'){
   input=document.createElement('div');input.className='device-schedule';const values=[];
   for(const [day,label] of ['Lunedì','Martedì','Mercoledì','Giovedì','Venerdì','Sabato','Domenica'].entries()){
    const details=document.createElement('details'),summary=document.createElement('summary');summary.textContent=label;details.append(summary);const inputs=[];
    field.value[day].forEach((value,i)=>{const wrap=document.createElement('label');wrap.textContent='Intervallo '+(i+1);const cell=document.createElement('input');cell.type='text';cell.value=value;cell.placeholder=value.includes('/')?'09:00-17:00/1':'09:00-17:00';cell.setAttribute('aria-label',label+' · intervallo '+(i+1));wrap.append(cell);details.append(wrap);inputs.push(cell);});values.push(inputs);input.append(details);
   }
   const hint=document.createElement('small');hint.textContent='00:00-00:00 indica un intervallo spento. Usa 24:00 come fine della giornata.';input.prepend(hint);get=()=>values.map(row=>row.map(cell=>cell.value.trim()));
  }else{
   input=document.createElement(field.type==='select'?'select':'input');input.name=field.key;
   if(field.type==='select'){
    const options=field.options.slice();if(!options.some(o=>o.value===field.value))options.unshift({value:field.value,label:'Attuale · '+field.value});
    for(const option of options){const o=document.createElement('option');o.value=String(option.value);o.textContent=option.label;input.append(o);}input.value=String(field.value);
   }else{input.type=field.type==='text'?'text':'number';input.value=field.value;if(field.type==='number'){input.min=field.min;input.max=field.max;input.step=1;}else input.maxLength=31;}
   get=()=>field.type==='text'?input.value:Number(input.value);
  }
  return {input,get};
 }
 function renderGroup(group){
  const existing=forms.get(group.key);if(existing){existing.form.remove();existing.tab.remove();forms.delete(group.key);}
  const form=document.createElement('form');form.className='device-settings';const title=document.createElement('h3');title.textContent=group.title;form.append(title);
  const fieldset=document.createElement('fieldset');fieldset.disabled=!canEdit;fieldset.className='camera-form-grid';const controls=new Map();
  for(const field of group.fields){const wrap=document.createElement(field.type==='grid'||field.type==='schedule'?'div':'label');wrap.className=['grid','schedule'].includes(field.type)?'wide':'',wrap.textContent=field.label;const control=inputFor(field);control.input.setAttribute('aria-label',field.label);wrap.append(control.input);fieldset.append(wrap);controls.set(field.key,control);}
  form.append(fieldset);const save=document.createElement('button');save.type='submit';save.className='primary';save.textContent='Salva '+group.title.toLowerCase();save.disabled=!canEdit;form.append(save);
  const tab=button(group.title,()=>selectGroup(group.key));tab.setAttribute('aria-current','false');tabs.append(tab);groups.append(form);const item={form,tab,group,controls,dirty:false,confirm:null};forms.set(group.key,item);
  function constraints(){
   for(const [prefix,entries] of Object.entries(group.constraints||{})){
    const resolution=controls.get(prefix+'_resolution').get(),limit=entries[String(resolution)],fps=controls.get(prefix+'_fps'),rate=controls.get(prefix+'_bitrate');
    if(!limit)continue;for(const option of fps.input.options)option.disabled=!limit.fps.includes(Number(option.value));fps.input.setCustomValidity(limit.fps.includes(fps.get())?'':'Scegli i fotogrammi disponibili per questa risoluzione');rate.input.min=limit.min;rate.input.max=limit.max;
   }
  }
  form.addEventListener('change',()=>{item.dirty=true;constraints();changed();});constraints();
  // Conferma richiesta dal server (osd/motion su un modello che spegne la registrazione su movimento):
  // "Salva comunque" rimanda la stessa richiesta una sola volta con confirm_relrec_loss; nulla viene ricordato.
  function closeConfirm(){if(item.confirm){item.confirm.remove();item.confirm=null;}}
  function askConfirm(changes,text){
   closeConfirm();const box=document.createElement('div');box.className='device-confirm';box.setAttribute('role','alert');const p=document.createElement('p');p.textContent=text;
   const actions=document.createElement('div');actions.className='camera-form-actions';
   actions.append(button('Salva comunque',()=>{closeConfirm();submit(changes,true);}),button('Annulla',()=>{closeConfirm();message.textContent='Salvataggio annullato: nessuna modifica inviata.';}));
   box.append(p,actions);form.append(box);item.confirm=box;
  }
  async function submit(changes,confirmLoss){
   if(loading||moving||!canEdit)return;closeConfirm();
   const current=generation;save.disabled=true;loading=true;message.textContent='Salvataggio nella telecamera e verifica dei valori…';
   try{const body={action:'save',group:group.key,revision:group.revision,changes};if(confirmLoss)body.confirm_relrec_loss=true;
    const result=await command(body,current);if(current!==generation)return;
    if(result.confirmation_required){message.textContent=result.message;askConfirm(changes,result.message);return;}
    renderGroup(result.group);selectGroup(group.key);changed();message.textContent=result.message;}
   catch(error){if(current===generation)message.textContent=error.message;}finally{loading=false;save.disabled=!canEdit;}
  }
  form.onsubmit=async event=>{
   event.preventDefault();if(loading||moving||!canEdit)return;const changes={};for(const field of group.fields){const value=controls.get(field.key).get();if(JSON.stringify(value)!==JSON.stringify(field.value))changes[field.key]=value;}
   if(!Object.keys(changes).length){closeConfirm();item.dirty=false;changed();message.textContent='Nessuna modifica da salvare.';return;}
   await submit(changes,false);
  };
  form.hidden=active?active!==group.key:forms.size!==1;return item;
 }
 function lockPtz(value){moving=value;for(const b of $('device-pad').querySelectorAll('button'))if(b.dataset.stop!=='true')b.disabled=value;for(const b of $('device-presets').querySelectorAll('button'))b.disabled=value;}
 async function move(direction){
  if(moving||loading)return;const current=generation;lockPtz(true);ptzMessage.textContent='Movimento in corso…';
  try{await command({action:'ptz',direction,speed:Number($('device-speed').value),duration:Number($('device-step').value)},current);if(current===generation)ptzMessage.textContent='Movimento completato · arrestata';}
  catch(error){if(current===generation)ptzMessage.textContent=error.message;}finally{lockPtz(false);}
 }
 async function stop(){try{await command({action:'stop'});ptzMessage.textContent='Arrestata';}catch(error){ptzMessage.textContent=error.message;}}
 async function loadPtz(current){
  $('device-pad').hidden=true;$('device-presets').hidden=true;ptzMessage.textContent='Verifica movimento in corso…';
  try{
   const cap=await command({action:'ptz_info'},current);if(current!==generation)return;
   const pad=$('device-pad'),directions=pad.querySelector('.device-directions'),zoom=pad.querySelector('.device-zoom');directions.replaceChildren();zoom.replaceChildren();
   for(const [arrow,direction] of [['↖','up_left'],['↑','up'],['↗','up_right'],['←','left'],['■','stop'],['→','right'],['↙','down_left'],['↓','down'],['↘','down_right']]){
    const b=button(arrow,direction==='stop'?stop:()=>move(direction));b.setAttribute('aria-label',({up:'Muovi in alto',down:'Muovi in basso',left:'Muovi a sinistra',right:'Muovi a destra',up_left:'Muovi in alto a sinistra',up_right:'Muovi in alto a destra',down_left:'Muovi in basso a sinistra',down_right:'Muovi in basso a destra',stop:'Arresta telecamera'})[direction]);if(direction==='stop')b.dataset.stop='true';directions.append(b);
   }
   directions.hidden=!cap.pan_tilt;if(cap.zoom)zoom.append(button('Zoom −',()=>move('zoom_out')),button('Zoom +',()=>move('zoom_in')));pad.hidden=!cap.pan_tilt&&!cap.zoom;
   $('device-presets').hidden=!cap.preset_supported&&!cap.home;$('device-home').hidden=!cap.home;$('device-preset-edit').hidden=!canEdit||!cap.preset_supported;
   const select=$('device-preset-list');select.replaceChildren();for(const p of cap.presets){const o=document.createElement('option');o.value=p.id;o.textContent=p.label;select.append(o);}select.hidden=!cap.presets.length;$('device-preset-go').hidden=!cap.presets.length;$('device-preset-remove').hidden=!cap.presets.length;
   ptzMessage.textContent=cap.pan_tilt||cap.zoom?'Movimento disponibile · premi una freccia':'Questo obiettivo non espone comandi di movimento.';
  }catch(error){if(current===generation)ptzMessage.textContent='Movimento non disponibile: '+error.message;}
 }
 async function preset(action){
  if(moving||loading)return;const name=$('device-preset-name').value.trim();if(action==='set'&&!name){ptzMessage.textContent='Inserisci il nome della posizione.';return;}if(action==='remove'&&!confirm('Eliminare la posizione memorizzata selezionata?'))return;
  const current=generation;lockPtz(true);try{await command({action:'preset',command:action,id:$('device-preset-list').value,name:name||'Posizione'},current);if(current===generation)await loadPtz(current);}catch(error){if(current===generation)ptzMessage.textContent=error.message;}finally{lockPtz(false);}
 }
 async function load(){
  const current=++generation;loading=true;dirty=false;forms.clear();groups.replaceChildren();tabs.replaceChildren();message.textContent='Lettura delle impostazioni interne…';$('device-access').hidden=canEdit;$('device-access').textContent=internalSettings?'La configurazione interna non è abilitata per questo accesso.':'Impostazioni interne non disponibili per questa telecamera. Il video e la registrazione diretta restano disponibili.';$('device-unavailable').textContent='';$('device-model').textContent='';$('device-pad').hidden=true;$('device-presets').hidden=true;$('device-refresh').disabled=true;lens.disabled=true;
  const tile=[...document.querySelectorAll('.tile')].find(el=>el.dataset.name==='cam-ip-'+camera+'-'+lens.value);preview.srcObject=tile?.querySelector('video')?.srcObject||null;preview.hidden=!preview.srcObject;preview.play().catch(()=>{});
  $('device-ptz').hidden=!canMove;
  try{
   if(!canEdit){message.textContent=internalSettings?'Comandi di movimento abilitati':canMove?'Verifica dei comandi di movimento ONVIF…':'Impostazioni interne non disponibili per questa telecamera.';const selected=lens.value;lens.replaceChildren();for(let i=1;i<=lensCount;i++){const o=document.createElement('option');o.value=String(i);o.textContent='Obiettivo '+i;lens.append(o);}lens.value=selected;return;}
   const result=await command({action:'read'},current);if(current!==generation)return;$('device-model').textContent=result.model||'';
   const selected=lens.value;lens.replaceChildren();for(let i=1;i<=result.lenses;i++){const o=document.createElement('option');o.value=String(i);o.textContent='Obiettivo '+i;lens.append(o);}lens.value=selected;
   for(const group of result.groups)renderGroup(group);if(!forms.has(active))active=result.groups[0]?.key||'';selectGroup(active);
   $('device-unavailable').textContent=(result.unavailable.length?'Non esposti localmente per questo obiettivo: '+result.unavailable.join(', ')+'. ':'')+(result.errors?.length?'Lettura temporaneamente non riuscita: '+result.errors.join(', ')+'. Usa Rileggi per riprovare.':'');message.textContent=result.groups.length?'Impostazioni lette dalla telecamera · modifica una scheda e salva':'Nessuna impostazione interna disponibile per questo modello.';
  }catch(error){if(current===generation)message.textContent=error.message;}
  finally{if(current===generation){loading=false;$('device-refresh').disabled=false;lens.disabled=false;if(dialog.open&&canMove)await loadPtz(current);}}
 }
 const discard=()=>!dirty||confirm('Chiudere senza salvare le modifiche alle impostazioni?');
 $('device-close').onclick=()=>{if(discard())dialog.close();};dialog.addEventListener('cancel',event=>{if(!discard())event.preventDefault();});
 dialog.addEventListener('close',()=>{generation++;preview.pause();preview.srcObject=null;sourceVideo=null;dirty=false;});
 $('device-refresh').onclick=()=>{if(discard())load();};let previousLens='1';lens.onchange=()=>{if(!discard()){lens.value=previousLens;return;}previousLens=lens.value;load();};
 $('device-preset-go').onclick=()=>preset('goto');$('device-home').onclick=()=>preset('home');$('device-preset-save').onclick=()=>preset('set');$('device-preset-remove').onclick=()=>preset('remove');
 document.addEventListener('ng-access-change',()=>{if(dialog.open)dialog.close();});
 return {update:value=>{isAdmin=!!value;},open:async(entry,video)=>{if(!isAdmin&&!entry.permissions?.configure&&!entry.permissions?.ptz)return;internalSettings=entry.capabilities?.internal_settings!==false;canEdit=internalSettings&&(isAdmin||!!entry.permissions?.configure);canMove=entry.capabilities?.onvif_ptz!==false&&(isAdmin||!!entry.permissions?.ptz);if(!canEdit&&!canMove&&internalSettings)return;lensCount=entry.lenses||1;camera=entry.camera_id;sourceVideo=video;preview.srcObject=video?.srcObject||null;preview.hidden=!preview.srcObject;preview.play().catch(()=>{});$('device-title').textContent='Controlli · '+entry.label;const option=document.createElement('option');option.value=entry.name.split('-').pop()||'1';option.textContent='Obiettivo '+option.value;lens.replaceChildren(option);lens.value=option.value;previousLens=option.value;active='';dialog.showModal();await load();}};
})();
