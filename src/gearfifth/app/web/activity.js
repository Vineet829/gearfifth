// The Activity tab: what the agent does, step by step, from the runtime's record, with
// the running task's controls. The rows stay here as data. Only the newest are drawn,
// each in place by its key, so an update moves nothing the person reads.
const DRAWN = 300; // rows drawn, and drawn more by each press of Earlier steps
const RESTS = 2000; // ms after the pointer's last move over the rows
const SAID_MS = 6000;
const HALTED = "The record of this session stopped.";
const ROOM = 36; // below the last row while the person reads, so the pill covers no line

// Where the app has its own word for what the record says.
const WORDS = { "Task put on hold": "Paused", "Task resumed": "Resumed" };
const ICONS = {
  read: "read",
  list: "read",
  grep: "search",
  glob: "search",
  map: "search",
  edit: "edit",
  write: "edit",
  shell: "command",
  background: "command",
  web_fetch: "web",
  web_search: "web",
  docs: "docs",
  update_plan: "plan",
};
// The model's nouns for a tool, as the terminal's find knows them (activity_timeline.py).
const NOUNS = {
  read: "file read file reads",
  write: "file write file writes",
  edit: "edit edits",
  list: "directory listing directory listings",
  grep: "text search text searches",
  glob: "file search file searches",
  shell: "command commands",
  background: "background command background commands",
  update_plan: "plan update plan updates",
  web_fetch: "page fetch page fetches",
  web_search: "web search web searches",
  task: "subagent subagents",
};
const STARTS = new Set(["Started", "Process started", "Request sent", "Requested"]);

const two = (n) => String(n).padStart(2, "0");

// 0:02, 12:34, 1:02:03
export function clock(ms) {
  const s = Math.max(0, Math.floor(ms / 1000)), h = Math.floor(s / 3600);
  return h ? `${h}:${two(Math.floor(s / 60) % 60)}:${two(s % 60)}` : `${Math.floor(s / 60)}:${two(s % 60)}`;
}

// How long something took: 1.6 s, 12 s, 2:31.
function lasted(ms) {
  if (ms < 9950) return (ms / 1000).toFixed(1) + " s";
  return ms < 59_500 ? Math.round(ms / 1000) + " s" : clock(ms);
}

// How long something has taken so far: whole seconds, so nothing flickers.
function sofar(ms) {
  return ms < 60_000 ? Math.floor(Math.max(0, ms) / 1000) + " s" : clock(ms);
}

function span(low, high) {
  return high < 60_000 ? `${Math.floor(Math.max(0, low) / 1000)}–${Math.floor(high / 1000)} s` : `${clock(low)}–${clock(high)}`;
}

// Text as Python's casefold compares it, so find gives the terminal's matches.
function folded(text) {
  return text
    .normalize("NFC")
    .replace(/[^ı]+/gu, (part) => part.toUpperCase().toLowerCase())
    .replaceAll("ς", "σ");
}

function nouns(name) {
  if (NOUNS[name]) return NOUNS[name];
  const label = /^[\p{L}\p{N}_.-]{1,128}$/u.test(name) ? name.replace(/_+/g, " ") : "tool";
  return `${label} call ${label} calls`;
}

// The words find looks at, as the terminal's find does (terminal_panel._search_text), the
// command that stands in the row, and the app's own word for it where it has one.
function wordsOf(row) {
  if (row.words !== undefined) return row.words;
  const words = [row.text, row.kind, row.right || "", row.mark || "", row.command || "", ...(row.detail || [])];
  if (row.tool || row.target || row.role === "call") words.push(row.tool || "", row.target || "", nouns(row.tool || ""));
  if (row.mark === "failed") words.push("error failure");
  else if (row.mark === "refused") words.push("denied declined rejected");
  else if (row.mark === "stopped") words.push("cancelled stopped");
  else if (row.mark === "passed" || (Number.isInteger(row.result) && row.right !== "outcome unknown"))
    words.push("success succeeded");
  for (const [label] of row.phases || []) words.push(label);
  if (row.running) words.push("running");
  if (WORDS[row.text]) words.push(WORDS[row.text]);
  return (row.words = folded(words.join(" ")));
}

function roleOf(row) {
  const name = row.key.replace(/^task:\d+:/, "").split(":", 1)[0];
  return ["model", "call", "approval", "job", "helper", "hook"].includes(name) ? name : "event";
}

const MOST = 1_000_000; // no record is this long
const WORDED = ["right", "mark", "kind", "tool", "target", "command", "parent"];
const isText = (value) => typeof value === "string";

// Whether a row can be drawn: one that cannot is skipped, so it stops nothing else.
function sound(row) {
  const all = (list, each) => list === undefined || (Array.isArray(list) && list.every(each));
  return Boolean(row) && isText(row.key) && isText(row.text) && Number.isFinite(row.at)
    && WORDED.every((name) => row[name] === undefined || isText(row[name]))
    && all(row.calls, isText) && all(row.detail, isText)
    && all(row.phases, (each) => Array.isArray(each) && isText(each[0]) && Number.isFinite(each[1]));
}

const waits = (row) => row.right === "queued" || row.right === "proposed";
const phase = (row, label) => (row.phases || []).find((p) => p[0] === label)?.[1];
const began = (row) => (row.phases || []).find((p) => STARTS.has(p[0]))?.[1] ?? row.at;

function took(row) {
  const start = (row.phases || []).find((p) => STARTS.has(p[0]))?.[1];
  return start === undefined || row.ended === undefined ? 0 : row.ended - start;
}

export class ActivityPanel {
  constructor(host) {
    Object.assign(this, host);
    this.body = null;
    this.filter = "steps";
    this.notes = new Map(); // Row key to draft, until accepted or dropped.
    this.nextNote = 0;
    this.clear();
  }

  // ---------------------------------------------------------------- what Python sends

  clear() {
    clearTimeout(this.pageTimer);
    this.page = this.nextPage = "";
    this.nextReader = null;
    if (this.body) this.markPage("steps");
    this.archived = false;
    this.earlierTasks = [];
    this.latestTask = this.nextTask = this.nextPrompt = null;
    this.session = "";
    this.now = null;
    this.loaded = this.closed = this.halted = this.reconnecting = false;
    this.failure = null;
    clearTimeout(this.saidTimer);
    this.notes.clear();
    this.ruleDraft = null;
    this.adrift = "";
    this.newTask(null);
  }

  // The note about the opened row.
  get note() {
    return this.notes.get(this.opened);
  }

  newTask(task) {
    this.task = task;
    this.tasksFolded = false;
    this.promptPart = null;
    this.said = null;
    this.rows = [];
    this.count = 0;
    this.byKey = new Map();
    this.calls = new Map(); // a call's id -> the rows that share it
    this.runs = new Map(); // a command -> its runs
    this.list = [];
    this.following = true;
    this.over = false; // the pointer is over the rows
    this.seen = []; // the last rows listed when following stopped
    this.limit = DRAWN;
    this.top = ""; // the first row drawn while the person reads
    this.opened = this.current = "";
    this.preview = this.output = this.stopping = null;
    this.query = "";
    this.match = "";
    this.place = null; // where the person was before they began to find
    this.eye = this.left = null;
    this.lined = false;
    if (!this.body) return;
    for (const item of this.nodes.values()) item.remove();
    this.nodes.clear();
    this.field.value = "";
  }

  message(data) {
    const before = document.activeElement, inside = this.body?.contains(before);
    const hadTask = Boolean(this.task);
    this.take(data);
    const active = document.activeElement;
    // The toolbar survives a cleared task. Return focus once, then let Find keep it.
    if (inside && hadTask && !this.task && this.parts?.tools.contains(active)) return this.focusComposer();
    if (!inside || !this.body || (this.body.contains(active) && active.getClientRects().length)) return;
    if (!this.writeOn(before)) this.handOn();
  }

  // What had the focus is gone: the list takes it, where Escape stops nothing.
  handOn() {
    const { following } = this;
    const row = this.nodes.get(this.current)?.firstElementChild;
    if (!row?.getClientRects().length) this.focusComposer();
    else {
      row.focus({ preventScroll: true });
      if (following) this.follow();
    }
  }

  take(data) {
    if (data.section) return this.paintSection(data.section);
    if (data.packet) return this.packet(data.packet, Boolean(data.first));
    if (data.said) return this.say(data.said);
    if (data.output) return this.gotOutput(data.output);
    if (data.reset) this.clear();
    else if (data.closed) {
      this.closed = true;
      for (const note of this.notes.values()) note.sent = false;
      this.said = null;
    }
    else if (data.failed) {
      this.failure = data;
      this.loaded = true;
    }
    this.paint(true);
  }

  packet(p, first) {
    if (first) this.reconnecting = false;
    if (p.failed) {
      // The record stopped: what it showed stays, with a way to ask for it again.
      this.halted = this.loaded = true;
      if (!this.task) this.failure = { failed: HALTED, detail: "" };
      this.paint(true);
      return;
    }
    const same = this.task && p.session === this.session && p.task?.seq === this.task.seq;
    let older = false;
    if (first || p.reset) {
      // The tab opened again on the same task keeps its place.
      if (!same) this.newTask(null);
      older = this.lost();
      this.failure = null;
      this.closed = this.halted = false;
      this.now = null;
    }
    if (Array.isArray(p.earlier)) {
      this.earlierTasks = p.earlier;
      this.taskSignature = "";
    }
    if (this.page === "prompt" && (first || p.reset) && !same) this.page = "";
    if (this.page && this.page !== "prompt" && (first || p.reset || p.now || p.earlier)) {
      if (p.reset || (first && !same)) {
        this.pageKey = "";
        if (p.session !== this.session || !this.sectionBody.querySelector(".act-rule-form")) this.loadingSection();
      }
      if (first || !this.pageTimer || p.reset || !this.running()) {
        clearTimeout(this.pageTimer);
        this.pageTimer = setTimeout(() => this.readPage(), 100);
      }
    }
    if (p.session !== this.session) this.ruleDraft = null;
    this.session = p.session;
    this.loaded = true;
    if (p.task === null || Number.isFinite(p.task?.started_ms)) this.task = p.task;
    if (first && !Number.isInteger(this.nextTask)) {
      if (Number.isInteger(this.nextPrompt)) this.promptPart = this.nextPrompt;
      this.nextPrompt = null;
    }
    if (!this.archived) this.latestTask = this.task;
    else if (p.latest) this.latestTask = p.latest;
    if (typeof p.now === "object") this.now = p.now;
    if (Number.isInteger(p.count) && p.count >= 0 && p.count < MOST) this.count = p.count;
    const gone = [];
    for (const pair of Array.isArray(p.rows) ? p.rows : []) {
      const [index, row] = Array.isArray(pair) ? pair : [];
      if (!Number.isInteger(index) || index < 0 || index >= this.count || !sound(row)) continue;
      const before = this.rows[index];
      row.index = index;
      row.role = roleOf(row);
      if (before && before.key !== row.key) gone.push(before);
      if (!before && index < this.rows.length - 1) older = true;
      this.rows[index] = row;
      this.keep(row);
    }
    if (this.rows.length > this.count) gone.push(...this.rows.splice(this.count).filter(Boolean));
    for (const row of gone) if (this.byKey.get(row.key) === row) this.forget(row);
    if (this.pageKey && !this.byKey.has(this.pageKey) && gone.some(row => row.key === this.pageKey)) {
      this.pageKey = "";
      if (this.page === "rules") {
        if (!this.sectionBody.querySelector(".act-rule-form")) this.loadingSection();
        this.readPage();
      }
    }
    if (this.body && this.nextReader && !this.reconnecting && this.restoreReader()) return;
    if (first && this.body && Number.isInteger(this.nextTask)) {
      const number = this.nextTask;
      this.nextTask = null;
      if (this.earlierTasks.some(task => task.number === number)) {
        this.readTask(number, this.nextPrompt);
        return;
      }
      this.nextPrompt = null;
    }
    if (first && this.body && this.nextPage) {
      this.selectPage(this.nextPage);
      return;
    }
    this.paint(older);
  }

  keep(row) {
    const before = this.byKey.get(row.key);
    if (before) this.forget(before);
    this.byKey.set(row.key, row);
    const add = (map, name) => (map.has(name) ? map.get(name).push(row) : map.set(name, [row]));
    for (const id of row.calls || []) add(this.calls, id);
    if (row.command && row.role === "call") add(this.runs, row.command);
  }

