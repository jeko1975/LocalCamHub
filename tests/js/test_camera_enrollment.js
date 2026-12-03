// Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'..','..','site/cameras.js'),'utf8'),helpers=source.slice(source.indexOf('// Solo suggerimenti identificativi:'),source.indexOf('// Le preferenze di visualizzazione'));
const fixture=JSON.parse(fs.readFileSync(path.join(__dirname,'..','fixtures','test_qr_fixture.json'),'utf8'));
const jsQR=require('../../site/jsqr.js');
function pixels(){const scale=4,width=fixture.matrix[0].length*scale,height=fixture.matrix.length*scale,data=new Uint8ClampedArray(width*height*4);for(let y=0;y<height;y++)for(let x=0;x<width;x++){const v=fixture.matrix[Math.floor(y/scale)][Math.floor(x/scale)]==='1'?0:255,index=(y*width+x)*4;data[index]=data[index+1]=data[index+2]=v;data[index+3]=255;}return {data,width,height};}
function helperContext(options={}){
 const rgba=pixels(),requests=[],image={width:rgba.width,height:rgba.height,close(){this.closed=true;}},canvas={getContext:()=>({drawImage(){},getImageData:()=>rgba})};
 const context={window:{jsQR},URL,Uint8ClampedArray,document:{createElement:name=>{assert.equal(name,'canvas');return canvas;}},createImageBitmap:async()=>image,fetch:(...args)=>{requests.push(args);throw Error('A QR photo must never be uploaded');},...options};
 vm.createContext(context);vm.runInContext(helpers,context);return {api:context.window.ngCameraEnrollment,context,requests,image};
}
test('QR helpers accept only strict private IPv4 and ignore credentials and provisioning secrets',()=>{
 const {api}=helperContext();for(const ip of ['10.0.0.3','172.16.0.2','172.31.255.2','192.168.10.12'])assert.equal(api.localIPv4(ip),ip);
 for(const ip of ['127.0.0.1','169.254.1.2','8.8.8.8','172.32.0.1','192.168.1.256','192.168.001.2','192.168.2.2/24','[::1]'])assert.equal(api.localIPv4(ip),'');
 const hint=api.qrHints(JSON.stringify({ip:'192.168.10.12',model:'Tapo C200',username:'fixture-user',password:'fixture-password',setupCode:'fixture-secret'}));
 assert.equal(hint.host,'192.168.10.12');assert.equal(hint.provider,'tapo');assert.equal(hint.model,'Tapo C200');assert.equal(Object.keys(hint).length,3);assert.doesNotMatch(JSON.stringify(hint),/fixture/);
 const rtsp=api.qrHints('rtsp://fixture-user:fixture%40password@192.168.10.12/stream1');assert.equal(rtsp.host,'192.168.10.12');assert.equal(rtsp.username,'fixture-user');assert.equal(rtsp.password,'fixture@password');assert.equal(rtsp.paths,'/stream1');assert.equal(rtsp.provider,undefined);assert.equal(api.qrHints('rtsp://192.168.10.12:8554/stream1').port,'8554');for(const port of ['0','65536'])assert.throws(()=>api.qrHints('rtsp://192.168.10.12:'+port+'/stream1'));
 assert.equal(api.qrHints('https://fixture-user:fixture-password@192.168.10.12/').password,undefined);

 for(const raw of ['WIFI:T:WPA;S:fixture;P:fixture-secret;;','<script>alert(1)</script>','x'.repeat(4097),'https://example.test/?password=fixture-secret'])assert.throws(()=>api.qrHints(raw));
});
test('a model-only QR never invents an IP address or camera authentication',()=>{const {api}=helperContext();const hint=api.qrHints('{"model":"C200","manufacturer":"TP-Link","secret":"fixture-only"}');assert.equal(hint.provider,'tapo');assert.equal(hint.host,undefined);assert.equal(hint.password,undefined);});
test('the actual offline decoder reads a synthetic QR when BarcodeDetector is unavailable',async()=>{const s=helperContext();const result=await s.api.decodePhoto({type:'image/png',size:4096});assert.equal(result.host,'192.168.10.12');assert.equal(result.model,'Tapo C200');assert.equal(s.requests.length,0);assert.equal(s.image.closed,true);});
test('native decoding is optional and unsupported implementations fall back locally',async()=>{
 for(const detector of [class{async detect(){throw Error('unsupported');}},class{async detect(){return [{rawValue:fixture.text}];}}]){const s=helperContext({BarcodeDetector:detector});assert.equal((await s.api.decodePhoto({type:'image/png',size:4096})).host,'192.168.10.12');assert.equal(s.requests.length,0);}
});
test('invalid and oversized photos are rejected before decoding and multiple native codes require selection',async()=>{
 const s=helperContext();for(const file of [{type:'image/svg+xml',size:100},{type:'image/png',size:17*1024*1024}])await assert.rejects(s.api.decodePhoto(file));
 const multiple=helperContext({BarcodeDetector:class{async detect(){return [{rawValue:fixture.text},{rawValue:fixture.text}];}}});await assert.rejects(multiple.api.decodePhoto({type:'image/png',size:4096}),/un solo QR/);assert.equal(multiple.image.closed,true);
});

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
 const walk=node=>[node,...node.children.flatMap(walk)],find=text=>walk(nodes.get('ip-camera-form')).find(node=>node.textContent===text);
 return {context,nodes,fields,stored,network,find,walk};
}
const row={host:'192.168.10.12',port:'554',onvif_port:'2020',model:'Tapo C200',label:'Ingresso',provider:'tapo',protocols:['onvif','rtsp'],configured:false,paths:'/stream1'};
async function open(s){(s.context.window.ngCameras||s.context.window.lchCameras).update([],true);await s.nodes.get('camera-config-open').onclick();}
test('network selection requests a local camera account and preserves one quality stream per lens',async()=>{
 const s=setup(url=>url==='/api/ip-cameras'?{items:[]}:{state:'ready',items:[row],message:'Una telecamera trovata'});await open(s);await s.find('⌕ Cerca nella rete locale').onclick();s.find('Seleziona').onclick();
 for(const [key,value] of Object.entries({host:row.host,provider:'tapo',onvif_port:'2020',paths:'/stream1'}))assert.equal(s.fields.get(key).value,value);
 assert.equal(s.fields.get('password').value,'');assert.equal(s.fields.get('username').required,true);assert.equal(s.fields.get('password').required,true);
 const select=s.walk(s.nodes.get('ip-camera-form')).find(n=>n.tagName==='select'&&n.children.some(child=>child.value==='/stream2'));select.value='/stream2';select.onchange();assert.equal(s.fields.get('paths').value,'/stream2');assert.equal(s.stored.size,0);
});
test('configured discovery results open the existing record instead of creating duplicates',async()=>{
 const existing={...row,id:'existing',has_password:true,username:'fixture-local'};const s=setup(url=>url==='/api/ip-cameras'?{items:[existing]}:{items:[{...row,configured:true}]});await open(s);await s.find('⌕ Cerca nella rete locale').onclick();s.find('Apri configurazione').onclick();assert.equal(s.fields.get('username').value,'fixture-local');assert.equal(s.fields.get('password').required,false);assert.equal(s.network.filter(r=>r.url==='/api/ip-cameras'&&r.body).length,0);
});
test('closing configuration cancels a search and ignores a late network response',async()=>{
 let finish;const pending=new Promise(resolve=>finish=resolve);const s=setup((url,body)=>url==='/api/ip-cameras'?{items:[]}:body.action==='cancel'?{state:'cancelled',items:[]}:pending);await open(s);const work=s.find('⌕ Cerca nella rete locale').onclick();s.nodes.get('camera-config').close();finish({items:[row]});await work;assert.equal(s.find('Seleziona'),undefined);assert.equal(s.network.at(-1).body.action,'cancel');assert.equal(s.fields.get('password').value,'');
});
test('QR selection only fills safe identity hints, never uploads photos or stores codes',async()=>{
 const s=setup(()=>({items:[]}));await open(s);s.context.window.ngCameraEnrollment.decodePhoto=async()=>({host:row.host,model:row.model,provider:'tapo'});const photo=s.walk(s.nodes.get('ip-camera-form')).find(n=>n.type==='file');photo.files=[{type:'image/png',size:100}];await photo.onchange();assert.equal(s.fields.get('host').value,row.host);assert.equal(s.fields.get('paths').value,'/stream1');assert.equal(s.fields.get('password').value,'');assert.equal(photo.value,'');assert.equal(s.network.length,1);assert.equal(s.stored.size,0);
});
test('untrusted discovery names are inserted as text and private ranges are validated again',async()=>{
 const s=setup(url=>url==='/api/ip-cameras'?{items:[]}:{items:[{...row,model:'<img src=x onerror=alert(1)>'},{...row,host:'8.8.8.8'}]});await open(s);await s.find('⌕ Cerca nella rete locale').onclick();assert.ok(s.find('<img src=x onerror=alert(1)>'));assert.equal(s.walk(s.nodes.get('ip-camera-form')).filter(n=>n.textContent==='Seleziona').length,1);
});

