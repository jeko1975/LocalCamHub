/* Synthetic DOM regressions for whole-segment motion optimization. No real media/network. */
'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');

function setup(config,live={items:[]}){
 const nodes=new Map(),requests=[],intervals=[];
 class Element{
  constructor(){this.children=[];this.dataset={};this.style={};this.hidden=false;this.open=false;this.value='';this.textContent='';this.listeners=new Map();this.fields=new Map();this.elements={namedItem:name=>{if(!this.fields.has(name))this.fields.set(name,new Element());return this.fields.get(name);}};}
  set id(value){this._id=value;nodes.set(value,this);}get id(){return this._id||'';}
  append(...items){this.children.push(...items);}before(){}replaceChildren(...items){this.children=items;}setAttribute(){}removeAttribute(){}addEventListener(name,fn){this.listeners.set(name,fn);}pause(){}load(){}play(){return Promise.resolve();}showModal(){this.open=true;}close(){this.open=false;this.listeners.get('close')?.();}reportValidity(){return true;}remove(){}
  querySelector(){return this.elements.namedItem('submit');}
  querySelectorAll(selector){
   if(this!==nodes.get('archive-form'))return [];
   const source=selector.includes('live_motion_camera')?nodes.get('live-motion-cameras'):selector.includes('live_camera')?nodes.get('live-recording-cameras'):nodes.get('archive-days');
   const inputs=(source?.children||[]).flatMap(label=>label.children).filter(node=>node?.name);
   return selector.includes(':checked')?inputs.filter(node=>node.checked):inputs;
  }
 }
 const document={body:new Element(),createElement:()=>new Element(),createTextNode:text=>({textContent:text}),getElementById:id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},addEventListener(){},querySelectorAll:()=>[]};
 const clone=value=>JSON.parse(JSON.stringify(value));let current=clone(config),liveState=clone(live);
 const cameras=[{name:'cam-ip-first-1',label:'First fixture'},{name:'cam-ip-second-1',label:'<img onerror=fixture>'}];
 const response=()=>({config:clone(current),cameras,live:clone(liveState),status:{message:'Fixture archive',downloaded:0,errors:0}});
 const context={navigator:{platform:'Win32'},window:{},document,AbortSignal,setInterval:fn=>{intervals.push(fn);return intervals.length;},clearInterval(){},setTimeout,confirm:()=>false,
  fetch:async(url,options)=>{const body=options?.body?JSON.parse(options.body):null;requests.push({url,body});if(url==='/api/archive'&&body)current={...current,...body};return {ok:true,status:200,json:async()=>url==='/api/video-network'?{saved:{port:9443},https_restart_required:false}:response()};}};
 vm.createContext(context);vm.runInContext(fs.readFileSync(path.join(__dirname,'..','..','site/events.js'),'utf8'),context);
 const form=nodes.get('archive-form');
 const inputs=id=>nodes.get(id).children.flatMap(label=>label.children).filter(node=>node?.name);
 return {nodes,requests,form,field:name=>form.elements.namedItem(name),intervals,
  open:()=>nodes.get('archive-config-open').onclick(),submit:()=>form.onsubmit({preventDefault(){}}),
  recordings:()=>inputs('live-recording-cameras'),motions:()=>inputs('live-motion-cameras'),setLive:value=>{liveState=clone(value);}};
}
const base=()=>({directory:'C:\\fixture-archive',max_gb:50,live_max_gb:50,initial_days:3,times:['09:00','17:00'],weekdays:[0,2,4],enabled:false,live_enabled:true,live_format:'mkv',live_cameras:['cam-ip-first-1']});

test('motion optimization stays off for every camera in legacy configuration',async()=>{
 const s=setup(base());await s.open();assert.ok(s.motions().every(input=>!input.checked));
 assert.equal(Number(s.field('live_motion_sensitivity').value),60);assert.equal(Number(s.field('live_motion_padding').value),15);
 assert.deepEqual(s.recordings().filter(input=>input.checked).map(input=>input.value),['cam-ip-first-1']);
});

