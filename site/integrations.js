/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
// Pannello Integrazioni: token API v1, destinazioni consentite e webhook firmati.
// I segreti appena creati si mostrano una sola volta e non vengono mai salvati nel browser.
window.lchIntegrations=(()=>{
 const $=id=>document.getElementById(id),el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;};
 const button=(text,fn,cls)=>{const n=el('button',text,cls);n.type='button';n.onclick=fn;return n;};
 const PATH='/api/access/integrations';
 const SENSITIVE={ptz:'Muove fisicamente le telecamere.',"live:view":'Consente di guardare la diretta video.',"plates:read":'Espone testo e immagini delle targhe.',"recordings:read":'Consente di scaricare i video archiviati.',"settings:read":'Mostra la configurazione interna delle telecamere.'};
 function originOf(url){try{const u=new URL(url);if(u.username||u.password||u.hash)return '';return u.protocol+'//'+u.host;}catch(e){return '';}}
 function webhookAllowed(url,destinations){const origin=originOf(url);return !!origin&&url.length<=2048&&(destinations||[]).includes(origin);}
 function defaultScopes(scopes){return (scopes||[]).filter(s=>s.default).map(s=>s.id);}
 function scopeWarnings(selected){return selected.filter(s=>SENSITIVE[s]).map(s=>s+': '+SENSITIVE[s]);}
 function createBody(value,snapshot){
  const name=String(value.name||'').trim(),days=Number(value.days),scopes=[...(value.scopes||[])];
  if(!name||name.length>80)throw Error('Indicare un nome di al massimo 80 caratteri.');
  if(!snapshot.users.some(u=>u.id===value.user_id))throw Error('Scegliere l’utente di cui il token eredita i permessi.');
  if(!scopes.length||scopes.some(s=>!snapshot.scopes.some(k=>k.id===s)))throw Error('Scegliere almeno uno scope.');
  if(!Number.isInteger(days)||days<1||days>snapshot.max_days)throw Error('Scadenza da 1 a '+snapshot.max_days+' giorni.');
  return {action:'token_create',revision:snapshot.revision,name,user_id:value.user_id,scopes,days};
 }
 function webhookBody(value,snapshot){
  const name=String(value.name||'').trim(),url=String(value.url||'').trim(),events=[...(value.events||[])];
  if(!name||name.length>80)throw Error('Indicare un nome di al massimo 80 caratteri.');
  if(!webhookAllowed(url,snapshot.destinations))throw Error('L’indirizzo deve iniziare con una destinazione consentita.');
  const token=snapshot.tokens.find(t=>t.id===value.token_id&&t.state==='active');
  if(!token)throw Error('Scegliere un token attivo.');
  if(!events.length)throw Error('Scegliere almeno un tipo di evento.');
  if(!token.scopes.includes('events:read'))throw Error('Il token deve avere lo scope events:read.');
  if(events.includes('plate')&&!token.scopes.includes('plates:read'))throw Error('Per gli eventi targa il token deve avere plates:read.');
  return {action:'webhook_save',revision:snapshot.revision,id:value.id||'',name,url,token_id:token.id,events,enabled:value.enabled!==false,rotate_secret:!!value.rotate_secret};
 }
 function stateLabel(token){const when=d=>new Date(d).toLocaleDateString('it-IT');return token.state==='revoked'?'Revocato il '+when(token.revoked):token.state==='expired'?'Scaduto il '+when(token.expires):'Attivo · scade il '+when(token.expires);}
 function mcpExample(origin){return JSON.stringify({mcpServers:{localcamhub:{command:'python',args:['-m','localcamhub_mcp'],env:{LOCALCAMHUB_URL:origin,LOCALCAMHUB_TOKEN_FILE:'percorso del file protetto con il token',LOCALCAMHUB_CA_FILE:'percorso di server.crt'}}}},null,2);}
 async function api(body){const r=await fetch(PATH,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined,signal:AbortSignal.timeout(15000)});if(!r.ok)throw Error((await r.text()).slice(0,300));return r.json();}

 const dialog=el('dialog',undefined,'camera-dialog access-dialog');dialog.id='integrations-manage';
 const header=el('header'),nav=el('nav'),panel=el('section'),notice=el('p',undefined,'access-error'),secretBox=el('section',undefined,'access-banner');
 notice.setAttribute('role','status');secretBox.hidden=true;secretBox.setAttribute('role','alert');
 header.append(el('h2','Integrazioni'),button('Rileggi',()=>load()),button('Chiudi ×',()=>dialog.close()));
 const body=el('div',undefined,'access-body');body.append(el('p','Token per l’API /api/v1 e il server MCP. Ogni token eredita i permessi per telecamera dell’utente scelto e li restringe con gli scope. Nessuno scope permette di modificare impostazioni o cancellare dati.'),secretBox,panel,notice);
 dialog.append(header,nav,body);document.body.append(dialog);
 const state={snapshot:null,tab:'tokens',busy:false};
 const tabs={tokens:'Token',webhooks:'Webhook',destinations:'Destinazioni consentite',mcp:'Collega un’AI (MCP)'};
 for(const [key,label] of Object.entries(tabs))nav.append(button(label,()=>{state.tab=key;render();}));

 function showSecret(title,value,hint){
  secretBox.replaceChildren();const code=el('code',value);code.className='access-secret';
  secretBox.append(el('strong',title),el('p',hint),code,button('Copia',async()=>{try{await navigator.clipboard.writeText(value);notice.textContent='Copiato negli appunti.';}catch(e){notice.textContent='Copia non riuscita: selezionare il testo.';}}),button('Ho salvato il segreto',clearSecret));
  secretBox.hidden=false;
 }
 function clearSecret(){secretBox.replaceChildren();secretBox.hidden=true;}
 async function send(payload,confirmText){
  if(state.busy)return;if(confirmText&&!confirm(confirmText))return;state.busy=true;
  try{const result=await api(payload);state.snapshot=result;notice.textContent='Salvato.';
   if(result.created_token)showSecret('Nuovo token: copialo ora',result.created_token,'Viene mostrato una sola volta. Sul server resta solo il suo hash; se lo perdi, revocalo e creane un altro.');
   if(result.webhook_secret)showSecret('Segreto di firma del webhook',result.webhook_secret,'Serve al destinatario per verificare l’intestazione X-LocalCamHub-Signature. Viene mostrato una sola volta.');
   render();return result;
  }catch(e){notice.textContent=e.message;}finally{state.busy=false;}
 }
 async function load(){try{state.snapshot=await api();notice.textContent='';render();}catch(e){notice.textContent=e.message;}}
 function check(label,checked){const input=el('input');input.type='checkbox';input.checked=!!checked;const l=el('label',label,'access-check');l.prepend(input);return {label:l,input};}
 function field(label,value='',type='text'){const input=el('input');input.type=type;input.value=value;const l=el('label',label);l.append(input);return {label:l,input};}
 function choose(label,options,value){const input=el('select');for(const [k,v] of options){const o=el('option',v);o.value=k;input.append(o);}input.value=value;const l=el('label',label);l.append(input);return {label:l,input};}

 function tokensTab(s){
  const form=el('form'),fields=el('div',undefined,'access-fields'),name=field('Nome dell’integrazione'),user=choose('Utente (permessi per telecamera)',[['','Scegli un utente'],...s.users.filter(u=>u.enabled).map(u=>[u.id,u.name+' ('+u.login+')'])],''),days=field('Scadenza in giorni','90','number');
  name.input.maxLength=80;name.input.required=true;days.input.min='1';days.input.max=String(s.max_days);fields.append(name.label,user.label,days.label);
  const scopeBox=el('fieldset');scopeBox.append(el('legend','Scope'));const boxes=new Map();const warnings=el('p',undefined,'access-note');
  for(const scope of s.scopes){const c=check(scope.id+' — '+scope.label,scope.default);boxes.set(scope.id,c.input);scopeBox.append(c.label);}
  const refresh=()=>{warnings.textContent=scopeWarnings([...boxes].filter(([,i])=>i.checked).map(([k])=>k)).join(' ');};scopeBox.onchange=refresh;refresh();
  const submit=el('button','Crea token','primary');submit.type='submit';form.append(el('h3','Nuovo token'),fields,scopeBox,warnings,submit);
  form.onsubmit=e=>{e.preventDefault();try{send(createBody({name:name.input.value,user_id:user.input.value,days:Number(days.input.value),scopes:[...boxes].filter(([,i])=>i.checked).map(([k])=>k)},s));}catch(err){notice.textContent=err.message;}};
  const list=el('div');list.append(el('h3','Token'));
  if(!s.tokens.length)list.append(el('p','Nessun token creato.'));
  for(const token of s.tokens){const row=el('div',undefined,'access-row'),owner=s.users.find(u=>u.id===token.user_id);row.dataset.token=token.id;
   row.append(el('strong',token.name),el('small',' '+stateLabel(token)+' · utente '+(owner?owner.name:'rimosso')+' · ultimo uso '+(token.last_used?new Date(token.last_used).toLocaleString('it-IT'):'mai')),el('p',token.scopes.join(', ')));
   if(token.state==='active')row.append(button('Revoca',()=>send({action:'token_revoke',revision:s.revision,id:token.id},'Revocare il token «'+token.name+'»? Le integrazioni che lo usano smettono subito di funzionare e i suoi webhook vengono disattivati.')));
   else row.append(button('Elimina dall’elenco',()=>send({action:'token_delete',revision:s.revision,id:token.id},'Eliminare il token «'+token.name+'» dall’elenco?')));
   list.append(row);}
  panel.append(form,list);
 }
 function webhooksTab(s,editing){
  const active=s.tokens.filter(t=>t.state==='active'&&t.scopes.includes('events:read'));
  const hook=editing||{id:'',name:'',url:(s.destinations[0]||'')+'/',token_id:active[0]?.id||'',events:['motion'],enabled:true};
  const form=el('form'),fields=el('div',undefined,'access-fields'),name=field('Nome',hook.name),url=field('Indirizzo (POST JSON)',hook.url,'url'),token=choose('Token (scope e permessi)',[['','Scegli un token'],...active.map(t=>[t.id,t.name])],hook.token_id),motion=check('Movimento',hook.events.includes('motion')),plate=check('Targhe',hook.events.includes('plate')),enabled=check('Attivo',hook.enabled),rotate=check('Genera un nuovo segreto di firma',false);
  fields.append(name.label,url.label,token.label);form.append(el('h3',hook.id?'Modifica webhook':'Nuovo webhook'),fields,motion.label,plate.label,enabled.label);if(hook.id)form.append(rotate.label);
  form.append(el('p','Ogni consegna porta X-LocalCamHub-Timestamp e X-LocalCamHub-Signature: v1=HMAC-SHA256(segreto, timestamp + "." + corpo). Gli eventi seguono i permessi del token: se il token viene revocato il webhook si ferma.','access-note'));
  const submit=el('button',hook.id?'Salva webhook':'Crea webhook','primary');submit.type='submit';form.append(submit);if(hook.id)form.append(button('Annulla',()=>render()));
  if(!s.destinations.length)form.append(el('p','Aggiungere prima almeno una destinazione consentita.','access-error'));
  form.onsubmit=e=>{e.preventDefault();try{send(webhookBody({id:hook.id,name:name.input.value,url:url.input.value,token_id:token.input.value,events:[motion.input.checked&&'motion',plate.input.checked&&'plate'].filter(Boolean),enabled:enabled.input.checked,rotate_secret:rotate.input.checked},s));}catch(err){notice.textContent=err.message;}};
  const list=el('div');list.append(el('h3','Webhook'));if(!s.webhooks.length)list.append(el('p','Nessun webhook.'));
  for(const item of s.webhooks){const stats=(s.webhook_stats||{})[item.id]||{},row=el('div',undefined,'access-row');row.append(el('strong',item.name),el('small',' '+(item.enabled?'attivo':'disattivato')+' · '+item.events.join(', ')+' · consegnati '+(stats.delivered||0)+', falliti '+(stats.failed||0)),el('p',item.url),button('Modifica',()=>{panel.replaceChildren();webhooksTab(s,item);}),button('Elimina',()=>send({action:'webhook_delete',revision:s.revision,id:item.id},'Eliminare il webhook «'+item.name+'»?')));list.append(row);}
  panel.append(form,list);
 }
 function destinationsTab(s){
  const form=el('form',undefined,'access-stack'),area=el('textarea');area.rows=6;area.value=s.destinations.join('\n');const l=el('label','Una destinazione per riga, solo schema, host e porta (es. https://integrazione.lan:8443). http è ammesso solo verso un IP privato della LAN; loopback, link-local e il server stesso sono sempre esclusi.');l.append(area);
  const submit=el('button','Salva destinazioni','primary');submit.type='submit';form.append(el('h3','Destinazioni consentite per i webhook'),l,submit);
  form.onsubmit=e=>{e.preventDefault();send({action:'destinations',revision:s.revision,destinations:area.value.split('\n').map(v=>v.trim()).filter(Boolean)});};panel.append(form);
 }
 function mcpTab(){
  const pre=el('pre',mcpExample(location.origin));panel.append(el('h3','Server MCP per assistenti AI'),el('p','Crea un token con gli scope minimi necessari, salvalo in un file protetto sul PC dell’assistente e copia lì anche server.crt. Il server MCP verifica sempre il certificato e non espone mai credenziali delle telecamere. Istruzioni complete in docs/MCP.md.'),pre,el('p','Il token non va mai scritto nel file di configurazione: usare LOCALCAMHUB_TOKEN_FILE.','access-note'));
 }
 function render(){
  const s=state.snapshot;[...nav.children].forEach((b,i)=>b.setAttribute('aria-current',String(Object.keys(tabs)[i]===state.tab)));panel.replaceChildren();if(!s)return;
  if(state.tab==='tokens')tokensTab(s);else if(state.tab==='webhooks')webhooksTab(s);else if(state.tab==='destinations')destinationsTab(s);else mcpTab();
 }
 dialog.addEventListener('close',clearSecret);
 const opener=$('integrations-open');if(opener)opener.onclick=()=>{dialog.showModal();load();};
 return {originOf,webhookAllowed,defaultScopes,scopeWarnings,createBody,webhookBody,stateLabel,mcpExample,load,send,render,state,dialog,secretBox,clearSecret,panel,notice};
})();
