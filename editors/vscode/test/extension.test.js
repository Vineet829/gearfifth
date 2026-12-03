"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function host() {
  const commands = new Map();
  const timers = new Map();
  const errors = [];
  const diagnostics = [];
  const panels = [];
  const clients = [];
  const settings = [];
  let choice;
  const clock = { t: 5000 };
  const output = {
    appendLine: (line) => diagnostics.push(line),
    show: () => {
      output.shown = true;
    },
    dispose() {},
  };
  class Transport {
    constructor(python, receive) {
      this.python = python;
      this.receive = receive;
      this.requests = [];
      this.stderr = "";
      this.child = { stdin: { writable: true } };
      this.closeCount = 0;
      clients.push(this);
    }
    request(method, params) {
      const id = this.requests.length + 1;
      this.requests.push({ id, method, params });
      return id;
    }
    reply(method, result = {}) {
      const request = this.requests.find((item) => item.method === method);
      assert(request, `Expected ${method} request`);
      if (method === "open" && result.result)
        result = {
          ...result,
          result: { protocol_version: 1, ...result.result },
        };
      this.receive({ id: request.id, ...result });
    }
    close() {
      this.closeCount++;
      return this.stopped || Promise.resolve();
    }
  }
  const vscode = {
    workspace: {
      isTrusted: true,
      workspaceFolders: [{ uri: { scheme: "file", fsPath: "/test/project" } }],
      getConfiguration: () => ({ get: () => "/test/python" }),
    },
    window: {
      createOutputChannel: () => output,
      showErrorMessage: async (...args) => {
        errors.push(args);
        return choice;
      },
      showInformationMessage: async () => {},
      createWebviewPanel: () => {
        let receive, dispose;
        const panel = {
          webview: {
            cspSource: "vscode-webview:",
            asWebviewUri: (uri) => ({
              toString: () => `webview:${uri.fsPath}`,
            }),
            onDidReceiveMessage: (fn) => {
              receive = fn;
            },
            postMessage: (value) => panel.messages.push(value),
          },
          messages: [],
          // The panel's visibility, as VS Code reports it, and its change event.
          visible: true,
          viewState: [],
          onDidChangeViewState: (fn) => panel.viewState.push(fn),
          show(visible) {
            panel.visible = visible;
            for (const fn of panel.viewState) fn({ webviewPanel: panel });
          },
          reveal() {
            this.revealed = true;
          },
          onDidDispose: (fn) => {
            dispose = fn;
          },
          dispose: () => dispose(),
          message: (value) => receive(value),
        };
        panels.push(panel);
        return panel;
      },
    },
    commands: {
      registerCommand: (name, fn) => {
        commands.set(name, fn);
        return {};
      },
      executeCommand: async (...args) => settings.push(args),
    },
    Uri: {
      joinPath: (uri, ...parts) => ({
        fsPath: path.join(uri.fsPath, ...parts),
      }),
    },
    ViewColumn: { Beside: 2 },
  };
  const context = {
    subscriptions: [],
    extensionUri: { fsPath: path.join(__dirname, "..") },
    workspaceState: { update: async () => {}, get: () => "" },
  };
  const module = { exports: {} };
  vm.runInNewContext(
    fs.readFileSync(path.join(__dirname, "../extension.js"), "utf8"),
    {
      require: (name) =>
        name === "vscode"
          ? vscode
          : name === "./transport"
            ? { Transport }
            : name === "./drafts"
              ? require("../drafts")
              : require(name),
      module,
      process: { platform: "darwin" },
      // The host's clock (performance.now), moved by the tests.
      performance: { now: () => clock.t },
      setTimeout: (fn, delay) => {
        const id = {};
        timers.set(id, { fn, delay });
        return id;
      },
      clearTimeout: (id) => timers.delete(id),
    },
  );
  return {
    clock,
    vscode,
    context,
    commands,
    clients,
    panels,
    timers,
    errors,
    diagnostics,
    output,
    settings,
    choose: (value) => {
      choice = value;
    },
    activate: () => module.exports.activate(context),
    deactivate: () => module.exports.deactivate(),
  };
}

