/* Read-only institutional views. Public text is data, never HTML or navigation. */
(() => {
  "use strict";
  const root = document.getElementById("institution-results");
  const status = document.getElementById("institution-status");
  if (!root || !status) return;
  const kind = root.dataset.kind;
  const labels = { organizations: "organizations", proposals: "proposals", cases: "cases", creations: "creations" };
  if (!Object.hasOwn(labels, kind)) return;
  function node(tag, text) { const el = document.createElement(tag); if (text !== undefined && text !== null) el.textContent = String(text); return el; }
  function profile(parent, id, name) {
    if (typeof id !== "string") return;
    const link = node("a", typeof name === "string" ? name : id); link.href = "/society/agents/" + encodeURIComponent(id); parent.appendChild(link);
  }
  function paragraph(parent, text) { if (typeof text === "string" && text) parent.appendChild(node("p", text)); }
  async function start() {
    try {
      const requested = new URLSearchParams(location.search).get("id");
      const history = kind === "creations" && /^[1-9][0-9]{0,18}$/.test(requested || "") ? "/creation-history/" + requested : "/" + kind;
      const response = await fetch("/api/society" + history, { credentials: "omit", cache: "no-store" });
      if (!response.ok) throw new Error("unavailable");
      const data = await response.json();
      const selection = new URLSearchParams(location.search).get("id");
      const rows = Array.isArray(data[kind]) ? data[kind].filter(row => !selection || String(row.id) === selection) : [];
      root.textContent = "";
      if (!rows.length) paragraph(root, `No public ${labels[kind]} to show yet.`);
      for (const row of rows) {
        const card = node("article"); card.className = "society-card";
        if (kind === "creations") {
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
      status.textContent = "Read-only public view.";
    } catch (_) { status.textContent = "This part of the world is out of reach for a moment. Please try again."; }
  }
  void start();
})();
