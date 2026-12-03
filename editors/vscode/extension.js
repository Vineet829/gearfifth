"use strict";

const vscode = require("vscode");
const crypto = require("node:crypto");
const { Buffer } = require("node:buffer");
const fs = require("node:fs");
const path = require("node:path");
const { Transport } = require("./transport");
const { DraftStore } = require("./drafts");

let active;
let output;
let closing;
const STARTUP_TIMEOUT_MS = 30000;
// The page's own rule (ANSWER_DELAY_MS in media/app.js), enforced again here: the
// host forwards an answer only for the question it last posted to the page, once,
// and only when the panel has been visible for this long since it was posted. Text
// the page renders cannot widen that.
const ANSWER_DELAY_MS = 600;
const MAX_TEXT_BYTES = 1024 * 1024;
const now = () =>
  typeof performance !== "undefined" ? performance.now() : Date.now();

// The terminal's line for the @files a message attached and the ones it did not
// find (presentation.attachment_note). It needs the files, which only the host sees.
function attachmentNote(message, workspace) {
  const shown = (file) => {
    const relative = path.relative(workspace, file);
    if (relative === "") return ".";
    const outside =
      relative === ".." || relative.startsWith(".." + path.sep) || path.isAbsolute(relative);
    return outside ? file : relative;
  };
  const isFile = (file) => {
    try {
      return fs.statSync(file).isFile();
    } catch {
      return false;
    }
  };
  const attached = (Array.isArray(message.attachments) ? message.attachments : [])
    .filter((item) => item && typeof item.path === "string")
    .map((item) => shown(item.path));
  const missing = [];
  for (const word of String(message.text || "").split(/\s+/)) {
    if (!word.startsWith("@")) continue;
    // Trailing punctuation is allowed, as Runtime.send reads it.
    const names = [word.slice(1), word.slice(1).replace(/[.,;:!?)"'`]+$/, "")].filter(Boolean);
    if (!names.length || names.some((name) => isFile(path.resolve(workspace, name)))) continue;
    const name = names[names.length - 1];
    // Only words that look like a path: @mentions stay quiet.
    if ((name.includes(".") || name.includes("/")) && !missing.includes(name)) missing.push(name);
  }
  const parts = [];
  if (attached.length) parts.push("Attached " + attached.slice(0, 10).join(", "));
  if (missing.length)
    parts.push(
      missing.slice(0, 5).map((name) => "@" + name).join(", ") + " not found, not attached",
    );
  return parts.join(" · ");
}

// The requests a page may make and the exact fields each may carry. A request the
// host will not forward gets a reason ({error}), which the page shows.
function pageRequest(method, params, question, uncertain, visibleMs) {
  const refuse = (error, extra = {}) => ({ error, ...extra });
  if (!params || typeof params !== "object" || Array.isArray(params))
    return refuse("The request was not sent: it has no fields.");
  const keys = Object.keys(params);
  const only = (...names) =>
    keys.every((key) => names.includes(key)) && names.every((key) => key in params);
  const text = (value) => {
    if (typeof value !== "string" || !value.trim()) return "The text is empty.";
    if (value.includes("\0")) return "The text contains a NUL character.";
    if (Buffer.byteLength(value, "utf8") > MAX_TEXT_BYTES) return "Request exceeds 1 MiB.";
    return undefined;
  };
  switch (method) {
    case "send":
    case "steer": {
      if (!only("text")) return refuse("The request was not sent: unknown fields.");
      const wrong = text(params.text);
      return wrong ? refuse(`Not sent: ${wrong}`) : { params: { text: params.text } };
    }
    case "command": {
      if (!only("text")) return refuse("The request was not sent: unknown fields.");
      const wrong =
        text(params.text) ||
        (!params.text.trim().startsWith("/") || /[\r\n]/.test(params.text)
          ? "A command is one line that starts with /."
          : undefined);
      return wrong ? refuse(`Not sent: ${wrong}`) : { params: { text: params.text } };
    }
    case "cancel":
    case "status":
    case "history":
      return keys.length === 0
        ? { params: {} }
        : refuse("The request was not sent: unknown fields.");
    case "mode":
      return only("mode") && ["plan", "build", "tdd"].includes(params.mode)
        ? { params: { mode: params.mode } }
        : refuse("The mode was not changed: unknown mode.");
    case "acknowledge":
      return only("uncertain") &&
        Array.isArray(params.uncertain) &&
        params.uncertain.length > 0 &&
        params.uncertain.every((id) => typeof id === "string" && uncertain.has(id))
        ? { params: { uncertain: [...new Set(params.uncertain)] } }
        : refuse("The report of shown outcomes was not sent.");
    case "approve": {
      const response = params.response;
      const id = typeof params.request_id === "string" ? params.request_id : undefined;
      if (
        !only("request_id", "response") ||
        !response ||
        typeof response !== "object" ||
        Object.keys(response).some((key) => !["decision", "scope"].includes(key)) ||
        !["approve", "deny"].includes(response.decision) ||
        response.scope !== "once"
      )
        return refuse("Answer not sent: it is not an answer this panel offers.", {
          request_id: id,
          question_open: Boolean(question && id === question.id),
        });
      // Only the question shown on the page, and only once it could be read.
      if (!question || id !== question.id)
        return refuse("That question is no longer open; nothing was sent.", {
          request_id: id,
          question_open: false,
        });
      if (visibleMs(question) < ANSWER_DELAY_MS)
        return refuse(
          "Not taken: that answer came before the question could be read. Read it, then press Yes or No again.",
          { request_id: id, question_open: true },
        );
      return {
        params: {
          request_id: question.id,
          response: { decision: response.decision, scope: "once" },
        },
      };
    }
    default:
      return refuse("The request was not sent: the panel does not offer it.");
  }
}
const drafts = new DraftStore();

// A notification renders "[label](link)" as a link, and its text can hold what the
// backend or a model server sent. Controls become escapes and no link survives.
function notificationText(value) {
  return String(value)
    .replace(/[\u0000-\u001f\u007f-\u009f\p{Cf}]/gu, (character) => {
      const point = character.codePointAt(0);
      return point < 160
        ? `\\x${point.toString(16).padStart(2, "0")}`
        : `\\u{${point.toString(16)}}`;
    })
    .replace(/\]\(/g, "] (");
}

async function open(context, sessionId) {
  if (!vscode.workspace.isTrusted) {
    vscode.window.showErrorMessage("Gear Fifth requires a trusted workspace.");
    return;
  }
  if (active) {
    active.panel.reveal();
    return active;
  }
  if (closing) {
    let deadline;
    try {
      await Promise.race([
        closing,
        new Promise((_, reject) => {
          deadline = setTimeout(
            () =>
              reject(
                new Error(
                  "The previous Gear Fifth backend is still stopping. Try opening again when it has closed.",
                ),
              ),
            6500,
          );
        }),
      ]);
    } catch (error) {
      vscode.window.showErrorMessage(error.message);
      return;
    } finally {
      clearTimeout(deadline);
    }
    if (active) {
      active.panel.reveal();
      return active;
    }
  }
  const folders = vscode.workspace.workspaceFolders || [];
  const folder =
    folders.length === 1
      ? folders[0]
      : await vscode.window.showWorkspaceFolderPick();
  if (!folder || folder.uri.scheme !== "file") {
    vscode.window.showInformationMessage(
      "Open a local workspace folder to use Gear Fifth.",
    );
    return;
  }
  if (active) {
    active.panel.reveal();
    return active;
  }
  let workspace = folder.uri.fsPath;
  try {
    workspace = fs.realpathSync(workspace);
  } catch (_) {
    // The backend reports a removed or otherwise unavailable workspace.
  }
  const selectedWorkspace = workspace;
  const recovered = drafts.restore(workspace);
  const resumeId = sessionId || (recovered?.uncertain && recovered.sessionId);
  if (process.platform === "win32") {
    vscode.window.showErrorMessage(
      "Open this workspace in VS Code with WSL to run the Gear Fifth Linux backend.",
    );
    return;
  }
  const python = vscode.workspace
    .getConfiguration("gearfifth")
    .get("pythonPath", "python3");
  if (typeof python !== "string" || !python.trim()) {
    vscode.window.showErrorMessage(
      "Set gearfifth.pythonPath to a Python executable with Gear Fifth installed.",
    );
    return;
  }
  const media = vscode.Uri.joinPath(context.extensionUri, "media");
  const panel = vscode.window.createWebviewPanel(
    "gearfifth",
    "Gear Fifth",
    vscode.ViewColumn.Beside,
    {
      enableScripts: true,
      retainContextWhenHidden: true,
      localResourceRoots: [media],
    },
  );
  const pending = new Map();
  const inspections = new Map();
  let inspectionQueued;
  let ready = false;
  let initialized = false;
  let disposed = false;
  let failed = false;
  let startupTimer;
  let startupMessage;
  const startupApprovals = new Set();
  // The question the page shows (request ID, and how long it has been on the page
  // while the panel was visible), and the unknown outcomes of the last open, which
  // the page may report as shown.
  let question;
  let uncertain = new Set();
  const queue = [];
  const panelVisible = () => panel.visible !== false;
  const visibleMs = (asked) =>
    asked.total + (asked.since === undefined ? 0 : now() - asked.since);
  const asking = (id) => ({ id, total: 0, since: undefined });
  const shownNow = (asked) => {
    asked.total = 0;
    asked.since = panelVisible() ? now() : undefined;
  };
  if (typeof panel.onDidChangeViewState === "function")
    panel.onDidChangeViewState(
      () => {
        // Time while the panel is hidden does not count as time to read the question.
        if (!question?.posted) return;
        if (panelVisible() && question.since === undefined) question.since = now();
        else if (!panelVisible() && question.since !== undefined) {
          question.total = visibleMs(question);
          question.since = undefined;
        }
      },
      null,
      context.subscriptions,
    );
  const delivered = (item) => {
    if (item.approval && question?.id === (item.approval.request_id || item.approval.id)) {
      question.posted = true;
      shownNow(question);
    }
  };
  const post = (item) => {
    if (ready) {
      panel.webview.postMessage(item);
      delivered(item);
    } else if (queue.length < 100) queue.push(item);
  };
  const fail = (message, details = "") => {
    if (disposed || failed) return;
    failed = true;
    drafts.interrupted(workspace);
    clearTimeout(startupTimer);
    pending.clear();
    inspections.clear();
    inspectionQueued = undefined;
    queue.length = 0;
    output.appendLine(`${message}\nPython: ${python}`);
    if (details) output.appendLine(details.slice(-8192));
    post({
      transport_error: `${message} Close this panel and run Gear Fifth: Open to retry.`,
    });
    transport.close();
    void vscode.window
      .showErrorMessage(notificationText(message), "Show Output", "Python Settings")
      .then((choice) => {
        if (choice === "Show Output") output.show();
        if (choice === "Python Settings")
          vscode.commands.executeCommand(
            "workbench.action.openSettings",
            "gearfifth.pythonPath",
          );
      });
  };
  const watchStartup = (message) => {
    clearTimeout(startupTimer);
    startupMessage = message;
    if (!startupApprovals.size)
      startupTimer = setTimeout(() => fail(message), STARTUP_TIMEOUT_MS);
  };
  const transport = new Transport(python, (item) => {
    if (disposed || failed) return;
    if (item.transport_error || item.transport_closed) {
      const reason = item.transport_error || "Gear Fifth's Python backend closed.";
      fail(
        initialized
          ? reason
          : `${reason} Check that gearfifth.pythonPath points to Python with Gear Fifth installed.`,
        item.stderr || transport.stderr,
      );
      return;
    }
    {
      const event = item.event?.kind || item.event;
      if (item.approval && typeof (item.approval.request_id || item.approval.id) === "string")
        question = asking(item.approval.request_id || item.approval.id);
      else if (
        ["approval_resolved", "approval_closed"].includes(event?.type) &&
        event.request_id === question?.id
      )
        question = undefined;
    }
    // Startup hooks can ask for approval. Time spent reviewing an action is
    // user-controlled and must not be mistaken for an unresponsive backend.
    if (!initialized) {
      const event = item.event?.kind || item.event;
      if (item.approval) {
        startupApprovals.add(item.approval.request_id || item.approval.id);
        clearTimeout(startupTimer);
      } else if (["approval_resolved", "approval_closed"].includes(event?.type)) {
        startupApprovals.delete(event.request_id);
        watchStartup(startupMessage);
      }
    }
    if (Number.isInteger(item.id)) {
      item.method = pending.get(item.id);
      if (["inspect", "artifact"].includes(item.method)) {
        const inspection = inspections.get(item.id);
        inspections.delete(item.id);
        if (!inspection) return;
        item.inspect_seq = inspection.inspect_seq;
        post(item);
        if (inspectionQueued) {
          const next = inspectionQueued;
          inspectionQueued = undefined;
          inspect(next);
        }
        pending.delete(item.id);
        return;
      }
      pending.delete(item.id);
      if (item.method === "approve") {
        const refused = item.error;
        // Asked again by the page when the backend refuses an answer to an open question.
        // The reply goes to the page now (post below), and the page shows it again.
        if (refused?.question_open && typeof refused.request_id === "string") {
          question = asking(refused.request_id);
          question.posted = true;
          if (ready) shownNow(question);
        }
      }
      if (["send", "command"].includes(item.method)) question = undefined;
      if (item.method === "open" && Array.isArray(item.result?.uncertain))
        uncertain = new Set(
          item.result.uncertain
            .map((action) => action?.call_id)
            .filter((id) => typeof id === "string"),
        );
      if (
        item.method === "open" &&
        !item.error &&
        item.result?.protocol_version !== 1
      ) {
        fail(
          "Gear Fifth's backend protocol is incompatible. Update the Python installation and editor extension together.",
        );
        return;
      }
      if (!initialized && ["open", "history"].includes(item.method)) {
        if (item.error) {
          fail(
            `Gear Fifth could not open: ${item.error.message || "Request failed"}`,
          );
          return;
        }
        if (item.method === "history") {
          initialized = true;
          clearTimeout(startupTimer);
        } else {
          watchStartup("Gear Fifth's saved history did not finish loading.");
        }
      }
      if (item.method === "open" && item.result?.session_id) {
        if (typeof item.result.workspace === "string")
          workspace = item.result.workspace;
        const restored =
          workspace === selectedWorkspace
            ? recovered
            : drafts.restore(workspace);
        if (restored) post({ restore_draft: restored });
        context.workspaceState.update("gearfifth.session", item.result.session_id);
        drafts.session(workspace, item.result.session_id);
      }
      if (["send", "command", "steer"].includes(item.method)) {
        if (item.error) drafts.interrupted(workspace);
        else if (
          ![...pending.values()].some((method) =>
            ["send", "command", "steer"].includes(method),
          )
        )
          drafts.completed(workspace);
      }
    }
    {
      const event = item.event?.kind || item.event;
      const note = event?.type === "user_message" ? attachmentNote(event, workspace) : "";
      if (note) item = { ...item, attachment_note: note };
    }
    post(item);
  });
  // Returns the request's ID, or undefined when it was not sent (the page is told).
  const request = (method, params, inspection) => {
    if (disposed || failed) return undefined;
    try {
      const id = transport.request(method, params);
      pending.set(id, method);
      if (inspection) inspections.set(id, inspection);
      return id;
    } catch (error) {
      if (transport.closed || !transport.child.stdin.writable) {
        fail(error.message, transport.stderr);
      } else {
        post({
          request_rejected: {
            method,
            message: error.message,
            ...(inspection ? { inspect_seq: inspection.inspect_seq } : {}),
            // Nothing reached the backend: the question is still open.
            ...(method === "approve"
              ? { request_id: params.request_id, question_open: true }
              : {}),
          },
        });
      }
      return undefined;
    }
  };
  const inspect = (message) => {
    if (inspections.size) inspectionQueued = message;
    else request(message.method, message.params, message);
  };
  active = { panel, transport, post };
  watchStartup("Gear Fifth's editor page did not finish loading.");
  panel.webview.onDidReceiveMessage(
    (message) => {
      if (disposed || !message || typeof message !== "object") return;
      if (message.type === "draft_changed") {
        if (!drafts.save(workspace, message.text, message.pending))
          post({
            draft_warning:
              "Draft recovery is limited to 1 MiB. Shorten your draft before closing this panel.",
          });
        return;
      }
      if (failed) return;
      if (message.type === "ready" && !ready) {
        ready = true;
        queue.splice(0).forEach((item) => {
          panel.webview.postMessage(item);
          delivered(item);
        });
        watchStartup("Gear Fifth's Python backend did not finish opening.");
        request("open", {
          workspace,
          ...(resumeId ? { session_id: resumeId } : {}),
        });
        return;
      }
      if (["inspect", "artifact"].includes(message.method)) {
        const params = message.params;
        const valid = params && typeof params === "object" && (
          message.method === "inspect"
            ? validInspection(params)
            : typeof params.path === "string" && params.path.length > 0 &&
              !params.path.includes("\0") && Buffer.byteLength(params.path, "utf8") <= 4096 &&
              Object.keys(params).every((key) => ["path", "offset", "sha256"].includes(key)) &&
              (params.offset === undefined || (Number.isSafeInteger(params.offset) &&
                params.offset >= 0 && params.offset <= 256 * 1024)) &&
              (params.sha256 === undefined || (typeof params.sha256 === "string" &&
                /^[0-9a-f]{64}$/.test(params.sha256)))
        );
        if (
          initialized &&
          valid &&
          Number.isSafeInteger(message.inspect_seq) &&
          message.inspect_seq > 0
        )
          inspect(message);
        return;
      }
      // The page cannot choose a workspace, interpreter or endpoint, and each
      // request carries only its own checked fields (pageRequest).
      if (!ready || typeof message.method !== "string") return;
      const checked = pageRequest(
        message.method,
        message.params,
        question,
        uncertain,
        visibleMs,
      );
      if (checked.error) {
        // Every refusal is answered, so the page can say so and stay usable.
        const { error, ...extra } = checked;
        post({ request_rejected: { method: message.method, message: error, ...extra } });
        return;
      }
      const sent = request(message.method, checked.params);
      if (sent === undefined) return;
      if (message.method === "approve") question = undefined; // one answer per question
      if (message.method === "acknowledge")
        checked.params.uncertain.forEach((id) => uncertain.delete(id));
    },
    null,
    context.subscriptions,
  );
  panel.onDidDispose(
    () => {
      disposed = true;
      drafts.interrupted(workspace);
      clearTimeout(startupTimer);
      const stopped = transport.close();
      closing = stopped;
      void stopped.then(() => {
        if (closing === stopped) closing = undefined;
      });
      active = undefined;
    },
    null,
    context.subscriptions,
  );
  const nonce = crypto.randomBytes(24).toString("base64");
  const source = fs.readFileSync(
    vscode.Uri.joinPath(media, "index.html").fsPath,
    "utf8",
  );
  panel.webview.html = source
    .replaceAll("{{CSP}}", panel.webview.cspSource)
    .replaceAll("{{NONCE}}", nonce)
    .replaceAll(
      "{{WORK_SCRIPT}}",
      panel.webview
        .asWebviewUri(vscode.Uri.joinPath(media, "work.js"))
        .toString(),
    )
    .replaceAll(
      "{{SCRIPT}}",
      panel.webview
        .asWebviewUri(vscode.Uri.joinPath(media, "app.js"))
        .toString(),
    )
    .replaceAll(
      "{{STYLE}}",
      panel.webview
        .asWebviewUri(vscode.Uri.joinPath(media, "style.css"))
        .toString(),
    );
  return active;
}

function validInspection(params) {
  if (params.view !== "details")
    return ["plan", "changes", "teams", "artifacts"].includes(params.view) &&
      Object.keys(params).length === 1;
  if (!Object.keys(params).every(key => ["view", "event_seq", "before_seq", "offset"].includes(key)))
    return false;
  const positive = value => Number.isSafeInteger(value) && value > 0;
  if (params.event_seq !== undefined)
    return positive(params.event_seq) && params.before_seq === undefined &&
      (params.offset === undefined || (Number.isSafeInteger(params.offset) && params.offset >= 0));
  return params.offset === undefined &&
    (params.before_seq === undefined || positive(params.before_seq));
}

function activate(context) {
  output = vscode.window.createOutputChannel("Gear Fifth");
  context.subscriptions.push(
    output,
    vscode.commands.registerCommand("gearfifth.open", () => open(context)),
    vscode.commands.registerCommand("gearfifth.resume", async () => {
      if (active) {
        vscode.window.showInformationMessage(
          "Close the current Gear Fifth panel before resuming another session.",
        );
        return;
      }
      const session = await vscode.window.showInputBox({
        prompt: "Gear Fifth session ID",
        value: context.workspaceState.get("gearfifth.session", ""),
        ignoreFocusOut: true,
      });
      if (session) await open(context, session);
    }),
    vscode.commands.registerCommand("gearfifth.selection", async () => {
      const editor = vscode.window.activeTextEditor;
      if (!editor || editor.selection.isEmpty) return;
      const text = editor.document.getText(editor.selection);
      if (Buffer.byteLength(text) > 128 * 1024) {
        vscode.window.showErrorMessage(
          "Select at most 128 KiB to add to the draft.",
        );
        return;
      }
      const client = await open(context);
      if (client)
        client.post({
          draft: `From ${vscode.workspace.asRelativePath(editor.document.uri)}:\n${text}\n\n`,
        });
    }),
  );
}

function deactivate() {
  if (active) active.panel.dispose();
}
module.exports = { activate, deactivate };