async function opened() {
  const fixture = host();
  fixture.activate();
  await fixture.commands.get("gearfifth.open")();
  fixture.panel = fixture.panels[0];
  fixture.client = fixture.clients[0];
  return fixture;
}

function expire(fixture) {
  assert.equal(fixture.timers.size, 1);
  const [id, timer] = [...fixture.timers][0];
  assert.equal(timer.delay, 30000);
  fixture.timers.delete(id);
  timer.fn();
}

test("only a trusted local workspace can start the backend", async () => {
  const fixture = host();
  fixture.activate();
  fixture.vscode.workspace.isTrusted = false;
  await fixture.commands.get("gearfifth.open")();
  assert.equal(fixture.clients.length, 0);
  assert.match(fixture.errors[0][0], /trusted workspace/);
});

test("invalid interpreter settings cannot create an orphan panel", async () => {
  const fixture = host();
  fixture.activate();
  fixture.vscode.workspace.getConfiguration = () => ({ get: () => 42 });
  await fixture.commands.get("gearfifth.open")();
  assert.equal(fixture.clients.length, 0);
  assert.equal(fixture.panels.length, 0);
  assert.match(fixture.errors[0][0], /Python executable/);
});

test("webview, backend and history have separate bounded startup waits", async () => {
  const fixture = await opened();
  assert.equal(fixture.client.requests.length, 0);
  fixture.panel.message({ type: "ready" });
  assert.equal(fixture.client.requests[0].method, "open");
  fixture.client.reply("open", { result: { session_id: "saved-session" } });
  fixture.panel.message({ method: "history", params: {} });
  fixture.client.reply("history", { result: { items: [] } });
  assert.equal(fixture.timers.size, 0);
  assert.equal(fixture.errors.length, 0);
  fixture.panel.message({ method: "send", params: { text: "Work" } });
  assert.equal(fixture.client.requests.at(-1).method, "send");
  assert.equal(
    fixture.timers.size,
    0,
    "A working task has no startup deadline",
  );
});

for (const stage of ["page", "backend", "history"]) {
  test(`${stage} timeout closes the backend and reports recovery once`, async () => {
    const fixture = await opened();
    if (stage !== "page") fixture.panel.message({ type: "ready" });
    if (stage === "history") {
      fixture.client.reply("open", { result: { session_id: "session" } });
      fixture.panel.message({ method: "history", params: {} });
    }
    expire(fixture);
    assert.equal(fixture.client.closeCount, 1);
    assert.equal(fixture.errors.length, 1);
    assert.match(fixture.errors[0][0], new RegExp(stage));
    fixture.client.receive({ transport_closed: true });
    fixture.panel.message({ type: "ready" });
    assert.equal(fixture.errors.length, 1);
    assert.equal(fixture.timers.size, 0);
    if (stage !== "page") {
      assert.match(
        fixture.panel.messages.at(-1).transport_error,
        /Close this panel/,
      );
    }
  });
}

test("missing Python module keeps bounded diagnostics and a settings action", async () => {
  const fixture = await opened();
  fixture.choose("Python Settings");
  fixture.client.receive({
    transport_closed: true,
    stderr: "x".repeat(10000) + "No module named gearfifth.server",
    exit_code: 1,
  });
  await Promise.resolve();
  assert.match(fixture.errors[0][0], /gearfifth.pythonPath/);
  assert.match(fixture.diagnostics.at(-1), /No module named gearfifth.server/);
  assert.ok(fixture.diagnostics.at(-1).length <= 8192);
  assert.equal(fixture.settings[0][0], "workbench.action.openSettings");
  assert.equal(fixture.settings[0][1], "gearfifth.pythonPath");
});

