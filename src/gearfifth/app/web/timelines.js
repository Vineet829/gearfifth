// The desktop timeline inspector. A checkpoint ID is immutable; opening a file,
// choosing a baseline or writing a task keeps the exact ID the person selected.
const PAGE_SIZE = 40;
const SVG = "http://www.w3.org/2000/svg";
const statuses = {
  running: "Running",
  held: "Paused",
  holding: "Pausing",
  waiting: "Needs input",
  stopping: "Stopping",
  idle: "Idle",
  completed: "Completed",
  stopped: "Stopped",
  failed: "Failed",
  approval: "Needs input",
  starting: "Starting",
  open: "Open",
  saved: "Saved",
  current: "Current",
  parked: "Parked",
  closed: "Closed",
};
const fileStatus = {
  added: "Added",
  deleted: "Deleted",
  modified: "Modified",
  "type changed": "Type changed",
  "mode changed": "Mode changed",
};

function readable(value) {
  // Preserve valid Unicode and expose filename controls, bidi overrides and raw bytes.
  return String(value ?? "").replace(/[\p{Cc}\p{Cf}\p{Cs}]/gu, (c) => {
    if (c === "\t") return "\\t";
    if (c === "\n") return "\\n";
    if (c === "\r") return "\\r";
    const n = c.codePointAt(0);
    if (n >= 0xdc80 && n <= 0xdcff) return "\\x" + (n - 0xdc00).toString(16);
    return n <= 255 ? "\\x" + n.toString(16).padStart(2, "0") : "\\u" + n.toString(16).padStart(4, "0");
  });
}

function color(id, lanes) {
  if (lanes.has(id)) return "tl-color-" + (lanes.get(id) % 6);
  let hash = 0;
  for (const c of id || "") hash = (hash * 31 + c.codePointAt(0)) >>> 0;
  return "tl-color-" + (hash % 6);
}

function graphLabel(node) {
  const full = String(node.label || "Checkpoint");
  const header = full.search(/\s+(?:diff --git a\/|---\s+\S+\s+\+\+\+\s+\S+)/);
  return readable(header > 0 ? full.slice(0, header).trimEnd() : full);
}

function sameTaskTitle(task, title) {
  if (!title) return false;
  const preview = task.trim().replace(/\s+/gu, " ");
  return preview === title || (title.endsWith("…") && preview.startsWith(title.slice(0, -1)));
}

function filename(path) {
  return readable(path.replaceAll("\\", "\\\\"));
}

function svgNode(tag, attributes) {
  const n = document.createElementNS(SVG, tag);
  for (const [name, value] of Object.entries(attributes)) n.setAttribute(name, String(value));
  return n;
}

// Children always precede their actual parents, even when two clocks disagree.
// Give non-overlapping branch ranges the same lane, keeping Main in the first.
function layoutGraph(nodes) {
  const byId = new Map(nodes.map((n) => [n.id, n])),
    depth = new Map();
  for (const n of nodes) {
    if (depth.has(n.id)) continue;
    const chain = [],
      seen = new Set();
    let cursor = n;
    while (cursor && !depth.has(cursor.id) && !seen.has(cursor.id)) {
      chain.push(cursor);
      seen.add(cursor.id);
      cursor = byId.get(cursor.parent);
    }
    let d = cursor && depth.has(cursor.id) ? depth.get(cursor.id) + 1 : 0;
    while (chain.length) depth.set(chain.pop().id, d++);
  }
  const order = [...nodes].sort(
    (a, b) => depth.get(b.id) - depth.get(a.id) || b.ts_ms - a.ts_ms || b.seq - a.seq || a.id.localeCompare(b.id)
  );
  const position = new Map(order.map((n, i) => [n.id, i])),
    spans = new Map(),
    children = new Map();
  const root = order.find((n) => !n.parent) || null;
  for (const [i, n] of order.entries()) {
    if (byId.has(n.parent)) {
      if (!children.has(n.parent)) children.set(n.parent, []);
      children.get(n.parent).push(n);
    }
    const end = position.get(n.parent) ?? i;
    if (!spans.has(n.session)) spans.set(n.session, [i, end]);
    else spans.get(n.session)[1] = Math.max(spans.get(n.session)[1], i, end);
  }
  const lane = new Map(),
    last = [];
  if (root) lane.set(root.session, 0);
  for (const [session, [begin, end]] of spans) {
    if (lane.has(session)) continue;
    let k = 1;
    while (last[k] >= begin) k++;
    lane.set(session, k);
    last[k] = end;
  }
  return { byId, order, position, root, lane, children, count: Math.max(1, last.length) };
}

function graphInk(model, offset, rows, selected, h) {
  const count = Math.min(model.count, 6);
  const anchor = model.lane.get(model.byId.get(selected)?.session) || 0;
  const firstLane = Math.max(0, Math.min(anchor - count + 1, model.count - count));
  // The dots stand as far from the frame's edge as from the titles, which start 6 past the
  // drawing (their padding in app.css): SIDE on each side of the lanes, 12 between lanes.
  const SIDE = 18;
  const width = 2 * SIDE + 12 * (count - 1) - 6;
  const lane = (s) => (model.lane.get(s) || 0) - firstLane;
  const x = (s) => SIDE + 12 * lane(s);
  const outside = (s) => lane(s) < 0 || lane(s) >= count;
  const y = (i) => h * (i - offset + 0.5);
  const height = h * rows.length;
  const svg = svgNode("svg", {
    class: "tl-tracks",
    width,
    height,
    viewBox: `0 0 ${width} ${height}`,
    "aria-hidden": true,
  });
  const tracks = new Map();
  function stroke(session, path) {
    const style = color(session, model.lane);
    if (!tracks.has(style)) tracks.set(style, new Set());
    tracks.get(style).add(path);
  }
  for (const [i, child] of model.order.entries()) {
    const parent = model.byId.get(child.parent);
    if (!parent) continue;
    const to = model.position.get(parent.id);
    if (i >= offset + rows.length || to < offset) continue;
    const cx = x(child.session),
      px = x(parent.session),
      cy = y(i),
      py = Math.min(height, y(to));
    if (outside(child.session) && outside(parent.session) && lane(child.session) < 0 === lane(parent.session) < 0) continue;
    if (cx === px) stroke(child.session, `M${cx} ${Math.max(0, cy)}V${py}`);
    else {
      if (cy >= 0) stroke(child.session, `M${cx} ${cy}C${cx} ${cy + 16} ${px} ${cy + 6} ${px} ${cy + 23}`);
      if (cy + 23 < py) stroke(parent.session, `M${px} ${Math.max(0, cy + 23)}V${py}`);
    }
  }
  for (const [style, paths] of tracks)
    svg.append(
      svgNode("path", {
        class: style,
        d: [...paths].join(" "),
        fill: "none",
        stroke: "currentColor",
        "stroke-width": 1.6,
      })
    );
  rows.forEach((n, i) => {
    if (outside(n.session)) return;
    const cx = x(n.session);
    svg.append(
      svgNode("circle", {
        class: color(n.session, model.lane),
        cx,
        cy: y(i + offset),
        r: n.id === selected ? 4.5 : 3.3,
        stroke: "currentColor",
        "stroke-width": 2,
        fill: n.id === selected ? "currentColor" : "var(--plane)",
      })
    );
  });
  return svg;
}