  forget(row) {
    const drop = (map, name) => {
      const left = (map.get(name) || []).filter((other) => other !== row);
      if (left.length) map.set(name, left);
      else map.delete(name);
    };
    this.byKey.delete(row.key);
    for (const id of row.calls || []) drop(this.calls, id);
    if (row.command) drop(this.runs, row.command);
  }

  // A control's words, in place, for a moment: always a refusal's; else only where
  // nothing else in the panel shows that it was taken.
  say({ ok, words, action, note_id }) {
    if (action === "section" && !this.page) return;
    const ruleAction = ["toggle_rule", "remove_rule", "rule_option", "unwatch", "custom_rule"].includes(action);
    if (this.body && this.page && (action === "section" || ruleAction)) {
      // The user may have left the section while this action was running.
      if (ruleAction && this.page !== "rules") return;
      if (action === "custom_rule") {
        const form = this.sectionBody.querySelector(".act-rule-form");
        // A reply belongs to the exact submission, even after leaving and reopening Rules.
        if (form && form.requestId !== note_id) {
          if (ok) this.readPage();
          return;
        }
        if (form && !ok) {
          form.querySelector(".act-rule-error").textContent = words;
          form.querySelector("fieldset").disabled = false;
          form.remember();
          return;
        }
        if (form) {
          form.remove();
          this.sectionBody.querySelector(".act-rule-create").hidden = false;
        }
      }
      if (action === "section") {
        this.pageSignature = "";
        const retry = this.el("button", "link-button", "Try again");
        retry.addEventListener("click", () => {
          this.loadingSection();
          this.readPage();
        });
        if (this.sectionBody.querySelector(".act-rule-form")) {
          this.sectionNote.replaceChildren(words, retry);
          return;
        }
        this.sectionBody.replaceChildren(this.sectionNote, retry);
      }
      this.sectionNote.textContent = words;
      if (ok) this.readPage();
      return;
    }
    if (ok && !["note", "stop_job", "stop_task", "export_task"].includes(action)) return;
    if (action === "note") {
      // Replies can arrive after a row moved, a draft changed or another note was sent.
      const note = [...this.notes.values()].find((draft) => draft.sent && draft.sent.id === note_id);
      if (!note) return;
      if (ok && note.text.trim() === note.sent.text) this.notes.delete(note.key);
      else note.sent = false;
      this.paint(true);
      if (!note.key.startsWith(`task:${this.task?.seq}:`)) return;
    }
    if (!this.body) return;
    this.said = { ok, words: words || "That did not work." };
    clearTimeout(this.saidTimer);
    this.saidTimer = setTimeout(() => {
      this.said = null;
      this.steady(() => this.paintBar());
    }, SAID_MS);
    this.steady(() => this.paintBar());
  }

  gotOutput(data) {
    if (typeof data.preview === "string") {
      if (this.preview?.result !== data.result || this.preview.key !== this.opened) return;
      Object.assign(this.preview, { text: data.preview, truncated: data.truncated === true });
      this.paint(true);
      return;
    }
    if (this.output?.result !== data.result) return;
    Object.assign(this.output, data, { loading: false });
    this.paint();
  }

  control(action, fields = {}) {
    if (!this.session) return;
    this.send({ type: "activity", action, session: this.session, ...fields });
  }

  // The task's own controls, each for the task and the hold the person sees.
  steer(action) {
    if (this.reconnecting) return;
    const hold = this.now?.hold;
    const held = hold?.state === "held" && Number.isInteger(hold.seq) && action !== "hold";
    this.control(action, { task_seq: this.task.seq, ...(held ? { hold_seq: hold.seq } : {}) });
  }

  // ---------------------------------------------------------------- what is listed

  mates(row) {
    return this.calls.get(row.calls?.[0]) || [];
  }

  jobFor(row) {
    if (row.role !== "call" || row.tool !== "background" || row.result == null) return;
    return this.mates(row).find(other => other.role === "job" && other.launch === row.result);
  }

  // The tool step an approval or a checkpoint was for. A provider may use an id again.
  stepOf(row) {
    const steps = this.mates(row).filter((other) => other.role === "call");
    if (row.role === "job") {
      return steps.find(step => step.tool === "background" && step.result != null && step.result === row.launch);
    }
    return steps.find((step) => step.index > row.index) || steps.at(-1);
  }

  // Where the conversation shows a row: the step with its result. A row without one is found
  // by its call's id, which a provider may have used for another step too.
  entryOf(row) {
    const step = row.role === "call" ? row : this.stepOf(row);
    const alone = this.mates(row).filter((other) => other.role === "call").length < 2;
    return this.inConversation(row, row.launch ?? row.result ?? step?.launch ?? step?.result, alone);
  }

  approvalOf(row) {
    return this.mates(row).findLast((other) => other.role === "approval");
  }

  // Fold only an ordinary, answered request with a single identifiable, visible call.
  receiptTarget(row) {
    if (row.running || !row.phases?.length || row.calls?.length !== 1) return null;
    const calls = this.mates(row).filter(other => other.role === "call" && other.calls?.length === 1);
    if (calls.length !== 1 || !this.isStep(calls[0])) return null;
    const call = calls[0];
    const approved = row.right === "approved" && !row.mark;
    const declined = row.right === "declined" && row.mark === "refused" && call.mark === "refused" && !call.running;
    if (!approved && !declined) return null;
    return row.key.split("approval:")[0] === call.key.split("call:")[0] ? call : null;
  }

  hookTarget(row) {
    if (row.mark || row.running || row.calls?.length !== 1) return null;
    const calls = this.mates(row).filter(other => other.role === "call" && other.calls?.length === 1);
    return calls.length === 1 && this.isStep(calls[0]) ? calls[0] : null;
  }

  // Whether Steps lists a row. What belongs to a step shows in that step, when it opens.
  isStep(row) {
    if (row.role === "approval") return !this.receiptTarget(row);
    if (row.role === "hook") return !this.hookTarget(row);
    if (row.text === "Updated plan" && !row.running && (!row.mark || row.mark === "passed")) return false;
    if (this.jobFor(row)) return false;
    if (typeof row.in_steps === "boolean") return row.in_steps;
    // Older saved packets predate the shared Steps flag.
    switch (row.role) {
      case "model":
        return !row.running && (Boolean(row.mark) || !/^Model requested |^\w+ request$/.test(row.text));
      case "call":
        if (row.running && waits(row)) return false;
        return !(row.mark === "refused" && this.approvalOf(row)?.right === "declined");
      case "helper":
        return !(row.running && waits(row));
      default:
        return !this.app.work.quiet.includes(row.text);
    }
  }

  relist() {
    const terms = folded(this.query).split(/\s+/u).filter(Boolean);
    const steps = this.filter === "steps";
    this.finding = terms.length > 0;
    const written = this.note ? this.home(this.opened) : ""; // what is written stays in view
    this.list = [];
    this.failures = [];
    const followups = this.task?.followups || [];
    const part = this.selectedPrompt();
    const start = part ? followups[part - 1][0] : 0;
    const end = followups[part]?.[0] ?? this.count;
    for (const row of this.rows) {
      if (!row || row.index < start || row.index >= end) continue;
      if (part && row.index === start && steps && !this.finding) continue;
      if (row.mark === "failed") this.failures.push(row);
      const listed = this.finding ? terms.every((term) => wordsOf(row).includes(term)) : !steps || this.isStep(row);
      if (listed || row.key === written) this.list.push(row);
    }
  }

  // The row a key stands for now: itself, or the step it was folded into.
  home(key) {
    const row = this.byKey.get(key);
    if (!row) return "";
    if (this.finding || this.filter !== "steps" || this.isStep(row)) return key;
    if (row.role === "approval") return this.receiptTarget(row)?.key || key;
    const job = this.jobFor(row);
    if (job) return job.key;
    const mates = this.mates(row);
    return (mates.find((other) => other !== row && this.isStep(other)) || row).key;
  }

  running() {
    return Boolean(this.task && !this.task.ended_ms && !this.lost());
  }

  // Nothing more is told: the runtime stopped, or its record of this session did.
  lost() {
    return this.closed || this.halted;
  }

  // What happens now when no listed step runs: the model thinks or writes.
  liveNow() {
    if (this.selectedPrompt() < (this.task?.followups?.length || 0)) return null;
    if (!this.running() || this.finding || this.filter !== "steps") return null;
    const { level, hold, headline } = this.now || {};
    if (level === "needs_you" || hold?.state === "held") return null;
    if (this.list.some((row) => row.running && row.role !== "job")) return null;
    const rows = this.rows;
    let queued = null;
    for (let i = rows.length - 1; i >= 0 && rows.length - i < 60; i--) {
      const row = rows[i];
      if (!row) continue;
      if (row.running && row.role === "model")
        return { text: row.right === "writing" ? "Writing the reply" : "Thinking", at: began(row) };
      if (row.running && waits(row)) queued = row;
    }
    if (queued) return { text: queued.text, at: queued.at };
    const since = this.now?.since_ms ? this.now.since_ms - this.task.started_ms : 0;
    return { text: headline === "Writing the reply" ? headline : "Thinking", at: Math.max(0, since) };
  }

  lastFailure() {
    const end = (row) => row.ended ?? row.phases?.at(-1)?.[1] ?? row.at;
    const all = this.finding ? this.list.filter((row) => row.mark === "failed") : this.failures;
    return all.reduce((last, row) => {
      if (!last || end(row) > end(last)) return row;
      return end(row) === end(last) && (row.result || row.seq || 0) >= (last.result || last.seq || 0) ? row : last;
    }, null);
  }

  // ---------------------------------------------------------------- the view

  attach(body) {
    if (this.body === body) return;
    this.detach();
    this.body = body;
    this.build();
    if (this.nextPage && this.loaded && !this.lost()) this.selectPage(this.nextPage);
    else this.paint();
    this.restore();
  }

  detach() {
    if (!this.body) return;
    this.left = this.following ? null : this.scroller.scrollTop;
    // Keep the reading position, but wait for the new subscription before
    // offering controls or asking for rules tied to the previously open row.
    this.reconnecting = true;
    this.stopping = null;
    clearTimeout(this.pageTimer);
    this.page = "";
    if (this.archived) {
      this.loaded = this.archived = false;
      this.newTask(null);
    }
    this.resize.disconnect();
    this.body = this.scroller = this.box = this.said = this.preview = this.output = null;
    clearTimeout(this.timer);
    clearTimeout(this.saidTimer);
    clearTimeout(this.restTimer);
  }

  restore() {
    if (this.left === null || this.following) return;
    this.scrollTo(this.left);
    this.look();
    this.paintPill();
  }

  navigation(view) {
    const nav = this.el("nav", "act-pages");
    nav.setAttribute("aria-label", "Activity views");
    this.nav = nav;
    for (const [index, page] of this.app.work.activity_pages.entries()) {
      const label = page[0].toUpperCase() + page.slice(1);
      const button = this.el("button", "chip-button", label);
      button.dataset.page = page;
      button.setAttribute("aria-controls", "work-content");
      this.tip(button, label, String(index + 1));
      button.addEventListener("click", () => this.navigate(page));
      nav.append(button);
    }
    this.markPage(view === "timelines" ? "timelines" : this.nextPage || "steps");
    return nav;
  }

  markPage(page) {
    const focused = this.nav.contains(document.activeElement);
    for (const button of this.nav.children) {
      const active = button.dataset.page === page;
      button.setAttribute("aria-pressed", String(active));
      button.tabIndex = active ? 0 : -1;
      if (active && focused) button.focus({preventScroll: true});
    }
  }

  navigate(page) {
    const view = this.app.work.view;
    this.nextReader = null;
    this.nextPage = "";
    this.nextTask = this.nextPrompt = null;
    if (page === "timelines") {
      if (view !== page) this.send({type: "work", view: page});
      return;
    }
    const target = page === "steps" ? "" : page;
    if (view !== "activity") {
      this.nextPage = target;
      this.send({type: "work", view: "activity"});
    } else if (this.page === "prompt" && !target) {
      this.selectPage("");
    } else if (this.archived) {
      this.readTask();
      this.nextPage = target;
    } else if (!this.loaded) {
      this.nextPage = target;
    } else if (this.page !== target) {
      this.selectPage(target);
    }
  }

  buildSections() {
    this.sectionBody = this.el("section", "act-page scroll");
    this.sectionBody.hidden = true;
    this.sectionBody.tabIndex = -1;
    this.sectionBody.id = "activity-section";
    this.sectionNote = this.el("div", "work-note");
    this.sectionNote.setAttribute("role", "status");
    this.body.append(this.sectionBody);
  }