test('an explicit local RTSP QR fills credentials only in memory and closing clears the password',async()=>{
 const s=setup(()=>({items:[]}));await open(s);s.context.window.ngCameraEnrollment.decodePhoto=async()=>s.context.window.ngCameraEnrollment.qrHints('rtsp://fixture-local:fixture%40secret@192.168.10.12/stream1');const photo=s.walk(s.nodes.get('ip-camera-form')).find(n=>n.type==='file');photo.files=[{type:'image/png',size:100}];await photo.onchange();assert.equal(s.fields.get('username').value,'fixture-local');assert.equal(s.fields.get('password').value,'fixture@secret');assert.equal(s.fields.get('provider').value,'generic');assert.equal(s.network.length,1);assert.equal(s.stored.size,0);assert.doesNotMatch(JSON.stringify(s.network),/fixture@secret/);s.nodes.get('camera-config').close();assert.equal(s.fields.get('password').value,'');
});

test('a QR for an existing Hikvision camera retains its ID, provider and saved password without creating a duplicate',async()=>{
 const existing={...row,id:'existing-hik',label:'Ingresso esistente',provider:'hikvision',model:'Fixture Hik',port:'10554',onvif_port:'8080',username:'fixture-existing',has_password:true,paths:'/ch1/main',note:'Fixture note',enabled:false};
 for(const raw of ['{"ip":"192.168.10.12"}','rtsp://192.168.10.12/ch1/main']){
  const s=setup((url,body)=>body?{id:existing.id}:{items:[existing]});await open(s);s.context.window.ngCameraEnrollment.decodePhoto=async()=>s.context.window.ngCameraEnrollment.qrHints(raw);const photo=s.walk(s.nodes.get('ip-camera-form')).find(node=>node.type==='file');photo.files=[{type:'image/png',size:100}];await photo.onchange();
  for(const key of ['label','provider','model','port','onvif_port','username','paths','note'])assert.equal(s.fields.get(key).value,existing[key]);assert.equal(s.fields.get('password').value,'');assert.equal(s.fields.get('enabled').checked,false);assert.ok(s.find('Telecamera già configurata: dati del QR preparati per l’aggiornamento. Controlla i campi, prova il collegamento e premi Salva telecamera.'));
  s.nodes.get('ip-camera-form').onsubmit({preventDefault(){}});const saved=s.network.find(call=>call.url==='/api/ip-cameras'&&call.body);assert.equal(saved.body.id,existing.id);assert.equal(saved.body.provider,'hikvision');assert.equal(saved.body.password,'');assert.equal(saved.body.clear_password,false);for(let i=0;i<10;i++)await Promise.resolve();
 }
});
test('a QR RTSP URL preserves an explicit nonstandard video port for a new or existing camera',async()=>{
 for(const existing of [null,{...row,id:'existing-hik',provider:'hikvision',has_password:true,username:'fixture-existing'}]){
  const s=setup(()=>({items:existing?[existing]:[]}));await open(s);s.context.window.ngCameraEnrollment.decodePhoto=async()=>s.context.window.ngCameraEnrollment.qrHints('rtsp://fixture-local:fixture%40secret@192.168.10.12:8554/stream1');const photo=s.walk(s.nodes.get('ip-camera-form')).find(node=>node.type==='file');photo.files=[{type:'image/png',size:100}];await photo.onchange();assert.equal(s.fields.get('port').value,'8554');assert.equal(s.fields.get('username').value,'fixture-local');assert.equal(s.fields.get('password').value,'fixture@secret');assert.equal(s.fields.get('provider').value,existing?'hikvision':'generic');assert.equal(s.network.length,1);assert.equal(s.stored.size,0);
 }
});