export class TimelinePanel {
  constructor({ el, icon, send, answerButton, copyButton, fit }) {
    Object.assign(this, { el, icon, send, answerButton, copyButton, fit });
    this.scope = "";
    this.body = null;
    this.signature = "";
    this.gates = new Map();
    this.reset();
    document.addEventListener("selectionchange", () => {
      if (this.delayed && !this.selecting()) {
        this.delayed = false;
        this.paint();
      }
    });
    document.addEventListener("visibilitychange", () => this.reportSeen());
  }

  reset() {
    this.hideApproval();
    this.mode = "graph";
    this.checkpoint = null;
    this.findQuery = null;
    this.branch = null;
    this.page = 0;
    this.form = null;
    this.submission = null;
    this.comparison = null;
    this.step = null;
    this.groupedSteps = false;
    this.stopTarget = null;
    this.drafts = new Map();
    this.graphKey = "";
    this.showAll = false;
    this.receiptKey = "";
    this.navigationSerial = null;
    this.signature = "";
    this.wantedBranch = null;
    this.wantedPoint = null;
    this.acceptedCard = null;
    this.awaitingConfirmation = null;
    this.stepFork = null;
    this.stepNotice = "";
  }

  detach() {
    if (this.body) this.link = null;
    this.hideApproval();
    this.body = null;
    this.signature = "";
    this.delayed = false;
  }

  message(action, fields = {}) {
    if (this.scope) this.send({ type: "timeline", action, source_session: this.scope, ...fields });
  }

  update(body, data, session, controls, failure) {
    const scope = data.current || session || "";
    if (scope !== this.scope) {
      if (this.link?.source !== scope) this.link = null;
      this.scope = scope;
      this.reset();
    }
    if (this.body !== body) {
      this.body = body;
      this.signature = "";
    }
    this.data = data;
    this.controls = controls || {};
    this.failure = failure || "";
    const nodes = data.nodes || [],
      heads = data.heads || [];
    this.heads = new Map(heads.map((h) => [h.session, h]));
    const graphKey = JSON.stringify([scope, this.showAll, nodes.length, nodes[0]?.id, heads.map((h) => [h.session, h.node])]);
    if (this.graphKey !== graphKey) {
      this.hasActivity = nodes.some((n) => n.activity_only);
      const visible = this.showAll || !this.hasActivity ? nodes : nodes
        .filter((n) => !n.activity_only)
        .map((n) => ({ ...n, parent: n.summary_parent ?? n.parent }));
      this.model = layoutGraph(visible);
      this.graphKey = graphKey;
    }
    const current = this.heads.get(scope);
    if (this.wantedBranch && this.heads.has(this.wantedBranch)) {
      this.branch = this.wantedBranch;
      this.wantedBranch = null;
    }
    if (this.wantedPoint && this.model.byId.has(this.wantedPoint)) {
      this.checkpoint = this.wantedPoint;
      this.wantedPoint = null;
    }
    if (!this.wantedPoint && !this.model.byId.has(this.checkpoint))
      this.checkpoint = current?.node || this.model.order[0]?.id || null;
    if (!this.wantedBranch && !this.heads.has(this.branch))
      this.branch = current?.session || heads[0]?.session || null;
    const receipt = data.receipt;
    const receiptKey = JSON.stringify(receipt || null);
    if (receipt && receiptKey !== this.receiptKey) this.received(receipt);
    this.receiptKey = receiptKey;
    const navigation = data.navigation;
    if (
      navigation?.serial !== undefined &&
      navigation.serial !== this.navigationSerial &&
      ["branches", "review"].includes(navigation.view) &&
      typeof navigation.branch === "string"
    ) {
      this.navigationSerial = navigation.serial;
      this.wantedBranch = this.branch = navigation.branch;
      this.mode = navigation.view;
      this.stopTarget = null;
      this.link = null;
    }
    this.followStep(data);
    if (this.acceptedCard !== null && this.mode === "review") {
      const approval = data.review?.branch === this.branch ? data.review.approval : null;
      const head = this.heads.get(this.branch);
      const waiting =
        this.awaitingConfirmation === this.branch &&
        head &&
        !["completed", "failed", "stopped"].includes(head.run_state);
      if (!approval && !waiting && head?.can_review !== true) {
        this.acceptedCard = null;
        this.awaitingConfirmation = null;
        this.mode = "branches";
      } else if (approval && approval.card_id !== this.acceptedCard) {
        this.acceptedCard = null;
        this.awaitingConfirmation = null;
      }
    }
    this.paint();
  }

  fromStep(seq, source, direction) {
    if (!source || !Number.isInteger(seq) || !["before", "after"].includes(direction)) return;
    if (direction === "before" && this.stepFork) return;
    if (this.link?.source === source && this.link.seq === seq && this.link.direction === direction) return;
    this.stepNotice = "";
    this.link = { source, seq, direction, previous: this.data?.step_checkpoint?.serial, refreshing: false };
    this.send({ type: "timeline", action: "step_checkpoint", source_session: source, result_seq: seq });
  }

  followStep(data) {
    const request = this.link,
      linked = data.step_checkpoint;
    if (!request || request.source !== this.scope || !linked || linked.result_seq !== request.seq) return;
    if (linked.source_session && linked.source_session !== request.source) return;
    if (linked.serial !== undefined && linked.serial === request.previous) return;
    const id = linked[request.direction];
    this.mode = "graph";
    if (!id) {
      this.stepNotice = "No saved checkpoint " + request.direction + " this step.";
      this.link = null;
      return;
    }
    if (!this.showAll && data.nodes?.some((n) => n.id === id && n.activity_only)) {
      this.setDetail(true);
      return;
    }
    if (!this.model.byId.has(id)) {
      if (!request.refreshing) {
        request.refreshing = true;
        this.send({ type: "work_refresh" });
      }
      return;
    }
    this.link = null;
    this.checkpoint = id;
    if (request.direction === "before") {
      if (data.busy) {
        this.stepNotice =
          "A timeline action is still running. Choose Fork before this step again when it finishes.";
        return;
      }
      this.stepFork = { source: this.scope, point: id };
      this.message("fork", { checkpoint: id, switch: false });
    }
  }

  received(r) {
    if (r.action === "fork" && this.stepFork?.source === this.scope && r.checkpoint === this.stepFork.point) {
      const { point } = this.stepFork;
      this.stepFork = null;
      if (r.ok !== false && r.branch && this.mode === "graph" && this.checkpoint === point) {
        this.mode = "branches";
        this.wantedBranch = this.branch = r.branch;
      }
    }
    if (r.action === "review" && r.accepted && this.mode === "review" && r.branch === this.branch) {
      this.acceptedCard = this.observed?.id ?? this.data.review?.approval?.card_id ?? -1;
      this.awaitingConfirmation = r.awaiting_confirmation ? this.branch : null;
      for (const button of this.observed?.answers.querySelectorAll("button") || []) button.disabled = true;
    }
    const sent = this.submission;
    if (sent && r.action === sent.action && (r.action === "start" ? r.checkpoint : r.branch) === sent.target) {
      this.submission = null;
      if (r.ok !== false && !r.error && this.drafts.get(sent.key) === sent.text) {
        this.drafts.delete(sent.key);
        if (this.form?.key === sent.key) {
          this.form = null;
          if (this.mode === "task") {
            const child = r.branch || r.session || r.child;
            this.mode = "branches";
            if (typeof child === "string") this.wantedBranch = this.branch = child;
          }
        }
      }
    }
    if (
      r.ok !== false &&
      r.action === "save" &&
      typeof (r.checkpoint || r.node) === "string" &&
      this.mode === "graph" &&
      this.saveSelection === this.checkpoint
    ) {
      this.wantedPoint = this.checkpoint = r.checkpoint || r.node;
    }
  }