  promptKey() {
    const part = this.selectedPrompt();
    if (!part) return `task:${this.task.seq}:event:${this.task.seq}`;
    return this.rows[this.task.followups[part - 1][0]]?.key;
  }

  // The task may have finished while Changes was open. Older rows arrive
  // after the first packet, so check the original key before reopening.
  restoreReader() {
    const reader = this.nextReader;
    this.nextReader = this.nextTask = this.nextPrompt = null;
    if (reader.session !== this.session) return false;
    if (this.task?.number !== reader.task) {
      if (this.archived || !this.earlierTasks.some(task => task.number === reader.task)) return false;
      this.readTask(reader.task, reader.part);
      this.nextReader = reader;
      return true;
    }
    const last = this.task.followups?.length || 0;
    if (reader.part > last) return false;
    this.promptPart = reader.part === last ? null : reader.part;
    const key = this.promptKey();
    if (!key) this.nextReader = reader;
    if (key !== reader.key) return false;
    this.selectPage("prompt");
    return true;
  }

  selectPage(page) {
    this.nextReader = null;
    const closingPrompt = this.page === "prompt" && !page;
    if (this.archived && !closingPrompt && page !== "prompt") {
      this.readTask();
      return;
    }
    clearTimeout(this.pageTimer);
    this.page = page;
    this.stopping = null;
    this.nextPage = "";
    this.pageKey = page === "prompt" ? this.promptKey() : page === "rules" && this.opened ? this.opened : "";
    this.reader = page === "prompt"
      ? { session: this.session, key: this.pageKey, task: this.task.number, part: this.selectedPrompt() }
      : null;
    this.pageSignature = "";
    this.sectionBody.hidden = !page;
    this.sectionNote.textContent = "";
    this.markPage(page === "rules" ? "rules" : "steps");
    if (page) {
      this.loadingSection();
      this.readPage();
    }
    this.paint();
    if (page === "prompt") this.sectionBody.focus();
    if (closingPrompt) {
      this.sectionBody.replaceChildren();
      this.fullPrompt?.focus({preventScroll: true});
    }
  }

  loadingSection() {
    this.pageSignature = "";
    this.sectionNote.textContent = "";
    this.sectionBody.replaceChildren(this.sectionNote, this.el("div", "work-note", "Reading…"));
    this.sectionBody.scrollTop = 0;
  }

  readPage() {
    if (!this.page || !this.body || !this.session || this.reconnecting || this.lost()) return;
    this.control("section", { page: this.page, ...(this.pageKey ? { key: this.pageKey } : {}) });
  }

  selectedPrompt() {
    const last = this.task?.followups?.length || 0;
    return Math.min(last, this.promptPart ?? last);
  }

  readTask(task, part = null) {
    if (!this.session) return;
    this.archived = this.loaded = false;
    this.newTask(null);
    this.selectPage("");
    this.archived = Number.isInteger(task);
    this.nextPrompt = part;
    this.control("history", this.archived ? { task } : {});
  }

  openPrompt(task, part) {
    this.nextReader = null;
    const selected = part === (task.followups?.length || 0) ? null : part;
    if (task.number !== this.task.number) {
      this.readTask(task === this.latestTask ? undefined : task.number, selected);
      return;
    }
    if (part === this.selectedPrompt()) {
      if (this.finding) this.endFind();
      this.tasksFolded = !this.tasksFolded;
    } else {
      this.leaveRow();
      this.query = this.field.value = this.match = this.opened = "";
      this.place = this.eye = null;
      this.promptPart = selected;
      this.tasksFolded = false;
      this.following = true;
      this.limit = DRAWN;
      this.top = this.current = "";
    }
    this.paint(true);
    this.tasksBefore.querySelector('[data-part="' + part + '"][data-task="' + task.number + '"]')?.focus();
  }

  // One stream per runtime task, one heading per instruction, in journal order.
  paintTasks() {
    const before = this.tasksBefore, after = this.tasksAfter;
    const active = this.task.number, latest = this.latestTask;
    const folded = this.tasksFolded, part = this.selectedPrompt();
    const signature = JSON.stringify([active, part, folded, latest?.number, latest?.title, latest?.ended_ms, latest?.followups]);
    if (signature === this.taskSignature) {
      if (this.fullPrompt) this.fullPrompt.disabled = !this.promptKey();
      return;
    }
    this.fullPrompt = null;
    this.taskSignature = signature;
    before.replaceChildren();
    after.replaceChildren();
    before.classList.toggle("folded", folded);
    const tasks = [...this.earlierTasks, latest];
    if (this.archived && !this.earlierTasks.some(task => task.number === active)) tasks.unshift(this.task);
    let ordinal = tasks[0]?.number || 0;
    for (const task of tasks) {
      if (!task) continue;
      const titles = [task.title, ...(task.followups || []).map(entry => entry[1])];
      for (const [index, preview] of titles.entries()) {
        const selected = task.number === active && index === part;
        const expanded = !folded && selected;
        const title = preview || "Untitled request";
        const button = this.el("button", "act-task");
        button.setAttribute("aria-expanded", String(expanded));
        button.title = title;
        button.dataset.number = ordinal;
        button.dataset.task = task.number;
        button.dataset.part = index;
        const arrow = this.el("span", "act-disclosure", expanded ? "▾" : "▸");
        arrow.setAttribute("aria-hidden", "true");
        button.append(arrow, this.el("span", "act-ordinal", String(++ordinal)),
          this.el("span", "act-prompt", title));
        if (!expanded && task === latest && !task.ended_ms && index === titles.length - 1) {
          button.append(this.el("span", "act-duration", "Live"));
        } else if (!expanded && titles.length === 1) {
          const duration = task.duration_ms ?? (task.ended_ms - task.started_ms);
          button.append(this.el("span", "act-duration", clock(duration)));
        }
        button.addEventListener("click", () => this.openPrompt(task, index));
        const above = task.number < active || (task.number === active && index <= part);
        if (expanded) {
          const line = this.el("div", "act-open-prompt");
          const full = this.el("button", "link-button act-full-prompt", "Full prompt");
          full.disabled = !this.promptKey();
          full.addEventListener("click", () => this.selectPage("prompt"));
          this.fullPrompt = full;
          line.append(button, full);
          before.append(line);
        } else (folded || above ? before : after).append(button);
      }
    }
    before.scrollTop = before.scrollHeight;
    after.scrollTop = 0;
  }

  openRuleBuilder(specs, create) {
    const body = this.sectionBody;
    if (body.querySelector(".act-rule-form")) return;
    const form = this.el("form", "act-rule-form");
    const fields = this.el("fieldset");
    form.append(fields);
    fields.append(this.el("legend", "", "Create custom rule"));
    const input = (name, tag) => {
      const label = this.el("label");
      const caption = this.el("span");
      const field = this.el(tag);
      field.name = name;
      field.autocomplete = "off";
      label.append(caption, field);
      fields.append(label);
      return {label, caption, field};
    };
    const when = input("condition", "select");
    when.caption.textContent = "When";
    for (const spec of specs) when.field.add(new Option(spec.label, spec.key));
    const target = input("target", "input");
    target.field.maxLength = 256;
    const amount = input("amount", "input");
    amount.field.type = "number";
    amount.field.min = "1";
    amount.field.step = "1";
    const effect = input("effect", "select");
    effect.caption.textContent = "Action";
    const help = this.el("div", "act-fact");
    const error = this.el("div", "act-rule-error");
    error.setAttribute("role", "alert");
    const actions = this.el("div", "act-rule-actions");
    const save = this.el("button", "chip-button", "Save rule");
    save.type = "submit";
    const cancel = this.el("button", "link-button", "Cancel");
    cancel.type = "button";
    actions.append(save, cancel);
    fields.append(help, error, actions);
    let spec;
    const explain = () => {
      error.textContent = "";
      help.textContent = effect.field.value === "hold"
        ? spec.hint || "Pauses the task until you resume it."
        : spec.notify === "limit" ? "Notifies you once per task."
          : "Notifies you without pausing. This watch lasts until the session closes.";
    };
    const choose = () => {
      const next = specs[when.field.selectedIndex];
      if (spec?.target !== next.target) target.field.value = "";
      spec = next;
      target.caption.textContent = spec.target;
      target.label.hidden = target.field.disabled = !spec.target;
      target.field.required = !!spec.target;
      target.field.placeholder = ["File", "Folder"].includes(spec.target)
        ? "Exact path from the workspace root" : "Match the full text";
      amount.caption.textContent = spec.unit;
      amount.label.hidden = amount.field.disabled = !spec.unit;
      amount.field.required = !!spec.unit;
      amount.field.max = String(spec.maximum);
      amount.field.value = spec.unit ? String(spec.default) : "";
      effect.field.replaceChildren();
      if (spec.pause) effect.field.add(new Option("Pause the agent", "hold"));
      if (spec.notify) effect.field.add(new Option("Notify me", "tell"));
      effect.field.disabled = effect.field.length === 1;
      explain();
    };
    form.remember = () => {
      this.ruleDraft = { condition: spec.key, target: target.field.value,
        amount: amount.field.value, effect: effect.field.value };
    };
    const close = () => {
      if (fields.disabled) return;
      this.ruleDraft = null;
      form.remove();
      const current = body.querySelector(".act-rule-create");
      current.hidden = false;
      current.focus();
      this.readPage();
    };
    when.field.addEventListener("change", choose);
    effect.field.addEventListener("change", explain);
    cancel.addEventListener("click", close);
    form.addEventListener("change", form.remember);
    form.addEventListener("input", form.remember);
    form.addEventListener("keydown", event => {
      event.stopPropagation();
      if (event.key === "Escape") {
        event.preventDefault();
        close();
      }
    });
    form.addEventListener("submit", event => {
      event.preventDefault();
      if (fields.disabled || !form.isConnected || this.page !== "rules") return;
      const payload = {condition: spec.key, effect: effect.field.value};
      if (spec.target) {
        payload.target = target.field.value.trim();
        if (!payload.target) {
          error.textContent = "Enter a " + spec.target.toLowerCase() + ".";
          target.field.focus();
          return;
        }
      }
      if (spec.unit) {
        if (!/^[0-9]{1,4}$/.test(amount.field.value)) {
          error.textContent = "Use up to four digits for " + spec.unit.toLowerCase() + ".";
          amount.field.focus();
          return;
        }
        payload.amount = amount.field.value;
      }
      this.ruleDraft = null;
      form.requestId = ++this.nextNote;
      payload.note_id = form.requestId;
      fields.disabled = true;
      this.control("custom_rule", payload);
    });
    const draft = this.ruleDraft;
    if (draft && specs.some(item => item.key === draft.condition)) when.field.value = draft.condition;
    choose();
    if (draft && spec.key === draft.condition) {
      target.field.value = draft.target;
      amount.field.value = draft.amount;
      effect.field.value = draft.effect;
      explain();
    }
    create.hidden = true;
    create.after(form);
    when.field.focus({preventScroll: true});
    form.scrollIntoView({block: "nearest"});
  }

