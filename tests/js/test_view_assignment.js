/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'..','..','site/cameras.js'),'utf8');
function setup(initial={}){
 const nodes=new Map(),events=[],listeners=new Map(),saved=new Map(),flags={dialog:false};
 class Element{
  constructor(){this.children=[];this.dataset={};this.style={};this.classList={toggle(){}};this.elements={namedItem:()=>new Element()};}
  append(...children){this.children.push(...children);}prepend(...children){this.children.unshift(...children);}before(){}replaceChildren(...children){this.children=children;}contains(){return false;}setAttribute(){}addEventListener(){}focus(){}showModal(){}close(){}reset(){}
  querySelectorAll(){return ['all','meet','ip','custom'].map(tab=>({dataset:{tab},setAttribute(){},classList:{toggle(){}},focus(){}}));}
 }
 const document={getElementById(id){if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},createElement:()=>new Element(),querySelector:selector=>selector==='dialog[open]'?(flags.dialog?{}:null):new Element(),body:new Element(),addEventListener:(name,fn)=>{listeners.set(name,[...(listeners.get(name)||[]),fn]);},dispatchEvent:event=>{events.push(event);for(const fn of listeners.get(event.type)||[])fn(event);}};
 const context={window:{lchVideoState:{cameraChoice:false,audioChoice:false}},document,localStorage:{getItem:key=>initial[key]||null,setItem:(key,value)=>saved.set(key,value)},Event:class{constructor(type){this.type=type;}},CustomEvent:class{constructor(type,options){this.type=type;this.detail=options.detail;}},AbortSignal,fetch(){throw Error('unexpected network');},confirm:()=>false};
 vm.createContext(context);vm.runInContext(source,context);events.length=0;return {cameras:context.window.lchCameras,document,nodes,events,saved,flags,context};
}
const assignment=(revision='one',tab='custom')=>({profile_id:'fixture',name:'Vista prova',revision,value:{tab,layout:'large',selected:['cam-ip-test-1'],featured:['cam-ip-test-1']}});
test('a remote assignment changes the receiver view once, without changing camera or microphone choice',()=>{
 const s=setup(),a=assignment();s.cameras.syncAssignment(a);assert.equal(s.cameras.tab,'custom');assert.equal(s.cameras.visible({name:'cam-ip-test-1',kind:'ip'}),true);assert.equal(s.cameras.visible({name:'cam-other',kind:'meet'}),false);assert.equal(s.events.filter(e=>e.type==='ng-view-profile').length,1);assert.equal(s.context.window.lchVideoState.cameraChoice,false);assert.equal(s.context.window.lchVideoState.audioChoice,false);
 s.nodes.get('camera-tabs').onclick({target:{closest:()=>({dataset:{tab:'meet'}})}});s.cameras.syncAssignment(a);assert.equal(s.cameras.tab,'meet');assert.equal(s.events.filter(e=>e.type==='ng-view-profile').length,1);
 s.cameras.syncAssignment(assignment('two'));assert.equal(s.cameras.tab,'custom');assert.equal(s.events.filter(e=>e.type==='ng-view-profile').length,2);
});
test('an open settings dialog postpones the assignment and applies the latest view when closed',()=>{
 const s=setup();s.flags.dialog=true;s.cameras.syncAssignment(assignment());s.cameras.syncAssignment(assignment('latest','ip'));assert.equal(s.cameras.tab,'all');s.flags.dialog=false;s.document.dispatchEvent(new s.context.Event('close'));assert.equal(s.cameras.tab,'ip');assert.equal(s.events.filter(e=>e.type==='ng-view-profile').length,1);
});
test('revocation or removal cancels an assignment pending behind a dialog',()=>{
 const s=setup();s.flags.dialog=true;s.cameras.syncAssignment(assignment());s.cameras.syncAssignment(null);s.flags.dialog=false;s.document.dispatchEvent(new s.context.Event('close'));assert.equal(s.cameras.tab,'all');assert.equal(s.events.filter(e=>e.type==='ng-view-profile').length,0);
});
test('removing a completed assignment keeps the current view and permits a later reapplication',()=>{
 const s=setup(),a=assignment();s.cameras.syncAssignment(a);s.cameras.syncAssignment(null);assert.equal(s.cameras.tab,'custom');s.cameras.syncAssignment(a);assert.equal(s.events.filter(e=>e.type==='ng-view-profile').length,2);assert.equal(JSON.parse(s.saved.get('lchCameraSelection'))[0],'cam-ip-test-1');
});