  selecting() {
    const selection = window.getSelection();
    return Boolean(this.body && selection && !selection.isCollapsed && this.body.contains(selection.anchorNode));
  }

  title(text, h = "h3") {
    return this.el(h, "tl-title", text);
  }
  note(text) {
    return this.el("p", "tl-note", readable(text));
  }

  branchName(session, beside = "") {
    const head = this.heads.get(session);
    const name = readable(head?.display_name || head?.title || head?.name || session);
    if (beside && (beside === name || beside === readable(head?.title))) return readable(head?.name || name);
    return name;
  }

  checkpointContext(point, session = point.session) {
    const name = this.branchName(session);
    const reference = name + " #" + point.seq;
    const label = graphLabel(point);
    return label === name || label === readable(this.heads.get(session)?.title)
      ? reference
      : reference + " · " + label;
  }

  button(label, action, click, style = "plain", disabled = false) {
    const b = this.el("button", "btn " + style, label);
    b.type = "button";
    b.dataset.timelineAction = action;
    b.disabled = disabled;
    b.addEventListener("click", (e) => {
      if (!b.disabled && !this.selecting()) click(e);
    });
    return b;
  }

  navigate(mode, focus) {
    if (this.mode === "review" && mode !== "review") {
      this.hideApproval();
      this.awaitingConfirmation = null;
      this.acceptedCard = null;
    }
    this.link = null;
    this.stepNotice = "";
    this.mode = mode;
    this.stopTarget = null;
    this.signature = "";
    if (this.body?.parentElement) this.body.parentElement.scrollTop = 0;
    this.paint(true);
    if (focus) {
      this.focus(focus);
      document.activeElement?.scrollIntoView({ block: "nearest" });
    }
  }

  focus(key) {
    const n =
      key === "task"
        ? this.body?.querySelector("textarea")
        : [...(this.body?.querySelectorAll("[data-timeline-key]") || [])].find(
            (r) => r.dataset.timelineKey === key
          ) ||
          [...(this.body?.querySelectorAll("[data-timeline-action]") || [])].find(
            (r) => r.dataset.timelineAction === key
          );
    n?.focus({ preventScroll: true });
    return Boolean(n);
  }

  focusEntry() {
    if (this.mode === "task") return this.focus("task");
    if (this.mode === "branches") return this.focus("branches");
    if (this.mode === "graph") return this.focus("checkpoints");
    return this.focus("back");
  }

  paint(force = false) {
    if (!this.body || !this.data) return;
    const data = this.data;
    const review = data.review?.branch === this.branch ? data.review.approval : null;
    // Keep a visible decision control and an unsent textarea intact across polls.
    const local = [
      this.mode,
      this.checkpoint,
      this.findQuery,
      this.branch,
      this.page,
      this.form?.key,
      this.stopTarget,
      this.step,
      this.stepNotice,
      this.awaitingConfirmation,
      this.comparison && [
        this.comparison.before.id,
        this.comparison.after.id,
        this.comparison.path,
        this.comparison.filePage,
      ],
    ];
    let content;
    if (this.mode === "review" && review) content = [review.card_id];
    else if (this.mode === "task") content = [Boolean(this.submission), data.busy, data.pending, data.notice, this.failure];
    else if (this.mode === "compare") content = [data.comparison, data.pending, data.notice, data.issue, this.failure];
    else if (this.mode === "steps") content = [data.steps, data.pending, data.notice];
    else
      content = [
        this.graphKey,
        data.heads,
        data.scope_blocked,
        data.issue,
        data.pending,
        data.notice,
        data.busy,
        this.controls.busy,
        this.failure,
      ];
    const signature = JSON.stringify([local, content]);
    if (!force && signature === this.signature) return;
    if (!force && this.mode === "graph" && this.body.querySelector("[data-timeline-find][data-composing]"))
      return;
    if (!force && this.selecting() && this.mode !== "review") {
      this.delayed = true;
      return;
    }
    this.signature = signature;
    const old = this.body.contains(document.activeElement) ? document.activeElement : null;
    const key = old?.dataset.timelineKey || old?.dataset.timelineAction;
    const cursor = old?.matches("textarea, [data-timeline-find]") && [old.selectionStart, old.selectionEnd];
    const scroll = this.body.parentElement?.scrollTop || 0;
    const scrollBox = this.body.querySelector(".tl-graph, .tl-branches, .tl-files");
    const listScroll = scrollBox?.scrollTop || 0;
    const oldPage = scrollBox?.dataset.page;
    const choosingChild = old?.matches("[data-child-checkpoint]");
    const oldSelected = scrollBox?.querySelector('[aria-selected="true"]');
    const followed =
      oldSelected &&
      oldSelected.offsetTop >= listScroll &&
      oldSelected.offsetTop + oldSelected.offsetHeight <= listScroll + scrollBox.clientHeight;
    if (this.observed) this.hideApproval();
    this.body.replaceChildren();
    const nav = this.el("div", "tl-nav");
    let view = this.mode;
    if (view === "task") view = this.form.origin;
    if (view === "compare") view = this.comparison.origin;
    for (const [id, label] of [
      ["graph", "Checkpoints"],
      ["branches", "Branches"],
    ]) {
      const active =
        id === "graph" ? ["graph", "steps"].includes(view) : ["branches", "review"].includes(view);
      const b = this.button(label, id === "graph" ? "checkpoints" : id, () =>
        this.navigate(id, id === "graph" ? "checkpoints" : id)
      );
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
      nav.append(b);
    }
    this.body.append(nav);
    const current = this.heads.get(this.scope);
    if (current || this.mode === "graph") {
      const heading = this.el("div", "tl-heading");
      if (current) {
        const canVisit = this.mode === "graph" && !data.scope_blocked &&
          current.node !== this.checkpoint && this.model.byId.has(current.node);
        const line = canVisit
          ? this.button("", "working-checkpoint", () => {
              const head = this.heads.get(current.session);
              if (this.scope === current.session && this.model.byId.has(head?.node)) this.selectPoint(head.node);
            })
          : this.el("div");
        line.className = canVisit ? "tl-current tl-current-link" : "tl-current";
        if (canVisit) {
          line.title = "Show latest checkpoint on " + this.branchName(current.session);
          line.setAttribute("aria-label", line.title);
        }
        line.dataset.timelineWorking = current.session;
        const label = this.el("span", "", "Working on ");
        label.append(this.el("strong", "", this.branchName(current.session)));
        line.append(this.icon("timeline", "small"), label);
        heading.append(line);
      }
      if (this.mode === "graph") {
        if (this.model.order.length && !data.scope_blocked) {
          const find = this.button("Find", "find", () => this.openFind());
          find.setAttribute("aria-label", "Find checkpoint");
          find.setAttribute("aria-expanded", String(this.findQuery !== null));
          if (this.hasActivity && this.findQuery === null) {
            heading.append(this.button(this.showAll ? "Summary" : "Show all", "detail", () => {
              this.setDetail(!this.showAll);
              this.focus("detail");
            }));
          }
          heading.append(find);
        }
        const save = this.button(
          "Save checkpoint",
          "save",
          () => {
            this.saveSelection = this.checkpoint;
            this.message("save");
          },
          "plain",
          Boolean(data.scope_blocked || data.busy || !this.scope)
        );
        if (current) {
          save.title = "Save checkpoint on " + this.branchName(current.session);
          save.setAttribute("aria-label", save.title);
        }
        heading.append(save);
      }
      this.body.append(heading);
    }
    if (this.mode === "task" && this.form) this.paintTask();
    else if (this.mode === "branches") this.paintBranches();
    else if (this.mode === "compare" && this.comparison) this.paintComparison();
    else if (this.mode === "steps") this.paintSteps();
    else if (this.mode === "review") this.paintApproval(review);
    else this.paintGraph();
    const note = this.stepNotice || data.notice || data.issue || this.failure;
    if (note) {
      const status = this.note(note);
      status.setAttribute("role", "status");
      this.body.append(status);
    }
    if (this.body.parentElement) this.body.parentElement.scrollTop = scroll;
    const newBox = this.body.querySelector(".tl-graph, .tl-branches, .tl-files");
    if (newBox && newBox.className === scrollBox?.className && oldPage === newBox.dataset.page)
      newBox.scrollTop = listScroll;
    const selected = newBox?.querySelector('[aria-selected="true"]');
    if (
      selected &&
      (followed ||
        oldSelected?.dataset.timelineKey !== selected.dataset.timelineKey ||
        oldPage !== newBox.dataset.page)
    ) {
      const y = selected.offsetTop;
      if (y < newBox.scrollTop || y + selected.offsetHeight > newBox.scrollTop + newBox.clientHeight) {
        newBox.scrollTop = Math.max(0, y - (newBox.clientHeight - selected.offsetHeight) / 2);
      }
    }
    if (choosingChild && !force && oldSelected?.dataset.checkpoint === this.checkpoint) {
      const picker = this.body.querySelector("[data-child-checkpoint]");
      if (picker) picker.closest("details").open = true;
    }
    if (cursor && this.focus(key)) {
      document.activeElement.setSelectionRange(...cursor);
    } else if (old && !force && (!key || !this.focus(key))) {
      if (this.mode === "branches") this.focus("branch-" + this.branch) || this.focus("branches");
      else if (this.mode === "graph") this.focus("point-" + this.checkpoint) || this.focus("checkpoints");
      else this.focus("back");
    }
  }

