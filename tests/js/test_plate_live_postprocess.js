/* Synthetic DOM tests for motion-triggered post-OCR configuration. */
'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');

function setup(config,postprocess){
 const nodes=new Map(),requests=[],intervals=[];
 class Element{
  constructor(){this.children=[];this.dataset={};this.style={};this.hidden=false;this.open=false;this.value='';this.textContent='';this.listeners=new Map();this.fields=new Map();this.attributes={};this.elements={namedItem:name=>{if(!this.fields.has(name))this.fields.set(name,new Element());return this.fields.get(name);}};}
  set id(value){this._id=value;nodes.set(value,this);}get id(){return this._id||'';}
  append(...items){this.children.push(...items);}before(){}replaceChildren(...items){this.children=items;}setAttribute(name,value){this.attributes[name]=value;}removeAttribute(name){delete this.attributes[name];}addEventListener(name,fn){this.listeners.set(name,fn);}pause(){}load(){}play(){return Promise.resolve();}showModal(){this.open=true;}close(){this.open=false;this.listeners.get('close')?.();}reportValidity(){return true;}remove(){}
  querySelector(){return this.elements.namedItem('submit');}querySelectorAll(){return [];}
 }
 const document={body:new Element(),createElement:()=>new Element(),createTextNode:text=>({textContent:text}),getElementById:id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},addEventListener(){},querySelectorAll:()=>[]};
 const clone=value=>JSON.parse(JSON.stringify(value));let current=clone(config),post=postprocess===undefined?undefined:clone(postprocess);
 const cameras=[{name:'cam-ip-first-1',label:'First fixture',sd_events:true},{name:'cam-ip-second-1',label:'<img onerror=fixture>',sd_events:true}];
 const backfill={phase:'completed',message:'Fixture complete',files:17,frames:1020,errors:2};
 const response=()=>({config:clone(current),cameras,installed:true,status:{message:'Fixture live',analysed:42},backfill:clone(backfill),...(post===undefined?{}:{postprocess:clone(post)})});
 const context={navigator:{platform:'Win32'},window:{},document,AbortSignal,setInterval:fn=>{intervals.push(fn);return intervals.length;},clearInterval(){},setTimeout,confirm:()=>false,
  fetch:async(url,options)=>{const body=options?.body?JSON.parse(options.body):null;requests.push({url,body});if(url==='/api/plate-config'&&body)current=clone(body);return {ok:true,status:200,json:async()=>response()};}};
 vm.createContext(context);vm.runInContext(fs.readFileSync(path.join(__dirname,'..','..','site/events.js'),'utf8'),context);
 function controls(index){const row=nodes.get('plate-config-choices').children[index];return {row,enabled:row.children[0].children[0],roi:row.children[1].children[0],video:row.children[2].children[0],postprocess:row.children[3].children[0]};}
 return {nodes,requests,intervals,controls,
  open:()=>nodes.get('plate-config-open').onclick(),submit:()=>nodes.get('plate-config-form').onsubmit({preventDefault(){}}),
  setPost:value=>{post=value===undefined?undefined:clone(value);},
  postStatus:()=>nodes.get('plate-postprocess-status'),help:()=>nodes.get('plate-postprocess-help'),
  option:index=>nodes.get('plate-config-form').children[0].children[index].children[0]};
}
const base=()=>({interval:1,confidence:.8,confirmations:2,retention_days:14,cameras:{
 'cam-ip-first-1':{enabled:true,roi:[0,.1,1,.9],record_video:false},
 'cam-ip-second-1':{enabled:false,roi:[0,0,1,1],record_video:true}}});

test('legacy configurations default post-OCR off without changing recording choices',async()=>{
 const s=setup(base());await s.open();
 assert.equal(s.controls(0).postprocess.checked,false);assert.equal(s.controls(1).postprocess.checked,false);
 assert.equal(s.controls(0).postprocess.disabled,false);assert.equal(s.controls(1).postprocess.disabled,true);
 assert.equal(s.controls(0).video.value,'existing');assert.equal(s.controls(1).video.value,'continuous');
 assert.equal(s.postStatus().hidden,true);
});

