import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";

const source = await readFile(new URL("../mission_control/static/app.js", import.meta.url), "utf8");
const moduleUrl = `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
const { createTextElement, flattenAgents } = await import(moduleUrl);

function edge(id, parent, child) {
  return { id, parent_agent_id: parent, child_agent_id: child, relationship_status: "open" };
}

test("arbitrary agent depth is flattened without recursion", () => {
  const length = 12_000;
  const agents = Array.from({ length }, (_, index) => ({ id: `agent-${index}` }));
  const edges = agents.slice(1).map((agent, index) => edge(agent.id, agents[index].id, agent.id));

  const rows = flattenAgents(agents, edges, agents[0].id);

  assert.equal(rows.length, length);
  assert.equal(rows[0].depth, 0);
  assert.equal(rows.at(-1).depth, length - 1);
  assert.equal(rows.at(-1).agent.id, agents.at(-1).id);
});

test("cycles, orphan edges and opaque identifiers retain all visible agents once", () => {
  const agents = ["__proto__", "constructor", "node/with?&", "separate"].map((id) => ({ id }));
  const edges = [
    edge("to-child", "__proto__", "constructor"),
    edge("cycle", "constructor", "__proto__"),
    edge("first-parent", "constructor", "node/with?&"),
    edge("second-parent", "__proto__", "node/with?&"),
    edge("orphan", "missing", "separate"),
  ];

  const rows = flattenAgents(agents, edges, "__proto__");

  assert.equal(rows.length, agents.length);
  assert.deepEqual(new Set(rows.map((row) => row.agent.id)), new Set(agents.map((agent) => agent.id)));
  const byId = new Map(rows.map((row) => [row.agent.id, row]));
  assert.deepEqual(new Set(byId.get("node/with?&").incoming.map((item) => item.id)),
    new Set(["first-parent", "second-parent"]));
  assert.deepEqual(byId.get("separate").incoming.map((item) => item.id), ["orphan"]);
});

test("untrusted telemetry remains literal text", () => {
  const text = '<img src=x onerror="throw new Error()"> & <b>';
  const tag = {
    textContent: "",
    set innerHTML(_) {
      assert.fail("Untrusted text was assigned as HTML");
    },
  };
  globalThis.document = {
    createElement(name) {
      assert.equal(name, "span");
      return tag;
    },
  };
  try {
    assert.equal(createTextElement("span", text, "label"), tag);
    assert.equal(tag.textContent, text);
    assert.doesNotMatch(source, /\b(?:innerHTML|outerHTML|insertAdjacentHTML)\b/);
  } finally {
    delete globalThis.document;
  }
});