  paintSection({ page, data }) {
    if (!this.body || page !== this.page || !data) return;
    if (page === "prompt") {
      if (data.key !== this.pageKey) return;
      const back = this.el("button", "link-button", "Back to steps");
      back.addEventListener("click", () => this.selectPage(""));
      const heading = this.el("div", "act-prompt-head");
      heading.append(this.el("strong", "", "Full prompt"), back);
      this.sectionBody.replaceChildren(heading, this.el("div", "act-prompt-text", data.text));
      this.sectionBody.scrollTop = 0;
      return;
    }
    if (page === "rules" && data.step_missing) this.pageKey = "";
    clearTimeout(this.pageTimer);
    this.pageTimer = null;
    if (this.running()) this.pageTimer = setTimeout(() => this.readPage(), 2000);
    // Keep the editor attached during live updates. Replacing it loses unsubmitted text.
    const editor = page === "rules" && this.sectionBody.querySelector(".act-rule-form");
    const signature = JSON.stringify(data);
    if (this.pageSignature === signature) return;
    if (!this.pageSignature) this.sectionNote.textContent = "";
    this.pageSignature = signature;
    const section = this.sectionBody, before = section.scrollTop;
    const focused = section.contains(document.activeElement) ? document.activeElement.dataset.action : null;
    const removing = section.querySelector(".act-rule[data-confirm]")?.dataset.confirm;
    const opened = new Set([...section.querySelectorAll("details[open]")].map(d => d.dataset.id));
    const editorTop = editor && editor.contains(document.activeElement) ? editor.offsetTop : null;
    const body = editor ? document.createDocumentFragment() : section;
    if (!editor) body.replaceChildren(this.sectionNote);
    const heading = (text) => body.append(this.el("div", "act-group", text));
    const line = (text, parent = body) => parent.append(this.el("div", "act-fact", text));
    const button = (label, action, parent = body) => {
      const b = this.el("button", "link-button", label);
      b.dataset.action = label;
      b.addEventListener("click", action);
      parent.append(b);
      return b;
    };
    const details = (label, value = "") => {
      const box = this.el("details");
      box.dataset.id = label;
      box.open = opened.has(label);
      const summary = this.el("summary", "", label);
      summary.dataset.action = label;
      if (value) summary.append(this.el("span", "muted", "   " + value));
      box.append(summary);
      body.append(box);
      return box;
    };
    if (page === "rules") {
      const active = data.rules.filter(row => row[2]).length;
      const off = data.rules.length - active;
      const count = data.rules.length ? active + " on" + (off ? " · " + off + " off" : "") : "none set";
      const title = this.el("div", "act-group act-rule-head", "Stops and watches");
      title.append(this.el("span", "muted", count));
      body.append(title);
      const groups = new Map([
        ["Stop points", "Stop points · pause the task"], ["Limits", "Limits"],
        ["Watches", "Watches · notify only"], ["Notes", "Notes"],
      ]);
      let cancelRemoval;
      for (const [group, label] of groups) {
        let first = true;
        data.rules.forEach(([rule, text, on, kind], index) => {
          const meta = data.rule_meta?.[index];
          const watch = meta?.watch ?? (kind === "tell");
          if ((meta?.group ?? (watch ? "Watches" : "Stop points")) !== group) return;
          if (first) heading(label);
          first = false;
          const row = this.el("div", "act-rule");
          row.classList.toggle("is-off", !on);
          const head = this.el("div", "act-rule-head", text);
          head.append(this.el("span", "act-rule-state", on ? "On" : "Off"));
          const actions = this.el("div", "act-rule-actions");
          row.append(head);
          if (meta?.usage) row.append(this.el("div", "muted", meta.usage));
          if (rule === data.held_rule) row.append(this.el("div", "act-fact", "Task paused here"));
          row.append(actions);
          body.append(row);
          const token = JSON.stringify([rule, text, watch]);
          const action = (caption, doIt) => {
            const b = button(caption, doIt, actions);
            b.dataset.action = caption + ":" + rule;
            return b;
          };
          const showActions = (confirm, focus = false) => {
            actions.replaceChildren();
            if (row.dataset.confirm) cancelRemoval = null;
            delete row.dataset.confirm;
            if (confirm) {
              cancelRemoval = () => showActions(false);
              row.dataset.confirm = token;
              const question = rule === data.held_rule
                ? "Remove rule? The task will stay paused." : "Remove rule?";
              actions.append(this.el("span", "", question));
              const keep = action("Keep", () => showActions(false, true));
              action("Remove", () => {
                showActions(false, true);
                this.control(watch ? "unwatch" : "remove_rule", { rule });
              }).classList.add("act-rule-delete");
              if (focus) keep.focus({preventScroll: true});
              return;
            }
            if (!watch) action(on ? "Turn off" : "Turn on", () => this.control("toggle_rule", { rule }));
            const remove = action("Remove", () => {
              cancelRemoval?.();
              showActions(true, true);
            });
            if (focus) remove.focus({preventScroll: true});
          };
          row.addEventListener("keydown", event => {
            if (event.key === "Escape" && row.dataset.confirm) {
              event.stopPropagation();
              showActions(false, true);
            }
          });
          showActions(removing === token);
        });
      }
      if (!data.rules.length) line("Pause before an action or set a fence.");
      const watches = data.option_groups?.some(group => group.startsWith("Watches")) ?? !!this.pageKey;
      const menu = details(watches ? "Add a stop point or watch" : "Add a stop point");
      data.options.forEach((text, option) => {
        const group = data.option_groups?.[option];
        if (group && group !== data.option_groups[option - 1]) {
          menu.append(this.el("div", "act-rule-group", group));
        }
        button(text, () => this.control("rule_option", {
          option, ...(this.pageKey ? { key: this.pageKey } : {}),
        }), menu);
      });
      if (data.builder?.length) {
        const create = button("Create custom rule", () => this.openRuleBuilder(data.builder, create));
        create.classList.add("act-rule-create");
        create.hidden = !!editor;
        if (this.ruleDraft && !editor) this.openRuleBuilder(data.builder, create);
      }
      if (editor) {
        for (const child of [...section.children]) {
          if (child !== editor && child !== this.sectionNote) child.remove();
        }
        section.insertBefore(body, editor);
      }
      if (data.rungs.length) {
        const scope = details("Actions by scope");
        if (editor) section.append(scope);
        for (const [name, count, marks] of [...data.rungs].reverse()) {
          line([name, count, marks, name === data.fence ? "your fence" : ""].filter(Boolean).join(" · "), scope);
        }
      }
    } else {
      heading("Chapters");
      if (!data.chapters.length) line("Nothing yet");
      for (const chapter of data.chapters) {
        const box = details(chapter.title, clock(chapter.duration));
        if (!chapter.steps.length) line("No recorded steps", box);
        for (const [at, text, right, key] of chapter.steps) {
          const label = [clock(at), text, right].filter(Boolean).join(" · ");
          const target = key ? this.byKey.get(key) : this.rows.find(row => row?.at === at && row.text === text);
          if (!target) line(label, box);
          else button(label, () => {
            this.selectPage("");
            this.endFind();
            this.filter = "all";
            this.show(target.key);
          }, box);
        }
      }
      for (const [label, items] of [["Ahead", data.ahead], ["Still open", data.open], ...Object.entries(data.files)]) {
        if (!items.length) continue;
        const box = details(label[0].toUpperCase() + label.slice(1), String(items.length));
        for (const item of items) line(item, box);
      }
    }
    if (focused) [...section.querySelectorAll("[data-action]")].find(n => n.dataset.action === focused)?.focus({preventScroll: true});
    section.scrollTop = before + (editorTop === null ? 0 : editor.offsetTop - editorTop);
  }

  build() {
    const { el, icon, iconButton } = this;
    this.nodes = new Map();
    this.eye = null;
    this.over = false;
    const bar = el("section", "act-bar");
    bar.setAttribute("aria-label", "Task");
    const line = el("div", "act-state");
    this.dot = el("span", "act-dot");
    this.word = el("span", "act-word");
    this.word.setAttribute("role", "status");
    this.word.setAttribute("aria-live", "polite");
    this.time = el("span", "act-clock");
    this.rest = this.fit(el("span", "act-rest"), "");
    this.controls = el("div", "act-controls");
    line.append(this.dot, this.word, this.time, this.rest, this.controls);
    this.second = this.fit(el("div", "act-line"), "");
    this.forecast = this.fit(el("div", "act-line"), "");
    this.split = el("div", "act-split");
    this.plan = el("button", "act-plan");
    this.plan.setAttribute("aria-expanded", "false");
    this.tip(this.plan, "Open checklist", "");
    this.plan.addEventListener("click", () => this.send({ type: "work", view: "plan" }));
    bar.append(line, this.second, this.forecast, this.split, this.plan);

    const tools = el("div", "act-tools");
    const find = el("div", "search act-find");
    this.field = el("input");
    this.field.type = "text";
    this.field.placeholder = "Find steps";
    this.field.setAttribute("aria-label", "Find steps by file, action or outcome");
    this.field.autocomplete = "off";
    this.field.spellcheck = false;
    this.field.value = this.query;
    this.field.addEventListener("input", () => this.search(this.field.value));
    this.field.addEventListener("keydown", (event) => this.fieldKey(event));
    this.matched = el("span", "act-matched");
    this.matched.setAttribute("role", "status");
    this.hint = this.tip(el("kbd", "keys", "/"), "Find steps");
    this.wipe = iconButton("x", "Clear", "Esc", () => this.endFind(), "clear");
    find.append(icon("search", "small"), this.field, this.matched, this.hint, this.wipe);
    this.failed = el("button", "chip-button act-failure");
    this.failed.append(document.createTextNode("Last failure"));
    this.tip(this.failed, "Open the last step that failed", "!");
    this.failed.addEventListener("click", () => this.goToFailure());
    this.chosen = el("button", "chip-button act-filter");
    this.chosen.setAttribute("aria-haspopup", "menu");
    this.tip(this.chosen, "Step filters, chapters, export and background commands", "");
    this.chosen.addEventListener("click", () => this.filterMenu());
    tools.append(find, this.failed, this.chosen);

    const frame = el("div", "act-frame");
    this.scroller = el("div", "act-list scroll");
    this.earlier = el("button", "link-button act-earlier");
    this.earlier.tabIndex = -1;
    this.earlier.addEventListener("click", () => this.showEarlier());
    this.box = el("div", "act-rows");
    this.box.setAttribute("role", "list");
    this.box.setAttribute("aria-label", "Steps");
    this.live = this.liveRow();
    this.none = el("p", "work-note act-none");
    this.halt = el("div", "act-halted");
    const again = el("button", "link-button", "Try again");
    again.addEventListener("click", () => this.send({ type: "work_refresh" }));
    this.halt.append(el("span", "", HALTED), again);
    this.scroller.append(this.earlier, this.box, this.live, this.none, this.halt);
    this.pill = el("button", "act-pill");
    this.pill.addEventListener("click", () => this.goToLatest());
    frame.append(this.scroller, this.pill);
    this.empty = el("div", "act-empty");
    this.alone = el("div", "act-note act-alone");
    this.tasksBefore = el("div", "act-tasks scroll");
    this.tasksAfter = el("div", "act-tasks scroll");
    this.taskSignature = "";
    this.returnTask = el("button", "link-button", "Back to the current task");
    this.returnTask.addEventListener("click", () => this.readTask());
    this.returnTask.hidden = true;
    this.body.replaceChildren(this.returnTask, bar, this.tasksBefore, tools, this.alone, frame, this.tasksAfter, this.empty);
    this.buildSections();
    this.parts = { bar, tools, frame };
    this.scroller.addEventListener("wheel", (event) => this.wheeled(event), { passive: true });
    this.scroller.addEventListener("scroll", () => this.scrolled());
    this.scroller.addEventListener("focusin", (event) => this.focused(event));
    this.scroller.addEventListener("focusout", (event) => this.blurred(event));
    this.scroller.addEventListener("pointerover", (event) => this.explain(event));
    this.body.onkeydown = (event) => this.key(event);
    this.box.addEventListener("pointermove", () => this.aim(true));
    this.box.addEventListener("pointerdown", () => this.aim(true));
    this.box.addEventListener("pointerleave", () => this.aim(false));
    // The compact layout can shrink the prompt list to one line without
    // changing its contents. Keep the open prompt beside its own steps.
    const prompts = this.tasksBefore;
    let promptHeight = 0;
    this.resize = new ResizeObserver(entries => {
      for (const {target} of entries) {
        if (target === this.scroller) this.steady(() => {});
        if (target !== prompts || !prompts.clientHeight) continue;
        const height = prompts.clientHeight;
        if (height < promptHeight) {
          const focus = document.activeElement;
          if (prompts.contains(focus) && !focus.closest(".act-open-prompt")) {
            focus.scrollIntoView({block: "nearest"});
          } else if (this.fullPrompt) prompts.scrollTop = prompts.scrollHeight;
        }
        promptHeight = height;
      }
    });
    this.resize.observe(this.scroller);
    this.resize.observe(prompts);
  }

  paint(all = false) {
    if (!this.body) return;
    const unavailable = !this.loaded || (this.archived && this.page !== "prompt") || this.lost() || Boolean(this.failure);
    this.returnTask.hidden = !this.archived || Boolean(this.task && !this.failure);
    this.tasksBefore.hidden = this.tasksAfter.hidden = Boolean(this.page || !this.task || this.failure);
    if (unavailable && this.page) { this.page = ""; this.markPage("steps"); clearTimeout(this.pageTimer); }
    this.sectionBody.hidden = !this.page;
    if (this.page) {
      clearTimeout(this.timer);
      for (const part of Object.values(this.parts)) part.hidden = true;
      this.empty.hidden = this.alone.hidden = true;
      return;
    }
    const state = !this.loaded ? (this.closed ? "closed" : "loading") : this.failure ? "failed" : !this.task ? "none" : "";
    for (const part of Object.values(this.parts)) part.hidden = Boolean(state);
    this.empty.hidden = !state;
    this.paintAdrift();
    if (state) {
      if (state === "none") {
        this.parts.tools.hidden = false;
        this.relist();
        this.paintTools();
      }
      this.paintEmpty(state);
      return;
    }
    this.empty.state = "";
    this.parts.frame.hidden = this.tasksFolded;
    this.paintTasks();
    this.makeRoom();
    this.steady(() => {
      this.relist();
      this.paintBar();
      this.paintTools();
      this.paintRows(all);
      this.paintLive();
    });
    this.paintPill();
    this.tick();
  }