// Aggiunta guidata: ricerca SADP, credenziali o QR, rilevamento sul server e conferma esplicita.
const labelFixture=JSON.parse(fs.readFileSync(path.join(__dirname,'..','fixtures','test_qr_label_fixture.json'),'utf8'));
const FAKE_SERIAL='CS-X0-TEST-00000000000000AAAATE0000001';
const sadpRow={host:'192.168.10.13',port:'554',onvif_port:'80',model:'CS-X0-TEST',label:'CS-X0-TEST',manufacturer:'EZVIZ',provider:'hikvision',protocols:['onvif','sadp'],configured:false,serial:FAKE_SERIAL,mac:'02:00:00:00:00:03',lenses:2,firmware:'V5.3.8build 260101',activated:true};
const PIXEL='data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////wgALCAABAAEBAREA/8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxA=';
function detected(overrides={}){return {state:'ready',existing:'',quality:'sub',message:'Configurazione rilevata.',
 proposal:{label:'EZVIZ X0',host:sadpRow.host,port:'554',onvif_port:'80',provider:'hikvision',model:'CS-X0-TEST',mode:'compatible',paths:'/Streaming/Channels/102, /Streaming/Channels/202',username:'admin',enabled:true,note:'Aggiunta guidata: 2 obiettivi · microSD · PTZ · audio'},
 streams:[1,2].map(lens=>({lens,main:`/Streaming/Channels/${lens}01`,sub:`/Streaming/Channels/${lens}02`,main_ok:true,sub_ok:true,codecs:['H265']})),
 device:{manufacturer:'EZVIZ',model:'CS-X0-TEST',firmware:'5.3.8',serial:FAKE_SERIAL,lenses:2},
 capabilities:{microsd:'present',motion:'unknown',ptz:'yes',audio:'yes',talk:'yes'},
 checks:[{name:'Accesso nativo (porta 8000)',ok:true},{name:'ONVIF (porta 80)',ok:true},{name:'RTSP (porta 554)',ok:true}],
 snapshots:[{lens:1,image:PIXEL},{lens:2,image:'javascript:alert(1)'}],...overrides};}
