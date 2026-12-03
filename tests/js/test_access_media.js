/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'..','..','site/video.js'),'utf8');
function deferred(){let resolve;const promise=new Promise(r=>resolve=r);return {promise,resolve};}
function track(){return {kind:'video',stopped:false,stop(){this.stopped=true;}};}
function stream(t=track()){return {getTracks:()=>[t],getVideoTracks:()=>[t],getAudioTracks:()=>[],addTrack(){},removeTrack(){},t};}
function setup(){
 const nodes=new Map();function node(){return {hidden:false,disabled:false,textContent:'',style:{},classList:{toggle(){}},children:[],replaceChildren(){this.children=[];},querySelector(){return node();},play:async()=>{},remove(){}};}
 const context={URLSearchParams,location:{search:'?mode=camera&name=fixture'},localStorage:{getItem:()=>null,setItem(){}},document:{getElementById:id=>{if(!nodes.has(id))nodes.set(id,node());return nodes.get(id);},addEventListener(){},dispatchEvent(){}},window:{lchAccess:{current:{stream:'cam-fixture'},start(){}},lchUpdates:{restoreCameraOff:()=>false}},navigator:{mediaDevices:{getUserMedia:async()=>{throw Error('unexpected acquisition');}}},Event:class{},setInterval:()=>1,clearInterval(){},setTimeout:()=>1,clearTimeout(){},addEventListener(){},AbortSignal,DOMException,console};
 vm.createContext(context);vm.runInContext(source,context);vm.runInContext('accessAllowed=true;',context);return context;
}
test('revoked access never installs or leaks a newly obtained webcam track',async()=>{
 const c=setup(),replacement=stream();c.replacement=replacement;vm.runInContext('accessAllowed=false;cameraStream=null;',c);await vm.runInContext('replaceVideo(replacement,true)',c);assert.equal(replacement.t.stopped,true);
});
test('revocation during sender replacement stops the new track before attaching it',async()=>{
 const c=setup(),wait=deferred(),replacement=stream();Object.assign(c,{original:stream(),replacement,sender:{track:{kind:'video'},replaceTrack:()=>wait.promise}});vm.runInContext('cameraStream=original;publisher={pc:{getSenders:()=>[sender]}};',c);
 const pending=vm.runInContext('replaceVideo(replacement,true)',c);vm.runInContext('accessAllowed=false;accessGeneration++;cameraStream=null;',c);wait.resolve();await pending;assert.equal(replacement.t.stopped,true);assert.equal(c.window.lchVideoState.cameraChoice,false);
});
test('a stale microphone consent cannot acquire audio after revocation',async()=>{
 const c=setup(),consent=deferred();let acquisitions=0;c.consent=consent.promise;c.navigator.mediaDevices.getUserMedia=async()=>{acquisitions++;return stream();};vm.runInContext('getJSON=()=>consent;cameraStream={getAudioTracks:()=>[]};cameraName="cam-fixture";',c);
 const pending=vm.runInContext('changeAudio()',c);vm.runInContext('accessAllowed=false;accessGeneration++;cameraStream=null;',c);consent.resolve({allowed:true});await pending;assert.equal(acquisitions,0);
});
test('a permission refresh preserves a webcam deliberately left off',async()=>{
 const c=setup();c.fixtureStream=stream();c.acquisitions=0;vm.runInContext(`
  state.joined=true;state.cameraChoice=false;state.cameraBusy=false;
  cameraStream=fixtureStream;
  tile=()=>({card:{hidden:false},video:{},label:{}});
  placeholderVideo=()=>fixtureStream;
  VideoConnection=class{connect(){} async close(){}};
  getJSON=async path=>path==='/api/streams'?{settings:{},items:[]}:{allowed:false};
  enableCamera=async()=>{acquisitions++;};refresh=async()=>{};
 `,c);await vm.runInContext("accessChanged({state:'allowed'})",c);await Promise.resolve();await Promise.resolve();assert.equal(c.acquisitions,0);assert.equal(c.document.getElementById('leave-control').hidden,false);
});


