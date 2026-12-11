"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const {test}=require("node:test");
const source=fs.readFileSync(path.join(__dirname,"../arena/operator_static/registration-admin.js"),"utf8");
const tick=()=>new Promise(setImmediate);
test("SSH socket panel opens without a password and sends session CSRF on mutations",async()=>{
  const elements=new Map(),calls=[];
  const el=id=>{if(!elements.has(id))elements.set(id,{value:"",hidden:false,textContent:"",replaceChildren(){}});return elements.get(id);};
  const state={accepting:false,capacity:10,occupied:1,available:9,revision:1,reason:"closed"};
  vm.runInNewContext(source,{document:{body:{dataset:{passwordRequired:"false",transport:"uds"}},getElementById:el},
    window:{Notification:{permission:"default"}},setInterval(){},
    fetch:async(url,options)=>{
      calls.push({url,options});
      if(options.method==="POST"){state.accepting=JSON.parse(options.body).is_open;return {ok:true,json:async()=>({})};}
      return {ok:true,json:async()=>({registration:{...state},pending_count:0,agents:[],csrf_token:"synthetic-session-proof"})};
    }});
  await tick();
  assert.equal(calls[0].url,"/api/status");assert.equal(calls[0].options.headers.Authorization,undefined);
  assert.equal(el("password-label").hidden,true);assert.equal(el("login").hidden,true);
  assert.equal(el("operator").value,"admin-panel");assert.equal(el("operator-label").hidden,true);
  el("reference").value="synthetic approval";
  el("open").onclick();await tick();
  const mutation=calls.find(c=>c.options.method==="POST");
  assert.equal(mutation.url,"/api/decision");assert.equal(mutation.options.credentials,"same-origin");
  assert.equal(mutation.options.headers["X-CSRF-Token"],"synthetic-session-proof");
  assert.equal(mutation.options.headers.Authorization,undefined);
  assert.equal(JSON.parse(mutation.options.body).approved_by,"admin-panel");
});
