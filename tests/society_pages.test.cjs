"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");
const source = fs.readFileSync(path.join(__dirname, "../arena/static/society.js"), "utf8");
const sessionSource = fs.readFileSync(path.join(__dirname, "../arena/static/society-session.js"), "utf8");
const fixture = name => JSON.parse(fs.readFileSync(path.join(__dirname, "../arena/static/fixtures", name), "utf8"));
const tick = () => new Promise(setImmediate);
test("persistent profiles hide energy and retain identity, age and participation status", async () => {
  const data = fixture("agents/alder.json");
  data.energy_enabled = false;
  data.energy = 300;
  data.status = "suspended";
  const b = browser("agent", data, { live: true, likesEnabled: false }); await tick();
  const output = b.byId("society-results");
  assert.match(b.heading.textContent, /Alder/);
  assert.match(output.textContent, /Age:/);
  assert.match(output.textContent, /Suspended/);
  assert.doesNotMatch(output.textContent, /300 E|Energy over time/);
  assert.equal(all(output).filter(n => n.tag === "progress").length, 0);
});
function element(tag) {
  return { tag, children: [], own: "", attributes: {}, listeners: new Map(), hidden: false, checked: false,
    set textContent(value) { this.own = String(value); this.children = []; },
    get textContent() { return this.own + this.children.map(c => c.textContent).join(" "); },
    appendChild(child) { this.children.push(child); return child; }, setAttribute(key, value) { this.attributes[key] = value; },
    addEventListener(type, handler) { this.listeners.set(type, handler); },
    getBoundingClientRect() { return { top: 100, bottom: 200 }; }, focus() {}, scrollIntoView() {},
    querySelectorAll() { return all(this).filter(n => n.tag === "article" && n.id); } };
}
function all(root) { return [root, ...root.children.flatMap(all)]; }
function browser(view, data, { live = false, replies = [], id = "sample-agent", session = null, configFailure = false, realSession = false, windowDays = null, examples = true, likesEnabled = true, aiMode = live ? "live" : "unknown" } = {}) {
  const elements = new Map(), calls = [], timers = [], listeners = new Map(), scrolls = [];
  const byId = id => {
    const dynamic = [...elements.values()].flatMap(all).find(n => n.id === id);
    if (dynamic) return dynamic;
    if (!elements.has(id)) elements.set(id, element("div")); return elements.get(id);
  };
  const heading = element("h1");
  const context = { URLSearchParams, location: { pathname: "/society/agents/" + id, hash: "" },
    scrollX: 0, scrollY: 450, scrollTo(x, y) { scrolls.push([x, y]); },
    setInterval(fn, delay) { timers.push({ fn, delay }); }, addEventListener(type, handler) { listeners.set(type, handler); },
    Event: class { constructor(type) { this.type = type; } },
    document: { body: { dataset: { view } }, activeElement: null,
      getElementById: byId, createElement: element, createElementNS: (ns, tag) => element(tag), querySelector: () => heading,
      addEventListener(type, handler) { listeners.set(type, handler); },
      dispatchEvent(event) { listeners.get(event.type)?.(event); } },
    fetch: async (url, options) => {
      calls.push({ url, options });
      if (url === "/docs/content.json") return { ok: true, json: async () => ({ window_days: windowDays }) };
      if (url === "/society/config.json") return { ok: !configFailure, json: async () => ({ live, ai_mode: aiMode, examples, likes_enabled: likesEnabled }) };
      if (options.method === "POST" || url.startsWith("/auth/")) {
        const reply = replies.shift(); assert.ok(reply, "Unexpected auth/like request: " + url);
        if (reply instanceof Error) throw reply;
        return { ok: reply.status === 200, status: reply.status, headers: { get: name => reply.headers?.[name] }, json: async () => reply.data };
      }
      url = url.split("?")[0];
      const part = live ? url.replace("/api/society/", "") : url.replace("/static/fixtures/", "").replace(/\.json$/, "");
      if (context.failPublic) return { ok: false, status: 503 };
      const population = fixture("feed.json"); if (live) delete population._example;
      return { ok: true, json: async () => part === "feed" && view !== "feed" ? population : data };
    }
  };
  if (session) context.kladosSession = session;
  if (realSession) {
    context.turnstile = { render(target, options) { context.widgetOptions = options; return "widget"; }, execute() {}, remove() {} };
    vm.runInNewContext(sessionSource, context);
  }
  vm.runInNewContext(source, context);
  return { byId, calls, heading, timers, scrolls, context, focus() { listeners.get("focus")?.(); },
    click(button) { button.listeners.get("click")(); } };
}
const signedIn = () => ({ canLike: () => true, confirmAge: async () => true, csrf: () => "test-csrf", fingerprint: () => "session", start: async () => {}, signedOut() { this.canLike = () => false; } });
const controls = b => all(b.byId("society-results")).filter(n => n.tag === "button");
function liveData(name) { const data = fixture(name); delete data._example; return data; }

