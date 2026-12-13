import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const source = await readFile(new URL("../mission_control/static/app.js", import.meta.url), "utf8");
const { init } = await import("data:text/javascript;base64," + Buffer.from(source).toString("base64"));

class TestNode {
  constructor(fragment = false) {
    this.fragment = fragment;
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.classes = new Set();
    this.classList = {
      toggle: (name, enabled) => enabled ? this.classes.add(name) : this.classes.delete(name),
    };
    this.selectedIndex = 0;
    this.value = "";
    this.content = "";
  }

  append(...nodes) {
    for (const node of nodes) this.children.push(...(node.fragment ? node.children : [node]));
  }

  replaceChildren(...nodes) {
    this.children = [];
    this.content = "";
    this.append(...nodes);
  }

  get textContent() {
    return this.content + this.children.map((node) => node.textContent).join("");
  }

  set textContent(text) {
    this.content = String(text);
    this.children = [];
  }

  setAttribute(key, value) {
    this.attributes.set(key, value);
  }

  addEventListener(event, listener) {
    this.listeners.set(event, listener);
  }

  dispatch(event) {
    return this.listeners.get(event)();
  }
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

async function dashboard(t) {
  const nodes = new Map();
  const byId = (id) => {
    if (!nodes.has(id)) nodes.set(id, new TestNode());
    return nodes.get(id);
  };
  byId("live-toggle").checked = true;
  byId("token-scope").value = "response";
  const tabs = ["activities", "turns", "communications", "tokens"].map((view) =>
    Object.assign(new TestNode(), { dataset: { view } })
  );
  const now = { value: 0 };
  const timers = new Map();
  let timerId = 0;
  const calls = [];
  const state = {
    revision: "initial",
    collected: "2025-01-01T02:00:00Z",
    failing: false,
    failingHistory: false,
    blocked: false,
    newItems: false,
    requestsInFlight: 0,
    maxRequestsInFlight: 0,
    unblock: null,
  };
  const replace = (name, replacement) => {
    const original = globalThis[name];
    globalThis[name] = replacement;
    t.after(() => {
      if (original === undefined) delete globalThis[name];
      else globalThis[name] = original;
    });
  };
  replace("document", {
    getElementById: byId,
    createElement: () => new TestNode(),
    createDocumentFragment: () => new TestNode(true),
    createTextNode: (value) => Object.assign(new TestNode(), { textContent: value }),
    querySelectorAll: () => tabs,
  });
  replace("setTimeout", (callback, delay) => {
    timers.set(++timerId, { callback, when: now.value + delay });
    return timerId;
  });
  replace("clearTimeout", (id) => timers.delete(id));
  const session = (id) => ({ id, root_agent_id: id, started_at: null });
  const agent = (id, label, status) => ({
    id, thread_id: id, instance_name: label,
    latest_turn: status ? { status, started_at: "2025-01-01T02:00:00Z" } : null,
  });
  const topology = (id) => ({
    session: session(id),
    agents: id === "root"
      ? [
        agent("root", "Principal"),
        agent("worker", "Auxiliaire", state.newItems ? "completed" : "running"),
        ...(state.newItems ? [agent("new-worker", "Nouvel agent")] : []),
      ]
      : [agent("other", "Autre agent")],
    edges: id === "root" ? [{ parent_agent_id: "root", child_agent_id: "worker", relationship_status: "open" }] : [],
  });
  const response = (payload) => ({ ok: true, json: async () => payload });
  replace("fetch", async (address, options) => {
    assert.ok(address.startsWith("/api/v1/"));
    assert.equal(options.mode, "same-origin");
    const url = new URL(address, "http://127.0.0.1:8000");
    const route = url.pathname.split("/").at(-1);
    calls.push({ route, query: url.searchParams, method: options.method });
    if (route === "live" || route === "refresh") {
      assert.equal(options.method, "POST");
      state.requestsInFlight += 1;
      state.maxRequestsInFlight = Math.max(state.requestsInFlight, state.maxRequestsInFlight);
      try {
        if (route === "live" && state.blocked) {
          await new Promise((resolve, reject) => {
            state.unblock = resolve;
            options.signal.addEventListener("abort", () => reject(new Error("request timeout")), { once: true });
          });
        }
        if (state.failing) return { ok: false, status: 503 };
        return response({
          revision: state.revision, collected_at: state.collected, issues: [], interval_seconds: 2,
        });
      } finally {
        state.requestsInFlight -= 1;
      }
    }
    if (route === "projects") return response({ items: [] });
    if (route === "sessions") return response({
      items: state.newItems ? [session("root"), session("other")] : [session("other"), session("root")],
    });
    if (route === "topology") return response(topology(url.searchParams.get("session_id")));
    if (route === "agent") return response(
      ["root", "worker", "new-worker", "other"]
        .map((id) => topology(id === "other" ? "other" : "root").agents.find((item) => item.id === id))
        .find((item) => item?.id === url.searchParams.get("agent_id"))
    );
    if (route === "activities") {
      if (state.failingHistory) return { ok: false, status: 503 };
      const offset = Number(url.searchParams.get("offset"));
      return response({
        items: [{ id: "visible-event", agent_id: "worker", kind: state.newItems ? "Observation ajoutée" : "Événement initial" }],
        total: 45,
        next_offset: offset === 0 ? 40 : null,
      });
    }
    if (route === "communications") return response({
      items: [{ id: "comm", sender_agent_id: "worker", recipient_agent_id: null, trigger_turn: true }],
      total: 1, next_offset: null,
    });
    if (route === "tokens") return response({
      session: { known_threads: 2, threads_with_snapshot: 1, totals: { total_tokens: null } },
      agent: { thread: { total_tokens: state.newItems ? 12 : 7 }, reported_tokens_used: null },
    });
    if (route === "token-observations") return response({
      items: [{ id: "response-1", scope: "usage", response_id: "response-test", total_tokens: state.newItems ? 12 : 7 }],
      total: 1, next_offset: null,
    });
    assert.fail("unexpected synthetic endpoint: " + route);
  });

  async function advance(milliseconds) {
    const target = now.value + milliseconds;
    for (;;) {
      const next = [...timers].filter(([, timer]) => timer.when <= target)
        .sort((left, right) => left[1].when - right[1].when)[0];
      if (!next) break;
      now.value = next[1].when;
      timers.delete(next[0]);
      next[1].callback();
      await settle();
    }
    now.value = target;
    await settle();
  }
  const count = (route) => calls.filter((call) => call.route === route).length;
  const agentButton = (id) => byId("agent-tree").children.map((row) => row.children[0])
    .find((button) => button.title === id);
  const selected = (id) => agentButton(id).attributes.get("aria-pressed") === "true";
  init();
  return { byId, tabs, state, calls, count, advance, agentButton, selected };
}

test("live revision updates refresh the visible page without resetting project, session, or agent", async (t) => {
  const d = await dashboard(t);
  await d.advance(0);
  assert.match(d.byId("live-status").textContent, /connect/i);
  const project = d.byId("project-select");
  project.selectedIndex = 1;
  project.dispatch("change");
  await settle();
  const session = d.byId("session-select");
  session.selectedIndex = 1;
  session.dispatch("change");
  await settle();
  d.agentButton("worker").dispatch("click");
  await settle();
  assert.equal(d.selected("worker"), true);
  assert.match(d.byId("agent-status").textContent, /en cours/i);
  const oldTree = d.byId("agent-tree").children[0];
  const oldTopologies = d.count("topology");

  d.byId("next-page").dispatch("click");
  await settle();
  assert.equal(d.calls.findLast((call) => call.route === "activities").query.get("offset"), "40");
  d.state.collected = "2025-01-01T02:00:02Z";
  const previousTime = d.byId("snapshot-time").textContent;
  await d.advance(2000);
  assert.notEqual(d.byId("snapshot-time").textContent, previousTime);
  assert.equal(d.count("topology"), oldTopologies);
  assert.equal(d.byId("agent-tree").children[0], oldTree);

  d.state.revision = "changed";
  d.state.newItems = true;
  await d.advance(2000);
  assert.equal(session.selectedIndex, 0);
  assert.equal(project.selectedIndex, 1);
  assert.equal(d.calls.findLast((call) => call.route === "sessions").query.get("unassigned"), "true");
  assert.equal(d.selected("worker"), true);
  assert.ok(d.agentButton("new-worker"));
  assert.match(d.byId("agent-status").textContent, /terminé/i);
  assert.match(d.byId("agent-details").textContent, /Cycle de vieInconnu/);
  assert.match(d.byId("history-list").textContent, /Observation ajoutée/);
  const page = d.calls.findLast((call) => call.route === "activities");
  assert.equal(page.query.get("session_id"), "root");
  assert.equal(page.query.get("offset"), "40");
  assert.equal(d.byId("history-list").children.length, 1);

  d.tabs[2].dispatch("click");
  await settle();
  assert.match(d.byId("history-list").textContent, /Auxiliaire → Participant inconnu/);
  d.tabs[3].dispatch("click");
  await settle();
  assert.match(d.byId("history-list").textContent, /12 jetons/);
  assert.match(d.byId("token-summary").textContent, /1 sur 2 fils connus/);
});

test("an interrupted poll retains the last view, retries, and respects pause and manual refresh", async (t) => {
  const d = await dashboard(t);
  await d.advance(0);
  const previousTime = d.byId("snapshot-time").textContent;
  const previousView = d.byId("agent-tree").textContent;
  d.state.failing = true;
  await d.advance(2000);
  assert.match(d.byId("live-status").textContent, /reconnexion/i);
  assert.equal(d.byId("snapshot-time").textContent, previousTime);
  assert.equal(d.byId("agent-tree").textContent, previousView);

  d.state.failing = false;
  d.state.revision = "recovered";
  d.state.collected = "2025-01-01T02:15:00Z";
  await d.advance(4000);
  assert.match(d.byId("live-status").textContent, /connecté/i);
  assert.notEqual(d.byId("snapshot-time").textContent, previousTime);

  d.byId("live-toggle").checked = false;
  d.byId("live-toggle").dispatch("change");
  assert.match(d.byId("live-status").textContent, /pause/i);
  const stopped = d.count("live");
  await d.advance(10000);
  assert.equal(d.count("live"), stopped);
  await d.byId("refresh").dispatch("click");
  await settle();
  assert.equal(d.count("refresh"), 1);
  assert.equal(d.count("live"), stopped);

  d.byId("live-toggle").checked = true;
  d.byId("live-toggle").dispatch("change");
  await d.advance(0);
  assert.equal(d.count("live"), stopped + 1);
  assert.match(d.byId("live-status").textContent, /connecté/i);
});

test("a stalled poll is timed out before another probe starts", async (t) => {
  const d = await dashboard(t);
  d.state.blocked = true;
  await d.advance(0);
  await d.advance(14000);
  assert.equal(d.count("live"), 1);
  d.state.blocked = false;
  await d.advance(1000);
  assert.match(d.byId("live-status").textContent, /reconnexion/i);
  await d.advance(4000);
  assert.equal(d.count("live"), 2);
  assert.equal(d.state.maxRequestsInFlight, 1);
  assert.match(d.byId("live-status").textContent, /connecté/i);
});

test("manual refresh waits for an already pending live request", async (t) => {
  const d = await dashboard(t);
  d.state.blocked = true;
  await d.advance(0);
  const refresh = d.byId("refresh").dispatch("click");
  await settle();
  assert.equal(d.count("live"), 1);
  assert.equal(d.count("refresh"), 0);
  d.state.blocked = false;
  d.state.unblock();
  await refresh;
  assert.equal(d.count("refresh"), 1);
  assert.equal(d.state.maxRequestsInFlight, 1);
});

test("the same revision is retried after interruption while updating history", async (t) => {
  const d = await dashboard(t);
  await d.advance(0);
  d.state.newItems = true;
  d.state.revision = "pending-revision";
  d.state.failingHistory = true;
  await d.advance(2000);
  assert.match(d.byId("live-status").textContent, /reconnexion/i);
  assert.match(d.byId("history-list").textContent, /Événement initial/);

  d.state.failingHistory = false;
  await d.advance(4000);
  assert.match(d.byId("live-status").textContent, /connecté/i);
  assert.match(d.byId("history-list").textContent, /Observation ajoutée/);
});