  paintEmpty(state) {
    clearTimeout(this.timer);
    const signature = state + (this.failure ? this.failure.failed + this.failure.detail : "");
    if (this.empty.state === signature) return;
    this.empty.state = signature;
    this.empty.replaceChildren();
    if (state === "loading") {
      for (let i = 0; i < 5; i++) this.empty.append(this.el("div", "skeleton" + (i % 2 ? " short" : "")));
    } else if (state === "failed") {
      const box = this.stateBox(this.empty, "warning", this.failure.failed, "The task is not affected.", "failed");
      const actions = this.el("div", "actions");
      const again = this.el("button", "btn plain", "Read again");
      again.addEventListener("click", () => this.send({ type: "work_refresh" }));
      actions.append(again);
      box.append(actions);
      if (this.failure.detail) box.append(this.el("pre", "", this.failure.detail));
    } else if (state === "closed") {
      this.stateBox(this.empty, "", "Not connected", "The steps of a task appear here once Gear Fifth runs again.");
    } else {
      const box = this.stateBox(this.empty, "", "Nothing has run yet", "Each step of a task appears here as it happens, with its time and its outcome.");
      const commands = this.el("button", "link-button", "Background commands");
      commands.addEventListener("click", () => this.send({type: "work", view: "jobs"}));
      box.append(commands);
    }
  }

  set(node, text) {
    if (node.textContent !== text) node.textContent = text;
    if (node.dataset.fit !== undefined) node.dataset.fit = text;
  }

  // ---------------------------------------------------------------- the state bar

  // What the task does, in one word: [state, word, since when its clock runs].
  level() {
    const { task, now } = this;
    if (this.closed && !task.ended_ms) return ["off", "Not connected", null];
    if (this.halted && !task.ended_ms) return ["off", "Not followed", null];
    if (!now) return ["off", task.ended_ms ? "Done" : "Working", null];
    if (task.ended_ms) {
      const [word] = String(now.headline || "").split(" · ");
      const end = now.level === "stopped" && this.rows.findLast((row) => row?.role === "event" && row.kind === "think");
      const failed = now.mark === "failed" || end?.mark === "failed";
      return [failed ? "failed" : now.level === "done" ? "done" : "off", word.replace(/[✓✗]/g, "").trim(), null];
    }
    const state = now.hold?.state;
    if (state === "held") return [now.hold.by === "you" ? "off" : "asks", "Paused", now.hold.since_ms];
    if (now.level === "needs_you") return ["asks", "Needs your answer", now.since_ms];
    if (this.app.status.activity === "Stopping…") return ["off", "Stopping", null];
    if (now.holding) return ["works", "Pausing after this step", null];
    if (state === "stepping") return ["works", "Running one step", now.hold.since_ms];
    return ["works", "Working", task.started_ms];
  }

  // The one more thing worth a line, strongest first: [tone, words].
  aside() {
    const { now, task } = this;
    this.timedStep = null;
    const plain = (text) => String(text ?? "").replace(/[▓≈↺✓✗]\s*/g, "").trim();
    if (now?.told && !this.said) return ["asks", now.told];
    if (this.said) return [this.said.ok ? "" : "asks", this.said.words];
    if (!now || (this.lost() && !task.ended_ms)) return ["", ""];
    const hold = now.hold?.state === "held" ? now.hold : null;
    if (hold?.words) return ["asks", "Pause point · " + plain(hold.words)];
    // A tool's own name, such as update_plan, in words.
    if (hold?.next) return ["", "Next · " + plain(/^\w+$/.test(hold.next) ? String(hold.next).replaceAll("_", " ") : hold.next)];
    if (now.level === "needs_you") return ["", plain([].concat(now.lines).find((line) => /^(You said|Last run)/.test(line)))];
    if (!task.ended_ms && now.eye?.length) return ["asks", "Keep an eye · " + plain(now.eye[0])];
    const step = now.usual && !task.ended_ms && this.list.findLast((row) => row.running && row.kind === "run" && row.role === "call");
    if (step) {
      this.timedStep = step;
      const spent = Date.now() - task.started_ms - began(step);
      return [spent > now.usual.high_ms ? "asks" : "", `Step time ${sofar(spent)} · usually ${span(now.usual.low_ms, now.usual.high_ms)}`];
    }
    if (now.you && !task.ended_ms) return ["", plain(now.you)];
    return ["", now.still_open?.length ? plain(now.still_open[0]) : ""];
  }

  paintBar() {
    if (!this.body || !this.task || this.failure) return;
    const { now, task } = this;
    const [state, word, since] = this.level();
    this.dot.className = "act-dot " + state;
    this.set(this.word, word);
    this.since = since;
    this.set(this.time, since ? clock(Date.now() - since) : "");
    const rest = task.ended_ms && now ? String(now.headline || "").split(" · ").slice(1).join(" · ").replace(/[✓✗]/g, "").trim() : "";
    this.set(this.rest, rest);
    this.paintControls();
    const [tone, words] = this.aside();
    this.second.className = "act-line " + tone;
    this.set(this.second, words);
    // The line keeps its place until the task ends: it comes and goes with every step.
    if (words) this.lined = true;
    this.second.hidden = !words && (!this.lined || !this.running());
    const forecast = this.running() && now?.you && now.usual && words.startsWith("Step time ") ? now.you : "";
    this.set(this.forecast, forecast);
    this.forecast.hidden = !forecast;
    this.paintSplit();
    this.paintPlan();
  }

  paintControls() {
    const { now } = this;
    const held = now?.hold?.state === "held";
    const wanted = !this.running() || !now ? []
      : held ? [["step", "Run one step"], ["resume", "Resume"]]
        : now.level === "needs_you" ? [["review", "Review request"]]
          : now.holding ? [["resume", "Cancel"]]
            : now.hold?.state === "stepping" || !now.can_control ? [] : [["hold", "Pause"]];
    const signature = JSON.stringify([this.reconnecting, wanted]);
    if (this.controls.signature === signature) return;
    this.controls.signature = signature;
    const before = this.controls.contains(document.activeElement) ? document.activeElement.dataset.control : "";
    this.controls.replaceChildren(...wanted.map(([action, label]) => {
      const button = this.el("button", action === "review" ? "link-button" : "btn plain", label);
      button.dataset.control = action;
      button.disabled = this.reconnecting;
      button.addEventListener("click", () => (action === "review" ? this.review() : this.steer(action)));
      return button;
    }));
    // A control that went away under the focus hands it on, to the one that does the same.
    if (before) (this.controls.querySelector(`[data-control=${before}]`) || this.controls.firstElementChild)?.focus({ preventScroll: true });
  }

  paintSplit() {
    const time = this.task.ended_ms ? this.now?.time : null;
    this.split.hidden = !time;
    const signature = JSON.stringify(time);
    if (!time || this.split.signature === signature) return;
    this.split.signature = signature;
    const bar = this.el("div", "act-time");
    const parts = [["model", time.model], ["steps", time.steps], ["you", time.you], ["rest", time.rest]];
    for (const [name, ms] of parts) {
      if (!ms) continue;
      const piece = this.el("i", "of-" + name);
      piece.style.flexGrow = String(ms);
      bar.append(piece);
    }
    const words = this.el("div", "act-time-words");
    for (const [name, ms] of parts.slice(0, 3)) {
      if (!ms) continue;
      const part = this.el("span");
      part.append(this.el("i", "of-" + name), document.createTextNode(`${name[0].toUpperCase()}${name.slice(1)} ${clock(ms)}`));
      words.append(part);
    }
    this.split.replaceChildren(bar, words);
  }

  paintPlan() {
    const plan = this.now?.plan;
    this.plan.hidden = !plan?.total || this.archived;
    const signature = JSON.stringify(plan || null);
    if (this.plan.hidden || this.plan.signature === signature) return;
    this.plan.signature = signature;
    const track = this.el("span", "act-track");
    const share = (n) => `${Math.round(n * 100)}%`;
    if (plan.total > 12) {
      const piece = this.el("i", "whole");
      piece.style.setProperty("--done", share(plan.done / plan.total));
      track.append(piece);
    } else {
      for (let i = 0; i < plan.total; i++) track.append(this.el("i", i < plan.done ? "done" : i === plan.done && plan.current ? "now" : ""));
    }
    const words = this.el("span", "act-plan-words");
    words.append(this.el("span", "tabular", `${plan.done} of ${plan.total}`));
    if (plan.current) words.append(document.createTextNode(" · " + plan.current));
    this.fit(words, words.textContent);
    this.plan.replaceChildren(this.el("span", "act-plan-name", "Plan"), track, words, this.icon("down", "small"));
    this.plan.setAttribute("aria-label", `Plan: ${words.textContent}`);
  }

  // Times go on in the page, once a second, and only while something runs.
  tick() {
    clearTimeout(this.timer);
    if (!this.body || this.failure || this.lost()) return;
    // A background job's time goes on after its task.
    if (!this.running() && !this.box.querySelector("[data-since]")) return;
    const now = Date.now(), elapsed = now - this.task.started_ms;
    if (this.since) this.set(this.time, clock(now - this.since));
    for (const node of this.box.querySelectorAll("[data-since]")) this.set(node, sofar(elapsed - Number(node.dataset.since)));
    if (!this.live.hidden) this.paintLive();
    const [tone, words] = this.aside();
    if (words && !this.second.hidden) {
      this.second.className = "act-line " + tone;
      this.set(this.second, words);
    }
    this.timer = setTimeout(() => this.tick(), 1000 - (Math.max(0, elapsed) % 1000) + 4);
  }

  // ---------------------------------------------------------------- find and what is listed

  paintTools() {
    const failure = this.lastFailure();
    this.failed.hidden = !failure || this.finding;
    this.chosen.hidden = this.finding;
    const name = this.filter === "steps" ? "Summary" : "Everything";
    if (this.chosen.name !== name) {
      this.chosen.name = name;
      this.chosen.replaceChildren(document.createTextNode(name), this.icon("down", "tiny"));
      this.chosen.setAttribute("aria-label", `Listed: ${name}`);
    }
    this.wipe.hidden = !this.query;
    this.hint.hidden = Boolean(this.query);
    const count = this.list.length;
    const at = this.finding ? this.list.findIndex((row) => row.key === this.match) : -1;
    const matched = !this.finding ? "" : at >= 0 ? `${at + 1} of ${count.toLocaleString()}` : this.plural(count, "match", "matches");
    this.set(this.matched, matched);
    this.matched.hidden = !matched;
  }

  setFilter(filter) {
    this.filter = filter;
    this.limit = DRAWN;
    this.top = "";
    this.paint(true);
    if (this.following) this.scrollTo(this.scroller.scrollHeight);
    this.look();
  }

  filterMenu() {
    const seq = this.task?.seq;
    const choose = (filter) => () => this.setFilter(filter);
    this.openMenu({
      anchor: this.chosen,
      entries: [
        { title: "Summary", sub: "What the agent did", tick: this.filter === "steps", run: choose("steps") },
        { title: "Everything", sub: "All events for this prompt", tick: this.filter === "all", run: choose("all") },
        ...this.archived ? [] : [
          { title: "Chapters", run: () => this.selectPage("chapters") },
          ...(seq ? [{ title: "Export this task", run: () => this.control("export_task", { task_seq: seq }) }] : []),
          { title: "Background commands", run: () => this.send({type: "work", view: "jobs"}) },
        ],
      ],
    });
  }

  search(query) {
    this.nextReader = null;
    if (query.trim()) this.tasksFolded = false;
    if (!this.place && query.trim())
      this.place = { following: this.following, top: this.scroller.scrollTop, opened: this.opened, first: this.top, limit: this.limit };
    this.query = query;
    this.match = "";
    if (!query.trim()) {
      this.endFind(true);
      return;
    }
    if (this.following) this.stop();
    this.opened = "";
    this.limit = DRAWN;
    this.top = "";
    this.eye = null;
    this.paint(true);
    // The newest match is the likeliest.
    this.scrollTo(this.scroller.scrollHeight);
    this.look();
    this.paintPill();
  }