test('stored post-OCR choice loads independently and camera labels remain text',async()=>{
 const config=base();config.cameras['cam-ip-first-1'].postprocess_motion=true;
 const s=setup(config);await s.open();
 assert.equal(s.controls(0).postprocess.checked,true);assert.equal(s.controls(0).video.value,'existing');
 assert.equal(s.controls(1).row.children[0].children[1].textContent,' <img onerror=fixture>');
 assert.ok(!('innerHTML' in s.controls(1).row.children[0]));
});

test('saving the checkbox preserves ROI, thresholds, retention and recording selections',async()=>{
 const config=base(),s=setup(config);await s.open();s.controls(0).postprocess.checked=true;await s.submit();
 const request=s.requests.find(request=>request.body);assert.equal(request.url,'/api/plate-config');
 assert.equal(request.body.cameras['cam-ip-first-1'].postprocess_motion,true);
 assert.equal(request.body.cameras['cam-ip-first-1'].record_video,false);
 assert.equal(request.body.cameras['cam-ip-second-1'].record_video,true);
 assert.equal(request.body.cameras['cam-ip-second-1'].postprocess_motion,false);
 assert.deepEqual(request.body.cameras['cam-ip-first-1'].roi,config.cameras['cam-ip-first-1'].roi);
 for(const key of ['interval','confidence','confirmations','retention_days'])assert.equal(request.body[key],config[key]);
});

test('disabling recognition disables its checkbox while retaining the saved choice',async()=>{
 const config=base();config.cameras['cam-ip-first-1'].postprocess_motion=true;
 const s=setup(config);await s.open();const first=s.controls(0);first.enabled.checked=false;first.enabled.onchange();
 assert.equal(first.postprocess.disabled,true);assert.equal(first.postprocess.checked,true);assert.equal(first.video.disabled,true);
 await s.submit();const row=s.requests.find(request=>request.body).body.cameras['cam-ip-first-1'];
 assert.equal(row.enabled,false);assert.equal(row.postprocess_motion,true);assert.equal(row.record_video,false);
 const restored=s.controls(0);restored.enabled.checked=true;restored.enabled.onchange();
 assert.equal(restored.postprocess.disabled,false);assert.equal(restored.postprocess.checked,true);
});

test('clearing post-OCR sends false and does not stop the separately selected recorder',async()=>{
 const config=base();config.cameras['cam-ip-second-1'].enabled=true;config.cameras['cam-ip-second-1'].postprocess_motion=true;
 const s=setup(config);await s.open();s.controls(1).postprocess.checked=false;await s.submit();
 const row=s.requests.find(request=>request.body).body.cameras['cam-ip-second-1'];
 assert.equal(row.postprocess_motion,false);assert.equal(row.record_video,true);assert.equal(row.enabled,true);
});

test('polling progress leaves unsaved selections and thresholds intact and keeps SD counters separate',async()=>{
 const s=setup(base());await s.open();s.controls(0).postprocess.checked=true;s.controls(0).roi.value='10, 20, 80, 90';s.option(1).value='.9';
 s.setPost({pending:3,active:true,files:5,frames:300,readings_saved:4,errors:1,skipped:2,message:'Fixture post-analysis'});
 await s.intervals[0]();
 assert.equal(s.controls(0).postprocess.checked,true);assert.equal(s.controls(0).roi.value,'10, 20, 80, 90');assert.equal(s.option(1).value,'.9');
 assert.ok(!s.requests.some(request=>request.body));assert.equal(s.postStatus().hidden,false);
 assert.match(s.postStatus().textContent,/analisi in corso/);assert.match(s.postStatus().textContent,/5 video analizzati/);assert.match(s.postStatus().textContent,/300 fotogrammi/);
 assert.match(s.postStatus().textContent,/4 letture salvate/);assert.match(s.postStatus().textContent,/3 in attesa/);assert.match(s.postStatus().textContent,/1 errori: video conservati/);assert.match(s.postStatus().textContent,/2 video non analizzati/);
 const messages=s.nodes.get('plate-config-form').children[1].children.filter(node=>node.textContent).map(node=>node.textContent).join(' ');
 assert.match(messages,/Storico: Fixture complete - 17 video, 1020 fotogrammi, 2 errori/);
});

