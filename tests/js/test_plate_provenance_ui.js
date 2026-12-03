/* Offline DOM regressions: synthetic plate data, no camera or SDK. */
'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
const walk=node=>[node,...(node.children||[]).flatMap(walk)],flush=()=>new Promise(resolve=>setImmediate(resolve));
function setup({admin=true,reply}={}){
 const nodes=new Map(),requests=[],listeners=new Map(),timers=[];let now=100000;
 class Element{
  constructor(tag='div'){this.tagName=tag.toUpperCase();this.children=[];this.dataset={};this.style={};this.hidden=false;this.open=false;this.value='';this.textContent='';this.attributes={};this.listeners=new Map();this.fields=new Map();this.elements={namedItem:name=>{if(!this.fields.has(name))this.fields.set(name,new Element());return this.fields.get(name);}};}
  set id(value){this._id=value;nodes.set(value,this);}get id(){return this._id||'';}
  append(...items){for(const item of items){this.children.push(item);item.parentNode=this;}}before(...items){if(!this.parentNode)return;const parent=this.parentNode,index=parent.children.indexOf(this);parent.children.splice(index,0,...items);for(const item of items)item.parentNode=parent;}replaceChildren(...items){this.children=[];this.append(...items);}setAttribute(name,value){this.attributes[name]=value;}removeAttribute(name){delete this.attributes[name];delete this[name];}addEventListener(name,fn){this.listeners.set(name,fn);}pause(){}load(){}play(){return Promise.resolve();}showModal(){this.open=true;}close(){this.open=false;this.listeners.get('close')?.();}reportValidity(){return !this.required||!!this.value;}remove(){}querySelector(){return new Element();}querySelectorAll(){return [];}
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

test('group badge states latest reading source and ignores the older video preview source',async()=>{
 const s=setup();s.latest.reading_origins=['sd'];s.latest.preview.reading_origins=['continuous'];s.latest.video_origin='continuous';await s.open();
 const all=walk(s.nodes.get('plate-history-list')),source=all.find(n=>n.className==='plate-provenance');
 assert.ok(walk(source).some(n=>n.textContent==='Fonte ultima lettura: '));
 assert.deepEqual(walk(source).filter(n=>n.className==='plate-origin-badge').map(n=>n.textContent),['MicroSD']);
 assert.ok(!walk(source).some(n=>n.textContent.includes('Origine filmato')));assert.deepEqual(all.filter(n=>n.tagName==='IMG').map(n=>n.src),['/latest-crop','/latest-frame']);
});

test('detail separates SD recognition from the overlapping continuous recording',async()=>{
 const s=setup({reply:(url,body,history)=>url.startsWith('/api/plate-events')?{...history(),mode:'passages'}:undefined});
 s.latest.reading_origins=['sd'];s.latest.video_origin='continuous';s.latest.video=true;await s.open();const all=walk(s.nodes.get('plate-history-list'));
 assert.ok(all.some(n=>n.textContent==='Origine lettura: '));assert.ok(all.some(n=>n.className==='plate-origin-badge'&&n.textContent==='MicroSD'));
 assert.ok(all.some(n=>n.className==='plate-video-origin'&&n.textContent==='Origine filmato: Registrazione continua'));
 assert.ok(all.some(n=>n.textContent==='▶ Guarda video'));assert.ok(!s.requests.some(r=>r.url==='/api/ip-event-media'));
});

test('live frame and legacy unknown are explicit rather than inferred from the video',async()=>{
 for(const [origins,label] of [[['live'],'Diretta (solo fotogramma)'],[undefined,'Fonte non disponibile']]){
  const s=setup({reply:(url,body,history)=>url.startsWith('/api/plate-events')?{...history(),mode:'passages'}:undefined});s.latest.reading_origins=origins;s.latest.video_origin='sd';await s.open();const all=walk(s.nodes.get('plate-history-list'));
  assert.ok(all.some(n=>n.className==='plate-origin-badge'&&n.textContent===label));assert.ok(all.some(n=>n.textContent==='Origine filmato: MicroSD'));
  s.revoke();assert.equal(s.nodes.get('plate-history-dialog').open,false);
 }
});

test('format-decoded reading shows the original OCR text and asks for visual check',async()=>{
 const passages=(url,body,history)=>url.startsWith('/api/plate-events')?{...history(),mode:'passages'}:undefined;
 const s=setup({reply:passages});s.latest.format_decoded={ocr_text:'AB123C0',ocr_confidence:.6,policy:'it_standard'};await s.open();
 assert.ok(walk(s.nodes.get('plate-history-list')).some(n=>n.textContent==='Decodificata col formato AA123AA · lettura OCR AB123C0 · verificare sul ritaglio.'));
 const plain=setup({reply:passages});plain.latest.format_decoded=null;await plain.open();
 assert.ok(!walk(plain.nodes.get('plate-history-list')).some(n=>String(n.textContent).startsWith('Decodificata col formato')));
});
