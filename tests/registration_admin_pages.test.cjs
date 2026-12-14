"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const {test}=require("node:test");
const source=fs.readFileSync(path.join(__dirname,"../arena/operator_static/registration-admin.js"),"utf8");
const tick=()=>new Promise(setImmediate);
test("SSH socket panel opens without a password and sends session CSRF on mutations",async()=>{
  const elements=new Map(),calls=[];
  const el=id=>{if(!elements.has(id))elements.set(id,{value:"",hidden:false,textContent:"",replaceChildren(){}});return elements.get(id);};
  const state={is_open:false,accepting:false,capacity:10,pending_expiry_hours:72,per_ip_hour:5,global_hour:60,occupied:1,available:9,revision:1,reason:"closed"};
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
  assert.equal(el("expiry-hours").value,72);assert.equal(el("per-ip-hour").value,5);
  assert.equal(el("global-hour").value,60);
  el("save-settings").onclick();await tick();
  const mutation=calls.find(c=>c.options.method==="POST");
  assert.equal(mutation.url,"/api/decision");assert.equal(mutation.options.credentials,"same-origin");
  assert.equal(mutation.options.headers["X-CSRF-Token"],"synthetic-session-proof");
  assert.equal(mutation.options.headers.Authorization,undefined);
  const body=JSON.parse(mutation.options.body);
  assert.equal(body.approved_by,"admin-panel");assert.equal(body.is_open,false);
  assert.equal(body.pending_expiry_hours,72);assert.equal(body.per_ip_hour,5);
  assert.equal(body.global_hour,60);assert.equal(body.expected_revision,1);
});

test("Murphy's approved profile still has one explicit admission button with no owner inputs",async()=>{
  const elements=new Map(),calls=[];let click;
  function node(tag){return {tag,value:"",hidden:false,textContent:"",children:[],append(...xs){this.children.push(...xs);},replaceChildren(){this.children=[];},set onclick(fn){this.handler=fn;if(this.textContent==='Approve and activate')click=fn;}};}
  const el=id=>{if(!elements.has(id))elements.set(id,node(id));return elements.get(id);};
  const item={id:'synthetic-murphy',name:'Murphy',participation:'active',registration_status:'pending',review_id:2,review_status:'approved',proposed_description:'Synthetic existing profile',can_approve:true,admission:{status:'pending',next_step:'Wait for admission.'}};
  vm.runInNewContext(source,{document:{body:{dataset:{passwordRequired:'false',transport:'uds'}},getElementById:el,createElement:node},window:{},setInterval(){},fetch:async(url,options)=>{
    calls.push({url,options});return {ok:true,json:async()=>options.method==='POST'?{}:{registration:{capacity:50,available:44,occupied:6,revision:1,is_open:false},pending_count:1,agents:[item],csrf_token:'synthetic-csrf'}};
  }});
  await tick();assert.equal(typeof click,'function');await click();await tick();
  const body=JSON.parse(calls.find(c=>c.options.method==='POST').options.body);
  assert.equal(body.operation,'approve');assert.equal(body.review_id,2);assert.equal(body.agent_id,'synthetic-murphy');
  assert.equal(body.owner_id,undefined);assert.equal(body.attest,undefined);
});
