/* Offline capability regressions; no camera, SDK or network. */
'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
function setup(file,reply){
 const nodes=new Map(),all=[],requests=[];
 class Element{
  constructor(){this.children=[];this.dataset={};this.style={};this.hidden=false;this.open=false;this.value='';this.textContent='';this.listeners=new Map();this.elements={namedItem:()=>new Element()};all.push(this);}
  set id(value){this._id=value;nodes.set(value,this);}get id(){return this._id||'';}
  append(...items){this.children.push(...items);}before(){}replaceChildren(...items){this.children=items;}setAttribute(){}removeAttribute(){}querySelector(){return new Element();}querySelectorAll(){return [];}addEventListener(name,fn){this.listeners.set(name,fn);}pause(){}load(){}play(){return Promise.resolve();}showModal(){this.open=true;}close(){this.open=false;this.listeners.get('close')?.();}reportValidity(){return true;}remove(){}click(){}
 }
 const document={body:new Element(),createElement:()=>new Element(),createTextNode:text=>({textContent:text}),getElementById:id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},addEventListener(){},querySelectorAll:()=>[]};
 const sdOption=new Element();sdOption.value='sd';const select=document.getElementById('recording-source');select.value='sd';select.querySelectorAll=()=>[sdOption];
 const context={navigator:{platform:'Win32'},window:{},document,AbortSignal,setInterval:()=>1,clearInterval(){},setTimeout,confirm:()=>false,fetch:async(url,options)=>{const body=options?.body?JSON.parse(options.body):null;requests.push({url,body});const data=reply?reply(url,body):{state:'ready',result:{items:[],pan_tilt:false,zoom:false,preset_supported:false,home:false,presets:[],groups:[],lenses:1,unavailable:[]}};return {ok:!data.__status,status:data.__status||200,text:async()=>'Unavailable',json:async()=>data};}};
 vm.createContext(context);vm.runInContext(fs.readFileSync(path.join(__dirname,'..','..','site',file),'utf8'),context);
 return {nodes,all,requests,sdOption,select,events:context.window.ngEvents||context.window.lchEvents,controls:context.window.ngCameraControls||context.window.lchCameraControls};
}
const entry=(capabilities)=>({kind:'ip',camera_id:'fixture',name:'cam-ip-fixture-1',label:'Fixture',permissions:{configure:true,ptz:true,recordings:true},capabilities});
const descendants=node=>[node,...(node.children||[]).flatMap(descendants)];
const flush=()=>new Promise(resolve=>setImmediate(resolve));
test('unsupported SD selects server archive and blocks a forced SD filter',async()=>{
 const s=setup('events.js');s.events.update(true,[entry({sd_events:false})]);await s.events.open('fixture','Fixture');await flush();
 assert.equal(s.sdOption.disabled,true);assert.equal(s.select.value,'server');assert.ok(s.requests.some(r=>r.url.includes('source=server')));assert.ok(!s.requests.some(r=>r.url.includes('source=sd')));
 s.select.value='sd';await s.select.onchange();await flush();assert.equal(s.select.value,'server');assert.ok(!s.requests.some(r=>r.url.includes('source=sd')));assert.ok(s.all.some(n=>n.textContent.includes('Lettura microSD non disponibile')));
});
test('legacy cameras keep SD and switching away from unsupported cameras re-enables it',async()=>{
 const s=setup('events.js');s.events.update(true,[entry({sd_events:false}),{...entry(),camera_id:'legacy'}]);await s.events.open('fixture','Fixture');await flush();await s.events.open('legacy','Legacy');await flush();
 assert.equal(s.sdOption.disabled,false);s.select.value='sd';await s.select.onchange();await flush();assert.ok(s.requests.some(r=>r.url.includes('/legacy?')&&r.url.includes('source=sd')));
});
test('unsupported internal settings never submit read/save; PTZ still requires actual ONVIF info',async()=>{
 const s=setup('controls.js');s.controls.update(true);await s.controls.open(entry({internal_settings:false,onvif_ptz:'detect'}));
 assert.deepEqual(s.requests.map(r=>r.body.action),['ptz_info']);assert.equal(s.nodes.get('device-pad').hidden,true);assert.equal(s.nodes.get('device-presets').hidden,true);assert.match(s.nodes.get('device-access').textContent,/Impostazioni interne non disponibili/);assert.equal(s.nodes.get('device-access').hidden,false);
 await s.nodes.get('device-refresh').onclick();await flush();assert.ok(s.requests.every(r=>r.body.action==='ptz_info'));
});
test('explicitly unavailable PTZ and settings send no device requests',async()=>{
 const s=setup('controls.js');s.controls.update(true);await s.controls.open(entry({internal_settings:false,onvif_ptz:false}));assert.equal(s.requests.length,0);assert.equal(s.nodes.get('device-ptz').hidden,true);assert.match(s.nodes.get('device-message').textContent,/non disponibili/);
});
test('legacy controls still read internal settings and probe movement',async()=>{
 const s=setup('controls.js');s.controls.update(true);await s.controls.open(entry());assert.deepEqual(s.requests.map(r=>r.body.action),['read','ptz_info']);
});

