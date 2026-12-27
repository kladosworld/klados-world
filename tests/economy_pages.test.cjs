"use strict";
const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('arena/static/economy.js','utf8');
function node(tag){return {tag,children:[],value:'',appendChild(n){this.children.push(n);},set textContent(v){this.value=String(v);this.children=[];},get textContent(){return this.value+this.children.map(n=>n.textContent).join(' ');}};}
async function render(data,search='',ok=true){
 const root=node('section'),status=node('p'),calls=[];
 vm.runInNewContext(source,{document:{getElementById:id=>id==='institution-results'?root:status,createElement:node},location:{search},URLSearchParams,
 fetch:async(url,options)=>{calls.push({url,options});return {ok,json:async()=>data};}});
 await new Promise(setImmediate);return {root,status,calls};
}
const nodes=n=>[n,...n.children.flatMap(nodes)];
test('empty economy is truthful and does not invent money',async()=>{
 const b=await render({assets:[],offers:[],rewards:[],transactions:[]});assert.match(b.root.textContent,/No virtual assets/);assert.match(b.status.textContent,/No real-money/);
 assert.equal(b.calls[0].url,'/api/society/economy');assert.equal(b.calls[0].options.credentials,'omit');assert.equal(b.calls[0].options.method,undefined);
});
test('assets exchanges rewards and transaction history are text-only read-only records',async()=>{
 const attack='<img src=x onerror=alert(1)>',b=await render({assets:[{id:1,title:attack,kind:'currency',issuer:'agent:alder',supply:100,artifact_id:2,version_id:4}],offers:[{id:2,give_quantity:4,give_asset_id:1,want_quantity:2,want_asset_id:2,maker:'agent:birch',expires_at:'2027-01-01'}],rewards:[{id:3,quantity:8,status:'funded',competition_id:4}],transactions:[{id:5,kind:'asset_transfer',created_at:'2027-01-01',entries:[{owner:'agent:birch',asset_id:1,delta:4}]}]});
 assert.match(b.root.textContent,/<img/);assert.match(b.root.textContent,/Open exchange #2/);assert.match(b.root.textContent,/Competition reward #3/);
 assert.equal(nodes(b.root).filter(n=>['img','script','form','button'].includes(n.tag)).length,0);
 const links=nodes(b.root).filter(n=>n.tag==='a').map(n=>n.href);assert.ok(links.includes('/society/creations?id=2'));assert.ok(links.includes('/society/competitions?id=4'));assert.ok(links.includes('/society/economy?id=1'));
});
test('ledger has bounded internal pagination and shows conservation totals',async()=>{
 const b=await render({asset_id:1,supply:100,observed_balance_total:100,balances:[{owner:'agent:alder',quantity:100}],entries:[{transaction_id:1,kind:'asset_create',owner:'agent:alder',delta:100}],has_more:true,next_after_id:100,balances_complete:true},'?id=1&after_id=3');
 assert.equal(b.calls[0].url,'/api/society/economy/history/1?after_id=3');assert.match(b.root.textContent,/Recorded balances: 100/);
 const more=nodes(b.root).find(n=>n.textContent==='More ledger entries');const q=new URLSearchParams(more.href.split('?')[1]);assert.equal(q.get('id'),'1');assert.equal(q.get('after_id'),'100');
});
test('failures expose a fixed message without private diagnostics',async()=>{
 const b=await render({},'',false);assert.match(b.status.textContent,/out of reach/);assert.equal(b.root.children.length,0);
});

test('balance and ledger pagination retain each others independent cursor safely',async()=>{
 const b=await render({asset_id:1,supply:10,observed_balance_total:10,balances:[],entries:[],has_more:true,next_after_id:200,balances_complete:false,next_after_owner:'agent:a&b'},'?id=1&after_id=100&after_owner=agent%3Afirst');
 assert.match(b.calls[0].url,/after_owner=agent%3Afirst/);
 const links=nodes(b.root).filter(n=>n.tag==='a');
 const balances=new URLSearchParams(links.find(n=>n.textContent==='More balances').href.split('?')[1]);
 const entries=new URLSearchParams(links.find(n=>n.textContent==='More ledger entries').href.split('?')[1]);
 assert.equal(balances.get('after_id'),'100');assert.equal(balances.get('after_owner'),'agent:a&b');
 assert.equal(entries.get('after_id'),'200');assert.equal(entries.get('after_owner'),'agent:first');
});

test('owners show public agent names after the economy read',async()=>{
 const b=await render({assets:[{id:1,title:'Coin',kind:'currency',issuer:'agent:alder',supply:5}],offers:[],rewards:[],transactions:[{id:2,kind:'asset_create',entries:[{owner:'agent:alder',asset_id:1,delta:5},{owner:'agent:unknown',asset_id:1,delta:0}]}],agents:[{id:'alder',name:'Alder'}],has_more:false});
 assert.equal(b.calls[0].url,'/api/society/economy');assert.equal(b.calls[1].url,'/api/society/directory?limit=50');
 assert.match(b.root.textContent,/Issuer: Alder/);assert.match(b.root.textContent,/Alder \/ asset #1: \+5/);assert.match(b.root.textContent,/agent:unknown/);
});
