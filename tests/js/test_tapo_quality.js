// Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
'use strict';
// Qualità Tapo nella configurazione della telecamera: finto DOM, nessuna rete.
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
const dual={id:'d',label:'Doppio',host:'192.168.10.21',provider:'tapo',paths:'/stream2, /stream7',has_password:true,enabled:true,port:'554',onvif_port:'2020',mode:'compatible'};
async function editDual(s){(s.context.window.ngCameras||s.context.window.lchCameras).update([],true);await s.nodes.get('camera-config-open').onclick();s.nodes.get('ip-camera-list').children.find(b=>b.textContent.startsWith('Doppio')).onclick();
 return s.walk(s.nodes.get('ip-camera-form')).find(n=>n.tagName==='select'&&n.children.some(c=>c.value==='/stream2'));}
test('the quality selector follows both lenses of a dual-lens Tapo',async()=>{
 const s=setup(url=>url==='/api/ip-cameras'?{items:[dual]}:{});const quality=await editDual(s);
 assert.equal(quality.value,'/stream2');
 quality.value='/stream1';quality.onchange();assert.equal(s.fields.get('paths').value,'/stream1, /stream6');
 quality.value='/stream2';quality.onchange();assert.equal(s.fields.get('paths').value,'/stream2, /stream7');
});
test('a hand-written path shows Personalizzata and is never rewritten',async()=>{
 const s=setup(url=>url==='/api/ip-cameras'?{items:[dual]}:{});const quality=await editDual(s);
 const paths=s.fields.get('paths');paths.value='/custom/main';for(const fn of paths.listeners.get('input')||[])fn();
 assert.equal(quality.value,'custom');quality.onchange();assert.equal(paths.value,'/custom/main');
 assert.equal(quality.children.find(o=>o.value==='custom').disabled,true);
});