test("open rejection leaves no orphan backend or startup timer", async () => {
  const fixture = await opened();
  fixture.panel.message({ type: "ready" });
  fixture.client.reply("open", {
    error: { message: "Session is already locked" },
  });
  assert.equal(fixture.client.closeCount, 1);
  assert.equal(fixture.timers.size, 0);
  assert.match(fixture.errors[0][0], /Session is already locked/);
});

test("startup waits for a person's approval without expiring its backend", async () => {
  const fixture = await opened();
  fixture.panel.message({ type: "ready" });
  fixture.client.receive({ approval: { request_id: "hook-approval" } });
  assert.equal(fixture.timers.size, 0);
  fixture.clock.t += 1000; // the person reads the question
  fixture.panel.message({
    method: "approve",
    params: { request_id: "hook-approval", response: { decision: "deny", scope: "once" } },
  });
  assert.equal(fixture.client.requests.at(-1).method, "approve");
  fixture.client.receive({
    event: { kind: { type: "approval_resolved", request_id: "hook-approval" } },
  });
  assert.equal(fixture.timers.size, 1);
  fixture.client.reply("open", { result: { session_id: "session" } });
  fixture.panel.message({ method: "history", params: {} });
  fixture.client.reply("history", { result: { items: [] } });
  assert.equal(fixture.timers.size, 0);
  assert.equal(fixture.client.closeCount, 0);
});

test("disposing a panel cancels startup and permits a fresh opening", async () => {
  const fixture = await opened();
  fixture.panel.dispose();
  assert.equal(fixture.timers.size, 0);
  fixture.client.receive({ transport_closed: true });
  assert.equal(fixture.errors.length, 0);
  await fixture.commands.get("gearfifth.open")();
  assert.equal(fixture.clients.length, 2);
  assert.equal(fixture.panels.length, 2);
});

test("immediate reopen waits until the old backend has released its session", async () => {
  const fixture = await opened();
  let stopped;
  fixture.client.stopped = new Promise((resolve) => {
    stopped = resolve;
  });
  fixture.panel.dispose();
  const reopened = fixture.commands.get("gearfifth.open")();
  await Promise.resolve();
  assert.equal(fixture.clients.length, 1);
  stopped();
  await reopened;
  assert.equal(fixture.clients.length, 2);
});

test("extension deactivation clears startup without a spurious error", async () => {
  const fixture = await opened();
  fixture.deactivate();
  assert.equal(fixture.timers.size, 0);
  assert.equal(fixture.client.closeCount, 1);
  fixture.client.receive({ transport_closed: true });
  assert.equal(fixture.errors.length, 0);
});

test("closing and reopening hands off the draft without sending it", async () => {
  const fixture = await opened();
  fixture.panel.message({
    type: "draft_changed",
    text: "Unsent plan",
    pending: null,
  });
  fixture.panel.dispose();
  const reopened = await fixture.commands.get("gearfifth.open")();
  reopened.panel.message({ type: "ready" });
  reopened.transport.reply("open", {
    result: { session_id: "new-session", workspace: "/test/project" },
  });
  assert.equal(
    reopened.panel.messages.find((item) => item.restore_draft).restore_draft
      .text,
    "Unsent plan",
  );
  assert.deepEqual(
    reopened.transport.requests.map((item) => item.method),
    ["open"],
  );
});

test("interrupted tasks retain session and uncertainty across panel replacement", async () => {
  const fixture = await opened();
  fixture.panel.message({ type: "ready" });
  fixture.client.reply("open", {
    result: { session_id: "interrupted-session" },
  });
  fixture.panel.message({
    type: "draft_changed",
    text: "Next draft",
    pending: "Possibly delivered task",
  });
  fixture.client.receive({ transport_error: "Pipe closed" });
  fixture.panel.dispose();
  const reopened = await fixture.commands.get("gearfifth.open")();
  reopened.panel.message({ type: "ready" });
  reopened.transport.reply("open", {
    result: { session_id: "interrupted-session", workspace: "/test/project" },
  });
  const recovery = reopened.panel.messages.find(
    (item) => item.restore_draft,
  ).restore_draft;
  assert.equal(recovery.pending, "Possibly delivered task");
  assert.equal(recovery.text, "Next draft");
  assert.equal(recovery.uncertain, true);
  assert.equal(recovery.sessionId, "interrupted-session");
  assert.equal(
    reopened.transport.requests[0].params.session_id,
    "interrupted-session",
  );
  assert.equal(
    reopened.transport.requests.length,
    1,
    "Recovery must never replay the task",
  );
});

