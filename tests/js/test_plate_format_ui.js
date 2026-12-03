/* Synthetic DOM regression tests for plate-format selection. */
'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');

function setup(config){
 const nodes=new Map(),requests=[],intervals=[];
 class Element{
  constructor(){this.children=[];this.dataset={};this.style={};this.hidden=false;this.open=false;this.value='';this.textContent='';this.listeners=new Map();this.fields=new Map();this.attributes={};this.elements={namedItem:name=>{if(!this.fields.has(name))this.fields.set(name,new Element());return this.fields.get(name);}};}
  set id(value){this._id=value;nodes.set(value,this);}get id(){return this._id||'';}
  append(...items){this.children.push(...items);}before(){}replaceChildren(...items){this.children=items;}setAttribute(name,value){this.attributes[name]=value;}removeAttribute(name){delete this.attributes[name];}addEventListener(name,fn){this.listeners.set(name,fn);}pause(){}load(){}play(){return Promise.resolve();}showModal(){this.open=true;}close(){this.open=false;this.listeners.get('close')?.();}reportValidity(){return true;}remove(){}
  querySelector(){return this.elements.namedItem('submit');}querySelectorAll(){return [];}
 }
 const document={body:new Element(),createElement:()=>new Element(),createTextNode:text=>({textContent:text}),getElementById:id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},addEventListener(){},querySelectorAll:()=>[]};
 const clone=value=>JSON.parse(JSON.stringify(value));let current=clone(config);
 const cameras=[{name:'cam-ip-first-1',label:'First fixture',sd_events:true},{name:'cam-ip-second-1',label:'Second fixture',sd_events:true}];
 const response=()=>({config:clone(current),cameras,installed:true,status:{message:'Fixture live',analysed:42},backfill:{phase:'completed',message:'Fixture complete',files:17,frames:1020,errors:0}});
 const context={navigator:{platform:'Win32'},window:{},document,AbortSignal,setInterval:fn=>{intervals.push(fn);return intervals.length;},clearInterval(){},setTimeout,confirm:()=>false,
  fetch:async(url,options)=>{const body=options?.body?JSON.parse(options.body):null;requests.push({url,body});if(url==='/api/plate-config'&&body)current=clone(body);return {ok:true,status:200,json:async()=>response()};}};
 vm.createContext(context);vm.runInContext(fs.readFileSync(path.join(__dirname,'..','..','site/events.js'),'utf8'),context);
 return {nodes,requests,intervals,open:()=>nodes.get('plate-config-open').onclick(),
  submit:()=>nodes.get('plate-config-form').onsubmit({preventDefault(){}}),
  format:()=>nodes.get('plate-format'),help:()=>nodes.get('plate-format-help'),
  setServerConfig:value=>{current=clone(value);},
  numeric:index=>nodes.get('plate-config-form').children[0].children[index].children[0]};
}
const base=()=>({interval:2,confidence:.85,confirmations:3,retention_days:14,cameras:{
 'cam-ip-first-1':{enabled:true,roi:[0,.1,1,.9],record_video:false,postprocess_motion:true},
 'cam-ip-second-1':{enabled:false,roi:[0,0,1,1],record_video:true,postprocess_motion:false}}});

test('legacy configuration selects the compatible international policy',async()=>{
 const s=setup(base());await s.open();
 assert.equal(s.format().value,'international');
 assert.deepEqual(s.format().children.map(option=>option.value),['international','it_standard']);
});

test('stored Italian car policy loads and its scope is explained plainly',async()=>{
 const s=setup({...base(),plate_format:'it_standard'});await s.open();
 assert.equal(s.format().value,'it_standard');
 assert.match(s.format().children[1].textContent,/Auto italiane standard/);
 assert.match(s.help().textContent,/moto, targhe storiche o estere/);
 assert.match(s.help().textContent,/non corregge caratteri incerti/);
 assert.ok(!('innerHTML' in s.help()));
});

test('saving format sends a string and preserves thresholds ROI and recording choices',async()=>{
 const config=base(),s=setup(config);await s.open();s.format().value='it_standard';await s.submit();
 const request=s.requests.find(request=>request.body);assert.equal(request.url,'/api/plate-config');
 assert.equal(request.body.plate_format,'it_standard');assert.equal(typeof request.body.plate_format,'string');
 for(const key of ['interval','confidence','confirmations','retention_days'])assert.equal(request.body[key],config[key]);
 assert.deepEqual(request.body.cameras,config.cameras);
});

test('switching back to international is an explicit saved choice',async()=>{
 const s=setup({...base(),plate_format:'it_standard'});await s.open();s.format().value='international';await s.submit();
 assert.equal(s.requests.find(request=>request.body).body.plate_format,'international');
 assert.equal(s.format().value,'international');
});

test('background state polling never overwrites an unsaved format choice',async()=>{
 const config={...base(),plate_format:'international'},s=setup(config);await s.open();s.format().value='it_standard';
 s.setServerConfig(config);await s.intervals[0]();
 assert.equal(s.format().value,'it_standard');
 assert.equal(s.requests.some(request=>request.body),false);
});

test('the selector does not displace the existing four numeric settings',async()=>{
 const config={...base(),plate_format:'it_standard'},s=setup(config);await s.open();
 for(const [index,key] of ['interval','confidence','confirmations','retention_days'].entries())assert.equal(s.numeric(index).value,config[key]);
 s.numeric(0).value='4';await s.submit();
 assert.equal(s.requests.find(request=>request.body).body.interval,4);
 assert.equal(s.requests.find(request=>request.body).body.plate_format,'it_standard');
});
