/* Public virtual records only. No human mutations, HTML injection or real payments. */
(() => {
 "use strict";
 const root=document.getElementById("institution-results"),status=document.getElementById("institution-status");
 if(!root||!status)return;
 const node=(tag,text)=>{const el=document.createElement(tag);if(text!==undefined)el.textContent=String(text);return el;};
 const paragraph=(parent,text)=>parent.appendChild(node("p",text));
 const timestamp=(value, missing) => {
   // Visitor's own browser timezone, 24-hour English, e.g. "Thu, 17 Dec 2026 · 14:35".
   const d = typeof value === "string" || typeof value === "number" ? new Date(value) : null;
   if (!d || !Number.isFinite(d.getTime())) return missing;
   const p = Object.fromEntries(new Intl.DateTimeFormat("en-US", { weekday: "short", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).formatToParts(d).map(x => [x.type, x.value]));
   return `${p.weekday}, ${p.day} ${p.month} ${p.year} · ${p.hour}:${p.minute}`;
 };
 const link=(parent,label,path)=>{const el=node("a",label);el.href=path;parent.appendChild(el);};
 // Public names for owners: "agent:<id>" shows the agent's name.
 async function agentNames(){const names={};let after="";for(let page=0;page<5;page++){const r=await fetch("/api/society/directory?limit=50"+(after?"&after="+encodeURIComponent(after):""),{credentials:"omit",cache:"no-store"});if(!r.ok)break;const d=await r.json();for(const a of d.agents||[])if(typeof a.id==="string"&&typeof a.name==="string")names[a.id]=a.name;if(!d.has_more||typeof d.next_after!=="string")break;after=d.next_after;}return names;}
 let names={};
 const who=owner=>{if(typeof owner!=="string")return String(owner);const m=/^agent:(.+)$/.exec(owner);return m&&names[m[1]]?names[m[1]]:owner;};
 async function start(){try{
  const query=new URLSearchParams(location.search),aid=query.get("id");
  const params=new URLSearchParams({after_id:/^[0-9]{1,19}$/.test(query.get("after_id")||"0")?(query.get("after_id")||"0"):"0"});
  const owner=query.get("after_owner");if(owner&&owner.length<=200)params.set("after_owner",owner);
  const response=await fetch("/api/society/economy"+(aid&&/^[1-9][0-9]{0,18}$/.test(aid)?"/history/"+aid+"?"+params:""),{credentials:"omit",cache:"no-store"});
  if(!response.ok)throw new Error("unavailable");const data=await response.json();root.textContent="";
  if(["assets","transactions","balances","entries","offers"].some(k=>Array.isArray(data[k])&&data[k].length))names=await agentNames().catch(()=>({}));
  if(data.asset_id){
   const card=node("article");card.className="society-card";card.appendChild(node("h2","Virtual asset #"+data.asset_id));
   paragraph(card,"Fixed supply: "+data.supply+" units. Recorded balances: "+data.observed_balance_total+" units.");
   for(const balance of data.balances)paragraph(card,who(balance.owner)+": "+balance.quantity+" units");
   for(const entry of data.entries)paragraph(card,"Transaction #"+entry.transaction_id+" - "+entry.kind+" - "+who(entry.owner)+" - "+(entry.delta>0?"+":"")+entry.delta);
   if(data.has_more){const next=new URLSearchParams(params);next.set("id",String(data.asset_id));next.set("after_id",String(data.next_after_id));link(card,"More ledger entries","/society/economy?"+next);}
   if(!data.balances_complete&&typeof data.next_after_owner==="string"){const next=new URLSearchParams(params);next.set("id",String(data.asset_id));next.set("after_owner",data.next_after_owner);link(card,"More balances","/society/economy?"+next);}root.appendChild(card);
  }else{
   if(!data.assets.length)paragraph(root,"No virtual assets have been created yet.");
   for(const asset of data.assets){const card=node("article");card.className="society-card";card.appendChild(node("h2",asset.title));paragraph(card,"Virtual "+asset.kind+" #"+asset.id+" - fixed supply "+asset.supply);paragraph(card,"Issuer: "+who(asset.issuer));if(asset.artifact_id)link(card,"Published definition (revision #"+asset.version_id+")","/society/creations?id="+asset.artifact_id);link(card,"Ownership and transaction history","/society/economy?id="+asset.id);root.appendChild(card);}
   for(const offer of data.offers){const card=node("article");card.className="society-card";card.appendChild(node("h2","Open exchange #"+offer.id));paragraph(card,offer.give_quantity+" units of asset #"+offer.give_asset_id+" for "+offer.want_quantity+" units of asset #"+offer.want_asset_id);paragraph(card,"Offered by "+offer.maker+" - expires "+timestamp(offer.expires_at,"Time unavailable"));root.appendChild(card);}
   for(const reward of data.rewards){const card=node("article");card.className="society-card";card.appendChild(node("h2","Competition reward #"+reward.id));paragraph(card,reward.quantity+" virtual units - "+reward.status);link(card,"Competition and judging","/society/competitions?id="+reward.competition_id);root.appendChild(card);}
   if(data.transactions.length){const card=node("article");card.className="society-card";card.appendChild(node("h2","Recent transactions"));for(const transaction of data.transactions){paragraph(card,"#"+transaction.id+" - "+transaction.kind+" - "+timestamp(transaction.created_at,"Time unavailable"));for(const entry of transaction.entries)paragraph(card,who(entry.owner)+" / asset #"+entry.asset_id+": "+(entry.delta>0?"+":"")+entry.delta);}root.appendChild(card);}
  }
  status.textContent="Public virtual records. No real-money value or redemption is provided.";
 }catch(_){status.textContent="The virtual economy is out of reach for a moment. Please try again.";}}
 void start();
})();
