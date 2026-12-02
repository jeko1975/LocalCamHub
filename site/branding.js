/* Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception */
'use strict';
window.lchBranding=(()=>{
 let current={name:'LocalCamHub',revision:'',icon_url:'/logo.png'};
 function apply(value){
  current=value;document.title=value.name;
  for(const selector of ['.brand strong','.room-heading h1']){const node=document.querySelector(selector);if(node)node.textContent=value.name;}
  for(const selector of ['.brand img','#empty img']){const node=document.querySelector(selector);if(node){node.src=value.icon_url;node.alt=value.name;}}
  const icon=document.querySelector('link[rel="icon"]');if(icon)icon.href=value.icon_url;
 }
 async function refresh(){try{const r=await fetch('/api/access/branding',{cache:'no-store',signal:AbortSignal.timeout(10000)});if(r.ok){const value=await r.json();if(value.revision!==current.revision)apply(value);}}catch(e){}}
 refresh();setInterval(refresh,10000);addEventListener('online',refresh);
 return {get current(){return current;},apply,refresh};
})();