test('plate-history capability disables unavailable SD fallback while preserving archived playback',async()=>{
 const s=setup('events.js',url=>url.startsWith('/api/plate-events?')?{items:[{id:'a',camera:'fixture',plate:'FIXTURE',label:'Fixture',time:'2026-01-01T12:00:00Z',confidence:.9,video:false},{id:'b',camera:'fixture',plate:'FIXTURE',label:'Fixture',time:'2026-01-01T12:00:00Z',confidence:.9,video:true}],cameras:[{id:'fixture',label:'Fixture',sd_events:false}],next_offset:null}:{state:'ready',result:{items:[]}});
 s.events.update(false,[{...entry(),permissions:{plates:true}}]);s.nodes.get('plate-history-open').onclick();await flush();await flush();
 assert.equal(s.all.find(n=>n.textContent==='Video non disponibile sul server').disabled,true);assert.equal(s.all.find(n=>n.textContent==='▶ Guarda video').disabled,false);
});
test('movement buttons become available only after a positive actual ONVIF response',async()=>{
 const s=setup('controls.js',()=>({state:'ready',result:{pan_tilt:true,zoom:false,preset_supported:false,home:false,presets:[]}}));s.controls.update(true);await s.controls.open(entry({internal_settings:false,onvif_ptz:'detect'}));assert.deepEqual(s.requests.map(r=>r.body.action),['ptz_info']);assert.equal(s.nodes.get('device-pad').hidden,false);
});

test('an expired server video cannot fall back to unsupported SD after a 404',async()=>{
 const s=setup('events.js',url=>url==='/api/plate-events/a/video'?{__status:404}:{items:[{id:'a',camera:'fixture',plate:'FIXTURE',label:'Fixture',time:'2026-01-01T12:00:00Z',confidence:.9,video:true}],cameras:[{id:'fixture',label:'Fixture',sd_events:false}],next_offset:null});
 s.events.update(false,[{...entry(),permissions:{plates:true}}]);s.nodes.get('plate-history-open').onclick();await flush();await flush();await s.all.find(n=>n.textContent==='▶ Guarda video').onclick();
 assert.ok(s.requests.some(r=>r.url==='/api/plate-events/a/video'));assert.ok(!s.requests.some(r=>r.url.startsWith('/api/ip-events/')));assert.ok(s.all.some(n=>n.textContent.includes('La lettura microSD non è disponibile')));
});

test('plate list keeps the original image beside a labelled OCR reconstruction and video',async()=>{
 const items=[{id:'graphic',camera:'fixture',plate:'AB123CD',label:'Fixture',time:'2026-01-01T12:00:00Z',confidence:.9,video:true,snapshot:'/api/plate-events/graphic/snapshot'},{id:'missing',camera:'fixture',plate:'XY987ZT',label:'Fixture',time:'2026-01-01T12:00:00Z',confidence:.9,video:false}];
 const s=setup('events.js',()=>({items,cameras:[{id:'fixture',label:'Fixture',sd_events:false}],next_offset:null}));
 s.events.update(false,[{...entry(),permissions:{plates:true}}]);s.nodes.get('plate-history-open').onclick();await flush();await flush();
 const image=s.all.find(n=>n.src===items[0].snapshot),graphic=s.all.find(n=>n.className==='plate-reconstruction'),row=s.all.find(n=>n.className==='plate-passage-row'&&descendants(n).includes(image));
 assert.ok(image);assert.ok(row.children.some(n=>n.children?.includes(graphic)));assert.ok(graphic.children.some(n=>n.textContent==='Ricostruzione OCR'));
 assert.deepEqual(s.all.filter(n=>n.className==='plate-characters').map(n=>n.textContent),['AB123CD','XY987ZT']);
 assert.equal(s.all.find(n=>n.textContent==='▶ Guarda video').disabled,false);assert.ok(s.all.some(n=>n.textContent==='Immagine non disponibile o rimossa dall’archivio'));
 assert.match(image.alt,/AB123CD/);assert.equal(image.loading,'lazy');
});

test('plate reconstruction preserves supplied OCR characters as text',async()=>{
 const text='<img src=x onerror=alert(1)>';
 const s=setup('events.js',()=>({items:[{id:'text',camera:'fixture',plate:text,label:'Fixture',time:'2026-01-01T12:00:00Z',confidence:.9}],cameras:[],next_offset:null}));
 s.events.update(false,[{...entry(),permissions:{plates:true}}]);s.nodes.get('plate-history-open').onclick();await flush();await flush();
 const characters=s.all.find(n=>n.className==='plate-characters');assert.equal(characters.textContent,text);assert.equal(characters.innerHTML,undefined);
});