  paintGraph() {
    const { data, model } = this;
    if (data.scope_blocked) {
      if (!data.issue) this.body.append(this.note("Choose the project folder to save its files."));
      this.body.append(this.button("Open project folder…", "folder", () => this.send({ type: "choose_folder" })));
      return;
    }
    if (
      model.order.length <= 1 &&
      this.heads.size <= 1 &&
      (model.order.length || (data.current && !data.pending && !data.issue && !this.failure))
    ) {
      this.body.append(this.note("A checkpoint saves your files and conversation."));
    }
    if (!model.order.length) {
      this.body.append(
        this.note(data.pending || data.busy ? "Loading checkpoints…" : "No saved checkpoints yet.")
      );
      return;
    }
    if (this.findQuery !== null) this.paintFind();
    const index = model.position.get(this.checkpoint) || 0;
    const total = model.order.length,
      pageCount = Math.ceil(total / PAGE_SIZE);
    const first = (page) => Math.floor((page * total) / pageCount);
    this.page = Math.ceil(((index + 1) * pageCount) / total) - 1;
    const offset = first(this.page),
      end = first(this.page + 1);
    const rows = model.order.slice(offset, end);
    const list = this.el("div", "tl-graph");
    list.dataset.page = String(this.page);
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-label", "Saved checkpoints");
    list.title = "Left arrow for parent, right arrow for child checkpoints";
    const scale = Number(getComputedStyle(document.documentElement).getPropertyValue("--scale")) || 1;
    const rowHeight = Math.max(42, Math.ceil(42 * scale));
    list.style.setProperty("--tl-row-height", rowHeight + "px");
    const ink = graphInk(model, offset, rows, this.checkpoint, rowHeight);
    list.style.setProperty("--tl-gutter", ink.getAttribute("width") + "px");
    list.append(ink);
    const tips = new Map();
    for (const head of this.heads.values()) {
      if (!tips.has(head.node)) tips.set(head.node, []);
      tips.get(head.node).push(head.session);
    }
    for (const n of rows) {
      const b = this.el("button", "tl-checkpoint"),
        selected = n.id === this.checkpoint;
      b.dataset.checkpoint = n.id;
      b.dataset.timelineKey = "point-" + n.id;
      b.setAttribute("role", "option");
      b.setAttribute("aria-keyshortcuts", "ArrowLeft ArrowRight");
      b.setAttribute("aria-selected", String(selected));
      b.tabIndex = selected ? 0 : -1;
      const label = graphLabel(n);
      const caption = this.fit(this.el("span", "tl-row-title", label), label);
      // The caption supplies its own full-text tooltip. Suppress the inherited list hint here.
      caption.title = "";
      const owners = tips.get(n.id) || [n.session];
      const names = owners.map((id) => this.branchName(id, label));
      const meta = this.el("span", "tl-meta", "#" + n.seq + " · " + names.join(" · "));
      meta.title = meta.textContent;
      b.append(caption, meta);
      b.addEventListener("click", () => {
        if (!this.selecting()) this.selectPoint(n.id);
      });
      list.append(b);
    }
    this.body.append(list);
    this.pages(this.page, total, (p) => this.selectPoint(model.order[first(p)].id), offset, end);
    const n = model.byId.get(this.checkpoint);
    if (!n) return;
    const section = this.el("section", "tl-inspector");
    const selected = this.el("div", "tl-context");
    selected.dataset.timelineSelected = n.id;
    selected.append(
      this.el("span", "tl-meta", "Selected checkpoint"),
      this.title(graphLabel(n), "h4"),
      this.el("span", "tl-meta", this.branchName(n.session, graphLabel(n)) + " #" + n.seq)
    );
    section.append(selected);
    const parent = model.byId.get(n.parent);
    if (parent) {
      const link = this.button("Parent · " + this.checkpointContext(parent), "parent", () =>
        this.selectPoint(parent.id)
      );
      link.className = "link-button tl-parent";
      section.append(link);
    }
    const actions = this.el("div", "tl-actions");
    actions.append(
      this.button(
        "Start agent here",
        "start",
        () => this.editTask("start", n.id, "From " + this.checkpointContext(n)),
        "primary"
      ),
      this.button("Checkpoint activity", "steps", () => {
        this.step = n.id;
        this.groupedSteps = !this.showAll && Boolean(n.summary_parent);
        this.navigate("steps", "back");
        this.message("steps", { checkpoint: n.id, ...(this.groupedSteps ? { grouped: true } : {}) });
      })
    );
    if (parent)
      actions.append(this.button("Changes since parent", "parent-changes", () => this.compare(parent, n)));
    section.append(actions);
    const more = this.el("details", "tl-more");
    more.append(this.el("summary", "", "More checkpoint actions"));
    const extra = this.el("div", "tl-actions");
    extra.append(
      this.button(
        "Create branch",
        "fork",
        () => this.message("fork", { checkpoint: n.id, switch: false }),
        "plain",
        Boolean(data.busy)
      ),
      this.button(
        "Create & switch",
        "rewind",
        () => this.message("fork", { checkpoint: n.id, switch: true }),
        "plain",
        Boolean(data.busy || this.controls.busy)
      )
    );
    const children = model.children.get(n.id) || [];
    if (children.length === 1) {
      extra.append(this.button("Go to child", "child", () => this.selectPoint(children[0].id)));
    } else if (children.length > 1) {
      const label = this.el("label", "tl-baseline", "Child checkpoints");
      const picker = this.el("select");
      picker.dataset.childCheckpoint = "";
      picker.dataset.timelineKey = "child-picker";
      const prompt = this.el("option", "", "Choose a checkpoint");
      prompt.value = "";
      picker.append(prompt);
      // A graph can have thousands of children. Only build its options when used.
      const populate = () => {
        if (picker.options.length > 1) return;
        for (const child of children) {
          const option = this.el("option", "", this.checkpointContext(child));
          option.value = child.id;
          picker.append(option);
        }
      };
      picker.addEventListener("focus", populate, { once: true });
      picker.addEventListener("pointerdown", populate, { once: true });
      picker.addEventListener("change", () => {
        if (this.model.byId.get(picker.value)?.parent === this.checkpoint) this.selectPoint(picker.value);
      });
      label.append(picker);
      extra.append(label);
    }
    more.append(extra, this.note("Opening a new branch switches you to a copy of this checkpoint."));
    section.append(more);
    this.body.append(section);
  }

