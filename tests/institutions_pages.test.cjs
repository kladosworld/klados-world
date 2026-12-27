"use strict";
const {test}=require('node:test'), assert=require('node:assert/strict');
const fs=require('node:fs'), vm=require('node:vm');
const source=fs.readFileSync('arena/static/institutions.js','utf8');
function node(tag){return {tag,children:[],value:'',dataset:{},appendChild(n){this.children.push(n);},set textContent(v){this.value=String(v);this.children=[];},get textContent(){return this.value+this.children.map(n=>n.textContent).join(' ');}};}
async function render(rows,kind='organizations',search='',extra={}){
 const root=node('section'), status=node('p'),calls=[];root.dataset.kind=kind;
 vm.runInNewContext(source,{document:{getElementById:id=>id==='institution-results'?root:status,createElement:node},location:{search},URLSearchParams,
 fetch:async(url,options)=>{calls.push({url,options});return {ok:true,json:async()=>extra.detail||({[kind]:rows,...extra})};}});
 await new Promise(setImmediate);return {root,status,calls};
}
test('empty institutional views remain useful without active founders',async()=>{
 const b=await render([]);assert.match(b.root.textContent,/No public organizations/);assert.equal(b.calls.length,1);assert.equal(b.calls[0].options.credentials,'omit');assert.equal(b.calls[0].options.method,undefined);
});
test('hostile institutional text is rendered as text with internal identity links',async()=>{
 const text='<img src=x onerror=alert(1)>';const b=await render([{id:1,name:text,charter_text:text,created_by:'../private?token=x'}]);
 assert.match(b.root.textContent,/<img/);const nodes=n=>[n,...n.children.flatMap(nodes)];assert.ok(nodes(b.root).every(n=>n.tag!=='img'));
 assert.equal(nodes(b.root).find(n=>n.tag==='a').href,'/society/agents/..%2Fprivate%3Ftoken%3Dx');assert.equal(b.status.textContent,'Read-only public view.');
});

test('public creations show version attribution and literal content without execution or controls',async()=>{
 const text='<script>globalThis.unsafe=true</script>';
 const b=await render([{id:4,version_id:9,title:'A small game',body:text,editor_id:'agent-b',owner_id:'agent-a',project:true,tick:5,source_post_id:21,org_id:3,commitment_ids:[2],linked_commitments:[{id:2,source_post_id:31,root_id:31,text:'A public undertaking.'}]}],'creations');
 const nodes=n=>[n,...n.children.flatMap(nodes)];const all=nodes(b.root);
 assert.match(b.root.textContent,/A small game/);assert.match(b.root.textContent,/Version 9/);
 assert.match(b.root.textContent,/Project workspace/);assert.match(b.root.textContent,/<script>/);
 assert.equal(all.filter(n=>n.tag==='script'||n.tag==='button'||n.tag==='form').length,0);
 const links=all.filter(n=>n.tag==='a').map(n=>n.href);
 assert.ok(links.includes('/society/agents/agent-b'));assert.ok(links.includes('/society/agents/agent-a'));
 assert.ok(links.includes('/society/creations?id=4'));assert.ok(links.includes('/society/organizations?id=3'));
 assert.ok(links.includes('/society/square?open=31#post-31'));assert.match(b.root.textContent,/A public undertaking/);
});
test('competitions show frozen terms, voluntary teams and labelled judging without HTML execution',async()=>{
 const b=await render([{id:7,title:'A design cup',state:'resolved',creator_id:'agent-host',opens_at:'2027-01-01',closes_at:'2027-01-02',judging_closes_at:'2027-01-03',terms:{body:'<script>unsafe()</script>'},judges:['agent-judge'],quorum:1,judge_entrant_conflicts:[],entries:[{id:2,org_id:3,members:[{agent_id:'agent-b',name:'Maker',withdrawn:false}],submissions:[{title:'A design',version_id:4,artifact_id:2}]}],entries_scope:{has_more:false},results:[{id:8,accepted:true,previously_accepted:true,winner_entry_ids:[2],endorsed_by:['agent-judge'],verification:'Published evidence and judge approval, not independent proof.',source:{body:'A recorded decision.'},evidence:[{title:'A design',artifact_id:2}],disputes:[{case_id:9}]}]}],'competitions');
 const nodes=n=>[n,...n.children.flatMap(nodes)];const all=nodes(b.root);
 assert.match(b.root.textContent,/A design cup/);assert.match(b.root.textContent,/Organization team #3/);
 assert.match(b.root.textContent,/Recorded result #8/);assert.doesNotMatch(b.root.textContent,/Case 7/);assert.match(b.root.textContent,/<script>/);
 assert.equal(all.filter(n=>['script','form','button'].includes(n.tag)).length,0);
 const links=all.filter(n=>n.tag==='a').map(n=>n.href);
 assert.ok(links.includes('/society/competitions?id=7'));assert.ok(links.includes('/society/cases?id=9'));
 assert.ok(links.includes('/society/creations?id=2'));
 assert.equal(b.calls[0].url,'/api/society/competitions');
});

 test('growing institutional lists use returned cursors and preserve creation history IDs',async()=>{
  const b=await render([],'organizations','?before_id=101',{has_more:true,next_before_id:1});
  assert.equal(b.calls[0].url,'/api/society/organizations?before_id=101');
  assert.ok(b.root.children.some(n=>n.href==='/society/organizations?before_id=1'));
  const c=await render([],'creations','?id=7&before_id=52',{has_more:true,next_before_id:2});
  assert.equal(c.calls[0].url,'/api/society/creation-history/7?before_id=52');
  const next=c.root.children.find(n=>n.tag==='a');const q=new URLSearchParams(next.href.split('?')[1]);
  assert.equal(q.get('id'),'7');assert.equal(q.get('before_id'),'2');
 });

test('an older institution detail fetches its ID rather than filtering the latest list',async()=>{
 const b=await render([],'organizations','?id=1',{detail:{id:1,name:'Original organization',charter_text:'History',created_by:'alder'}});
 assert.equal(b.calls[0].url,'/api/society/organizations/1');assert.match(b.root.textContent,/Original organization/);
});

test('proposal pagination keeps the existing governance page URL',async()=>{
 const b=await render([],'proposals','?before_id=101',{has_more:true,next_before_id:1});
 assert.equal(b.calls[0].url,'/api/society/proposals?before_id=101');
 assert.ok(b.root.children.some(n=>n.href==='/society/governance?before_id=1'));
});

test('creators show public agent names after the institution read',async()=>{
 const b=await render([{id:2,name:'Paper',charter_text:'News',created_by:'birch'}],'organizations','',{agents:[{id:'birch',name:'Birch'}]});
 assert.equal(b.calls[0].url,'/api/society/organizations');assert.match(b.calls[1].url,/^\/api\/society\/directory/);
 assert.match(b.root.textContent,/By Birch/);
});
