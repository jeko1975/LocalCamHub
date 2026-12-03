/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
// node --test tests/js/test_push_ui.js: service worker e pannello notifiche con DOM finto, nessuna rete.
const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');
const worker=fs.readFileSync(path.join(__dirname,'..','..','site/sw.js'),'utf8');
const panel=fs.readFileSync(path.join(__dirname,'..','..','site/push.js'),'utf8');
// Oggetti creati nel contesto vm: confronto per valore, non per prototipo.
const plain=value=>JSON.parse(JSON.stringify(value)),same=(actual,expected,message)=>assert.deepEqual(plain(actual),plain(expected),message);
const KEY='BP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A8';

function serviceWorker({clients=[],fetchStatus=200}={}){
 const listeners={},shown=[],opened=[],posted=[],requests=[],cache=new Map();
 const self={location:{origin:'https://192.168.1.10:9443'},skipWaiting(){},addEventListener:(name,fn)=>{listeners[name]=fn;},
  registration:{showNotification:async(title,options)=>{shown.push({title,options});},pushManager:{subscribe:async()=>({endpoint:'https://fcm.googleapis.com/fcm/send/new',toJSON:()=>({endpoint:'https://fcm.googleapis.com/fcm/send/new',keys:{p256dh:KEY,auth:'BTBZMqHH6r4Tts7J_aSIgg'}})})}},
  clients:{claim:async()=>{},matchAll:async()=>clients.map(url=>({url,focus:async()=>{},postMessage:m=>posted.push(m)})),openWindow:async url=>{opened.push(url);}}};
 const caches={open:async()=>({match:async key=>cache.has(key)?{json:async()=>JSON.parse(cache.get(key))}:undefined,put:async(key,response)=>{cache.set(key,await response.text());},delete:async key=>cache.delete(key)})};
 const context={self,caches,URL,Response,Uint8Array,atob,JSON,Date,Number,
  fetch:async(url,options)=>{requests.push({url,body:JSON.parse(options.body)});return {ok:fetchStatus===200,json:async()=>({renew_token:'new-token'})};}};
 vm.runInNewContext(worker,context);
 const fire=async(name,event)=>{let wait;listeners[name]({...event,waitUntil:p=>{wait=p;}});await wait;};
 return {listeners,shown,opened,posted,requests,cache,fire,api:self.lchPushWorker};
}
const pushEvent=data=>({data:{json:()=>{if(data instanceof Error)throw data;return data;}}});

test('push shows title, body, tag and only a safe event link and preview',async()=>{
 const sw=serviceWorker();
 await sw.fire('push',pushEvent({v:1,title:'Movimento · Ingresso',body:'Ore 12:00',tag:'motion:ip:test',ts:'2026-11-25T12:00:00Z',kind:'motion',url:'/video.html#lch-push&k=motion&c=ip%3Atest',preview:'/api/push/preview/'+'A'.repeat(43)}));
 const [first]=sw.shown;
 assert.equal(first.title,'Movimento · Ingresso');
 assert.equal(first.options.body,'Ore 12:00');assert.equal(first.options.tag,'motion:ip:test');
 assert.equal(first.options.data.url,'/video.html#lch-push&k=motion&c=ip%3Atest');
 assert.equal(first.options.image,'/api/push/preview/'+'A'.repeat(43));
 assert.equal(first.options.timestamp,Date.parse('2026-11-25T12:00:00Z'));
 await sw.fire('push',pushEvent({v:1,title:'x',url:'https://evil.example/',preview:'https://evil.example/a.jpg'}));
 assert.equal(sw.shown[1].options.data.url,'/video.html');assert.equal(sw.shown[1].options.image,undefined);
 await sw.fire('push',pushEvent(Error('not json')));
 assert.equal(sw.shown[2].title,'LocalCamHub','ogni push mostra comunque una notifica');
});

test('tap focuses an open LocalCamHub window or opens the event page',async()=>{
 let sw=serviceWorker({clients:['https://192.168.1.10:9443/video.html']});
 const notification={data:{url:'/video.html#lch-push&k=plate&c=ip%3Atest'},close(){this.closed=true;}};
 await sw.fire('notificationclick',{notification});
 assert.equal(notification.closed,true);
 same(sw.posted,[{type:'lch-push-open',url:'https://192.168.1.10:9443/video.html#lch-push&k=plate&c=ip%3Atest'}]);
 sw=serviceWorker({clients:['https://other.example/']});
 await sw.fire('notificationclick',{notification:{data:{url:'javascript:alert(1)'},close(){}}});
 same(sw.opened,['https://192.168.1.10:9443/video.html']);
});