const wizardPassword=s=>s.walk(s.nodes.get('ip-camera-form')).find(n=>n.tagName==='input'&&n.type==='password');
const wizardUser=s=>s.walk(s.nodes.get('ip-camera-form')).find(n=>n.tagName==='input'&&n.type==='text'&&n.autocomplete==='off');
const settle=async()=>{for(let i=0;i<20;i++)await Promise.resolve();};

test('an EZVIZ label QR yields serial and verification code separately, never as a password',()=>{
 const {api}=helperContext();
 const hint=api.qrHints(labelFixture.text);
 assert.deepEqual({...hint},{serial:'TE0000001',model:'CS-X0-TEST',verification_code:'ABCDEF',manufacturer:'EZVIZ',provider:'hikvision'});
 assert.equal(hint.password,undefined);assert.equal(hint.username,undefined);assert.equal(hint.host,undefined);
 for(const raw of ['TE0000001 ABCDEF','www.ezviz.com\nCS-X0-TEST\nTE0000001'])assert.equal(api.qrHints(raw).serial,'TE0000001');
 for(const raw of ['ABCDEF\nCS-X0-TEST','TE0000001 a b c','<b>TE0000001 ABCDEF</b>'])assert.equal(api.deviceLabel(raw),null);
 assert.throws(()=>api.qrHints('WIFI:T:WPA;S:fixture;P:fixture-secret;;'),/Wi-Fi/);
 assert.deepEqual(api.matchSerial([{serial:FAKE_SERIAL},{serial:'CS-X0-TEST-0000AAAAZZ0000002'},{}],'TE0000001').map(i=>i.serial),[FAKE_SERIAL]);
 assert.equal(api.matchSerial([{serial:FAKE_SERIAL}],'te0000001').length,0);
});
test('the real offline decoder reads the synthetic EZVIZ label without uploading the photo',async()=>{
 const scale=4,width=labelFixture.matrix[0].length*scale,height=labelFixture.matrix.length*scale,data=new Uint8ClampedArray(width*height*4);
 for(let y=0;y<height;y++)for(let x=0;x<width;x++){const v=labelFixture.matrix[Math.floor(y/scale)][Math.floor(x/scale)]==='1'?0:255,i=(y*width+x)*4;data[i]=data[i+1]=data[i+2]=v;data[i+3]=255;}
 const requests=[],image={width,height,close(){}},canvas={getContext:()=>({drawImage(){},getImageData:()=>({data,width,height})})};
 const context={window:{jsQR},URL,Uint8ClampedArray,document:{createElement:()=>canvas},createImageBitmap:async()=>image,fetch:(...a)=>{requests.push(a);throw Error('no upload');}};
 vm.createContext(context);vm.runInContext(helpers,context);
 const hint=await context.window.ngCameraEnrollment.decodePhoto({type:'image/jpeg',size:5000});
 assert.equal(hint.serial,'TE0000001');assert.equal(hint.verification_code,'ABCDEF');assert.equal(requests.length,0);
});
test('guided enrollment asks only for credentials, previews the detection and saves only after confirmation',async()=>{
 const s=setup((url,body)=>url==='/api/ip-cameras'&&!body?{items:[]}:url==='/api/ip-cameras/discover'?{state:'ready',items:[sadpRow]}:url==='/api/ip-cameras/autoconfigure'?detected():url==='/api/ip-cameras'?{ok:true,id:'new-id'}:{});
 await open(s);await s.find('⌕ Cerca nella rete locale').onclick();
 assert.ok(s.find('MAC 02:00:00:00:00:03 · 2 obiettivi · V5.3.8build 260101'));assert.ok(s.find('ONVIF · SADP'));
 s.find('Configura automaticamente').onclick();
 assert.equal(wizardUser(s).value,'admin');assert.equal(wizardPassword(s).value,'');
 await s.find('Rileva configurazione').onclick();assert.equal(s.network.filter(c=>c.url==='/api/ip-cameras/autoconfigure').length,0,'no request without a password');
 wizardPassword(s).value='fixture-local-secret';await s.find('Rileva configurazione').onclick();await settle();
 const request=s.network.find(c=>c.url==='/api/ip-cameras/autoconfigure');
 assert.deepEqual({...request.body},{host:sadpRow.host,username:'admin',password:'fixture-local-secret',id:'',provider:'hikvision',onvif_port:'80'});
 const images=s.walk(s.nodes.get('ip-camera-form')).filter(n=>n.tagName==='img');assert.equal(images.length,1);assert.equal(images[0].src,PIXEL);
 assert.ok(s.find('Principale /Streaming/Channels/201 ✓ · secondario /Streaming/Channels/202 ✓ · H265'));
 assert.ok(s.find('microSD presente · PTZ · rilevamento movimento non dichiarato · audio'));
 assert.equal(s.network.filter(c=>c.url==='/api/ip-cameras'&&c.body).length,0,'detection never saves');
 const quality=s.walk(s.nodes.get('ip-camera-form')).find(n=>n.tagName==='select'&&n.children.some(o=>o.value==='main'));quality.value='main';
 await s.find('Conferma e salva').onclick();await settle();
 const saved=s.network.find(c=>c.url==='/api/ip-cameras'&&c.body);
 assert.equal(saved.body.id,'');assert.equal(saved.body.paths,'/Streaming/Channels/101, /Streaming/Channels/201');assert.equal(saved.body.password,'fixture-local-secret');
 assert.equal(saved.body.provider,'hikvision');assert.equal(saved.body.label,'EZVIZ X0');assert.equal(saved.body.enabled,true);
 assert.equal(wizardPassword(s).value,'');assert.equal(s.stored.size,0);assert.doesNotMatch(JSON.stringify([...s.stored.values()]),/fixture-local-secret/);
});
test('wrong credentials are reported in Italian and nothing is saved',async()=>{
 const message='Credenziali rifiutate dalla telecamera: controlla utente e password dell’account locale.';
 const s=setup((url,body)=>url==='/api/ip-cameras'&&!body?{items:[]}:url==='/api/ip-cameras/discover'?{items:[sadpRow]}:{state:'error',kind:'credentials',message});
 await open(s);await s.find('⌕ Cerca nella rete locale').onclick();s.find('Configura automaticamente').onclick();wizardPassword(s).value='fixture-wrong';
 await s.find('Rileva configurazione').onclick();await settle();
 assert.ok(s.find(message));assert.equal(wizardPassword(s).focused,true);assert.equal(s.find('Conferma e salva'),undefined);
 assert.equal(s.network.filter(c=>c.url==='/api/ip-cameras'&&c.body).length,0);
});
test('a label QR matches the SADP serial, offers the verification code only on request and closing forgets it',async()=>{
 const s=setup((url,body)=>url==='/api/ip-cameras'&&!body?{items:[]}:url==='/api/ip-cameras/discover'?{state:'ready',items:[{...sadpRow,host:'192.168.10.14',serial:'CS-X0-TEST-0000AAAAZZ0000002'},sadpRow]}:url==='/api/ip-cameras/autoconfigure'?detected():{});
 await open(s);s.context.window.ngCameraEnrollment.decodePhoto=async()=>s.context.window.ngCameraEnrollment.qrHints(labelFixture.text);
 const photo=s.walk(s.nodes.get('ip-camera-form')).find(n=>n.type==='file');photo.files=[{type:'image/jpeg',size:100}];await photo.onchange();await settle();
 assert.ok(s.network.some(c=>c.url==='/api/ip-cameras/discover'),'the serial triggers a LAN search');
 assert.ok(s.find('Aggiunta guidata · CS-X0-TEST · 192.168.10.13'));assert.equal(wizardPassword(s).value,'');
 assert.equal(s.network.filter(c=>c.url==='/api/ip-cameras/autoconfigure').length,0,'reading the QR never contacts the camera');
 assert.doesNotMatch(JSON.stringify(s.network),/ABCDEF/);
 s.find('Usa il codice di verifica come password').onclick();assert.equal(wizardPassword(s).value,'ABCDEF');assert.equal(wizardUser(s).value,'admin');
 await s.find('Rileva configurazione').onclick();await settle();
 assert.equal(s.network.find(c=>c.url==='/api/ip-cameras/autoconfigure').body.password,'ABCDEF');
 assert.equal(s.network.filter(c=>c.url==='/api/ip-cameras'&&c.body).length,0,'nothing saved without confirmation');
 s.nodes.get('camera-config').close();assert.equal(wizardPassword(s).value,'');assert.equal(s.find('Conferma e salva'),undefined);assert.equal(s.stored.size,0);
});
test('an unmatched label serial does not open the guided panel or invent an address',async()=>{
 const s=setup((url,body)=>url==='/api/ip-cameras'&&!body?{items:[]}:{state:'ready',items:[{...sadpRow,serial:'CS-X0-TEST-0000AAAAZZ0000002'}]});
 await open(s);s.context.window.ngCameraEnrollment.decodePhoto=async()=>s.context.window.ngCameraEnrollment.qrHints(labelFixture.text);
 const photo=s.walk(s.nodes.get('ip-camera-form')).find(n=>n.type==='file');photo.files=[{type:'image/jpeg',size:100}];await photo.onchange();await settle();
 assert.equal(s.fields.get('host').value,'');assert.equal(s.fields.get('password').value,'');
 assert.ok(s.walk(s.nodes.get('ip-camera-form')).some(n=>typeof n.textContent==='string'&&n.textContent.startsWith('Nessuna telecamera con il seriale del QR')));
 assert.ok(s.walk(s.nodes.get('ip-camera-form')).find(n=>n.className==='camera-wizard').hidden);
});
test('an existing camera is previewed with its saved password and the update keeps the record',async()=>{
 const existing={...sadpRow,id:'existing-hik',label:'Ingresso esistente',has_password:true,username:'fixture-existing',note:'Nota esistente',mode:'direct',enabled:false,paths:'/Streaming/Channels/102, /Streaming/Channels/202'};
 const s=setup((url,body)=>url==='/api/ip-cameras'&&!body?{items:[existing]}:url==='/api/ip-cameras/discover'?{items:[{...sadpRow,configured:true}]}:url==='/api/ip-cameras/autoconfigure'?detected({existing:'existing-hik',proposal:{...detected().proposal,label:'Ingresso esistente'}}):{ok:true,id:'existing-hik'});
 await open(s);await s.find('⌕ Cerca nella rete locale').onclick();s.find('Rileva di nuovo (anteprima)').onclick();
 assert.equal(wizardUser(s).value,'fixture-existing');assert.equal(wizardPassword(s).placeholder,'Lascia vuoto per usare la password salvata');
 await s.find('Rileva configurazione').onclick();await settle();
 const request=s.network.find(c=>c.url==='/api/ip-cameras/autoconfigure').body;assert.equal(request.id,'existing-hik');assert.equal(request.password,'');
 await s.find('Conferma e salva').onclick();await settle();
 const saved=s.network.find(c=>c.url==='/api/ip-cameras'&&c.body).body;
 assert.equal(saved.id,'existing-hik');assert.equal(saved.password,'');assert.equal(saved.clear_password,false);assert.equal(saved.note,'Nota esistente');assert.equal(saved.mode,'direct');assert.equal(saved.enabled,false);
});
test('cancelling a running detection asks the server to stop and ignores the late answer',async()=>{
 let finish;const pending=new Promise(resolve=>finish=resolve);
 const s=setup((url,body)=>url==='/api/ip-cameras'&&!body?{items:[]}:url==='/api/ip-cameras/discover'?{items:[sadpRow]}:body?.action==='cancel'?{state:'cancelled'}:url==='/api/ip-cameras/autoconfigure'?pending:{});
 await open(s);await s.find('⌕ Cerca nella rete locale').onclick();s.find('Configura automaticamente').onclick();wizardPassword(s).value='fixture-local-secret';
 const work=s.find('Rileva configurazione').onclick();await settle();
 s.walk(s.nodes.get('ip-camera-form')).find(n=>n.textContent==='Annulla').onclick();
 finish(detected());await work;await settle();
 assert.equal(s.network.at(-1).body.action,'cancel');assert.equal(s.find('Conferma e salva'),undefined);assert.equal(wizardPassword(s).value,'');
});
