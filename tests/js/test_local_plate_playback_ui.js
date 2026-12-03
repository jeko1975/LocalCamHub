/* Offline DOM regressions: synthetic plate data, no camera or SDK. */
'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
const walk=node=>[node,...(node.children||[]).flatMap(walk)],flush=()=>new Promise(resolve=>setImmediate(resolve));
function setup({admin=true,reply}={}){
 const nodes=new Map(),requests=[],listeners=new Map(),timers=[];let now=100000;
 class Element{
  constructor(tag='div'){this.tagName=tag.toUpperCase();this.children=[];this.dataset={};this.style={};this.hidden=false;this.open=false;this.value='';this.textContent='';this.attributes={};this.listeners=new Map();this.fields=new Map();this.elements={namedItem:name=>{if(!this.fields.has(name))this.fields.set(name,new Element());return this.fields.get(name);}};}
  set id(value){this._id=value;nodes.set(value,this);}get id(){return this._id||'';}
  append(...items){for(const item of items){this.children.push(item);item.parentNode=this;}}before(...items){if(!this.parentNode)return;const parent=this.parentNode,index=parent.children.indexOf(this);parent.children.splice(index,0,...items);for(const item of items)item.parentNode=parent;}replaceChildren(...items){this.children=[];this.append(...items);}setAttribute(name,value){this.attributes[name]=value;}removeAttribute(name){delete this.attributes[name];delete this[name];}addEventListener(name,fn){this.listeners.set(name,fn);}pause(){}load(){this.loads=(this.loads||0)+1;}scrollIntoView(options){this.scrolled=options;}play(){return Promise.resolve();}showModal(){this.open=true;}close(){this.open=false;this.listeners.get('close')?.();}reportValidity(){return !this.required||!!this.value;}remove(){}querySelector(){return new Element();}querySelectorAll(){return [];}
 }
 const document={body:new Element('body'),createElement:tag=>new Element(tag),createTextNode:text=>({textContent:text}),getElementById:id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},addEventListener:(type,fn)=>{if(!listeners.has(type))listeners.set(type,[]);listeners.get(type).push(fn);},querySelectorAll:()=>[]};
 const latest={id:'a'.repeat(32),camera:'fixture',plate:'AB123CD',label:'Latest fixture',time:'2026-10-26T10:00:00Z',snapshot:'/latest-crop',frame:'/latest-frame',passages:2,preview:{id:'b'.repeat(32),label:'Older fixture',time:'2026-10-25T10:00:00Z',snapshot:'/older-crop',frame:'/older-frame',video:true}};
 const history=()=>({mode:'groups',items:[latest],cameras:[{id:'fixture',label:'Fixture'}],next_offset:null,can_manage_history:admin});
 class Clock extends Date{static now(){return now;}}
 const context={navigator:{platform:'Win32'},window:{},document,Date:Clock,AbortSignal,setInterval:()=>1,clearInterval(){},setTimeout:(fn,ms)=>{timers.push({fn,ms});return timers.length;},confirm:()=>{throw Error('Unexpected implicit confirmation');},fetch:async(url,options)=>{const body=options?.body?JSON.parse(options.body):null;requests.push({url,body});let data=reply?await reply(url,body,history):undefined;if(data===undefined)data=url==='/api/plate-history/purge'?(body.action==='preview'?{count:3,through:body.through,timezone:'server',token:'fixture-token',expires_in:300}:{deleted:3,media_removed:6,media_errors:0}):history();return {ok:!data.__status,status:data.__status||200,json:async()=>data,text:async()=>data.message||'Fixture error'};}};
 vm.createContext(context);vm.runInContext(fs.readFileSync(path.join(__dirname,'..','..','site/events.js'),'utf8'),context);
 const events=context.window.ngEvents||context.window.lchEvents;events.update(false,[{kind:'ip',camera_id:'fixture',capabilities:{},permissions:{plates:true}}]);
 const s={nodes,requests,document,latest,setAdmin:value=>{admin=value;},open:async()=>{nodes.get('plate-history-open').onclick();await flush();await flush();},preview:async()=>{const form=walk(nodes.get('plate-history-purge')).find(node=>node.tagName==='FORM');await form.onsubmit({preventDefault(){}});},tick:ms=>{now+=ms;for(const timer of timers.splice(0))timer.fn();},revoke:()=>{for(const fn of listeners.get('ng-access-change')||[])fn();}};return s;
}

function playbackSetup(delayed=false){
 let finish;const waiting=new Promise(resolve=>finish=resolve);
 const s=setup({reply:(url,body,history)=>url.endsWith('/video')?(delayed?waiting:{id:'synthetic-video',offset:12}):url.startsWith('/api/plate-events')?{...history(),mode:'passages'}:url==='/api/ip-event-media'?{state:'ready',result:{url:'/synthetic-preview'}}:undefined});
 s.latest.video=true;s.finish=()=>finish({id:'synthetic-video',offset:12});s.player=()=>walk(s.nodes.get('plate-history-dialog')).find(n=>n.tagName==='VIDEO');s.button=()=>walk(s.nodes.get('plate-history-list')).find(n=>n.textContent==='▶ Guarda video');return s;
}

test('play action gives immediate visible feedback and scrolls the loaded player into view',async()=>{
 const s=playbackSetup(true);await s.open();const work=s.button().onclick();
 const message=walk(s.nodes.get('plate-history-dialog')).find(n=>n.textContent==='Preparazione del video…');assert.ok(message);assert.equal(message.scrolled.block,'nearest');
 s.finish();await work;const player=s.player();assert.equal(player.hidden,false);assert.equal(player.src,'/synthetic-preview');assert.equal(player.scrolled.block,'center');assert.ok(player.loads>=2);
});

test('autoplay rejection is visible and leaves manual player controls available',async()=>{
 const s=playbackSetup();await s.open();await s.button().onclick();const player=s.player();player.duration=60;player.play=async()=>{throw Object.assign(Error('synthetic-browser-refusal'),{name:'NotAllowedError'});};await player.onloadedmetadata();
 assert.equal(player.currentTime,10);assert.equal(player.hidden,false);assert.equal(player.controls,true);assert.ok(walk(s.nodes.get('plate-history-dialog')).some(n=>n.textContent.includes('premi ▶ nei controlli del video')));
});

test('invalid seeking and media failures are visible rather than silently ignored',async()=>{
 const s=playbackSetup();await s.open();await s.button().onclick();const player=s.player();player.duration=NaN;await player.onloadedmetadata();
 assert.ok(!Number.isNaN(player.currentTime));assert.ok(walk(s.nodes.get('plate-history-dialog')).some(n=>n.textContent.includes('Posizione del passaggio non disponibile')));
 player.onerror();assert.ok(walk(s.nodes.get('plate-history-dialog')).some(n=>n.textContent.includes('Riproduzione video non riuscita')));
});

test('revocation while resolving a local video does not load stale media',async()=>{
 const s=playbackSetup(true);await s.open();const work=s.button().onclick();s.revoke();s.finish();await work;
 assert.equal(s.nodes.get('plate-history-dialog').open,false);assert.equal(s.player().src,undefined);assert.ok(!s.requests.some(r=>r.url==='/api/ip-event-media'));
});