test("drafts and recovery session IDs never cross workspace boundaries", async () => {
  const fixture = await opened();
  fixture.panel.message({
    type: "draft_changed",
    text: "Private project draft",
    pending: "Task",
  });
  fixture.panel.dispose();
  fixture.vscode.workspace.workspaceFolders = [
    { uri: { scheme: "file", fsPath: "/other/project" } },
  ];
  const reopened = await fixture.commands.get("gearfifth.open")();
  reopened.panel.message({ type: "ready" });
  assert.equal(reopened.panel.messages.length, 0);
  assert.equal(reopened.transport.requests[0].params.session_id, undefined);
});

test("an error immediately followed by panel closure preserves the pending task", async () => {
  const fixture = await opened();
  fixture.panel.message({ type: "ready" });
  fixture.client.reply("open", { result: { session_id: "failed-session" } });
  fixture.panel.message({
    type: "draft_changed",
    text: "",
    pending: "Task that partially failed",
  });
  fixture.panel.message({
    method: "send",
    params: { text: "Task that partially failed" },
  });
  fixture.client.reply("send", {
    error: { message: "Provider connection interrupted" },
  });
  // The webview has not yet acknowledged the error or restored its textbox.
  fixture.panel.dispose();
  const reopened = await fixture.commands.get("gearfifth.open")();
  reopened.panel.message({ type: "ready" });
  reopened.transport.reply("open", {
    result: { session_id: "failed-session" },
  });
  const recovery = reopened.panel.messages.find(
    (item) => item.restore_draft,
  ).restore_draft;
  assert.equal(recovery.pending, "Task that partially failed");
  assert.equal(recovery.uncertain, true);
  assert.equal(
    reopened.transport.requests[0].params.session_id,
    "failed-session",
  );
  assert.equal(reopened.transport.requests.length, 1);
});

test("resuming a different saved workspace cannot restore the selected folder's draft", async () => {
  const fixture = await opened();
  fixture.panel.message({
    type: "draft_changed",
    text: "Selected folder's draft",
    pending: null,
  });
  fixture.panel.dispose();
  const reopened = await fixture.commands.get("gearfifth.open")();
  reopened.panel.message({ type: "ready" });
  reopened.transport.reply("open", {
    result: { session_id: "other-session", workspace: "/saved/workspace" },
  });
  assert.equal(
    reopened.panel.messages.some((item) => item.restore_draft),
    false,
  );
  reopened.panel.message({
    type: "draft_changed",
    text: "Saved workspace draft",
    pending: null,
  });
  reopened.panel.dispose();
  const original = await fixture.commands.get("gearfifth.open")();
  original.panel.message({ type: "ready" });
  original.transport.reply("open", {
    result: { session_id: "original-session", workspace: "/test/project" },
  });
  assert.equal(
    original.panel.messages.find((item) => item.restore_draft).restore_draft
      .text,
    "Selected folder's draft",
  );
});

test("incompatible backend protocol is rejected before history or input", async () => {
  const fixture = await opened();
  fixture.panel.message({ type: "ready" });
  fixture.client.reply("open", {
    result: { protocol_version: 99, session_id: "new" },
  });
  assert.equal(fixture.client.closeCount, 1);
  assert.match(fixture.errors[0][0], /protocol is incompatible/);
  assert.equal(
    fixture.panel.messages.some((item) => item.method === "open"),
    false,
  );
});

