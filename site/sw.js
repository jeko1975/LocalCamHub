/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
// Service worker di LocalCamHub: solo notifiche push. Nessuna cache delle pagine o dei video:
// il gateway resta la fonte di verita' e i permessi si controllano sul server.
const RENEW_CACHE='lch-push',RENEW_KEY='/lch-push-renew';
const PREVIEW=/^\/api\/push\/preview\/[A-Za-z0-9_-]{43}$/;
self.addEventListener('install',()=>{self.skipWaiting();});
self.addEventListener('activate',event=>{event.waitUntil(self.clients.claim());});
function safeUrl(url){return typeof url==='string'&&url.length<2000&&/^\/video\.html#lch-push(?:&|$)/.test(url)?url:'/video.html';}
function text(value,max){return typeof value==='string'?value.slice(0,max):'';}
function parse(event){
 try{const data=event.data?event.data.json():null;return data&&data.v===1&&typeof data.title==='string'?data:null;}catch(e){return null;}
}
function options(data){
 const result={body:text(data.body,200),tag:text(data.tag,80)||'lch',renotify:true,lang:'it',icon:'/icon-192.png',badge:'/icon-192.png',
  timestamp:Number.isFinite(Date.parse(data.ts))?Date.parse(data.ts):Date.now(),data:{url:safeUrl(data.url),kind:text(data.kind,40)}};
 // Anteprima solo se l'utente l'ha chiesta: link a scadenza servito dal gateway (in LAN).
 if(typeof data.preview==='string'&&PREVIEW.test(data.preview))result.image=data.preview;
 return result;
}
async function show(data){
 // Ogni push deve mostrare una notifica (Safari revoca le iscrizioni silenziose).
 if(!data)return self.registration.showNotification('LocalCamHub',{body:'Nuovo evento',tag:'lch-generic',icon:'/icon-192.png',data:{url:'/video.html'}});
 return self.registration.showNotification(text(data.title,120),options(data));
}
self.addEventListener('push',event=>{event.waitUntil(show(parse(event)));});
self.addEventListener('notificationclick',event=>{
 event.notification.close();
 const url=new URL(safeUrl(event.notification.data&&event.notification.data.url),self.location.origin).href;
 event.waitUntil((async()=>{
  const windows=await self.clients.matchAll({type:'window',includeUncontrolled:true});
  for(const client of windows){
   if(new URL(client.url).origin===self.location.origin&&'focus' in client){await client.focus();client.postMessage({type:'lch-push-open',url});return;}
  }
  if(self.clients.openWindow)await self.clients.openWindow(url);
 })());
});
function decodeKey(value){
 const padded=(value+'='.repeat((4-value.length%4)%4)).replace(/-/g,'+').replace(/_/g,'/');
 return Uint8Array.from(atob(padded),c=>c.charCodeAt(0));
}
async function renew(event){
 const store=await caches.open(RENEW_CACHE),saved=await store.match(RENEW_KEY);
 if(!saved)return false;
 const info=await saved.json();
 const subscription=event.newSubscription||await self.registration.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:decodeKey(info.public_key)});
 const response=await fetch('/api/push/renew',{method:'POST',headers:{'Content-Type':'application/json'},credentials:'same-origin',
  body:JSON.stringify({old_endpoint:(event.oldSubscription&&event.oldSubscription.endpoint)||info.endpoint,renew_token:info.token,subscription:subscription.toJSON()})});
 if(!response.ok){await store.delete(RENEW_KEY);return false;}
 const result=await response.json();
 await store.put(RENEW_KEY,new Response(JSON.stringify({...info,endpoint:subscription.endpoint,token:result.renew_token}),{headers:{'Content-Type':'application/json'}}));
 return true;
}
self.addEventListener('pushsubscriptionchange',event=>{event.waitUntil(renew(event).catch(()=>false));});
self.lchPushWorker={parse,options,safeUrl,renew,show};