function plateHarness(status={},available=[{id:'test',label:'Prova'}]){
 const nodes=new Map(),all=[],listeners=new Map(),requests=[];
 class Element{
  constructor(){this.children=[];this.style={};this.hidden=false;this.open=false;this.value='';this.textContent='';this.listeners=new Map();this.elements={namedItem:()=>new Element()};all.push(this);}
  set id(value){this._id=value;nodes.set(value,this);}get id(){return this._id||'';}
  append(...items){this.children.push(...items);}before(){}replaceChildren(...items){this.children=items;}setAttribute(){}removeAttribute(){}querySelector(){return new Element();}querySelectorAll(){return [];}addEventListener(name,fn){this.listeners.set(name,fn);}pause(){}load(){}play(){return Promise.resolve();}showModal(){this.open=true;}close(){this.open=false;this.listeners.get('close')?.();}reportValidity(){return true;}remove(){}click(){}
 }
 const document={body:new Element(),createElement:()=>new Element(),createTextNode:text=>({textContent:text}),getElementById:id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},addEventListener:(name,fn)=>listeners.set(name,[...(listeners.get(name)||[]),fn])};
 const context={navigator:{platform:'Win32'},window:{lchAccess:{current:status}},document,AbortSignal,setInterval:()=>1,clearInterval(){},setTimeout,confirm:()=>false,fetch:async path=>(requests.push(path),{ok:true,json:async()=>path==='/api/client-updates'?{enabled:true,available:true,mode:'https',formats:{msi:'/api/client-package.msi',zip:'/api/client-package.zip'}}:path.startsWith('/api/plate-events')?{items:[],cameras:available,next_offset:null}:{state:'ready',result:{items:[]}}})};
 vm.createContext(context);vm.runInContext(fs.readFileSync(path.join(__dirname,'..','..','site/events.js'),'utf8'),context);
 return {requests,clientButton:nodes.get('client-distribution-open'),download:all.find(n=>n.className==='client-download'),events:context.window.ngEvents,button:nodes.get('plate-history-open'),dialog:nodes.get('plate-history-dialog'),history:all.find(n=>n.textContent==='🚘 Targhe riconosciute'&&!n.id),revoke:()=>listeners.get('ng-access-change').forEach(fn=>fn())};
}
test('plate history buttons start hidden and administration alone cannot display them',async()=>{
 const s=plateHarness();assert.equal(s.button.hidden,true);assert.equal(s.history.hidden,true);
 const items=[{kind:'ip',camera_id:'test',permissions:{view:true,recordings:true}}];
 s.events.update(true,items);await s.events.open('test','Prova');assert.equal(s.button.hidden,true);assert.equal(s.history.hidden,true);
});
test('only authorized cameras expose plate history and revocation hides both entry points',async()=>{
 const s=plateHarness();s.events.update(false,[{kind:'ip',camera_id:'test',permissions:{plates:true}}]);assert.equal(s.button.hidden,false);
 await s.events.open('other','Altra prova');assert.equal(s.history.hidden,true);
 await s.events.open('test','Prova');assert.equal(s.history.hidden,false);
 s.button.onclick();assert.equal(s.dialog.open,true);s.revoke();assert.equal(s.button.hidden,true);assert.equal(s.history.hidden,true);assert.equal(s.dialog.open,false);
});

