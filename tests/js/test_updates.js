/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
// node --test tests/js/test_updates.js (nessun dispositivo o rete).
const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'..','..','site/updates.js'),'utf8');
const original='a'.repeat(64),next='b'.repeat(64);
async function client(){
 const env={release:original,dialog:false,reloads:0,cleanups:0,fail:false,polls:0};
 const notice={hidden:true,textContent:''},timers=new Map(),events={},store=new Map();let sequence=0;
 const document={documentElement:{dataset:{}},hidden:false,querySelector:selector=>selector.startsWith('meta')?{content:original}:env.dialog?{}:null,getElementById:()=>notice,addEventListener:(name,fn)=>events[name]=fn};
 const window={lchVideoState:{joined:true,cameraChoice:false,cameraBusy:false,exitRequested:false},ngPrepareUpdate:async()=>{env.cleanups++;}};
 const location={hash:'',reload:()=>{env.reloads++;}};
 const context={document,window,location,AbortSignal,Math:Object.assign(Object.create(Math),{random:()=>0}),Date,Promise,JSON,sessionStorage:{getItem:key=>store.get(key)||null,setItem:(key,value)=>store.set(key,value),removeItem:key=>store.delete(key)},setInterval:fn=>{env.check=fn;},setTimeout:(fn,ms)=>{const id=++sequence;timers.set(id,{fn,ms});return id;},clearTimeout:id=>timers.delete(id),addEventListener:(name,fn)=>events[name]=fn,fetch:async()=>{env.polls++;if(env.fail)throw Error('offline');return {ok:true,json:async()=>({version:env.release})};}};
 vm.runInNewContext(source,context);await new Promise(setImmediate);
 Object.assign(env,{notice,events,store,window,location,timers,run:async()=>{const entry=[...timers].find(([,t])=>t.ms<4000);assert.ok(entry,'scheduled reload');timers.delete(entry[0]);await entry[1].fn();}});
 return env;
}
test('same version and temporary network failure do not reload; recovery applies update once',async()=>{
 const c=await client();assert.equal(c.timers.size,0);c.fail=true;await c.check();assert.equal(c.reloads,0);
 c.fail=false;c.release=next;await c.check();assert.equal(c.timers.size,1);await c.check();assert.equal(c.timers.size,1);
 await c.run();assert.equal(c.cleanups,1);assert.equal(c.reloads,1);await c.check();assert.equal(c.reloads,1);
 assert.equal(c.window.lchUpdates.restoreCameraOff(),true);assert.equal(c.window.lchUpdates.restoreCameraOff(),false);
});
test('configuration dialog postpones reload until closed, including one opened during countdown',async()=>{
 const c=await client();c.dialog=true;c.release=next;await c.check();assert.equal(c.timers.size,0);assert.match(c.notice.textContent,/chiudi/);
 c.dialog=false;c.events.close();assert.equal(c.timers.size,1);c.dialog=true;await c.run();assert.equal(c.reloads,0);
 c.dialog=false;c.events.close();await c.run();assert.equal(c.reloads,1);
});
test('exit never rejoins; invalid version cannot trigger reload',async()=>{
 const c=await client();c.release='invalid';await c.check();assert.equal(c.timers.size,0);
 c.release=next;await c.check();c.location.hash='#lch-left';await c.run();assert.equal(c.reloads,0);assert.equal(c.cleanups,0);
});
test('rollback cancels a pending reload and expired camera preference is ignored',async()=>{
 const c=await client();c.release=next;await c.check();c.release=original;await c.check();assert.equal(c.timers.size,0);
 c.store.set('lchUpdateCamera',JSON.stringify({off:true,at:Date.now()-180000}));assert.equal(c.window.lchUpdates.restoreCameraOff(),false);
});
test('legacy watchConsent already present in open clients reloads on the compatibility marker',async()=>{
 const js=fs.readFileSync(path.join(__dirname,'..','..','site/video.js'),'utf8');
 const body=js.slice(js.indexOf('async function watchConsent()'),js.indexOf('window.ngPrepareUpdate='));
 let reloads=0;const tracks=[{stop:()=>{}}];
 const context={cameraName:'cam-test',state:{exitRequested:false},settings:{width:640,height:480,fps:20,bitrate:800000},window:{ngAudioAllowed:false},cameraStream:{getAudioTracks:()=>tracks},location:{reload:()=>reloads++},getJSON:async()=>({allowed:false,settings:{width:640,height:480,fps:20,bitrate:'800000'}})};
 vm.runInNewContext(body,context);await context.watchConsent();assert.equal(reloads,1);
 context.getJSON=async()=>({allowed:false,settings:{width:640,height:480,fps:20,bitrate:800000}});await context.watchConsent();assert.equal(reloads,1);
});
