"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { DraftStore, MAX_DRAFT_BYTES, MAX_WORKSPACES } = require("../drafts");

test("draft storage bounds UTF-8 bytes and does not restore a stale replacement", () => {
  const store = new DraftStore();
  assert.equal(store.save("workspace", "Earlier draft", null), true);
  assert.equal(
    store.save("workspace", "漢".repeat(MAX_DRAFT_BYTES / 2), null),
    false,
  );
  const restored = store.restore("workspace");
  assert.equal(restored.text, "");
  assert.equal(restored.omitted, true);
  assert.equal(store.save("workspace", "Shortened draft", null), true);
  assert.equal(store.restore("workspace").omitted, false);
});

test("draft cache retains a bounded number of most recently used workspaces", () => {
  const store = new DraftStore();
  for (let index = 0; index < MAX_WORKSPACES; index++)
    store.save(`project-${index}`, `draft-${index}`, null);
  store.save("project-0", "Recently edited", null);
  store.save("extra", "New draft", null);
  assert.equal(store.restore("project-1"), undefined);
  assert.equal(store.restore("project-0").text, "Recently edited");
  assert.equal(store.workspaces.size, MAX_WORKSPACES);
});

test("completed tasks lose pending replay and uncertainty metadata", () => {
  const store = new DraftStore();
  store.save("workspace", "Next draft", "Delivered task");
  store.session("workspace", "session");
  store.interrupted("workspace");
  assert.equal(store.restore("workspace").uncertain, true);
  store.completed("workspace");
  store.interrupted("workspace");
  assert.equal(store.restore("workspace").uncertain, false);
  assert.equal(store.restore("workspace").pending, null);
  assert.equal(store.restore("workspace").text, "Next draft");
});