function accessLoginHarness(values,platform='Win32',formats={msi:'/api/client-package.msi',zip:'/api/client-package.zip'},launchHash=''){
 const nodes=new Map(),timers=[],elements=[],requests=[];let index=0,cleaned=false;
 class Element{
  constructor(){elements.push(this);this.children=[];this.dataset={};this.style={};this.classList={toggle(){}};this.listeners=new Map();this.open=false;this.value='';}
  set id(value){this._id=value;nodes.set(value,this);}get id(){return this._id||'';}
  append(...items){this.children.push(...items);}prepend(...items){this.children.unshift(...items);}before(){}replaceChildren(...items){this.children=items;}setAttribute(){}focus(){}setCustomValidity(){}reportValidity(){return true;}addEventListener(name,fn){this.listeners.set(name,fn);}showModal(){this.open=true;}close(){this.open=false;this.listeners.get('close')?.();}
 }
 const document={body:new Element(),getElementById:id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},createElement:()=>new Element(),dispatchEvent(){},addEventListener(){}};
 const context={document,window:{lchCameras:{syncAssignment(){}}},URLSearchParams,location:{search:'',pathname:'/video.html',hash:launchHash},history:{replaceState:()=>{cleaned=true;}},AbortSignal,navigator:{platform},fetch:async path=>(requests.push(path),{ok:true,json:async()=>path==='/api/client-update'?{formats}:values[Math.min(index++,values.length-1)]}),setInterval:fn=>{timers.push(fn);return timers.length;},clearInterval(){},addEventListener(){},confirm:()=>false};
 vm.createContext(context);vm.runInContext(fs.readFileSync(path.join(__dirname,'..','..','site/access.js'),'utf8'),context);
 return {requests,cleaned:()=>cleaned,downloads:elements.filter(n=>n.className==='client-download'),access:context.window.lchAccess,account:nodes.get('access-login'),nodes,async start(){this.access.start(async()=>{});await new Promise(setImmediate);},async poll(){await timers.at(-1)();await new Promise(setImmediate);}};
}
const loginStatus=(state,web)=>({state,web_login_required:web,revision:state,admin:false,can_manage_access:false,setup_available:false,name:'Fixture'});

test('a temporary automatic password dialog closes when the installed client is recognized',async()=>{
 const s=accessLoginHarness([loginStatus('login_required',true),loginStatus('allowed',false)]);await s.start();assert.equal(s.account.open,true);await s.poll();assert.equal(s.account.open,false);
});
test('an administrator login opened manually stays open after a normal desktop refresh',async()=>{
 const s=accessLoginHarness([loginStatus('allowed',false)]);await s.start();s.nodes.get('access-account-open').onclick();await s.poll();assert.equal(s.account.open,true);
});
test('a configured personal login still opens on desktop even when the web password exemption applies',async()=>{
 const s=accessLoginHarness([loginStatus('login_required',false),loginStatus('offline',false),loginStatus('login_required',false)]);await s.start();assert.equal(s.account.open,true);await s.poll();assert.equal(s.account.open,true);await s.poll();assert.equal(s.account.open,true);
});


test('Windows offers MSI before login and both download selectors permit ZIP',async()=>{
 const s=accessLoginHarness([loginStatus('login_required',true)]);await s.start();assert.equal(s.downloads.length,2);
 for(const wrapper of s.downloads){const format=wrapper.children[0].children[0],link=wrapper.children[1];assert.equal(format.value,'msi');assert.equal(link.href,'/api/client-package.msi');format.value='zip';format.onchange();assert.equal(link.href,'/api/client-package.zip');}
});
test('unavailable MSI falls back to ZIP and other platforms start with ZIP',async()=>{
 const s=accessLoginHarness([loginStatus('allowed',false)],'Win32',{zip:'/api/client-package.zip'});await s.start();
 for(const wrapper of s.downloads){const format=wrapper.children[0].children[0];assert.equal(format.value,'zip');assert.equal(format.children[0].disabled,true);assert.equal(wrapper.children[1].href,'/api/client-package.zip');}
 const linux=accessLoginHarness([loginStatus('allowed',false)],'Linux');await linux.start();for(const wrapper of linux.downloads)assert.equal(wrapper.children[0].children[0].value,'zip');
});

test('administrative client distribution also offers MSI and ZIP',async()=>{
 const s=plateHarness();await s.clientButton.onclick();const format=s.download.children[0].children[0],link=s.download.children[1];assert.equal(format.value,'msi');assert.equal(link.href,'/api/client-package.msi');format.value='zip';format.onchange();assert.equal(link.href,'/api/client-package.zip');
});

