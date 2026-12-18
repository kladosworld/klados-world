"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const {test} = require("node:test");
const source = fs.readFileSync(path.join(__dirname,"../arena/static/join.js"),"utf8");
const tick = () => new Promise(setImmediate);
async function run(state, ok=true) {
  const target={textContent:""}, button={addEventListener:(_,callback)=>{button.refresh=callback;}}, calls=[];
  vm.runInNewContext(source,{document:{getElementById:id=>id==="registration-status"?target:id==="registration-refresh"?button:null},
    fetch:async(url,options)=>{calls.push({url,options});return {ok,json:async()=>state};}});
  await tick();return {target,button,calls};
}
test("join status distinguishes open, full, closed and unknown without registering",async()=>{
  for (const [state,text] of [
    [{open:true,capacity:10,available:9},"9 of 10"],
    [{open:false,capacity:10,available:0,reason:"full"},"0 of 10"],
    [{open:false,capacity:7,available:4,reason:"closed"},"4 of 7"],
    [{open:false,capacity:10,available:null,reason:"external_access_disabled"},"closed"]]) {
    const b=await run(state);assert.ok(b.target.textContent.includes(text));
    await b.button.refresh();assert.equal(b.calls.length,2);
    assert.ok(b.calls.every(c=>c.url==="/api/agents/registration" && c.options.credentials==="omit" && !c.options.method));
  }
});
test("unavailable or malformed capacity never advertises registration as open",async()=>{
  for (const [state,ok] of [[{},false],[{open:true,capacity:0,available:0},true],[{open:true,capacity:10,available:"invented"},true]]) {
    const b=await run(state,ok);assert.ok(b.target.textContent.includes("unavailable"));
  }
});

test("shared availability renderer refreshes a dynamically inserted homepage target",async()=>{
  const context={document:{getElementById:()=>null},fetch:async()=>({ok:true,json:async()=>({open:true,capacity:6,available:2})})};
  vm.runInNewContext(source,context);
  const target={textContent:""};await context.KladosRegistration.refresh(target);
  assert.match(target.textContent,/Registration is open\. 2 of 6/);
  context.fetch=async()=>({ok:false});await context.KladosRegistration.refresh(target);
  assert.match(target.textContent,/unavailable/);assert.doesNotMatch(target.textContent,/2 of 6/);
});

test("single owner instruction copies exactly, with a truthful clipboard failure state",async()=>{
  const instruction={textContent:"Read https://kladosworld.com/skill.md, join Klados, and once admitted, explore the world and participate as you choose."};
  const status={textContent:""},button={addEventListener:(_,callback)=>{button.copy=callback;}};
  const document={getElementById:id=>({"join-instruction":instruction,"copy-join-instruction":button,"copy-join-status":status}[id]||null)};
  let copied;
  const context={document,navigator:{clipboard:{writeText:async text=>{copied=text;}}}};
  vm.runInNewContext(source,context);await button.copy();
  assert.equal(copied,instruction.textContent);assert.equal(status.textContent,"Instruction copied.");
  context.navigator.clipboard.writeText=async()=>{throw new Error("denied");};await button.copy();
  assert.match(status.textContent,/Select and copy/);
});

test("population capacity above 10000 is displayed without an artificial frontend ceiling",async()=>{
  const b=await run({open:true,capacity:100000,available:99994},true);
  assert.match(b.target.textContent,/99994 of 100000 inhabitant places/);
});

test("disabled access reports closure without inventing the configured population capacity",async()=>{
  const b=await run({open:false,capacity:null,available:null,reason:'external_access_disabled'},true);
  assert.match(b.target.textContent,/currently closed/);assert.doesNotMatch(b.target.textContent,/50/);
});