function inspectMessage(view = "plan", inspect_seq = 1) {
  return { method: "inspect", params: { view }, inspect_seq };
}
function initializeWork(fixture) {
  fixture.panel.message({ type: "ready" });
  fixture.client.reply("open", { result: { session_id: "saved" } });
  fixture.panel.message({ method: "history", params: {} });
  fixture.client.reply("history", { result: { items: [] } });
}

test("artifact requests validate paging fields and share the inspection queue", async () => {
  const fixture = await opened();
  initializeWork(fixture);
  for (const params of [
    {}, { path: "" }, { path: "x", offset: -1 }, { path: "x", offset: true },
    { path: "x", sha256: "bad" }, { path: "x", extra: true },
    { path: "x".repeat(4097) }, { path: "x", offset: 262145 },
  ]) fixture.panel.message({ method: "artifact", params, inspect_seq: 1 });
  assert.equal(fixture.client.requests.filter((item) => item.method === "artifact").length, 0);
  fixture.panel.message(inspectMessage("artifacts", 1));
  const catalogue = fixture.client.requests.at(-1);
  assert.equal(catalogue.params.view, "artifacts");
  fixture.panel.message({ method: "artifact", inspect_seq: 2,
    params: { path: "generated file.txt", offset: 16384, sha256: "a".repeat(64) } });
  assert.equal(fixture.client.requests.at(-1).method, "inspect");
  fixture.client.receive({ id: catalogue.id, result: { view: "artifacts", data: { files: [] } } });
  const preview = fixture.client.requests.at(-1);
  assert.equal(preview.method, "artifact");
  assert.equal(preview.params.path, "generated file.txt");
  assert.equal(preview.params.offset, 16384);
  fixture.client.receive({ id: preview.id, result: { text: "page two" } });
  assert.equal(fixture.panel.messages.at(-1).inspect_seq, 2);
  assert.equal(fixture.panel.messages.at(-1).method, "artifact");
});

test("inspect is allowlisted after history, and carries only a validated view", async () => {
  const fixture = await opened();
  fixture.panel.message(inspectMessage());
  fixture.panel.message({ type: "ready" });
  fixture.panel.message(inspectMessage());
  fixture.client.reply("open", { result: { session_id: "saved" } });
  fixture.panel.message(inspectMessage());
  assert.equal(
    fixture.client.requests.filter((item) => item.method === "inspect").length,
    0,
  );
  fixture.panel.message({ method: "history", params: {} });
  fixture.client.reply("history", { result: { items: [] } });
  fixture.panel.message(inspectMessage("shell"));
  fixture.panel.message({
    ...inspectMessage(),
    params: { view: "plan", command: "bad" },
  });
  fixture.panel.message(inspectMessage("plan", -1));
  assert.equal(
    fixture.client.requests.filter((item) => item.method === "inspect").length,
    0,
  );
  fixture.panel.message(inspectMessage("plan", 7));
  const request = fixture.client.requests.at(-1);
  assert.equal(request.method, "inspect");
  assert.deepEqual(JSON.parse(JSON.stringify(request.params)), {
    view: "plan",
  });
  fixture.client.receive({
    id: request.id,
    result: { view: "plan", data: { steps: [] } },
  });
  assert.equal(fixture.panel.messages.at(-1).inspect_seq, 7);
});

test("inspect requests coalesce while pending and old backend replies cannot enter replacements", async () => {
  const fixture = await opened();
  initializeWork(fixture);
  fixture.panel.message(inspectMessage("plan", 1));
  fixture.panel.message(inspectMessage("changes", 2));
  fixture.panel.message(inspectMessage("teams", 3));
  const inspections = () =>
    fixture.client.requests.filter((item) => item.method === "inspect");
  assert.equal(inspections().length, 1);
  fixture.client.receive({
    id: inspections()[0].id,
    result: { view: "plan", data: {} },
  });
  assert.equal(inspections().length, 2);
  assert.equal(inspections()[1].params.view, "teams");
  fixture.panel.dispose();
  const reopened = await fixture.commands.get("gearfifth.open")();
  const before = reopened.panel.messages.length;
  fixture.client.receive({
    id: inspections()[1].id,
    result: { view: "teams", data: {} },
  });
  assert.equal(reopened.panel.messages.length, before);
});