test('motion and recorder selection load independently, with safe labels and configured thresholds',async()=>{
 const s=setup({...base(),live_motion_cameras:['cam-ip-second-1'],live_motion_sensitivity:73,live_motion_padding:30});await s.open();
 assert.deepEqual(s.motions().filter(input=>input.checked).map(input=>input.value),['cam-ip-second-1']);
 assert.deepEqual(s.recordings().filter(input=>input.checked).map(input=>input.value),['cam-ip-first-1']);
 assert.equal(s.field('live_motion_sensitivity').value,73);assert.equal(s.field('live_motion_padding').value,30);
 const label=s.nodes.get('live-motion-cameras').children[1];assert.equal(label.children[1].textContent,' <img onerror=fixture>');assert.ok(!('innerHTML' in label));
});

test('saving selected optimization cameras does not activate or replace recorder choices or SD schedule',async()=>{
 const config={...base(),live_enabled:false};const s=setup(config);await s.open();s.motions()[1].checked=true;
 s.field('live_motion_sensitivity').value='45';s.field('live_motion_padding').value='0';await s.submit();
 const body=s.requests.find(request=>request.body).body;
 assert.deepEqual(body.live_motion_cameras,['cam-ip-second-1']);assert.deepEqual(body.live_cameras,['cam-ip-first-1']);assert.equal(body.live_enabled,false);
 assert.equal(body.live_motion_sensitivity,45);assert.equal(body.live_motion_padding,0);assert.equal(body.live_max_gb,50);assert.equal(body.max_gb,50);
 assert.deepEqual(body.times,config.times);assert.deepEqual(body.weekdays,config.weekdays);assert.equal(body.enabled,false);assert.equal(body.live_format,'mkv');
});

test('clearing optimization retains recorder channels while sending an explicitly empty list',async()=>{
 const s=setup({...base(),live_motion_cameras:['cam-ip-first-1']});await s.open();s.motions()[0].checked=false;await s.submit();
 const body=s.requests.find(request=>request.body).body;assert.deepEqual(body.live_motion_cameras,[]);assert.deepEqual(body.live_cameras,['cam-ip-first-1']);
});

test('polling updates progress and error-retention notice without resetting unsaved configuration',async()=>{
 const s=setup(base());await s.open();s.motions()[1].checked=true;s.recordings()[1].checked=true;
 s.field('live_motion_sensitivity').value='90';s.field('live_motion_padding').value='120';s.field('live_max_gb').value='75';
 s.setLive({items:[],motion:{processed:11,kept:6,removed:5,errors:2,pending:3,message:'Analisi locale'}});await s.intervals.at(-1)();
 assert.equal(s.field('live_motion_sensitivity').value,'90');assert.equal(s.field('live_motion_padding').value,'120');assert.equal(s.field('live_max_gb').value,'75');
 assert.equal(s.motions()[1].checked,true);assert.equal(s.recordings()[1].checked,true);assert.ok(!s.requests.some(request=>request.body));
 const message=s.nodes.get('live-recording-status').children.map(node=>node.textContent).join(' ');
 assert.match(message,/11 segmenti analizzati/);assert.match(message,/5 eliminati/);assert.match(message,/3 in attesa/);assert.match(message,/2 analisi non riuscite: video conservati/);
});

test('markup defines bounded controls and makes whole-segment deletion and history protection explicit',()=>{
 const html=fs.readFileSync(path.join(__dirname,'..','..','site/video.html'),'utf8');
 assert.match(html,/name="live_motion_sensitivity"[^>]*min="1"[^>]*max="100"[^>]*value="60"/);
 assert.match(html,/name="live_motion_padding"[^>]*min="0"[^>]*max="120"[^>]*value="15"/);
 assert.match(html,/Elimina i segmenti interi/);assert.match(html,/incerte o non riuscite conservano il filmato/);assert.match(html,/Storico e screenshot targhe restano protetti/);assert.match(html,/non vengono analizzati retroattivamente/);
});