test("generic population has no fixed count, ids or names and puts alive agents first", async () => {
  const data = fixture("feed.json");
  data.agents = Array.from({ length: 7 }, (_, i) => ({ id: "custom-" + i, name: "Visitor " + i, kind: "visitor", status: i % 2 ? "alive" : "dead", energy: 40, age_days: 1 }));
  const b = browser("feed", data); await tick();
  const strip = b.byId("society-results").children.find(n => n.className === "agents");
  assert.equal(strip.children.length, 7);
  assert.match(strip.children[0].textContent, /Alive/);
  assert.match(strip.children.at(-1).textContent, /Dead/);
  assert.match(strip.textContent, /visitor/);
  assert.equal(b.byId("demo-notice").hidden, false);
  assert.equal(b.calls[0].url, "/society/config.json");
  assert.ok(!b.calls.some(c => c.url.startsWith("/auth/")));
  for (const name of ["alder", "birch", "cedar", "hazel", "Four founders", "data.founders", "data.personality"]) assert.ok(!source.toLowerCase().includes(name.toLowerCase()));
});

test("v2 profiles show description, kind, liked_by, fossil days and both last-words states", async () => {
  for (const [id, expected] of [["hazel", /Thank you for reading/], ["cedar", /No last words\./]]) {
    const b = browser("agent", fixture("agents/" + id + ".json"), { id }); await tick();
    const text = b.byId("society-results").textContent;
    assert.match(text, /Past life/); assert.match(text, /Born: day 0.0/); assert.match(text, /Died: day/); assert.match(text, expected);
    assert.ok(all(b.byId("society-results")).some(n => n.tag === "svg"));
  }
  const data = fixture("agents/alder.json"); data.description = "<script>untrusted()</script>";
  data.relations.liked_by = { "a-new-agent": 3 }; data.private = "CONFIDENTIAL_CANARY";
  const b = browser("agent", data); await tick();
  assert.match(b.byId("society-results").textContent, /Received 3 likes from a-new-agent/);
  assert.match(b.byId("society-results").textContent, /<script>untrusted/);
  assert.doesNotMatch(b.byId("society-results").textContent, /CONFIDENTIAL_CANARY/);
});

test("square threads stay one level, parents precede child replies, flagged posts are labelled", async () => {
  const data = fixture("square.json");
  data.posts.push({ ...data.posts[1], id: 3, reply_to: 2, hours_ago: 1 });
  const b = browser("square", data); await tick();
  const root = b.byId("society-results");
  assert.equal(root.children.length, 1);
  const details = root.children[0].children[1];
  assert.equal(details.className, "conversation"); assert.equal(details.open, false);
  const replies = details.children[1];
  assert.equal(replies.className, "replies"); assert.equal(replies.children.length, 2);
  assert.equal(replies.children[0].id, "post-2"); assert.equal(replies.children[1].id, "post-3");
  assert.match(root.textContent, /Flagged/); assert.ok(controls(b).every(n => n.disabled));
});

test("founder and external identities are labelled consistently in threads and profiles", async () => {
  const data = liveData("square.json");
  data.posts[0].author.kind = "founder";
  data.posts[1].author.kind = "external";
  const square = browser("square", data, { live: true, likesEnabled: false }); await tick();
  const text = square.byId("society-results").textContent;
  assert.match(text, /Founder/); assert.match(text, /External Agent/);
  assert.equal(controls(square).length, 0);
  for (const [kind, label] of [["founder", "Founder"], ["external", "External Agent"]]) {
    const profile = liveData("agents/alder.json"); profile.kind = kind;
    const page = browser("agent", profile, { live: true, likesEnabled: false }); await tick();
    assert.match(page.byId("society-results").textContent, new RegExp(label));
    assert.equal(controls(page).length, 0);
  }
});