  pages(page, total, go, offset = page * PAGE_SIZE, end = Math.min((page + 1) * PAGE_SIZE, total)) {
    if (total <= PAGE_SIZE) return;
    const bar = this.el("div", "tl-pager");
    bar.append(
      this.button("Previous", "previous", () => go(page - 1), "plain", page === 0),
      this.el("span", "tl-meta", `${offset + 1}–${end} of ${total}`),
      this.button("Next", "next", () => go(page + 1), "plain", (page + 1) * PAGE_SIZE >= total)
    );
    this.body.append(bar);
  }

  setDetail(all) {
    if (!all) {
      const point = this.model.byId.get(this.checkpoint);
      if (point?.activity_only) this.checkpoint = point.summary_parent ?? point.parent;
    }
    this.showAll = all;
    this.update(this.body, this.data, this.scope, this.controls, this.failure);
  }

  openFind() {
    if (this.hasActivity && !this.showAll) this.setDetail(true);
    if (this.findQuery === null) {
      this.findQuery = "";
      this.paint(true);
    }
    this.focus("find-field");
  }

  checkpointMatches() {
    const fold = (text) => text.normalize("NFC").toUpperCase();
    const query = fold(this.findQuery.trim());
    if (!query) return [];
    if (/^#\d+$/.test(query)) {
      const seq = query.slice(1).replace(/^0+(?=\d)/, "");
      return this.model.order.filter((n) => String(n.seq) === seq);
    }
    const owners = new Set(), tips = new Set();
    for (const h of this.heads.values()) {
      if ([h.name, h.title, h.display_name].some((s) => s && fold(readable(s)).includes(query))) {
        owners.add(h.session);
        tips.add(h.node);
      }
    }
    return this.model.order.filter((n) =>
      owners.has(n.session) || tips.has(n.id) || fold(graphLabel(n)).includes(query)
    );
  }

  paintFind() {
    const field = this.el("input");
    field.type = "search";
    field.dataset.timelineFind = "";
    field.dataset.timelineKey = "find-field";
    field.setAttribute("aria-label", "Find checkpoint by title, branch, or #number");
    field.placeholder = "Title, branch, or #number";
    field.value = this.findQuery;
    const label = this.el("label", "search");
    label.append(this.icon("search", "small"), field);
    const bar = this.el("div", "tl-find");
    const controls = this.el("div", "tl-actions");
    const count = this.el("span", "tl-meta");
    count.setAttribute("role", "status");
    let matches = this.checkpointMatches();
    const move = (dir, focus) => {
      if (!matches.length) return;
      const selected = this.model.position.get(this.checkpoint);
      const next = dir > 0
        ? matches.find((n) => this.model.position.get(n.id) > selected) || matches[0]
        : matches.findLast((n) => this.model.position.get(n.id) < selected) || matches.at(-1);
      this.selectPoint(next.id, focus);
    };
    const prev = this.button("Previous", "find-previous", () => move(-1, "find-previous"));
    const next = this.button("Next", "find-next", () => move(1, "find-next"));
    prev.setAttribute("aria-label", "Previous matching checkpoint");
    next.setAttribute("aria-label", "Next matching checkpoint");
    const close = this.button("Close", "find-close", () => this.back());
    close.setAttribute("aria-label", "Close checkpoint search");
    const showCount = () => {
      const i = matches.findIndex((n) => n.id === this.checkpoint);
      count.textContent = !this.findQuery.trim() ? ""
        : !matches.length ? "No matches"
        : i >= 0 ? `${i + 1} of ${matches.length}`
        : `${matches.length} ${matches.length === 1 ? "match" : "matches"}`;
      prev.disabled = next.disabled = matches.length === 0 || (i >= 0 && matches.length === 1);
    };
    const search = () => {
      this.findQuery = field.value;
      matches = this.checkpointMatches();
      if (matches.length && !matches.some((n) => n.id === this.checkpoint))
        this.selectPoint(matches[0].id, "find-field");
      else showCount();
    };
    field.addEventListener("input", (e) => {
      if (!e.isComposing) search();
    });
    field.addEventListener("compositionstart", () => { field.dataset.composing = ""; });
    field.addEventListener("compositionend", () => {
      delete field.dataset.composing;
      search();
      this.paint();
    });
    field.addEventListener("keydown", (e) => {
      if (e.isComposing || e.key !== "Enter" || e.ctrlKey || e.altKey || e.metaKey) return;
      e.preventDefault();
      e.stopPropagation();
      move(e.shiftKey ? -1 : 1, "find-field");
    });
    showCount();
    controls.append(count, prev, next, close);
    bar.append(label, controls);
    this.body.append(bar);
  }

  selectPoint(id, focus = "point-" + id) {
    this.checkpoint = id;
    this.wantedPoint = null;
    this.saveSelection = null;
    this.link = null;
    this.stepNotice = "";
    this.paint(true);
    this.focus(focus);
  }

