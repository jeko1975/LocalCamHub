/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
/* Pannello Impostazioni: conferma "Salva comunque" per osd/motion (protezione 2026-11-27). Nessuna camera, SDK o rete. */
'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
function setup(reply){
 const nodes=new Map(),all=[],requests=[];
 class Element{
  constructor(){this.children=[];this.dataset={};this.style={};this.hidden=false;this.open=false;this.value='';this.textContent='';this.listeners=new Map();this.removed=false;all.push(this);}
  set id(value){this._id=value;nodes.set(value,this);}get id(){return this._id||'';}
  append(...items){this.children.push(...items);}prepend(...items){this.children.unshift(...items);}replaceChildren(...items){this.children=items;}setAttribute(name,value){this[name]=value;}removeAttribute(){}querySelector(){return new Element();}querySelectorAll(){return [];}addEventListener(name,fn){this.listeners.set(name,fn);}dispatchEvent(){}pause(){}play(){return Promise.resolve();}showModal(){this.open=true;}close(){this.open=false;this.listeners.get('close')?.();}remove(){this.removed=true;}setCustomValidity(){}
 }
 const document={body:new Element(),createElement:()=>new Element(),getElementById:id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},addEventListener(){},querySelectorAll:()=>[]};
 const context={window:{},document,AbortSignal,setTimeout,confirm:()=>true,Event:class{constructor(name){this.type=name;}},fetch:async(url,options)=>{const body=options?.body?JSON.parse(options.body):null;requests.push({url,body});return {ok:true,status:200,text:async()=>'',json:async()=>({state:'ready',result:reply(body)})};}};
 vm.createContext(context);vm.runInContext(fs.readFileSync(path.join(__dirname,'..','..','site','controls.js'),'utf8'),context);
 return {nodes,all,requests,controls:context.window.ngCameraControls};
}
const field=value=>({key:'week',label:'Mostra giorno della settimana',type:'select',min:0,max:100,options:[{value:0,label:'Disattivato'},{value:1,label:'Attivato'}],value});
const group=value=>({key:'osd',title:'Nome, data e sovrimpressioni',revision:'rev-1',fields:[field(value)],constraints:{}});
const CONFIRM='Su questo modello di telecamera ogni salvataggio disattiva la registrazione su movimento. Nessuna modifica inviata. Usa "Salva comunque" per salvare lo stesso.';
const WARNING='Valori salvati, ma la telecamera ha cambiato anche impostazioni non toccate dal pannello: salvataggio non verificato. La camera ha disattivato la registrazione su movimento: riattivala dall\'app EZVIZ (byRelRecordChan[0]).';
const entry={kind:'ip',camera_id:'fixture',name:'cam-ip-fixture-1',label:'Fixture',permissions:{configure:true,ptz:false},capabilities:{onvif_ptz:false}};
const flush=async()=>{for(let i=0;i<5;i++)await new Promise(resolve=>setImmediate(resolve));};
function server(){
 return body=>{
  if(body.action==='read')return {groups:[group(1)],unavailable:[],errors:[],lenses:1,model:'CS-C6N-R200-1Q5WFL'};
  if(body.action==='save'&&body.confirm_relrec_loss!==true)return {confirmation_required:true,code:'relrec_loss_confirmation_required',verified:false,saved:false,message:CONFIRM};
  if(body.action==='save')return {group:group(0),verified:false,message:WARNING,warnings:[WARNING]};
  return {};
 };
}
async function opened(){
 const s=setup(server());s.controls.update(true);await s.controls.open(entry);await flush();
 const form=s.all.find(n=>typeof n.onsubmit==='function'),select=s.all.find(n=>n.name==='week');
 return {...s,form,select,saves:()=>s.requests.filter(r=>r.body?.action==='save').map(r=>r.body)};
}
const descendants=node=>[node,...(node.children||[]).flatMap(descendants)];
const visibleButton=(form,text)=>descendants(form).find(n=>n.textContent===text&&!n.removed&&typeof n.onclick==='function');

test('confirmation reply shows the explanation and a "Salva comunque" button without saving',async()=>{
 const s=await opened();s.select.value='0';await s.form.onsubmit({preventDefault(){}});await flush();
 assert.deepEqual(s.saves(),[{action:'save',group:'osd',revision:'rev-1',changes:{week:0},lens:1}]);
 assert.equal(s.nodes.get('device-message').textContent,CONFIRM);
 const box=descendants(s.form).find(n=>n.className==='device-confirm');assert.ok(box);assert.equal(box.role,'alert');
 assert.ok(descendants(box).some(n=>n.textContent===CONFIRM));assert.ok(visibleButton(box,'Salva comunque'));assert.ok(visibleButton(box,'Annulla'));
});

test('"Salva comunque" resends the same request once with the explicit field, then shows the warning',async()=>{
 const s=await opened();s.select.value='0';await s.form.onsubmit({preventDefault(){}});await flush();
 const box=descendants(s.form).find(n=>n.className==='device-confirm');visibleButton(box,'Salva comunque').onclick();await flush();
 const [first,second]=s.saves();assert.equal(s.saves().length,2);
 assert.equal('confirm_relrec_loss' in first,false);assert.deepEqual(second,{...first,confirm_relrec_loss:true});
 assert.equal(box.removed,true);assert.equal(s.nodes.get('device-message').textContent,WARNING);
});

test('the confirmation is not remembered: the next save asks again',async()=>{
 const s=await opened();s.select.value='0';await s.form.onsubmit({preventDefault(){}});await flush();
 visibleButton(descendants(s.form).find(n=>n.className==='device-confirm'),'Salva comunque').onclick();await flush();
 const form=s.all.filter(n=>typeof n.onsubmit==='function').at(-1),select=s.all.filter(n=>n.name==='week').at(-1);
 select.value='1';await form.onsubmit({preventDefault(){}});await flush();
 const saves=s.saves();assert.equal(saves.length,3);assert.equal('confirm_relrec_loss' in saves[2],false);assert.equal(s.nodes.get('device-message').textContent,CONFIRM);
});

test('"Annulla" closes the explanation and sends nothing',async()=>{
 const s=await opened();s.select.value='0';await s.form.onsubmit({preventDefault(){}});await flush();
 const box=descendants(s.form).find(n=>n.className==='device-confirm');visibleButton(box,'Annulla').onclick();await flush();
 assert.equal(s.saves().length,1);assert.equal(box.removed,true);assert.match(s.nodes.get('device-message').textContent,/nessuna modifica inviata/);
});