test('postprocess status treats messages as text and bounds malformed counters',async()=>{
 const s=setup(base(),{pending:-1,active:false,files:'bad',frames:2.9,readings_saved:null,errors:0,skipped:0,message:'<img onerror=fixture>'});await s.open();
 assert.match(s.postStatus().textContent,/0 video analizzati/);assert.match(s.postStatus().textContent,/2 fotogrammi/);assert.match(s.postStatus().textContent,/0 in attesa/);
 assert.match(s.postStatus().textContent,/<img onerror=fixture>/);assert.ok(!('innerHTML' in s.postStatus()));
 assert.match(s.help().textContent,/nuovi segmenti/);assert.match(s.help().textContent,/questa scelta non la avvia/);assert.match(s.help().textContent,/stessa affidabilità/);assert.match(s.help().textContent,/protetto dalla rotazione/);
});

test('post-OCR status labels both recorded sources while retaining generic support for older servers',async()=>{
 const s=setup(base(),{files:5,frames:30,readings_saved:2,pending:1,active:true});await s.open();assert.match(s.postStatus().textContent,/Targhe dai video registrati/);assert.match(s.postStatus().textContent,/analisi in corso/);assert.doesNotMatch(s.postStatus().textContent,/video microSD|video registrazione continua|Targhe dai video con movimento/);
 s.controls(0).postprocess.checked=true;s.controls(0).roi.value='10, 20, 80, 90';s.setPost({files:5,sd_files:3,live_files:2,frames:30,readings_saved:2,pending:1,active:true,active_source:'sd'});await s.intervals[0]();assert.match(s.postStatus().textContent,/analisi microSD in corso/);assert.match(s.postStatus().textContent,/3 video microSD/);assert.match(s.postStatus().textContent,/2 video registrazione continua/);assert.equal(s.controls(0).postprocess.checked,true);assert.equal(s.controls(0).roi.value,'10, 20, 80, 90');assert.ok(!s.requests.some(request=>request.body));
});
test('active-source labels distinguish continuous video from unknown and inactive source values',async()=>{
 const s=setup(base());await s.open();for(const [source,expected] of [['live',/analisi registrazione continua in corso/],['unexpected',/analisi in corso/]]){s.setPost({active:true,active_source:source,files:0});await s.intervals[0]();assert.match(s.postStatus().textContent,expected);}s.setPost({active:false,active_source:'sd',files:0,sd_files:0,live_files:0});await s.intervals[0]();assert.doesNotMatch(s.postStatus().textContent,/in corso/);assert.match(s.postStatus().textContent,/0 video microSD/);assert.match(s.postStatus().textContent,/0 video registrazione continua/);
});
test('source-specific counters are bounded numbers and never interpret supplied markup',async()=>{
 const s=setup(base(),{active:true,active_source:'<img onerror=fixture>',sd_files:-3,live_files:2.9,files:2});await s.open();assert.match(s.postStatus().textContent,/0 video microSD/);assert.match(s.postStatus().textContent,/2 video registrazione continua/);assert.doesNotMatch(s.postStatus().textContent,/<img/);s.setPost({files:2,sd_files:'three',live_files:null});await s.intervals[0]();assert.doesNotMatch(s.postStatus().textContent,/video microSD|video registrazione continua/);
});
