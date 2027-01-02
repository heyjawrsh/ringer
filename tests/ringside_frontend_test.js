// Dependency-free behavior checks. Browser/layout verification is in TESTING.md.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
// Loaded in the pages' order: the session first, then the app that uses it.
const sources = ["ringside-session.js", "ringside.js"].map((name) =>
  fs.readFileSync(path.join(__dirname, "../dashboard", name), "utf8"),
);
const SESSION = { token: "tok", artifact_key: "key123" };

// auth.accept: the only token the fake server takes (none: no check).
// auth.hash: the page's location.hash. auth.hudTokens: what hudToken returns, in turn.
function environment(payload, native = false, auth = {}) {
  class Element {
    constructor() {
      this.html = "";
      this.redraws = 0;
      this.textContent = "";
      this.dataset = {};
      this.value = "";
      this.scrollHeight = 0;
      this.scrollTop = 0;
      this.clientHeight = 0;
      this.events = {};
      this.attrs = {};
      this.classList = { toggle() {} };
    }
    // Browsers read quotes back unescaped, so innerHTML differs from what was set.
    get innerHTML() {
      return this.html;
    }
    set innerHTML(value) {
      this.html = value.replace(/&quot;/g, '"').replace(/&#39;/g, "'");
      this.redraws++;
    }
    get firstChild() {
      return {
        appendData: (more) => {
          this.textContent += more;
          this.appends = (this.appends || 0) + 1;
        },
      };
    }
    contains() {
      return false;
    }
    querySelectorAll() {
      return [];
    }
    querySelector() {
      return this.children?.[0] || null;
    }
    addEventListener(name, fn) {
      this.events[name] = fn;
    }
    setAttribute(k, v) {
      this.attrs[k] = v;
    }
    removeAttribute(k) {
      delete this.attrs[k];
    }
    replaceChildren(...children) {
      this.children = children;
    }
    focus() {
      document.activeElement = this;
    }
    showModal() {
      this.open = true;
    }
    click() {
      this.onclick?.();
    }
  }
  const elements = new Map(),
    docEvents = {},
    timers = [],
    calls = [],
    requests = [],
    replaced = [],
    stored = new Map();
  const el = (id) => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const views = ["runs", "outputs", "models"].map((name) => {
    const e = new Element();
    e.dataset.view = name;
    return e;
  });
  const document = {
    getElementById: el,
    querySelector: (selector) => el(selector),
    querySelectorAll: () => views,
    addEventListener: (name, fn) => {
      docEvents[name] = fn;
    },
    createElement: () => new Element(),
  };
  let applyNative;
  const window = native
    ? {
        ringsideNative: {
          serverURL: Promise.resolve("http://127.0.0.1:9876"),
          readLibrary: async () => JSON.stringify(payload["/api/library"]),
          readArtifact: async () => "native preview",
          artifactURL: () => "http://asset.localhost/preview",
          readLog: async () => "native log",
          resize: async (w, h) => calls.push([w, h]),
          hudToken: async () => auth.hudTokens.shift(),
          hide() {},
          onRuns: (fn) => {
            applyNative = fn;
          },
        },
      }
    : { location: { href: "http://127.0.0.1:9876/" } };
  const context = vm.createContext({
    document,
    window,
    URL,
    location: { hash: auth.hash || "", pathname: "/", search: "" },
    history: { replaceState: (...args) => replaced.push(args) },
    localStorage: { getItem: () => null, setItem() {} },
    sessionStorage: {
      getItem: (key) => stored.get(key) ?? null,
      setItem: (key, value) => stored.set(key, value),
    },
    setInterval: (fn, ms) => timers.push({ fn, ms }),
    fetch: async (url, options = {}) => {
      calls.push(url);
      const headers = options.headers || {};
      requests.push({
        url: String(url),
        headers,
        method: options.method || "GET",
        body: options.body,
      });
      const resource = String(url).replace(/^http:\/\/127\.0\.0\.1:9876/, "");
      if (resource === "/api/session") {
        const ok = JSON.parse(options.body).code === "good-code";
        return { ok, status: ok ? 200 : 403, json: async () => SESSION };
      }
      if (auth.accept && headers["X-Ringside-Token"] !== auth.accept)
        return { ok: false, status: 401, json: async () => ({}) };
      const value = await payload[resource];
      if (value instanceof Error) throw value;
      if (value?.refused)
        return { ok: false, status: value.refused, json: async () => value };
      return {
        ok: value !== undefined,
        status: value === undefined ? 404 : 200,
        json: async () => value,
        text: async () => String(value),
      };
    },
    console,
    Date,
    Map,
    Set,
    JSON,
    Promise,
    String,
  });
  for (const source of sources)
    vm.runInContext(source, context, { timeout: 1000 });
  return {
    document,
    el,
    timers,
    calls,
    requests,
    replaced,
    stored,
    click: (dataset) =>
      docEvents.click({ target: { closest: () => ({ dataset }) } }),
    input: (id, value) => el(id).events.input({ target: { value } }),
    change: (id, value) => el(id).events.change({ target: { value } }),
    nativeRuns: (value = payload["/api/runs"]) => applyNative(value),
  };
}
const tick = () => new Promise((resolve) => setImmediate(resolve));
async function settle() {
  for (let i = 0; i < 5; i++) await tick();
}
const now = new Date().toISOString();
const run = {
  run_id: "release",
  run_name: "Release",
  state: "live",
  started_at: now,
  tasks: [
    {
      key: "redirect",
      status: "retrying",
      verdict: "FAIL",
      attempts: 2,
      max_attempts: 3,
      check_returncode: 1,
      check_output_tail: "<script>bad()</script> expected /dashboard",
      model: "Model A",
      engine: "codex",
    },
    {
      key: "auth",
      status: "pass",
      verdict: "PASS",
      attempts: 1,
      check_returncode: 0,
    },
  ],
};
const models = {
  generated_at: now,
  rollup: [
    {
      model_display: "Model A · high",
      show_reasoning_effort: true,
      reasoning_effort: "high",
      harness: "Codex",
      tasks: 42,
      attempts: 49,
      first_try_pass_rate: 0.91,
      pass_rate: 0.95,
      latest_note: "Fresh note <b>escaped</b>",
    },
    {
      model_display: "Model B",
      harness: "OpenCode",
      tasks: 2,
      attempts: 2,
      first_try_pass_rate: 1,
    },
  ],
  groups: [
    {
      task_type: "research",
      model_display: "Model A",
      harness: "Codex",
      tasks: 3,
      attempts: 5,
      first_try_pass_rate: 0.33,
    },
  ],
};
const data = {
  "/api/runs": {
    runs: [
      run,
      {
        run_id: "dead",
        run_name: "Stopped run",
        state: "died",
        started_at: now,
        tasks: [{ key: "zombie", status: "running" }],
      },
    ],
  },
  "/api/library": {
    artifacts: {
      Release: {
        current_run_id: "release",
        live_path: "/tmp/artifacts/live/Release.html",
        state: "live",
        versions: [
          {
            path: "/tmp/artifacts/versions/release-v1.html",
            run_id: "v1",
            finished_at: now,
            outcome: "pass",
          },
        ],
      },
    },
  },
  "/api/models": models,
  "/artifacts/live/Release.html": "live version",
  "/artifacts/versions/release-v1.html": "saved version",
  "/logs/release/redirect": "\x1b[31mraw <worker> log\x1b[0m",
};
(async () => {
  const env = environment(data, false, {
    accept: "tok",
    hash: "#launch=good-code",
  });
  await settle();
  // The launch code is traded once and dropped from the address bar.
  assert.equal(env.replaced.length, 1);
  assert.deepEqual(JSON.parse(env.stored.get("ringside-session")), SESSION);
  const ping = env.requests.find((r) => r.url === "/api/viewer-ping");
  assert.equal(ping.headers["X-Ringside-Token"], "tok");
  assert.match(env.el("task-inspector").innerHTML, /Retrying · attempt 2 of 3/);
  assert.match(
    env.el("task-inspector").innerHTML,
    /&lt;script&gt;bad\(\)&lt;\/script&gt;/,
  );
  assert.doesNotMatch(env.el("task-inspector").innerHTML, /<script>/);
  env.input("search", "auth");
  assert.doesNotMatch(env.el("task-table").innerHTML, /data-task="redirect"/);
  assert.match(env.el("task-table").innerHTML, /data-task="auth"/);
  env.input("search", "");
  env.click({ action: "logs" });
  await settle();
  assert.equal(env.el("worker-log").textContent, "raw <worker> log");
  env.click({ view: "models" });
  await settle();
  assert.match(env.el("model-rows").innerHTML, /91%/);
  assert.equal((env.el("model-rows").innerHTML.match(/high/g) || []).length, 1);
  assert.match(env.el("model-rows").innerHTML, /Low sample/);
  assert.match(
    env.el("model-signal-rows").innerHTML,
    /Fresh note &lt;b&gt;escaped&lt;\/b&gt;/,
  );
  env.change("task-type", "research");
  assert.match(env.el("model-rows").innerHTML, /33%/);
  assert.doesNotMatch(env.el("model-rows").innerHTML, /Model B/);
  env.click({ run: "dead" });
  assert.match(env.el("task-table").innerHTML, /Stopped/);
  assert.doesNotMatch(env.el("task-table").innerHTML, />Working</);
  env.click({ output: "Release" });
  env.change("artifact-version", "/tmp/artifacts/versions/release-v1.html");
  await settle();
  assert.match(env.el("frame-wrap").children[0].srcdoc, /saved version/);
  assert.match(
    env.el("frame-wrap").children[0].srcdoc,
    /base href="http:\/\/127\.0\.0\.1:9876\/k\/key123\/artifacts\/versions\/release-v1.html" target="_blank"/,
  );
  // The server answers GET with 405: opening a folder is a POST, so a link or an image cannot trigger it.
  await env.el("open-folder").onclick();
  const openFolder = env.requests.find((r) => r.url.startsWith("/api/open-folder"));
  assert.equal(openFolder.method, "POST");
  env.timers.find((t) => t.ms === 2000).fn();
  await settle();
  assert.equal(
    env.el("artifact-version").value,
    "/tmp/artifacts/versions/release-v1.html",
  );
  assert.match(env.el("frame-wrap").children[0].srcdoc, /saved version/);
  data["/api/runs"] = new Error("disconnected");
  env.timers.find((t) => t.ms === 250).fn();
  await settle();
  assert.match(env.el("runs-error").textContent, /disconnected/);
  assert.match(env.el("task-table").innerHTML, /zombie/);
  const history = {
    ...run,
    run_id: "older",
    run_name: "Completed history",
    state: "finished",
    tasks: [{ key: "old task", status: "pass" }],
  };
  data["/api/runs"] = { runs: [run, history] };
  // A restarted HUD has a new token: the app re-reads it once after a 401.
  const native = environment(data, true, {
    accept: "new",
    hudTokens: ["old", "new"],
  });
  native.nativeRuns();
  await settle();
  assert.ok(
    native.requests.some(
      (r) =>
        r.url === "http://127.0.0.1:9876/api/runs" &&
        r.headers["X-Ringside-Token"] === "new",
    ),
  );
  assert.ok(!native.requests.some((r) => r.url.endsWith("/api/viewer-ping")));
  assert.equal(native.el("compact-panel").hidden, false);
  assert.match(native.el("compact-runs").innerHTML, /Release/);
  native.nativeRuns([]);
  assert.match(native.el("compact-runs").innerHTML, /Release/);
  assert.match(native.el("recent-runs").innerHTML, /Completed history/);
  native.nativeRuns([
    { ...run, run_id: "native-only", run_name: "Offline native run" },
  ]);
  assert.doesNotMatch(
    native.el("compact-runs").innerHTML,
    /Offline native run/,
  );
  data["/api/runs"] = new Error("HUD offline");
  native.timers.find((t) => t.ms === 250).fn();
  await settle();
  assert.match(native.el("compact-runs").innerHTML, /Offline native run/);
  data["/api/runs"] = { runs: [run, history] };
  native.timers.find((t) => t.ms === 250).fn();
  await settle();
  native.nativeRuns([]);
  assert.match(native.el("compact-runs").innerHTML, /Release/);
  assert.match(native.el("recent-runs").innerHTML, /Completed history/);
  native.el("expand-button").onclick();
  await settle();
  assert.equal(native.el("compact-panel").hidden, true);
  assert.ok(native.calls.some((c) => Array.isArray(c) && c[0] === 1440));
  // The live preview asks for the stored live_path, in a project folder or not.
  const stored = {
    "site-0a1b2c3d4e5f:Build pages": "live/site-0a1b2c3d4e5f/Build-pages.html",
    "Flat run": "live/Flat-run.html",
  };
  const outputs = environment({
    "/api/runs": { runs: [] },
    "/api/library": {
      artifacts: Object.fromEntries(
        Object.entries(stored).map(([name, file]) => [
          name,
          { state: "live", live_path: `/tmp/artifacts/${file}`, versions: [] },
        ]),
      ),
    },
    ...Object.fromEntries(
      Object.values(stored).map((file) => [`/artifacts/${file}`, `page ${file}`]),
    ),
  });
  await settle();
  for (const [name, file] of Object.entries(stored)) {
    outputs.click({ output: name });
    await settle();
    assert.match(
      outputs.el("frame-wrap").children?.[0].srcdoc || "no preview",
      new RegExp(`page ${file}$`),
    );
  }
  assert.deepEqual(
    [...new Set(outputs.calls.filter((c) => c.startsWith("/artifacts/")))].sort(),
    Object.values(stored).map((file) => `/artifacts/${file}`).sort(),
  );
  const empty = environment({
    "/api/runs": { runs: [] },
    "/api/library": { artifacts: {} },
    "/api/models": { rollup: [], groups: [] },
  });
  await settle();
  assert.match(empty.el("run-picker").innerHTML, /No runs yet/);
  assert.equal(empty.el("open-folder").disabled, true);
  const signedOut = environment(data, false, { accept: "tok" });
  await settle();
  assert.match(signedOut.el("runs-error").textContent, /Signed out of Ringside/);
  assert.equal(signedOut.replaced.length, 0);

  // Polling: 250 ms for runs and the open log, one request at a time.
  const quoted = {
    ...run,
    tasks: [{ ...run.tasks[0], check_output_tail: `said "no" and 'never'` }],
  };
  const live = { ...data, "/api/runs": { runs: [quoted] } };
  const poll = environment(live, false, { accept: "tok", hash: "#launch=good-code" });
  await settle();
  assert.deepEqual(
    poll.timers.map((t) => t.ms),
    [5000, 250, 2000, 15000],
  );
  const refresh = poll.timers.find((t) => t.ms === 250).fn;
  const log = "/logs/release/redirect";
  const count = (url) => poll.calls.filter((c) => c === url).length;
  const hold = (url) => {
    const value = live[url];
    let release;
    live[url] = new Promise((resolve) => {
      release = () => {
        live[url] = value;
        resolve(value);
      };
    });
    return release;
  };
  // Open the log first so both requests are polled.
  poll.click({ action: "logs" });
  await settle();
  for (const [slow, other] of [
    ["/api/runs", log],
    [log, "/api/runs"],
  ]) {
    const release = hold(slow);
    const before = [count(slow), count(other)];
    for (let i = 0; i < 4; i++) {
      refresh();
      await settle();
    }
    assert.equal(count(slow), before[0] + 1, `${slow} piled up`);
    assert.equal(count(other), before[1] + 4, `${other} waited for ${slow}`);
    release();
    await settle();
    refresh();
    await settle();
    assert.equal(count(slow), before[0] + 2, `${slow} did not resume`);
  }
  // Every poll carries the token.
  const polled = poll.requests.filter((r) => r.url !== "/api/session");
  assert.ok(polled.length > 10);
  assert.ok(polled.every((r) => r.headers["X-Ringside-Token"] === "tok"));
  // An unchanged run is not redrawn, even with quotes in its check output.
  const redraws = poll.el("task-inspector").redraws;
  assert.ok(redraws > 0);
  refresh();
  await settle();
  assert.equal(poll.el("task-inspector").redraws, redraws);
  // The log follows its end, lets go when scrolled up, and grows in place.
  const worker = poll.el("worker-log");
  worker.clientHeight = 100;
  worker.scrollHeight = 1000;
  worker.scrollTop = 900;
  refresh();
  await settle();
  assert.equal(worker.scrollTop, 1000);
  worker.scrollTop = 885;
  refresh();
  await settle();
  assert.equal(worker.scrollTop, 885);
  live[log] += "\nmore";
  refresh();
  await settle();
  assert.equal(worker.textContent, "raw <worker> log\nmore");
  assert.equal(worker.appends, 1);
  assert.equal(worker.scrollTop, 885);

  // A paused pilot run: counted, named, and decided from the page.
  const since = new Date(Date.now() - 252_500).toISOString();
  const pausedRun = {
    run_id: "pages-1",
    run_name: "Landing pages",
    state: "live",
    started_at: now,
    tasks: [
      { key: "hero", status: "pass", verdict: "PASS" },
      { key: "footer", status: "pending" },
    ],
    pilot: {
      task: "hero",
      status: "awaiting",
      since,
      wait_s: 1800,
      revisions: 1,
      last_note: "Use the <b>dark</b> hero",
    },
  };
  const withPilot = (pilot, extra = {}) => ({
    ...pausedRun,
    ...extra,
    pilot: { ...pausedRun.pilot, ...pilot },
  });
  const decisionURL = "/api/pilot/decision";
  const openPilot = async (shownRun, answer = {}) => {
    const served = {
      "/api/runs": { runs: [shownRun] },
      "/api/library": { artifacts: {} },
      [decisionURL]: answer,
    };
    const page = environment(served, false, { accept: "tok", hash: "#launch=good-code" });
    await settle();
    return {
      ...page,
      served,
      show: async (next) => {
        served["/api/runs"] = { runs: [next] };
        page.timers.find((t) => t.ms === 250).fn();
        await settle();
      },
      sent: () => page.requests.filter((q) => q.url === decisionURL),
    };
  };
  const waiting = await openPilot(pausedRun);
  // U1: every count and state says a person is needed.
  assert.match(waiting.el("run-summary").innerHTML, />1 needs attention</);
  assert.match(waiting.el("run-meta").textContent, /Waiting for review/);
  assert.doesNotMatch(waiting.el("run-meta").textContent, /In progress/);
  assert.match(waiting.el("run-picker").innerHTML, /1 \/ 2 passed · waiting for review/);
  for (const id of ["run-picker", "running-now", "compact-runs"])
    assert.match(waiting.el(id).innerHTML, /ringside-attention\.svg/, id);
  assert.match(waiting.el("compact-attention").textContent, /^1 task needs attention$/);
  assert.match(waiting.el("compact-runs").innerHTML, /waiting for review/);
  // U2: the facts, from the run's own state.
  assert.equal(waiting.el("pilot-review").hidden, false);
  assert.equal(waiting.el("pilot-task").innerHTML, "hero");
  assert.match(
    waiting.el("pilot-facts").innerHTML,
    /^Pilot · waiting 4m 1[2-4]s · 25m 4[5-7]s left · 1 revision$/,
  );
  assert.equal(waiting.el("pilot-last-note").hidden, false);
  assert.equal(
    waiting.el("pilot-last-note").innerHTML,
    "Last note: Use the &lt;b&gt;dark&lt;/b&gt; hero",
  );
  assert.match(waiting.el("pilot-cli").innerHTML, /^\.\/ringer\.py approve pages-1 /);
  // U4: no block unless a person is needed, and an ended pilot says how it ended.
  for (const [label, other, status] of [
    ["approved", withPilot({ status: "approved" }), "In progress"],
    ["rejected", withPilot({ status: "rejected" }, { state: "finished" }), "Pilot rejected"],
    ["timeout", withPilot({ status: "timeout" }, { state: "finished" }), "Pilot review timed out"],
    ["revision-limit", withPilot({ status: "revision-limit" }, { state: "finished" }), "Pilot revision limit reached"],
    ["dead orchestrator", withPilot({}, { state: "died" }), "Stopped"],
    ["being redone", withPilot({}, { tasks: [{ key: "hero", status: "running" }] }), "In progress"],
    ["no pilot", { ...pausedRun, pilot: undefined }, "In progress"],
  ]) {
    await waiting.show(other);
    assert.equal(waiting.el("pilot-review").hidden, true, label);
    assert.ok(waiting.el("run-meta").textContent.includes(` · ${status} · `), label);
  }
  await waiting.show(withPilot({ last_note: "", revisions: 0 }));
  assert.equal(waiting.el("pilot-review").hidden, false);
  assert.equal(waiting.el("pilot-last-note").hidden, true);

  // U3: each action sends its body once, signed, with the controls off until it answers.
  for (const [choice, body] of [
    ["approve", { run_id: "pages-1", decision: "approve" }],
    ["reject", { run_id: "pages-1", decision: "reject" }],
    ["revise", { run_id: "pages-1", decision: "revise", note: "Darker hero" }],
  ]) {
    let answer;
    const page = await openPilot(pausedRun, new Promise((resolve) => (answer = resolve)));
    assert.equal(page.el("pilot-controls").disabled, false);
    if (choice === "revise") {
      page.click({ pilot: choice });
      await settle();
      assert.equal(page.sent().length, 0, "sent back without a note");
      assert.match(page.el("pilot-status").innerHTML, /Add a note/);
      page.input("pilot-note", " Darker hero ");
    }
    page.click({ pilot: choice });
    page.click({ pilot: choice });
    await settle();
    assert.equal(page.el("pilot-controls").disabled, true, `${choice} in flight`);
    assert.equal(page.el("pilot-status").hidden, true);
    assert.equal(page.sent().length, 1);
    assert.equal(page.sent()[0].method, "POST");
    assert.equal(page.sent()[0].headers["X-Ringside-Token"], "tok");
    assert.deepEqual(JSON.parse(page.sent()[0].body), body);
    answer({});
    await settle();
    assert.equal(page.el("pilot-status").innerHTML, "Decision recorded.");
    assert.equal(page.el("pilot-controls").disabled, true);
    await page.show(withPilot({ status: "approved" }));
    assert.equal(page.el("pilot-review").hidden, true);
    // A sent-back pilot that waits again starts clean.
    await page.show(withPilot({ since: now, revisions: 2 }));
    assert.equal(page.el("pilot-controls").disabled, false);
    assert.equal(page.el("pilot-status").hidden, true);
    assert.equal(page.el("pilot-note").value, "");
  }
  const refused = await openPilot(pausedRun, {
    refused: 409,
    error: "run pages-1's orchestrator exited",
  });
  refused.click({ pilot: "approve" });
  await settle();
  assert.equal(refused.el("pilot-status").hidden, false);
  assert.equal(refused.el("pilot-status").className, "error");
  assert.equal(refused.el("pilot-status").innerHTML, "run pages-1's orchestrator exited");
  assert.equal(refused.el("pilot-controls").disabled, false);
  refused.served[decisionURL] = {};
  refused.click({ pilot: "approve" });
  await settle();
  assert.equal(refused.sent().length, 2);
  assert.equal(refused.el("pilot-status").innerHTML, "Decision recorded.");

  // The message and the note belong to one run and one pause.
  const first = { ...pausedRun, run_id: "a", run_name: "First" };
  const second = { ...pausedRun, run_id: "b", run_name: "Second" };
  const pair = await openPilot(first);
  const serve = async (...runs) => {
    pair.served["/api/runs"] = { runs };
    pair.timers.find((t) => t.ms === 250).fn();
    await settle();
  };
  const message = () =>
    pair.el("pilot-status").hidden ? "" : pair.el("pilot-status").innerHTML;
  const missing = "Add a note to send it back.";
  // No run is chosen: runs that start together swap places in the server's answer on every write.
  await serve(first, second);
  const target = pair.el("run-name").textContent;
  pair.click({ pilot: "revise" });
  // At once: nothing is awaited between the click and these checks.
  assert.equal(message(), missing);
  assert.equal(pair.document.activeElement, pair.el("pilot-note"));
  for (const order of [[second, first], [first, second]]) {
    await serve(...order);
    assert.equal(pair.el("run-name").textContent, target, "another run took its place");
    assert.equal(message(), missing);
    assert.match(pair.el("run-picker").innerHTML, /First[\s\S]*Second/);
  }
  // A newer run does not take the block's place either.
  const newer = { ...second, run_id: "c", started_at: new Date(Date.now() + 5000).toISOString() };
  await serve(newer, first, second);
  assert.equal(pair.el("run-name").textContent, target);
  // Another run's block is clean, and so is this one on return.
  for (const id of ["b", "a", "b", "a"]) {
    pair.click({ run: id });
    assert.equal(message(), "", `message carried to ${id}`);
    assert.equal(pair.el("pilot-note").value, "", `note carried to ${id}`);
    pair.click({ pilot: "revise" });
    assert.equal(message(), missing);
    pair.input("pilot-note", `for ${id}`);
    pair.el("pilot-note").value = `for ${id}`;
  }
  // The block hides for a redo; the same pause or a new one then starts clean.
  for (const again of [first, { ...first, pilot: { ...first.pilot, since: now } }]) {
    pair.input("pilot-note", "");
    pair.click({ pilot: "revise" });
    assert.equal(message(), missing);
    pair.input("pilot-note", "Darker");
    pair.el("pilot-note").value = "Darker";
    await serve({ ...first, tasks: [{ key: "hero", status: "running" }] });
    assert.equal(pair.el("pilot-review").hidden, true);
    await serve(again);
    assert.equal(pair.el("pilot-review").hidden, false);
    assert.equal(message(), "", "message carried across a redo");
    assert.equal(pair.el("pilot-note").value, "", "note carried across a redo");
    pair.click({ pilot: "revise" });
    assert.equal(pair.sent().length, 0, "sent an old note");
  }

  // U5: three labelled buttons and a labelled field, all inside the fieldset that disables them.
  const [html, css] = ["ringside.html", "ringside.css"].map((name) =>
    fs.readFileSync(path.join(__dirname, "../dashboard", name), "utf8"),
  );
  const block = html.match(/<section\s+id="pilot-review"[\s\S]*?<\/section>/)[0];
  const controls = block.match(/<fieldset id="pilot-controls"[\s\S]*?<\/fieldset>/)[0];
  const text = (markup) =>
    markup.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim();
  const buttons = [
    ...controls.matchAll(/<button\s+data-pilot="(\w+)"[^>]*>([\s\S]*?)<\/button/g),
  ].map((m) => [m[1], text(m[2])]);
  assert.deepEqual(buttons, [
    ["approve", "Approve"],
    ["reject", "Reject"],
    ["revise", "Send back"],
  ]);
  assert.match(controls, /<label for="pilot-note">Note<\/label/);
  assert.match(controls, /<input id="pilot-note"/);
  // Contrast from the tokens the rules name, never from a rendered style.
  const tokens = Object.fromEntries(
    [...css.matchAll(/--(\w+):\s*(#[0-9a-f]{6});/g)].map((m) => [m[1], m[2]]),
  );
  const token = (selector, property) => {
    const values = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
      .filter((m) => m[1].split(",").some((one) => one.trim() === selector))
      .map((m) => m[2].match(new RegExp(`(?:^|[;\\s])${property}:\\s*var\\(--(\\w+)\\)`))?.[1])
      .filter(Boolean);
    assert.ok(tokens[values.at(-1)], `${selector} names no ${property} token`);
    return tokens[values.at(-1)];
  };
  const luminance = (hex) => {
    const [red, green, blue] = [1, 3, 5].map((i) => {
      const c = parseInt(hex.slice(i, i + 2), 16) / 255;
      return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue;
  };
  const contrasts = [
    ["task and label", ":root", ".panel"],
    ["facts", ".meta", ".panel"],
    ["approve", ".primary", ".primary"],
    ["reject and send back", "button", "button"],
    ["note", "input", "input"],
    ["recorded", ".pass", ".panel"],
    ["error", ".error", ".panel"],
    ["command line", ".pilot-cli", ".panel"],
  ].map(([name, ink, ground]) => {
    const [light, dark] = [
      luminance(token(ink, "color")),
      luminance(token(ground, "background")),
    ].sort((a, b) => b - a);
    const ratio = (light + 0.05) / (dark + 0.05);
    assert.ok(ratio >= 4.5, `${name}: ${ratio.toFixed(2)}`);
    return ratio;
  });
  assert.equal(contrasts.length, 8);

  // U7: everything shown except the notes and the command line.
  await waiting.show(pausedRun);
  const shown = [
    waiting.el("pilot-task").innerHTML,
    waiting.el("pilot-facts").innerHTML,
    text(block),
  ].join(" ");
  assert.match(shown, /hero .*Approve Reject Note Send back$/);
  assert.ok(shown.length < 120, `${shown.length} characters: ${shown}`);

  // The per-run page (`--browser`) has its own runs poll.
  const legacy = fs.readFileSync(
    path.join(__dirname, "../dashboard/dashboard.html"),
    "utf8",
  );
  assert.match(legacy, /setInterval\(pollLocalState, 250\)/);
  const answers = [];
  const legacyPoll = vm.runInNewContext(
    `let localStatePollInFlight = false, localStatePollFailed = false, signedOut = false;
    const IS_TAURI = true;
    ${legacy.match(/async function pollLocalState\(\) \{[\s\S]*?\n    \}\n/)[0]}
    pollLocalState`,
    {
      ringsideSession: {
        fetch: () => new Promise((resolve) => answers.push(resolve)),
      },
      update() {},
    },
  );
  legacyPoll();
  legacyPoll();
  assert.equal(answers.length, 1);
  answers[0]({ ok: false });
  await settle();
  legacyPoll();
  assert.equal(answers.length, 2);
  console.log(
    "PASS: retry evidence, escaping, task search, raw logs, model filtering, dead workers, saved versions, reconnect, native compact/expand, empty states, sign-in, signed out, native token re-read, 250 ms polling without pile-up, pilot review",
  );
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