const grouped=()=>({tab:'custom',layout:'compact',selected:['cam-one','cam-two','cam-three'],featured:[],panel:{active:'a',groups:[{id:'a',name:'Ingresso',cameras:[{name:'cam-one',size:1},{name:'cam-two',size:2}]},{id:'b',name:'Magazzino',cameras:[{name:'cam-three',size:4}]}]}});
test('legacy selection opens the custom panel first and migrates sizes without touching media choice',()=>{
 const s=setup({lchCameraSelection:'["cam-one"]',lchCameraTab:'all'});assert.equal(s.cameras.tab,'custom');assert.equal(s.cameras.panel.groups[0].cameras[0].size,1);assert.equal(s.context.window.lchVideoState.cameraChoice,false);
});
test('drag ordering and moving to another group preserve sizes and persist the complete panel',()=>{
 const s=setup();s.cameras.applyView(grouped());s.cameras.move('cam-two','cam-one');assert.deepEqual(Array.from(s.cameras.panel.groups[0].cameras,c=>c.name),['cam-two','cam-one']);s.cameras.size('cam-two',4);s.cameras.move('cam-two','','b');const panel=JSON.parse(s.saved.get('lchPanel'));assert.equal(panel.groups[1].cameras.at(-1).name,'cam-two');assert.equal(panel.groups[1].cameras.at(-1).size,4);assert.equal(s.cameras.visible({name:'cam-two',kind:'meet'}),false);const restored=setup({lchPanel:JSON.stringify(panel)});assert.equal(restored.cameras.tab,'custom');assert.equal(restored.cameras.panel.groups[1].cameras.length,2);
});
test('panel schema rejects duplicate identifiers and unsafe frame values',()=>{
 const s=setup();for(const edit of [p=>p.groups.push({...p.groups[0]}),p=>p.groups[0].cameras[0].size=3,p=>p.groups[0].cameras[0].name='../../private']){const p=grouped().panel;edit(p);assert.throws(()=>s.cameras.normalizePanel(p));}
});

test('all standard tabs keep independent sizes and drag ordering and restore them from profiles',()=>{
 const s=setup();s.cameras.update([{name:'cam-one',kind:'meet'},{name:'cam-two',kind:'meet'},{name:'cam-ip-test-1',kind:'ip'}],false);
 const select=tab=>s.nodes.get('camera-tabs').onclick({target:{closest:()=>({dataset:{tab}})}});
 for(const tab of ['all','meet','ip']){select(tab);const name=tab==='ip'?'cam-ip-test-1':'cam-two';s.cameras.size(name,4);if(tab!=='ip')s.cameras.moveFrame('cam-two','cam-one');assert.equal(s.cameras.tabs[tab].find(c=>c.name===name).size,4);}
 assert.equal(s.cameras.tabs.meet[0].name,'cam-two');assert.equal(s.cameras.tabs.all[0].name,'cam-two');
 const restored=setup({lchTabFrames:s.saved.get('lchTabFrames')});assert.deepEqual(JSON.parse(JSON.stringify(restored.cameras.tabs)),JSON.parse(JSON.stringify(s.cameras.tabs)));
 const value={...grouped(),tabs:s.cameras.tabs};restored.cameras.applyView(value);assert.equal(restored.cameras.tabs.ip[0].size,4);
});

test('one tab control enables drag mode; drops are ignored while disabled and sizes stay available',()=>{
 const s=setup();s.cameras.update([{name:'cam-one',kind:'meet'},{name:'cam-two',kind:'meet'}],false);
 const card={dataset:{name:'cam-one'},querySelector:()=>({append(){}})};s.cameras.decorate(card);
 const drop={preventDefault(){},dataTransfer:{getData:()=> 'cam-two'}};
 card.ondrop(drop);assert.equal(s.cameras.tabs.all[0].name,'cam-one');assert.equal(s.cameras.dragMode,false);
 s.nodes.get('camera-tabs').children.find(b=>b.id==='camera-reorder').onclick();assert.equal(s.cameras.dragMode,true);card.ondrop(drop);assert.equal(s.cameras.tabs.all[0].name,'cam-two');
 s.cameras.setDragMode(false);s.cameras.size('cam-one',4);assert.equal(s.cameras.tabs.all.find(c=>c.name==='cam-one').size,4);
});


function cameraGrid(names){
 const classList={toggle(){}},changes={moves:0,values:0};
 const cards=names.map(name=>{let value='1';const select={get value(){return value;},set value(v){changes.values++;value=v;}};return {dataset:{name},classList,hidden:false,select,querySelector:()=>select};});
 const grid={children:[...cards],classList,append(card){changes.moves++;this.children.splice(this.children.indexOf(card),1);this.children.push(card);},insertBefore(card,before){changes.moves++;this.children.splice(this.children.indexOf(card),1);this.children.splice(this.children.indexOf(before),0,card);}};
 return {grid,cards,changes};
}