  paintBranches() {
    const list = this.el("div", "tl-branches");
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-label", "Timeline branches");
    for (const h of this.heads.values()) {
      const selected = this.branch === h.session,
        row = this.el("button", "tl-branch");
      row.dataset.branch = h.session;
      row.dataset.timelineKey = "branch-" + h.session;
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", String(selected));
      row.tabIndex = selected ? 0 : -1;
      const state =
        h.run_state === "approval"
          ? "approval"
          : h.live?.state && h.live.state !== "idle"
            ? h.live.state
            : h.run_state || h.status;
      row.append(
        this.el("span", "tl-dot " + color(h.session, this.model.lane)),
        this.el("span", "tl-row-title", this.branchName(h.session)),
        this.el("span", "tl-meta", statuses[state] || readable(state))
      );
      row.addEventListener("click", () => {
        if (this.selecting()) return;
        this.branch = h.session;
        this.wantedBranch = null;
        this.stopTarget = null;
        this.paint(true);
        this.focus(row.dataset.timelineKey);
      });
      list.append(row);
    }
    this.body.append(list);
    const h = this.heads.get(this.branch);
    if (!h) {
      this.body.append(this.note(this.wantedBranch ? "Loading branch…" : "No saved branches yet."));
      return;
    }
    const name = this.branchName(h.session);
    const node = this.model.byId.get(h.node);
    const start = this.model.byId.get(h.base);
    const main = !h.base && this.model.root?.session === h.session;
    const contextPoint = start || (main ? node : null);
    const section = this.el("section", "tl-inspector");
    section.append(this.title(name, "h4"));
    if (h.run_task && !sameTaskTitle(h.run_task, h.title || name)) section.append(this.note(h.run_task));
    if (contextPoint) {
      const origin = this.el("div", "tl-context");
      if (start) origin.dataset.timelineStartingPoint = start.id;
      else origin.dataset.timelineLatestPoint = contextPoint.id;
      origin.append(
        this.el("span", "tl-meta", start ? "Starting checkpoint" : "Latest checkpoint"),
        this.note(this.checkpointContext(contextPoint))
      );
      section.append(origin);
    }
    const current = h.session === this.scope;
    const live = h.live || {};
    const active = ["starting", "running", "approval"].includes(h.run_state);
    const idle = (!live.state || live.state === "idle") && !active;
    const canOpen = !current && idle && h.status !== "open";
    const canAssign = canOpen && h.can_assign;
    const actions = this.el("div", "tl-actions");
    if (h.can_review)
      actions.append(
        this.button(
          "Review approval",
          "review",
          () => {
            this.navigate("review", "back");
            this.message("review", { branch: h.session });
          },
          "primary"
        )
      );
    if (canAssign) {
      actions.append(this.button("Assign task", "run", () => this.editTask("run", h.session, name), "primary"));
    }
    if (start) {
      actions.append(
        this.button(
          "Try another approach",
          "another-approach",
          () => this.editTask("start", start.id, "From " + this.checkpointContext(start), "another-approach"),
          h.can_review || canAssign ? "plain" : "primary"
        )
      );
    } else if (main && node) {
      actions.append(
        this.button(
          "Start agent here",
          "start",
          () => this.editTask("start", node.id, "From " + this.checkpointContext(node)),
          h.can_review ? "plain" : "primary"
        )
      );
    }
    if (canOpen) {
      actions.append(
        this.button(
          "Open branch",
          "open",
          () => this.message("open", { branch: h.session }),
          "plain",
          Boolean(this.controls.busy || this.data.busy)
        )
      );
    }
    const baseline = start || (main ? this.model.root : null);
    if (node && baseline)
      actions.append(this.button("Compare changes", "compare", () => this.compare(baseline, node, h)));
    if (actions.childElementCount) section.append(actions);
    if (
      !h.can_review &&
      !activeApproval(h) &&
      Number.isInteger(live.task_seq) &&
      live.instance &&
      ["running", "holding", "held"].includes(live.state)
    ) {
      const token = JSON.stringify([h.session, live.task_seq, live.instance]);
      const control = (command) =>
        this.message("control", { branch: h.session, command, task_seq: live.task_seq, instance: live.instance });
      const row = this.el("div", "tl-actions");
      if (this.stopTarget === token) {
        section.append(this.note("Stop task #" + live.task_seq + " on " + name + "?"));
        row.append(
          this.button(
            "Stop this task",
            "confirm-stop",
            () => {
              this.stopTarget = null;
              this.paint(true);
              control("stop");
            },
            "danger"
          ),
          this.button("Cancel", "cancel-stop", () => {
            this.stopTarget = null;
            this.paint(true);
            this.focus("stop");
          })
        );
      } else {
        const ops =
          live.state === "held"
            ? [
                ["step", "Single step"],
                ["resume", "Resume"],
              ]
            : live.state === "holding"
              ? [["resume", "Resume"]]
              : [["hold", "Pause"]];
        for (const [cmd, label] of ops) row.append(this.button(label, cmd, () => control(cmd)));
        row.append(
          this.button("Stop", "stop", () => {
            this.stopTarget = token;
            this.paint(true);
            this.focus("cancel-stop");
          })
        );
      }
      section.append(row);
    }
    if (h.run_detail) section.append(this.el("p", "tl-outcome", readable(h.run_detail)));
    this.body.append(section);
  }

  editTask(action, target, label, trigger = action) {
    const origin = this.mode;
    const branch = origin === "branches" ? this.branch : null;
    const key = JSON.stringify([this.scope, trigger, target, branch]);
    this.form = { action, target, origin, branch, trigger, label, key };
    this.navigate("task", "task");
  }

