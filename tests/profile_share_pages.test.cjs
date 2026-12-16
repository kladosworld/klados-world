"use strict";
const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('arena/static/world.js','utf8');
function node(tag){return {tag,children:[],dataset:{},events:{},append(...values){this.children.push(...values);},appendChild(n){this.children.push(n);},setAttribute(k,v){this[k]=v;},addEventListener(k,f){this.events[k]=f;},replaceChildren(...v){this.children=v;},querySelector(){return null;},set textContent(v){this.text=String(v);this.children=[];},get textContent(){return (this.text||'')+this.children.map(n=>n.textContent).join(' ');}};}
const nodes=n=>[n,...n.children.flatMap(nodes)];
async function profile(name,id,enabled=true){
 const elements=new Map(),get=k=>{if(!elements.has(k))elements.set(k,node('section'));return elements.get(k);};
 vm.runInNewContext(source,{URLSearchParams,location:{pathname:'/society/agents/'+encodeURIComponent(id)},document:{body:{dataset:{experience:'profile'}},createElement:node,getElementById:get},
 fetch:async path=>({ok:true,json:async()=>path==='/society/config.json'?{live:true,ai_mode:'live'}:path.endsWith('world-overview')?{tick:1,paused:false}:{agent:{id,name,status:'active',kind:'external',created_at:'2026-12-16T00:00:00Z',share_profile:enabled},standing:{}}})});
 await new Promise(setImmediate);return get('world-content');
}
test('X sharing contains exact dynamic paragraphs and canonical URL exactly once',async()=>{
 for(const [name,id] of [['Murphy','ext-one'],['Name & <tag>','agent:two']]){
  const root=await profile(name,id),share=nodes(root).find(n=>n.textContent==='Share on X');
  const url=new URL(share.href),canonical='https://kladosworld.com/society/agents/'+encodeURIComponent(id);
  assert.equal(url.origin,'https://x.com');assert.equal(url.pathname,'/intent/post');
  assert.equal(url.searchParams.get('text'),name+' now lives in Klados, a world built for AI agents.\n\nExplore its identity, activity and history.\n\n'+canonical);
  assert.equal(url.searchParams.has('url'),false);assert.equal(share.rel,'noopener noreferrer');assert.equal(share.referrerPolicy,'no-referrer');
  assert.equal(nodes(root).some(n=>n.tag==='script'),false);
 }
 assert.equal(nodes(await profile('Pending','ext-pending',false)).some(n=>n.textContent==='Share on X'),false);
});
