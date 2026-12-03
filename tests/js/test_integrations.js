/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'..','..','site/integrations.js'),'utf8');
const SNAPSHOT={revision:3,max_days:730,destinations:['https://hooks.example.org'],webhooks:[],webhook_stats:{},
 users:[{id:'a'.repeat(24),name:'Integrazione',login:'integra',enabled:true}],
 scopes:[{id:'cameras:read',label:'Elenco',default:true},{id:'snapshot',label:'Immagini',default:true},{id:'ptz',label:'PTZ',default:false},{id:'plates:read',label:'Targhe',default:false},{id:'events:read',label:'Eventi',default:true}],
 tokens:[{id:'b'.repeat(12),name:'Gestionale',user_id:'a'.repeat(24),scopes:['cameras:read','events:read'],state:'active',expires:'2027-01-01T00:00:00+00:00',revoked:null,last_used:null},
  {id:'c'.repeat(12),name:'Vecchio',user_id:'a'.repeat(24),scopes:['cameras:read'],state:'revoked',expires:'2027-01-01T00:00:00+00:00',revoked:'2026-11-01T00:00:00+00:00',last_used:null}]};
function setup(responses=[]){
 const nodes=new Map(),requests=[],stored=new Map(),confirms=[];
 class Element{
  constructor(tag){this.tag=tag;this.children=[];this.dataset={};this.style={};this.hidden=false;this.value='';this.checked=false;this.textContent='';this.listeners={};}
  append(...c){this.children.push(...c);}prepend(...c){this.children.unshift(...c);}replaceChildren(...c){this.children=c;}setAttribute(k,v){this[k]=v;}
  addEventListener(name,fn){this.listeners[name]=fn;}showModal(){this.open=true;}close(){this.open=false;this.listeners.close?.();}
 }
 const document={getElementById(id){if(!nodes.has(id))nodes.set(id,new Element('button'));return nodes.get(id);},createElement:tag=>new Element(tag),body:new Element('body')};
 const context={window:{},document,location:{origin:'https://192.168.1.10:9443'},navigator:{clipboard:{writeText:async()=>{}}},AbortSignal:{timeout:()=>undefined},URL,
  localStorage:{setItem:(k,v)=>stored.set(k,v),getItem:()=>null},sessionStorage:{setItem:(k,v)=>stored.set(k,v),getItem:()=>null},
  confirm:text=>{confirms.push(text);return true;},
  fetch:async(url,options)=>{requests.push({url,options,body:options.body?JSON.parse(options.body):null});const next=responses.shift()||SNAPSHOT;return {ok:!next.error,json:async()=>next,text:async()=>next.error||''};}};
 vm.createContext(context);vm.runInContext(source,context);
 return {ui:context.window.lchIntegrations,nodes,requests,stored,confirms,document};
}
const texts=node=>[node.textContent,...(node.children||[]).flatMap(texts)].filter(Boolean);
function find(node,predicate){if(predicate(node))return node;for(const child of node.children||[]){const found=find(child,predicate);if(found)return found;}return null;}