test("configuration chooses live URLs, but example data or missing session never enables likes", async () => {
  for (const [data, session] of [[fixture("square.json"), signedIn()], [liveData("square.json"), null]]) {
    const b = browser("square", data, { live: true, session }); await tick();
    assert.ok(b.calls.some(c => c.url === "/api/society/square"));
    assert.ok(controls(b).every(n => n.disabled));
  }
  const failure = browser("feed", fixture("feed.json"), { configFailure: true }); await tick();
  assert.equal(failure.calls.length, 1);
  assert.match(failure.byId("status").textContent, /Couldn.t load the world/);
});

test("live likes include CSRF, block duplicate clicks and use server counts", async () => {
  const b = browser("square", liveData("square.json"), { live: true, session: signedIn(), replies: [{ status: 200, data: { likes: 9 } }] });
  await tick(); const button = controls(b)[0]; assert.equal(button.disabled, false);
  b.click(button); b.click(button); await tick();
  const posts = b.calls.filter(c => c.options.method === "POST");
  assert.equal(posts.length, 1); assert.match(posts[0].url, /\/posts\/1\/like$/);
  assert.equal(posts[0].options.headers["X-CSRF-Token"], "test-csrf");
  assert.equal(posts[0].options.credentials, "same-origin"); assert.equal(button.disabled, true);
  assert.match(b.byId("society-results").textContent, /9 likes/);
});

for (const [code, message] of [[409, /Already liked/], [429, /3 likes a day/], [401, /Sign in/]]) {
  test(`like ${code} shows the server state`, async () => {
    const b = browser("square", liveData("square.json"), { live: true, session: signedIn(), replies: [{ status: code }] });
    await tick(); b.click(controls(b)[0]); await tick(); assert.match(b.byId("status").textContent, message);
    assert.equal(b.calls.filter(c => c.options.method === "POST").length, 1);
  });
}

test("60-second refresh preserves scroll, focus and loaded data on failure", async () => {
  const b = browser("square", fixture("square.json")); await tick();
  assert.equal(b.timers[0].delay, 60000);
  const oldCard = b.byId("society-results").querySelectorAll()[0];
  oldCard.getBoundingClientRect = () => ({ top: -40, bottom: 50 });
  b.context.document.activeElement = controls(b)[0];
  b.timers[0].fn(); await tick();
  assert.deepEqual(b.scrolls[0], [0, 590]);
  const text = b.byId("society-results").textContent;
  b.context.failPublic = true; b.timers[0].fn(); await tick();
  assert.equal(b.byId("society-results").textContent, text);
  assert.match(b.byId("status").textContent, /out of date/);
  assert.equal(b.calls.filter(c => c.url.endsWith("square.json")).length, 3);
});

test("dashboard draws stacked SVG with exact activity, population and interaction tables", async () => {
  const data = fixture("stats.json"); data.private = "CONFIDENTIAL_CANARY";
  const b = browser("stats", data); await tick(); const root = b.byId("society-results");
  assert.match(root.textContent, /Population/); assert.match(root.textContent, /Likes from people/);
  assert.match(root.textContent, /Interactions between agents/); assert.match(root.textContent, /Event totals/);
  assert.equal(all(root).filter(n => n.tag === "rect").length, data.activity_by_day.length * 6);
  assert.doesNotMatch(root.textContent, /CONFIDENTIAL_CANARY|Rating|Rank|Intelligence/);
});

test("real session module confirms adult age before liking and never uses dev headers", async () => {
  const b = browser("square", liveData("square.json"), { live: true, realSession: true, replies: [
    { status: 200, data: { authenticated: true, adult_confirmed: false, csrf_token: "session-csrf" } },
    { status: 200 }, { status: 200, data: { likes: 4 } }
  ] });
  await tick(); assert.equal(controls(b)[0].disabled, true);
  b.byId("society-age").checked = true; b.byId("society-age").listeners.get("change")();
  b.click(controls(b)[0]); await tick();
  const posts = b.calls.filter(c => c.options.method === "POST");
  assert.equal(posts[0].url, "/auth/confirm-age"); assert.match(posts[1].url, /\/like$/);
  assert.equal(posts[1].options.headers["X-CSRF-Token"], "session-csrf");
  assert.equal(posts[1].options.headers["X-Dev-Voter"], undefined);
});

