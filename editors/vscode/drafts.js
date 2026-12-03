"use strict";

const MAX_DRAFT_BYTES = 1024 * 1024;
const MAX_WORKSPACES = 8;

// Volatile handoff between panels. Never write draft text to workspace settings
// or automatically send a recovered task to the backend.
class DraftStore {
  constructor() {
    this.workspaces = new Map();
  }

  entry(workspace) {
    const value = this.workspaces.get(workspace) || {};
    this.workspaces.delete(workspace);
    this.workspaces.set(workspace, value);
    while (this.workspaces.size > MAX_WORKSPACES)
      this.workspaces.delete(this.workspaces.keys().next().value);
    return value;
  }

  save(workspace, text, pending) {
    if (
      typeof text !== "string" ||
      (pending !== null && typeof pending !== "string")
    )
      return false;
    const value = this.entry(workspace);
    const fits =
      Buffer.byteLength(text) <= MAX_DRAFT_BYTES &&
      (pending === null || Buffer.byteLength(pending) <= MAX_DRAFT_BYTES);
    // An oversized replacement must not silently restore a stale earlier draft.
    value.text = Buffer.byteLength(text) <= MAX_DRAFT_BYTES ? text : "";
    value.pending =
      pending !== null && Buffer.byteLength(pending) <= MAX_DRAFT_BYTES
        ? pending
        : null;
    value.omitted = !fits;
    return fits;
  }

  session(workspace, sessionId) {
    this.entry(workspace).sessionId = sessionId;
  }

  completed(workspace) {
    const value = this.entry(workspace);
    value.pending = null;
    value.uncertain = false;
  }

  interrupted(workspace) {
    const value = this.entry(workspace);
    if (value.pending) value.uncertain = true;
  }

  restore(workspace) {
    const value = this.workspaces.get(workspace);
    return value ? { ...value } : undefined;
  }
}

module.exports = { DraftStore, MAX_DRAFT_BYTES, MAX_WORKSPACES };