test('the server exposes personal sign-in and preserves its account controls across polling',async()=>{
 const base={...loginStatus('allowed',false),admin:true,can_manage_access:true,name:'Server',signed_in:false,revision:'server:unsigned'};
 const logged={...base,signed_in:true,user:'Gestore prova',plates_enabled:true,revision:'server:personal'};
 const s=accessLoginHarness([base,logged,logged]);await s.start();assert.equal(s.nodes.get('access-account-open').hidden,false);s.nodes.get('access-account-open').onclick();assert.equal(s.account.open,true);
 await s.poll();await s.poll();assert.equal(s.account.open,true);assert.equal(s.access.current.signed_in,true);assert.equal(s.nodes.get('access-account-open').hidden,false);
 assert.match(s.account.children[1].textContent,/Gestore prova/);assert.equal(s.account.children[3].hidden,false);
});

test('a PC feature grant exposes the menu without personal login or any allowed cameras',async()=>{
 const s=plateHarness({state:'allowed',signed_in:false,plates_enabled:true},[]);s.events.update(true,[]);assert.equal(s.button.hidden,false);s.button.onclick();await new Promise(setImmediate);assert.equal(s.dialog.open,true);
 assert.match(s.dialog.children[2].textContent,/Nessuna telecamera/);s.events.update(true,[]);assert.equal(s.dialog.open,true);s.revoke();assert.equal(s.button.hidden,true);assert.equal(s.dialog.open,false);
});
test('an explicit feature revocation hides the menu even with stale camera permissions',()=>{
 const s=plateHarness({state:'allowed',signed_in:false,plates_enabled:false});s.events.update(true,[{kind:'ip',camera_id:'test',permissions:{plates:true}}]);assert.equal(s.button.hidden,true);s.button.onclick();assert.equal(s.dialog.open,false);
});

test('opening plate history immediately loads the timeline without a day search',async()=>{
 const s=plateHarness({state:'allowed',signed_in:false,plates_enabled:true});s.events.update(false,[{kind:'ip',camera_id:'test',permissions:{plates:true}}]);s.button.onclick();await new Promise(setImmediate);
 assert.equal(s.dialog.open,true);const request=s.requests.find(v=>v.startsWith('/api/plate-events?'));assert.ok(request);const url=new URL(request,'https://fixture.invalid');assert.equal(url.searchParams.has('start'),false);assert.equal(url.searchParams.has('end'),false);assert.equal(url.searchParams.get('offset'),'0');
 assert.equal(s.dialog.children[1].open,false);assert.equal(s.dialog.children[1].children[0].textContent,'Filtra storico');
});


test('connection strip shows the registered PC, assigned view and only a personally signed-in user',async()=>{
 const base={...loginStatus('allowed',false),admin:true,name:'Server',pc_name:'Server browser fixture',pc_id:'1234567890abcdef12345678',view_profile_name:'Ingresso',signed_in:false,user:'Assigned user is not signed in'};
 const logged={...base,signed_in:true,user:'Gestore prova',revision:'signed'};
 const s=accessLoginHarness([base,logged,base]);await s.start();assert.match(s.nodes.get('access-pc').textContent,/Server browser fixture/);assert.match(s.nodes.get('access-pc').textContent,/12345678/);assert.equal(s.nodes.get('access-view').textContent,'Vista: Ingresso');assert.equal(s.nodes.get('access-user').textContent,'Utente: accesso automatico del PC');
 await s.poll();assert.equal(s.nodes.get('access-user').textContent,'Utente: Gestore prova');await s.poll();assert.equal(s.nodes.get('access-user').textContent,'Utente: accesso automatico del PC');
});


test('the service-icon handoff is removed from the address and exchanged before normal PC polling',async()=>{
 const base={...loginStatus('allowed',false),admin:true,pc_name:'Server',pc_id:'1234567890abcdef12345678',signed_in:false,plates_enabled:true};
 const s=accessLoginHarness([base],'Win32',{},'#server_open='+('Z'.repeat(43)));assert.equal(s.cleaned(),true);await s.start();assert.ok(s.requests.includes('/api/access/server-open'));assert.equal(s.requests.includes('/api/access/connect'),false);await s.poll();assert.ok(s.requests.includes('/api/access/connect'));assert.equal(s.access.current.pc_id,base.pc_id);
});