  endFind(typing = false) {
    const { place } = this;
    this.query = this.match = "";
    if (!typing) this.field.value = "";
    this.place = null;
    if (place) {
      this.opened = this.byKey.has(place.opened) ? place.opened : "";
      this.following = place.following;
      this.top = place.first;
      this.limit = place.limit;
    }
    this.eye = null;
    this.paint(true);
    if (place && !place.following) this.scrollTo(place.top);
    this.look();
    this.paintPill();
  }

  // Enter and the arrows go through the matches, round their ends.
  nextMatch(direction) {
    if (!this.finding || !this.list.length) return;
    const at = this.list.findIndex((row) => row.key === this.match);
    const next = at < 0 ? (direction < 0 ? this.list.length - 1 : 0) : (at + direction + this.list.length) % this.list.length;
    this.match = this.current = this.list[next].key;
    this.include(next);
    this.paint(true);
    this.nodes.get(this.match)?.scrollIntoView({ block: "nearest" });
    this.put = this.scroller.scrollTop;
    this.look();
  }

  fieldKey(event) {
    if (event.isComposing) return;
    const steps = { Enter: event.shiftKey ? -1 : 1, ArrowDown: 1, ArrowUp: -1 }[event.key];
    if (event.key === "Escape") this.back(event);
    else if (steps) {
      event.preventDefault();
      event.stopPropagation();
      if (this.finding) this.nextMatch(steps);
      else if (event.key === "ArrowDown") this.focusRow(this.current || this.list.at(-1)?.key);
    }
  }

  goToFailure() {
    const row = this.lastFailure();
    if (!row) return;
    if (!this.finding && this.filter === "steps" && !this.list.includes(row) && this.home(row.key) === row.key) this.filter = "all";
    this.show(this.finding ? row.key : this.home(row.key));
  }

  // Open a row and put it in view, drawn or not.
  show(key) {
    this.nextReader = null;
    const row = this.byKey.get(key);
    if (row) this.tasksFolded = false;
    if (row && this.task?.followups?.length) {
      const part = this.task.followups.filter(([index]) => index <= row.index).length;
      this.promptPart = part === this.task.followups.length ? null : part;
    }
    this.stop();
    if (this.opened !== key) this.leaveRow();
    this.opened = this.current = key;
    this.relist();
    this.include(this.list.findIndex((row) => row.key === key));
    this.paint(true);
    this.focusRow(key, true);
  }

  // ---------------------------------------------------------------- the rows

  // Draw as far back as the listed row at ``index``.
  include(index) {
    if (index < 0) return;
    const start = Math.max(0, this.list.length - this.limit);
    if (index >= start) return;
    this.limit += Math.ceil((start - index) / DRAWN) * DRAWN;
    this.top = "";
  }

  drawn() {
    let start = Math.max(0, this.list.length - this.limit);
    if (this.still() && this.top) {
      // What is drawn while the person reads stays drawn.
      const at = this.list.findIndex((row) => row.key === this.top);
      if (at >= 0) start = Math.min(start, at);
    }
    return start;
  }

  // The time column is as wide as its widest time, not a whole character wider for each
  // colon, so the times start on the panel's text line (--at stays the stand-in until then).
  measureTimes(widest) {
    const pattern = widest.replace(/\d/g, "0");
    if (pattern === this.timePattern) return;
    const probe = this.scroller.appendChild(this.el("span", "act-at act-at-probe", pattern));
    const width = probe.getBoundingClientRect().width;
    probe.remove();
    if (!width) return; // not laid out yet: measured on the next paint
    this.timePattern = pattern;
    this.scroller.style.setProperty("--at-w", `${width}px`);
  }

  paintRows(all) {
    const start = this.drawn();
    this.top = this.list[start]?.key || "";
    this.earlier.hidden = !start;
    if (start) this.set(this.earlier, `Earlier steps (${start.toLocaleString()})`);
    if (this.opened && !this.list.some((row) => row.key === this.opened)) this.moveOpened();
    const widest = clock(Math.max(this.running() ? Date.now() - this.task.started_ms : 0, this.rows.findLast(Boolean)?.at || 0));
    this.scroller.style.setProperty("--at", String(Math.max(4, widest.length)));
    this.measureTimes(widest);
    const rows = start ? this.list.slice(start) : this.list;
    const active = document.activeElement, inside = this.box.contains(active);
    const kept = new Set(rows.map((row) => row.key));
    for (const [key, item] of this.nodes) {
      if (kept.has(key)) continue;
      item.remove();
      this.nodes.delete(key);
    }
    let node = this.box.firstElementChild;
    for (const row of rows) {
      let item = this.nodes.get(row.key);
      if (!item) this.nodes.set(row.key, (item = this.newRow(row.key)));
      if (all || item.row !== row || item.was || this.opened === row.key || row.running) this.paintRow(item, row);
      if (item === node) node = node.nextElementSibling;
      else this.box.insertBefore(item, node);
    }
    if (!kept.has(this.current)) this.current = rows.at(-1)?.key || "";
    for (const row of this.box.querySelectorAll('.act-row[tabindex="0"]')) if (row.parentNode.dataset.key !== this.current) row.tabIndex = -1;
    const current = this.nodes.get(this.current)?.firstElementChild;
    if (current) current.tabIndex = 0;
    if (inside && !this.box.contains(document.activeElement)) {
      if (!this.writeOn(active)) (active.isConnected ? active : current)?.focus({ preventScroll: true });
    }
    if (this.finding && this.match) for (const [key, item] of this.nodes) item.classList.toggle("match", key === this.match);
    this.none.hidden = this.list.length > 0 || Boolean(this.liveNow());
    this.set(this.none, this.finding ? "No matching steps" : "No steps yet");
    this.halt.hidden = !this.halted;
  }

  // The opened row is folded now, such as an answered question into its step: the step
  // takes its place, with a note that is being written.
  moveOpened() {
    const key = this.home(this.opened);
    const there = this.list.some((row) => row.key === key) ? key : "";
    const { note } = this;
    if (note && there) {
      this.notes.delete(this.opened);
      this.notes.set(there, note);
      note.key = there;
    }
    if (this.current === this.opened && there) this.current = there;
    this.opened = there;
  }

  // Another row opens, or none. What was written about this one stays, for when it opens again.
  leaveRow() {
    if (!this.note?.text.trim()) this.notes.delete(this.opened);
    this.preview = this.output = this.stopping = null;
  }

  newRow(key) {
    const item = this.el("div", "act-item");
    item.setAttribute("role", "listitem");
    item.dataset.key = key;
    const row = this.el("button", "act-row");
    row.tabIndex = -1;
    const at = this.el("span", "act-at"), mark = this.el("span", "act-icon"), what = this.el("span", "act-what"), end = this.el("span", "act-end");
    row.append(at, mark, what, end);
    row.addEventListener("click", () => this.toggle(item.dataset.key));
    item.append(row);
    Object.assign(item, { at, mark, what, end });
    return item;
  }

  liveRow() {
    const item = this.el("div", "act-item live");
    const row = this.el("div", "act-row");
    const at = this.el("span", "act-at"), what = this.el("span", "act-what"), end = this.el("span", "act-end"), time = this.el("span", "act-took");
    end.append(this.dots(), time);
    const mark = this.el("span", "act-icon");
    mark.append(this.el("i", "act-point"));
    row.append(at, mark, what, end);
    item.append(row);
    Object.assign(item, { at, what, time });
    return item;
  }

  dots() {
    const dots = this.el("span", "act-dots");
    dots.append(this.el("i"), this.el("i"), this.el("i"));
    return dots;
  }

  paintLive() {
    const now = this.liveNow();
    this.live.hidden = !now;
    if (!now) return;
    const spent = Date.now() - this.task.started_ms - now.at;
    this.set(this.live.at, clock(now.at));
    this.set(this.live.what, now.text);
    this.set(this.live.time, spent >= 1000 ? sofar(spent) : "");
  }

  part(node, signature, build) {
    if (node.signature === signature) return;
    node.signature = signature;
    node.replaceChildren(...build());
  }

  paintRow(item, row) {
    item.row = row;
    const open = this.opened === row.key;
    item.was = open;
    const grouped = !this.finding && this.filter === "steps" && Boolean(row.parent);
    item.className = "act-item" + (grouped ? " child" : "") + (open ? " open" : "") + (row.key === this.match ? " match" : "")
      + (this.asks(row) ? " asks" : "");
    const button = item.firstElementChild;
    button.setAttribute("aria-expanded", String(open));
    this.set(item.at, clock(row.at));
    const name = this.iconOf(row);
    this.part(item.mark, name, () => [name === "point" ? this.el("i", "act-point") : this.icon(name, "small")]);
    const said = this.sentence(row, grouped);
    this.part(item.what, JSON.stringify(said), () => this.words(said));
    const outcome = this.outcome(row);
    this.part(item.end, JSON.stringify(outcome), () => outcome.map((each) => this.outcomePart(each)));
    if (open) this.paintDetail(item, row);
    else item.querySelector(".act-detail")?.remove();
  }

  // A question that waits for the person now.
  asks(row) {
    return row.role === "approval" && Boolean(row.running) && !this.lost();
  }

  iconOf(row) {
    if (row.role === "approval") return "question";
    if (row.role === "job") return "command";
    if (row.mark === "retry") return "refresh";
    if (row.text === "Restored files" || row.text === "Rewound conversation") return "undo";
    if (row.role === "event" && row.mark === "failed") return "warning";
    if (row.role === "model" || (row.role === "event" && row.kind === "think")) return "point";
    if (row.kind === "you") return row.role === "event" ? "point" : "question";
    return ICONS[row.tool] || (row.kind === "read" ? "read" : row.kind === "edit" ? "edit" : "tool");
  }

  // A row's sentence in parts: words, then a path (its folder gives way first) or a command.
  sentence(row, grouped) {
    let text = WORDS[row.text] || row.text;
    if (grouped) text = text.replace(/^Subagent · /, "");
    if (this.asks(row)) text = text.replace(/^Approval(?: · | requested)?/, "Waiting for you · ").replace(/ · $/, "");
    if (row.command && (row.role === "call" || row.role === "job"))
      return { before: text.startsWith("Did not run") ? "Did not run " : "", code: row.command };
    const target = row.target;
    if (target && (row.kind === "read" || row.kind === "edit") && !/^web_/.test(row.tool || "") && text.endsWith(target)) {
      const slash = target.replace(/\/+$/, "").lastIndexOf("/") + 1;
      return { before: text.slice(0, -target.length), dir: target.slice(0, slash), name: target.slice(slash) };
    }
    return { text };
  }

  words({ text, before, dir, name, code }) {
    const parts = [];
    if (text) parts.push(this.el("span", "act-text", text));
    if (before) parts.push(this.el("span", "act-verb", before));
    if (code) parts.push(this.el("span", "act-code", code));
    if (dir) {
      const folder = this.el("span", "act-dir");
      folder.append(this.el("bdi", "", dir));
      parts.push(folder);
    }
    if (name) parts.push(this.el("span", "act-name", name));
    return parts;
  }

  // What came of it: [tone, words] pairs; a running step's last one is the moment it began.
  outcome(row) {
    const right = row.right || "", result = [];
    if (row.running && this.lost()) return [["", row.role === "approval" ? "not answered" : "outcome unknown"]];
    if (row.running) {
      if (waits(row) || row.role === "approval" || (row.role === "job" && right !== "running"))
        result.push(["", row.role === "approval" ? "" : right]);
      else if (row.role === "job") result.push(["", "running"]);
      else result.push(["dots", ""]);
      const timedApproval = row.role === "approval" && this.now?.level === "needs_you" &&
        this.now.since_ms === this.task.started_ms + began(row);
      if (!waits(row) && row !== this.timedStep && !timedApproval) result.push(["since", began(row)]);
      return result.filter(([tone, words]) => tone || words);
    }
    const counts = /^(?:\+(\d+))?\s?(?:−(\d+))?$/.exec(right);
    const duration = /^(?:(?:<1|\d+) ms|\d+s|\d+(?::\d\d)+)$/.test(right);
    if (right && counts) {
      if (counts[1]) result.push(["plus", "+" + counts[1]]);
      if (counts[2]) result.push(["minus", "−" + counts[2]]);
    } else if (row.mark === "failed") result.push(["bad", duration || !right ? "failed" : right]);
    else if (row.mark === "passed" && row.role === "call" && this.failedBefore(row)) result.push(["good", "passed"]);
    else if (right && !duration && !(row.mark === "passed" && row.role === "call")) result.push(["", WORDS[row.text] ? "" : right]);
    const ms = took(row);
    if (ms >= 500 && row.kind !== "edit") result.push(["took", lasted(ms)]);
    return result.filter(([, words]) => words);
  }

