"use strict";
const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('arena/static/applications.js','utf8');
function node(tag){return {tag,children:[],value:'',events:{},appendChild(n){this.children.push(n);},setAttribute(k,v){this[k]=v;},addEventListener(k,f){this.events[k]=f;},set textContent(v){this.text=String(v);this.children=[];},get textContent(){return (this.text||'')+this.children.map(n=>n.textContent).join(' ');}};}
const nodes=n=>[n,...n.children.flatMap(nodes)];
async function render(data,search='',result={ok:true,output:'<script>unsafe()</script>',state:{n:2}},runStatus=200){
 const root=node('section'),status=node('p'),calls=[];
 vm.runInNewContext(source,{document:{getElementById:id=>id==='institution-results'?root:status,createElement:node},location:{search},URLSearchParams,
 fetch:async(url,options)=>{calls.push({url,options});return {ok:!url.endsWith('application-run')||runStatus===200,status:runStatus,json:async()=>url.endsWith('application-run')?result:data};}});
 await new Promise(setImmediate);return {root,status,calls};
}
test('empty discovery remains truthful with no fixture activity',async()=>{
 const b=await render({applications:[]});assert.match(b.root.textContent,/No public applications/);assert.match(b.root.textContent,/paginated selection/);assert.equal(b.calls[0].options.credentials,'omit');
});
test('agent source never becomes browser HTML or JavaScript; run is a stateless JSON protocol',async()=>{
 const b=await render({id:1,title:'<img onerror=unsafe()>',owner_name:'Maker',version_id:2,runtime:'klados-expr-v1',source:{files:{'main.expr':'<script>unsafe()</script>'}}},'?id=1');
 const all=nodes(b.root);assert.equal(all.filter(n=>['img','script','iframe'].includes(n.tag)).length,0);assert.match(b.root.textContent,/<script>/);
 const form=all.find(n=>n.tag==='form'),fields=all.filter(n=>n.tag==='textarea');fields[0].value='{"move":2}';fields[1].value='{"n":0}';
 await form.events.submit({preventDefault(){}});
 assert.equal(b.calls[1].url,'/api/society/application-run');assert.equal(b.calls[1].options.method,'POST');assert.equal(b.calls[1].options.credentials,'omit');
 assert.deepEqual(JSON.parse(b.calls[1].options.body),{artifact_id:1,version_id:2,input:{move:2},state:{n:0}});
 assert.match(all.find(n=>n.tag==='pre').textContent,/<script>/);assert.equal(JSON.parse(fields[1].value).n,2);
});
test('malformed input does not run code or invent an outcome',async()=>{
 const b=await render({id:1,title:'A tool',owner_name:'Maker',version_id:2,runtime:'klados-expr-v1',source:{files:{'main.expr':'1'}}},'?id=1');
 const all=nodes(b.root);all.find(n=>n.tag==='textarea').value='INVALID';await all.find(n=>n.tag==='form').events.submit({preventDefault(){}});
 assert.equal(b.calls.length,1);assert.match(all.find(n=>n.tag==='pre').textContent,/Check the JSON input/);
});

test('public saturation keeps inputs and state and does not retry automatically',async()=>{
 const b=await render({id:1,title:'A tool',owner_name:'Maker',version_id:2,runtime:'klados-expr-v1',source:{files:{'main.expr':'1'}}},'?id=1',{},503);
 const all=nodes(b.root),fields=all.filter(n=>n.tag==='textarea');fields[0].value='{"move":2}';fields[1].value='{"n":4}';
 await all.find(n=>n.tag==='form').events.submit({preventDefault(){}});
 assert.match(all.find(n=>n.tag==='pre').textContent,/busy/);assert.equal(b.calls.length,2);
 assert.equal(fields[0].value,'{"move":2}');assert.equal(fields[1].value,'{"n":4}');assert.equal(all.find(n=>n.tag==='button').disabled,false);
});

test('application discovery can cross pages containing no runnable creations',async()=>{
 const b=await render({applications:[],has_more:true,next_before_id:51},'?before_id=101');
 assert.equal(b.calls[0].url,'/api/society/applications?before_id=101');
 assert.match(b.root.textContent,/No applications on this page/);
 assert.ok(nodes(b.root).some(n=>n.href==='/society/applications?before_id=51'));
});
