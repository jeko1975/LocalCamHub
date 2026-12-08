// Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
'use strict';
// Account Tapo comune: finto DOM e risposte fittizie, nessuna rete reale.
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'..','..','site/cameras.js'),'utf8');

function setup(fetcher){
 const nodes=new Map(),fields=new Map(),stored=new Map(),network=[];
 class Element{
  constructor(tag='div'){this.tagName=tag;this.children=[];this.dataset={};this.style={};this.value='';this.checked=false;this.hidden=false;this.listeners=new Map();this.classList={toggle(){}};this.elements={namedItem:key=>{if(!fields.has(key))fields.set(key,new Element('input'));return fields.get(key);}};}
  append(...children){this.children.push(...children);}prepend(...children){this.children.unshift(...children);}before(){}replaceChildren(...children){this.children=children;}contains(){return false;}setAttribute(){}focus(){this.focused=true;}addEventListener(type,fn){this.listeners.set(type,[...(this.listeners.get(type)||[]),fn]);}showModal(){this.open=true;}close(){this.open=false;for(const fn of this.listeners.get('close')||[])fn();}reset(){for(const field of fields.values()){field.value='';field.checked=false;}}click(){this.clicked=true;}
  querySelectorAll(){return ['all','meet','ip','custom'].map(tab=>({dataset:{tab},setAttribute(){},classList:{toggle(){}},focus(){}}));}
 }
 const document={getElementById(id){if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},createElement:tag=>new Element(tag),querySelector:()=>new Element(),body:new Element(),addEventListener(){},dispatchEvent(){}};
 const context={window:{},document,URL,AbortSignal,localStorage:{getItem:()=>null,setItem:(key,value)=>stored.set(key,value)},Event:class{constructor(type){this.type=type;}},CustomEvent:class{constructor(type,options){this.type=type;this.detail=options.detail;}},fetch:async(url,options)=>{const body=options.body?JSON.parse(options.body):undefined;network.push({url,body});const result=await fetcher(url,body);return {ok:result.ok!==false,text:async()=>result.message||'Errore di prova',json:async()=>result};}};
 vm.createContext(context);vm.runInContext(source,context);stored.clear();
 const walk=node=>[node,...node.children.flatMap(walk)];
 return {context,nodes,fields,stored,network,walk};
}
const records=[
 {id:'a',label:'Ingresso',host:'192.168.10.11',provider:'tapo',has_password:false,enabled:false},
 {id:'b',label:'Cortile',host:'192.168.10.12',provider:'tapo',has_password:true,enabled:true},
 {id:'h',label:'Magazzino',host:'192.168.10.13',provider:'hikvision',has_password:true,enabled:true},
];
async function open(s){(s.context.window.ngCameras||s.context.window.lchCameras).update([],true);await s.nodes.get('camera-config-open').onclick();}
function panel(s){
 const sidebar=s.walk(s.nodes.get('ip-camera-sidebar')),openButton=sidebar.find(n=>n.textContent==='Account Tapo comune');
 openButton.onclick();
 const section=s.walk(s.nodes.get('ip-camera-form')).find(n=>n.tagName==='section'&&n.children.some(c=>c.textContent==='Account Tapo comune'));
 const nodes=s.walk(section),inputs=nodes.filter(n=>n.tagName==='input');
 return {section,nodes,user:inputs.find(n=>n.type==='text'),password:inputs.find(n=>n.type==='password'),
  boxes:s.walk(nodes.find(n=>n.tagName==='fieldset'&&n.children.some(c=>c.textContent==='Telecamere a cui applicarlo'))).filter(n=>n.tagName==='label'),
  apply:nodes.find(n=>n.textContent==='Applica e verifica'),close:nodes.find(n=>n.textContent==='Chiudi'),
  text:()=>nodes.concat(s.walk(section)).map(n=>n.textContent||'').join('\n')};
}
const done={state:'done',saved:1,message:'Account salvato su 1 telecamere su 1.',items:[{id:'a',label:'Ingresso',host:'192.168.10.11',status:'ok_enabled',message:'Accesso confermato: account salvato e visualizzazione attivata.'}]};

