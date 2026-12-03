"use strict";

// Run only with VS Code's --extensionTestsPath, not node --test.
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const vscode = require("vscode");

function deadline(promise, message, milliseconds = 15000) {
  let timer;
  return Promise.race([
    promise,
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(message)), milliseconds);
    }),
  ]).finally(() => clearTimeout(timer));
}

function sourceManifest(root) {
  return [
    "package.json", "extension.js", "transport.js", "drafts.js", "media/index.html", "media/work.js",
    "media/app.js", "media/style.css", "test/extension-host.js",
  ].map(name => {
    const bytes = fs.readFileSync(path.join(root, name));
    return {path: name, bytes: bytes.length, sha256: crypto.createHash("sha256").update(bytes).digest("hex")};
  });
}

async function run() {
  const report = {
    schema: 1, kind: "actual-vscode-extension-host", vscode_version: vscode.version,
    platform: process.platform, arch: process.arch, node_version: process.version,
    checks: [], model_requests: 0,
  };
  let client;
  try {
    assert(vscode.workspace.isTrusted, "Fixture workspace must be trusted");
    assert.equal(vscode.workspace.workspaceFolders.length, 1);
    const extension = vscode.extensions.getExtension("gearfifth-local.gearfifth");
    assert(extension, "Development extension was not loaded");
    report.source_before = sourceManifest(extension.extensionPath);
    await extension.activate();
    assert(extension.isActive);
    report.checks.push("extension activated");

    const tabs = new Promise(resolve => {
      const subscription = vscode.window.tabGroups.onDidChangeTabs(() => {
        const tab = vscode.window.tabGroups.all.flatMap(group => group.tabs).find(
          item => item.label === "Gear Fifth" && item.input instanceof vscode.TabInputWebview,
        );
        if (tab) { subscription.dispose(); resolve(tab); }
      });
    });
    client = await vscode.commands.executeCommand("gearfifth.open");
    assert(client?.panel && client?.transport, "Open did not return its local panel");
    report.webview_messages = [];
    report.backend_packets = [];
    client.panel.webview.onDidReceiveMessage(message => report.webview_messages.push(message));
    const opened = new Promise((resolve, reject) => {
      const original = client.transport.receive;
      client.transport.receive = item => {
        original(item);
        report.backend_packets.push(item);
        if (item.transport_error) reject(new Error(item.transport_error));
        if (item.method === "open") {
          if (item.error) reject(new Error(item.error.message));
          else resolve(item.result);
        }
      };
    });
    const tab = await deadline(tabs, "Gear Fifth webview tab did not open");
    report.checks.push("real Webview tab opened");
    report.panel_state = {visible:client.panel.visible,active:client.panel.active,viewColumn:client.panel.viewColumn,html_bytes:Buffer.byteLength(client.panel.webview.html)};
    let status;
    try {
      status = await deadline(opened, "Real page ready handshake/backend open did not complete");
    } catch (originalError) {
      report.original_page_error = originalError.message;
      const probe = new Promise(resolve => {
        const subscription = client.panel.webview.onDidReceiveMessage(message => {
          if (message.type === "inline_probe_ready") { subscription.dispose(); resolve(message); }
        });
      });
      const nonce = crypto.randomBytes(24).toString("base64");
      client.panel.webview.html = `<html><head><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'nonce-${nonce}'"></head><body><script nonce="${nonce}">acquireVsCodeApi().postMessage({type:'inline_probe_ready'});</script></body></html>`;
      try {
        report.inline_probe = await deadline(probe, "Inline webview readiness probe also timed out", 5000);
      } catch (error) { report.inline_probe_error = error.message; }
      throw originalError;
    }
    assert.equal(status.model.model, "offline-extension-host-fixture");
    assert.equal(status.mode, "plan");
    assert.equal(status.workspace, fs.realpathSync(vscode.workspace.workspaceFolders[0].uri.fsPath));
    assert(status.session_id);
    report.checks.push("webview ready message opened shared Python backend");
    report.backend = {session_id: status.session_id, model: status.model, mode: status.mode};

    const reused = await vscode.commands.executeCommand("gearfifth.open");
    assert.strictEqual(reused.panel, client.panel);
    assert.strictEqual(reused.transport.child, client.transport.child);
    report.checks.push("repeated open reuses existing panel/process");
    const stopped = new Promise(resolve => client.transport.child.once("close", (code, signal) => resolve({code, signal})));
    assert(await vscode.window.tabGroups.close(tab));
    const exit = await deadline(stopped, "Backend did not exit after panel disposal");
    assert.equal(exit.code, 0);
    assert.equal(exit.signal, null);
    report.checks.push("panel disposal gracefully reaped backend");
    report.source_after = sourceManifest(extension.extensionPath);
    report.sources_stable = JSON.stringify(report.source_before) === JSON.stringify(report.source_after);
    assert(report.sources_stable, "Extension sources changed during validation; rerun after edits finish");
    report.passed = true;
  } catch (error) {
    report.passed = false;
    report.error = {name: error.name, message: error.message, stack: error.stack};
    report.backend_diagnostics = client ? {stderr:client.transport.stderr, nextId:client.transport.nextId, pid:client.transport.child.pid, exitCode:client.transport.child.exitCode} : null;
    throw error;
  } finally {
    if (client?.panel) client.panel.dispose();
    if (process.env.GEARFIFTH_EXTENSION_REPORT) fs.writeFileSync(process.env.GEARFIFTH_EXTENSION_REPORT, JSON.stringify(report, null, 2) + "\n");
    vscode.commands.executeCommand("workbench.action.closeWindow");
  }
}

module.exports = {run};