  outcomePart([tone, words]) {
    if (tone === "dots") return this.dots();
    if (tone === "since") {
      const time = this.el("span", "act-took", sofar(Date.now() - this.task.started_ms - words));
      time.dataset.since = String(words);
      return time;
    }
    return this.el("span", tone === "took" ? "act-took" : tone === "plus" || tone === "minus" ? tone : "act-" + (tone || "said"), words);
  }

  // Whether the same command's run before this one failed.
  failedBefore(row) {
    let before = null;
    for (const run of this.runs.get(row.command) || [])
      if (run.index < row.index && run.tool === row.tool && !run.running && (!before || run.index > before.index)) before = run;
    return before?.mark === "failed";
  }

  // ---------------------------------------------------------------- an opened row

  toggle(key) {
    this.nextReader = null;
    this.current = key;
    if (this.opened === key) this.close();
    else {
      this.stop();
      this.leaveRow();
      this.opened = key;
      this.eye = null;
      this.paint();
      this.uncover(key);
    }
  }

  close() {
    this.leaveRow();
    this.opened = "";
    this.paint();
    if (this.atEnd()) this.follow();
  }

  // An opened row at the list's end shows what it opened, above the pill.
  uncover(key) {
    const item = this.nodes.get(key), box = this.scroller;
    if (!item) return;
    const over = item.getBoundingClientRect().bottom + ROOM + 8 - box.getBoundingClientRect().bottom;
    const room = item.getBoundingClientRect().top - box.getBoundingClientRect().top;
    if (over > 0) this.scrollTo(box.scrollTop + Math.min(over, room));
    this.look();
    this.paintPill();
  }

  // The rows that Steps folded into this one, with the model's request before it.
  folds(row) {
    if (this.finding || this.filter !== "steps" || !["call", "job", "approval"].includes(row.role)) return [];
    const parts = this.mates(row).filter(other => {
      if (other === row || other.role === "helper") return false;
      if (other.role === "approval") return this.receiptTarget(other) === row;
      if (other.role === "hook") return this.hookTarget(other) === row;
      if (other.role === "call" && other.tool === "background") return this.jobFor(other) === row;
      return !this.isStep(other);
    });
    const call = row.role === "call" ? row : this.stepOf(row);
    for (let i = (call || row).index - 1; i >= 0 && this.rows[i]; i--) {
      const other = this.rows[i];
      if (other.role !== "model" || other.running) continue;
      if (other.text.startsWith("Model requested ")) parts.unshift(other);
      break;
    }
    return parts;
  }

  phases(row) {
    const label = (part, name) => {
      if (part.role === "model") return { "Request sent": "Model request sent", "First response text": "First model text", "Response received": "Model response received" }[name] || name;
      if (part.role === "hook") return `${part.text} · ${name.toLowerCase()}`;
      return part.role === "approval" && name === "Requested" ? "Approval requested" : name;
    };
    const all = [];
    for (const part of [...this.folds(row), row]) {
      for (const [name, at] of part.phases || []) all.push([at, label(part, name)]);
      if (!part.phases?.length) all.push([part.at, part === row ? "Recorded" : part.text]);
    }
    return all.map((each, index) => [...each, index]).sort((a, b) => a[0] - b[0] || a[2] - b[2]);
  }

  details(row) {
    const lines = [];
    for (const part of [row, ...this.folds(row)]) {
      const words = (part.detail || []).filter((line) => !/^Took /.test(line) || !took(part));
      if (part === row) lines.push(...words);
      else if (part.role === "model") lines.push(words.length ? "Model request · " + words.join(" · ") : "");
      else if (part.role === "approval") lines.push(...words.filter((line) => line.startsWith("Waited ")).map((line) => line + " for your answer"));
      else lines.push(...words);
    }
    return [...new Set(lines.filter(Boolean))];
  }

  paintDetail(item, row) {
    let box = item.querySelector(".act-detail");
    if (!box) {
      box = this.el("div", "act-detail");
      for (const name of ["links", "ask", "note", "phases", "lines", "excerpt", "output"]) box.append((box[name] = this.el("div", "act-" + name)));
      item.append(box);
    }
    const links = this.actions(row);
    this.part(box.links, JSON.stringify(links.map(([name, label]) => [name, label])), () =>
      links.map(([name, label]) => {
        const link = this.el("button", "link-button", label);
        link.dataset.act = name;
        link.addEventListener("click", () => this.act(name, item.row));
        return link;
      }));
    const asking = this.stopping === row.key && links.some(([name]) => name === "stop" || name === "stop-task");
    this.part(box.ask, String(asking), () => (asking ? this.askStop(item) : []));
    this.paintNote(box.note, row.key);
    const phases = this.phases(row);
    this.part(box.phases, JSON.stringify(phases), () =>
      phases.flatMap(([at, label]) => [this.el("span", "act-exact", `${clock(at)}.${String(Math.floor(at) % 1000).padStart(3, "0")}`), this.el("span", "", label)]));
    const lines = this.details(row);
    this.part(box.lines, JSON.stringify(lines), () => lines.map((line) => this.el("div", "", line)));
    this.paintExcerpt(box.excerpt, row);
    this.paintOutput(box.output, row);
    for (const part of box.children) part.hidden = !part.childElementCount;
  }

  paintExcerpt(box, row) {
    const failed = row.mark === "failed" && row.result && !row.job;
    if (failed && !this.reconnecting && this.opened === row.key &&
        (this.preview?.key !== row.key || this.preview.result !== row.result)) {
      this.preview = { key: row.key, result: row.result };
      this.control("output", { result: row.result, preview: true });
    }
    const excerpt = failed && this.preview?.result === row.result && this.preview.key === row.key &&
      this.output?.key !== row.key ? this.preview : null;
    this.part(box, JSON.stringify(excerpt), () => excerpt?.text ? [
      this.el("div", "", excerpt.truncated ? "Output excerpt · truncated" : "Output excerpt"),
      this.el("pre", "", excerpt.text),
    ] : []);
  }

  // Use the session's exact path. A Git row for the same name may hold other edits.
  sessionChange(row) {
    if (this.reconnecting || !row.target || !["edit", "write"].includes(row.tool)
        || row.running || !row.result || (row.mark && row.mark !== "passed")
        || !row.phases?.some(([phase]) => phase === "Finished")) return;
    const matches = this.app.work.changes.filter((file) => file.path === row.target);
    if (matches.length === 1) return matches[0];
  }

  refreshChangeLink() {
    const item = this.nodes.get(this.opened);
    if (item && ["edit", "write"].includes(item.row.tool)) this.paintDetail(item, item.row);
  }

  // What can be done about a row: [name, label], as they apply.
  actions(row) {
    const result = [];
    if (this.sessionChange(row)) result.push(["change", "View in Changes"]);
    const entry = this.entryOf(row);
    if (entry) result.push(["show", entry.kind === "approval" && entry.state === "open" ? "Review request" : "Show in conversation"]);
    else if ((row.job || row.mark !== "failed") && (row.launch ?? row.result)) {
      const open = this.output?.key === row.key;
      result.push(["output", row.job ? (open ? "Hide launch details" : "Launch details")
        : (open ? "Hide its output" : "Read its output")]);
    }
    if (this.reconnecting) return result;
    if (!this.archived && this.running() && this.now?.can_control && row.role !== "job") {
      result.push(["note", row.parent ? "Note to the main agent" : "Note about this step"]);
      if (!row.parent && (row.running || row.text === "Task started" || row.index === this.count - 1)) {
        if (this.now.hold?.state === "held") result.push(["step", "Run one step"], ["resume", "Resume task"]);
        else if (!this.now.holding && this.now.hold?.state !== "stepping") result.push(["hold", "Hold before next step"]);
        result.push(["stop-task", "Stop task"]);
      }
    }
    if (!this.archived && row.role === "job" && row.running && row.right !== "stopping" && !this.closed) result.push(["stop", "Stop job"]);
    if (!this.archived && row.role === "job" && row.job) result.push(["jobs", "Command output"]);
    return result;
  }

  act(name, row) {
    if (name === "show") this.reveal(this.entryOf(row));
    else if (name === "change") {
      const file = this.sessionChange(row);
      if (!file) return this.refreshChangeLink();
      this.openChange(file.key);
    } else if (name === "jobs") this.send({type: "work", view: "jobs", job: row.job});
    else if (name === "note") this.writeNote(row);
    else if (["hold", "resume", "step"].includes(name)) this.steer(name);
    else if (name === "stop" || name === "stop-task") {
      this.stopping = row.key;
      this.paint(true);
      this.nodes.get(row.key)?.querySelector("[data-act=keep]")?.focus({ preventScroll: true });
    } else if (this.output?.key === row.key) {
      this.output = null;
      this.paint(true);
    } else this.read(row, false);
  }

  read(row, next) {
    const result = row.launch ?? row.result;
    this.output = next ? { ...this.output, loading: true } : { key: row.key, result, text: "", more: false, note: "", loading: true };
    this.control("output", { result, next });
    this.paint(true);
  }

  paintOutput(box, row) {
    const output = this.output?.key === row.key ? this.output : null;
    this.part(box, JSON.stringify(output), () => {
      if (!output) return [];
      const parts = [];
      if (output.text) parts.push(this.outputBox(output.text, "", (this.memory ||= {}), "activity" + output.result));
      if (output.loading) parts.push(this.el("p", "work-note", "Reading…"));
      else if (output.note) parts.push(this.el("p", "work-note", output.note));
      else if (!output.text) parts.push(this.el("p", "work-note", "No output was recorded."));
      if (output.more && !output.loading) {
        const more = this.el("button", "link-button", "Next page of the output");
        more.addEventListener("click", () => this.read(row, true));
        parts.push(more);
      }
      return parts;
    });
  }

  askStop(item) {
    const ask = (name, label, run) => {
      const button = this.el("button", "link-button", label);
      button.dataset.act = name;
      button.addEventListener("click", run);
      return button;
    };
    const done = () => {
      this.stopping = null;
      this.paint(true);
      item.firstElementChild.focus({ preventScroll: true });
    };
    const job = item.row.role === "job";
    const taskSeq = this.task.seq;
    return [
      this.el("span", "", job ? "Stop this job?" : "Stop this task?"),
      ask("keep", "Keep it running", done),
      ask("stop-now", "Stop", () => {
        const row = item.row;
        if (job) this.control("stop_job", { job: row.job, call: row.calls?.[0] || "" });
        else this.control("stop_task", { task_seq: taskSeq, confirmed: true });
        done();
      }),
    ];
  }

  // ---------------------------------------------------------------- a note

  writeNote(row) {
    this.stop();
    if (this.opened !== row.key) this.leaveRow();
    this.opened = this.current = row.key;
    if (!this.note) this.notes.set(row.key, { key: row.key, text: "", sent: false });
    this.paint(true);
    this.nodes.get(row.key)?.querySelector(".act-note input")?.focus({ preventScroll: true });
    this.uncover(row.key);
  }

  paintNote(box, key) {
    const note = this.notes.get(key);
    const field = box.querySelector("input");
    if (!note) {
      const inside = box.contains(document.activeElement);
      box.replaceChildren();
      if (inside) box.closest(".act-item")?.firstElementChild.focus({ preventScroll: true });
      return;
    }
    if (field?.written !== note) {
      const input = this.el("input");
      input.written = note;
      input.type = "text";
      input.maxLength = 4000;
      input.placeholder = "Note to the agent";
      input.setAttribute("aria-label", "Note to the agent about this step");
      input.value = note.text;
      input.addEventListener("input", () => (note.text = input.value));
      input.addEventListener("keydown", (event) => {
        event.stopPropagation();
        if (event.isComposing) return;
        if (event.key === "Enter") {
          event.preventDefault();
          this.sendNote(note);
        } else if (event.key === "Escape") {
          event.preventDefault();
          this.dropNote(note);
        }
      });
      box.replaceChildren(input, this.el("span", "act-note-keys"));
    }
    const over = note.sent ? "Sending…" : this.overFor(note);
    this.part(box.lastElementChild, over, () => {
      const drops = [this.keycap("Esc"), document.createTextNode(note.sent ? "closes" : "drops")];
      return over ? [document.createTextNode(over), ...drops] : [this.keycap("⏎"), document.createTextNode("sends"), ...drops];
    });
  }