test('the panel lists only Tapo cameras and preselects those without a saved account',async()=>{
 const s=setup(url=>url==='/api/ip-cameras'?{items:records}:{});await open(s);const p=panel(s);
 assert.equal(p.section.hidden,false);assert.equal(p.boxes.length,2);
 assert.deepEqual(p.boxes.map(label=>[label.children[1].textContent,label.children[0].checked,label.title]),[['Ingresso',true,'192.168.10.11'],['Cortile · account salvato',false,'192.168.10.12']]);
 assert.equal(p.user.maxLength,48);assert.equal(p.password.autocomplete,'new-password');
});
test('apply sends the chosen cameras once, clears the password and shows each result as text',async()=>{
 const s=setup((url,body)=>url==='/api/ip-cameras'&&!body?{items:records}:url==='/api/ip-cameras/shared-account'?done:{});await open(s);const p=panel(s);
 p.user.value='fixture-local';p.password.value='fixture-secret';await p.apply.onclick();
 const calls=s.network.filter(c=>c.url==='/api/ip-cameras/shared-account');assert.equal(calls.length,1);
 assert.deepEqual(calls[0].body,{username:'fixture-local',password:'fixture-secret',ids:['a'],enable:true});
 assert.equal(p.password.value,'');assert.equal(s.stored.size,0);
 const shown=s.walk(p.section).map(n=>n.textContent).join('\n');
 assert.match(shown,/Account salvato su 1 telecamere su 1\./);assert.match(shown,/✓ Ingresso · 192\.168\.10\.11: Accesso confermato/);
 assert.ok(s.network.filter(c=>c.url==='/api/ip-cameras'&&!c.body).length>=2,'the list is reloaded after saving');
});
test('an email username is stopped once with the TP-Link ID hint, a second click sends it',async()=>{
 const s=setup((url,body)=>url==='/api/ip-cameras'&&!body?{items:records}:url==='/api/ip-cameras/shared-account'?done:{});await open(s);const p=panel(s);
 p.user.value='fixture@example.invalid';p.password.value='fixture-secret';await p.apply.onclick();
 assert.equal(s.network.filter(c=>c.url==='/api/ip-cameras/shared-account').length,0);
 assert.match(s.walk(p.section).map(n=>n.textContent).join('\n'),/TP-Link ID/);
 await p.apply.onclick();assert.equal(s.network.filter(c=>c.url==='/api/ip-cameras/shared-account').length,1);
});
test('nothing is sent without credentials or cameras, and closing forgets the password',async()=>{
 const s=setup(url=>url==='/api/ip-cameras'?{items:records}:{});await open(s);const p=panel(s);
 p.user.value='fixture-local';await p.apply.onclick();
 p.password.value='fixture-secret';p.boxes[0].children[0].checked=false;await p.apply.onclick();
 assert.equal(s.network.filter(c=>c.url==='/api/ip-cameras/shared-account').length,0);
 s.nodes.get('camera-config').close();assert.equal(p.password.value,'');assert.equal(p.section.hidden,true);
});
test('a server rejection is reported and the password field is still cleared on the next close',async()=>{
 const stopped={state:'stopped',saved:0,message:'Account non salvato su nessuna telecamera. Interrotto al primo rifiuto delle credenziali.',items:[{id:'a',label:'Ingresso',host:'192.168.10.11',status:'credentials',message:'Credenziali rifiutate.'}]};
 const s=setup((url,body)=>url==='/api/ip-cameras'&&!body?{items:records}:url==='/api/ip-cameras/shared-account'?stopped:{});await open(s);const p=panel(s);
 p.user.value='fixture-local';p.password.value='fixture-wrong';await p.apply.onclick();
 assert.match(s.walk(p.section).map(n=>n.textContent).join('\n'),/✗ Ingresso · 192\.168\.10\.11: Credenziali rifiutate\./);
 assert.equal(p.password.value,'');
});