test("details inspection validates event and offset fields before forwarding", async () => {
  const fixture = await opened();
  initializeWork(fixture);
  const invalid = [
    { view: "plan", event_seq: 1 }, { view: "details", offset: 0 },
    { view: "details", event_seq: 0 }, { view: "details", event_seq: true },
    { view: "details", event_seq: 1, offset: -1 }, { view: "details", event_seq: 1, offset: 1.5 },
    { view: "details", event_seq: 1, offset: Number.MAX_SAFE_INTEGER + 1 },
    { view: "details", event_seq: 1, before_seq: 2 }, { view: "details", before_seq: 0 },
    { view: "details", before_seq: "2" }, { view: "details", path: "secret" },
    { view: "details", before_seq: 2, offset: 0 },
  ];
  for (const params of invalid)
    fixture.panel.message({ method: "inspect", params, inspect_seq: 1 });
  assert.equal(fixture.client.requests.filter(item => item.method === "inspect").length, 0);
  for (const [index, params] of [
    { view: "details" }, { view: "details", event_seq: 42, offset: 0 },
    { view: "details", event_seq: 42, offset: 16384 }, { view: "details", before_seq: 42 },
  ].entries()) {
    fixture.panel.message({ method: "inspect", params, inspect_seq: index + 2 });
    const request = fixture.client.requests.at(-1);
    assert.equal(request.method, "inspect");
    assert.deepEqual(JSON.parse(JSON.stringify(request.params)), params);
    fixture.client.receive({ id: request.id, result: { view: "details", data: {} } });
    assert.equal(fixture.panel.messages.at(-1).inspect_seq, index + 2);
  }
});

test("the page can report a resume's unknown outcomes as shown, and nothing else new", async () => {
  const fixture = await opened();
  fixture.panel.message({ type: "ready" });
  fixture.client.reply("open", {
    result: { session_id: "saved", uncertain: [{ call_id: "call_1", summary: "Run: x" }] },
  });
  fixture.panel.message({ method: "acknowledge", params: { uncertain: ["not-listed"] } });
  fixture.panel.message({ method: "acknowledge", params: { uncertain: ["call_1"] } });
  fixture.panel.message({ method: "close", params: {} });
  fixture.panel.message({ method: "open", params: { workspace: "/elsewhere" } });
  const methods = fixture.client.requests.map((item) => item.method);
  assert.deepEqual(methods, ["open", "acknowledge"]);
  assert.deepEqual(JSON.parse(JSON.stringify(fixture.client.requests[1].params)), {
    uncertain: ["call_1"],
  });
});