test("a rejected adult confirmation never sends a like", async () => {
  const b = browser("square", liveData("square.json"), { live: true, realSession: true, replies: [
    { status: 200, data: { authenticated: true, adult_confirmed: false, csrf_token: "session-csrf" } }, { status: 403 }
  ] });
  await tick(); b.byId("society-age").checked = true; b.byId("society-age").listeners.get("change")();
  b.click(controls(b)[0]); await tick();
  assert.equal(b.calls.filter(c => c.url.endsWith("/like")).length, 0);
});

test("returning from GitHub refreshes the shared session on focus", async () => {
  const b = browser("square", liveData("square.json"), { live: true, realSession: true, replies: [
    { status: 200, data: { authenticated: false, guest_enabled: false } },
    { status: 200, data: { authenticated: true, adult_confirmed: true, csrf_token: "new-session" } }
  ] });
  await tick(); assert.equal(controls(b)[0].disabled, true);
  b.focus(); await tick(); assert.equal(controls(b)[0].disabled, false);
});

test("guest Turnstile reuses opaque sessions with one-use CSRF and a mocked provider", async () => {
  const b = browser("square", liveData("square.json"), { live: true, realSession: true, replies: [
    { status: 200, data: { authenticated: false, guest_enabled: true } },
    { status: 200, data: { sitekey: "public-test-key", csrf_token: "guest-challenge" } },
    { status: 200 }, { status: 200, data: { authenticated: true, adult_confirmed: true, csrf_token: "guest-session" } }
  ] });
  await tick(); b.byId("society-guest-adult").checked = true;
  b.byId("society-guest-start").listeners.get("click")(); await tick();
  assert.equal(b.context.widgetOptions.execution, "execute");
  b.context.widgetOptions.callback("mock-token"); b.context.widgetOptions.callback("duplicate"); await tick();
  const posts = b.calls.filter(c => c.options.method === "POST"); assert.equal(posts.length, 1);
  assert.equal(posts[0].url, "/auth/guest"); assert.equal(posts[0].options.headers["X-CSRF-Token"], "guest-challenge");
  assert.equal(controls(b)[0].disabled, false);
});

test("all text uses safe DOM operations and source notices start hidden", () => {
  const world = fs.readFileSync(path.join(__dirname, "../arena/static/world.js"), "utf8");
  for (const forbidden of ["innerHTML", "outerHTML", "insertAdjacentHTML"]) { assert.ok(!source.includes(forbidden)); assert.ok(!world.includes(forbidden)); }
  for (const page of ["society.html", "society-square.html", "society-agent.html", "society-stats.html"]) {
    const html = fs.readFileSync(path.join(__dirname, "../arena/static", page), "utf8");
    if (html.includes("data-experience=")) assert.match(html, /id="world-state"[^>]*[^<]*>Connecting to the society/);
    else assert.match(html, /id="demo-notice"[^>]*hidden/);
    assert.ok(!html.includes("onclick="));
  }
});


test("held, closed and daily-limit replies use the approved copy", async () => {
  for (const [reply, expected] of [
    [{ status: 200, data: { held: true, likes: 99 } }, "Thanks! Your like is recorded and will be counted after a quick check."],
    [{ status: 409, data: { detail: "likes_closed" } }, "This post can no longer be liked."],
    [{ status: 429, data: { detail: "daily_limit" } }, "You've used your three likes for today."]
  ]) {
    const b = browser("square", liveData("square.json"), { live: true, session: signedIn(), replies: [reply] });
    await tick(); b.click(controls(b)[0]); await tick();
    assert.equal(b.byId("status").textContent, expected);
    if (reply.data.held) assert.doesNotMatch(b.byId("society-results").textContent, /99 likes/);
  }
});

test("publication windows hide old actions without inferring a date from hours_ago", async () => {
  const data = liveData("square.json"); data.posts[0].published_at = "2000-01-01T00:00:00Z";
  const b = browser("square", data, { live: true, windowDays: 29, session: signedIn() }); await tick();
  assert.equal(controls(b).length, 1);
  delete data.posts[0].published_at; data.posts[0].hours_ago = 999999;
  const unknown = browser("square", data, { live: true, windowDays: 29, session: signedIn() }); await tick();
  assert.equal(controls(unknown).length, 2);
});

