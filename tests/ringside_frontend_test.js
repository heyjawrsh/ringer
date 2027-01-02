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
    focus() {}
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
      requests.push({ url: String(url), headers, method: options.method || "GET" });
      const resource = String(url).replace(/^http:\/\/127\.0\.0\.1:9876/, "");
      if (resource === "/api/session") {
        const ok = JSON.parse(options.body).code === "good-code";
        return { ok, status: ok ? 200 : 403, json: async () => SESSION };
      }
      if (auth.accept && headers["X-Ringside-Token"] !== auth.accept)
        return { ok: false, status: 401, json: async () => ({}) };
      const value = await payload[resource];
      if (value instanceof Error) throw value;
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
    "PASS: retry evidence, escaping, task search, raw logs, model filtering, dead workers, saved versions, reconnect, native compact/expand, empty states, sign-in, signed out, native token re-read, 250 ms polling without pile-up",
  );
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