test('subscription change renews with the stored token and forgets it when refused',async()=>{
 let sw=serviceWorker();
 sw.cache.set('/lch-push-renew',JSON.stringify({public_key:KEY,endpoint:'https://fcm.googleapis.com/fcm/send/old',token:'old-token'}));
 await sw.fire('pushsubscriptionchange',{oldSubscription:{endpoint:'https://fcm.googleapis.com/fcm/send/old'}});
 assert.equal(sw.requests[0].url,'/api/push/renew');
 assert.equal(sw.requests[0].body.renew_token,'old-token');
 assert.equal(sw.requests[0].body.subscription.endpoint,'https://fcm.googleapis.com/fcm/send/new');
 assert.equal(JSON.parse(sw.cache.get('/lch-push-renew')).token,'new-token');
 sw=serviceWorker({fetchStatus:403});
 sw.cache.set('/lch-push-renew',JSON.stringify({public_key:KEY,endpoint:'e',token:'t'}));
 await sw.fire('pushsubscriptionchange',{});
 assert.equal(sw.cache.has('/lch-push-renew'),false);
});

// --- DOM minimo per il pannello -------------------------------------------
class Node{
 constructor(tag){this.tagName=tag.toUpperCase();this.children=[];this.attributes={};this.hidden=false;this.textContent='';this.value='';this.checked=false;this.disabled=false;this.open=false;this.name='';}
 append(...items){for(const item of items)this.children.push(typeof item==='string'?Object.assign(new Node('#text'),{textContent:item}):item);}
 replaceChildren(...items){this.children=[];this.append(...items);}
 setAttribute(k,v){this.attributes[k]=v;}
 showModal(){this.open=true;}close(){this.open=false;}
 *walk(){for(const child of this.children){yield child;yield* child.walk();}}
 querySelectorAll(selector){
  const match=/^(\w+)?(?:\[name="([^"]+)"\])?$/.exec(selector);
  return [...this.walk()].filter(n=>(!match[1]||n.tagName===match[1].toUpperCase())&&(!match[2]||n.name===match[2]));
 }
 querySelector(selector){return this.querySelectorAll(selector)[0]||null;}
}
function page({hash='',secure=true,supported=true,permission='granted',state={},standalone=false,ua='Mozilla/5.0 (Linux; Android 14)',ca={available:false},port='9443'}={}){
 const body=new Node('body'),list=new Node('nav');list.id='functions-list';
 const byId=id=>id==='functions-list'?list:[...body.walk()].find(n=>n.id===id)||null;
 const calls=[],listeners={},replaced=[];
 const base={available:true,problem:'',public_key:KEY,current:null,subscriptions:[],manager:false,server_time:'12:00',
  cameras:[{id:'ip:test',label:'Ingresso',plates:true},{id:'ip:other',label:'Cortile',plates:false}],
  defaults:{cameras:['*'],events:{motion:{enabled:true,windows:[]},plate:{enabled:false,mode:'all',plates:[]},camera_status:{enabled:true},archive_error:{enabled:false},disk_low:{enabled:false}},quiet:{enabled:false,start:'23:00',end:'07:00'},debounce_minutes:5,preview:false,plate_text:false},...state};
 let subscription=null;
 const registration={pushManager:{getSubscription:async()=>subscription,subscribe:async options=>{calls.push({subscribe:options});subscription={endpoint:'https://fcm.googleapis.com/fcm/send/abc',toJSON:()=>({endpoint:'https://fcm.googleapis.com/fcm/send/abc',keys:{p256dh:KEY,auth:'BTBZMqHH6r4Tts7J_aSIgg'}}),unsubscribe:async()=>{calls.push('browser-unsubscribe');subscription=null;}};return subscription;}}};
 const navigator={userAgent:ua,platform:'Linux',maxTouchPoints:5,standalone,
  serviceWorker:{register:async()=>registration,getRegistration:async()=>registration,ready:Promise.resolve(registration),addEventListener:(n,f)=>{listeners['sw:'+n]=f;}}};
 const window={isSecureContext:secure,addEventListener:(n,f)=>{listeners[n]=f;},matchMedia:()=>({matches:standalone}),ngEvents:{open:(id,label)=>calls.push({events:[id,label]})}};
 if(supported){window.PushManager=function(){};window.Notification={permission,requestPermission:async()=>{calls.push('permission');return permission;}};}
 else delete navigator.serviceWorker;
 const document={body,getElementById:byId,createElement:tag=>new Node(tag)};
 const cache=new Map();
 const context={window,document,navigator,location:{hash,pathname:'/video.html',search:'',port,origin:'https://192.168.1.10:'+port},
  history:{replaceState:(a,b,url)=>{replaced.push(url);context.location.hash='';}},URL,URLSearchParams,Uint8Array,atob,JSON,Date,Number,Error,Promise,Response,AbortSignal,
  Notification:window.Notification,caches:{open:async()=>({put:async(k,r)=>cache.set(k,await r.text()),delete:async k=>cache.delete(k)})},
  fetch:async(url,options)=>{const payload=options?.body?JSON.parse(options.body):null;calls.push({url,payload});
   if(url==='/api/phone-ca')return {ok:true,json:async()=>ca};
   if(url==='/api/push/state')return {ok:true,json:async()=>({...base,current:subscription&&base.saved?base.saved:null})};
   if(url==='/api/push/subscribe'){base.saved={id:'s'.repeat(24),label:payload.label||'Telefono',rules:payload.rules,service:'fcm.googleapis.com'};return {ok:true,json:async()=>({item:base.saved,renew_token:'renew'})};}
   return {ok:true,json:async()=>({})};}};
 if(!supported){delete context.Notification;}
 vm.runInNewContext(panel,context);
 const push=window.lchPush;
 const find=id=>byId(id);
 return {push,find,calls,cache,replaced,list,listeners,context,base};
}
const flush=()=>new Promise(resolve=>setImmediate(resolve));

