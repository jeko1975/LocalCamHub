/* Archive quota UI regressions; synthetic DOM and responses, no network. */
'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');

function setup(config){
 const nodes=new Map(),requests=[],intervals=[];
 class Element{
  constructor(){this.children=[];this.dataset={};this.style={};this.hidden=false;this.open=false;this.value='';this.textContent='';this.listeners=new Map();this.fields=new Map();this.elements={namedItem:name=>{if(!this.fields.has(name))this.fields.set(name,new Element());return this.fields.get(name);}};}
  set id(value){this._id=value;nodes.set(value,this);}get id(){return this._id||'';}
  append(...items){this.children.push(...items);}before(){}replaceChildren(...items){this.children=items;}setAttribute(){}removeAttribute(){}addEventListener(name,fn){this.listeners.set(name,fn);}pause(){}load(){}play(){return Promise.resolve();}showModal(){this.open=true;}close(){this.open=false;this.listeners.get('close')?.();}reportValidity(){return true;}remove(){}
  querySelector(){return this.elements.namedItem('submit');}
  querySelectorAll(selector){
   if(this!==nodes.get('archive-form'))return [];
   const source=selector.includes('live_camera')?nodes.get('live-recording-cameras'):nodes.get('archive-days');
   const inputs=(source?.children||[]).flatMap(label=>label.children).filter(node=>node?.name);
   return selector.includes(':checked')?inputs.filter(node=>node.checked):inputs;
  }
 }
 const document={body:new Element(),createElement:()=>new Element(),createTextNode:text=>({textContent:text}),getElementById:id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},addEventListener(){},querySelectorAll:()=>[]};
 const clone=value=>JSON.parse(JSON.stringify(value));
 let current=clone(config);
 const cameras=[{name:'cam-ip-first-1',label:'First fixture'},{name:'cam-ip-second-1',label:'Second fixture'}];
 function response(){return {config:clone(current),cameras,live:{items:[]},status:{message:'Fixture archive',downloaded:0,errors:0}};}
 const context={navigator:{platform:'Win32'},window:{},document,AbortSignal,setInterval:fn=>{intervals.push(fn);return intervals.length;},clearInterval(){},setTimeout,confirm:()=>false,
  fetch:async(url,options)=>{const body=options?.body?JSON.parse(options.body):null;requests.push({url,body});if(url==='/api/archive'&&body)current={...current,...body};return {ok:true,status:200,json:async()=>url==='/api/video-network'?{saved:{port:9443},https_restart_required:false}:response()};}};
 vm.createContext(context);vm.runInContext(fs.readFileSync(path.join(__dirname,'..','..','site/events.js'),'utf8'),context);
 const form=nodes.get('archive-form');
 return {nodes,requests,form,field:name=>form.elements.namedItem(name),intervals,
  open:()=>nodes.get('archive-config-open').onclick(),submit:()=>form.onsubmit({preventDefault(){}}),
  cameraInputs:()=>nodes.get('live-recording-cameras').children.flatMap(label=>label.children).filter(node=>node?.name==='live_camera')};
}
const legacy=()=>({directory:'C:\\fixture-archive',max_gb:37,initial_days:3,times:['09:00','17:00'],weekdays:[0,2,4],enabled:false,live_enabled:true,live_format:'mkv',live_cameras:['cam-ip-first-1']});

test('legacy responses initialize continuous quota from the existing quota',async()=>{
 const s=setup(legacy());await s.open();
 assert.equal(Number(s.field('max_gb').value),37);assert.equal(Number(s.field('live_max_gb').value),37);
 assert.equal(s.cameraInputs().find(input=>input.value==='cam-ip-first-1').checked,true);
 assert.equal(s.cameraInputs().find(input=>input.value==='cam-ip-second-1').checked,false);
});

test('separate server quotas render independently and submit both without losing schedule or cameras',async()=>{
 const s=setup({...legacy(),max_gb:50,live_max_gb:80});await s.open();
 assert.equal(Number(s.field('max_gb').value),50);assert.equal(Number(s.field('live_max_gb').value),80);
 s.field('max_gb').value='60';s.field('live_max_gb').value='50';
 await s.submit();
 const body=s.requests.find(request=>request.url==='/api/archive'&&request.body).body;
 assert.equal(body.max_gb,60);assert.equal(body.live_max_gb,50);
 assert.deepEqual(body.live_cameras,['cam-ip-first-1']);assert.deepEqual(body.weekdays,[0,2,4]);
 assert.deepEqual(body.times,['09:00','17:00']);assert.equal(body.live_format,'mkv');assert.equal(body.live_enabled,true);
 assert.equal(body.enabled,false);assert.equal(body.directory,legacy().directory);assert.equal(body.initial_days,3);
 assert.equal(Number(s.field('max_gb').value),60);assert.equal(Number(s.field('live_max_gb').value),50);
});

test('editing a legacy continuous quota preserves explicit camera changes',async()=>{
 const s=setup(legacy());await s.open();s.field('live_max_gb').value='50';
 for(const input of s.cameraInputs())input.checked=input.value==='cam-ip-second-1';
 await s.submit();const body=s.requests.find(request=>request.body).body;
 assert.equal(body.max_gb,37);assert.equal(body.live_max_gb,50);assert.deepEqual(body.live_cameras,['cam-ip-second-1']);
});

test('status polling does not reset unsaved quota edits or camera selection',async()=>{
 const s=setup({...legacy(),live_max_gb:50});await s.open();
 s.field('max_gb').value='25';s.field('live_max_gb').value='75';
 s.cameraInputs()[1].checked=true;await s.intervals[0]();
 assert.equal(s.field('max_gb').value,'25');assert.equal(s.field('live_max_gb').value,'75');assert.equal(s.cameraInputs()[1].checked,true);
 assert.ok(!s.requests.some(request=>request.body));
});

test('archive markup exposes distinct constrained quotas and protects crop retention wording',()=>{
 const html=fs.readFileSync(path.join(__dirname,'..','..','site/video.html'),'utf8');
 assert.match(html,/Video da microSD: spazio massimo \(GB\)<input name="max_gb"[^>]*min="1"[^>]*max="100000"[^>]*value="50"/);
 assert.match(html,/Registrazione continua: spazio massimo \(GB\)<input name="live_max_gb"[^>]*min="1"[^>]*max="100000"[^>]*value="50"/);
 assert.match(html,/rotazione per spazio non li elimina/);assert.doesNotMatch(html,/vengono eliminati prima i video e i ritagli/);
});
