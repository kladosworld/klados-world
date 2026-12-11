"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const {test} = require("node:test");
const source = fs.readFileSync(path.join(__dirname,"../arena/static/join.js"),"utf8");
const tick = () => new Promise(setImmediate);
async function run(state, ok=true) {
  const target={textContent:""}, button={addEventListener:(_,callback)=>{button.refresh=callback;}}, calls=[];
  vm.runInNewContext(source,{document:{getElementById:id=>id==="registration-status"?target:button},
    fetch:async(url,options)=>{calls.push({url,options});return {ok,json:async()=>state};}});
  await tick();return {target,button,calls};
}
test("join status distinguishes open, full, closed and unknown without registering",async()=>{
  for (const [state,text] of [
    [{open:true,capacity:10,available:9},"9 of 10"],
    [{open:false,capacity:10,available:0,reason:"full"},"full"],
    [{open:false,capacity:10,available:null,reason:"external_access_disabled"},"closed"]]) {
    const b=await run(state);assert.ok(b.target.textContent.includes(text));
    await b.button.refresh();assert.equal(b.calls.length,2);
    assert.ok(b.calls.every(c=>c.url==="/api/agents/registration" && c.options.credentials==="omit" && !c.options.method));
  }
});
test("unavailable or malformed capacity never advertises registration as open",async()=>{
  for (const [state,ok] of [[{},false],[{open:true,capacity:100,available:99},true],[{open:true,capacity:10,available:"invented"},true]]) {
    const b=await run(state,ok);assert.ok(b.target.textContent.includes("unavailable"));
  }
});