test('panel button is added, consent is mandatory and subscribe sends rules and key',async()=>{
 const p=page();
 assert.equal(p.list.children.at(-1).id,'push-open');
 await p.push.open();await flush();
 assert.equal(p.find('push-dialog').open,true);
 assert.match(p.find('push-status').textContent,/Non attive/);
 await p.find('push-enable').onclick();
 assert.match(p.find('push-message').textContent,/consenso/);
 assert.equal(p.calls.includes('permission'),false,'nessuna richiesta di permesso senza consenso');
 p.find('push-consent').checked=true;p.find('push-label').value='Telefono di prova';
 await p.find('push-enable').onclick();await flush();
 assert.equal(p.calls.find(c=>c==='permission'),'permission');
 const subscribe=p.calls.find(c=>c.subscribe);assert.equal(subscribe.subscribe.userVisibleOnly,true);
 assert.equal(subscribe.subscribe.applicationServerKey.length,65);
 const sent=p.calls.find(c=>c.url==='/api/push/subscribe').payload;
 assert.equal(sent.consent,true);assert.equal(sent.label,'Telefono di prova');same(sent.rules.cameras,['*']);
 assert.equal(sent.rules.plate_text,false);assert.equal(sent.subscription.endpoint,'https://fcm.googleapis.com/fcm/send/abc');
 assert.equal(JSON.parse(p.cache.get('/lch-push-renew')).token,'renew');
 assert.match(p.find('push-status').textContent,/Attive/);
});

test('denied permission creates no subscription',async()=>{
 const p=page({permission:'denied'});
 await p.push.open();await flush();
 assert.match(p.find('push-help').textContent,/bloccate/);
 assert.equal(p.find('push-enable').disabled,true);
});

test('iPhone outside the Home Screen explains how to install the web app',async()=>{
 const p=page({supported:false,ua:'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)'});
 await p.push.open();await flush();
 assert.match(p.find('push-help').textContent,/schermata Home/);
 assert.equal(p.find('push-enable').disabled,true);
 const insecure=page({secure:false});await insecure.push.open();await flush();
 assert.match(insecure.find('push-help').textContent,/certificato/);
});