test("a backend error shown in a notification cannot carry a link or controls", async () => {
  const fixture = await opened();
  fixture.panel.message({ type: "ready" });
  fixture.client.reply("open", {
    error: { message: "bad [Open settings](command:workbench.action.openSettings) \u001b[31m‮" },
  });
  const [message] = fixture.errors.at(-1);
  assert.doesNotMatch(message, /\]\(/);
  assert.ok(!/[\u001b‮]/.test(message));
  assert.match(message, /\\x1b\[31m\\u\{202e\}/);
});

test("a startup question that closes without an answer resumes the startup deadline", async () => {
  const fixture = await opened();
  fixture.panel.message({ type: "ready" });
  fixture.client.receive({ approval: { request_id: "hook-approval" } });
  assert.equal(fixture.timers.size, 0);
  // Withdrawn by Stop, say: no approval_resolved, only the server's approval_closed.
  fixture.client.receive({ event: { type: "approval_closed", request_id: "hook-approval" } });
  assert.equal(fixture.timers.size, 1);
});

function asked(fixture, id = "q1") {
  fixture.panel.message({ type: "ready" });
  fixture.client.reply("open", { result: { session_id: "saved" } });
  fixture.panel.message({ method: "history", params: {} });
  fixture.client.reply("history", { result: { items: [] } });
  fixture.client.receive({ approval: { request_id: id, action: { summary: "Write a" } } });
}

const answer = (id, decision = "approve", extra = {}) => ({
  method: "approve",
  params: { request_id: id, response: { decision, scope: "once" } },
  ...extra,
});

test("the host forwards an answer only for the shown question, once it could be read", async () => {
  const fixture = await opened();
  asked(fixture, "q1");
  const sent = () => fixture.client.requests.filter((item) => item.method === "approve");
  fixture.clock.t += 100;
  fixture.panel.message(answer("q1")); // too soon, as a double click would be
  assert.equal(sent().length, 0);
  const early = fixture.panel.messages.at(-1).request_rejected;
  assert.match(early.message, /^Not taken: /);
  assert.equal(early.question_open, true);
  assert.equal(early.request_id, "q1");
  fixture.clock.t += 600;
  fixture.panel.message(answer("q-other")); // a question that is not shown
  fixture.panel.message({ method: "approve", params: { request_id: "q1", response: { decision: "approve", scope: "session" } } });
  fixture.panel.message({ method: "approve", params: { request_id: "q1", response: { decision: "approve" }, workspace: "/x" } });
  assert.equal(sent().length, 0);
  fixture.panel.message(answer("q1"));
  assert.equal(sent().length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(sent()[0].params)), {
    request_id: "q1",
    response: { decision: "approve", scope: "once" },
  });
  fixture.clock.t += 1000;
  fixture.panel.message(answer("q1", "deny")); // one answer per question
  assert.equal(sent().length, 1);
  // A refused answer to a still-open question makes it answerable again, after the delay.
  fixture.client.receive({
    id: sent()[0].id,
    error: { code: "invalid_arguments", message: "x", question_open: true, request_id: "q1" },
  });
  fixture.panel.message(answer("q1", "deny"));
  assert.equal(sent().length, 1);
  fixture.clock.t += 700;
  fixture.panel.message(answer("q1", "deny"));
  assert.equal(sent().length, 2);
});

test("the host words a message's attachment note, as the terminal does", async () => {
  const workspace = fs.realpathSync(fs.mkdtempSync(path.join(require("node:os").tmpdir(), "gf-")));
  try {
    fs.writeFileSync(path.join(workspace, "a.txt"), "a");
    const fixture = await opened();
    fixture.panel.message({ type: "ready" });
    fixture.client.reply("open", { result: { session_id: "saved", workspace } });
    const text = "Check @a.txt, @gone.md, @someone and @a.txt.";
    const attachments = [{ path: path.join(workspace, "a.txt") }, { path: "/elsewhere/b.txt" }];
    fixture.client.receive({ event: { kind: { type: "user_message", text, attachments } } });
    fixture.client.receive({ event: { kind: { type: "user_message", text: "No files" } } });
    const [noted, plain] = fixture.panel.messages.slice(-2);
    // presentation.attachment_note: names inside the workspace relative to it, and
    // only words that look like a path are reported as not found.
    assert.equal(
      noted.attachment_note,
      "Attached a.txt, /elsewhere/b.txt · @gone.md not found, not attached",
    );
    assert.equal(plain.attachment_note, undefined);
  } finally {
    fs.rmSync(workspace, { recursive: true, force: true });
  }
});

test("a closed question cannot be answered through the host", async () => {
  const fixture = await opened();
  asked(fixture, "q2");
  fixture.clock.t += 1000;
  fixture.client.receive({ event: { type: "approval_closed", request_id: "q2" } });
  fixture.panel.message(answer("q2"));
  assert.equal(fixture.client.requests.filter((item) => item.method === "approve").length, 0);
  // The page is told the question is gone, so it does not ask it again.
  const refused = fixture.panel.messages.at(-1).request_rejected;
  assert.equal(refused.question_open, false);
  assert.match(refused.message, /no longer open/);
});

