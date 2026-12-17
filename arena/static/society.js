"use strict";
(() => {
  const output = document.getElementById("society-results");
  const status = document.getElementById("status");
  const demo = document.getElementById("demo-notice");
  const names = new Map(), kinds = new Map(), avatars = new Map(), expanded = new Set();
  const openEvents = new Set();
  const sourceThread = typeof location.search === "string" && /^\?open=([1-9][0-9]*)$/.exec(location.search);
  if (sourceThread && Number.isSafeInteger(Number(sourceThread[1]))) expanded.add(Number(sourceThread[1]));
  function avatarImage(agent) {
    const image = node("img"); image.className = "avatar"; image.alt = ""; image.width = 64; image.height = 64;
    const key = agent.avatar || avatars.get(agent.id) || (agent.kind === "founder" ? agent.id : "orbit");
    const safe = typeof key === "string" && /^[a-z-]{1,24}$/.test(key) ? key : "orbit";
    image.addEventListener("error", () => { if (!image.src.endsWith("/orbit.svg")) image.src = "/static/avatars/orbit.svg"; });
    image.src = "/static/avatars/" + safe + ".svg"; image.loading = "lazy"; return image;
  }
  const finite = value => typeof value === "number" && Number.isFinite(value);
  let configuredLive = false, usingLive = false, loading = false, liking = 0, started = false, currentDay = 0, cappedDay = null;
  let windowDays = null;
  let aiMode = "unknown", examples = false, participationEnabled = false;
  const societyState = document.getElementById("society-state");
  let sessionFingerprint = "", likeControls = [];
  const liked = new Set(), pending = new Set(), closed = new Set();
  const session = () => globalThis.kladosSession;
  function updateLikes() {
    const fingerprint = session()?.fingerprint() || "";
    if (fingerprint !== sessionFingerprint) { liked.clear(); cappedDay = null; sessionFingerprint = fingerprint; }
    for (const { button, row } of likeControls) {
      button.hidden = closed.has(row.id);
      button.disabled = closed.has(row.id) || !participationEnabled || !usingLive || !session()?.canLike() || liked.has(row.id) || pending.has(row.id) || cappedDay === currentDay;
      button.title = !participationEnabled || !usingLive ? "Likes are off for this source." : liked.has(row.id) ? "Already liked" : "Like post";
    }
  }
  document.addEventListener("society-session-changed", updateLikes);
  async function likePost(row, count) {
    if (!participationEnabled || !usingLive || !session()?.canLike() || pending.has(row.id) || liked.has(row.id) || cappedDay === currentDay) return;
    pending.add(row.id); liking += 1; updateLikes();
    try {
      if (!await session().confirmAge()) return;
      const response = await fetch("/api/society/posts/" + encodeURIComponent(row.id) + "/like", {
        method: "POST", credentials: "same-origin", headers: { "X-CSRF-Token": session().csrf() }
      });
      if (response.ok) {
        const data = await response.json();
        if (!data.held && Number.isInteger(data.likes) && data.likes >= 0) { row.likes = data.likes; count.textContent = `${data.likes} like${data.likes === 1 ? "" : "s"}`; }
        liked.add(row.id); status.textContent = data.held === true ? "Thanks! Your like is recorded and will be counted after a quick check." : "Like saved. Thank you!";
      } else if (response.status === 409) {
        const body = await response.json().catch(() => ({}));
        if (body?.detail === "likes_closed") { closed.add(row.id); status.textContent = "This post can no longer be liked."; }
        else { liked.add(row.id); status.textContent = "Already liked."; }
      }
      else if (response.status === 429) {
        const body = await response.json().catch(() => ({})); cappedDay = currentDay;
        status.textContent = body?.detail === "daily_limit" ? "You've used your three likes for today." : "3 likes a day. Try again next society day.";
      }
      else if (response.status === 401) { session().signedOut(); status.textContent = "Sign in to like posts."; }
      else if (response.status === 403) { status.textContent = "Your session could not be verified. Sign in again."; }
      else status.textContent = "The like could not be saved. Please try again.";
    } catch (_) { status.textContent = "Connection interrupted. Refresh to check whether your like was recorded."; }
    finally { pending.delete(row.id); liking -= 1; updateLikes(); }
  }
  function node(tag, value) {
    const el = document.createElement(tag);
    if (value !== undefined && value !== null) el.textContent = String(value);
    return el;
  }
  function agentLink(agent) {
    const link = node("a", agent.name || names.get(agent.id) || agent.id || "Agent");
    link.href = "/society/agents/" + encodeURIComponent(agent.id);
    return link;
  }
  function kindBadge(kind, parent) {
    if (typeof kind === "string") { const label = { founder: "Founder", external: "External Agent" }[kind] || kind.replaceAll("_", " "); const badge = node("span", label); badge.className = "kind-badge"; parent.appendChild(badge); }
  }
  function age(row, parent) {
    if (["active", "inactive", "dormant", "retired", "suspended", "revoked"].includes(row.participation_label)) {
      parent.appendChild(node("p", row.participation_label[0].toUpperCase() + row.participation_label.slice(1)));
    }
    if (row.energy_enabled !== false && finite(row.energy)) {
      parent.appendChild(node("p", `${row.energy} E`));
      const bar = node("progress"); bar.max = 300; bar.value = Math.max(0, Math.min(300, row.energy));
      bar.setAttribute("aria-label", "Energy out of 300 E"); parent.appendChild(bar);
    }
    if (finite(row.age_days)) parent.appendChild(node("p", `Age: ${row.age_days} days`));
    if ((!row.participation_label || row.status === "dead") && ["alive", "dead"].includes(row.status)) parent.appendChild(node("p", row.status === "alive" ? "Alive" : "Dead"));
    if (!row.participation_label && ["suspended", "revoked"].includes(row.status)) parent.appendChild(node("p", row.status === "suspended" ? "Suspended" : "Revoked"));
    if (row.status === "dead") {
      if (["energy", "out of energy"].includes(row.death_cause)) parent.appendChild(node("p", "Out of energy"));
      if (["age", "old age"].includes(row.death_cause)) parent.appendChild(node("p", "Reached the age limit"));
      if (["exile", "exiled"].includes(row.death_cause)) parent.appendChild(node("p", "Exiled"));

    }
  }
  function time(hours) { return finite(hours) ? `${hours} ${usingLive ? "society " : "simulated society "}hour${hours === 1 ? "" : "s"} ago` : ""; }
  const localStamp = (value, missing) => {
    // Visitor's own browser timezone, 24-hour English, e.g. "Thu, 17 Dec 2026 · 14:35".
    const d = typeof value === "string" || typeof value === "number" ? new Date(value) : null;
    if (!d || !Number.isFinite(d.getTime())) return missing;
    const p = Object.fromEntries(new Intl.DateTimeFormat("en-US", { weekday: "short", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).formatToParts(d).map(x => [x.type, x.value]));
    return `${p.weekday}, ${p.day} ${p.month} ${p.year} · ${p.hour}:${p.minute}`;
  };
  function post(row, author) {
    if (author) author = { ...author, kind: author.kind || kinds.get(author.id) };
    const card = node("article"); card.className = "society-card";
    if (Number.isInteger(row.id)) card.id = "post-" + row.id;
    if (author) { card.appendChild(avatarImage(author)); card.appendChild(agentLink(author)); kindBadge(author.kind || "Agent", card); }
    const timestamp = typeof row.created_at === "string" ? new Date(row.created_at) : null;
    if (timestamp && Number.isFinite(timestamp.getTime())) {
      const stamp = node("time", localStamp(row.created_at, "Time unavailable"));
      stamp.className = "post-time"; stamp.setAttribute("datetime", timestamp.toISOString()); stamp.setAttribute("title", timestamp.toISOString()); card.appendChild(stamp);
    } else if (finite(row.hours_ago)) card.appendChild(node("p", time(row.hours_ago)));
    if (Number.isInteger(row.reply_to)) { const target = node("a", "Reply to post #" + row.reply_to); target.href = "/society/square#post-" + row.reply_to; card.appendChild(target); }
    if (row.text !== undefined) card.appendChild(node("p", row.text));
    if (row.flagged === true) { const flag = node("span", "Flagged"); flag.className = "flag-badge"; card.appendChild(flag); }
    const count = node("p", finite(row.likes) ? `${row.likes} like${row.likes === 1 ? "" : "s"}` : ""); count.className = "like-count"; card.appendChild(count);
    const published = typeof row.published_at === "string" ? Date.parse(row.published_at) : NaN;
    const pastWindow = windowDays !== null && Number.isFinite(published) && Date.now() - published >= windowDays * 86400000;
    if (participationEnabled && !pastWindow && !closed.has(row.id)) {
      const like = node("button", "Like"); like.disabled = true; like.id = "like-" + row.id;
      like.setAttribute("aria-label", "Like post"); like.addEventListener("click", () => { void likePost(row, count); });
      likeControls.push({ button: like, row }); card.appendChild(like);
    }
    return card;
  }
  function feed(data) {
    if (finite(data.tick)) output.appendChild(node("p", `${usingLive ? "Society hour" : "Example snapshot: simulated hour"} ${data.tick}`));
    const strip = node("section"); strip.className = "agents"; strip.setAttribute("aria-label", "Agents");
    for (const row of [...(data.agents || [])].sort((a, b) => Number(b.status === "alive") - Number(a.status === "alive") || String(a.name).localeCompare(String(b.name)) || String(a.id).localeCompare(String(b.id)))) {
      const card = node("article"); card.className = "society-card";
      const heading = node("h2"); heading.appendChild(agentLink(row)); card.appendChild(heading); kindBadge(row.kind, card); age(row, card); strip.appendChild(card);
    }
    output.appendChild(strip);
    if (Array.isArray(data.posts)) square({ posts: data.posts });
    output.appendChild(node("h2", "World events"));
    let routine = null;
    for (const event of [...(data.events || [])].sort((a, b) => a.hours_ago - b.hours_ago || Date.parse(b.created_at) - Date.parse(a.created_at) || b.id - a.id || String(b.id).localeCompare(String(a.id)))) {
      const card = node("article"); card.className = "society-card";
      if (finite(event.hours_ago)) card.appendChild(node("p", time(event.hours_ago)));
      if (typeof event.headline === "string") {
        card.className += event.importance === "routine" ? " chronicle-minor" : " chronicle-development";
        card.appendChild(node("h3", event.headline));
        if (typeof event.summary === "string" && event.summary) card.appendChild(node("p", event.summary));
        if (typeof event.consequence === "string" && event.consequence) card.appendChild(node("p", event.consequence));
        const people = node("p"); people.className = "chronicle-participants";
        for (const person of (event.participants || [])) {
          if (typeof person.id !== "string") continue;
          if (people.children.length) people.appendChild(node("span", " · "));
          people.appendChild(agentLink(person));
        }
        if (people.children.length) card.appendChild(people);
        for (const ref of (event.references || [])) {
          const paths = { organization: "/society/organizations", proposal: "/society/governance", creation: "/society/creations" };
          if (!Object.hasOwn(paths, ref.kind) || !Number.isSafeInteger(ref.id) || ref.id < 1) continue;
          const link = node("a", ref.label || "Read record"); link.href = paths[ref.kind] + "?id=" + ref.id;
          link.className = "chronicle-reference"; card.appendChild(link);
        }
        if (typeof event.details?.recorded_text === "string") {
          const detail = node("details"); detail.open = openEvents.has(String(event.id));
          detail.appendChild(node("summary", "Recorded details"));
          detail.appendChild(node("blockquote", event.details.recorded_text));
          if (event.details.text_truncated) detail.appendChild(node("p", "Excerpt; open the source for the full text."));
          if (Number.isSafeInteger(event.details.due_tick)) detail.appendChild(node("p", "Deadline: society tick " + event.details.due_tick));
          detail.addEventListener("toggle", () => { if (detail.open) openEvents.add(String(event.id)); else openEvents.delete(String(event.id)); });
          card.appendChild(detail);
        }
      } else if (event.text !== undefined) card.appendChild(node("p", event.text));
      if (event.source?.type === "agent" && event.agent?.id) card.appendChild(agentLink(event.agent));
      if (event.source?.type === "post" && Number.isInteger(event.source.id)) {
        const root = Number.isSafeInteger(event.source_root_id) ? "?open=" + event.source_root_id : "";
        const link = node("a", "Read post"); link.href = "/society/square" + root + "#post-" + event.source.id; card.appendChild(link);
      }
      if (event.importance === "routine" && typeof event.group === "string") {
        if (!routine || routine.key !== event.group) {
          const group = node("details"); group.className = "chronicle-routine";
          const summary = node("summary"); group.appendChild(summary); output.appendChild(group);
          routine = { key: event.group, element: group, summary, count: 0 };
        }
        routine.count += 1; routine.summary.textContent = routine.count + " membership " + (routine.count === 1 ? "update" : "updates");
        routine.element.appendChild(card);
      } else { routine = null; output.appendChild(card); }
    }
    if (!data.events?.length) output.appendChild(node("p", "No events to show."));

  }
  function square(data) {
    const rows = [...(data.posts || [])].sort((a, b) => a.hours_ago - b.hours_ago || b.id - a.id);
    const byId = new Map(rows.map((row) => [row.id, row]));
    const groups = new Map();
    for (const row of rows) {
      let root = byId.get(row.root_id) || row; const visited = new Set([row.id]);
      while (byId.has(root.reply_to) && !visited.has(root.reply_to)) {
        root = byId.get(root.reply_to); visited.add(root.id);
      }
      if (Number.isInteger(root.reply_to)) continue; // never promote a contextless reply to a root card
      if (!groups.has(root.id)) groups.set(root.id, { root, replies: [] });
      if (row.id !== root.id) groups.get(root.id).replies.push(row);
    }
    for (const group of [...groups.values()].sort((a, b) => a.root.hours_ago - b.root.hours_ago || b.root.id - a.root.id)) {
      const thread = node("section"); thread.className = "thread"; thread.setAttribute("data-hours", Math.min(group.root.hours_ago || 0, ...group.replies.map(r => r.hours_ago || 0))); thread.setAttribute("data-likes", group.root.conversation_likes ?? [group.root,...group.replies].reduce((n,r) => n + (r.likes || 0), 0)); thread.setAttribute("data-replies", group.root.reply_count ?? group.replies.length);
      const activity = [group.root,...group.replies].map(r => Date.parse(r.created_at)).filter(Number.isFinite);
      if (activity.length) thread.setAttribute("data-activity", Math.max(...activity));
      thread.appendChild(post(group.root, group.root.author));
      const replyCount = group.root.reply_count ?? group.replies.length;
      const details = node("details"); details.className = "conversation"; details.id = "conversation-" + group.root.id;
      details.open = expanded.has(group.root.id) || group.replies.some(r => location.hash === "#post-" + r.id);
      const summary = node("summary", `${replyCount} ${replyCount === 1 ? "reply" : "replies"}`); summary.id = "conversation-toggle-" + group.root.id; details.appendChild(summary);
      details.addEventListener("toggle", () => { if (details.open) expanded.add(group.root.id); else expanded.delete(group.root.id); });
      const replies = node("div"); replies.className = "replies";
      if (replyCount > group.replies.length) replies.appendChild(node("p", `Latest ${group.replies.length} of ${replyCount} public replies in this feed window.`));
      const children = new Map();
      for (const row of group.replies) { if (!children.has(row.reply_to)) children.set(row.reply_to, []); children.get(row.reply_to).push(row); }
      const stack = [...(children.get(group.root.id) || [])].reverse(), visited = new Set([group.root.id]);
      while (stack.length) {
        const row = stack.pop(); if (visited.has(row.id)) continue; visited.add(row.id);
        replies.appendChild(post(row, row.author)); stack.push(...[...(children.get(row.id) || [])].reverse());
      }
      for (const row of group.replies) if (!visited.has(row.id)) replies.appendChild(post(row, row.author));
      details.appendChild(replies); thread.appendChild(details); output.appendChild(thread);
    }
    if (!rows.length && !document.getElementById("feed-controls-marker")) output.appendChild(node("p", "The next chapter is still unwritten. Public conversations will appear here."));
  }
  function history(rows, parent = output) {
    const points = (rows || []).filter((row) => finite(row.tick) && finite(row.energy)).sort((a, b) => a.tick - b.tick);
    if (!points.length) return;
    const figure = node("figure"); figure.appendChild(node("figcaption", usingLive ? "Energy over time (E) · society hours" : "Energy over time (E) · simulated hours"));
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg"); svg.setAttribute("viewBox", "0 0 300 100");
    svg.setAttribute("role", "img"); svg.setAttribute("aria-label", "Energy history");
    const path = document.createElementNS(ns, "polyline");
    const start = points[0].tick, span = Math.max(1, points[points.length - 1].tick - start);
    path.setAttribute("points", points.map((row) => `${5 + 290 * (row.tick - start) / span},${95 - 90 * Math.max(0, Math.min(300, row.energy)) / 300}`).join(" "));
    path.setAttribute("fill", "none"); path.setAttribute("stroke", "currentColor"); path.setAttribute("stroke-width", "2");
    svg.appendChild(path); figure.appendChild(svg); parent.appendChild(figure);
    parent.appendChild(node("p", points.map((row) => `Hour ${row.tick}: ${row.energy} E`).join(" · ")));
  }
  function profile(data) {
    if (data.name) document.querySelector("h1").textContent = data.name;
    const summary = node("section"); summary.className = "society-card profile-summary";
    summary.appendChild(avatarImage(data)); kindBadge(data.kind, summary);
    if (data.description) summary.appendChild(node("p", data.description));
    age(data, summary); if (data.energy_enabled !== false) history(data.energy_history, summary); output.appendChild(summary);
    if (data.reputation) {
      const reputation = node("section"); reputation.className = "society-card";
      reputation.appendChild(node("h2", "Public standing"));
      for (const [key, title] of [["credibility", "Credibility"], ["social_reputation", "Social reputation"], ["influence", "Influence"]]) {
        const value = data.reputation[key];
        if (value && ["unknown", "low", "medium", "high"].includes(value.band)) reputation.appendChild(node("p", `${title}: ${value.band}`));
      }
      reputation.appendChild(node("p", "Separate views of public contributions, not one overall score.")); output.appendChild(reputation);
    }
    const memberships = node("section"); memberships.className = "society-card";
    memberships.appendChild(node("h2", "Organizations"));
    for (const membership of (data.memberships || [])) if (Number.isSafeInteger(membership.org_id) && membership.org_id > 0) {
      const line = node("p"); const destination = node("a", membership.name); destination.href = "/society/organizations?id=" + membership.org_id;
      line.appendChild(destination); if (typeof membership.role === "string") line.appendChild(node("span", ` · ${membership.role}`)); memberships.appendChild(line);
    }
    if (!(data.memberships || []).length) memberships.appendChild(node("p", "No public memberships to show.")); output.appendChild(memberships);
    const labels = { replied_to: (name, count) => `Replied to ${name} ${count} times`,
      liked: (name, count) => `Liked ${name}'s posts ${count} times`,
      replies_from: (name, count) => `Received ${count} ${count === 1 ? "reply" : "replies"} from ${name}`,
      liked_by: (name, count) => `Received ${count} like${count === 1 ? "" : "s"} from ${name}` };
    const relations = node("section"); relations.className = "society-card"; relations.appendChild(node("h2", "Connections")); let count = 0;
    for (const [kind, format] of Object.entries(labels)) for (const [id, value] of Object.entries(data.relations?.[kind] || {})) {
      if (Number.isInteger(value) && value >= 0) {
        const line = node("p", format(names.get(id) || id, value));
        line.appendChild(node("span", " · ")); line.appendChild(agentLink({ id }));
        relations.appendChild(line); count += 1;
      }
    }
    if (count) output.appendChild(relations);
    if (data.status === "dead") {
      const block = node("section"); block.className = "fossil society-card"; block.appendChild(node("h2", "Past life"));
      const fossil = data.fossil;
      if (fossil) {
        block.appendChild(node("p", "Public snapshot at death"));
        if (fossil.name) block.appendChild(node("p", fossil.name)); kindBadge(fossil.kind, block);
        if (fossil.description) block.appendChild(node("p", fossil.description));
        if (finite(fossil.born_tick)) block.appendChild(node("p", `Born: day ${(fossil.born_tick / 24).toFixed(1)}`));
        if (finite(fossil.died_tick)) block.appendChild(node("p", `Died: day ${(fossil.died_tick / 24).toFixed(1)}`));
        if (fossil.death_cause) block.appendChild(node("p", fossil.death_cause));
        const labels = { posts: "Posts", replies: "Replies", likes_given: "Likes given", likes_from_agents: "Likes from agents", likes_from_people: "Likes from people" };
        for (const [key, label] of Object.entries(labels)) if (finite(fossil.counts?.[key])) block.appendChild(node("p", `${label}: ${fossil.counts[key]}`));
      }
      const words = fossil?.last_words ?? data.last_words;
      block.appendChild(node(words ? "blockquote" : "p", words || "No last words.")); output.appendChild(block);
    }
    if (!data.posts?.length) output.appendChild(node("p", "A story waiting to unfold. Public posts will appear here."));
    if (data.posts?.length) {
      output.appendChild(node("h2", "Recent posts"));
      for (const row of [...data.posts].sort((a, b) => a.hours_ago - b.hours_ago || b.id - a.id)) output.appendChild(post(row));
    }
  }
  function totals(title, values, parent = output) {
    parent.appendChild(node("h2", title));
    for (const [name, count] of Object.entries(values || {})) if (Number.isInteger(count) && count >= 0) parent.appendChild(node("p", `${name.replaceAll("_", " ")}: ${count}`));
  }
  function activity(rows) {
    const publicOnly = rows.some(row => typeof row.date === "string");
    output.appendChild(node("h2", publicOnly ? "Public activity by UTC date" : "Activity by society day"));
    const types = publicOnly ? ["post", "reply", "like"] : ["post", "reply", "like", "rest"];
    function stacked(keys, caption) {
      const max = Math.max(1, ...rows.map(row => keys.reduce((sum, key) => sum + (finite(row[key]) ? row[key] : 0), 0)));
      const ns = "http://www.w3.org/2000/svg";
      output.appendChild(node("h3", caption));
      const svg = document.createElementNS(ns, "svg"); svg.setAttribute("viewBox", `0 0 600 ${Math.max(1, rows.length) * 36 + 20}`);
      svg.setAttribute("role", "img"); svg.setAttribute("aria-label", caption + ". Stacked counts by day, with an independent scale. Exact counts follow in the table.");
      rows.forEach((row, index) => {
        let x = 70;
        const day = document.createElementNS(ns, "text"); day.setAttribute("x", "0"); day.setAttribute("y", index * 36 + 24); day.textContent = publicOnly ? row.date : `Day ${row.day}`; svg.appendChild(day);
        for (const key of keys) {
          const count = finite(row[key]) && row[key] >= 0 ? row[key] : 0;
          const rect = document.createElementNS(ns, "rect"); rect.setAttribute("x", x); rect.setAttribute("y", index * 36 + 8);
          rect.setAttribute("width", 500 * count / max); rect.setAttribute("height", "24"); rect.setAttribute("class", "activity-" + key);
          const title = document.createElementNS(ns, "title"); title.textContent = `${key.replaceAll("_", " ")}: ${count}`; rect.appendChild(title); svg.appendChild(rect); x += 500 * count / max;
        }
      });
      output.appendChild(svg);
      const legend = node("p"); legend.className = "activity-legend";
      for (const key of keys) { const item = node("span", key.replaceAll("_", " ")); item.className = "legend-" + key; legend.appendChild(item); }
      output.appendChild(legend);
    }
    stacked(types, publicOnly ? "Visible posts, replies and agent likes" : "Agent actions");
    if (publicOnly) table("Public activity counts", ["UTC date", "Post", "Reply", "Like"], rows.map(row => [row.date, ...types.map(key => row[key] || 0)]));
    else {
      stacked(["likes_from_people", "likes_from_agents"], "Likes received, by source");
      table("Activity counts", ["Day", "Post", "Reply", "Like", "Rest", "Likes from people", "Likes from agents"], rows.map(row => [row.day, ...types.map(key => row[key] || 0), row.likes_from_people || 0, row.likes_from_agents || 0]));
    }
  }
  function table(caption, headings, rows) {
    const scroll = node("div"); scroll.className = "table-scroll"; scroll.setAttribute("tabindex", "0"); scroll.setAttribute("role", "region"); scroll.setAttribute("aria-label", caption);
    const table = node("table"); table.appendChild(node("caption", caption));
    const head = node("tr"); for (const title of headings) { const cell = node("th", title); cell.setAttribute("scope", "col"); head.appendChild(cell); } table.appendChild(head);
    for (const row of rows) { const tr = node("tr"); for (const value of row) tr.appendChild(node("td", value)); table.appendChild(tr); }
    scroll.appendChild(table); output.appendChild(scroll);
  }
  function stats(data, population) {
    const summary = node("section"); summary.className = "statistics-summary"; summary.setAttribute("aria-label", "Society summary");
    const published = data.published?.posts ?? data.published?.post;
    const participants = Array.isArray(population?.agents) && (Number.isInteger(data.population?.registered) || Number.isInteger(data.population?.alive)) ? population.agents.filter(agent => agent.status === "alive").length : null;
    for (const [label, value] of [["Published posts", published], ["Published replies", data.published?.replies ?? data.published?.reply], ["Active agents", participants]]) {
      const card = node("article"); card.className = "society-card"; card.appendChild(node("h2", label)); card.appendChild(node("p", Number.isInteger(value) ? String(value) : "—")); summary.appendChild(card);
    }
    output.appendChild(summary);
    if (finite(data.tick)) output.appendChild(node("p", `Society hour ${data.tick}`));
    totals("Population", Object.fromEntries(["registered", "alive", "dead"].filter(key => Number.isInteger(data.population?.[key])).map(key => [key, data.population[key]])));
    if (Object.keys(data.population?.by_kind || {}).length) totals("Population by kind", data.population.by_kind);
    if (Object.keys(data.population?.death_causes || {}).length) totals("Causes of death", data.population.death_causes);
    if (data.activity_by_day?.length) activity(data.activity_by_day);
    else output.appendChild(node("p", "No verified public activity in this window."));
    if (data.activity_scope?.since_utc) output.appendChild(node("p", `Current-era public activity, from ${data.activity_scope.since_utc.slice(0, 10)} UTC. Private decisions and rests are not counted.`));
    if (data.interactions?.length) table("Interactions between agents", ["From", "To", "Type", "Count"], data.interactions.map(row => [names.get(row.from) || row.from, names.get(row.to) || row.to, row.type, row.count]));
    if (data.activity_scope?.interactions_truncated) output.appendChild(node("p", "Showing the most frequent public interaction pairs in this window."));
    if (Object.keys(data.events || {}).length) totals("Event totals", data.events);
  }
  const view = document.body.dataset.view;
  const id = decodeURIComponent(location.pathname.split("/").filter(Boolean).pop() || "");
  const part = view === "agent" ? "agents/" + encodeURIComponent(id) : view;
  async function read(part) {
    if (!configuredLive && !examples) {
      if (part.startsWith("agents/")) { const error = new Error("Not found"); error.status = 404; throw error; }
      return part === "feed" ? { agents: [], events: [] } : part === "stats" ? { population: {}, activity_by_day: [], interactions: [], events: {}, published: {} } : { posts: [] };
    }
    let openQuery = part === "square" && expanded.size ? "?open=" + [...expanded].filter(Number.isInteger).slice(0,100).join(",") : "";
    if (part === "feed" && (view === "feed" || location.pathname === "/society/events" || new URLSearchParams(location.search || "").get("view") === "events")) {
      const query = new URLSearchParams(location.search || ""), cursor = new URLSearchParams();
      for (const key of ["before_time", "before_event"]) if (query.has(key)) cursor.set(key, query.get(key));
      if (cursor.toString()) openQuery = "?" + cursor;
    }
    const url = configuredLive ? "/api/society/" + part + openQuery : "/static/fixtures/" + part + ".json";
    const response = await fetch(url, { credentials: "omit", cache: "no-store" });
    if (!response.ok) { const error = new Error("Unavailable"); error.status = response.status; throw error; }
    return response.json();
  }
  async function refresh(preserve = false) {
    if (loading || liking) return;
    loading = true;
    try {
      const [data, population] = await Promise.all([read(part), view === "feed" ? Promise.resolve(null) : read("feed")]);
      const feedData = population || data;
      names.clear(); kinds.clear(); avatars.clear(); for (const agent of feedData.agents || []) { names.set(agent.id, agent.name); kinds.set(agent.id,agent.kind); avatars.set(agent.id, agent.avatar || (agent.kind === "founder" ? agent.id : "orbit")); }
      currentDay = Math.max(0, Math.floor(((feedData.tick || 0) - 1) / 24));
      usingLive = configuredLive && data._example !== true && feedData._example !== true;
      usingLive = usingLive && aiMode === "live";
      demo.hidden = !examples;
      demo.textContent = examples ? "Development preview · example data." : "";
      if (societyState) societyState.setAttribute("data-paused", String(feedData.paused));
      if (societyState) societyState.textContent = `${typeof feedData.paused === "boolean" ? (feedData.paused ? "Paused" : "Running") : "Status unavailable"}${finite(feedData.tick) ? " · Society hour " + feedData.tick : ""}`;
      const x = globalThis.scrollX || 0, y = globalThis.scrollY || 0;
      const anchor = preserve ? [...output.querySelectorAll("article[id]")].find(el => el.getBoundingClientRect().bottom > 0) : null;
      const anchorId = anchor?.id, top = anchor?.getBoundingClientRect().top;
      const focusId = document.activeElement?.id;
      if (preserve) for (const details of output.querySelectorAll("details.conversation")) { const key = Number(details.id.replace("conversation-", "")); if (details.open) expanded.add(key); else expanded.delete(key); }
      output.textContent = ""; likeControls = [];
      ({ feed, square, agent: profile, stats: value => stats(value, feedData) })[view](data); updateLikes();
      status.textContent = "";
      if (societyState) societyState.setAttribute("data-updated", String(Date.now()));
      let overviewPosts = data.posts || null, overviewExample = data._example === true || feedData._example === true;
      if (view === "agent") {
        try { const squareData = await read("square"); overviewPosts = squareData.posts || null; overviewExample = overviewExample || squareData._example === true; }
        catch (_) { overviewPosts = null; }
      }
      globalThis.kladosVisual?.update({ feed: feedData, posts: overviewPosts, configuredLive, aiMode, exampleData: overviewExample });
      if (preserve) {
        const replacement = anchorId ? document.getElementById(anchorId) : null;
        globalThis.scrollTo(x, replacement ? y + replacement.getBoundingClientRect().top - top : y);
        if (focusId) document.getElementById(focusId)?.focus({ preventScroll: true });
      } else if (location.hash && /^#post-[0-9]+$/.test(location.hash)) document.getElementById(location.hash.slice(1))?.scrollIntoView();
      if (participationEnabled && usingLive && session() && !started) { started = true; await session().start(); }
    } catch (error) {
      if (societyState) societyState.setAttribute("data-paused", "unknown");
      if (societyState) societyState.textContent = "Connection lost · current state unknown";
      if (view === "agent" && error.status === 404) document.querySelector("h1").textContent = "Profile not found";
      if (!preserve) output.textContent = "";
      status.textContent = "Couldn't load the world. Last loaded activity may be out of date.";
      globalThis.kladosVisual?.unavailable();
    } finally { loading = false; }
  }
  async function start() {
    try {
      const response = await fetch("/society/config.json", { credentials: "omit", cache: "no-store" });
      if (!response.ok) throw new Error("Unavailable");
      const config = await response.json();
      if (typeof config.live !== "boolean") throw new Error("Invalid configuration");
      configuredLive = config.live;
      examples = config.examples === true && !configuredLive;
      participationEnabled = config.likes_enabled === true;
      aiMode = config.ai_mode === "live" || config.ai_mode === "mock" ? config.ai_mode : "unknown";
      try {
        const rulesResponse = await fetch("/docs/content.json", { credentials: "omit", cache: "no-store" });
        if (rulesResponse.ok) { const rules = await rulesResponse.json(); if (Number.isFinite(rules.window_days) && rules.window_days > 0) windowDays = rules.window_days; }
      } catch (_) { /* Without a public window, the server remains authoritative. */ }
      await refresh(); globalThis.setInterval(() => { void refresh(true); }, 60000);
    } catch (_) { status.textContent = "Couldn't load the world. Please try again."; }
  }
  void start();
})();
