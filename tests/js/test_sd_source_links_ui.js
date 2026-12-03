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

test('known SD source is passive until click and uses exact copied interval and lens',async()=>{
 const source={key:'f'.repeat(64),start:'2026-10-26T09:55:00Z',end:'2026-10-26T10:05:00Z',lens:'1'};
 const s=setup({reply:(url,body,history)=>url.startsWith('/api/plate-events')?{...history(),mode:'passages'}:url.startsWith('/api/ip-events/')?{state:'ready',result:{items:[{id:'other-lens',start:source.start,end:source.end,lens:'2'},{id:'original-sd',start:source.start,end:source.end,lens:'1'}]}}:url==='/api/ip-event-media'?{state:'ready',result:{url:'/synthetic-video'}}:undefined});
 s.latest.video=false;s.latest.sd_source=source;s.latest.video_key=source.key;await s.open();
 assert.ok(!s.requests.some(r=>r.url.startsWith('/api/ip-events/')||r.url==='/api/ip-event-media'));
 const controls=walk(s.nodes.get('plate-history-list'));assert.ok(controls.some(n=>n.textContent.includes('potrebbe averlo sovrascritto')));
 await controls.find(n=>n.tagName==='BUTTON'&&n.textContent==='▶ Video sulla microSD').onclick();
 const search=s.requests.find(r=>r.url.startsWith('/api/ip-events/'));const url=new URL(search.url,'https://fixture.invalid');
 assert.equal(url.pathname,'/api/ip-events/fixture');assert.equal(url.searchParams.get('start'),new Date(source.start).toISOString());assert.equal(url.searchParams.get('end'),new Date(source.end).toISOString());assert.equal(url.searchParams.get('plate'),'1');
 assert.equal(s.requests.find(r=>r.url==='/api/ip-event-media').body.id,'original-sd');
 assert.ok(!s.requests.some(r=>r.url.endsWith('/video')));
});

test('overwritten SD original is explicit and never launches a download for another lens',async()=>{
 const source={key:'f'.repeat(64),start:'2026-10-26T09:55:00Z',end:'2026-10-26T10:05:00Z',lens:'1'};
 const s=setup({reply:(url,body,history)=>url.startsWith('/api/plate-events')?{...history(),mode:'passages'}:url.startsWith('/api/ip-events/')?{state:'ready',result:{items:[{id:'wrong',start:source.start,end:source.end,lens:'2'}]}}:undefined});
 s.latest.video=false;s.latest.sd_source=source;await s.open();await walk(s.nodes.get('plate-history-list')).find(n=>n.textContent==='▶ Video sulla microSD').onclick();
 assert.ok(!s.requests.some(r=>r.url==='/api/ip-event-media'));assert.ok(walk(s.nodes.get('plate-history-dialog')).some(n=>/già sovrascritta/.test(n.textContent)));
});

test('legacy source-less readings retain the original time search without claiming a known file',async()=>{
 const s=setup({reply:(url,body,history)=>url.endsWith('/video')?{__status:404}:url.startsWith('/api/plate-events')?{...history(),mode:'passages'}:url.startsWith('/api/ip-events/')?{state:'ready',result:{items:[]}}:undefined});
 s.latest.video=false;await s.open();const button=walk(s.nodes.get('plate-history-list')).find(n=>n.textContent==='▶ Cerca video su microSD');await button.onclick();
 const search=s.requests.find(r=>r.url.startsWith('/api/ip-events/'));const url=new URL(search.url,'https://fixture.invalid'),instant=new Date(s.latest.time);
 assert.equal(url.searchParams.get('start'),new Date(instant.getTime()-180000).toISOString());assert.equal(url.searchParams.get('end'),new Date(instant.getTime()+180000).toISOString());
});

test('revocation during SD lookup closes the dialog and cannot continue to video download',async()=>{
 let finish;const waiting=new Promise(resolve=>finish=resolve),source={key:'f'.repeat(64),start:'2026-10-26T09:55:00Z',end:'2026-10-26T10:05:00Z',lens:'1'};
 const s=setup({reply:(url,body,history)=>url.startsWith('/api/plate-events')?{...history(),mode:'passages'}:url.startsWith('/api/ip-events/')?waiting:undefined});
 s.latest.video=false;s.latest.sd_source=source;await s.open();const request=walk(s.nodes.get('plate-history-list')).find(n=>n.textContent==='▶ Video sulla microSD').onclick();
 await flush();s.revoke();finish({state:'ready',result:{items:[{id:'original-sd',start:source.start,end:source.end,lens:'1'}]}});await request;
 assert.equal(s.nodes.get('plate-history-dialog').open,false);assert.ok(!s.requests.some(r=>r.url==='/api/ip-event-media'));
});

test('an earlier contributing clip uses its actual frame time instead of the later confirmation time',async()=>{
 const source={key:'f'.repeat(64),start:'2026-10-25T23:59:00Z',end:'2026-10-26T00:00:00Z',lens:'1',time:'2026-10-25T23:59:58Z'};
 const s=setup({reply:(url,body,history)=>url.startsWith('/api/plate-events')?{...history(),mode:'passages'}:url.startsWith('/api/ip-events/')?{state:'ready',result:{items:[{id:'earlier-sd',start:source.start,end:source.end,lens:'1'}]}}:url==='/api/ip-event-media'?{state:'ready',result:{url:'/earlier-video'}}:undefined});
 s.latest.time='2026-10-26T00:00:02Z';s.latest.video=false;s.latest.sd_source=source;await s.open();
 await walk(s.nodes.get('plate-history-list')).find(n=>n.textContent==='▶ Video sulla microSD').onclick();
 assert.equal(s.requests.find(r=>r.url==='/api/ip-event-media').body.id,'earlier-sd');
 const player=walk(s.nodes.get('plate-history-dialog')).find(n=>n.tagName==='VIDEO');player.duration=60;player.onloadedmetadata();
 assert.equal(player.currentTime,56);
});
