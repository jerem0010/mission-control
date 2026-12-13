import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const source = await readFile(new URL("../mission_control/static/app.js", import.meta.url), "utf8");
const { sessionLabel } = await import("data:text/javascript;base64," + Buffer.from(source).toString("base64"));

test("session labels prefer native text, with visibly distinguished directory inference", () => {
  const record = {
    id: "9b7896c2-24dd-4050-802a-aa2dd383b6ac",
    cwd: "/synthetic/session-directory",
    title: "<img src=x> Titre natif",
    started_at: "2025-01-01T10:00:00Z",
    project_id: null,
    inferred_project_id: "directory-match",
  };
  assert.ok(sessionLabel(record).startsWith(record.title));
  assert.match(sessionLabel(record), /projet déduit/i);
  assert.ok(sessionLabel({ ...record, title: null }).startsWith("session-directory"));
  assert.ok(sessionLabel({ ...record, title: null, cwd: null }).startsWith("9b7896c2"));
  assert.doesNotMatch(
    sessionLabel({ ...record, project_id: "native", inferred_project_id: null }),
    /projet déduit/i,
  );
});