  // Why a note cannot be sent any more.
  overFor(note) {
    if (this.reconnecting) return "Refreshing activity…";
    if (!note.key.startsWith(`task:${this.task?.seq}:`)) return "Its task has ended.";
    if (!this.running()) return "This task has ended.";
    return this.byKey.has(note.key) ? "" : "This step is gone.";
  }

  // A note whose row went, with its task or without, stays in view by itself.
  paintAdrift() {
    if (!this.notes.has(this.adrift) || this.byKey.has(this.adrift)) {
      const notes = [...this.notes.values()];
      this.adrift = notes.find((note) => note.text.trim() && !note.sent && !this.byKey.has(note.key))?.key || "";
    }
    this.paintNote(this.alone, this.adrift);
    this.alone.hidden = !this.adrift;
  }

  // The field of the note that was being written has the focus again, where it was.
  writeOn(before) {
    const field = before.written && [...this.body.querySelectorAll(".act-note input")].find((input) => input.written === before.written);
    field?.focus({ preventScroll: true });
    field?.setSelectionRange(before.selectionStart, before.selectionEnd);
    return Boolean(field);
  }

  sendNote(note) {
    const text = note.text.trim(), over = this.overFor(note), row = this.byKey.get(note.key);
    if (!text || note.sent) return;
    if (over) {
      this.say({ ok: false, words: over + " Esc drops the note." });
      return;
    }
    const right = /^(?:(?:<1|\d+) ms|\d+s|\d+(?::\d\d)+|running)$/.test(row.right || "") ? "" : row.right || "";
    const what = row.command ? "Ran " + row.command : row.text;
    const about = `${clock(row.at)}, ${what}${right ? " " + right : ""}`;
    note.sent = { id: ++this.nextNote, text };
    this.control("note", { note_id: note.sent.id, task_seq: this.task.seq, about: [...about].slice(0, 390).join(""), text });
    this.paint(true);
  }

  dropNote(note) {
    this.notes.delete(note.key);
    this.paint(true);
    if (!this.focusRow(note.key)) this.handOn();
  }

  // ---------------------------------------------------------------- follow

  atEnd() {
    const { scrollTop, clientHeight, scrollHeight } = this.scroller;
    return scrollTop + clientHeight >= scrollHeight - (this.following ? 0 : ROOM) - 4;
  }

  makeRoom() {
    this.parts.frame.classList.toggle("reading", !this.following);
  }

  // The person reads: the rows under their eye stay where they are.
  stop() {
    if (!this.following) return;
    this.following = false;
    this.seen = this.list.slice(-8).map((row) => row.key);
    this.makeRoom();
    this.look();
  }

  follow() {
    this.following = true;
    this.limit = DRAWN;
    this.eye = null;
    this.paint();
    this.paintPill();
  }

  goToLatest() {
    if (this.query) this.endFind();
    this.leaveRow();
    this.opened = this.current = "";
    this.over = false;
    this.follow();
    if (document.activeElement === document.body || document.activeElement === this.pill) this.focusComposer();
  }

  // While the pointer moves over the rows, and a moment after, none moves away from under
  // it. One that only rests there does not keep the list from following.
  aim(over) {
    clearTimeout(this.restTimer);
    if (over) this.restTimer = setTimeout(() => this.aim(false), RESTS);
    if (this.over === over) return;
    this.over = over;
    if (!this.following) return;
    if (over) this.look();
    else this.follow();
  }

  // Whether the rows in view stay where they are.
  still() {
    return !this.following || this.over;
  }

  // The rows in view, the one with the focus or the opened one first: what must not move.
  look() {
    if (!this.scroller || !this.still()) return (this.eye = null);
    const frame = this.scroller.getBoundingClientRect();
    const inView = [];
    // Locate the first visible row without measuring every earlier step on each scroll.
    const rows = this.box.children;
    let start = 0, end = rows.length, above = null;
    while (start < end) {
      const mid = Math.floor((start + end) / 2);
      const rect = rows[mid].firstElementChild.getBoundingClientRect();
      if (rect.bottom <= frame.top) {
        above = [rows[mid], rect.top];
        start = mid + 1;
      } else end = mid;
    }
    for (let index = start; index < rows.length; index++) {
      const item = rows[index];
      const rect = item.firstElementChild.getBoundingClientRect();
      if (rect.top >= frame.bottom || inView.length > 40) break;
      inView.push([item, rect.top]);
    }
    // Only an opened row's details are in view: its row, above them, is what stays.
    if (!inView.length && above) inView.push(above);
    const first = (key) => inView.findIndex(([item]) => item.dataset.key === key);
    const focused = document.activeElement?.closest?.(".act-item")?.dataset.key;
    const at = first(focused) >= 0 ? first(focused) : first(this.opened);
    if (at > 0) inView.unshift(...inView.splice(at, 1));
    this.eye = inView;
  }

  // Change what is drawn with the rows in view kept where they are, or the end in view.
  steady(change) {
    const box = this.scroller;
    if (!box) return;
    if (this.still() && !this.eye) this.look();
    const eye = this.eye || [];
    this.painting = true;
    change();
    this.painting = false;
    if (!this.still()) {
      this.scrollTo(box.scrollHeight);
      return;
    }
    const anchor = eye.find(([item]) => item.isConnected && this.nodes.get(item.dataset.key) === item);
    if (!anchor) return;
    const drift = anchor[0].firstElementChild.getBoundingClientRect().top - anchor[1];
    if (Math.abs(drift) > 0.05) this.scrollTo(box.scrollTop + drift);
  }

  // A scroll of the page's own; every other one is the person's.
  scrollTo(top) {
    this.scroller.scrollTop = top;
    this.put = this.scroller.scrollTop;
  }

  wheeled(event) {
    if (event.deltaY >= 0 || this.scroller.scrollTop <= 0) return;
    this.stop();
    this.paintPill();
  }

  scrolled() {
    if (Math.abs(this.scroller.scrollTop - this.put) < 1) return;
    this.put = this.scroller.scrollTop;
    if (this.atEnd() && !this.opened && !this.query) {
      if (!this.following) this.follow();
    } else if (this.following && !this.atEnd()) this.stop();
    this.look();
    this.paintPill();
  }

  focused(event) {
    const item = event.target.closest(".act-item");
    if (!item?.dataset.key) return;
    if (event.target.matches(".act-row")) {
      for (const other of this.box.querySelectorAll('.act-row[tabindex="0"]')) other.tabIndex = -1;
      event.target.tabIndex = 0;
      this.current = item.dataset.key;
    }
    this.stop();
    this.paintPill();
  }

  blurred(event) {
    // A focused row that an update takes away blurs while the rows are being drawn.
    if (!this.scroller || this.painting || this.scroller.contains(event.relatedTarget)) return;
    if (!this.following && !this.opened && !this.query && this.atEnd() && !this.unseen()) this.follow();
  }

  unseen() {
    if (this.following) return 0;
    for (let i = this.list.length - 1; i >= 0; i--) if (this.seen.includes(this.list[i].key)) return this.list.length - 1 - i;
    return 0;
  }

  paintPill() {
    if (!this.body || !this.scroller) return;
    const count = this.finding ? 0 : this.unseen();
    const shown = !this.following && !this.finding && Boolean(this.task) && !this.failure && (count > 0 || !this.atEnd());
    this.pill.hidden = !shown;
    if (!shown) return;
    const label = count ? this.plural(count, "new step") : "Latest";
    if (this.pill.label === label) return;
    this.pill.label = label;
    this.pill.replaceChildren(document.createTextNode(label), this.icon("arrow_down", "tiny"));
    this.pill.setAttribute("aria-label", count ? `${label}, go to the latest` : "Go to the latest step");
  }

  showEarlier() {
    this.stop();
    this.look();
    const first = this.box.firstElementChild?.dataset.key;
    const start = this.drawn();
    const drawn = this.list.length - start;
    this.limit = drawn + DRAWN;
    this.top = this.list[Math.max(0, start - DRAWN)]?.key || "";
    this.paint();
    if (document.activeElement === this.earlier || document.activeElement === document.body) this.focusRow(first);
  }

  // ---------------------------------------------------------------- keys

  focusRow(key, centre = false) {
    const row = this.nodes.get(key)?.firstElementChild;
    if (!row) return false;
    row.focus({ preventScroll: true });
    row.parentNode.scrollIntoView({ block: centre ? "center" : "nearest" });
    this.put = this.scroller.scrollTop;
    this.look();
    this.paintPill();
    return true;
  }

  move(to) {
    const keys = [...this.box.children].map((item) => item.dataset.key);
    if (!keys.length) return;
    const at = keys.indexOf(this.current);
    const item = this.box.firstElementChild;
    const stride = item.querySelector(".act-row").offsetHeight + parseFloat(getComputedStyle(item).paddingBottom);
    const visible = Math.max(1, Math.floor(this.scroller.clientHeight / stride) - 1);
    const next = { up: at - 1, down: at + 1, pageup: at - visible, pagedown: at + visible, home: 0, end: keys.length - 1 }[to];
    if (next < 0 && at <= 0 && !this.earlier.hidden) {
      this.earlier.focus({ preventScroll: true });
      this.scrollTo(0);
      return;
    }
    const key = keys[Math.max(0, Math.min(keys.length - 1, next))];
    this.focusRow(key);
    if (to !== "end" || this.opened || this.query) return;
    this.over = false;
    this.follow();
  }

  // Escape goes back one thing at a time, and never stops the task from here.
  back(event) {
    event.preventDefault();
    event.stopPropagation();
    if (this.page === "prompt") this.selectPage("");
    else if (this.page) {
      this.selectPage("");
      this.nav.querySelector("[data-page=steps]")?.focus();
    } else if (this.archived && !this.query && !this.opened) this.readTask();
    else if (this.note) this.dropNote(this.note);
    else if (this.stopping) {
      this.stopping = null;
      this.paint(true);
    } else if (this.query) this.endFind();
    else if (this.opened) {
      const key = this.opened;
      this.close();
      const { following } = this;
      this.focusRow(key);
      if (following) this.follow();
    } else this.leave();
  }

  key(event) {
    if (event.defaultPrevented || event.isComposing || event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === "Escape") {
      this.back(event);
      return;
    }
    if (event.target.closest("input, textarea")) return;
    if (this.page) return;
    const moves = { ArrowUp: "up", ArrowDown: "down", Home: "home", End: "end", PageUp: "pageup", PageDown: "pagedown" };
    const row = this.byKey.get(this.current), name = event.key.toLowerCase();
    const listed = this.scroller.contains(event.target);
    // A key that is held down acts once.
    if (event.repeat && (event.key === "Enter" || (listed && ["h", ".", "m", "!", "/", "e"].includes(name)))) {
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    if (!listed) return;
    this.over = false; // keys go through the list, not the pointer
    const now = this.now;
    if (moves[event.key]) {
      if (event.target === this.earlier && event.key === "ArrowDown") this.focusRow(this.box.firstElementChild?.dataset.key);
      else this.move(moves[event.key]);
    } else if (event.key === "/") {
      this.field.focus();
      this.field.select();
    } else if (event.key === "!") this.goToFailure();
    else if (name === "e" && !this.finding) this.setFilter(this.filter === "steps" ? "all" : "steps");
    else if (name === "h" && this.running()) {
      if (now?.hold?.state === "held" || now?.holding) this.steer("resume");
      else if (now?.can_control) this.steer("hold");
    } else if (event.key === "." && this.running() && now?.hold?.state === "held") this.steer("step");
    else if (name === "m" && row && this.actions(row).some(([name]) => name === "note")) this.writeNote(row);
    else return;
    event.preventDefault();
    event.stopPropagation();
  }

  // A cut sentence shows whole, and a time says when that was on the clock.
  explain(event) {
    const item = event.target.closest?.(".act-item");
    if (!item?.row) return;
    if (event.target === item.at) this.tip(item.at, new Date(this.task.started_ms + item.row.at).toLocaleTimeString());
    const cut = [...item.what.children].some((part) => part.scrollWidth > part.clientWidth + 1);
    if (cut && !item.was) item.what.dataset.tip = item.what.textContent;
    else delete item.what.dataset.tip;
  }
}