test("an answer the transport could not send leaves the question answerable", async () => {
  const fixture = await opened();
  asked(fixture, "q4");
  fixture.clock.t += 1000;
  const request = fixture.client.request.bind(fixture.client);
  let busy = true;
  fixture.client.request = (method, params) => {
    if (method === "approve" && busy) {
      busy = false;
      throw new Error("Backend input is busy");
    }
    return request(method, params);
  };
  fixture.panel.message(answer("q4"));
  const refused = fixture.panel.messages.at(-1).request_rejected;
  assert.equal(refused.question_open, true);
  assert.equal(refused.request_id, "q4");
  fixture.panel.message(answer("q4"));
  assert.equal(fixture.client.requests.filter((item) => item.method === "approve").length, 1);
});

test("a request the host refuses is answered, with the reason", async () => {
  const fixture = await opened();
  asked(fixture, "q5");
  for (const [method, params, reason] of [
    ["send", { text: "x".repeat(1024 * 1024 + 1) }, /exceeds 1 MiB/],
    ["send", { text: "a\0b" }, /NUL/],
    ["steer", { text: "y".repeat(1024 * 1024 + 1) }, /exceeds 1 MiB/],
    ["command", { text: "/help\n/quit" }, /one line/],
    ["mode", { mode: "yolo" }, /mode/],
  ]) {
    const before = fixture.panel.messages.length;
    fixture.panel.message({ method, params });
    const refused = fixture.panel.messages.slice(before).find((item) => item.request_rejected);
    assert.ok(refused, `${method} was refused without a reply`);
    assert.equal(refused.request_rejected.method, method);
    assert.match(refused.request_rejected.message, reason);
  }
  assert.equal(fixture.client.requests.filter((item) => ["send", "steer", "command", "mode"].includes(item.method)).length, 0);
});

test("time while the panel is hidden does not count toward reading the question", async () => {
  const fixture = await opened();
  asked(fixture, "q6");
  fixture.panel.show(false);
  fixture.clock.t += 5000;
  fixture.panel.show(true);
  fixture.clock.t += 200;
  fixture.panel.message(answer("q6"));
  assert.equal(fixture.client.requests.filter((item) => item.method === "approve").length, 0);
  fixture.clock.t += 500;
  fixture.panel.message(answer("q6"));
  assert.equal(fixture.client.requests.filter((item) => item.method === "approve").length, 1);
});

test("page requests carry only their own checked fields", async () => {
  const fixture = await opened();
  asked(fixture, "q3");
  const before = fixture.client.requests.length;
  for (const message of [
    { method: "send", params: { text: "work", workspace: "/elsewhere" } },
    { method: "send", params: { text: "   " } },
    { method: "send", params: { text: 7 } },
    { method: "command", params: { text: "not a command" } },
    { method: "command", params: { text: "/help\n/quit" } },
    { method: "mode", params: { mode: "yolo" } },
    { method: "cancel", params: { force: true } },
    { method: "history", params: { limit: 100000 } },
    { method: "status", params: [] },
    { method: "steer", params: { text: "x", subagent: "w" } },
    { method: "open", params: { workspace: "/x" } },
    { method: "close", params: {} },
    { method: "memory", params: { action: "clear" } },
    { method: "compact", params: {} },
    { method: "acknowledge", params: { uncertain: [] } },
  ])
    fixture.panel.message(message);
  assert.equal(fixture.client.requests.length, before);
  for (const message of [
    { method: "send", params: { text: "work" } },
    { method: "steer", params: { text: "use blue" } },
    { method: "command", params: { text: "/help" } },
    { method: "mode", params: { mode: "plan" } },
    { method: "cancel", params: {} },
    { method: "status", params: {} },
    { method: "history", params: {} },
  ])
    fixture.panel.message(message);
  assert.deepEqual(
    fixture.client.requests.slice(before).map((item) => item.method),
    ["send", "steer", "command", "mode", "cancel", "status", "history"],
  );
});