  paintTask() {
    const f = this.form;
    const approach = f.trigger === "another-approach";
    const label = approach ? "Try another approach" : f.action === "start" ? "New agent" : "Assign task";
    const wrap = this.el("form", "tl-task");
    const context = this.el("div", "tl-context");
    context.append(this.title(label));
    if (approach) context.append(this.note(this.branchName(f.branch)));
    context.append(this.note(f.label));
    wrap.append(context);
    const area = this.el("textarea");
    area.dataset.timelineTask = "";
    area.dataset.timelineKey = "task";
    area.setAttribute("aria-label", label + " task");
    area.placeholder = "Describe the task for this agent…";
    area.value = this.drafts.get(f.key) || "";
    const submit = this.button(
      f.action === "start" ? "Start agent" : "Assign task",
      "submit",
      () => wrap.requestSubmit(),
      "primary"
    );
    const buttons = this.el("div", "tl-actions");
    const ready = () => {
      submit.disabled = !area.value.trim() || Boolean(this.submission || this.data.busy);
    };
    area.addEventListener("input", () => {
      this.drafts.set(f.key, area.value);
      ready();
    });
    area.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        e.stopPropagation();
        if (!e.repeat && !submit.disabled) wrap.requestSubmit();
      }
    });
    wrap.addEventListener("submit", (e) => {
      e.preventDefault();
      if (!area.value.trim() || submit.disabled || this.form !== f) return;
      this.submission = { action: f.action, target: f.target, key: f.key, text: area.value };
      ready();
      this.drafts.set(f.key, area.value);
      this.message(f.action, { [f.action === "start" ? "checkpoint" : "branch"]: f.target, task: area.value });
    });
    buttons.append(
      submit,
      this.button("Cancel", "cancel", () => this.cancelTask())
    );
    wrap.append(area, this.note("Enter to send · Shift+Enter for a new line"), buttons);
    this.body.append(wrap);
    ready();
  }

  cancelTask() {
    const form = this.form;
    if (!form) return;
    if (this.submission?.key !== form.key) this.drafts.delete(form.key);
    this.form = null;
    if (form.branch && this.heads.has(form.branch)) this.branch = form.branch;
    this.navigate(form.origin, form.trigger);
  }

  backButton(label = "Back to branches") {
    return this.button(label, "back", () => this.back());
  }

  paintSteps() {
    const n = this.model.byId.get(this.step);
    this.body.append(
      this.backButton("Back to checkpoint"),
      this.title("Checkpoint activity"),
      this.note(n ? this.checkpointContext(n) : "Saved checkpoint")
    );
    const result = this.data.steps;
    if (result?.node !== this.step || Boolean(result.grouped) !== this.groupedSteps) {
      this.body.append(this.note(this.data.notice || "Loading checkpoint activity…"));
      return;
    }
    if (!result.steps?.length) this.body.append(this.note("No completed steps in this checkpoint."));
    for (const step of result.steps || []) {
      const d = this.el("details", "tl-step"),
        summary = this.el("summary", "", readable(step.text || step.kind));
      if (step.right) summary.append(this.el("span", "tl-meta", readable(step.right)));
      d.append(summary);
      for (const p of step.phases || [])
        d.append(this.note([p.label || p.text || p.title, p.detail].filter(Boolean).join(" · ")));
      for (const v of step.detail || []) d.append(this.note(v));
      this.body.append(d);
    }
  }

  compare(base, tip, head = null) {
    const point = (n, session) => ({
      id: n.id,
      key: session,
      label: this.checkpointContext(n, session),
    });
    const start = {
      id: base.id,
      key: null,
      label: (head ? "Starting checkpoint · " : "Parent checkpoint · ") + this.checkpointContext(base),
    };
    const options = [];
    if (head) {
      options.push(start);
      for (const h of this.heads.values()) {
        const n = this.model.byId.get(h.node);
        if (h.session !== head.session && n) options.push(point(n, h.session));
      }
    }
    this.comparison = {
      origin: head ? "branches" : "graph",
      before: start,
      after: point(tip, head?.session || tip.session),
      options,
      path: null,
      files: null,
      filePage: 0,
      fileIndex: 0,
    };
    this.navigate("compare", "back");
    this.requestComparison();
  }

  requestComparison() {
    const c = this.comparison;
    this.message("compare", {
      before: c.before.id,
      after: c.after.id,
      ...(c.path === null ? {} : { path: c.path }),
    });
  }

  paintComparison() {
    const c = this.comparison,
      result = this.data.comparison;
    const match = result?.before === c.before.id && result?.after === c.after.id;
    if (match && Array.isArray(result.files)) c.files = result.files;
    const checkpoint = c.origin === "graph";
    const listTitle = checkpoint ? "Changes since parent" : "Compare changes";
    const listBack = checkpoint ? "Back to checkpoint" : "Back to branches";
    this.body.append(
      this.backButton(c.path === null ? listBack : "Back to changed files"),
      this.title(c.path === null ? listTitle : "File changes")
    );
    const labels = this.el("dl", "tl-endpoints");
    for (const [k, value] of [
      ["From", c.before.label],
      ["To", c.after.label],
    ])
      labels.append(this.el("dt", "", k), this.el("dd", "", value));
    this.body.append(labels);
    if (c.path === null && c.options.length) {
      const label = this.el("label", "tl-baseline", "Compare with");
      const select = this.el("select");
      select.dataset.timelineBaseline = "";
      select.dataset.timelineKey = "baseline";
      c.options.forEach((p, i) => {
        const o = this.el("option", "", p.label);
        o.value = String(i);
        if (p.key) o.dataset.timelineBranch = p.key;
        else o.dataset.timelineBaselineStart = "";
        o.selected = p === c.before;
        select.append(o);
      });
      select.addEventListener("change", () => {
        c.before = c.options[select.selectedIndex];
        c.files = null;
        c.filePage = 0;
        c.fileIndex = 0;
        this.paint(true);
        this.focus("baseline");
        this.requestComparison();
      });
      label.append(select);
      this.body.append(label);
    }
    if (match && (result.path ?? null) === c.path && result.error) {
      const status = this.note(result.error);
      status.setAttribute("role", "status");
      this.body.append(status);
      return;
    }
    if (c.path === null) {
      if (!c.files) {
        if (!this.data.notice && !this.data.issue && !this.failure) this.body.append(this.note("Loading changes…"));
        return;
      }
      if (match && !result.path && result.notice) this.body.append(this.note(result.notice));
      if (!c.files.length) {
        if (!result?.notice) {
          const empty = checkpoint ? "No file changes since parent." : "No changes between these checkpoints.";
          this.body.append(this.note(empty));
        }
        return;
      }
      const files = this.el("div", "tl-files");
      files.dataset.page = String(c.filePage);
      c.files.slice(c.filePage * PAGE_SIZE, (c.filePage + 1) * PAGE_SIZE).forEach((f, offset) => {
        const i = c.filePage * PAGE_SIZE + offset,
          row = this.el("button", "tl-file");
        row.dataset.timelineFile = String(i);
        row.dataset.timelineKey = "file-" + i;
        row.append(
          this.el("span", "tl-file-status", fileStatus[f.status] || readable(f.status)),
          this.el("span", "tl-path", filename(f.path))
        );
        row.addEventListener("click", () => {
          if (this.selecting()) return;
          c.scroll = this.body.parentElement.scrollTop;
          c.path = f.path;
          c.fileIndex = i;
          this.body.parentElement.scrollTop = 0;
          this.paint(true);
          this.focus("back");
          this.requestComparison();
        });
        files.append(row);
      });
      this.body.append(files);
      this.pages(c.filePage, c.files.length, (page) => {
        c.filePage = page;
        this.paint(true);
        this.focus("file-" + page * PAGE_SIZE);
      });
    } else {
      this.body.append(this.el("div", "tl-path tl-path-title", filename(c.path)));
      if (!match || result.path !== c.path) {
        if (!this.data.notice && !this.data.issue && !this.failure) this.body.append(this.note("Loading file changes…"));
        return;
      }
      if (result.lines?.length) {
        const tools = this.el("div", "tl-actions");
        tools.append(this.copyButton(result.lines.join("\n"), "Copy patch", "Copy patch"));
        const patch = this.el("pre", "tl-patch scroll");
        patch.tabIndex = 0;
        patch.dataset.timelineKey = "patch";
        patch.setAttribute("aria-label", "Unified file changes");
        const hunks = [];
        for (const line of result.lines) {
          const header = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
          const style = header ? "tl-hunk" : line.startsWith("+") ? "tl-add" : line.startsWith("-") ? "tl-del" : "";
          const row = this.el("span", style, readable(line) + "\n");
          patch.append(row);
          if (header) hunks.push({ row, oldLine: header[1], newLine: header[2] });
        }
        if (hunks.length > 1) {
          const jump = this.el("select", "tl-hunk-jump");
          jump.setAttribute("aria-label", "Jump to hunk");
          jump.dataset.timelineKey = "jump-hunk";
          const prompt = this.el("option", "", "Jump to hunk");
          prompt.disabled = true;
          prompt.selected = true;
          jump.append(prompt);
          hunks.forEach(({ oldLine, newLine }, i) => {
            jump.append(this.el("option", "", `${i + 1} · −${oldLine} +${newLine}`));
          });
          jump.addEventListener("change", () => {
            const hunk = hunks[jump.selectedIndex - 1];
            if (!hunk) return;
            hunk.row.scrollIntoView({ block: "center", inline: "nearest" });
            patch.focus({ preventScroll: true });
            jump.selectedIndex = 0;
          });
          tools.append(jump);
        }
        this.body.append(tools, patch);
      }
      if (result.notice) this.body.append(this.note(result.notice));
    }
  }

  back() {
    if (this.mode === "graph" && this.findQuery !== null) {
      this.findQuery = null;
      this.paint(true);
      this.focus("point-" + this.checkpoint) || this.focus("checkpoints");
      return;
    }
    if (this.mode === "task") return this.cancelTask();
    if (this.mode === "steps") return this.navigate("graph", "steps");
    if (this.mode === "compare" && this.comparison?.path !== null) {
      this.comparison.path = null;
      this.paint(true);
      this.body.parentElement.scrollTop = this.comparison.scroll || 0;
      this.focus("file-" + this.comparison.fileIndex);
      return;
    }
    if (this.mode === "compare") {
      if (this.comparison.origin === "graph") {
        const point = this.comparison.after.id;
        if (this.model.byId.has(point)) this.checkpoint = point;
        return this.navigate("graph", "parent-changes");
      }
      return this.navigate("branches", "compare");
    }
    if (this.mode === "review") return this.navigate("branches", "review");
    if (this.stopTarget) {
      this.stopTarget = null;
      this.paint(true);
      this.focus("stop");
      return;
    }
    this.send(this.fromActivity ? { type: "work", view: "activity" } : { type: "work_close" });
  }

  paintApproval(approval) {
    this.body.append(this.backButton(), this.title("Branch approval"), this.note(this.branchName(this.branch)));
    if (!approval || !Number.isInteger(approval.card_id) || approval.card_id >= 0) {
      this.body.append(
        this.note(
          this.awaitingConfirmation === this.branch
            ? "Waiting for confirmation…"
            : this.data.pending === "review"
              ? "Loading approval…"
              : "No pending approval on this branch."
        )
      );
      return;
    }
    const box = this.el("section", "tl-approval"),
      d = approval.display || {},
      id = approval.card_id;
    box.dataset.branchQuestion = String(id);
    box.tabIndex = 0;
    box.setAttribute("aria-label", "Review branch approval");
    for (const line of Array.isArray(d.overview) ? d.overview : [d.overview].filter(Boolean))
      box.append(this.note(line));
    if (d.summary) {
      const text = d.summary.split("\n").map(readable).join("\n");
      box.append(this.el("pre", "tl-exact", text));
    }
    for (const value of [d.notice, ...(d.notes || []), d.reason].filter(Boolean)) box.append(this.note(value));
    if (approval.strict || approval.confirm) {
      box.append(
        this.note(
          approval.confirm
            ? "Strict checks · Second confirmation"
            : "Strict checks ask for a second confirmation after Yes."
        )
      );
    }
    if (d.details) {
      const disclosure = this.el("details", "tl-step");
      const detail = typeof d.details === "string" ? d.details : JSON.stringify(d.details, null, 2);
      disclosure.append(
        this.el("summary", "", "Show full details"),
        this.el("pre", "tl-exact", detail.split("\n").map(readable).join("\n"))
      );
      box.append(disclosure);
    }
    const answers = this.el("div", "answers tl-actions");
    const gate = this.gates.get(id) || approval;
    const card = { id, ready: false };
    const allowed = [["once", approval.confirm ? d.yes || "Yes" : "Yes", "Y", "primary"]];
    if (!approval.confirm && (approval.scopes || []).includes("session"))
      allowed.push(["session", "Yes for this session", "S", "plain"]);
    allowed.push(["deny", "No", "N", "plain"]);
    for (const [choice, label, key, style] of allowed)
      answers.append(this.answerButton(card, choice, label, key, style));
    box.append(answers);
    const early = this.el("p", "tl-note early", "Release the key and choose an answer.");
    early.hidden = !gate.early;
    box.append(early);
    this.body.append(box);
    this.observed = { id, answers, early, box, visible: false, sent: false };
    const visibleButtons = new Set();
    this.observer = new IntersectionObserver(
      (entries) => {
        if (this.observed?.box !== box) return;
        for (const entry of entries) {
          if (entry.isIntersecting && entry.intersectionRatio >= 0.99) visibleButtons.add(entry.target);
          else visibleButtons.delete(entry.target);
        }
        this.observed.visible = visibleButtons.size > 0;
        this.reportSeen();
      },
      { threshold: [0, 0.99, 1] }
    );
    for (const button of answers.querySelectorAll("button")) this.observer.observe(button);
    this.coverObserver = new MutationObserver(() => this.reportSeen());
    this.coverObserver.observe(document.body, { childList: true });
  }

  reportSeen() {
    const rec = this.observed;
    if (!rec) return;
    const visible =
      rec.visible &&
      !document.hidden &&
      rec.box.isConnected &&
      !document.querySelector("#overlay, .menu:not(.slash)");
    if (visible !== rec.sent) {
      rec.sent = visible;
      if (!visible) {
        for (const button of rec.answers.querySelectorAll("button")) button.disabled = true;
      }
      this.send({ type: "seen", id: rec.id, visible });
    }
  }
  hideApproval() {
    this.observer?.disconnect();
    this.observer = null;
    this.coverObserver?.disconnect();
    this.coverObserver = null;
    if (this.observed) {
      this.gates.delete(this.observed.id);
      this.send({ type: "seen", id: this.observed.id, visible: false });
    }
    this.observed = null;
  }
  gate(message) {
    const rec = this.observed;
    if (!rec || rec.id !== message.id) return;
    this.gates.set(rec.id, message);
    for (const b of rec.answers.querySelectorAll("button"))
      b.disabled = !message.ready || !rec.sent || this.acceptedCard === rec.id;
    rec.early.hidden = !message.early;
  }

  key(e) {
    if (!this.body || e.isComposing || document.querySelector("#overlay, .menu:not(.slash)")) return false;
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      if (!e.repeat && e.target.matches("[data-child-checkpoint]")) {
        e.target.closest("details").open = false;
        this.focus("point-" + this.checkpoint);
      } else if (!e.repeat) this.back();
      return true;
    }
    if (e.target.closest("textarea, input, select") || e.ctrlKey || e.metaKey || e.altKey)
      return false;
    const approval = e.target.closest("[data-branch-question]");
    if (approval && /^[ysn]$/i.test(e.key)) {
      e.preventDefault();
      e.stopPropagation();
      const key = e.key.toLowerCase(),
        choice = { y: "once", s: "session", n: "deny" }[key];
      if (!e.repeat && this.observed?.answers.querySelector(`[data-choice="${choice}"]:not(:disabled)`))
        this.send({ type: "answer", id: this.observed.id, choice, by: "key", key });
      return true;
    }
    const row = e.target.closest("[data-checkpoint], [data-branch], [data-timeline-file]");
    if (this.mode === "graph" && row?.hasAttribute("data-checkpoint") && e.key === "/") {
      e.preventDefault();
      e.stopPropagation();
      this.openFind();
      return true;
    }
    if (
      this.mode === "graph" && row?.dataset.checkpoint === this.checkpoint &&
      row?.hasAttribute("data-checkpoint") && !e.shiftKey && !this.selecting() &&
      ["ArrowLeft", "ArrowRight"].includes(e.key)
    ) {
      e.preventDefault();
      e.stopPropagation();
      const point = this.model.byId.get(row.dataset.checkpoint);
      const children = this.model.children.get(point?.id) || [];
      if (e.key === "ArrowLeft") {
        if (this.model.byId.has(point?.parent)) this.selectPoint(point.parent);
      } else if (children.length === 1) {
        this.selectPoint(children[0].id);
      } else if (children.length > 1) {
        const picker = this.body.querySelector("[data-child-checkpoint]");
        picker.closest("details").open = true;
        picker.focus();
      }
      document.activeElement?.scrollIntoView({ block: "nearest" });
      return true;
    }
    if (!row || !["ArrowDown", "ArrowUp", "Home", "End"].includes(e.key)) return false;
    e.preventDefault();
    e.stopPropagation();
    const checkpoint = row.hasAttribute("data-checkpoint"),
      branch = row.hasAttribute("data-branch");
    const ids = checkpoint
      ? this.model.order.map((n) => n.id)
      : branch
        ? [...this.heads.keys()]
        : this.comparison.files.map((_, i) => String(i));
    const at = ids.indexOf(
      checkpoint ? row.dataset.checkpoint : branch ? row.dataset.branch : row.dataset.timelineFile
    );
    const i =
      e.key === "Home"
        ? 0
        : e.key === "End"
          ? ids.length - 1
          : Math.max(0, Math.min(ids.length - 1, at + (e.key === "ArrowDown" ? 1 : -1)));
    if (checkpoint) this.selectPoint(ids[i]);
    else if (branch) {
      this.branch = ids[i];
      this.stopTarget = null;
      this.paint(true);
      this.focus("branch-" + ids[i]);
    } else {
      this.comparison.filePage = Math.floor(i / PAGE_SIZE);
      this.paint(true);
      this.focus("file-" + i);
    }
    document.activeElement?.scrollIntoView({ block: "nearest" });
    return true;
  }
}

function activeApproval(head) {
  return head.run_state === "approval" || head.live?.state === "waiting";
}
