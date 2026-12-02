/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
// Separato dai controlli video: resta attivo anche se un'altra parte della UI fallisce.
(()=>{
 const version=document.querySelector('meta[name="lch-ui-version"]')?.content||'';
 const notice=document.getElementById('update-notice');
 const valid=value=>typeof value==='string'&&/^[a-f0-9]{64}$/.test(value);
 let busy=false,pending=false,reloading=false,timer=null;
 document.documentElement.dataset.uiVersion=version;
 const left=()=>window.lchVideoState?.exitRequested||location.hash==='#lch-left';
 function restoreCameraOff(){
  try{const saved=JSON.parse(sessionStorage.getItem('lchUpdateCamera')||'null');sessionStorage.removeItem('lchUpdateCamera');return !!saved&&saved.off===true&&Date.now()-saved.at>=0&&Date.now()-saved.at<120000;}catch(e){return false;}
 }
 function show(message){if(notice){notice.textContent=message;notice.hidden=false;}}
 async function reload(){
  timer=null;if(left()||reloading)return;
  if(document.querySelector('dialog[open]')){show('Aggiornamento pronto · chiudi la configurazione per applicarlo');return;}
  reloading=true;show('Aggiornamento in corso…');
  const state=window.lchVideoState;
  try{if(state?.joined&&state.cameraChoice===false&&!state.cameraBusy)sessionStorage.setItem('lchUpdateCamera',JSON.stringify({off:true,at:Date.now()}));}catch(e){}
  // Il watchdog desktop non deve interpretare l'aggiornamento come il pulsante Esci.
  try{await Promise.race([Promise.resolve(window.ngPrepareUpdate?.()),new Promise(resolve=>setTimeout(resolve,4000))]);}catch(e){}
  if(!left())location.reload();
 }
 function schedule(){
  if(!pending||left()||reloading||timer!==null)return;
  if(document.querySelector('dialog[open]')){show('Aggiornamento pronto · chiudi la configurazione per applicarlo');return;}
  show('Nuova versione disponibile · aggiornamento automatico tra pochi secondi');
  timer=setTimeout(reload,2000+Math.floor(Math.random()*3000));
 }
 async function check(){
  if(busy||left()||reloading||!valid(version))return;
  busy=true;
  try{
   const response=await fetch('/api/ui-version',{cache:'no-store',signal:AbortSignal.timeout(10000),headers:{'X-LCH-UI-Version':version}});
   if(!response.ok)return;
   const data=await response.json();
   pending=valid(data.version)&&data.version!==version;
   if(pending)schedule();
   else{if(timer!==null)clearTimeout(timer);timer=null;if(notice)notice.hidden=true;}
  }catch(e){/* Rete assente o riavvio: riprova senza ricaricare una pagina non disponibile. */}
  finally{busy=false;}
 }
 window.lchUpdates={version,restoreCameraOff};
 setInterval(check,10000);
 addEventListener('online',check);
 document.addEventListener('visibilitychange',()=>{if(!document.hidden)check();});
 document.addEventListener('close',schedule,true);
 check();
})();