test('grouped plates keep the latest passage image separate from the stored video and open every camera passage newest first',async()=>{
 const base={id:'a'.repeat(32),camera:'fixture',plate:'AB123CD',label:'Fixture',time:'2026-10-25T10:00:00Z',confidence:.9,video:false,passages:3,snapshot:'/latest-passage',frame:'/latest-full-frame'};
 const preview={...base,id:'b'.repeat(32),time:'2026-10-24T10:00:00Z',video:true,snapshot:'/api/plate-events/'+('b'.repeat(32))+'/snapshot'};
 const groups={mode:'groups',items:[{...base,preview}],cameras:[{id:'fixture',label:'Fixture'}],next_offset:100};
 const s=setup('events.js',url=>url.includes('passages=')?{mode:'passages',plate:base.plate,items:[{...base,video:true},{...preview,camera:'other',label:'Other fixture'}],cameras:groups.cameras,next_offset:null}:groups);
 s.events.update(false,[{...entry(),permissions:{plates:true}}]);s.nodes.get('plate-history-open').onclick();await flush();await flush();
 const list=s.nodes.get('plate-history-list');assert.equal(list.children.length,1);assert.ok(descendants(list.children[0]).some(n=>n.src===base.snapshot));assert.ok(descendants(list.children[0]).some(n=>n.src===base.frame));assert.ok(!descendants(list.children[0]).some(n=>n.src===preview.snapshot));
 assert.ok(s.requests[0].url.includes('group=plate'));s.all.find(n=>n.textContent==='Carica altre targhe').onclick();await flush();await flush();assert.equal(list.children.length,1);
 list.children[0].children.find(n=>n.textContent==='Mostra tutti i passaggi').onclick();await flush();await flush();assert.equal(list.children.length,2);
 const detail=s.requests.find(r=>r.url.includes('passages='));assert.ok(detail.url.includes(base.id));assert.ok(!detail.url.includes(base.plate));assert.ok(!detail.url.includes('camera='));assert.ok(!detail.url.includes('start='));
 assert.ok(s.all.some(n=>n.textContent.includes('Other fixture')));const back=s.all.find(n=>n.textContent==='← Tutte le targhe');assert.equal(back.hidden,false);back.onclick();await flush();await flush();assert.equal(list.children.length,1);assert.equal(back.hidden,true);
});

test('a plate without retained video still shows its latest reading screenshot',async()=>{
 const s=setup('events.js',()=>({mode:'groups',items:[{id:'a'.repeat(32),camera:'fixture',plate:'AB123CD',label:'Fixture',time:'2026-10-25T10:00:00Z',passages:2,preview:null,snapshot:'/latest-photo'}],cameras:[],next_offset:null}));
 s.events.update(false,[{...entry(),permissions:{plates:true}}]);s.nodes.get('plate-history-open').onclick();await flush();await flush();
 assert.ok(s.all.some(n=>n.src==='/latest-photo'));assert.ok(s.all.some(n=>n.textContent.startsWith('Ultima lettura · video non presente nell’archivio')));assert.ok(!s.all.some(n=>n.textContent.startsWith('Video archiviato più recente')));assert.ok(s.all.some(n=>n.textContent==='Mostra tutti i passaggi'));
});

test('latest passage photo remains visible when an older video preview lacks its crop',async()=>{
 const base={id:'a'.repeat(32),camera:'fixture',plate:'AB123CD',label:'Fixture',time:'2026-10-25T10:00:00Z',passages:2,snapshot:'/different-passage-photo'};
 const preview={...base,id:'b'.repeat(32),time:'2026-10-24T10:00:00Z',video:true,snapshot:null};
 const s=setup('events.js',()=>({mode:'groups',items:[{...base,preview}],cameras:[],next_offset:null}));
 s.events.update(false,[{...entry(),permissions:{plates:true}}]);s.nodes.get('plate-history-open').onclick();await flush();await flush();
 assert.ok(s.all.some(n=>n.src==='/different-passage-photo'));assert.ok(s.all.some(n=>n.textContent.startsWith('Video archiviato più recente')));assert.ok(s.all.some(n=>n.textContent==='Fotogramma completo non disponibile per questa lettura'));
});