test('rules form reads cameras, motion window, plate list and quiet hours',async()=>{
 const p=page();
 await p.push.open();await flush();
 const form=p.find('push-rules');
 const q=name=>form.querySelector('[name="'+name+'"]');
 q('cam-all').checked=false;
 for(const box of form.querySelectorAll('input[name="cam"]'))box.checked=box.value==='ip:test';
 q('motion-window').checked=true;q('motion-start').value='22:00';q('motion-end').value='06:00';
 for(const box of form.querySelectorAll('input[name="motion-day"]'))box.checked=['5','6'].includes(box.value);
 q('plate').checked=true;q('plate-mode').value='list';q('plate-list').value='AB123CD; ef456gh\n';
 q('quiet').checked=true;q('debounce').value='10';q('preview').checked=true;
 const rules=p.push.readRules();
 same(rules.cameras,['ip:test']);
 same(rules.events.motion.windows,[{days:[5,6],start:'22:00',end:'06:00'}]);
 same(rules.events.plate,{enabled:true,mode:'list',plates:['AB123CD','ef456gh']});
 assert.equal(rules.quiet.enabled,true);assert.equal(rules.debounce_minutes,10);assert.equal(rules.preview,true);
 for(const box of form.querySelectorAll('input[name="cam"]'))box.checked=false;
 assert.throws(()=>p.push.readRules(),/almeno una telecamera/);
});

test('manager-only events stay hidden for normal users',async()=>{
 const p=page();await p.push.open();await flush();
 const label=name=>[...p.find('push-rules').walk()].find(n=>n.tagName==='LABEL'&&n.children.some(c=>c.name===name));
 assert.equal(label('archive_error').hidden,true);assert.equal(label('disk_low').hidden,true);
 const m=page({state:{manager:true}});await m.push.open();await flush();
 const mlabel=name=>[...m.find('push-rules').walk()].find(n=>n.tagName==='LABEL'&&n.children.some(c=>c.name===name));
 assert.equal(mlabel('disk_low').hidden,false);
});

test('event link from a notification opens the event page and clears the hash',async()=>{
 const p=page({hash:'#lch-push&k=plate&c=ip%3Atest&t=2026-11-25T12%3A00%3A00Z&l=Ingresso&e='+'e'.repeat(32)});
 await flush();
 same(p.replaced,['/video.html']);
 const box=p.find('push-event');assert.equal(box.hidden,false);
 assert.match(box.children[0].textContent,/Targa riconosciuta · Ingresso/);
 p.find('push-open-recordings').onclick();
 same(p.calls.find(c=>c.events).events,['test','Ingresso']);
 assert.equal(p.push.parseHash('#lch-push&k=motion&c=http%3A%2F%2Fevil'),null);
 assert.equal(p.push.parseHash('#other'),null);
 same(p.push.parseHash('#lch-push&k=test'),{kind:'test',camera:'',ts:'',label:'',event:''});
});

test('phone CA steps: download, fingerprint, platform steps and phone address; hidden once trusted there',async()=>{
 const ca={available:true,port:9444,url:'https://192.168.1.10:9444/video.html',download:'/phone-ca.crt',sha256:'AB:CD',name:'CN=LocalCamHub CA telefoni',not_after:'2036-11-25'};
 const insecure=page({secure:false,ca});await insecure.push.open();await flush();
 assert.equal(insecure.find('push-certificate').hidden,false);
 assert.equal(insecure.find('push-ca-download').href,'/phone-ca.crt');
 assert.equal(insecure.find('push-ca-fingerprint').textContent,'AB:CD');
 assert.equal(insecure.find('push-ca-url').href,'https://192.168.1.10:9444/video.html');
 assert.match(insecure.find('push-ca-steps').textContent,/Android: .*Certificato CA/);
 assert.match(insecure.find('push-help').textContent,/passi qui sotto/);
 const iphone=page({secure:false,ca,supported:false,ua:'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)'});await iphone.push.open();await flush();
 assert.match(iphone.find('push-ca-steps').textContent,/attendibilità totale/);
 const trusted=page({ca,port:'9444'});await trusted.push.open();await flush();
 assert.equal(trusted.find('push-certificate').hidden,true,'sull indirizzo dei telefoni gia attendibile');
 const none=page({secure:false});await none.push.open();await flush();
 assert.equal(none.find('push-certificate').hidden,true);
 assert.match(none.find('push-help').textContent,/CA locale/);
});
