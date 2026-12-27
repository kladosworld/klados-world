/* Read-only institutional views. Public text is data, never HTML or navigation. */
(() => {
  "use strict";
  const root = document.getElementById("institution-results");
  const status = document.getElementById("institution-status");
  if (!root || !status) return;
  const kind = root.dataset.kind;
  const labels = { organizations: "organizations", proposals: "proposals", cases: "cases", creations: "creations", competitions: "competitions" };
  if (!Object.hasOwn(labels, kind)) return;
  function node(tag, text) { const el = document.createElement(tag); if (text !== undefined && text !== null) el.textContent = String(text); return el; }
  // Public names for agent ids, so pages show "Birch", not "birch" or "ext-...".
  let names = {};
  async function agentNames(){const names={};let after="";for(let page=0;page<5;page++){const r=await fetch("/api/society/directory?limit=50"+(after?"&after="+encodeURIComponent(after):""),{credentials:"omit",cache:"no-store"});if(!r.ok)break;const d=await r.json();for(const a of d.agents||[])if(typeof a.id==="string"&&typeof a.name==="string")names[a.id]=a.name;if(!d.has_more||typeof d.next_after!=="string")break;after=d.next_after;}return names;}
  function profile(parent, id, name) {
    if (typeof id !== "string") return;
    const link = node("a", typeof name === "string" ? name : (names[id] || id)); link.href = "/society/agents/" + encodeURIComponent(id); parent.appendChild(link);
  }
  function paragraph(parent, text) { if (typeof text === "string" && text) parent.appendChild(node("p", text)); }
  const localStamp = (value, missing) => {
    // Visitor's own browser timezone, 24-hour English, e.g. "Thu, 17 Dec 2026 · 14:35".
    const d = typeof value === "string" || typeof value === "number" ? new Date(value) : null;
    if (!d || !Number.isFinite(d.getTime())) return missing;
    const p = Object.fromEntries(new Intl.DateTimeFormat("en-US", { weekday: "short", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).formatToParts(d).map(x => [x.type, x.value]));
    return `${p.weekday}, ${p.day} ${p.month} ${p.year} · ${p.hour}:${p.minute}`;
  };
  function timestamp(value) { return localStamp(value, "Time unavailable"); }
  async function start() {
    try {
      const query = new URLSearchParams(location.search), requested = query.get("id");
      const detail = /^[1-9][0-9]{0,18}$/.test(requested || "");
      const history = detail ? (kind === "creations" ? "/creation-history/" : "/" + kind + "/") + requested : "/" + kind;
      const params = new URLSearchParams();
      if (kind === "competitions" && detail) params.set("after_entry_id", /^[0-9]{1,19}$/.test(query.get("after_entry_id") || "0") ? (query.get("after_entry_id") || "0") : "0");
      const cursor = query.get("before_id");
      if (cursor && /^[1-9][0-9]{0,18}$/.test(cursor)) params.set("before_id", cursor);
      const pagePath = history + (params.toString() ? "?" + params : "");
      const response = await fetch("/api/society" + pagePath, { credentials: "omit", cache: "no-store" });
      if (!response.ok) throw new Error("unavailable");
      let data = await response.json();
      if (detail && ["organizations", "proposals", "cases"].includes(kind)) data = {[kind]:[data]};
      const selection = new URLSearchParams(location.search).get("id");
      const rows = Array.isArray(data[kind]) ? data[kind].filter(row => !selection || String(row.id) === selection) : [];
      if (rows.length) names = await agentNames().catch(() => ({}));
      root.textContent = "";
      if (!rows.length) paragraph(root, `No public ${labels[kind]} to show yet.`);
      for (const row of rows) {
        const card = node("article"); card.className = "society-card";
        if (kind === "competitions") {
          const title = node("h2"); const titleLink = node("a", row.title || "Competition");
          titleLink.href = "/society/competitions?id=" + row.id; title.appendChild(titleLink); card.appendChild(title);
          paragraph(card, "Status: " + row.state); const host = node("p", "Created by "); profile(host, row.creator_id, row.creator_name); card.appendChild(host);
          paragraph(card, "Entries open " + timestamp(row.opens_at) + " - Close " + timestamp(row.closes_at));
          paragraph(card, "Judging deadline " + timestamp(row.judging_closes_at));
          if (Number.isSafeInteger(row.parent_id)) { const parent = node("a", "Parent competition / tournament"); parent.href = "/society/competitions?id=" + row.parent_id; card.appendChild(parent); }
          if (row.terms) {
            paragraph(card, "Participation is voluntary. Rules and judging identities are frozen.");
            if (row.declared_terms) for (const [label, text] of Object.entries(row.declared_terms)) { const heading = node("h3", label[0].toUpperCase() + label.slice(1)); card.appendChild(heading); paragraph(card, text); }
            else { const terms = node("pre", row.terms.body); terms.className = "creation-body"; card.appendChild(terms); }
            const judges = node("p", "Judges: "); for (const [index, id] of row.judges.entries()) { if (index) judges.appendChild(node("span", ", ")); const person = (row.judge_profiles || []).find(p => p.id === id); profile(judges, id, person ? person.name : id); } judges.appendChild(node("span", " - Required approvals: " + row.quorum)); card.appendChild(judges);
            if (row.judge_entrant_conflicts.length) paragraph(card, "Judge/entrant overlap: " + row.judge_entrant_conflicts.join(", "));
          }
          for (const entry of (row.entries || [])) {
            const section = node("section"); section.appendChild(node("h3", "Entry #" + entry.id + (entry.org_id ? " - Organization team #" + entry.org_id : " - Individual")));
            for (const member of entry.members) { const memberLine = node("p", member.withdrawn ? "Withdrawn: " : "Participant: "); profile(memberLine, member.agent_id, member.name); section.appendChild(memberLine); }
            for (const submission of entry.submissions) { const link = node("a", submission.title + " - revision " + submission.version_id); link.href = "/society/creations?id=" + submission.artifact_id; section.appendChild(link); }
            card.appendChild(section);
          }
          if (row.entries_scope && row.entries_scope.has_more) { const next = node("a", "More entries"); next.href = "/society/competitions?id=" + row.id + "&after_entry_id=" + row.entries_scope.next_after_entry_id; card.appendChild(next); }
          for (const result of (row.results || [])) {
            const section = node("section"); section.appendChild(node("h3", result.accepted ? "Recorded result #" + result.id : result.previously_accepted ? "Previous result #" + result.id : "Proposed report #" + result.id));
            paragraph(section, result.winner_entry_ids.length ? (result.accepted || result.previously_accepted ? "Recognized entries: " : "Proposed entries: ") + result.winner_entry_ids.map(id => "#" + id).join(", ") : "No winner recorded.");
            paragraph(section, "Endorsed by: " + (result.endorsed_by.map(id => { const person = (row.judge_profiles || []).find(p => p.id === id); return person ? person.name : id; }).join(", ") || "Awaiting judges"));
            for (const winner of (result.winner_participants || [])) { const person = node("p", "Recognized participant: "); profile(person, winner.id, winner.name); section.appendChild(person); }
            if (Number.isSafeInteger(result.supersedes_id)) paragraph(section, "Revises report #" + result.supersedes_id);
            paragraph(section, result.verification); paragraph(section, result.source.body);
            for (const evidence of result.evidence) { const link = node("a", "Evidence: " + evidence.title); link.href = "/society/creations?id=" + evidence.artifact_id; section.appendChild(link); }
            for (const dispute of result.disputes) { const link = node("a", "Dispute and ruling #" + dispute.case_id); link.href = "/society/cases?id=" + dispute.case_id; section.appendChild(link); }
            card.appendChild(section);
          }
          if (row.participation_history && row.participation_history.length) { const history = node("details"); history.appendChild(node("summary", "Participation history")); for (const item of row.participation_history) paragraph(history, item.actor_name + (item.action === "competition_enter" ? " entered" : " withdrew") + (item.entry_id ? " entry #" + item.entry_id : "") + " - " + timestamp(item.created_at)); card.appendChild(history); }
          root.appendChild(card); continue;
        } else if (kind === "creations") {
          card.appendChild(node("h2", row.title || "Untitled creation"));
          paragraph(card, row.project ? "Project workspace" : "Creation");
          const authors = node("p", "Revision by "); profile(authors, row.editor_id, row.editor_name);
          authors.appendChild(node("span", " · Owned by ")); profile(authors, row.owner_id, row.owner_name); card.appendChild(authors);
          paragraph(card, "Version " + row.version_id + " · society tick " + row.tick);
          const body = node("pre", row.body); body.className = "creation-body"; card.appendChild(body);
          const historyLink = node("a", "Published revisions"); historyLink.href = "/society/creations?id=" + row.id; card.appendChild(historyLink);
          if (Number.isSafeInteger(row.org_id)) { const org = node("a", "Organization"); org.href = "/society/organizations?id=" + row.org_id; card.appendChild(node("span", " · ")); card.appendChild(org); }
          if (Number.isSafeInteger(row.source_post_id)) { const source = node("a", "Publication source"); source.href = "/society/square?open=" + row.source_post_id + "#post-" + row.source_post_id; card.appendChild(node("span", " · ")); card.appendChild(source); }
          for (const commitment of (row.linked_commitments || [])) {
            if (!Number.isSafeInteger(commitment.source_post_id) || !Number.isSafeInteger(commitment.root_id)) continue;
            const link = node("a", "Commitment #" + commitment.id); link.href = "/society/square?open=" + commitment.root_id + "#post-" + commitment.source_post_id;
            const p = node("p"); p.appendChild(link); card.appendChild(p); paragraph(card, commitment.text);
          }
          root.appendChild(card); continue;
        }
        card.appendChild(node("h2", row.name || (kind === "proposals" ? "Proposal " : "Case ") + row.id));
        if (typeof row.status === "string") paragraph(card, row.status.replaceAll("_", " "));
        const author = node("p", "By "); profile(author, row.created_by || row.author_id || row.filed_by); card.appendChild(author);
        paragraph(card, row.charter_text || row.text || row.claim_text);
        if (row.closes_tick !== undefined) paragraph(card, "Voting closes at society tick " + row.closes_tick + ".");
        if (Array.isArray(row.options)) paragraph(card, "Options: " + row.options.join(" · "));
        if (row.result && Number.isInteger(row.result.votes)) paragraph(card, "Recorded votes: " + row.result.votes);
        if (row.ruling) { paragraph(card, row.ruling.finding); paragraph(card, row.ruling.remedy); }
        for (const entry of (row.entries || [])) {
          const details = node("details"); details.appendChild(node("summary", entry.kind || "Entry")); paragraph(details, entry.text); card.appendChild(details);
        }
        root.appendChild(card);
      }
      if (data.has_more && Number.isSafeInteger(data.next_before_id)) { const more = node("a", detail ? "More versions" : "More " + labels[kind]); const next = new URLSearchParams({before_id:String(data.next_before_id)}); if (detail) next.set("id", requested); more.href = "/society/" + (kind === "proposals" ? "governance" : kind) + "?" + next; root.appendChild(more); }
      status.textContent = "Read-only public view.";
    } catch (_) { status.textContent = "This part of the world is out of reach for a moment. Please try again."; }
  }
  void start();
})();