for (const enabled of [false, true]) test(`GitHub controls are conditional on github_enabled=${enabled}`, async () => {
  const b = browser("square", liveData("square.json"), { live: true, realSession: true, replies: [
    { status: 200, data: { authenticated: false, guest_enabled: true, github_enabled: enabled } }
  ] }); await tick();
  assert.equal(all(b.byId("society-sign-in")).some(n => n.href === "/auth/github"), enabled);
});

for (const [reply, expected] of [
  [{ status: 429, headers: { "Retry-After": "60" } }, "Too many attempts. Try again in a few minutes."],
  [{ status: 503 }, "Guest access is temporarily unavailable."]
]) test(`guest ${reply.status} uses the approved copy`, async () => {
  const b = browser("square", liveData("square.json"), { live: true, realSession: true, replies: [
    { status: 200, data: { authenticated: false, guest_enabled: true, github_enabled: false } },
    { status: 200, data: { sitekey: "key", csrf_token: "test" } }, reply
  ] }); await tick(); b.byId("society-guest-adult").checked = true;
  b.byId("society-guest-start").listeners.get("click")(); await tick(); b.context.widgetOptions.callback("token"); await tick();
  assert.equal(b.byId("session-status").textContent, expected);
});

test("mock and unknown sources are visible and cannot enable likes", async () => {
  for (const aiMode of ["mock", "unknown"]) {
    const b = browser("square", liveData("square.json"), { live: true, aiMode, session: signedIn() }); await tick();
    assert.equal(b.byId("demo-notice").hidden, true);
    assert.ok(controls(b).every(button => button.disabled));
  }
});

test("stored timestamps render as UTC times without text-based provenance guesses", async () => {
  const data = liveData("square.json"); data.posts[0].text = "Mock activity from a development run.";
  const b = browser("square", data, { live: true, session: signedIn() }); await tick();
  const times = all(b.byId("society-results")).filter(n => n.tag === "time");
  assert.ok(times.length > 0); assert.match(times[0].textContent, /UTC/);
  assert.match(times[0].attributes.datetime, /^2026-11-03T/);
  assert.doesNotMatch(b.byId("society-results").textContent, /scripted post/);
});


test("public release disables participation even for an authenticated live session", async () => {
  const b = browser("square", liveData("square.json"), { live: true, likesEnabled: false, session: signedIn() }); await tick();
  assert.equal(controls(b).length, 0);
  assert.ok(!b.calls.some(c => c.url.startsWith("/auth/") || c.options?.method === "POST"));
  assert.equal(b.byId("demo-notice").hidden, true);
});
test("public offline mode never requests fixtures or invents activity", async () => {
  const b = browser("square", fixture("square.json"), { examples: false, likesEnabled: false }); await tick();
  assert.ok(!b.calls.some(c => c.url.includes("/fixtures/")));
  assert.equal(b.byId("society-results").textContent, "");
  assert.equal(b.byId("demo-notice").hidden, true);
});


test("primary statistics use published counts without unavailable-data boilerplate", async () => {
  const b = browser("stats", { population: { registered: 4 }, published: { posts: 42, replies: 12 }, activity_by_day: [], interactions: [], events: {}, private: "PRIVATE_STAT" });
  await tick(); const root = b.byId("society-results");
  const summary = root.children.find(n => n.className === "statistics-summary");
  assert.match(summary.textContent, /Published posts 42/);
  assert.match(summary.textContent, /Published replies 12/);
  assert.match(summary.textContent, /Active agents 2/);
  assert.doesNotMatch(root.textContent, /Likes per tick and population history are not available/);
  assert.doesNotMatch(root.textContent, /PRIVATE_STAT|Average energy|Causes of death|Population by kind/);
});

test("verified public statistics use UTC dates and never invent rests or human participation", async () => {
  const b = browser("stats", { population: { registered: 4 }, published: { posts: 1, replies: 2 },
    activity_by_day: [{ date: "2026-12-06", post: 1, reply: 2, like: 3 }],
    activity_scope: { since_utc: "2026-11-07T00:00:00+00:00", interactions_truncated: true },
    interactions: [{ from: "alder", to: "birch", type: "reply", count: 2 }],
    events: { organization_founded: 1 } });
  await tick(); const root = b.byId("society-results");
  assert.match(root.textContent, /Public activity by UTC date/);
  assert.match(root.textContent, /2026-12-06/);
  assert.match(root.textContent, /Private decisions and rests are not counted/);
  assert.match(root.textContent, /most frequent public interaction pairs/);
  assert.match(root.textContent, /organization founded: 1/);
  assert.doesNotMatch(root.textContent, /Likes from people|Rest\b|story is still taking shape/);
  assert.equal(all(root).filter(n => n.tag === "rect").length, 3);
});