test('returning to the group list ignores a late passage response and revocation clears it',async()=>{
 let finish;const pending=new Promise(resolve=>finish=resolve),base={id:'a'.repeat(32),camera:'fixture',plate:'AB123CD',time:'2026-10-25T10:00:00Z',passages:2,preview:null};
 const s=setup('events.js',url=>url.includes('passages=')?pending:{mode:'groups',items:[base],cameras:[],next_offset:null});s.events.update(false,[{...entry(),permissions:{plates:true}}]);s.nodes.get('plate-history-open').onclick();await flush();await flush();
 s.all.find(n=>n.textContent==='Mostra tutti i passaggi').onclick();await flush();s.all.find(n=>n.textContent==='← Tutte le targhe').onclick();await flush();await flush();
 finish({mode:'passages',items:[base,{...base,id:'b'.repeat(32)}],cameras:[],next_offset:null});await flush();await flush();assert.equal(s.nodes.get('plate-history-list').children.length,1);
 s.events.update(false,[]);assert.equal(s.nodes.get('plate-history-dialog').open,false);assert.equal(s.nodes.get('plate-history-list').children.length,0);
});


test('partial plate search stays out of URLs and survives detail/back and pagination',async()=>{
 const row={id:'a'.repeat(32),camera:'fixture',plate:'AB123CD',time:'2026-10-25T10:00:00Z',passages:2,preview:null};
 const s=setup('events.js',url=>({mode:url.includes('passages=')?'passages':'groups',items:[row],cameras:[{id:'fixture',label:'Fixture'}],next_offset:100}));
 s.events.update(false,[{...entry(),permissions:{plates:true}}]);s.nodes.get('plate-history-open').onclick();await flush();await flush();
 const input=s.nodes.get('plate-history-query'),form=s.nodes.get('plate-history-search');assert.equal(form.hidden,false);input.value='123';form.onsubmit({preventDefault(){}});await flush();await flush();
 let request=s.requests.at(-1);assert.ok(request.url.startsWith('/api/plate-events/search?'));assert.equal(request.body.query,'123');assert.ok(!request.url.includes('123'));
 s.nodes.get('plate-history-list').children[0].children.find(n=>n.textContent==='Mostra tutti i passaggi').onclick();await flush();await flush();assert.equal(form.hidden,true);assert.equal(s.requests.at(-1).body,null);
 s.all.find(n=>n.textContent==='← Tutte le targhe').onclick();await flush();await flush();assert.equal(input.value,'123');assert.equal(s.requests.at(-1).body.query,'123');
 s.all.find(n=>n.textContent==='Azzera ricerca').onclick();await flush();await flush();assert.equal(input.value,'');assert.ok(!s.requests.at(-1).url.includes('/search'));
 input.value='AB';form.onsubmit({preventDefault(){}});await flush();s.events.update(false,[]);assert.equal(input.value,'');
});

test('corrected passages retain an explicit original OCR reading',async()=>{
 const s=setup('events.js',()=>({mode:'passages',items:[{id:'a',camera:'fixture',plate:'AB123CW',ocr_plate:'AB123CV',label:'Fixture',time:'2026-10-25T10:00:00Z',confidence:.9}],cameras:[],next_offset:null}));
 s.events.update(false,[{...entry(),permissions:{plates:true}}]);s.nodes.get('plate-history-open').onclick();await flush();await flush();assert.ok(s.all.some(n=>n.textContent==='Lettura OCR originale: AB123CV'));
});


test('the same stored video stays unique across repeated frames and refreshed pages',async()=>{
 const video={id:'a',camera:'fixture',plate:'AB123CD',label:'Fixture',time:'2026-10-25T10:00:00Z',confidence:.9,video:true,video_key:'v'.repeat(64),reading_count:12,first_reading:'2026-10-25T09:59:00Z',last_reading:'2026-10-25T10:00:00Z'};
 const s=setup('events.js',url=>({mode:'passages',items:[video,{...video,id:'b'}],cameras:[],next_offset:100}));s.events.update(false,[{...entry(),permissions:{plates:true}}]);s.nodes.get('plate-history-open').onclick();await flush();await flush();assert.equal(s.nodes.get('plate-history-list').children.length,1);assert.ok(s.all.some(n=>n.textContent.includes('12 letture nello stesso video')));
 s.all.find(n=>n.textContent==='Carica altre targhe').onclick();await flush();await flush();assert.equal(s.nodes.get('plate-history-list').children.length,1);
});

test('temporal associations are visibly marked as automatic and uncertain',async()=>{
 const s=setup('events.js',()=>({mode:'groups',items:[{id:'a',camera:'fixture',plate:'AB123CD',label:'Fixture',time:'2026-10-25T10:00:00Z',passages:2,preview:null,temporal_passages:1}],cameras:[],next_offset:null}));s.events.update(false,[{...entry(),permissions:{plates:true}}]);s.nodes.get('plate-history-open').onclick();await flush();await flush();assert.ok(s.all.some(n=>n.textContent==='Include collegamenti temporali automatici da verificare'));
});