test('periodic refresh leaves camera nodes and the open size selector undisturbed in every tab',()=>{
 const s=setup(),entries=[{name:'cam-one',kind:'meet'},{name:'cam-two',kind:'meet'},{name:'cam-ip-test-1',kind:'ip'}];
 s.cameras.applyView(grouped());
 for(const tab of ['all','meet','ip','custom']){
  s.nodes.get('camera-tabs').onclick({target:{closest:()=>({dataset:{tab}})}});
  s.cameras.update(entries,false);
  const names=tab==='custom'?['cam-one','cam-two']:entries.filter(e=>tab==='all'||e.kind===tab).map(e=>e.name);
  const {grid,cards,changes}=cameraGrid(names);s.cameras.arrange(grid);changes.moves=changes.values=0;
  for(let tick=0;tick<6;tick++){s.cameras.update(entries,false);s.cameras.arrange(grid);}
  assert.equal(changes.moves,0,tab+': no reparenting while the size picker is open');
  assert.equal(changes.values,0,tab+': no reset of the native select value');
  assert.deepEqual(grid.children,cards);
  if(names.length>1){s.cameras.moveFrame(names[1],names[0]);s.cameras.arrange(grid);assert.equal(grid.children[0],cards[1]);assert.equal(changes.moves,1);}
  const name=names[0];s.cameras.size(name,4);s.cameras.arrange(grid);assert.equal(cards[0].select.value,'4');
  changes.moves=changes.values=0;s.cameras.arrange(grid);assert.equal(changes.moves+changes.values,0);
 }
});

test('each PC retains independent orders and sizes in all tabs after restarting with its own local storage',()=>{
 const a=setup(),b=setup(),entries=[{name:'cam-one',kind:'meet'},{name:'cam-two',kind:'meet'},{name:'cam-ip-test-1',kind:'ip'}];
 for(const s of [a,b]){s.cameras.applyView(grouped());s.cameras.update(entries,false);}
 for(const tab of ['all','meet','ip','custom']){
  for(const s of [a,b])s.nodes.get('camera-tabs').onclick({target:{closest:()=>({dataset:{tab}})}});
  const name=tab==='ip'?'cam-ip-test-1':'cam-two';a.cameras.size(name,4);b.cameras.size(name,2);
  if(tab!=='ip')a.cameras.moveFrame('cam-two','cam-one');
 }
 const restoredA=setup(Object.fromEntries(a.saved)),restoredB=setup(Object.fromEntries(b.saved));
 for(const key of ['all','meet','ip']){assert.equal(restoredA.cameras.tabs[key].at(0).size,4);assert.equal(restoredB.cameras.tabs[key].find(c=>c.name===(key==='ip'?'cam-ip-test-1':'cam-two')).size,2);}
 assert.equal(restoredA.cameras.tabs.all[0].name,'cam-two');assert.equal(restoredB.cameras.tabs.all[0].name,'cam-one');
 assert.equal(restoredA.cameras.panel.groups[0].cameras[0].name,'cam-two');assert.equal(restoredA.cameras.panel.groups[0].cameras[0].size,4);
 assert.equal(restoredB.cameras.panel.groups[0].cameras[0].name,'cam-one');assert.equal(restoredB.cameras.panel.groups[0].cameras[1].size,2);
});


test('an unchanged server profile never overwrites local customization after restarting the client',()=>{
 const a=assignment(),s=setup();s.cameras.syncAssignment(a);s.cameras.size('cam-ip-test-1',4);s.nodes.get('camera-tabs').onclick({target:{closest:()=>({dataset:{tab:'ip'}})}});
 const restored=setup(Object.fromEntries(s.saved));restored.cameras.syncAssignment(a);
 assert.equal(restored.cameras.tab,'custom'); // A configured personal panel opens first.
 assert.equal(restored.cameras.panel.groups[0].cameras[0].size,4);assert.equal(restored.events.filter(e=>e.type==='ng-view-profile').length,0);
 restored.cameras.syncAssignment(assignment('new-assignment','meet'));assert.equal(restored.cameras.tab,'meet');assert.equal(restored.events.filter(e=>e.type==='ng-view-profile').length,1);
});

test('temporary loss of connection cancels pending views and preserves the last applied local preferences',()=>{
 const s=setup(),a=assignment();s.cameras.syncAssignment(a);s.cameras.size('cam-ip-test-1',4);
 s.flags.dialog=true;s.cameras.syncAssignment(assignment('pending','meet'));s.cameras.syncAssignment(null,true);s.flags.dialog=false;s.document.dispatchEvent(new s.context.Event('close'));
 s.cameras.syncAssignment(a);assert.equal(s.cameras.panel.groups[0].cameras[0].size,4);assert.equal(s.events.filter(e=>e.type==='ng-view-profile').length,1);
 const restored=setup(Object.fromEntries(s.saved));restored.cameras.syncAssignment(a);assert.equal(restored.events.filter(e=>e.type==='ng-view-profile').length,0);
 restored.cameras.syncAssignment(null);restored.cameras.syncAssignment(a);assert.equal(restored.events.filter(e=>e.type==='ng-view-profile').length,1);
});