test('defaults leave PTZ, plates and recordings off and warn about sensitive scopes',()=>{
 const {ui}=setup();assert.deepEqual(Array.from(ui.defaultScopes(SNAPSHOT.scopes)),['cameras:read','snapshot','events:read']);
 assert.equal(ui.scopeWarnings(['cameras:read']).length,0);assert.match(ui.scopeWarnings(['ptz','plates:read']).join(' '),/fisicamente.*targhe/s);assert.match(ui.scopeWarnings(['live:view']).join(' '),/diretta/);
});
test('token creation validates user, scopes and expiry before any request',()=>{
 const {ui,requests}=setup();
 assert.throws(()=>ui.createBody({name:'',user_id:'a'.repeat(24),scopes:['ptz'],days:5},SNAPSHOT),/nome/);
 assert.throws(()=>ui.createBody({name:'x',user_id:'missing',scopes:['ptz'],days:5},SNAPSHOT),/utente/);
 assert.throws(()=>ui.createBody({name:'x',user_id:'a'.repeat(24),scopes:[],days:5},SNAPSHOT),/scope/);
 assert.throws(()=>ui.createBody({name:'x',user_id:'a'.repeat(24),scopes:['settings:write'],days:5},SNAPSHOT),/scope/);
 assert.throws(()=>ui.createBody({name:'x',user_id:'a'.repeat(24),scopes:['ptz'],days:999},SNAPSHOT),/Scadenza/);
 const body=ui.createBody({name:' Gestionale ',user_id:'a'.repeat(24),scopes:['cameras:read'],days:30},SNAPSHOT);
 assert.deepEqual({...body,scopes:[...body.scopes]},{action:'token_create',revision:3,name:'Gestionale',user_id:'a'.repeat(24),scopes:['cameras:read'],days:30});assert.equal(requests.length,0);
});
test('a created token is shown once, never stored in the browser and cleared on close',async()=>{
 const token='lch_'+'d'.repeat(12)+'_'+'S'.repeat(43);const s=setup([{...SNAPSHOT,created_token:token,token_id:'d'.repeat(12)}]);
 s.ui.state.snapshot=SNAPSHOT;await s.ui.send(s.ui.createBody({name:'Nuovo',user_id:'a'.repeat(24),scopes:['cameras:read'],days:30},SNAPSHOT));
 assert.equal(s.requests[0].url,'/api/access/integrations');assert.equal(s.requests[0].options.method,'POST');assert.equal(s.requests[0].body.action,'token_create');
 assert.equal(s.ui.secretBox.hidden,false);assert.ok(texts(s.ui.secretBox).includes(token));assert.equal([...s.stored.values()].some(v=>String(v).includes(token)),false);
 s.ui.dialog.close();assert.equal(s.ui.secretBox.hidden,true);assert.equal(texts(s.ui.secretBox).includes(token),false);
 s.ui.state.snapshot=SNAPSHOT;s.ui.render();assert.equal(texts(s.ui.panel).some(t=>t.includes(token)),false);
});
test('revocation asks for confirmation and sends only the token id and revision',async()=>{
 const s=setup();s.ui.state.snapshot=SNAPSHOT;s.ui.render();
 const revoke=find(s.ui.panel,n=>n.tag==='button'&&n.textContent==='Revoca');assert.ok(revoke);await revoke.onclick();
 assert.match(s.confirms[0],/Revocare il token «Gestionale»/);assert.deepEqual(s.requests[0].body,{action:'token_revoke',revision:3,id:'b'.repeat(12)});
 assert.ok(find(s.ui.panel,n=>n.tag==='button'&&n.textContent==='Elimina dall’elenco'));
});
test('webhooks only target allowed destinations with an active token that has the needed scopes',()=>{
 const {ui}=setup();
 assert.equal(ui.webhookAllowed('https://hooks.example.org/in',SNAPSHOT.destinations),true);
 for(const url of ['https://other.example.org/in','https://user:pw@hooks.example.org/in','https://hooks.example.org.evil.test/in','http://hooks.example.org/in','not a url'])assert.equal(ui.webhookAllowed(url,SNAPSHOT.destinations),false,url);
 assert.throws(()=>ui.webhookBody({name:'x',url:'https://other.example.org/',token_id:'b'.repeat(12),events:['motion']},SNAPSHOT),/destinazione/);
 assert.throws(()=>ui.webhookBody({name:'x',url:'https://hooks.example.org/',token_id:'c'.repeat(12),events:['motion']},SNAPSHOT),/token attivo/);
 assert.throws(()=>ui.webhookBody({name:'x',url:'https://hooks.example.org/',token_id:'b'.repeat(12),events:['plate']},SNAPSHOT),/plates:read/);
 assert.equal(ui.webhookBody({name:'x',url:'https://hooks.example.org/',token_id:'b'.repeat(12),events:['motion']},SNAPSHOT).action,'webhook_save');
});
test('MCP example never embeds a token and uses a token file',()=>{
 const {ui}=setup();const example=JSON.parse(ui.mcpExample('https://192.168.1.10:9443'));const env=example.mcpServers.localcamhub.env;
 assert.equal(env.LOCALCAMHUB_URL,'https://192.168.1.10:9443');assert.ok(env.LOCALCAMHUB_TOKEN_FILE);assert.equal('LOCALCAMHUB_TOKEN' in env,false);assert.ok(env.LOCALCAMHUB_CA_FILE);
});
test('opening the panel loads the snapshot with a GET',async()=>{
 const s=setup();s.nodes.get('integrations-open').onclick();await new Promise(r=>setImmediate(r));
 assert.equal(s.requests[0].options.method,'GET');assert.equal(s.ui.dialog.open,true);assert.ok(texts(s.ui.panel).includes('Gestionale'));
});