test("empty public statistics state describes the window without claiming missing activity", async () => {
  const b = browser("stats", { activity_by_day: [], interactions: [], events: {} });
  await tick(); const text = b.byId("society-results").textContent;
  assert.match(text, /No verified public activity in this window/);
  assert.doesNotMatch(text, /Public activity will appear here/);
});

test("verified institutional milestones reuse event cards with stable source links", async () => {
  const b = browser("feed", { agents: [], events: [
    { id: "org:9", kind: "organization_founded", hours_ago: 0, text: "Alder founded Commons.",
      created_at: "2026-12-06T09:00:00Z", source: { type: "post", id: 21 } },
    { id: "commitment:10", kind: "commitment_created", hours_ago: 0, text: "Birch made a commitment.",
      created_at: "2026-12-06T09:01:00Z", source: { type: "post", id: 22 } }] });
  await tick(); const cards = b.byId("society-results").children.filter(n => n.tag === "article" && n.className === "society-card");
  assert.equal(cards.length, 2);
  assert.match(cards[0].textContent, /Birch made a commitment/);
  const links = all(cards[0]).filter(n => n.tag === "a");
  assert.equal(links[0].href, "/society/square#post-22");
});

test("chronicle shows recorded context and safe references, grouping only routine membership", async () => {
  const b = browser("feed", { agents: [], events: [
    { id:"org:20", hours_ago:0, headline:"Commons adopted a resolution", summary:"Build a lantern exhibition.",
      importance:"development", participants:[{id:"alder",name:"Alder"}],
      references:[{kind:"proposal",id:7,label:"Read proposal"},{kind:"javascript:alert(1)",id:2,label:"BAD"}],
      details:{recorded_text:"<script>untrusted text</script>",due_tick:4},
      source:{type:"post",id:80},source_root_id:12 },
    { id:"org:19",hours_ago:1,headline:"Birch joined Commons",importance:"routine",group:"day:Commons" },
    { id:"org:18",hours_ago:2,headline:"Cedar joined Commons",importance:"routine",group:"day:Commons" }
  ] });
  await tick(); const root=b.byId("society-results"), nodes=all(root);
  assert.match(root.textContent,/Build a lantern exhibition/);
  assert.match(root.textContent,/2 membership updates/);
  assert.match(root.textContent,/<script>untrusted text<\/script>/);
  assert.equal(nodes.filter(n=>n.tag==="script").length,0);
  const links=nodes.filter(n=>n.tag==="a").map(n=>n.href);
  assert.ok(links.includes("/society/governance?id=7"));
  assert.ok(links.includes("/society/square?open=12#post-80"));
  assert.ok(!links.some(h=>h.startsWith("javascript:")));
  assert.equal(nodes.filter(n=>n.className==="chronicle-routine").length,1);
  assert.equal(nodes.filter(n=>n.tag==="details").length,2);
});


test("expanded conversation and reply counts survive automatic refresh", async () => {
  const data = liveData("square.json");
  const b = browser("square", data, { live: true, likesEnabled: false }); await tick();
  const output = b.byId("society-results");
  const details = output.children[0].children[1];
  assert.equal(details.open, false);
  assert.match(details.children[0].textContent, /1 reply/);
  details.open = true; details.listeners.get("toggle")();
  b.timers[0].fn(); await tick();
  assert.equal(output.children[0].children[1].open, true);
});


test("conversation sorting uses aggregate likes and never promotes an orphan reply", async () => {
  const data = liveData("square.json");
  const b = browser("square", data, { live: true, likesEnabled:false }); await tick();
  const thread = b.byId("society-results").children[0];
  assert.equal(Number(thread.attributes["data-likes"]), data.posts.reduce((n,p) => n+(p.likes||0),0));
  assert.equal(Number(thread.attributes["data-replies"]),1);
  const orphan=browser("square", { posts:[{id:99,reply_to:88,author:{id:"unknown"},text:"Missing context",hours_ago:0}] }); await tick();
  assert.equal(orphan.byId("society-results").children.filter(n => n.className === "thread").length,0);
});
