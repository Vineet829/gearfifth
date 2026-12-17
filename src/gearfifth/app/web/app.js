// Gear Fifth's desktop app: the page draws the state Python sends and sends back
// what the person does. Every text from the model, a command or a file goes in as
// text (textContent); nothing here reads markup. Links never navigate the page:
// a click asks Python, which opens web and mail addresses in the browser.

import { ActivityPanel } from "./activity.js";
import { TimelinePanel } from "./timelines.js";
import { JobsPanel } from "./jobs.js";

const timelines = new TimelinePanel({ el, icon, send, answerButton, copyButton, fit });
const jobs = new JobsPanel({ el, icon, send, stateMark, copyButton, fit, stateBox, plural, time: endTime,
  failed: (body, work) => workFailed(body, work, memoryFor("work")) });
const state = {
  items: [],
  byId: new Map(),
  status: {},
  controls: {},
  sessions: { rows: [], current: null, state: "", loading: false },
  models: { open: false, groups: [] },
  draft: "",
  modes: {},
  follow: true,
  open: new Map(), // per item: which steps and code blocks the person opened
};
const activity = new ActivityPanel({
  el, icon, iconButton, send, fit, tip, plural, stateBox, openMenu, keycap: key, outputBox: output, app: state,
  openChange: (path) => {
    send({ type: "change", path });
    // Use the same tab transition so returning restores the task and prompt.
    document.getElementById("work-tab-changes").click();
  },
  inConversation, reveal: showInConversation, review: showQuestion, focusComposer: () => composer.area.focus({ preventScroll: true }),
  leave: leaveWork,
});
let bridge = null;
const pending = [];

function send(message) {
  const text = JSON.stringify(message);
  if (bridge) bridge.send(text);
  else pending.push(text);
}

const motion = () => document.documentElement.dataset.motion !== "off";
const QUICK = 160;

// ------------------------------------------------------------------ elements

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

const PATHS = {
  read: ["M7 3h7l4 4v14H7z", "M14 3v4h4", "M10 12h5", "M10 15.5h5"],
  search: ["M10.5 4a6.5 6.5 0 1 1 0 13a6.5 6.5 0 0 1 0-13z", "M15.5 15.5L20 20"],
  edit: ["M5 19l1-4L16 5l3 3L9 18z", "M14 7l3 3"],
  command: ["M4 5h16v14H4z", "M8 10l3 2.5L8 15", "M13 15h4"],
  web: ["M12 3a9 9 0 1 1 0 18a9 9 0 0 1 0-18z", "M3 12h18", "M12 3c3 3 3 15 0 18", "M12 3c-3 3-3 15 0 18"],
  tool: ["M14 6a4 4 0 0 0 5 5l-8 8a2 2 0 0 1-3-3l8-8a4 4 0 0 0-2-2z"],
  question: ["M12 3a9 9 0 1 1 0 18a9 9 0 0 1 0-18z", "M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.7.3-1 .9-1 1.7", "M12 16.5v.5"],
  check: ["M5 12.5l4.5 4.5L19 7.5"],
  x: ["M7 7l10 10", "M17 7L7 17"],
  chevron: ["M9.5 6l6 6l-6 6"],
  down: ["M7 10l5 5l5-5"],
  new: ["M12 20H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h6", "M14.5 4.5l5 5L12 17l-4 1 1-4z"],
  sidebar: ["M4 5h16v14H4z", "M9.5 5v14"],
  settings: ["M4 7h10", "M18 7h2", "M4 17h4", "M12 17h8", "M16 5v4", "M10 15v4"],
  // A model: a cube (a chip's pins would read as Gear Fifth's gear at this size).
  model: ["M12 3.5l7.5 4.2v8.6L12 20.5l-7.5-4.2V7.7z", "M4.5 7.7L12 12l7.5-4.3", "M12 12v8.5"],
  send: ["M12 19V5", "M6 11l6-6l6 6"],
  copy: ["M9 9h10v10H9z", "M5 15V5h10"],
  wrap: ["M4 7h16", "M4 12h13a3 3 0 0 1 0 6h-4", "M14 16l-2 2l2 2", "M4 17h5"],
  folder: ["M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"],
  plug: ["M9 3v5", "M15 3v5", "M6 8h12v3a6 6 0 0 1-12 0z", "M12 17v4"],
  keyboard: ["M3 6h18v12H3z", "M7 10h.01", "M11 10h.01", "M15 10h.01", "M7 14h10"],
  shield: ["M12 3l7 3v5c0 5-3 8-7 10c-4-2-7-5-7-10V6z"],
  bolt: ["M13 3L5 14h6l-1 7l8-11h-6z"],
  // Sandbox: a box inside a box, commands kept inside.
  sandbox: ["M4 5h16v14H4z", "M8 9h8v6H8z"],
  plan: ["M9 6h11", "M9 12h11", "M9 18h11", "M4 6l1 1l2-2", "M4 12l1 1l2-2", "M4 18h3"],
  warning: ["M12 4l9 16H3z", "M12 10v4", "M12 17v.5"],
  info: ["M12 3a9 9 0 1 1 0 18a9 9 0 0 1 0-18z", "M12 11v5", "M12 8v.5"],
  arrow_down: ["M12 5v14", "M6 13l6 6l6-6"],
  stop: ["M8 8h8v8H8z"],
  clock: ["M12 3a9 9 0 1 1 0 18a9 9 0 0 1 0-18z", "M12 7v5l3 2"],
  refresh: ["M20 11a8 8 0 1 0-2.3 5.7", "M20 5v6h-6"],
  mode: ["M4 6h16", "M4 12h10", "M4 18h6"],
  panel: ["M4 5h16v14H4z", "M14.5 5v14"],
  widen: ["M3 12h18", "M8 7l-5 5 5 5", "M16 7l5 5-5 5"],
  narrow: ["M2 12h7m6 0h7", "M5 8l4 4-4 4", "M19 8l-4 4 4 4"],
  undo: ["M9 14L4 9l5-5", "M4 9h10.5a5.5 5.5 0 0 1 0 11H11"],
  strict: ["M12 3l7 3v5c0 5-3 8-7 10c-4-2-7-5-7-10V6z", "M9 12l2 2l4-4"],
  tdd: ["M9 3h6", "M10 3v6l-5 9a2 2 0 0 0 1.7 3h10.6a2 2 0 0 0 1.7-3l-5-9V3", "M7.5 15h9"],
  more: ["M5.4 12a.6.6 0 1 0 1.2 0a.6.6 0 1 0-1.2 0", "M11.4 12a.6.6 0 1 0 1.2 0a.6.6 0 1 0-1.2 0", "M17.4 12a.6.6 0 1 0 1.2 0a.6.6 0 1 0-1.2 0"],
  open: ["M14 4h6v6", "M20 4l-9 9", "M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"],
  paste: ["M9 4h6v3H9z", "M8 5H6v15h12V5h-2"],
  clip: ["M15.5 7.5l-6 6a2 2 0 0 0 2.8 2.8l6.4-6.4a4 4 0 0 0-5.6-5.6L6.6 10.8a6 6 0 0 0 8.5 8.5L20 14.5"],
  ban: ["M12 3a9 9 0 1 1 0 18a9 9 0 0 1 0-18z", "M5.6 5.6l12.8 12.8"],
  docs: ["M6 4h9l3 3v13H6z", "M9 10h6", "M9 13h6", "M9 16h4"],
  minus: ["M6 12h12"],
  plus: ["M12 6v12", "M6 12h12"],
  list: ["M9 6h11", "M9 12h11", "M9 18h11", "M4.5 6h.01", "M4.5 12h.01", "M4.5 18h.01"],
  timeline: ["M7 7v10", "M17 7v2a5 5 0 0 1-5 5H7", "M7 3a2 2 0 1 0 0 4a2 2 0 0 0 0-4", "M17 3a2 2 0 1 0 0 4a2 2 0 0 0 0-4", "M7 17a2 2 0 1 0 0 4a2 2 0 0 0 0-4"],
};
const MODE_ICONS = { plan: "plan", build: "edit", tdd: "tdd", docs: "docs" };
const MODE_NAMES = { plan: "Plan", build: "Build", tdd: "TDD", docs: "Docs" };

function icon(name, extra) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "icon" + (extra ? " " + extra : ""));
  svg.setAttribute("aria-hidden", "true");
  for (const d of PATHS[name] || PATHS.tool) {
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", d);
    svg.appendChild(path);
  }
  return svg;
}

// Gear Fifth's gear: eight teeth around an open centre, drawn once as one path.
const GEAR = (() => {
  const teeth = 8, outer = 11, root = 8.3, hole = 3.3, step = 360 / teeth;
  const at = (radius, degrees) => {
    const angle = (degrees - 90) * Math.PI / 180;
    return `${(12 + radius * Math.cos(angle)).toFixed(2)} ${(12 + radius * Math.sin(angle)).toFixed(2)}`;
  };
  let d = "";
  for (let i = 0; i < teeth; i++) {
    const middle = i * step;
    d += (i ? " L" : "M") + at(root, middle - step * 0.3) + " L" + at(outer, middle - step * 0.17)
      + " L" + at(outer, middle + step * 0.17) + " L" + at(root, middle + step * 0.3)
      + ` A${root} ${root} 0 0 1 ` + at(root, middle + step * 0.7);
  }
  return d + ` Z M${12 + hole} 12 A${hole} ${hole} 0 1 0 ${12 - hole} 12 A${hole} ${hole} 0 1 0 ${12 + hole} 12 Z`;
})();

function gear(className) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", className);
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", GEAR);
  path.setAttribute("fill-rule", "evenodd");
  svg.appendChild(path);
  return svg;
}

// Gear Fifth's mark: the gear at rest, in the terminal's blue; "faint" for empty states.
function mark(extra) {
  return gear("mark" + (extra ? " " + extra : ""));
}

// The app's icon, as Python draws it for the Dock and the windows (app/icon.py):
// the gear in the terminal's blues, turned a little, on a dark rounded tile with a
// soft blue glow. For About.
function appIcon() {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 1024 1024");
  svg.setAttribute("class", "app-icon");
  svg.setAttribute("aria-hidden", "true");
  const make = (tag, attributes) => {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attributes)) node.setAttribute(k, v);
    return node;
  };
  const defs = make("defs", {});
  const tile = make("linearGradient", { id: "app-icon-tile", x1: 0, y1: 0, x2: 0, y2: 1 });
  tile.append(make("stop", { offset: 0, "stop-color": "#2b2f37" }), make("stop", { offset: 1, "stop-color": "#14161a" }));
  const glow = make("radialGradient", { id: "app-icon-glow" });
  glow.append(make("stop", { offset: 0, "stop-color": "#5fafff", "stop-opacity": 0.36 }),
    make("stop", { offset: 0.55, "stop-color": "#5fafff", "stop-opacity": 0.1 }), make("stop", { offset: 1, "stop-color": "#5fafff", "stop-opacity": 0 }));
  const shade = make("linearGradient", { id: "app-icon-gear", x1: 0, y1: 0, x2: 0, y2: 1 });
  shade.append(make("stop", { offset: 0, "stop-color": "#afd7ff" }), make("stop", { offset: 0.45, "stop-color": "#5fafff" }),
    make("stop", { offset: 1, "stop-color": "#2a7ad8" }));
  defs.append(tile, glow, shade);
  // The tile on the macOS grid: 824 of 1024, its corners about 22 % of it.
  svg.append(defs, make("rect", { x: 100, y: 96, width: 824, height: 824, rx: 185, fill: "url(#app-icon-tile)" }),
    make("rect", { x: 100, y: 96, width: 824, height: 824, rx: 185, fill: "url(#app-icon-glow)" }));
  // The page's gear (24 units), scaled to 60 % of the tile and turned 11.25 degrees.
  const scale = (824 * 0.6) / 24;
  const gearShape = make("path", { d: GEAR, "fill-rule": "evenodd", fill: "url(#app-icon-gear)", stroke: "url(#app-icon-gear)",
    "stroke-width": (824 * 0.6 * 0.03) / scale, "stroke-linejoin": "round",
    transform: `translate(${512 - 12 * scale} ${508 - 12 * scale}) scale(${scale}) rotate(11.25 12 12)` });
  svg.append(gearShape);
  return svg;
}

// The working sign, as in the terminal: the gear, its glow pulsing; small ones turn.
function gearSign(extra) {
  return gear("gear" + (extra ? " " + extra : ""));
}

function stateMark(name, small) {
  const node = el("span", "state " + String(name || "").replace(" ", "-") + (small ? " small" : ""));
  // Running is Gear Fifth's working sign: the small gear, turning.
  if (name === "running") node.appendChild(gearSign("turning"));
  if (name === "done") node.appendChild(icon("check"));
  if (name === "failed") node.appendChild(icon("x"));
  if (name === "unknown") node.appendChild(icon("warning"));
  if (name === "stopped" || name === "not run") node.appendChild(icon("ban"));
  return node;
}

function key(label) {
  return el("span", "key", label);
}

// An icon-only button: its words and keys show in a tooltip.
function iconButton(name, words, keys, run, extra) {
  const button = el("button", "icon-button" + (extra ? " " + extra : ""));
  button.dataset.key = name;
  button.setAttribute("aria-label", words);
  tip(button, words, keys);
  button.appendChild(icon(name, "small"));
  if (run) button.addEventListener("click", (event) => { event.stopPropagation(); run(event); });
  return button;
}

function plural(count, word, many) {
  return `${count.toLocaleString()} ${count === 1 ? word : many || word + "s"}`;
}

// ------------------------------------------------------------------ tooltips

// Words for a control, and its keys, shown after a short rest or on keyboard focus.
// A text cut with an ellipsis (data-fit) shows its full words the same way.
function tip(node, words, keys) {
  node.dataset.tip = words;
  if (keys) node.dataset.keys = keys;
  return node;
}

function fit(node, words) {
  node.dataset.fit = words ?? node.textContent;
  return node;
}

let tipTimer = null;
let tipNode = null;
function hideTip() {
  clearTimeout(tipTimer);
  if (tipNode) { tipNode.remove(); tipNode = null; }
}

function showTip(target) {
  hideTip();
  let words = target.dataset.tip;
  if (!words && target.dataset.fit !== undefined) {
    const whole = !target.dataset.cut && target.scrollWidth <= target.clientWidth + 1 && target.scrollHeight <= target.clientHeight + 1;
    if (whole) return;
    words = target.dataset.fit;
  }
  if (!words) return;
  const box = el("div", "tip" + (target.dataset.fit !== undefined || words.length > 60 ? " wrap" : ""));
  box.appendChild(el("span", "words", words));
  for (const part of (target.dataset.keys || "").split(" ").filter(Boolean)) box.appendChild(key(part));
  document.body.appendChild(box);
  const rect = target.getBoundingClientRect();
  const width = box.offsetWidth;
  const height = box.offsetHeight;
  let top = rect.bottom + 8;
  if (top + height > window.innerHeight - 8) top = rect.top - height - 8;
  const left = Math.max(8, Math.min(rect.left + rect.width / 2 - width / 2, window.innerWidth - width - 8));
  box.style.left = left + "px";
  box.style.top = Math.max(8, top) + "px";
  tipNode = box;
}

function tipTarget(node) {
  return node && node.closest ? node.closest("[data-tip], [data-fit]") : null;
}

document.addEventListener("pointerover", (event) => {
  const target = tipTarget(event.target);
  if (!target || (tipNode && tipNode.owner === target)) return;
  hideTip();
  tipTimer = setTimeout(() => { showTip(target); if (tipNode) tipNode.owner = target; }, 500);
});
document.addEventListener("pointerout", (event) => {
  const target = tipTarget(event.target);
  if (target && !target.contains(event.relatedTarget)) hideTip();
});
document.addEventListener("focusin", (event) => {
  const target = tipTarget(event.target);
  if (target && target.matches(":focus-visible")) {
    hideTip();
    tipTimer = setTimeout(() => { showTip(target); if (tipNode) tipNode.owner = target; }, 300);
  }
});
document.addEventListener("focusout", hideTip);
document.addEventListener("pointerdown", hideTip, true);
document.addEventListener("keydown", hideTip, true);
document.addEventListener("scroll", hideTip, true);

// ------------------------------------------------------------------ motion

// Open or close a part in place: its height follows smoothly, nothing jumps.
function unfold(content, shown, animate) {
  const outer = el("div", "unfold" + (shown && !animate ? " shown" : ""));
  const inner = el("div");
  inner.appendChild(content);
  outer.appendChild(inner);
  if (shown && animate) requestAnimationFrame(() => requestAnimationFrame(() => outer.classList.add("shown")));
  return outer;
}

function collapse(node, then) {
  if (!node || !motion()) { then(); return; }
  node.classList.remove("shown");
  setTimeout(then, QUICK);
}

function remove(node) {
  if (!node) return;
  if (!motion()) { node.remove(); return; }
  node.classList.add("leaving");
  setTimeout(() => node.remove(), 120);
}

// A button whose action is on its way: its words give way to the turning gear.
function busy(button) {
  if (button.classList.contains("busy")) return;
  button.classList.add("busy");
  button.appendChild(gearSign("small turning"));
}

// A copy button's short confirmation.
function copied(button, label) {
  const restore = Array.from(button.childNodes);
  button.replaceChildren(icon("check", "small"), ...(label ? [document.createTextNode("Copied")] : []));
  button.classList.add("done");
  setTimeout(() => { button.replaceChildren(...restore); button.classList.remove("done"); }, 1400);
}

function copyButton(text, label, words) {
  const button = el("button", "chip-button");
  button.append(icon("copy", "small"));
  if (label) button.append(document.createTextNode(label));
  else tip(button, words || "Copy");
  button.setAttribute("aria-label", words || "Copy");
  button.addEventListener("click", (event) => {
    event.stopPropagation();
    send({ type: "copy", text: typeof text === "function" ? text() : text });
    copied(button, Boolean(label));
  });
  return button;
}

// ------------------------------------------------------------------ Markdown

function spans(target, items) {
  for (const span of items || []) {
    let node;
    if (span.href) {
      node = el("a");
      node.textContent = span.text;
      tip(node, span.href);
      node.addEventListener("click", (event) => {
        event.preventDefault();
        send({ type: "link", href: span.href });
      });
      if (span.text !== span.href) {
        let host = span.href;
        try { host = new URL(span.href).host || span.href.slice(0, 60); } catch (error) { host = span.href.slice(0, 60); }
        node.appendChild(el("span", "host", ` (${host})`));
      }
    } else if (span.code) {
      node = el("code", "", span.text);
    } else {
      node = document.createTextNode(span.text.replace(/\n/g, " "));
    }
    if (span.bold) { const strong = el("strong"); strong.appendChild(node); node = strong; }
    if (span.italic) { const em = el("em"); em.appendChild(node); node = em; }
    if (span.strike) { const strike = el("s"); strike.appendChild(node); node = strike; }
    target.appendChild(node);
  }
}

function codeLines(target, lines) {
  for (const line of lines) {
    const row = el("span", "line");
    for (const [text, role] of line) {
      if (role) row.appendChild(el("span", "tok-" + role, text));
      else row.appendChild(document.createTextNode(text));
    }
    if (!line.length) row.appendChild(document.createTextNode("​"));
    target.appendChild(row);
  }
}

function codeBlock(block, memory, index) {
  const keyName = "code" + index;
  const opened = memory[keyName] || {};
  const box = el("div", "code" + (opened.wrap ? " wrap" : ""));
  box.block = block;
  box.memory = () => { memory[keyName] = opened; return opened; };
  const head = el("div", "code-head");
  const long = block.lines.length > 28;
  const body = long ? el("div", "code-body") : box;
  const label = long ? el("button", "code-disclosure") : head;
  const language = block.language || "text";
  if (long) {
    const updateDisclosure = () => {
      body.hidden = Boolean(opened.folded);
      label.setAttribute("aria-expanded", String(!body.hidden));
      const action = `${body.hidden ? "Expand" : "Collapse"} ${language} code`;
      label.setAttribute("aria-label", action + ", " + plural(block.lines.length, "line"));
      tip(label, action);
    };
    label.appendChild(icon("chevron", "small"));
    label.addEventListener("click", () => {
      opened.folded = !opened.folded;
      memory[keyName] = opened;
      updateDisclosure();
    });
    updateDisclosure();
    head.appendChild(label);
  }
  label.appendChild(el("span", "lang", language));
  if (!block.closed) label.appendChild(el("span", "", "arriving…"));
  else if (block.lines.length > 3) label.appendChild(el("span", "tabular", plural(block.lines.length, "line")));
  head.appendChild(el("span", "spacer"));
  const wrap = el("button", "chip-button");
  wrap.append(icon("wrap", "small"), document.createTextNode("Wrap"));
  wrap.setAttribute("aria-pressed", opened.wrap ? "true" : "false");
  wrap.addEventListener("click", () => {
    opened.wrap = !opened.wrap;
    memory[keyName] = opened;
    box.classList.toggle("wrap", opened.wrap);
    wrap.setAttribute("aria-pressed", opened.wrap ? "true" : "false");
  });
  head.append(wrap, copyButton(block.text, "Copy"));
  box.appendChild(head);
  const pre = el("pre", "scroll-x");
  const code = el("code");
  codeLines(code, long && !opened.all ? block.lines.slice(0, 24) : block.lines);
  pre.appendChild(code);
  body.appendChild(pre);
  if (long) {
    const more = el("button", "more more-lines");
    const updateMore = () => {
      more.replaceChildren(icon(opened.all ? "send" : "down", "small"),
        opened.all ? "Show fewer lines" : `Show all ${block.lines.length} lines`);
    };
    more.addEventListener("click", () => {
      opened.all = !opened.all;
      memory[keyName] = opened;
      if (opened.all) codeLines(code, block.lines.slice(24));
      else while (code.children.length > 24) code.lastElementChild.remove();
      updateMore();
    });
    updateMore();
    body.appendChild(more);
    box.appendChild(body);
  }
  return box;
}

function table(block) {
  const wrap = el("div", "table-wrap scroll");
  const node = el("table");
  block.rows.forEach((row, rowIndex) => {
    const tr = el("tr");
    row.forEach((cell, column) => {
      const td = el(rowIndex === 0 ? "th" : "td", block.numeric[column] ? "number" : "");
      spans(td, cell);
      tr.appendChild(td);
    });
    node.appendChild(tr);
  });
  wrap.appendChild(node);
  return wrap;
}

function renderBlocks(target, blocks, memory, counter = { code: 0 }) {
  for (const block of blocks) {
    if (block.kind === "paragraph") {
      const p = el("p");
      spans(p, block.spans);
      target.appendChild(p);
    } else if (block.kind === "heading") {
      const h = el("h" + Math.min(3, Math.max(1, block.level || 1)));
      spans(h, block.spans);
      target.appendChild(h);
    } else if (block.kind === "code") {
      target.appendChild(codeBlock(block, memory, counter.code++));
    } else if (block.kind === "list") {
      const list = el(block.ordered ? "ol" : "ul");
      if (block.ordered && block.start !== 1) list.start = block.start;
      for (const item of block.items) {
        const li = el("li");
        renderBlocks(li, item, memory, counter);
        list.appendChild(li);
      }
      target.appendChild(list);
    } else if (block.kind === "quote") {
      const quote = el("blockquote");
      renderBlocks(quote, block.children, memory, counter);
      target.appendChild(quote);
    } else if (block.kind === "table") {
      target.appendChild(table(block));
    } else if (block.kind === "rule") {
      target.appendChild(el("hr"));
    }
  }
}

// ------------------------------------------------------------------ diffs and output

function bar(added, removed) {
  const node = el("span", "bar");
  const total = added + removed;
  let green = total ? Math.round((5 * added) / total) : 0;
  let red = total ? Math.round((5 * removed) / total) : 0;
  if (total && green + red === 0) green = 1;
  for (let i = 0; i < 5; i++) node.appendChild(el("i", i < green ? "a" : i < green + red ? "r" : ""));
  return node;
}

// The terminal's counts; a count of nothing stays, quieter.
function counts(added, removed) {
  const node = el("span", "counts");
  node.append(el("span", "plus" + (added ? "" : " zero"), "+" + added), el("span", "minus" + (removed ? "" : " zero"), "−" + removed));
  return node;
}

// A line's text: its colours, with the changed words marked over them.
function diffText(row) {
  const text = el("span", "text");
  const pieces = row.tokens || [[row.text, ""]];
  const marks = row.marks || [];
  let at = 0;
  for (const [piece, role] of pieces) {
    let start = 0;
    while (start < piece.length) {
      const absolute = at + start;
      const inside = marks.find(([a, b]) => absolute >= a && absolute < b);
      const next = inside ? inside[1] : Math.min(...marks.map(([a]) => a).filter((a) => a > absolute), Infinity);
      const end = Math.min(piece.length, (Number.isFinite(next) ? next : Infinity) - at);
      const part = piece.slice(start, end);
      let node = role ? el("span", "tok-" + role, part) : document.createTextNode(part);
      if (inside) { const wrap = el("mark"); wrap.appendChild(node); node = wrap; }
      text.appendChild(node);
      start = end;
    }
    at += piece.length;
  }
  return text;
}

function fileActions(path, text) {
  const tools = el("span", "head-tools");
  tools.append(
    iconButton("open", "Open in the editor", "", () => send({ type: "open_file", path })),
    iconButton("folder", "Show in its folder", "", () => send({ type: "open_file", path, reveal: true })),
    iconButton("copy", "Copy the path", "", (event) => { send({ type: "copy", text: path }); copied(event.currentTarget); }),
  );
  if (text) tools.appendChild(iconButton("paste", "Copy the diff", "", (event) => { send({ type: "copy", text }); copied(event.currentTarget); }));
  return tools;
}

// A folder too long for its place loses whole folders from its start ("…/loaders/"),
// never part of a name: when not even its last folder fits, "…/" says there is one.
// The full path is in the tooltip.
function cutFolder(node, dir) {
  requestAnimationFrame(() => {
    const text = node.firstChild;
    if (!text || !node.isConnected) return;
    const parts = dir.split("/").filter(Boolean);
    const over = () => node.scrollWidth > node.clientWidth + 1;
    for (let drop = 1; over() && drop < parts.length; drop++) text.textContent = "…/" + parts.slice(drop).join("/") + "/";
    if (over()) text.textContent = "…/";
  });
}

// One line of a diff: the old and the new line number (a removed line has only the
// old one, an added line only the new), the sign, the text with its changed words.
// Between changes, the unchanged lines are said in words, as a fold says them.
function diffRow(row) {
  const line = el("div", "drow " + row.kind);
  if (row.kind === "hunk" || row.kind === "fold") {
    if (!row.text) line.classList.add("edge");
    line.append(el("span", "gap", row.text ? "⋯" : ""), el("span", "text", row.text));
    return line;
  }
  const old = row.kind === "added" || row.kind === "note" ? "" : row.old ?? "";
  const fresh = row.kind === "removed" || row.kind === "note" ? "" : row.new ?? "";
  const sign = row.kind === "added" ? "+" : row.kind === "removed" ? "−" : "";
  line.append(el("span", "num old", String(old)), el("span", "num new", String(fresh)), el("span", "sign", sign), diffText(row));
  return line;
}

// Only cite rows whose two patch headers identify the selected workspace file.
// A rename or a multi-file patch needs separate source and destination paths.
function feedbackScope(file, work, chosen) {
  if (work.diff.length !== 1 || work.too_large || chosen.path !== file.path || chosen.kind && chosen.kind !== "text") return "";
  const headers = /^--- ([^\t\n]+)(?:\t[^\n]*)?\n\+\+\+ ([^\t\n]+)(?:\t[^\n]*)?$/m.exec(file.text);
  if (!headers) return "";
  const path = file.path;
  const oldPaths = [path, "a/" + path, "before/" + path];
  const newPaths = [path, "b/" + path, "current/" + path];
  if (!(oldPaths.includes(headers[1]) || file.new_file && headers[1] === "/dev/null")) return "";
  if (!(newPaths.includes(headers[2]) || file.deleted && headers[2] === "/dev/null")) return "";
  return { "": "Session edit", staged: "Staged diff", unstaged: "Unstaged diff" }[chosen.area || ""] || "";
}

// The runtime treats whitespace followed by @ as a file attachment even inside
// quotes. Represent a literal one as a JSON escape so both path and code round-trip.
function quoteFeedback(text) {
  return JSON.stringify(text).replace(/([\s\u0085])@/g, "$1\\u0040");
}

function addDiffFeedback(box, path, scope, row) {
  if (!box.isConnected || !box.closest('#work[data-view="changes"]:not([hidden])')) {
    toast("The diff changed. Choose the line again.", true);
    return;
  }
  const side = row.kind === "removed" ? "old" : "new";
  const number = row.kind === "removed" ? row.old : row.new;
  const reference = `${scope}, ${side} line ${number} of ${quoteFeedback(path)}: ${quoteFeedback(row.text)}`;
  const after = composer.area.value.slice(composer.area.selectionEnd);
  insertText(reference + (/^[\p{L}\p{N}_@/]/u.test(after) ? " " : ""));
}

// A file's diff. ``pinned``: the work panel's, with its name and folder on two lines
// and its actions in view. ``preview``: a folded edit in the conversation, its first
// rows only (the terminal's six) and "… +N lines" that opens it (``more``).
function diff(file, options = {}) {
  const box = el("div", "diff" + (options.pinned ? " pinned" : "") + (options.preview ? " preview" : ""));
  box.dataset.path = file.path;
  const numbers = file.rows.map((row) => Math.max(row.old || 0, row.new || 0));
  box.style.setProperty("--digits", String(Math.max(2, String(Math.max(0, ...numbers)).length)));
  if (!options.preview) {
    const head = el("div", "diff-head");
    // The file's name, bright, then its folder, quiet, as the panel's file rows say it.
    const path = el("span", "path");
    const slash = file.path.lastIndexOf("/");
    const name = el("span", "name");
    name.appendChild(el("bdi", "", file.path.slice(slash + 1)));
    path.appendChild(name);
    if (slash > 0) {
      const folder = el("span", "dir");
      const directory = file.path.slice(0, slash + 1);
      const label = el("bdi");
      folder.appendChild(label);
      if (options.pinned) {
        for (const part of directory.split("/").slice(0, -1)) label.append(part + "/", el("wbr"));
      } else {
        label.textContent = directory;
        cutFolder(folder, directory);
      }
      path.appendChild(folder);
    }
    fit(path, file.path);
    head.appendChild(path);
    const meta = el("span", "meta");
    if (file.new_file) meta.appendChild(el("span", "pill ok", "New"));
    if (file.deleted) meta.appendChild(el("span", "pill no", "Deleted"));
    meta.append(counts(file.added, file.removed));
    head.append(meta, fileActions(file.path, file.text));
    box.appendChild(head);
  }
  const rows = el("div", "diff-rows");
  const [start, end, more] = file.preview || [0, file.rows.length, 0];
  const feedback = [];
  for (const row of options.preview ? file.rows.slice(start, end) : file.rows) {
    const line = diffRow(row);
    rows.appendChild(line);
    if (!options.feedbackScope) continue;
    const number = row.kind === "removed" ? row.old : row.kind === "added" ? row.new : null;
    if (!Number.isSafeInteger(number) || number < 1) continue;
    line.addToDraft = () => addDiffFeedback(box, file.path, options.feedbackScope, row);
    const title = `${row.kind === "removed" ? "Removed" : "Added"} line ${number}`;
    feedback.push({ title, sub: row.text || "(blank line)", run: line.addToDraft });
  }
  if (feedback.length) {
    const button = iconButton("new", "Add a changed line to draft", "", () => {
      openMenu({ anchor: button, className: "diff-feedback-menu", entries: feedback, search: true, placeholder: "Find a changed line…" });
    });
    button.setAttribute("aria-haspopup", "menu");
    box.querySelector(".head-tools").appendChild(button);
  }
  box.appendChild(rows);
  if (options.preview && more) {
    const rest = el("button", "more-lines");
    rest.append(el("span", "gap"), el("span", "text", `… +${plural(more, "line")}`));
    tip(rest, "Show the whole change", keysFor("steps"));
    rest.addEventListener("click", (event) => { event.stopPropagation(); options.more(); });
    box.appendChild(rest);
  }
  return box;
}

const OUTPUT_LINES = 12;

// Without a memory, Show all lasts until the box is drawn again.
function output(text, title, memory = {}, keyName = "all", copyLabel = "Copy the output") {
  const box = el("div", "output" + (title ? "" : " headless"));
  const tools = el("span", "tools");
  tools.appendChild(copyButton(text, "", copyLabel));
  if (title) {
    const head = el("div", "head");
    head.appendChild(fit(el("span", "title", title)));
    head.appendChild(tools);
    box.appendChild(head);
  } else {
    box.appendChild(tools);
  }
  const lines = text.replace(/\n$/, "").split("\n");
  const opened = memory && keyName ? memory[keyName] : false;
  const long = lines.length > OUTPUT_LINES + 4;
  const pre = el("pre", "", long && !opened ? lines.slice(-OUTPUT_LINES).join("\n") : text);
  if (long) {
    const more = el("button", "more", opened ? "Show the last lines only" : `Show all ${lines.length.toLocaleString()} lines`);
    more.prepend(icon(opened ? "send" : "down", "small"));
    more.addEventListener("click", (event) => {
      event.stopPropagation();
      const focused = document.activeElement === more;
      memory[keyName] = !opened;
      const replacement = output(text, title, memory, keyName, copyLabel);
      box.replaceWith(replacement);
      if (focused) replacement.querySelector(".more").focus({ preventScroll: true });
    });
    box.append(more, pre);
  } else {
    box.appendChild(pre);
  }
  return box;
}

// ------------------------------------------------------------------ conversation items

function memoryFor(id) {
  if (!state.open.has(id)) state.open.set(id, {});
  return state.open.get(id);
}

function clock(ms) {
  if (!ms) return "";
  const when = new Date(ms);
  return when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function actionsBar(item, entries) {
  const bar = el("div", "actions-bar");
  for (const entry of entries) bar.appendChild(entry);
  if (item.time) bar.appendChild(el("span", "when", clock(item.time)));
  return bar;
}

function putBack(text) {
  composer.area.value = text;
  composer.area.dispatchEvent(new Event("input"));
  composer.area.focus();
  composer.area.setSelectionRange(text.length, text.length);
}

// The person's message: a pill on the column's right edge, no name; its actions
// wait at its left.
function renderUser(item) {
  const node = el("div", "item user-item");
  if (item.update) node.appendChild(el("div", "correction", "Correction to the running task"));
  const row = el("div", "user");
  row.appendChild(actionsBar(item, [
    iconButton("copy", "Copy", "", (event) => { send({ type: "copy", text: item.text }); copied(event.currentTarget); }),
    iconButton("undo", "Put back in the message box", "", () => putBack(item.text)),
  ]));
  row.appendChild(el("div", "bubble", item.text));
  node.appendChild(row);
  return node;
}

function renderSources(sources) {
  const box = el("div", "sources");
  if (sources.cited.length || sources.unknown.length) box.appendChild(el("div", "label", "Sources"));
  for (const source of sources.cited) {
    const row = el("div", "source");
    row.append(el("span", "n", source.n), fit(el("span", "doc", source.file)));
    if (source.location) row.appendChild(fit(el("span", "where", "· " + source.location), source.location));
    box.appendChild(row);
  }
  for (const number of sources.unknown) {
    const row = el("div", "source unknown");
    row.append(el("span", "n", number + "?"), el("span", "where", "not a passage from your documents"));
    box.appendChild(row);
  }
  if (sources.note) box.appendChild(el("div", "foot", sources.note));
  return box;
}

function answerText(answer) {
  // A reading fold keeps the answer's usual plain-text preview or full snippet on copy.
  const folded = answer.querySelectorAll(".code-body[hidden]");
  for (const body of folded) body.hidden = false;
  try {
    return answer.innerText.trim();
  } finally {
    for (const body of folded) body.hidden = true;
  }
}

// A reply: plain text from the column's left edge, no name or mark. Under it a
// row of quiet actions; when the reply ends its task, the row also carries the
// task's outcome (its facts, and Undo while it is the latest).
function renderAssistant(item) {
  const node = el("div", "item assistant-item");
  const body = el("div", "answer");
  body.tabIndex = -1;
  renderBlocks(body, shownBlocks(item), memoryFor(item.id));
  if (item.streaming) caretHost(body).appendChild(el("span", "caret"));
  node.appendChild(body);
  if (item.sources) node.appendChild(renderSources(item.sources));
  if (!item.streaming) {
    const entries = [
      iconButton("copy", "Copy", "", (event) => { send({ type: "copy", text: answerText(body) }); copied(event.currentTarget); }),
      iconButton("read", "Copy as Markdown", "", (event) => { send({ type: "copy", text: item.text }); copied(event.currentTarget); }),
    ];
    const outcome = outcomeAfter(item);
    const undo = outcome && undoButton(outcome, true);
    if (undo) entries.push(undo);
    const bar = actionsBar({}, entries);
    if (outcome) {
      const told = outcomeWords(outcome);
      // The context is in the message box's ring; the row keeps what the task did.
      told.parts = told.parts.filter((part) => !part.startsWith("context "));
      const facts = el("span", "facts " + told.state);
      if (told.state !== "done") facts.append(el("strong", "", told.word), document.createTextNode(told.parts.length ? " · " : ""));
      facts.appendChild(document.createTextNode(told.parts.join(" · ")));
      if (facts.textContent) bar.appendChild(opensChanges(fit(facts, facts.textContent), outcome));
    }
    if (item.time) bar.appendChild(el("span", "when", clock(item.time)));
    node.appendChild(bar);
  }
  return node;
}

// A task's facts that name changed files open them: one click from the count to the diffs.
function opensChanges(facts, outcome) {
  if (!(outcome.files && outcome.files.length)) return facts;
  facts.classList.add("opens");
  facts.tabIndex = 0;
  facts.setAttribute("role", "button");
  tip(facts, `${facts.textContent} · show the changed files`, keysFor("work"));
  facts.appendChild(icon("chevron", "small"));
  const open = () => send({ type: "work", view: "changes" });
  facts.addEventListener("click", open);
  facts.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); open(); } });
  return facts;
}

// The outcome that ends the task a reply belongs to: the notice right after it.
function outcomeAfter(item) {
  const next = state.items[state.items.indexOf(item) + 1];
  return next && next.kind === "notice" && next.tone === "outcome" ? next : null;
}

// The reply an outcome is shown under, when it follows one.
function replyBefore(item) {
  const index = state.items.indexOf(item);
  const before = index > 0 ? state.items[index - 1] : null;
  return before && before.kind === "assistant" && !before.streaming ? before : null;
}

function latestOutcome() {
  return state.items.filter((entry) => entry.kind === "notice" && entry.tone === "outcome").pop();
}

function outcomeWords(item) {
  const state_ = item.state || (item.text.startsWith("done") ? "done" : "stopped");
  const parts = (item.parts || [item.text]).slice();
  const first = parts.shift() || "";
  const byYou = first.startsWith("cancelled");
  if (!byYou && first.includes(":")) parts.unshift(first.split(":").slice(1).join(":").trim());
  const word = { done: "Done", stopped: "Stopped", failed: "Failed" }[state_] || "Done";
  return { state: state_, word: byYou ? "Stopped by you" : word, parts };
}

// Undo for the latest task that changed files: an icon in a reply's row, or a
// quiet button on an outcome line of its own.
function undoButton(item, iconOnly) {
  const latest = latestOutcome();
  if (!(item.files && item.files.length && latest && latest.id === item.id)) return null;
  const words = `Undo: put back ${plural(item.files.length, "file")} as they were before this task`;
  let undo;
  if (iconOnly) {
    undo = iconButton("undo", words, "", () => askUndo(undo, item.files), "undo");
  } else {
    undo = el("button", "chip-button undo");
    undo.append(icon("undo", "small"), document.createTextNode("Undo"));
    tip(undo, words);
    undo.addEventListener("click", () => askUndo(undo, item.files));
  }
  return undo;
}

// The actions row shows under the last reply, unless the person has written since.
// ------------------------------------------------------------------ streaming at an even pace

// A reply that streams is drawn at an even pace: each piece that arrives is shown
// over the next REVEAL_MS instead of at once, so text flows in rather than jumping
// in lumps. Without motion, text shows as it arrives.
const REVEAL_MS = 180;
const reveal = new Map(); // reply id -> { shown, total, rate }: characters, characters per ms
let revealFrame = 0;
let revealAt = 0;

function spanChars(items) {
  let count = 0;
  for (const span of items || []) count += span.text.length;
  return count;
}

// A line of code counts one more, for its line break.
function blockChars(blocks) {
  let count = 0;
  for (const block of blocks || []) {
    if (block.kind === "paragraph" || block.kind === "heading") count += spanChars(block.spans);
    else if (block.kind === "code") for (const line of block.lines) { count += 1; for (const [text] of line) count += text.length; }
    else if (block.kind === "list") for (const item of block.items) count += blockChars(item);
    else if (block.kind === "quote") count += blockChars(block.children);
    else if (block.kind === "table") for (const row of block.rows) for (const cell of row) count += spanChars(cell);
    else count += 1;
  }
  return count;
}

function cutSpans(items, left) {
  const kept = [];
  for (const span of items || []) {
    if (left <= 0) break;
    kept.push(span.text.length <= left ? span : { ...span, text: span.text.slice(0, left) });
    left -= span.text.length;
  }
  return { spans: kept, left: Math.max(0, left) };
}

// The first ``left`` characters of the blocks, in the same blocks: a code block that
// is cut is still arriving, and a table keeps its columns.
function cutBlocks(blocks, left) {
  const kept = [];
  for (const block of blocks || []) {
    if (left <= 0) break;
    const size = blockChars([block]);
    if (size <= left) { kept.push(block); left -= size; continue; }
    if (block.kind === "paragraph" || block.kind === "heading") {
      kept.push({ ...block, spans: cutSpans(block.spans, left).spans });
    } else if (block.kind === "code") {
      const lines = [];
      for (const line of block.lines) {
        if (left <= 0) break;
        left -= 1;
        const row = [];
        for (const [text, role] of line) {
          if (left <= 0) break;
          row.push([text.slice(0, left), role]);
          left -= text.length;
        }
        lines.push(row);
      }
      kept.push({ ...block, lines, closed: false });
    } else if (block.kind === "list") {
      const items = [];
      for (const item of block.items) {
        if (left <= 0) break;
        const cut = cutBlocks(item, left);
        items.push(cut.blocks);
        left = cut.left;
      }
      kept.push({ ...block, items });
    } else if (block.kind === "quote") {
      kept.push({ ...block, children: cutBlocks(block.children, left).blocks });
    } else if (block.kind === "table") {
      const rows = [];
      for (const row of block.rows) {
        if (left <= 0) break;
        rows.push(row.map((cell) => { const cut = cutSpans(cell, left); left = cut.left; return cut.spans; }));
      }
      kept.push({ ...block, rows });
    }
    left = 0; // the text shown ends inside this block
  }
  return { blocks: kept, left };
}

function shownBlocks(item) {
  const entry = item.streaming && reveal.get(item.id);
  return entry && entry.shown < entry.total ? cutBlocks(item.blocks, Math.floor(entry.shown)).blocks : item.blocks;
}

// A reply changed: what had arrived before stays shown, the rest comes in over
// REVEAL_MS. A reply first seen while it streams (a session opened mid-task) starts
// where it is, without showing its text again.
function pace(item, before) {
  if (item.kind !== "assistant") return;
  if (!item.streaming || !motion()) { reveal.delete(item.id); return; }
  const total = blockChars(item.blocks);
  const entry = reveal.get(item.id) || { shown: before ? blockChars(before.blocks) : total };
  entry.total = total;
  entry.shown = Math.min(entry.shown, total);
  entry.rate = (total - entry.shown) / REVEAL_MS;
  reveal.set(item.id, entry);
  if (entry.shown < total && !revealFrame) revealFrame = requestAnimationFrame(revealTick);
}

function revealTick(now) {
  revealFrame = 0;
  if (!motion()) {
    const ids = [...reveal.keys()];
    reveal.clear();
    revealAt = 0;
    for (const id of ids) redrawReply(id);
    stickToEnd();
    return;
  }
  // A window that was hidden comes back without a jump: at most 100 ms per frame.
  const step = revealAt ? Math.min(now - revealAt, 100) : 1000 / 60;
  let more = false;
  for (const [id, entry] of reveal) {
    if (entry.shown >= entry.total) continue;
    entry.shown = Math.min(entry.total, entry.shown + Math.max(1, entry.rate * step));
    redrawReply(id);
    if (entry.shown < entry.total) more = true;
  }
  if (more) {
    revealAt = now;
    revealFrame = requestAnimationFrame(revealTick);
  } else {
    revealAt = 0;
  }
  // The reveal already animates this frame. A second animation would trail
  // the last line, especially while several chunks arrive together.
  if (state.follow) {
    const node = thread();
    node.scrollTop = node.scrollHeight;
  } else showLatest(true);
}

// Only the reply is drawn again, keeping its place as the last reply and the focus.
function redrawReply(id) {
  const item = state.byId.get(id);
  const old = nodes.get(id);
  if (!item || !old) return;
  const fresh = render(item);
  fresh.dataset.id = id;
  if (old.classList.contains("last")) fresh.classList.add("last");
  const focus = focusPlace(old);
  old.replaceWith(fresh);
  nodes.set(id, fresh);
  if (focus) focusAgain(fresh, focus);
}

function markLast() {
  for (const node of column().querySelectorAll(".assistant-item.last")) node.classList.remove("last");
  for (let index = state.items.length - 1; index >= 0; index--) {
    const item = state.items[index];
    if (item.kind === "user") return;
    if (item.kind === "assistant") {
      const node = nodes.get(item.id);
      if (node) node.classList.add("last");
      return;
    }
  }
}

// The caret sits at the end of the last line of text: in the last paragraph, list
// item or heading (through lists and quotes), never on a line of its own because
// the text ends in code or bold.
function caretHost(body) {
  let node = body.lastElementChild;
  while (node && ["UL", "OL", "BLOCKQUOTE", "LI"].includes(node.tagName)) {
    const inner = node.lastElementChild;
    if (!inner || !["P", "UL", "OL", "LI", "BLOCKQUOTE"].includes(inner.tagName)) break;
    node = inner;
  }
  return node && ["P", "LI", "H1", "H2", "H3", "H4"].includes(node.tagName) ? node : body;
}

function stepDetail(step, memory) {
  const box = el("div", "step-detail");
  for (const file of step.diffs) box.appendChild(diff(file));
  // An edit that went through says so with its diff; its one-line "Updated …" is not repeated.
  const confirmation = step.diffs.length && step.state === "done" && !step.output.trim().includes("\n");
  if (step.output && !confirmation) {
    box.appendChild(output(step.output, step.code ? "$ " + step.subject : "Output", memory, "out" + step.id));
    if (step.action && step.action_shortened)
      box.appendChild(output(step.action, "Recorded action", memory, "act" + step.id, "Copy the recorded action"));
  } else if (step.action) {
    box.appendChild(output(step.action, "", memory, "act" + step.id, "Copy the recorded action"));
  }
  if (step.capture_truncated)
    box.appendChild(el("div", "notice muted", "The tool capture was truncated. This step contains only the retained output."));
  if (step.cut) box.appendChild(el("div", "notice muted", "Showing the end of the output."));
  // What the sandbox refused and what to do, under the output, as the terminal says it.
  if ((step.sandbox || []).length) {
    const note = el("div", "notice warning sandbox-note");
    const lines = el("div", "lines");
    for (const line of step.sandbox) lines.appendChild(el("div", "line", line));
    note.append(icon("shield", "small"), lines);
    box.appendChild(note);
  }
  if (step.recorded && (!step.output || step.more || step.cut)) {
    const next = Boolean(step.output && step.more);
    const label = next ? "Next page of the output" : step.cut ? "Read output from the beginning" : "Load the recorded details";
    const load = el("button", "link-button recorded-page", step.loading ? "Loading…" : label);
    load.dataset.recordStep = String(step.id);
    load.setAttribute("aria-disabled", String(step.loading));
    load.addEventListener("click", () => {
      if (!step.loading) send({ type: "details", id: step.id, next });
    });
    box.appendChild(load);
  }
  if (!box.childElementCount) box.appendChild(el("div", "notice muted", "No details were recorded for this step."));
  if (Number.isInteger(step.result_seq) && state.sessions.current) {
    const source = state.sessions.current;
    const links = el("div", "tl-actions");
    for (const [direction, label] of [["after", "View checkpoint after step"], ["before", "Fork before this step"]]) {
      const link = el("button", "link-button", label);
      link.dataset.timelineStep = String(step.result_seq);
      link.dataset.timelineDirection = direction;
      link.addEventListener("click", () => {
        if (state.sessions.current === source) timelines.fromStep(step.result_seq, source, direction);
      });
      links.appendChild(link);
    }
    box.appendChild(links);
  }
  return box;
}

function renderStep(step, memory, group) {
  // A change: its counts are drawn as counts, and while folded it shows its start.
  const change = step.diffs.length > 0;
  const wrap = el("div", change ? "change" : "");
  const open = Boolean(memory["step" + step.id] ?? group.outputs_open);
  const failed = step.state === "failed" || step.state === "unknown";
  const row = el("button", "step-row" + (open ? " open" : "") + (failed ? " failed" : ""));
  row.dataset.step = step.id;
  row.setAttribute("aria-expanded", open ? "true" : "false");
  row.appendChild(icon(step.icon in PATHS ? step.icon : "tool", "small"));
  row.append(el("span", "verb", step.verb), fit(el("span", "subject" + (step.code ? " mono" : ""), step.subject)));
  if (step.after) row.appendChild(el("span", "after", step.after));
  if (step.counts) row.appendChild(counts(step.counts[0], step.counts[1]));
  if (step.note) row.appendChild(fit(el("span", "note" + (failed ? "" : " quiet"), step.note)));
  row.appendChild(el("span", "grow"));
  if (step.state === "running") row.appendChild(stateMark("running", true));
  else if (step.duration) row.appendChild(el("span", "duration", step.duration));
  if (step.state !== "running" && step.state !== "done") row.appendChild(stateMark(step.state, true));
  row.appendChild(icon("chevron", "small chev"));
  const opening = () => {
    memory["step" + step.id] = true;
    memory.animate = "step" + step.id;
    if (step.recorded && !step.output && !step.action && !step.diffs.length) send({ type: "details", id: step.id, next: false });
    rerender(memory.groupId);
  };
  row.addEventListener("click", () => {
    const shown = wrap.querySelector(".unfold");
    if (open) {
      // Kept at once, so a Ctrl+O pressed while it closes is not undone after it.
      row.classList.remove("open");
      memory["step" + step.id] = false;
      collapse(shown, () => rerender(memory.groupId));
      return;
    }
    opening();
  });
  wrap.appendChild(row);
  if (open) {
    const animate = memory.animate === "step" + step.id;
    if (animate) memory.animate = "";
    wrap.appendChild(unfold(stepDetail(step, memory), true, animate));
  } else if (change) {
    const start = el("div", "change-start");
    for (const file of step.diffs) if (file.preview[1] > file.preview[0]) start.appendChild(diff(file, { preview: true, more: opening }));
    if (start.childElementCount) wrap.appendChild(start);
  }
  return wrap;
}

function renderAnswered(card) {
  const row = el("div", "answered");
  const said = (card.answer || "").replace(/^→\s*/, "");
  const text = said ? said[0].toUpperCase() + said.slice(1) : "Answered";
  const tone = /^allowed/i.test(text) ? "ok" : /^(denied|declined)/i.test(text) ? "no" : "plain";
  row.appendChild(icon("question", "small"));
  row.append(el("span", "pill " + tone, text.length > 40 ? text.split(":")[0] : text), fit(el("span", "what", card.line)));
  return row;
}

let pointer = { target: null, at: 0 };
let keyed = { target: null, at: 0, key: "" };

function answerButton(card, choice, label, letter, className) {
  const button = el("button", "btn " + className);
  button.dataset.choice = choice;
  button.append(document.createTextNode(label), key(letter));
  button.disabled = !card.ready;
  button.addEventListener("pointerdown", () => { pointer = { target: button, at: performance.now() }; });
  button.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") keyed = { target: button, at: performance.now(), key: event.key === "Enter" ? "enter" : "space" };
  });
  button.addEventListener("click", (event) => {
    event.stopPropagation();
    const now = performance.now();
    if (pointer.target === button && now - pointer.at < 3000) {
      send({ type: "answer", id: card.id, choice, by: "mouse" });
    } else if (keyed.target === button && now - keyed.at < 1000) {
      send({ type: "answer", id: card.id, choice, by: "key", key: keyed.key });
    } else {
      send({ type: "answer", id: card.id, choice, by: "activation" });
    }
    pointer = { target: null, at: 0 };
    keyed = { target: null, at: 0, key: "" };
  });
  return button;
}

function renderQuestion(card, memory) {
  const box = el("div", "question");
  box.tabIndex = 0;
  box.dataset.question = card.id;
  const head = el("div", "head");
  const titles = el("div", "titles");
  const kicker = el("div", "kicker");
  kicker.append(stateMark("waiting", true), document.createTextNode(card.confirm ? "Second question · strict" : "Waiting for your answer"));
  titles.append(kicker, el("h3", "", card.title));
  head.appendChild(titles);
  const esc = el("span", "esc");
  esc.append(key("Esc"), document.createTextNode("stops the task"));
  head.appendChild(esc);
  box.appendChild(head);
  const commandOnly = !card.diffs.length && card.command;
  // A line that says only what the diff's header says is not repeated above it.
  if (!commandOnly && !card.line_in_diff) box.appendChild(el("div", "what", card.line));
  if (card.facts.length) box.appendChild(el("div", "facts", card.facts.join(" · ")));
  if (card.label) {
    const tone = card.label_tone === "warning" ? " warning" : card.label_tone === "undo" ? " undo" : "";
    const review = el("div", "review" + tone);
    review.append(icon(card.label_tone === "warning" ? "warning" : card.label_tone === "undo" ? "undo" : "info", "small"), document.createTextNode(card.label));
    box.appendChild(review);
  }
  if (card.confirm) {
    box.classList.add("confirm");
    box.appendChild(el("p", "consequence", card.reason));
  }
  for (const note of card.notes) {
    const line = el("div", "notice warning");
    line.append(icon("warning", "small"), el("span", "", note));
    box.appendChild(line);
  }
  const body = el("div", "body");
  for (const file of card.diffs) body.appendChild(diff(file));
  if (!card.diffs.length && card.command) body.appendChild(output(card.command, card.command_kind, memory, "command" + card.id)).classList.add("labelled");
  box.appendChild(body);
  const reason = el("div", "reason");
  reason.appendChild(el("span", "", card.strict ? "Strict: a second question follows your yes." : ""));
  const more = el("button", "link-button", memory.details ? "Hide the full details" : "Show the full details");
  if (!card.confirm) more.appendChild(key("D"));
  more.addEventListener("click", () => { memory.details = !memory.details; rerender(memory.groupId); });
  reason.appendChild(more);
  box.appendChild(reason);
  if (memory.details) box.appendChild(el("pre", "details scroll", card.details));
  const answers = el("div", "answers");
  // The terminal's answers, in its words and with its keys: Yes, Yes for this session, No.
  answers.appendChild(answerButton(card, "once", card.confirm ? card.confirm_yes || "Yes, go ahead" : "Yes", "Y", card.confirm ? "primary danger" : "primary"));
  if (card.scopes.includes("session")) {
    const session = answerButton(card, "session", card.session_label, "S", "scope-session");
    session.addEventListener("pointerenter", () => box.classList.add("explain"));
    session.addEventListener("pointerleave", () => box.classList.remove("explain"));
    session.addEventListener("focus", () => box.classList.add("explain"));
    session.addEventListener("blur", () => box.classList.remove("explain"));
    answers.appendChild(session);
  }
  answers.appendChild(el("span", "grow"));
  answers.appendChild(answerButton(card, "deny", "No", "N", "refuse"));
  box.appendChild(answers);
  if (card.covers) box.appendChild(el("div", "covers", card.covers));
  if (card.early) box.appendChild(el("div", "early flash", "Too early: that press did not count. Read the question, then answer."));
  box.addEventListener("keydown", (event) => questionKey(event, card, memory));
  return box;
}

function questionKey(event, card, memory) {
  if (event.metaKey || event.ctrlKey || event.altKey) return;
  if (event.key === "Escape") { event.preventDefault(); send({ type: "stop" }); return; }
  // D shows the full details and hides them again, as d does in the terminal.
  if (event.key.toLowerCase() === "d" && !card.confirm) {
    event.preventDefault();
    if (!event.repeat) { memory.details = !memory.details; rerender(memory.groupId); }
    return;
  }
  const choice = { y: "once", s: "session", n: "deny" }[event.key.toLowerCase()];
  if (!choice || event.target.tagName === "BUTTON" && (event.key === "Enter" || event.key === " ")) return;
  event.preventDefault();
  if (event.repeat) return; // a held key never answers
  send({ type: "answer", id: card.id, choice, by: "key", key: event.key.toLowerCase() });
}

// The work of a turn: a line led by the pulsing gear while it works, a still
// summary when it is done, opening to its steps in place.
function seconds(value) {
  if (value < 1) return "less than a second";
  if (value < 60) return `${Math.round(value)} s`;
  return `${Math.floor(value / 60)} min ${String(Math.floor(value % 60)).padStart(2, "0")} s`;
}

function lowerFirst(text) {
  return text ? text[0].toLowerCase() + text.slice(1) : "";
}

function groupTitle(group) {
  if (group.state === "running") {
    const since = group.started_ms || group.received;
    const elapsed = since ? Math.max(0, (Date.now() - since) / 1000) : 0;
    return elapsed >= 1 ? `Working… ${seconds(elapsed)}` : "Working…";
  }
  return group.title;
}

function renderGroup(group) {
  const memory = memoryFor(group.id);
  memory.groupId = group.id;
  if (!group.received) group.received = Date.now();
  const node = el("div", "item work" + (group.folded ? "" : " open"));
  const listed = group.entries.filter((entry) => !(entry.kind === "approval" && entry.state === "open"));
  if (listed.length) {
    const line = el("button", "line");
    line.setAttribute("aria-expanded", group.folded ? "false" : "true");
    tip(line, group.details);
    if (group.state === "running") line.appendChild(gearSign());
    else if (group.state !== "done") line.appendChild(stateMark(group.state));
    const title = el("span", "title" + (group.state === "running" ? " working" : ""), groupTitle(group));
    if (group.state === "running") title.dataset.since = group.started_ms || group.received;
    line.appendChild(title);
    if (group.summary) line.appendChild(el("span", "summary", "· " + (group.state === "running" ? group.summary : lowerFirst(group.summary))));
    line.appendChild(icon("chevron", "small chev"));
    line.addEventListener("click", () => {
      if (!group.folded) {
        node.classList.remove("open");
        collapse(node.querySelector(":scope > .unfold"), () => send({ type: "fold", id: group.id }));
      } else {
        memory.animateGroup = true;
        send({ type: "fold", id: group.id });
      }
    });
    node.appendChild(line);
  }
  if (!group.folded && listed.length) {
    const steps = el("div", "steps");
    for (const entry of listed) steps.appendChild(entry.kind === "tool" ? renderStep(entry, memory, group) : renderAnswered(entry));
    const animate = Boolean(memory.animateGroup);
    memory.animateGroup = false;
    node.appendChild(unfold(steps, true, animate));
  } else if (group.folded) {
    // Folded, the task's line keeps what it read and ran; what it changed stays in
    // view, each change with its start.
    const changed = listed.filter((entry) => entry.kind === "tool" && entry.diffs.length);
    if (changed.length) {
      const steps = el("div", "steps changes");
      for (const entry of changed) steps.appendChild(renderStep(entry, memory, group));
      node.appendChild(steps);
    }
  }
  for (const entry of group.entries) {
    if (entry.kind === "approval" && entry.state === "open") node.appendChild(renderQuestion(entry, memory));
  }
  return node;
}

function renderNotice(item) {
  if (item.tone === "outcome") {
    const told = outcomeWords(item);
    const node = el("div", "item outcome " + told.state);
    // After a reply, the outcome is told in that reply's row.
    if (replyBefore(item)) { node.hidden = true; return node; }
    node.appendChild(stateMark(told.state, true));
    node.appendChild(el("strong", "", told.word));
    if (told.parts.length) node.appendChild(opensChanges(fit(el("span", "facts", told.parts.join("  ·  "))), item));
    const undo = undoButton(item, false);
    if (undo) node.appendChild(undo);
    return node;
  }
  const node = el("div", "item notice " + (item.tone || ""));
  node.appendChild(icon(item.tone === "warning" || item.tone === "error" ? "warning" : "info", "small"));
  node.appendChild(el("span", "", item.text));
  return node;
}

function renderCommand(item) {
  const node = el("div", "item command-result");
  node.appendChild(output(item.text || "(no output)", item.command || "Command", memoryFor(item.id), "out"));
  return node;
}

function renderProblem(item) {
  const node = el("div", "item problem");
  node.appendChild(el("h3", "", item.title));
  node.appendChild(el("p", "", item.text));
  if (item.command) {
    const next = el("div", "next");
    next.append(el("span", "", "$ " + item.command), copyButton(item.command, "Copy"));
    node.appendChild(next);
  }
  const actions = el("div", "actions");
  if (item.actions.includes("restart")) {
    const again = el("button", "btn primary plain", "Start again");
    again.addEventListener("click", () => { busy(again); send({ type: "restart" }); });
    actions.appendChild(again);
  }
  const folder = el("button", "btn plain" + (item.actions.includes("restart") ? "" : " primary"), "Choose a folder…");
  folder.addEventListener("click", () => send({ type: "choose_folder" }));
  actions.appendChild(folder);
  actions.appendChild(el("span", "grow"));
  const memory = memoryFor(item.id);
  if (item.details) {
    const more = el("button", "link-button", memory.printed ? "Hide what the runtime printed" : "Show what the runtime printed");
    more.addEventListener("click", () => { memory.printed = !memory.printed; rerender(item.id); });
    actions.appendChild(more);
  }
  node.appendChild(actions);
  if (memory.printed && item.details) node.appendChild(output(item.details, "", memory, "details"));
  return node;
}

function render(item) {
  switch (item.kind) {
    case "user": return renderUser(item);
    case "assistant": return renderAssistant(item);
    case "steps": return renderGroup(item);
    case "notice": return renderNotice(item);
    case "command": return renderCommand(item);
    case "problem": return renderProblem(item);
    case "docs": return renderDocs(item);
    default: { const node = el("div"); node.hidden = true; return node; }
  }
}

const column = () => document.getElementById("column");
const nodes = new Map();

function rerender(id) {
  const item = state.byId.get(id);
  const old = nodes.get(id);
  if (!item || !old) return;
  const fresh = render(item);
  fresh.dataset.id = id;
  const focus = focusPlace(old);
  old.replaceWith(fresh);
  nodes.set(id, fresh);
  if (focus) focusAgain(fresh, focus);
  if (item.kind === "assistant") markLast();
  watchQuestions();
}

// A new outcome: the reply before it takes it in its row, and an earlier outcome
// gives up its Undo (only the latest task can be undone from here).
function outcomeAdded(item) {
  for (const entry of state.items) {
    if (entry.kind !== "notice" || entry.tone !== "outcome" || !(entry.files || []).length) continue;
    const host = replyBefore(entry) || entry;
    if (entry !== item) rerender(host.id);
  }
  const reply = replyBefore(item);
  if (reply) rerender(reply.id);
}

// An item drawn again keeps the focus on the same control: found again by its
// tag, classes and place among its likes.
function focusPlace(root) {
  const active = document.activeElement;
  if (!active || active === root || !root.contains(active)) return null;
  if (active.dataset.recordStep) return { recordStep: active.dataset.recordStep };
  // The first class names the kind of control; later ones (open, on) may change.
  const selector = active.tagName.toLowerCase() + (active.classList[0] ? "." + CSS.escape(active.classList[0]) : "");
  return { selector, index: [...root.querySelectorAll(selector)].indexOf(active) };
}

function focusAgain(root, place) {
  if (place.recordStep) {
    const id = CSS.escape(place.recordStep);
    const control = root.querySelector(`[data-record-step="${id}"]`) || root.querySelector(`[data-step="${id}"]`);
    control?.focus({ preventScroll: true });
    return;
  }
  const again = root.querySelectorAll(place.selector)[place.index];
  if (again) again.focus({ preventScroll: true });
}

function addItem(item, animate) {
  state.byId.set(item.id, item);
  const node = render(item);
  node.dataset.id = item.id;
  if (animate) node.classList.add("enter");
  nodes.set(item.id, node);
  column().insertBefore(node, document.getElementById("waiting"));
}

function waitingRow() {
  let node = document.getElementById("waiting");
  if (!node) {
    node = el("div", "item waiting");
    node.id = "waiting";
    column().appendChild(node);
  }
  const text = state.status.waiting || "";
  node.hidden = !text;
  const held = text.startsWith("Paused");
  node.className = "item waiting" + (held ? " held" : state.status.waiting_long ? " slow" : "");
  node.replaceChildren();
  if (!text) return;
  const words = el("div", "words");
  words.appendChild(el("div", "", text.replace(" · ", held ? " " : "… ")));
  if (state.status.waiting_long) words.appendChild(el("div", "hint", "The model server may be busy or loading the model. Press Esc from the message box to stop."));
  node.append(state.status.waiting_long ? stateMark("waiting", true) : gearSign(), words);
}

// ------------------------------------------------------------------ times

function relative(ms, now = Date.now()) {
  const seconds_ = Math.max(0, (now - ms) / 1000);
  if (seconds_ < 60) return "now";
  if (seconds_ < 3600) return `${Math.floor(seconds_ / 60)} min`;
  const then = new Date(ms);
  const today = new Date(now);
  const midnight = (date) => new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  const days = Math.round((midnight(today) - midnight(then)) / 86_400_000);
  if (days === 0) return `${Math.floor(seconds_ / 3600)} h`;
  if (days === 1) return "Yesterday";
  if (days < 7) return then.toLocaleDateString([], { weekday: "short" });
  if (then.getFullYear() === today.getFullYear()) return then.toLocaleDateString([], { month: "short", day: "numeric" });
  return then.toLocaleDateString([], { year: "numeric", month: "short", day: "numeric" });
}

function dayOf(ms, now = Date.now()) {
  const then = new Date(ms);
  const today = new Date(now);
  const midnight = (date) => new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  const days = Math.round((midnight(today) - midnight(then)) / 86_400_000);
  if (days <= 0) return "Today";
  if (days === 1) return "Yesterday";
  if (days < 7) return "Previous 7 days";
  return "Older";
}

// A session's time in its row: what its group's label does not already say.
function rowTime(ms, now = Date.now()) {
  if (dayOf(ms, now) === "Yesterday") return new Date(ms).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return relative(ms, now);
}

// When something ended: the clock today and for half a day, the day before that.
function endTime(ms) {
  return dayOf(ms) === "Today" || Date.now() - ms < 43_200_000 ? clock(ms) : relative(ms);
}

// Live figures: the work line's seconds and how long ago sessions were used.
setInterval(() => {
  for (const node of document.querySelectorAll(".work .line .title[data-since]")) {
    const elapsed = (Date.now() - Number(node.dataset.since)) / 1000;
    node.textContent = elapsed >= 1 ? `Working… ${seconds(elapsed)}` : "Working…";
  }
}, 1000);
let listedDay = new Date().getDate();
setInterval(() => {
  // A new day moves sessions to other groups: the list is drawn again.
  if (new Date().getDate() !== listedDay) { listedDay = new Date().getDate(); renderSessions(); return; }
  for (const node of document.querySelectorAll("[data-modified]")) node.textContent = rowTime(Number(node.dataset.modified));
}, 30_000);

// ------------------------------------------------------------------ the frame

// One session column. In narrow windows the header becomes a vertical toolbar
// and the Sessions button opens the same list over the conversation.
function renderSidebar() {
  const side = document.getElementById("sidebar");
  side.replaceChildren();
  const rail = el("nav", "rail");
  rail.setAttribute("aria-label", "Gear Fifth");
  const brand = el("div", "brand");
  brand.append(mark(), el("span", "wordmark", "Gear Fifth"));
  rail.appendChild(brand);
  const toggle = iconButton("list", "Sessions", "", () => listOver(toggle.getAttribute("aria-expanded") !== "true"), "sessions");
  toggle.setAttribute("aria-controls", "session-list");
  toggle.setAttribute("aria-expanded", "false");
  rail.appendChild(toggle);
  rail.appendChild(iconButton("new", "New session", keysFor("newSession"), () => send({ type: "new_session" }), "new"));
  rail.appendChild(iconButton("search", "Search sessions", keysFor("search"), () => openPanel("search"), "find"));
  rail.appendChild(el("span", "grow"));
  const settingsButton = () => iconButton("settings", "Settings", keysFor("settings"), () => openSettings(), "settings-button");
  rail.appendChild(settingsButton());
  rail.appendChild(iconButton("sidebar", "Hide the sidebar", keysFor("sidebar"), () => setSidebar(false), "hide"));
  side.appendChild(rail);
  const column = el("div", "list");
  column.id = "session-list";
  const footer = el("div", "workspace");
  const folder = el("button", "folder");
  folder.setAttribute("aria-haspopup", "menu");
  folder.setAttribute("aria-expanded", "false");
  folder.append(icon("folder"), el("span", "name"), icon("down", "small caret-down"));
  folder.addEventListener("click", () => (folder.classList.contains("menu-open") ? closeMenus() : folderMenu(folder)));
  footer.append(folder, settingsButton());
  const fresh = el("button", "side-action new-session");
  fresh.append(icon("new"), el("span", "label", "New session"), el("kbd", "keys", keysFor("newSession")));
  fresh.addEventListener("click", () => { listOver(false); send({ type: "new_session" }); });
  column.appendChild(fresh);
  const search = el("label", "search");
  search.appendChild(icon("search"));
  const list = el("div", "scroll");
  list.id = "sessions";
  const field = el("input");
  field.placeholder = "Search sessions";
  field.setAttribute("aria-label", "Search sessions");
  field.value = state.query || "";
  const keys = el("kbd", "keys", keysFor("search"));
  const clear = iconButton("x", "Clear the search", "Esc", () => {
    field.value = "";
    field.dispatchEvent(new Event("input"));
    field.focus();
  }, "clear");
  let beforeSearch = 0;
  field.addEventListener("input", () => {
    if (!state.query) beforeSearch = list.scrollTop;
    state.query = field.value;
    clear.hidden = !field.value;
    keys.hidden = Boolean(field.value);
    renderSessions();
    list.scrollTop = field.value ? 0 : beforeSearch;
  });
  clear.hidden = !field.value;
  keys.hidden = Boolean(field.value);
  search.append(field, keys, clear);
  field.setAttribute("aria-controls", list.id);
  side.onkeydown = (event) => {
    if (event.defaultPrevented || event.isComposing || event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
    const row = event.target.closest(".session");
    const searchFocused = search.contains(event.target);
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      if (searchFocused && field.value) clear.click();
      else if (row && field.value) field.focus();
      else composer.area.focus({preventScroll: true});
      return;
    }
    if ((!row && !searchFocused) || !["ArrowDown", "ArrowUp"].includes(event.key)) return;
    event.preventDefault();
    const rows = [...list.querySelectorAll(".session")];
    const index = rows.indexOf(row);
    if (event.key === "ArrowUp" && index <= 0) {
      field.focus();
      return;
    }
    const next = rows[index + (event.key === "ArrowDown" ? 1 : -1)];
    next?.focus({preventScroll: true});
    next?.scrollIntoView({block: "nearest"});
  };
  column.append(search, list, footer);
  side.appendChild(column);
  renderFolder();
  renderSessions();
}

// The folder: its name below the sessions (its full path in its tooltip and menu),
// and the strip over the message box.
function renderFolder() {
  const full = state.status.folder_path || state.status.folder || "";
  const name = (state.status.folder || "").split("/").filter(Boolean).pop() || "";
  const head = document.querySelector("#sidebar .workspace .folder");
  if (head) {
    head.querySelector(".name").textContent = name || "No folder";
    tip(head, full || "No folder is open");
    head.setAttribute("aria-label", `Folder ${name || "not open"}: its path and another folder`);
  }
  if (!composer) return;
  composer.place.replaceChildren(icon("folder", "small"), el("span", "label", full || "Choose a folder"));
  tip(composer.place, full ? `${full} · open another folder` : "Open a folder", keysFor("folder"));
}

function folderMenu(anchor) {
  const full = state.status.folder_path || state.status.folder || "";
  anchor.classList.add("menu-open");
  anchor.setAttribute("aria-expanded", "true");
  openMenu({
    anchor, placement: "up", title: full || "No folder is open", titleClass: "path",
    onClose: () => {
      anchor.classList.remove("menu-open");
      anchor.setAttribute("aria-expanded", "false");
    },
    entries: [
      { title: "Open another folder…", icon: "folder", hint: keysFor("folder"), run: () => send({ type: "choose_folder" }) },
      { title: "Copy the folder's path", icon: "copy", disabled: !full, run: () => send({ type: "copy", text: full }) },
    ],
  });
}

function sessionMenu(row, anchor, at, here) {
  const owner = anchor.closest(".session");
  if (owner) owner.classList.add("menu-open");
  if (here) anchor.classList.add("menu-open");
  openMenu({
    anchor: at ? null : anchor, at, placement: "down",
    onClose: () => { if (owner) owner.classList.remove("menu-open"); anchor.classList.remove("menu-open"); },
    entries: [
      ...(here ? [] : [{ title: "Open", icon: "open", run: () => send({ type: "open_session", id: row.id }), disabled: row.id === state.sessions.current }]),
      { title: "Open a copy", sub: "A new session that starts from this one", icon: "new", run: () => send({ type: "fork", id: row.id }) },
      "-",
      { title: "Copy the session ID", icon: "copy", run: () => send({ type: "copy", text: row.id }) },
      { title: "Copy the export command", sub: `gearfifth export ${row.id} …`, icon: "command", run: () => send({ type: "copy", text: `gearfifth export ${row.id} --output conversation.md` }) },
      { title: "Copy the delete command", sub: "Deleting happens in the terminal", icon: "command", run: () => send({ type: "copy", text: `gearfifth sessions --delete ${row.id}` }) },
    ],
  });
}

// What the open session is doing, quietly in its row: the turning gear while it
// works, an amber dot while a question waits, a red mark after a failed task.
// Done is the usual end and has no mark.
const LIVE = { running: "Working", waiting: "Waiting for your answer", failed: "The last task failed" };

// A session's title is Python's (``task_title``): the first sentence or line of its
// first message. The top bar, the list and the window's title say the same words.
function sessionTitle(row) {
  return row.title || "Untitled session";
}

// A title that is too long for its place is cut after a whole word, with an ellipsis;
// its full words show in its tooltip. A single long word is left to the ellipsis of CSS.
function fitWords(node, text, width = node.clientWidth, meter = null) {
  node.textContent = text;
  delete node.dataset.cut;
  const fits = candidate => {
    if (meter) return meter.measureText(candidate).width <= width + 1;
    node.textContent = candidate;
    return node.scrollWidth <= width + 1;
  };
  if (fits(text)) return;
  const words = text.split(" ");
  const shortened = (count) => words.slice(0, count).join(" ").replace(/[\s,;:.-]+$/, "") + "…";
  let low = 1, high = words.length - 1, best = 0;
  while (low <= high) {
    const middle = (low + high) >> 1;
    if (fits(shortened(middle))) { best = middle; low = middle + 1; } else high = middle - 1;
  }
  node.textContent = best ? shortened(best) : text;
  if (best) node.dataset.cut = "1";
}

function commonStart(value, other) {
  let length = 0;
  for (const character of value) {
    if (!other.startsWith(character, length)) break;
    length += character.length;
  }
  return length;
}

function titleDifference(name, other, common) {
  const prefix = name.slice(0, common);
  const word = prefix.match(/[\p{L}\p{M}\p{N}]+$/u)?.[0] || "";
  const start = common - word.length;
  const reversed = text => Array.from(text).reverse().join("");
  const sharedEnd = Math.min(name.length - common, commonStart(reversed(name), reversed(other)));
  let end = name.length - sharedEnd;
  const changed = name.slice(common, end).trim();
  end += name.slice(end).match(/^[\p{L}\p{M}\p{N}]+/u)?.[0].length || 0;
  return { context: name.slice(0, start), detail: name.slice(start, end).trim(),
    rest: name.slice(end).trim(), changed };
}

function splitSessionTitle({node, width, context, detail, rest, changed, qualifier, isId}, meter) {
  const measured = text => meter.measureText(text).width;
  const separator = isId ? "·" : "…";
  const room = width - measured(separator) - 12; // Two gaps and rounding at non-integer zoom.
  const words = context.match(/[\p{L}\p{M}\p{N}]+/gu) || [];
  let lead = qualifier || words[0] || "";
  if (changed && measured(detail) > room) detail = changed;
  if (measured(lead + detail) > room) lead = "";
  const required = detail;
  // Optional English context can end just before its noun. Keep the identifying words intact.
  const unfinished = /\s+(?:a|an|the|after|before|for|from|in|into|of|on|to|with)$/iu;
  if (rest && !isId && !qualifier) {
    for (const word of rest.split(/\s+/)) {
      const longer = detail + " " + word;
      if (measured(longer) + measured(lead) > room) break;
      detail = longer;
    }
    if (detail !== required && !detail.endsWith(rest)) detail = detail.replace(unfinished, "");
  }
  if (!qualifier && lead) {
    let longer = lead;
    for (const word of words.slice(1)) {
      longer += " " + word;
      if (measured(longer) > Math.min(room - measured(detail), room * 0.55)) break;
      lead = longer;
    }
    if (lead !== words[0]) lead = lead.replace(unfinished, "");
  }
  const tail = el("span", "session-detail", detail);
  if (isId) tail.classList.add("session-id");
  const label = [el("span", "session-separator", separator), tail];
  if (lead) label.unshift(el("span", "session-context", lead));
  node.replaceChildren(...label);
  node.dataset.cut = "1";
}

// A search may match words beyond the ellipsis, or the ID instead of the title.
// Keep the usual distinguishing text when it already contains the match.
function showSessionMatch({node, width}, query, meter) {
  const parts = node.children.length ? [...node.children] : [node];
  const visible = parts.find(part => part.textContent.toLowerCase().includes(query));
  if (visible && meter.measureText(visible.textContent).width <= width + 1) {
    visible.replaceChildren(marked(visible.textContent, query));
    return;
  }
  const title = node.dataset.words;
  const isId = !title.toLowerCase().includes(query);
  const source = isId ? node.parentElement.dataset.session : title;
  const start = source.toLowerCase().indexOf(query);
  if (start < 0) return;
  const end = start + query.length;
  const hit = source.slice(start, end);
  const after = source.slice(end).match(/^\S*/u)[0];
  const before = source.slice(0, start).match(/\S*$/u)[0];
  let detail = before + hit + after;
  let context = source.slice(0, start - before.length).trim();
  if (isId) context = title;
  else {
    // Keep nearby words, with room for the opening of the title before the ellipsis.
    const words = context.split(/\s+/);
    while (words.length > 1) {
      const longer = words.at(-1) + " " + detail;
      if (meter.measureText(longer).width > width * 0.58) break;
      detail = longer;
      words.pop();
    }
    context = words.join(" ");
  }
  splitSessionTitle({
    node, width, isId, context, detail, changed: hit, rest: source.slice(end + after.length).trim(),
  }, meter);
  const tail = node.querySelector(".session-detail");
  tail.replaceChildren(marked(tail.textContent, query));
  if (isId) {
    node.parentElement.setAttribute("aria-description", source);
    fit(node, title + " · " + source);
  }
}

function fitTitles() {
  const top = document.querySelector("#topbar .title");
  if (top?.dataset.words) fitWords(top, top.dataset.words);
  const boxes = Array.from(document.querySelectorAll("#sessions .session .title"), node => ({node, width: node.clientWidth}));
  const visible = boxes.filter(box => box.width);
  if (!visible.length) return;
  const meter = document.createElement("canvas").getContext("2d");
  meter.font = getComputedStyle(visible[0].node).font;
  const names = new Map();
  for (const box of visible) {
    const {node, width} = box;
    const name = node.dataset.words;
    fitWords(node, name, width, meter);
    if (!names.has(name)) names.set(name, []);
    names.get(name).push(box);
  }
  const cues = [];
  // In sorted names, one of the two neighbours has the longest shared prefix.
  // The displayed list keeps its usual chronological order.
  const sorted = [...names.keys()].sort();
  sorted.forEach((name, index) => {
    const boxes = names.get(name);
    if (boxes.length > 1) {
      const ids = boxes.map(box => box.node.parentElement.dataset.session);
      const longest = Math.max(...ids.map(id => id.length));
      let width = 4;
      while (width < longest && new Set(ids.map(id => id.slice(-width))).size < ids.length) width++;
      boxes.forEach((box, i) => {
        const id = ids[i];
        cues.push({...box, context: name, detail: id.slice(-width), isId: true});
        box.node.parentElement.setAttribute("aria-description", id);
      });
      return;
    }
    const box = boxes[0], node = box.node;
    if (!node.dataset.cut && meter.measureText(name).width <= box.width + 1) return;
    const previous = sorted[index - 1] || "", next = sorted[index + 1] || "";
    const before = commonStart(name, previous), after = commonStart(name, next);
    const common = Math.max(before, after);
    if (!common) return;
    if (node.dataset.cut) {
      if (common < node.textContent.length - 1) return;
    } else if (meter.measureText(name.slice(0, common)).width <= box.width) return;
    const cue = titleDifference(name, before >= after ? previous : next, common);
    if (cue.detail) cues.push({...box, ...cue});
  });
  // A qualifier such as a region can be needed when several families reuse a batch number.
  const repeated = new Map();
  for (const cue of cues) {
    if (!repeated.has(cue.detail)) repeated.set(cue.detail, []);
    repeated.get(cue.detail).push(cue);
  }
  for (const group of repeated.values()) {
    if (group.length > 1) {
      group.sort((a, b) => a.context < b.context ? -1 : a.context > b.context ? 1 : 0);
      group.forEach((cue, i) => {
        const left = group[i - 1]?.context || "", right = group[i + 1]?.context || "";
        const before = commonStart(cue.context, left), after = commonStart(cue.context, right);
        cue.qualifier = titleDifference(cue.context, before >= after ? left : right, Math.max(before, after)).detail;
      });
    }
    for (const cue of group) splitSessionTitle(cue, meter);
  }
  const query = (state.query || "").trim().toLowerCase();
  if (query) for (const box of visible) showSessionMatch(box, query, meter);
}

function sessionButton(row) {
  const current = row.id === state.sessions.current;
  const live = current ? state.sessions.state : "";
  const button = el("div", "session" + (current ? " current" : "") + (live in LIVE ? " " + live : ""));
  button.tabIndex = 0;
  button.setAttribute("role", "button");
  button.dataset.session = row.id;
  if (current) button.setAttribute("aria-current", "true");
  const name = sessionTitle(row);
  button.setAttribute("aria-label", name + (current ? ", open" : "") + (live in LIVE ? `, ${LIVE[live].toLowerCase()}` : ""));
  const title = fit(el("span", "title", name), `${name} · ${plural(row.tasks || 0, "task")}`);
  title.dataset.words = name;
  const trailing = el("span", "session-meta");
  button.appendChild(title);
  // A live status stays readable while the actions take the timestamp's place.
  if (live === "running") button.appendChild(tip(gearSign("turning"), LIVE.running));
  else if (live in LIVE) button.appendChild(tip(stateMark(live, true), LIVE[live]));
  button.appendChild(trailing);
  if (live !== "running" && live !== "waiting") {
    if (row.modified) {
      const when = el("span", "meta", rowTime(row.modified));
      when.dataset.modified = row.modified;
      trailing.appendChild(when);
    } else if (row.when) {
      trailing.appendChild(el("span", "meta", row.when));
    }
  }
  const more = iconButton("more", "Session actions", "", () => sessionMenu(row, more), "more-actions");
  more.setAttribute("aria-haspopup", "menu");
  more.setAttribute("aria-label", "Actions for " + name);
  button.appendChild(more);
  const open = () => { listOver(false); send({ type: "open_session", id: row.id }); };
  button.addEventListener("click", open);
  button.addEventListener("keydown", (event) => {
    if (event.target !== button) return;
    if (event.key === "Enter" || event.key === " ") { event.preventDefault(); open(); }
  });
  button.row = row;
  return button;
}

function emptyList(list, title, words, action) {
  const box = el("div", "list-empty");
  box.append(mark("faint"), el("div", "title", title), el("div", "words", words));
  if (action) box.appendChild(action);
  list.appendChild(box);
}

function renderSessions() {
  const list = document.getElementById("sessions");
  if (!list) return;
  const focused = list.contains(document.activeElement) ? document.activeElement : null;
  const focusedRow = focused?.closest("[data-session]")?.dataset.session;
  list.replaceChildren();
  const sessions = state.sessions;
  if (sessions.loading && !sessions.rows.length) {
    for (let i = 0; i < 6; i++) list.appendChild(el("div", "skeleton" + (i % 2 ? " short" : "")));
    return;
  }
  const query = (state.query || "").trim().toLowerCase();
  const rows = sessions.rows.filter((row) => !query
    || sessionTitle(row).toLowerCase().includes(query) || row.id.toLowerCase().includes(query));
  let group;
  for (const row of rows) {
    const label = row.modified ? dayOf(row.modified) : "Older";
    if (group?.dataset.day !== label) {
      group = el("div", "session-group");
      group.dataset.day = label;
      group.appendChild(el("h3", "day", label));
      list.appendChild(group);
    }
    group.appendChild(sessionButton(row));
  }
  if (rows.length) {
    fitTitles();
    if (focusedRow) {
      const row = list.querySelector(`[data-session="${CSS.escape(focusedRow)}"]`);
      const target = focused.classList.contains("more-actions") ? row?.querySelector(".more-actions") : row;
      target?.focus({preventScroll: true});
    }
    return;
  }
  if (sessions.message) {
    const again = el("button", "btn plain", "Try again");
    again.addEventListener("click", () => { busy(again); send({ type: "refresh_sessions" }); });
    emptyList(list, "Sessions could not be listed", "The list of this folder's sessions did not load.", again);
  } else if (query) {
    const clear = el("button", "link-button", "Clear the search");
    clear.addEventListener("click", () => document.querySelector("#sidebar .search .clear").click());
    emptyList(list, "No session matches", `Nothing here mentions “${state.query.trim()}”.`, clear);
  } else {
    emptyList(list, "No sessions here yet", "A session you start in this folder is listed here.");
  }
}

function renderTopbar() {
  const bar = document.getElementById("topbar");
  const had = bar.contains(document.activeElement) ? document.activeElement.dataset.key : "";
  bar.replaceChildren();
  if (state.sidebarOpen === false) bar.appendChild(iconButton("sidebar", "Show the sidebar", keysFor("sidebar"), () => setSidebar(true)));
  bar.classList.toggle("lead", state.sidebarOpen === false);
  // The session's name, quiet; nothing on the start screen.
  const named = (state.sessions && state.sessions.rows || []).find((row) => row.id === state.sessions.current);
  const name = (state.sessions && state.sessions.title) || "";
  const title = el("div", "title", isEmpty() ? "" : name);
  if (title.textContent) { fit(title, name); title.dataset.words = name; }
  bar.appendChild(title);
  const work = state.work || {};
  const onTimelines = work.open && work.view === "timelines";
  const timeline = el("button", "chip-button timelines-entry");
  timeline.dataset.key = "timelines";
  timeline.setAttribute("aria-expanded", String(Boolean(onTimelines)));
  if (onTimelines) timeline.setAttribute("aria-controls", "work");
  timeline.setAttribute("aria-keyshortcuts", "F4");
  tip(timeline, onTimelines ? "Close timelines" : "Open timelines", onTimelines ? "" : "F4");
  timeline.append(icon("timeline", "small"), document.createTextNode("Timelines"));
  timeline.addEventListener("click", onTimelines ? () => send({ type: "work_close" }) : openTimelines);
  bar.appendChild(timeline);
  const current = state.sessions && state.sessions.current;
  if (current && !isEmpty()) {
    const row = (named && { ...named }) || { id: current, title: name };
    const more = iconButton("more", "Session actions", "", () => {
      if (more.classList.contains("menu-open")) closeMenus();
      else sessionMenu(row, more, null, true);
    }, "large session-actions");
    bar.appendChild(more);
  }
  bar.appendChild(iconButton("search", "Commands and actions", keysFor("palette"), openPalette, "large"));
  // A closed panel with something in it says so with a dot on its button.
  const waiting = !work.open && Boolean((work.changes || []).length || (work.plan || []).length || (work.jobs || []).some((job) => job.active));
  const words = work.open ? "Hide the work panel" : waiting ? "Show the work panel: it has the plan or changes" : "Show the work panel";
  bar.appendChild(iconButton("panel", words, keysFor("work"), () => send({ type: "work", view: "" }), "large" + (work.open ? " on" : "") + (waiting ? " has-work" : "")));
  if (title.dataset.words) fitWords(title, name);
  // Drawn again, the bar keeps the focus on the same control.
  const again = had && bar.querySelector(`[data-key="${had}"]`);
  if (again) again.focus({ preventScroll: true });
}

function ringFigure(ratio, size, stroke, usage = ratio) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const r = size / 2 - stroke;
  svg.setAttribute("viewBox", `0 0 ${size} ${size}`);
  svg.setAttribute("width", size);
  svg.setAttribute("height", size);
  const track = document.createElementNS("http://www.w3.org/2000/svg", "circle");
  for (const [k, v] of Object.entries({ cx: size / 2, cy: size / 2, r, fill: "none", stroke: "var(--line-strong)", "stroke-width": stroke })) track.setAttribute(k, v);
  const used = document.createElementNS("http://www.w3.org/2000/svg", "circle");
  const length = 2 * Math.PI * r;
  const colour = usage >= 0.9 ? "var(--red)" : usage >= 0.7 ? "var(--amber)" : "var(--accent)";
  for (const [k, v] of Object.entries({ cx: size / 2, cy: size / 2, r, fill: "none", stroke: colour, "stroke-width": stroke, "stroke-linecap": "round", "stroke-dasharray": `${Math.max(0.5, length * ratio)} ${length}`, transform: `rotate(-90 ${size / 2} ${size / 2})` })) used.setAttribute(k, v);
  svg.append(track, used);
  return svg;
}

function compact(value) {
  if (value >= 1_000_000) return (value / 1_000_000).toFixed(1).replace(/\.0$/, "") + "M";
  if (value >= 1000) return (value / 1000).toFixed(1).replace(/\.0$/, "") + "k";
  return String(value);
}

// ------------------------------------------------------------------ the message box

let composer = null;

function draftChanged() {
  slashMenu();
  composer.hints.classList.toggle("away", Boolean(composer.area.value));
  updateSend();
}

function buildComposer() {
  const box = el("div", "composer");
  const area = el("textarea");
  area.rows = 1;
  area.spellcheck = true;
  area.setAttribute("aria-label", "Message");
  area.addEventListener("input", () => {
    // A branch switch may save this session's draft on the very next intent.
    send({ type: "draft", text: area.value });
    draftChanged();
  });
  area.addEventListener("focus", () => box.classList.add("focus"));
  area.addEventListener("blur", () => box.classList.remove("focus"));
  area.addEventListener("keydown", composerKey);
  box.appendChild(area);
  const attach = el("button", "chip attach");
  attach.setAttribute("aria-label", "Attach files");
  tip(attach, "Attach files");
  attach.append(icon("clip", "small"));
  attach.addEventListener("mousedown", (event) => event.preventDefault());
  attach.addEventListener("click", () => send({ type: "attach_files" }));
  box.appendChild(attach);
  const row = el("div", "bar");
  const mode = el("button", "chip mode");
  tip(mode, "Mode", "Tab");
  mode.addEventListener("click", () => (mode.classList.contains("menu-open") ? closeMenus() : modeMenu(mode)));
  mode.addEventListener("keydown", (event) => { if (event.key === "ArrowUp") { event.preventDefault(); modeMenu(mode); } });
  const auto = el("button", "chip approval");
  tip(auto, "Permissions: Ask, Auto or Sandbox, and strict checks", "⇧Tab");
  auto.addEventListener("click", () => (auto.classList.contains("menu-open") ? closeMenus() : approvalMenu(auto)));
  auto.addEventListener("keydown", (event) => { if (event.key === "ArrowUp") { event.preventDefault(); approvalMenu(auto); } });
  const model = el("button", "chip model");
  tip(model, "Choose a model", keysFor("model"));
  model.addEventListener("click", () => (chooser ? closeMenus() : send({ type: "models" })));
  model.addEventListener("keydown", (event) => { if (event.key === "ArrowUp") { event.preventDefault(); send({ type: "models" }); } });
  const status = el("div", "status-line");
  const hints = el("div", "hints");
  // Where the work runs: the folder, and a way to another one.
  const where = el("div", "where");
  const place = el("button", "place");
  place.addEventListener("click", () => send({ type: "choose_folder" }));
  place.addEventListener("mousedown", (event) => event.preventDefault());
  where.append(place, el("span", "grow"), status, hints);
  const sendButton = el("button", "send");
  sendButton.addEventListener("click", () => {
    if (sendButton.classList.contains("stop")) send({ type: "stop" });
    else submit();
  });
  const back = el("button", "chip back");
  tip(back, "Back to the mode you were in, as /docs does");
  back.addEventListener("click", () => send({ type: "leave_docs" }));
  // The context the last task used: a small ring; click for details.
  const context = el("button", "chip context");
  context.dataset.key = "context";
  context.hidden = true;
  context.addEventListener("click", openContext);
  context.addEventListener("mousedown", (event) => event.preventDefault());
  row.append(mode, back, auto, el("span", "grow"), context, model, sendButton);
  box.appendChild(row);
  // A press on the box's own buttons leaves the focus in the box, as the person
  // goes on typing there (the keyboard still reaches every button with Tab).
  sendButton.addEventListener("mousedown", (event) => event.preventDefault());
  // A click on the box outside the text puts the caret in the text.
  box.addEventListener("mousedown", (event) => {
    if (event.target === box || event.target === row || event.target.classList.contains("grow")) {
      event.preventDefault();
      area.focus();
    }
  });
  composer = { box, where, row, place, area, attach, mode, auto, back, context, model, status, hints, send: sendButton, strict: auto };
  return box;
}

function submit() {
  const text = composer.area.value;
  if (!text.trim() || !(state.controls.can_send || state.controls.starting)) return;
  send({ type: "send", text });
}

function composerKey(event) {
  const area = composer.area;
  if (slashKey(event)) return;
  if (controlLetter(event) === "j") {
    // A new line, as in the terminal; Shift+Enter adds one too.
    event.preventDefault();
    if (!document.execCommand("insertText", false, "\n")) {
      area.setRangeText("\n", area.selectionStart, area.selectionEnd, "end");
      area.dispatchEvent(new Event("input"));
    }
  } else if (event.key === "Enter" && !event.shiftKey && !event.altKey && !event.isComposing) {
    event.preventDefault();
    submit();
  } else if (event.key === "Escape") {
    event.preventDefault();
    if (!event.repeat) send({ type: "stop" });
  } else if (event.key === "Tab" && event.shiftKey) {
    event.preventDefault();
    send({ type: "approval", mode: NEXT_APPROVAL[state.status.approval || "ask"] });
  } else if (event.key === "Tab" && !event.shiftKey && !area.value) {
    event.preventDefault();
    const modes = state.controls.modes || [];
    const next = modes[(modes.indexOf(state.status.mode) + 1) % modes.length];
    if (next && state.controls.can_switch) send({ type: "mode", mode: next });
  } else if (event.key === "ArrowUp" && area.selectionStart === 0 && area.selectionEnd === 0) {
    event.preventDefault();
    send({ type: "older", text: area.value });
  } else if (event.key === "ArrowDown" && area.selectionStart === area.value.length && !area.value.slice(area.selectionStart).includes("\n")) {
    send({ type: "newer" });
  }
}

function updateSend() {
  if (!composer) return;
  const button = composer.send;
  const stopping = state.controls.busy && !composer.area.value.trim();
  const working = stopping && !state.controls.task_running;
  button.classList.toggle("stop", stopping);
  button.classList.toggle("busy", working);
  button.replaceChildren(icon(stopping ? "stop" : "send"));
  tip(button, stopping ? "Stop" : state.controls.send_label || "Send", stopping ? "Esc" : "⏎");
  button.setAttribute("aria-label", stopping ? "Stop" : state.controls.send_label || "Send");
  button.disabled = stopping ? false : !((state.controls.can_send || state.controls.starting) && composer.area.value.trim());
  if (state.controls.queued) button.classList.add("busy");
  // A button that goes away under the focus hands it to the box.
  if (button.disabled && document.activeElement === button) composer.area.focus({ preventScroll: true });
}

function renderComposer() {
  if (!composer) return;
  const { area, mode, auto, model, status, hints } = composer;
  const controls = state.controls;
  composer.attach.disabled = !controls.ready || controls.question_open;
  const current = state.status.mode || "";
  mode.replaceChildren(icon(MODE_ICONS[current] || "mode", "small"), el("span", "label", MODE_NAMES[current] || "Mode"), icon("down", "small caret-down"));
  mode.disabled = !controls.can_switch;
  const approval = APPROVALS[state.status.approval] ? state.status.approval : "ask";
  // Strict checks apply to Ask and Auto; Sandbox asks nothing.
  const isStrict = Boolean(state.status.strict) && approval !== "sandbox";
  // Only Auto, which asks least on this computer, has the warning colour.
  auto.className = "chip approval" + (approval === "auto" ? " auto" : "") + (isStrict ? " strict strict-on" : "");
  auto.replaceChildren(icon(APPROVALS[approval].icon, "small"), el("span", "label", APPROVALS[approval].title));
  if (isStrict) auto.appendChild(el("span", "badge", "· Strict"));
  auto.appendChild(icon("down", "small caret-down"));
  auto.disabled = !controls.can_switch;
  composer.back.hidden = current !== "docs";
  composer.back.replaceChildren(icon("undo", "small"), el("span", "label", "Leave docs mode"));
  composer.back.disabled = !controls.can_switch;
  model.replaceChildren(icon("model", "small"), fit(el("span", "label", state.status.model || (controls.ready ? "No model" : "Model")), (state.status.provider ? state.status.provider + " · " : "") + (state.status.model || "")), icon("down", "small caret-down"));
  model.disabled = !controls.can_switch;
  area.placeholder = placeholder();
  status.replaceChildren();
  hints.replaceChildren();
  if (!controls.question_open) {
    const pairs = controls.task_running ? [["⏎", "sends a correction"], ["Esc", "stops"]] : [["⏎", "send"], ["⇧⏎", "new line"], ["/", "commands"]];
    for (const [k, words] of pairs) {
      const hint = el("span");
      hint.append(key(k), document.createTextNode(words));
      hints.appendChild(hint);
    }
  }
  hints.classList.toggle("away", Boolean(area.value));
  renderContext();
  // The status line sits in the strip on the start screen, in the box's own row
  // in a running session (which has no strip).
  if (isEmpty()) { if (status.parentNode !== composer.where) composer.where.insertBefore(status, hints); }
  else if (status.parentNode !== composer.row) composer.row.insertBefore(status, auto.nextSibling);
  // While the runtime starts, the box says so, and that a message waits for it.
  status.classList.toggle("quiet", Boolean(controls.starting));
  if (controls.starting) {
    hints.replaceChildren();
    status.append(stateMark("running", true), el("span", "", controls.queued ? "Sends when Gear Fifth is ready" : "Starting Gear Fifth…"));
  }
  updateSend();
  requestAnimationFrame(fitHints);
}

// The context ring: the share of the model's window the last task used (or its
// size, when the window is not known); a click opens the context report.
function renderContext() {
  const button = composer.context;
  const tokens = state.status.context_tokens;
  button.hidden = tokens === null || tokens === undefined;
  if (button.hidden) return;
  const windowSize = state.status.context_window;
  const ratio = windowSize ? Math.min(1, tokens / windowSize) : 0;
  const words = windowSize ? `Context used by the last task: ${tokens.toLocaleString()} of ${windowSize.toLocaleString()} tokens` : `Context used by the last task: ${tokens.toLocaleString()} tokens`;
  tip(button, words + " · show context details");
  button.setAttribute("aria-label", words);
  // A ring only where the window is known; the count in the terminal's words
  // (presentation.token_words): "3.4k of 1M tokens", or "1.3k tokens".
  button.replaceChildren(...(windowSize ? [ringFigure(ratio, 16, 2)] : []), el("span", "", windowSize ? `${compact(tokens)} of ${compact(windowSize)} tokens` : `${compact(tokens)} tokens`));
}

// Hints that do not fit step aside one by one from the end, never cut mid-word.
// In a narrow box the context's figure gives way before the model's name does.
function fitHints() {
  if (!composer) return;
  const named = composer.model.querySelector(".label");
  composer.context.classList.remove("squeezed");
  if (named && named.scrollWidth > named.clientWidth + 1 && named.clientWidth < 96) composer.context.classList.add("squeezed");
  const hints = composer.hints;
  for (const hint of hints.children) hint.hidden = false;
  const spans_ = Array.from(hints.children);
  while (spans_.length && hints.scrollWidth > hints.clientWidth + 1) spans_.pop().hidden = true;
}
window.addEventListener("resize", () => requestAnimationFrame(fitHints));

function folderName() {
  return (state.status.folder || "").split("/").filter(Boolean).pop() || "this folder";
}

function placeholder() {
  const controls = state.controls;
  if (!controls.ready || controls.busy || controls.question_open) return controls.placeholder || "";
  const mode = state.status.mode;
  if (mode === "docs") return `Ask about the documents in ${folderName()}…`;
  if (isEmpty()) return "Describe your task…";
  if (mode === "plan") return "Ask a question or describe what to plan next…";
  if (mode === "tdd") return "Describe the behaviour to test next…";
  return "Describe what to do next…";
}

function modeMenu(anchor) {
  const modes = (state.controls.modes || []).slice();
  const entries = modes.map((mode) => ({
    title: MODE_NAMES[mode] || mode, sub: state.modes[mode] || "", icon: MODE_ICONS[mode] || "mode",
    tick: mode === state.status.mode, run: () => send({ type: "mode", mode }),
  }));
  // Docs mode is turned on and off with /docs, typed in the message box.
  openMenu({ anchor, placement: "up", entries, title: "Mode" });
}

// The three permissions, each with one plain line. Shift-Tab switches between Ask and
// Auto; Sandbox is chosen here by name.
const APPROVALS = {
  ask: { title: "Ask", sub: "Asks before every change or command", icon: "shield" },
  auto: { title: "Auto", sub: "Runs locally and asks about destructive or unknown actions", icon: "bolt" },
  sandbox: { title: "Sandbox", sub: "Never asks; commands run in the OS sandbox, which can change only this folder", icon: "sandbox" },
};
const NEXT_APPROVAL = { ask: "auto", auto: "ask", sandbox: "ask" };

function approvalMenu(anchor) {
  const current = APPROVALS[state.status.approval] ? state.status.approval : "ask";
  const strict = Boolean(state.status.strict);
  const toggle = el("button", "switch" + (strict ? " on danger" : ""));
  toggle.setAttribute("role", "switch");
  toggle.setAttribute("aria-checked", strict ? "true" : "false");
  toggle.setAttribute("aria-label", "Strict checks");
  toggle.appendChild(el("i"));
  openMenu({
    anchor, placement: "up", title: "Permissions",
    entries: [
      ...Object.entries(APPROVALS).map(([mode, entry]) => ({ ...entry, warn: mode === "auto", tick: mode === current, hint: "⇧Tab", run: () => send({ type: "approval", mode }) })),
      "-",
      { title: "Strict checks", sub: current === "sandbox" ? "Applies on Ask and Auto; Sandbox asks nothing" : strict ? "Asks twice before what cannot be undone" : "Asks once before what cannot be undone", icon: "strict", control: toggle, keep: true, run: () => send({ type: "strict", on: !strict }) },
    ],
  });
}

// ------------------------------------------------------------------ menus

// Every floating list: a menu, the palette, the model chooser. Rows are buttons;
// one highlight follows the pointer and the arrow keys alike, wraps at the ends;
// typing filters and marks the match; Enter runs; Esc closes.
class Picklist {
  constructor(list) {
    this.list = list;
    this.rows = [];
    this.active = -1;
    list.addEventListener("pointermove", (event) => {
      const row = event.target.closest(".entry");
      const index = this.rows.indexOf(row);
      if (index >= 0 && index !== this.active && !row.disabled) this.set(index, false);
    });
  }
  clear() { this.list.replaceChildren(); this.rows = []; this.active = -1; }
  add(row, run, target) {
    row.tabIndex = -1;
    row.run = run;
    row.addEventListener("click", (event) => { event.stopPropagation(); if (!row.disabled) run(); });
    this.rows.push(row);
    (target || this.list).appendChild(row);
    return row;
  }
  usable() { return this.rows.map((row, index) => [row, index]).filter(([row]) => !row.disabled).map(([, index]) => index); }
  set(index, scroll = true) {
    if (this.rows[this.active]) this.rows[this.active].classList.remove("active");
    this.active = index;
    const row = this.rows[index];
    if (!row) return;
    row.classList.add("active");
    if (scroll) row.scrollIntoView({ block: "nearest" });
  }
  first() { const usable = this.usable(); this.set(usable.length ? usable[0] : -1); }
  move(step) {
    const usable = this.usable();
    if (!usable.length) return;
    const at = usable.indexOf(this.active);
    const next = at < 0 ? (step > 0 ? 0 : usable.length - 1) : (at + step + usable.length) % usable.length;
    this.set(usable[next]);
  }
  key(event) {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") { event.preventDefault(); this.move(event.key === "ArrowDown" ? 1 : -1); return true; }
    if (event.key === "Home" || event.key === "End") { const usable = this.usable(); if (usable.length) { event.preventDefault(); this.set(event.key === "Home" ? usable[0] : usable[usable.length - 1]); return true; } }
    if (event.key === "Enter") {
      const row = this.rows[this.active];
      if (row && !row.disabled) { event.preventDefault(); row.run(); return true; }
    }
    return false;
  }
}

// How well typed text matches: 3 at the start, 2 inside, 1 for its letters in order
// (only where ``loose``, as in names), else 0.
function score(text, query, loose = true) {
  text = text.toLowerCase();
  const at = text.indexOf(query);
  if (at === 0) return 3;
  if (at > 0) return 2;
  if (!loose) return 0;
  let from = 0;
  for (const char of query) {
    from = text.indexOf(char, from);
    if (from < 0) return 0;
    from += 1;
  }
  return 1;
}

// The words with the part that matches the typed text marked.
function marked(text, query) {
  const fragment = document.createDocumentFragment();
  if (!query) { fragment.appendChild(document.createTextNode(text)); return fragment; }
  const lower = text.toLowerCase();
  const at = lower.indexOf(query);
  if (at >= 0) {
    fragment.append(document.createTextNode(text.slice(0, at)), el("mark", "", text.slice(at, at + query.length)), document.createTextNode(text.slice(at + query.length)));
    return fragment;
  }
  let from = 0;
  let plain = "";
  for (let i = 0; i < text.length; i++) {
    if (from < query.length && lower[i] === query[from]) {
      if (plain) { fragment.appendChild(document.createTextNode(plain)); plain = ""; }
      fragment.appendChild(el("mark", "", text[i]));
      from += 1;
    } else {
      plain += text[i];
    }
  }
  if (plain) fragment.appendChild(document.createTextNode(plain));
  return fragment;
}

function entryRow(entry, query) {
  const row = el("button", "entry" + (entry.sub ? " tall" : "") + (entry.danger ? " danger" : "") + (entry.warn ? " warn" : ""));
  if (entry.icon) row.appendChild(icon(entry.icon, "small"));
  const words = el("span", "words");
  const title = el("span", "title");
  title.appendChild(marked(entry.title, query));
  fit(title, entry.title);
  words.appendChild(title);
  if (entry.sub) words.appendChild(fit(el("span", "sub", entry.sub)));
  row.appendChild(words);
  if (entry.hint) {
    const hint = el("span", "hint");
    for (const part of entry.hint.split(" ")) hint.appendChild(key(part));
    row.appendChild(hint);
  }
  if (entry.control) row.appendChild(entry.control);
  if (entry.tick) row.appendChild(icon("check", "small tick"));
  if (entry.disabled) row.disabled = true;
  return row;
}

let openedMenu = null;

function closeMenus(instant) {
  for (const menu of document.querySelectorAll(".menu:not(.slash)")) {
    if (menu.onClose) { const close = menu.onClose; menu.onClose = null; close(); }
    if (instant) menu.remove();
    else remove(menu);
  }
  openedMenu = null;
}

function place(menu, anchor, placement, at, need_) {
  document.body.appendChild(menu);
  const width = menu.offsetWidth;
  if (at) {
    let left = at.x;
    let top = at.y;
    if (left + width > window.innerWidth - 8) left = window.innerWidth - width - 8;
    menu.style.left = Math.max(8, left) + "px";
    const height = Math.min(menu.offsetHeight, window.innerHeight - 16);
    if (top + height > window.innerHeight - 8) top = Math.max(8, top - height);
    menu.style.top = top + "px";
    menu.style.maxHeight = (window.innerHeight - 16) + "px";
    menu.style.setProperty("--from", "0px");
    return;
  }
  const rect = anchor.getBoundingClientRect();
  menu.style.left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8)) + "px";
  const above = rect.top - 16;
  const below = window.innerHeight - rect.bottom - 16;
  const need = need_ || Math.min(menu.offsetHeight, 240);
  const up = placement === "up" ? above >= need || above > below : !(below >= need || below > above);
  if (up) {
    menu.style.bottom = (window.innerHeight - rect.top + 8) + "px";
    menu.style.maxHeight = above + "px";
    menu.style.setProperty("--from", "4px");
    menu.style.setProperty("--origin", "0 100%");
  } else {
    menu.style.top = (rect.bottom + 8) + "px";
    menu.style.maxHeight = below + "px";
    menu.style.setProperty("--from", "-4px");
    menu.style.setProperty("--origin", "0 0");
  }
}

// A menu of entries; "-" separates groups. ``search`` shows a field at once;
// otherwise typing shows one, so every menu filters as you type.
function openMenu(options) {
  const before = document.activeElement;
  closeMenus(true);
  const menu = el("div", "menu" + (options.className ? " " + options.className : ""));
  if (options.id) menu.id = options.id;
  menu.tabIndex = -1;
  menu.setAttribute("role", "menu");
  const field = el("input");
  field.placeholder = options.placeholder || "Type to filter";
  field.setAttribute("aria-label", field.placeholder);
  const top = el("div", "menu-search");
  top.append(icon("search", "small"), field);
  top.hidden = !options.search;
  menu.appendChild(top);
  if (options.title && !options.search) menu.appendChild(el("div", "menu-title" + (options.titleClass ? " " + options.titleClass : ""), options.title));
  const list = el("div", "list scroll");
  menu.appendChild(list);
  const picks = new Picklist(list);
  const anchorChip = options.anchor && options.anchor.classList.contains("chip") ? options.anchor : null;
  if (anchorChip) anchorChip.classList.add("menu-open");
  menu.onClose = () => {
    if (anchorChip) anchorChip.classList.remove("menu-open");
    if (options.onClose) options.onClose();
    openedMenu = null;
  };
  function fill() {
    const query = field.value.trim().toLowerCase();
    picks.clear();
    let shown = 0;
    let separated = false;
    const entries = options.entries.filter((entry) => entry === "-" || !query || score(entry.title, query) || score(entry.sub || "", query, false));
    for (const entry of entries) {
      if (entry === "-") { if (shown && !query) separated = true; continue; }
      if (separated) { list.appendChild(el("div", "separator")); separated = false; }
      const row = entryRow(entry, query);
      picks.add(row, () => { closeMenus(); entry.run(); giveBack(options.anchor, before); });
      shown += 1;
    }
    if (!shown) list.appendChild(el("div", "foot", "Nothing matches."));
    const ticked = picks.rows.findIndex((row) => row.querySelector(".tick"));
    if (query || ticked < 0) picks.first(); else picks.set(ticked);
  }
  fill();
  field.addEventListener("input", fill);
  const onKey = (event) => {
    if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); closeMenus(); if (options.anchor) options.anchor.focus(); return; }
    if (picks.key(event)) return;
    if (event.key.length === 1 && !event.metaKey && !event.ctrlKey && !event.altKey && document.activeElement !== field) {
      top.hidden = false;
      field.focus();
    }
  };
  menu.addEventListener("keydown", onKey);
  place(menu, options.anchor, options.placement || "down", options.at);
  openedMenu = menu;
  (options.search ? field : menu).focus({ preventScroll: true });
  return menu;
}

document.addEventListener("pointerdown", (event) => {
  if (!event.target.closest(".menu") && !event.target.closest(".chip.menu-open, .workspace .folder.menu-open") && !event.target.closest(".more-actions")) closeMenus();
});

// After a choice in a menu the focus goes back where the person was: to the box
// for the box's own menus, else to what had it, unless the choice moved it on.
function giveBack(anchor, before) {
  const back = anchor && anchor.closest && anchor.closest(".composer") ? composer.area
    : before && before.isConnected && before !== document.body ? before : composer && composer.area;
  setTimeout(() => {
    const now = document.activeElement;
    if (back && (!now || now === document.body || !now.isConnected || now.closest(".menu"))) back.focus({ preventScroll: true });
  }, 0);
}

// ------------------------------------------------------------------ context menus

function selectionText() {
  const selection = window.getSelection();
  return selection && !selection.isCollapsed ? selection.toString() : "";
}

document.addEventListener("contextmenu", (event) => {
  event.preventDefault();
  const target = event.target;
  const at = { x: event.clientX, y: event.clientY };
  const chosen = selectionText();
  const copySelection = chosen ? [{ title: "Copy", icon: "copy", hint: state.platform === "mac" ? "⌘C" : "Ctrl+C", run: () => send({ type: "copy", text: chosen }) }, "-"] : [];
  const field = target.closest("textarea, input");
  if (field) {
    openMenu({ at, entries: [
      { title: "Cut", run: () => send({ type: "edit", action: "cut" }), disabled: field.selectionStart === field.selectionEnd },
      { title: "Copy", run: () => send({ type: "edit", action: "copy" }), disabled: field.selectionStart === field.selectionEnd },
      { title: "Paste", run: () => { field.focus(); send({ type: "edit", action: "paste" }); } },
      "-",
      { title: "Select all", run: () => { field.focus(); field.select(); } },
    ] });
    return;
  }
  const code = target.closest(".code");
  if (code && code.block) {
    const opened = code.memory();
    openMenu({ at, entries: [
      ...copySelection,
      { title: "Copy the code", icon: "copy", run: () => send({ type: "copy", text: code.block.text }) },
      { title: opened.wrap ? "Do not wrap lines" : "Wrap long lines", icon: "wrap", run: () => code.querySelector(".code-head .chip-button").click() },
    ] });
    return;
  }
  const file = target.closest(".file, .diff");
  if (file && file.dataset.path) {
    const path = file.dataset.path;
    const line = target.closest(".drow");
    const selection = window.getSelection();
    const withinLine = !chosen || line?.contains(selection.anchorNode) && line.contains(selection.focusNode);
    const feedback = line?.addToDraft && withinLine ? ["-", { title: "Add this line to draft", icon: "new", run: line.addToDraft }] : [];
    openMenu({ at, className: feedback.length ? "diff-feedback-menu" : "", entries: [
      ...copySelection,
      { title: "Open in the editor", icon: "open", run: () => send({ type: "open_file", path }) },
      { title: "Show in its folder", icon: "folder", run: () => send({ type: "open_file", path, reveal: true }) },
      { title: "Copy the path", icon: "copy", run: () => send({ type: "copy", text: path }) },
      ...feedback,
    ] });
    return;
  }
  const session = target.closest(".session");
  if (session && session.row) { sessionMenu(session.row, session, at); return; }
  const item = target.closest(".item");
  const data = item ? state.byId.get(Number(item.dataset.id)) : null;
  if (data && data.kind === "user") {
    openMenu({ at, entries: [
      ...copySelection,
      { title: "Copy the message", icon: "copy", run: () => send({ type: "copy", text: data.text }) },
      { title: "Put back in the message box", icon: "undo", run: () => putBack(data.text) },
    ] });
    return;
  }
  if (data && data.kind === "assistant") {
    const answer = item.querySelector(".answer");
    openMenu({ at, entries: [
      ...copySelection,
      { title: "Copy the answer", icon: "copy", run: () => send({ type: "copy", text: answerText(answer) }) },
      { title: "Copy as Markdown", icon: "read", run: () => send({ type: "copy", text: data.text }) },
    ] });
    return;
  }
  if (chosen) openMenu({ at, entries: copySelection.slice(0, 1) });
});

// ------------------------------------------------------------------ the start screen

function isEmpty() {
  return state.items.every((item) => item.kind === "welcome");
}

function renderStart() {
  const start = document.getElementById("start");
  const empty = isEmpty() && state.controls.ready !== undefined;
  start.hidden = !empty;
  document.getElementById("thread").hidden = empty;
  // The strip with the folder sits over the box on the start screen only.
  if (composer && composer.where.hidden !== !isEmpty()) {
    composer.where.hidden = !isEmpty();
    renderComposer();
  }
  if (!empty) return;
  if (!start.firstChild) {
    const hero = mark();
    hero.setAttribute("aria-hidden", "true");
    const heading = el("div", "start-heading");
    heading.append(hero, el("h1", "greeting", "What needs doing?"));
    start.appendChild(heading);
  }
  // What the session opened with, quiet under the question; a warning in its tone.
  let notes = start.querySelector(".start-notes");
  if (!notes) {
    notes = el("div", "start-notes");
    notes.setAttribute("role", "region");
    notes.setAttribute("aria-label", "Session notices");
    notes.tabIndex = 0;
    start.appendChild(notes);
  }
  const welcome = state.items.find((item) => item.kind === "welcome");
  notes.replaceChildren(...((welcome && welcome.notes) || []).map((note) =>
    el("p", "start-note" + (note.tone === "warning" ? " warning" : ""), note.text)));
  notes.hidden = !notes.childElementCount;
  layout();
}

// ------------------------------------------------------------------ scrolling

const thread = () => document.getElementById("thread");

// While it follows, the view glides to the new end: each frame it moves part of the
// way. A screen or more to go (a session opening, a long output arriving) and no
// motion move it at once.
const GLIDE = 0.35;
let glideFrame = 0;
function stickToEnd() {
  if (!state.follow) { showLatest(true); return; }
  const node = thread();
  if (!motion() || node.scrollHeight - node.clientHeight - node.scrollTop > node.clientHeight) {
    node.scrollTop = node.scrollHeight;
    return;
  }
  if (!glideFrame) glideFrame = requestAnimationFrame(glide);
}

function glide() {
  glideFrame = 0;
  const node = thread();
  if (!state.follow || !node) return;
  const left = node.scrollHeight - node.clientHeight - node.scrollTop;
  if (left < 1) return;
  const before = node.scrollTop;
  node.scrollTop = before + Math.max(1, left * GLIDE);
  // Less than a device pixel left: the end, at once.
  if (node.scrollTop === before) { node.scrollTop = node.scrollHeight; return; }
  glideFrame = requestAnimationFrame(glide);
}

function showLatest(shown) {
  let button = document.getElementById("latest");
  if (!shown) { if (button) button.remove(); return; }
  if (button) return;
  button = el("button");
  button.id = "latest";
  button.append(icon("arrow_down", "small"), document.createTextNode("Latest"));
  tip(button, "Go to the latest output", state.platform === "mac" ? "⌘↓" : "Ctrl+↓");
  button.addEventListener("click", () => {
    goToLatest();
    if (composer) composer.area.focus({ preventScroll: true });
  });
  document.getElementById("main").appendChild(button);
}

// Back to the end, and following again while text arrives.
function goToLatest() {
  hideTip();
  state.follow = true;
  stickToEnd();
  showLatest(false);
}

// Follow only while the reader stays at the end. Focusing a control or
// scrolling a work summary into view can move up without a wheel event.
let moving = null;
function watchScroll() {
  const node = thread();
  let lastTop = node.scrollTop, lastHeight = node.scrollHeight;
  const leave = () => { state.follow = false; };
  node.addEventListener("wheel", (event) => { if (event.deltaY < 0) leave(); }, { passive: true });
  node.addEventListener("keydown", (event) => {
    if (["ArrowUp", "PageUp", "Home"].includes(event.key) && !event.target.closest("textarea, input")) leave();
  });
  node.addEventListener("pointerdown", (event) => { if (event.target === node) node.dragging = true; });
  window.addEventListener("pointerup", () => { node.dragging = false; });
  node.addEventListener("scroll", () => {
    const atEnd = node.scrollTop + node.clientHeight >= node.scrollHeight - 48;
    // A collapsing item can also move the viewport up. Only treat upward
    // movement in an unchanged layout as a request to interrupt the glide.
    const movedUp = node.scrollTop < lastTop && node.scrollHeight === lastHeight;
    lastTop = node.scrollTop;
    lastHeight = node.scrollHeight;
    if (atEnd) state.follow = true;
    else if (node.dragging || movedUp) leave();
    showLatest(!state.follow && !atEnd);
    node.classList.add("moving");
    clearTimeout(moving);
    moving = setTimeout(() => node.classList.remove("moving"), 900);
  });
}

// ------------------------------------------------------------------ questions are seen

let observer = null;
// A question takes the keys once, as it opens (its second question too), and never from
// someone who is writing, in the message box with text in it or in a field of the panel:
// the next letter they type would answer it. Later updates leave the keys where they are.
function giveKeys(open) {
  const asked = open.dataset.question + (findCard(Number(open.dataset.question))?.confirm ? " again" : "");
  if (state.asked === asked) return;
  state.asked = asked;
  const field = document.activeElement;
  if (field?.matches("input, textarea") && (field !== composer.area || field.value)) return;
  open.focus({ preventScroll: true });
}

function watchQuestions() {
  if (!observer) {
    observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        const id = Number(entry.target.dataset.question);
        send({ type: "seen", id, visible: entry.isIntersecting && entry.intersectionRatio >= 0.5 && document.visibilityState === "visible" });
      }
    }, { threshold: [0, 0.5, 1] });
  }
  for (const card of document.querySelectorAll(".question[data-question]")) {
    if (!card.watched) { observer.observe(card); card.watched = true; }
  }
  const open = document.querySelector(".question[data-question]");
  if (open && !open.focusedOnce) {
    open.focusedOnce = true;
    giveKeys(open);
    // A question taller than the page shows from its top: what is asked comes first.
    requestAnimationFrame(() => {
      const view = thread();
      const room = view.clientHeight - document.getElementById("dock").offsetHeight;
      if (open.offsetHeight > room - 40) {
        state.follow = false;
        view.scrollTop = open.getBoundingClientRect().top - view.getBoundingClientRect().top + view.scrollTop - 72;
      }
    });
  }
}

document.addEventListener("visibilitychange", () => {
  for (const card of document.querySelectorAll(".question[data-question]")) {
    send({ type: "seen", id: Number(card.dataset.question), visible: document.visibilityState === "visible" });
  }
});

// ------------------------------------------------------------------ messages from Python

function applyTheme(message) {
  const root = document.documentElement;
  if (message.theme) root.dataset.theme = message.theme;
  if (message.motion) root.dataset.motion = message.motion;
  if (message.platform) state.platform = message.platform;
  if (message.inset) {
    root.style.setProperty("--inset-top", message.inset[1] + "px");
    root.style.setProperty("--inset-left", message.inset[0] + "px");
  }
}

function dropCue(message) {
  if (!composer) return;
  let cue = composer.box.querySelector(".drop-cue");
  composer.box.classList.remove("drop-ok", "drop-no");
  if (message.phase !== "over") { if (cue) cue.remove(); return; }
  if (!cue) { cue = el("div", "drop-cue"); composer.box.appendChild(cue); }
  cue.className = "drop-cue" + (message.ok ? "" : " no");
  composer.box.classList.add(message.ok ? "drop-ok" : "drop-no");
  const words = el("span");
  words.append(icon(message.ok ? "clip" : "ban", "small"), document.createTextNode(message.text));
  cue.replaceChildren(words);
}

function insertText(text) {
  const area = composer.area;
  const start = area.selectionStart ?? area.value.length;
  const end = area.selectionEnd ?? area.value.length;
  const before = area.value.slice(0, start);
  const spaced = before && !/\s$/.test(before) ? " " + text : text;
  area.focus();
  // A reference is one reversible edit, including the text it replaces.
  if (!document.execCommand("insertText", false, spaced)) {
    area.setRangeText(spaced, start, end, "end");
    area.dispatchEvent(new Event("input"));
  }
}

function receive(text) {
  let message;
  try { message = JSON.parse(text); } catch (error) { return; }
  switch (message.type) {
    case "state": {
      applyTheme(message);
      state.modes = message.modes || {};
      state.autoTip = message.auto_tip;
      state.commands = message.commands || [];
      state.settings = message.settings || {};
      state.version = message.version || "";
      state.merged = message.merged;
      state.work = message.work || { open: false };
      state.sidebarOpen = message.sidebar_open !== false;
      document.getElementById("app").classList.toggle("no-sidebar", !state.sidebarOpen);
      state.status = message.status;
      state.controls = message.controls;
      state.sessions = message.sessions;
      state.models = message.models;
      state.items = message.items;
      state.byId.clear();
      reveal.clear();
      nodes.clear();
      column().replaceChildren();
      waitingRow();
      for (const item of state.items) addItem(item, false);
      markLast();
      if (!composer) {
        const box = buildComposer();
        const dock = document.getElementById("dock");
        dock.append(composer.where, box);
        // Keep the last reply above the composer as text wraps or its toolbar changes.
        new ResizeObserver(() => {
          document.documentElement.style.setProperty("--dock", (dock.offsetHeight + 24) + "px");
        }).observe(dock);
      }
      composer.area.value = message.draft || "";
      // Keep the input, its native selection and any composition across state refreshes.
      if (document.querySelector("#sidebar .search input")) {
        renderFolder();
        renderSessions();
      } else renderSidebar();
      renderTopbar();
      renderComposer();
      renderStart();
      renderWork();
      waitingRow();
      watchQuestions();
      requestAnimationFrame(() => {
        thread().scrollTop = thread().scrollHeight;
        if (!document.activeElement.closest("#sidebar, #work, .menu, #overlay, .question")) composer.area.focus();
      });
      break;
    }
    case "theme":
      applyTheme(message);
      layout();
      break;
    case "settings":
      state.settings = message.settings;
      if (document.querySelector(".settings")) openSettings();
      layout();
      break;
    case "work":
      state.work = message.work;
      renderWork();
      break;
    case "activity":
      activity.message(message);
      break;
    case "open":
      openPanel(message.what);
      break;
    case "item": {
      if (message.op === "add") {
        state.items.push(message.item);
        addItem(message.item, true);
        if (message.item.kind === "notice" && message.item.tone === "outcome") outcomeAdded(message.item);
      } else if (message.op === "change") {
        const index = state.items.findIndex((entry) => entry.id === message.item.id);
        const before = state.byId.get(message.item.id);
        if (before && before.received) message.item.received = before.received;
        if (index >= 0) state.items[index] = message.item;
        state.byId.set(message.item.id, message.item);
        pace(message.item, before);
        rerender(message.item.id);
        // A reply that stops streaming with its outcome already after it.
        const after = message.item.kind === "assistant" ? outcomeAfter(message.item) : null;
        if (after) rerender(after.id);
      } else if (message.op === "remove") {
        state.items = state.items.filter((entry) => entry.id !== message.id);
        state.byId.delete(message.id);
        reveal.delete(message.id);
        const node = nodes.get(message.id);
        if (node) node.remove();
        nodes.delete(message.id);
      } else if (message.op === "reset") {
        state.items = [];
        state.byId.clear();
        reveal.clear();
        nodes.clear();
        column().replaceChildren();
        waitingRow();
        state.follow = true;
      }
      markLast();
      renderStart();
      if (message.op === "add" && message.item.kind === "user" || message.op === "reset") renderTopbar();
      // A new or another session: the box is where the person goes next.
      if (message.op === "reset" && composer && !document.activeElement?.closest("input, .menu, #overlay, #work[data-view=timelines]")) composer.area.focus({ preventScroll: true });
      watchQuestions();
      updatePlanActivity();
      if (wanted) showInConversation(wanted);
      requestAnimationFrame(stickToEnd);
      break;
    }
    case "status":
      state.status = message.status;
      renderContextReport();
      renderFolder();
      renderTopbar();
      renderComposer();
      renderStart();
      waitingRow();
      updatePlanActivity();
      requestAnimationFrame(stickToEnd);
      break;
    case "controls": {
      state.controls = message.controls;
      layout();
      renderComposer();
      renderStart();
      updatePlanActivity();
      const open = document.querySelector(".question[data-question]");
      if (!state.controls.question_open) state.asked = "";
      else if (open && document.activeElement === composer.area) giveKeys(open);
      break;
    }
    case "sessions":
      state.sessions = message.sessions;
      renderSessions();
      renderTopbar();
      break;
    case "models":
      state.models = message.models;
      modelMenu();
      break;
    case "draft":
      composer.area.value = message.text;
      draftChanged();
      if (!document.activeElement.closest("#work[data-view=timelines], #work input")) composer.area.focus();
      composer.area.setSelectionRange(message.text.length, message.text.length);
      break;
    case "insert":
      insertText(message.text);
      break;
    case "drop":
      dropCue(message);
      break;
    case "focus":
      composer.area.focus();
      break;
    case "toast":
      toast(message.text, message.error);
      break;
    case "zoom":
      zoomNote(message.percent);
      break;
    case "gate": {
      if (message.id < 0) { timelines.gate(message); break; }
      // Whether a question takes answers yet, and whether a press came too early.
      const card = findCard(message.id);
      if (card) { card.ready = message.ready; card.early = message.early; }
      const box = document.querySelector(`.question[data-question="${Number(message.id)}"]`);
      if (!box) break;
      for (const button of box.querySelectorAll(".answers .btn")) button.disabled = !message.ready;
      let early = box.querySelector(".early");
      if (message.early) {
        if (!early) { early = el("div", "early", "Too early: that press did not count. Read the question, then answer."); box.appendChild(early); }
        early.classList.remove("flash");
        void early.offsetWidth;
        early.classList.add("flash");
      } else if (early) {
        early.remove();
      }
      break;
    }
  }
}

function findCard(id) {
  for (const item of state.items) {
    if (item.kind !== "steps") continue;
    for (const entry of item.entries) if (entry.kind === "approval" && entry.id === id) return entry;
  }
  return null;
}

let toastTimer = null;
function toast(text, error) {
  const node = document.getElementById("toast");
  node.replaceChildren(icon(error ? "warning" : "check", "small"), el("span", "", text));
  node.className = error ? "error" : "";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.classList.add("away"), error ? 4200 : 2400);
}

// The zoom, changed with the keys or the menu: the new percent for a moment, as a
// browser shows it.
let zoomTimer = null;
function zoomNote(percent) {
  const node = document.getElementById("zoom-note");
  node.replaceChildren(icon("search", "small"), el("span", "tabular", `${percent}%`));
  node.classList.remove("away");
  clearTimeout(zoomTimer);
  zoomTimer = setTimeout(() => node.classList.add("away"), 1500);
}

// A tooltip goes as soon as the person types.
document.addEventListener("keydown", hideTip, true);

// Keys anywhere in the window: a question takes Y, S and N when it has the focus;
// Escape closes what floats first, then stops.
document.addEventListener("keydown", (event) => {
  if (event.key === "F4" && !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
    event.preventDefault();
    if (!event.repeat) openTimelines();
  } else if (event.key === "Escape" && document.querySelector(".menu:not(.slash)")) {
    event.preventDefault();
    closeMenus();
  } else if (event.key === "Escape" && document.getElementById("overlay")) {
    event.preventDefault();
    closeOverlay();
  } else if (event.key === "Escape" && document.getElementById("app").classList.contains("overlay-work")) {
    event.preventDefault();
    send({ type: "work_close" });
  } else if (event.key === "Escape" && !event.target.closest(".question, #work, input") && event.target !== composer?.area) {
    if (!event.repeat) send({ type: "stop" });
  } else if ((event.metaKey || event.ctrlKey) && event.key === "ArrowDown" && !event.target.closest("textarea, input")) {
    event.preventDefault();
    goToLatest();
  } else if (controlLetter(event) === "o") {
    event.preventDefault();
    toggleSteps();
  } else if (controlLetter(event) === "c" && interrupting(event)) {
    event.preventDefault();
    if (state.controls.busy || state.controls.starting) send({ type: "stop" });
    else if (composer) send({ type: "clear_draft", text: composer.area.value });
  }
});

// The Control key alone with a letter. Ctrl+O, Ctrl+J and Ctrl+C are the terminal's
// keys and mean the same here; on macOS they are ⌃, never the ⌘ of the app's actions
// (the web engine gives ⌘ as metaKey).
function controlLetter(event) {
  if (!event.ctrlKey || event.metaKey || event.altKey || event.shiftKey || event.isComposing) return "";
  if (/^[a-z]$/i.test(event.key)) return event.key.toLowerCase();
  return /^Key[A-Z]$/.test(event.code) ? event.code.slice(3).toLowerCase() : "";
}

// Ctrl+C stops the task, or clears the draft when none runs, from the message box or
// the conversation; another field, a menu, a panel over the page and a question keep
// their own keys. Outside macOS Ctrl+C also copies: selected text is copied instead.
function interrupting(event) {
  const area = composer?.area;
  if (event.target !== area && event.target.closest?.("input, textarea, select, [contenteditable], .menu, #overlay, .question")) return false;
  if (document.querySelector(".menu:not(.slash), #overlay")) return false;
  if (state.platform === "mac") return true;
  const selected = event.target === area ? area.selectionStart !== area.selectionEnd : getSelection().type === "Range";
  return !selected;
}

// Ctrl+O, as in the terminal: every task's steps with their output, or one line each
// again; a step opened or closed by hand follows it again.
function toggleSteps() {
  for (const memory of state.open.values()) {
    for (const name of Object.keys(memory)) if (/^step\d+$/.test(name)) delete memory[name];
  }
  send({ type: "steps" });
}

watchScroll();
// The panel lying over the conversation closes with a click on the conversation.
document.getElementById("main").addEventListener("pointerdown", (event) => {
  if (!document.getElementById("app").classList.contains("overlay-work") || event.target.closest("#topbar")) return;
  event.preventDefault();
  event.stopPropagation();
  send({ type: "work_close" });
}, true);
// Where the window's title area is part of the page, the empty top lets it move.
document.addEventListener("mousedown", (event) => {
  if (state.platform !== "mac" || event.button !== 0) return;
  const top = event.target.closest("#topbar, .brand, .work-head");
  if (top && !event.target.closest("button, input, a, .crumb .name")) send({ type: "move" });
});

if (window.qt && window.QWebChannel) {
  new window.QWebChannel(window.qt.webChannelTransport, (channel) => {
    bridge = channel.objects.bridge;
    bridge.message.connect(receive);
    for (const text of pending.splice(0)) bridge.send(text);
    send({ type: "ready" });
  });
}

// ------------------------------------------------------------------ panels over the page

function closeOverlay() {
  const overlay = document.getElementById("overlay");
  if (!overlay) return;
  overlay.id = "";
  if (overlay.onClose) overlay.onClose();
  const panel = overlay.firstElementChild;
  if (panel) panel.classList.add("leaving");
  overlay.classList.add("leaving");
  setTimeout(() => overlay.remove(), motion() ? 120 : 0);
  if (composer && !document.querySelector(".question[data-question]")) composer.area.focus();
}

function overlay(panel, onClose) {
  const existing = document.getElementById("overlay");
  if (existing) { existing.onClose && existing.onClose(); existing.remove(); }
  closeMenus(true);
  const back = el("div");
  back.id = "overlay";
  back.addEventListener("pointerdown", (event) => { if (event.target === back) closeOverlay(); });
  back.onClose = onClose;
  back.appendChild(panel);
  document.body.appendChild(back);
  return back;
}

function openPanel(what) {
  if (what === "palette") openPalette();
  else if (what === "timelines") openTimelines();
  else if (what === "settings") openSettings();
  else if (what === "shortcuts") openShortcuts();
  else if (what === "sidebar") setSidebar(!state.sidebarOpen);
  else if (what === "search") {
    setSidebar(true);
    if (document.getElementById("app").classList.contains("folded")) listOver(true);
    const field = document.querySelector("#sidebar .search input");
    if (field) field.focus();
  }
}

// A window too narrow for the list beside the conversation (see ``frame``) shows it
// over the conversation from the rail, until a session is chosen, Esc or a click
// elsewhere.
function listOver(open) {
  const app = document.getElementById("app");
  const shown = open && app.classList.contains("folded");
  app.classList.toggle("list-over", shown);
  if (shown) requestAnimationFrame(fitTitles);
  const toggle = document.querySelector("#sidebar .rail .sessions");
  toggle?.classList.toggle("on", shown);
  toggle?.setAttribute("aria-expanded", String(shown));
}
document.addEventListener("pointerdown", (event) => {
  if (document.getElementById("app").classList.contains("list-over") && !event.target.closest("#sidebar, .menu, .tip")) listOver(false);
}, true);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && document.getElementById("app").classList.contains("list-over") && !document.querySelector(".menu:not(.slash), #overlay")) {
    if (state.query && event.target.closest("#session-list .search, #sessions .session")) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    listOver(false);
    document.querySelector("#sidebar .rail .sessions")?.focus({preventScroll: true});
  }
}, true);

function setSidebar(open) {
  const hadFocus = document.activeElement && document.activeElement !== document.body;
  state.sidebarOpen = open;
  document.getElementById("app").classList.toggle("no-sidebar", !open);
  send({ type: "sidebar", open });
  renderTopbar();
  layout();
  // The control that was used is gone: its counterpart takes the focus.
  const lost = !document.activeElement || document.activeElement === document.body || (!open && document.activeElement.closest("#sidebar"));
  if (hadFocus && lost) {
    const other = open ? document.querySelector("#sidebar .rail .hide") : document.querySelector("#topbar .icon-button");
    if (other) other.focus({ preventScroll: true });
  }
}

function keysFor(name) {
  const mac = state.platform === "mac";
  const map = {
    palette: mac ? "⌘K" : "Ctrl+K", newSession: mac ? "⌘N" : "Ctrl+N", folder: mac ? "⌘O" : "Ctrl+Shift+O",
    sidebar: mac ? "⌘B" : "Ctrl+B", work: mac ? "⌘J" : "Ctrl+Shift+J", model: mac ? "⇧⌘M" : "Ctrl+Shift+M",
    auto: mac ? "⇧⌘A" : "Ctrl+Shift+A", stop: mac ? "⌘." : "Ctrl+.", search: mac ? "⌘F" : "Ctrl+F",
    shortcuts: mac ? "⌘/" : "Ctrl+/", settings: mac ? "⌘," : "Ctrl+,",
    zoomIn: mac ? "⌘=" : "Ctrl+=", zoomOut: mac ? "⌘−" : "Ctrl+−", zoomReset: mac ? "⌘0" : "Ctrl+0",
    // The terminal's keys, with the Control key on macOS too.
    steps: mac ? "⌃O" : "Ctrl+O", newLine: mac ? "⌃J" : "Ctrl+J", interrupt: mac ? "⌃C" : "Ctrl+C",
  };
  return map[name] || "";
}

function paletteActions() {
  const controls = state.controls;
  const idle = controls.ready && !controls.busy;
  const actions = [
    { group: "Session", title: "New session", icon: "new", hint: keysFor("newSession"), run: () => send({ type: "new_session" }) },
    { group: "Session", title: "Open another folder…", icon: "folder", hint: keysFor("folder"), run: () => send({ type: "choose_folder" }) },
    { group: "Session", title: "Choose a model…", icon: "model", hint: keysFor("model"), disabled: !idle, run: () => send({ type: "models" }) },
  ];
  for (const [mode, entry] of Object.entries(APPROVALS)) {
    actions.push({ group: "Session", title: `Permissions: ${entry.title}`, sub: entry.sub, icon: entry.icon, hint: mode === NEXT_APPROVAL[state.status.approval || "ask"] ? keysFor("auto") : "", disabled: !idle, tick: mode === (state.status.approval || "ask"), run: () => send({ type: "approval", mode }) });
  }
  for (const mode of controls.modes || []) {
    actions.push({ group: "Session", title: `Mode: ${MODE_NAMES[mode] || mode}`, sub: state.modes[mode] || "", icon: MODE_ICONS[mode] || "mode", disabled: !idle, tick: mode === state.status.mode, run: () => send({ type: "mode", mode }) });
  }
  actions.push({ group: "Session", title: state.status.strict ? "Turn strict checks off" : "Turn strict checks on", sub: state.status.strict ? "Ask once before what cannot be undone" : "Ask twice before what cannot be undone", icon: "strict", disabled: !idle, run: () => send({ type: "strict", on: !state.status.strict }) });
  actions.push({ group: "Session", title: "Undo the last task", sub: "Put back the files it changed", icon: "undo", disabled: !idle, run: () => send({ type: "undo", list: false }) });
  actions.push({ group: "Session", title: "Undo history", sub: "The tasks /undo can put back", icon: "undo", disabled: !idle, run: () => send({ type: "undo", list: true }) });
  actions.push({ group: "Session", title: "Stop the task", icon: "stop", hint: keysFor("stop"), disabled: !controls.busy, run: () => send({ type: "stop" }) });
  if (state.sessions.current) actions.push({ group: "Session", title: "Open a copy of this session", icon: "new", run: () => send({ type: "fork", id: state.sessions.current }) });
  actions.push({ group: "Session", title: "Context and usage", icon: "clock", run: openContext });
  for (const [view, title, name] of [["activity", "Show the activity", "list"], ["plan", "Show the plan", "plan"], ["changes", "Show the changed files", "edit"], ["timelines", "Show timelines", "timeline"], ["jobs", "Show background commands", "command"]]) {
    if (view === "plan" && !state.work.plan?.length && !activity.now?.plan?.total) continue;
    const run = view === "timelines" ? openTimelines : () => send({ type: "work", view });
    actions.push({ group: "Work", title, icon: name, hint: view === "timelines" ? "F4" : "", run });
  }
  actions.push(
    { group: "Window", title: state.sidebarOpen ? "Hide the sidebar" : "Show the sidebar", icon: "sidebar", hint: keysFor("sidebar"), run: () => setSidebar(!state.sidebarOpen) },
    { group: "Window", title: state.work.open ? "Close the work panel" : "Open the work panel", icon: "panel", hint: keysFor("work"), run: () => send({ type: "work", view: "" }) },
    { group: "Window", title: "Search sessions", icon: "search", hint: keysFor("search"), run: () => openPanel("search") },
    { group: "Window", title: "Keyboard shortcuts", icon: "keyboard", hint: keysFor("shortcuts"), run: () => openShortcuts() },
    { group: "Window", title: "Settings", icon: "settings", hint: keysFor("settings"), run: () => openSettings() },
  );
  for (const command of state.commands || []) {
    // Each action once: a command with a plainly named row above is not listed again.
    if (HAS_ITS_OWN_ROW.has(command.name)) continue;
    actions.push({ group: "Commands", title: command.name, sub: command.description, icon: "command", disabled: !idle, run: () => runCommand(command) });
  }
  return actions;
}

// The commands the palette's own rows above already run.
const HAS_ITS_OWN_ROW = new Set(["/ask", "/auto", "/sandbox", "/mode", "/plan", "/strict", "/model", "/undo", "/jobs"]);

function runCommand(command) {
  if (command.usage) putBack(command.name + " ");
  else send({ type: "send", text: command.name });
}

function openPalette() {
  const panel = el("div", "panel palette");
  const top = el("div", "panel-search");
  top.appendChild(icon("search"));
  const field = el("input");
  field.placeholder = "Type a command or an action";
  field.setAttribute("aria-label", "Type a command or an action");
  top.appendChild(field);
  panel.appendChild(top);
  const list = el("div", "panel-list scroll");
  panel.appendChild(list);
  const foot = el("div", "panel-foot");
  for (const [k, words] of [["↑↓", "move"], ["⏎", "run"], ["Esc", "close"]]) {
    const hint = el("span");
    hint.append(key(k), document.createTextNode(words));
    foot.appendChild(hint);
  }
  panel.appendChild(foot);
  overlay(panel);
  const picks = new Picklist(list);
  const all = paletteActions();
  function fill() {
    const query = field.value.trim().toLowerCase();
    picks.clear();
    let shown = all;
    if (query) {
      shown = all
        .map((action, index) => ({ action, index, rank: Math.max(score(action.title, query) * 2, score(action.sub || "", query, false)) }))
        .filter((entry) => entry.rank > 0)
        .sort((a, b) => b.rank - a.rank || a.index - b.index)
        .map((entry) => entry.action);
    }
    let group = "";
    for (const action of shown) {
      if (!query && action.group !== group) { group = action.group; list.appendChild(el("div", "group", group)); }
      picks.add(entryRow(action, query), () => { if (action.disabled) return; closeOverlay(); action.run(); });
    }
    if (!shown.length) list.appendChild(el("div", "foot", "Nothing matches. Commands, actions and settings are all listed here."));
    picks.first();
  }
  fill();
  field.addEventListener("input", fill);
  field.addEventListener("keydown", (event) => picks.key(event));
  field.focus();
}

// The / menu: the terminal's commands with what each does.
let slash = { shown: [], active: 0 };
function slashMenu() {
  const value = composer.area.value;
  let menu = document.getElementById("slash");
  if (!value.startsWith("/") || value.includes("\n") || value.includes(" ")) {
    if (menu) menu.remove();
    slash.shown = [];
    return;
  }
  const query = value.toLowerCase();
  slash.shown = (state.commands || []).filter((command) => command.name.startsWith(query)).slice(0, 40);
  if (!slash.shown.length) { if (menu) menu.remove(); return; }
  slash.active = Math.min(slash.active, slash.shown.length - 1);
  if (!menu) {
    menu = el("div", "menu slash");
    menu.id = "slash";
    menu.appendChild(el("div", "list scroll"));
    composer.box.appendChild(menu);
  }
  const list = menu.firstChild;
  list.replaceChildren();
  slash.shown.forEach((command, index) => {
    const row = el("button", "entry" + (index === slash.active ? " active" : ""));
    row.tabIndex = -1;
    const name = el("span", "name");
    name.appendChild(marked(command.name, query));
    row.append(name, fit(el("span", "usage", command.usage)), fit(el("span", "sub", command.description)));
    row.addEventListener("pointermove", () => { if (slash.active !== index) { slash.active = index; slashMenu(); } });
    row.addEventListener("pointerdown", (event) => { event.preventDefault(); chooseSlash(command); });
    list.appendChild(row);
  });
  const current = list.querySelectorAll(".entry")[slash.active];
  if (current) current.scrollIntoView({ block: "nearest" });
}

function chooseSlash(command, run) {
  composer.area.value = command.name + (command.usage ? " " : "");
  slash.shown = [];
  const menu = document.getElementById("slash");
  if (menu) menu.remove();
  composer.area.focus();
  composer.area.dispatchEvent(new Event("input"));
  if (run && !command.usage) submit();
}

function slashKey(event) {
  if (!slash.shown.length) return false;
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    slash.active = (slash.active + (event.key === "ArrowDown" ? 1 : slash.shown.length - 1)) % slash.shown.length;
    slashMenu();
    return true;
  }
  if (event.key === "Tab" || event.key === "Enter") {
    event.preventDefault();
    const command = slash.shown[slash.active];
    if (event.key === "Enter" && composer.area.value.trim() === command.name) { slash.shown = []; submit(); }
    else chooseSlash(command, event.key === "Enter");
    return true;
  }
  if (event.key === "Escape") {
    event.preventDefault();
    slash.shown = [];
    const menu = document.getElementById("slash");
    if (menu) menu.remove();
    return true;
  }
  return false;
}

// ------------------------------------------------------------------ the model chooser

// What the terminal's /model list shows, from the runtime: the servers, each with
// its models and its state, the lines that say how to see more, and the roles.
// It opens upward from the model chip and fills in as the servers answer.
let chooser = null;

function modelFacts(row) {
  const facts = el("span", "facts");
  if (row.loading) { facts.append(gearSign("small turning"), document.createTextNode("loading")); }
  else if (row.loaded && row.cpu_share) { facts.append(el("span", "dot partial"), document.createTextNode(row.cpu_share >= 100 ? "on the CPU" : `${row.cpu_share}% on the CPU`)); }
  else if (row.loaded) { facts.append(el("span", "dot"), document.createTextNode("loaded")); }
  if (row.chat_only) facts.appendChild(el("span", "", "chat only"));
  if (row.not_running) facts.appendChild(el("span", "", "not running"));
  if (row.context) facts.appendChild(el("span", "", contextWords(row.context)));
  return facts;
}

// A context window in a few characters, as the terminal says it: 32768 is "32K context".
function contextWords(tokens) {
  if (tokens >= 1024 && tokens % 1024 === 0) return `${tokens / 1024}K context`;
  if (tokens >= 1000) return `${Math.round(tokens / 1000)}K context`;
  return `${tokens} tokens of context`;
}

function groupHead(group) {
  const head = el("div", "group");
  head.appendChild(el("span", "", group.name));
  const same = (group.label || "").toLowerCase().replace(/[^a-z0-9]/g, "") === group.name.toLowerCase().replace(/[^a-z0-9]/g, "");
  if (group.label && !same) head.appendChild(el("span", "tag", group.label));
  if (group.address) head.appendChild(fit(el("span", "where", group.address.replace(/^https?:\/\//, ""))));
  if (group.kind === "found") head.appendChild(el("span", "pill accent", "running here, not set up yet"));
  if (group.kind === "stopped") head.appendChild(el("span", "pill", "installed here, not running"));
  return head;
}

function groupLine(group) {
  if (group.state === "asking" && !group.rows.length) {
    const box = el("div");
    box.append(el("div", "skeleton"), el("div", "skeleton short"));
    return box;
  }
  if (!group.line) return null;
  const line = el("div", "group-line" + (group.tone === "warning" ? " warning" : ""));
  const name = group.state === "failed" ? "warning" : group.state === "loading" || group.state === "asking" ? "clock" : "info";
  line.append(icon(name, "tiny"), fit(el("span", "", group.line)));
  return line;
}

function modelMenu() {
  const models = state.models;
  if (!models.open) {
    if (chooser) { const menu = chooser; chooser = null; menu.onClose = null; remove(menu); composer && composer.model.classList.remove("menu-open"); }
    return;
  }
  if (chooser && document.body.contains(chooser)) { chooser.refresh(); return; }
  closeMenus(true);
  const menu = el("div", "menu chooser");
  menu.id = "models";
  menu.setAttribute("role", "dialog");
  menu.setAttribute("aria-label", "Choose a model");
  const top = el("div", "menu-search");
  const field = el("input");
  field.placeholder = "Type part of a name, or a whole model name";
  field.setAttribute("aria-label", field.placeholder);
  top.append(icon("search", "small"), field);
  menu.appendChild(top);
  const pinned = el("div", "pinned");
  const list = el("div", "list scroll");
  const roles = el("div", "roles");
  menu.append(pinned, list, roles);
  const picks = new Picklist(list);
  let lastQuery = null;
  function choose(row) {
    send({ type: "model", name: row.reference, in_use: row.in_use });
  }
  menu.refresh = () => {
    const models = state.models;
    const query = field.value.trim().toLowerCase();
    const keep = picks.rows[picks.active] ? picks.rows[picks.active].dataset.reference : null;
    const scroll = list.scrollTop;
    picks.clear();
    // How to see more models, pinned above the list.
    pinned.replaceChildren();
    for (const entry of models.pinned || []) {
      const line = el("div", "line");
      const words = entry.command && entry.text.endsWith(entry.command) ? entry.text.slice(0, -entry.command.length).trim() : entry.text;
      line.append(icon("info", "tiny"), fit(el("span", "", words)));
      if (entry.command) {
        line.appendChild(el("code", "", entry.command));
        line.appendChild(copyButton(entry.command, "", "Copy the command"));
      }
      pinned.appendChild(line);
    }
    pinned.hidden = !pinned.childElementCount;
    if (models.failed) {
      const box = el("div", "failed-state");
      box.append(el("div", "title", "The model list could not be read"), el("div", "words", models.message || "The runtime did not answer."));
      const again = el("button", "btn plain", "Try again");
      again.addEventListener("click", () => { send({ type: "close_models" }); send({ type: "models" }); });
      box.appendChild(again);
      list.appendChild(box);
    }
    let shown = 0;
    for (const group of models.groups || []) {
      const rows = group.rows.filter((row) => !query || score(row.reference, query));
      if (query && !rows.length) continue;
      list.appendChild(groupHead(group));
      for (const row of rows) {
        const entry = el("button", "entry");
        entry.dataset.reference = row.reference;
        const name = el("span", "model-name");
        name.appendChild(marked(row.model || row.reference, query));
        fit(name, row.reference);
        entry.append(name, modelFacts(row));
        if (row.in_use) entry.appendChild(icon("check", "small tick"));
        picks.add(entry, () => choose(row));
        shown += 1;
      }
      if (!query) { const line = groupLine(group); if (line) list.appendChild(line); }
    }
    const typed = field.value.trim();
    if (typed && !shown && !/\s/.test(typed)) {
      const entry = entryRow({ title: `Use “${typed}” as the exact model name`, icon: "model", sub: models.filling ? "Some providers are still answering" : "No provider lists it; the runtime checks the name" }, "");
      picks.add(entry, () => send({ type: "model", name: typed, in_use: false }));
    } else if (typed && !shown) {
      list.appendChild(el("div", "foot", "A model name has no spaces."));
    }
    for (const note of models.notes || []) {
      const line = el("div", "group-line");
      line.append(stateMark("running", true), el("span", "", note));
      list.appendChild(line);
    }
    if (!shown && !models.failed && !typed && !(models.groups || []).length) {
      if (models.loading) for (let i = 0; i < 4; i++) list.appendChild(el("div", "skeleton" + (i % 2 ? " short" : "")));
      else list.appendChild(el("div", "foot", "No server listed a model. Type a model name to use one."));
    }
    // The roles, below the models; choosing a model ends them for this session.
    roles.replaceChildren();
    if ((models.roles || []).length) {
      roles.appendChild(el("div", "menu-title", models.roles_heading || "Roles"));
      for (const role of models.roles) {
        const line = el("div", "role");
        line.append(el("b", "", role.role), fit(el("span", "", role.model + (role.effort ? ` · effort ${role.effort}` : "") + (role.where ? ` · ${role.where}` : ""))));
        roles.appendChild(line);
      }
    }
    roles.hidden = !roles.childElementCount;
    const again = keep ? picks.rows.findIndex((row) => row.dataset.reference === keep) : -1;
    if (query !== lastQuery || again < 0) {
      const current = picks.rows.findIndex((row) => row.querySelector(".tick"));
      if (query) picks.first(); else picks.set(current >= 0 ? current : 0, false);
      if (!query && current >= 0 && lastQuery === null) picks.rows[current].scrollIntoView({ block: "nearest" });
    } else {
      picks.set(again, false);
      list.scrollTop = scroll;
    }
    lastQuery = query;
  };
  field.addEventListener("input", () => menu.refresh());
  menu.addEventListener("keydown", (event) => {
    if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); send({ type: "close_models" }); composer.model.focus(); return; }
    if (picks.key(event)) return;
    if (event.key === "Enter" && field.value.trim() && !picks.rows.length) { event.preventDefault(); send({ type: "model", name: field.value.trim(), in_use: false }); }
  });
  menu.onClose = () => { chooser = null; send({ type: "close_models" }); };
  chooser = menu;
  composer.model.classList.add("menu-open");
  menu.refresh();
  place(menu, composer.model, "up", null, 520);
  field.focus({ preventScroll: true });
}

// Settings: appearance, text size, motion, new sessions, the title bar, about.
function segmented(name, value, choices) {
  const row = el("div", "segmented");
  row.setAttribute("role", "radiogroup");
  for (const [choice, label] of choices) {
    const button = el("button", "seg" + (choice === value ? " on" : ""), label);
    button.setAttribute("role", "radio");
    button.setAttribute("aria-checked", choice === value ? "true" : "false");
    button.dataset.key = name + ":" + choice;
    button.addEventListener("click", () => send({ type: "setting", name, text: choice }));
    row.appendChild(button);
  }
  return row;
}

function settingRow(title, words, control) {
  const row = el("div", "setting");
  const text = el("div", "setting-words");
  text.appendChild(el("div", "setting-title", title));
  if (words) text.appendChild(el("div", "setting-sub", words));
  row.append(text, control);
  return row;
}

// The zoom: smaller, the percent (back to the usual size), larger. The steps and
// their ends are Python's; the page only asks for one step.
const ZOOM_ENDS = [67, 200];
function zoomControl(percent) {
  const row = el("div", "segmented zoom-control");
  row.setAttribute("role", "group");
  row.setAttribute("aria-label", "Zoom");
  const part = (name, words, keys, to, content) => {
    const button = el("button", "seg " + name);
    button.dataset.key = "zoom:" + to;
    button.setAttribute("aria-label", words);
    tip(button, words, keys);
    button.append(content);
    button.addEventListener("click", () => send({ type: "zoom", to }));
    row.appendChild(button);
    return button;
  };
  part("zoom-out", "Zoom out", keysFor("zoomOut"), "out", icon("minus", "small")).disabled = percent <= ZOOM_ENDS[0];
  part("zoom-percent", "Actual size", keysFor("zoomReset"), "reset", document.createTextNode(`${percent}%`));
  part("zoom-in", "Zoom in", keysFor("zoomIn"), "in", icon("plus", "small")).disabled = percent >= ZOOM_ENDS[1];
  return row;
}

function switchButton(on, label, run, tone) {
  const button = el("button", "switch" + (on ? " on" + (tone ? " " + tone : "") : ""));
  button.setAttribute("role", "switch");
  button.setAttribute("aria-checked", on ? "true" : "false");
  button.setAttribute("aria-label", label);
  button.appendChild(el("i"));
  button.addEventListener("click", run);
  return button;
}

function openSettings() {
  const settings = state.settings || {};
  const panel = el("div", "panel settings scroll");
  const head = el("div", "panel-head");
  head.appendChild(el("h2", "", "Settings"));
  head.appendChild(iconButton("x", "Close", "Esc", closeOverlay));
  panel.appendChild(head);
  panel.appendChild(el("div", "settings-group", "Appearance"));
  panel.appendChild(settingRow("Colours", "System follows this computer's light or dark setting.", segmented("appearance", settings.appearance, [["system", "System"], ["light", "Light"], ["dark", "Dark"]])));
  const zoomRow = settingRow("Zoom", "Everything in the window, larger or smaller. Click the number for the usual size.", zoomControl(settings.zoom || 100));
  zoomRow.classList.add("zoom");
  panel.appendChild(zoomRow);
  panel.appendChild(settingRow("Motion", "System follows this computer's reduce motion setting.", segmented("motion", settings.motion, [["system", "System"], ["on", "On"], ["off", "Off"]])));
  if (state.platform === "mac") {
    panel.appendChild(settingRow("Title bar", "Merged puts the window's buttons on the sidebar. Takes effect the next time the app opens.", segmented("title_bar", settings.title_bar, [["merged", "Merged"], ["standard", "Standard"]])));
  }
  panel.appendChild(el("div", "settings-group", "New sessions"));
  panel.appendChild(settingRow("Mode", "Sent when a new session opens; a resumed session keeps its own.", segmented("default_mode", settings.default_mode, [["", "Default"], ["plan", "Plan"], ["build", "Build"], ["tdd", "TDD"]])));
  panel.appendChild(settingRow("Strict checks", "Asks twice before an action that cannot be undone; off, it asks once.", switchButton(settings.default_strict, "Start new sessions with strict checks", () => send({ type: "setting_on", name: "default_strict", on: !settings.default_strict }), "danger")));
  panel.appendChild(settingRow("Permissions", "Ask asks before every change or command. Auto asks about destructive actions and unrecognized commands. Builds and tests can run project code with your permissions. Sandbox never asks; commands run in the OS sandbox.", segmented("default_approval", settings.default_approval, [["", "Ask"], ["auto", "Auto"], ["sandbox", "Sandbox"]])));
  panel.appendChild(el("div", "settings-group", "About"));
  const about = el("div", "about");
  about.append(appIcon(), el("div", "", `Gear Fifth ${state.version} · desktop app`));
  panel.appendChild(about);
  panel.appendChild(el("p", "setting-sub", "A window onto the same runtime as the terminal: every question, refusal and permission is decided by the runtime the app starts for each session. The window is drawn by Qt's web engine and uses no network of its own."));
  const existing = document.getElementById("overlay");
  if (existing && existing.querySelector(".settings")) {
    const scroll = existing.querySelector(".settings").scrollTop;
    // Drawn again with the new values: the control that was used keeps the focus.
    const had = existing.contains(document.activeElement) ? document.activeElement.dataset.key || document.activeElement.getAttribute("aria-label") : "";
    existing.replaceChildren(panel);
    panel.scrollTop = scroll;
    const again = had && [...panel.querySelectorAll("button")].find((node) => node.dataset.key === had || node.getAttribute("aria-label") === had);
    if (again) again.focus({ preventScroll: true });
  } else {
    overlay(panel);
  }
}

function openShortcuts() {
  const panel = el("div", "panel shortcuts");
  const head = el("div", "panel-head");
  head.appendChild(el("h2", "", "Keyboard shortcuts"));
  head.appendChild(iconButton("x", "Close", "Esc", closeOverlay));
  panel.appendChild(head);
  const grid = el("div", "shortcut-grid");
  // Each group is named for where its keys apply; a group marked true shares the
  // column of the group before it.
  const groups = [
    ["Messages", [["⏎", "Send"], [`⇧⏎ ${keysFor("newLine")}`, "New line"], ["↑ ↓", "Earlier inputs"], ["/", "Commands"], ["Tab", "Next mode"], [`⇧Tab ${keysFor("auto")}`, "Change permissions"], [`Esc ${keysFor("interrupt")} ${keysFor("stop")}`, "Stop the task"], [keysFor("interrupt"), "Clear the draft when no task runs"], [keysFor("steps"), "Expand or fold the output of steps"]]],
    ["In a question", [["Y", "Yes"], ["S", "Yes, for this session"], ["N", "No"], ["D", "Show the full details"]]],
    ["In a diff", [["J K", "Next and previous file"], ["N P", "Next and previous change"]], true],
    ["In Activity", [["/", "Find"], ["!", "Last failure"], ["H", "Pause or resume"], [".", "Run one step"], ["M", "Note about a step"], ["E", "Summary or Everything"], ["1 2 3", "Steps, Timelines, Rules"]], true],
    ["Window", [[keysFor("palette"), "Command palette"], [keysFor("newSession"), "New session"], [keysFor("folder"), "Open a folder"], [keysFor("model"), "Choose a model"], [keysFor("sidebar"), "Sidebar"], [keysFor("work"), "Work panel"], ["F4", "Timelines"], [keysFor("search"), "Search sessions"], [keysFor("settings"), "Settings"], [keysFor("zoomIn"), "Zoom in"], [keysFor("zoomOut"), "Zoom out"], [keysFor("zoomReset"), "Actual size"]]],
  ];
  let column_ = null;
  for (const [title, rows, sameColumn] of groups) {
    if (!sameColumn || !column_) {
      column_ = el("div");
      grid.appendChild(column_);
    }
    column_.appendChild(el("div", "settings-group", title));
    for (const [k, words] of rows) {
      const row = el("div", "shortcut");
      const keys = el("span");
      for (const part of k.split(" ")) keys.appendChild(key(part));
      row.append(el("span", "", words), keys);
      column_.appendChild(row);
    }
  }
  panel.appendChild(grid);
  overlay(panel);
}

// ------------------------------------------------------------------ the work panel

function openTimelines() {
  if (document.getElementById("overlay")) return;
  const panel = document.querySelector('#work[data-view="timelines"]');
  if (panel) {
    if (document.activeElement === composer.area) panel.dataset.returnKey = "composer";
    timelines.focusEntry();
  } else {
    send({ type: "work", view: "timelines" });
  }
}

function updateWorkHeader(panel, work) {
  const tab = panel.querySelector('.tab[data-view="changes"]');
  const count = work.changes.length;
  let badge = tab.querySelector(".count");
  if (!count) badge?.remove();
  else {
    if (!badge) {
      badge = el("span", "count");
      tab.appendChild(badge);
    }
    if (badge.textContent !== String(count)) badge.textContent = String(count);
  }
  const refresh = panel.querySelector('[data-key="refresh"]');
  if (refresh && refresh.classList.contains("busy") !== Boolean(work.loading)) {
    refresh.classList.toggle("busy", Boolean(work.loading));
    refresh.replaceChildren(work.loading ? gearSign("small turning") : icon("refresh", "small"));
  }
}

function workHeader(work) {
  const head = el("div", "work-head");
  // The header stays mounted across tab switches and is discarded on panel close.
  const tabs = el("div", "tabs");
  tabs.setAttribute("role", "tablist");
  tabs.setAttribute("aria-label", "Work views");
  for (const [view, label] of work.tabs) {
    const tab = el("button", "tab", label);
    tab.id = "work-tab-" + view;
    tab.dataset.view = view;
    tab.setAttribute("role", "tab");
    tab.addEventListener("click", () => {
      if (view === state.work.tab) return;
      const session = state.sessions.current;
      if (view === "changes") {
        head.activityPlace = {
          session, view: state.work.view,
          page: activity.page === "prompt" ? "" : activity.page || activity.nextPage,
          reader: activity.page === "prompt" ? activity.reader : activity.nextReader,
          task: activity.archived ? activity.task?.number : activity.nextTask,
          prompt: activity.promptPart ?? activity.nextPrompt,
        };
      } else if (head.activityPlace && head.activityPlace.session === session) {
        send({ type: "work", view: head.activityPlace.view });
        return;
      }
      send({ type: "work", view });
    });
    tabs.appendChild(tab);
  }
  head.appendChild(tabs);
  const toggle = iconButton("widen", "Widen panel", null, () => {
    const view = frame();
    if (!view.beside || view.maxPanel <= LAYOUT.panel) return;
    hideTip();
    // Temporary expansion keeps the user's preferred divider position intact.
    const narrow = view.panel >= view.maxPanel;
    panelOverride = 0;
    const normal = frame().panel;
    if (narrow && normal >= view.maxPanel) panelOverride = LAYOUT.panel;
    else if (!narrow && normal <= view.panel) panelOverride = LAYOUT.maxPanel;
    layout();
  });
  toggle.setAttribute("aria-controls", "work");
  describePanelToggle(toggle, frame());
  head.appendChild(toggle);
  head.appendChild(iconButton("x", "Close the panel", keysFor("work"), () => send({ type: "work_close" })));
  return head;
}

function renderWork() {
  layout();
  const work = state.work || { open: false };
  renderContextReport();
  let panel = document.getElementById("work");
  const app = document.getElementById("app");
  app.classList.toggle("with-work", Boolean(work.open));
  if (!work.open || work.view !== "jobs") jobs.leave();
  const inside = panel && panel.contains(document.activeElement) ? document.activeElement : null;
  const had = inside ? (inside.classList.contains("tab") ? "tab-" + inside.dataset.view : inside.dataset.key || "") : "";
  const opener = document.activeElement.closest('#topbar [data-key="timelines"], #topbar [data-key="panel"]');
  if (!work.open || work.view !== "timelines") timelines.detach();
  if (!work.open || work.view !== "activity") activity.detach();
  if (!work.open || work.tab !== "activity") {
    activity.nextPage = "";
    activity.nextReader = null;
    activity.nextTask = activity.nextPrompt = null;
  }
  if (!work.open) {
    const trigger = panel?.dataset.returnKey;
    if (panel) panel.remove();
    panelOverride = 0;
    renderTopbar();
    if (trigger === "composer" && (inside || opener)) composer.area.focus({ preventScroll: true });
    else if (inside) document.querySelector(`#topbar [data-key="${trigger}"]`)?.focus({ preventScroll: true });
    return;
  }
  const enteringOverlay = !panel && app.classList.contains("overlay-work") && !document.getElementById("overlay")
    && (opener?.dataset.key === "panel" || document.activeElement === composer.area);
  const sameView = panel && panel.dataset.view === work.view;
  const existing = sameView && work.view === "timelines" && panel.querySelector(".timeline-pane");
  if (existing) {
    updateWorkHeader(panel, work);
    timelines.update(existing, work.timelines || {}, state.sessions.current, state.controls, work.failed);
    return;
  }
  if (sameView && work.view === "activity") {
    updateWorkHeader(panel, work);
    activity.refreshChangeLink();
    return;
  }
  if (sameView && work.view === "changes") {
    updateWorkHeader(panel, work);
    renderChanges(panel.querySelector(".work-body"), work);
    return;
  }
  if (sameView && work.view === "plan") {
    updateWorkHeader(panel, work);
    renderPlan(panel.querySelector(".work-body"), work);
    return;
  }
  if (sameView && work.view === "jobs") {
    updateWorkHeader(panel, work);
    jobs.update(panel.querySelector(".work-body"), work);
    return;
  }
  if (!panel) {
    panel = el("aside");
    panel.id = "work";
    panel.setAttribute("aria-label", "Work");
    panel.dataset.returnKey = work.view === "timelines" ? "timelines" : "panel";
    panel.tabIndex = -1;
    panel.addEventListener("keydown", workKey);
    app.appendChild(panel);
    measureGutter();
  }
  if (!sameView) {
    const fromDraft = document.activeElement === composer.area || (opener?.dataset.key === "timelines" && composer.area.value);
    if ((work.view === "timelines" || enteringOverlay) && fromDraft) {
      panel.dataset.returnKey = "composer";
    } else if (opener) panel.dataset.returnKey = opener.dataset.key;
  }
  if (panel.dataset.view === "changes" && work.tab === "activity") {
    const head = panel.querySelector(".work-head");
    const place = head.activityPlace;
    if (place && place.session === state.sessions.current && work.view === "activity") {
      activity.nextPage = place.page;
      activity.nextReader = place.reader;
      activity.nextTask = place.task;
      activity.nextPrompt = place.prompt;
    }
    head.activityPlace = null;
  }
  const returningFromPlan = panel.dataset.view === "plan" && work.view === "activity";
  const returningToSteps = ["timelines", "jobs"].includes(panel.dataset.view) && work.view === "activity";
  if (!sameView && work.view === "timelines") timelines.fromActivity = panel.dataset.view === "activity";
  panel.dataset.view = work.view;
  // Keep focus, hover and the selection indicator on the same controls across views.
  panel.querySelector(".work-scroll")?.remove();
  if (!panel.querySelector(".work-head")) panel.append(resizer(), workHeader(work));
  for (const tab of panel.querySelectorAll(".work-head .tab")) {
    const selected = tab.dataset.view === work.tab;
    tab.classList.toggle("on", selected);
    tab.tabIndex = selected ? 0 : -1;
    tab.setAttribute("aria-selected", String(selected));
    if (selected) tab.setAttribute("aria-controls", "work-content");
    else tab.removeAttribute("aria-controls");
  }
  const nav = panel.querySelector(".act-pages");
  if (work.tab !== "activity") nav?.remove();
  else if (!nav) panel.appendChild(activity.navigation(work.view));
  else activity.markPage(work.view === "timelines" ? "timelines" : activity.nextPage || "steps");
  const scroller = el("div", "work-scroll scroll");
  const body = el("div", "work-body");
  body.id = "work-content";
  body.setAttribute("role", "tabpanel");
  body.setAttribute("aria-labelledby", "work-tab-" + work.tab);
  scroller.appendChild(body);
  panel.appendChild(scroller);
  if (work.view === "timelines") {
    body.classList.add("timeline-pane");
    timelines.update(body, work.timelines || {}, state.sessions.current, state.controls, work.failed);
  } else if (work.view === "activity") activity.attach(body);
  else if (work.view === "plan") renderPlan(body, work);
  else if (work.view === "changes") renderChanges(body, work);
  else if (work.view === "jobs") jobs.update(body, work);
  updateWorkHeader(panel, work);
  renderTopbar();
  if (inside?.classList.contains("resize")) {
    const divider = panel.querySelector(".resize");
    (divider.tabIndex === 0 ? divider : panel.querySelector(".tab.on")).focus({ preventScroll: true });
  } else if (inside?.closest(".act-pages") && work.tab === "activity") {
    activity.nav.querySelector('[aria-pressed="true"]')?.focus({ preventScroll: true });
  } else if (work.view === "changes" && inside?.dataset.act === "change") {
    (panel.querySelector(".file.on") || panel.querySelector(".tab.on")).focus({ preventScroll: true });
  } else if (returningFromPlan && inside) {
    (panel.querySelector(".act-plan:not([hidden])") || panel.querySelector(".tab.on")).focus({ preventScroll: true });
  } else if (work.view === "jobs" && inside) {
    panel.querySelector(".tab.on").focus({ preventScroll: true });
  } else if (work.view === "plan" && inside && !inside.classList.contains("tab")) {
    panel.querySelector(".tab.on").focus({ preventScroll: true });
  } else if (had) {
    const again = had.startsWith("tab-") ? panel.querySelector(`.tab[data-view="${had.slice(4)}"]`) : panel.querySelector(`.work-head [data-key="${had}"]`);
    if (again) again.focus({ preventScroll: true });
  } else if (work.view === "timelines" && !sameView && !document.getElementById("overlay") && !document.activeElement.closest(".question")) {
    timelines.focusEntry();
  } else if (enteringOverlay || (returningToSteps && inside)) {
    panel.querySelector(".work-head .tab.on").focus({ preventScroll: true });
  }
}

function hasWork(work) {
  return { plan: work.plan.length, changes: work.changes.length || (work.git && work.git.files.length), jobs: work.jobs.length }[work.view];
}

function stateBox(body, name, title, words, tone) {
  const box = el("div", "state-box" + (tone ? " " + tone : ""));
  box.append(tone ? icon(name) : mark("faint"), el("div", "title", title), el("div", "", words));
  body.appendChild(box);
  return box;
}

function workFailed(body, work, memory) {
  const box = stateBox(body, "warning", work.failed, "Nothing in the session changed. Try again in a moment.", "failed");
  const actions = el("div", "actions");
  const again = el("button", "btn plain", "Try again");
  again.addEventListener("click", () => { busy(again); send({ type: "work_refresh" }); });
  actions.appendChild(again);
  if (work.failed_detail) {
    const more = el("button", "link-button", memory.failedDetail ? "Hide the details" : "Details");
    more.addEventListener("click", () => { memory.failedDetail = !memory.failedDetail; renderWork(); });
    actions.appendChild(more);
  }
  box.appendChild(actions);
  if (memory.failedDetail && work.failed_detail) box.appendChild(el("pre", "", work.failed_detail));
}

// Summarize only the current turn. A correction is part of its original task.
function planActivity() {
  const { task_running: running, question_open: asking } = state.controls;
  if (!running && !asking) return null;
  let task, question, step, foldedGroup, reply;
  for (let i = state.items.length - 1; i >= 0; i--) {
    const item = state.items[i];
    if (item.kind === "notice" && item.tone === "outcome") break;
    if (item.kind === "user" && !item.update) { task = item; break; }
    if (item.kind === "assistant" && item.streaming && !reply) reply = item;
    if (item.kind === "steps" && !item.done) {
      question ||= item.entries.find((entry) => entry.kind === "approval" && entry.state === "open");
      if (!step) {
        step = item.entries.findLast((entry) => entry.kind === "tool" && entry.state === "running");
        if (step && item.folded) foldedGroup = item.id;
      }
    }
  }
  const title = running && task ? (task.planTitle ??= planPreview(task.text)) : "";
  if (asking && question) {
    return {
      title, words: "Awaiting approval · " + (question.line || question.title),
      review: true, target: `[data-question="${question.id}"]`,
    };
  }
  if (!running || (!task && !step && !reply)) return null;
  if (step && !asking && state.status.activity !== "Stopping…") {
    return {
      title, words: [step.verb, step.subject].filter(Boolean).join(" ") + step.after,
      target: `[data-step="${step.id}"]`, foldedGroup,
    };
  }
  const words = asking ? "Waiting for your answer" : state.status.activity === "Stopping…" ? "Stopping…"
    : reply ? "Writing a reply" : (state.status.waiting || "Working").split(" · ")[0];
  const target = reply ? `[data-id="${reply.id}"] .answer` : task ? `[data-id="${task.id}"] .bubble` : "";
  return { title, words, target };
}

function planPreview(text) {
  const line = text.trim().replace(/\s+/gu, " ");
  const prefix = /^(.{96})(?=.)/u.exec(line);
  return prefix ? prefix[1].replace(/\s+\S{0,15}$/u, "").trimEnd() + "…" : line;
}

function updatePlanActivity() {
  const section = document.querySelector("#work .plan-activity");
  if (!section) return;
  const activity = planActivity();
  const jump = section.querySelector("button");
  const focused = document.activeElement === jump;
  section.hidden = !activity;
  if (activity) {
    const task = section.querySelector(".plan-task");
    const words = section.querySelector(".plan-operation");
    const title = activity.title;
    const operation = planPreview(activity.words);
    if (task.textContent !== title) task.textContent = title;
    task.hidden = !title;
    if (words.textContent !== operation) words.textContent = operation;
    section.classList.toggle("needs-answer", Boolean(activity.review));
    const label = activity.review ? "Review request" : "Show in conversation";
    if (jump.textContent !== label) jump.textContent = label;
    jump.dataset.target = activity.target;
    jump.foldedGroup = activity.foldedGroup;
    const target = activity.target && column().querySelector(activity.target);
    jump.hidden = !target && !jump.foldedGroup;
    if (target && focused && jump.pendingTarget === activity.target) showPlanTarget(jump);
    if (jump.pendingTarget !== activity.target) jump.pendingTarget = "";
  }
  if ((!activity || jump.hidden) && focused) {
    document.getElementById("work-tab-activity").focus({ preventScroll: true });
  }
}

function showPlanTarget(jump) {
  const selector = jump.dataset.target;
  const target = selector && column().querySelector(selector);
  if (!target) {
    if (!jump.pendingTarget && state.byId.get(jump.foldedGroup)?.folded) {
      jump.focus({ preventScroll: true });
      jump.pendingTarget = selector;
      send({ type: "fold", id: jump.foldedGroup });
    }
    return;
  }
  jump.pendingTarget = "";
  focusInConversation(target);
}

// The conversation's entry for a row of the activity: its step, by the result's number
// in the journal, else by its call, newest first; or the question that waits.
function inConversation(row, result, alone) {
  const entries = state.items.flatMap((item) => (item.kind === "steps" ? item.entries : []));
  const calls = row.calls || [];
  if (row.kind === "you" && row.running) return entries.findLast((each) => each.kind === "approval" && each.state === "open" && calls.includes(each.call));
  const steps = entries.filter((each) => each.kind === "tool");
  if (Number.isInteger(result)) return steps.findLast((each) => each.result_seq === result);
  const found = row.parent || !alone ? [] : steps.filter((each) => each.call && calls.includes(each.call));
  return found.length === 1 ? found[0] : null;
}

// Show an entry in the conversation: its task unfolds, its step opens and takes the focus.
let wanted = null;
function showInConversation(entry) {
  const group = state.items.find((item) => item.kind === "steps" && item.entries.some((each) => each.id === entry.id));
  if (!group) { wanted = null; return; }
  if (entry.kind === "approval") { wanted = null; showQuestion(); return; }
  if (group.folded) {
    // Asked for once: the page goes on when the unfolded task arrives.
    if (wanted?.id !== entry.id) send({ type: "fold", id: group.id });
    wanted = entry;
    return;
  }
  wanted = null;
  const memory = memoryFor(group.id);
  const step = group.entries.find((each) => each.id === entry.id);
  if (!memory["step" + step.id]) {
    memory["step" + step.id] = true;
    if (step.recorded && !step.output && !step.action && !step.diffs.length) send({ type: "details", id: step.id, next: false });
    rerender(group.id);
  }
  focusInConversation(column().querySelector(`[data-step="${step.id}"]`));
}

function showQuestion() {
  focusInConversation(column().querySelector(".question[data-question]"));
}

function focusInConversation(target) {
  if (!target) return;
  if (!target.matches("button, [tabindex]")) target.tabIndex = -1;
  target.focus({ preventScroll: true });
  state.follow = false;
  target.scrollIntoView({ block: "center" });
  if (document.getElementById("app").classList.contains("overlay-work")) send({ type: "work_close" });
}

// Out of the panel with Escape: it closes where it lies over the conversation.
function leaveWork() {
  if (document.getElementById("app").classList.contains("overlay-work")) send({ type: "work_close" });
  else composer.area.focus({ preventScroll: true });
}

function renderPlan(body, work) {
  let list = body.querySelector(".plan-list");
  if (!list) {
    const section = el("section", "plan-activity");
    const heading = el("h3", "", "Current task");
    const jump = el("button", "link-button");
    jump.addEventListener("click", () => showPlanTarget(jump));
    jump.addEventListener("blur", () => { jump.pendingTarget = ""; });
    section.append(heading, el("p", "plan-task"), el("p", "plan-operation"), jump);
    list = el("div", "plan-list");
    body.append(section, list);
    const observer = new ResizeObserver(() => {
      if (!list.isConnected) observer.disconnect();
      else sizePlanLocator(list);
    });
    observer.observe(body);
    observer.observe(body.parentElement);
  }
  updatePlanActivity();
  const memory = memoryFor("work");
  const key = JSON.stringify([work.plan, work.plan_notice, work.loading && !work.plan.length,
    work.message, work.failed, work.failed_detail, memory.failedDetail]);
  if (list.planKey === key) return;
  list.planKey = key;
  const focused = list.contains(document.activeElement) && document.activeElement.matches(".plan-step, .plan-locate, .plan-collapse")
    ? document.activeElement : null;
  const scroller = body.parentElement;
  const scroll = scroller.scrollTop;
  const top = scroller.getBoundingClientRect().top;
  const oldRows = [...list.querySelectorAll(".plan-step")];
  const anchor = scroll && oldRows.find(row => row.getBoundingClientRect().bottom > top);
  const anchorTop = anchor ? anchor.getBoundingClientRect().top : 0;
  list.replaceChildren();
  if (work.failed) workFailed(list, work, memory);
  else if (work.plan.length) workPlan(list, work);
  else if (work.loading) list.appendChild(el("div", "skeleton"));
  else list.appendChild(el("p", "work-note plan-empty", "No plan yet"));
  if (work.message) list.appendChild(el("p", "work-note", work.message));
  sizePlanLocator(list);
  if (!scroll && !focused) return;
  const rows = [...list.querySelectorAll(".plan-step")];
  function replacement(prior) {
    if (!prior?.classList.contains("plan-step")) return null;
    if (prior.dataset.planId) return rows.find(row => row.dataset.planId === prior.dataset.planId);
    // Older clients sent only text and owner. Identical labels cannot identify a row.
    const same = row => row.textContent === prior.textContent;
    if (oldRows.filter(same).length !== 1) return null;
    const matches = rows.filter(same);
    return matches.length === 1 ? matches[0] : null;
  }
  if (scroll) {
    scroller.scrollTop = scroll;
    const sameAnchor = replacement(anchor);
    if (sameAnchor) scroller.scrollTop += sameAnchor.getBoundingClientRect().top - anchorTop;
  }
  if (focused) {
    const same = focused.matches(".plan-collapse") ? list.querySelector(".plan-collapse") : focused.matches(".plan-locate") ? list.querySelector(".plan-locate:not([hidden])") : replacement(focused);
    (same || document.getElementById("work-tab-activity")).focus({ preventScroll: true });
  }
}

function sizePlanLocator(list) {
  const button = list.querySelector(".plan-locate");
  const target = list.querySelector(".plan-step[data-plan-target]");
  if (!button || !target) return;
  const scroller = list.closest(".work-scroll");
  const style = getComputedStyle(button);
  const extra = button.hidden ? 0 : button.offsetHeight + parseFloat(style.marginTop) + parseFloat(style.marginBottom) + parseFloat(getComputedStyle(list).rowGap);
  const bottom = target.getBoundingClientRect().bottom - scroller.getBoundingClientRect().top + scroller.scrollTop - extra;
  const hadFocus = document.activeElement === button;
  button.hidden = bottom <= scroller.clientHeight + 1;
  if (button.hidden && hadFocus) target.focus({ preventScroll: true });
}

function workPlan(body, work) {
  const done = work.plan.filter((step) => step.status === "done").length;
  const head = el("button", "work-title plan-collapse");
  head.setAttribute("aria-expanded", "true");
  head.setAttribute("aria-label", "Collapse plan and return to steps");
  tip(head, `${Math.round(100 * done / work.plan.length)}% done · Return to steps`, "Esc");
  head.addEventListener("click", () => send({ type: "work", view: "activity" }));
  head.append(el("span", "", "Plan"), el("span", "muted tabular", `${done} of ${work.plan.length} done`), icon("down", "small"));
  body.appendChild(head);
  const track = el("div", "progress");
  const fill = el("i");
  fill.style.width = `${(done * 100) / work.plan.length}%`;
  if (done === work.plan.length) fill.className = "full";
  track.appendChild(fill);
  body.appendChild(track);
  const active = work.plan.filter(step => step.status === "in_progress");
  const target = active[0] || work.plan.find(step => step.status === "pending");
  if (target) {
    const position = work.plan.indexOf(target) + 1;
    const status = !active.length ? "First pending" : active.length === 1 ? "Marked in progress" : `First of ${active.length} marked in progress`;
    const label = `${status} · Step ${position} of ${work.plan.length}`;
    const jump = el("button", "plan-locate");
    jump.hidden = true;
    jump.setAttribute("aria-label", `Show step ${position} of ${work.plan.length}, ${status.toLowerCase()}. ${target.text}`);
    jump.append(el("span", "plan-locate-status", label), el("span", "plan-locate-title", target.text), icon("down", "small"));
    jump.addEventListener("click", () => {
      const row = body.querySelector(".plan-step[data-plan-target]");
      if (!row) return;
      row.focus({ preventScroll: true });
      row.scrollIntoView({ block: "center", behavior: "instant" });
    });
    body.appendChild(jump);
  }
  for (const step of work.plan) {
    const row = el("div", "plan-step " + step.status);
    row.tabIndex = -1;
    if (step.id) row.dataset.planId = step.id;
    if (step === target) row.dataset.planTarget = "";
    const status = { in_progress: "Marked in progress", pending: "Pending", done: "Marked done" }[step.status] || "Status not reported";
    row.setAttribute("aria-label", `${status}. ${step.text}${step.owner ? " · " + step.owner : ""}`);
    const box = step.status === "in_progress" ? stateMark("running", true) : el("span", "check");
    if (step.status === "done") box.appendChild(icon("check", "small"));
    if (step.status === "in_progress") box.classList.add("check");
    row.append(box, el("span", "words", step.text));
    if (step.owner) row.appendChild(el("span", "pill plain", step.owner));
    body.appendChild(row);
  }
  // The runtime's caveat, in plain words: the ticks are the model's own report.
  if (work.plan_notice) body.appendChild(el("p", "work-note", "The model ticks these steps as it reports them; the changes and the conversation show what was done."));
}

const LETTER_WORDS = { M: "Changed", A: "Added", D: "Deleted", R: "Put back as it was", "!": "Changed again since Gear Fifth's change", "?": "Not known" };
const GIT_WORDS = { M: "Modified", A: "Added", D: "Deleted", T: "Type changed", U: "Both sides changed: a merge conflict" };

// Every row of the review pane in order: the session's files, then git's staged and not staged.
function changeRows(work) {
  const rows = [...work.changes];
  const tree = work.git;
  if (tree) for (const area of ["staged", "unstaged"]) rows.push(...tree.files.filter((item) => item.area === area));
  return rows;
}

function fileRow(item, work, words, fullPath = false) {
  const on = item.key === work.selected;
  const row = el("button", "file" + (on ? " on" : ""));
  if (fullPath) row.setAttribute("aria-label", item.path);
  row.dataset.path = item.path;
  row.dataset.key = item.key;
  row.setAttribute("role", "option");
  row.setAttribute("aria-selected", on ? "true" : "false");
  const parts = item.path.split("/");
  const letter = tip(el("span", "letter " + (item.letter === "!" ? "warn" : item.letter === "?" ? "unknown" : item.letter), item.letter || "M"), words);
  const dir = parts.length > 1 ? parts.slice(0, -1).join("/") + "/" : "";
  const folder = el("span", "dir");
  folder.appendChild(el("bdi", "", dir));
  if (dir && !fullPath) cutFolder(folder, dir);
  // A long name loses its start, never its end: the end says what the file is.
  const name = el("span", "name");
  name.appendChild(el("bdi", "", parts[parts.length - 1]));
  const quiet = item.kind && item.kind !== "text";
  row.append(letter, fit(name, item.path), fit(folder, item.path), quiet ? el("span", "kind muted", KIND_WORDS[item.kind] || "") : counts(item.added, item.removed));
  row.addEventListener("click", () => send({ type: "change", path: item.key }));
  return row;
}

const KIND_WORDS = { binary: "binary", large: "large", protected: "protected", link: "link", submodule: "submodule", unavailable: "unreadable" };

function fileList(items, work, label, words, fullPath = false) {
  const files = el("div", "files");
  files.setAttribute("role", "listbox");
  files.setAttribute("aria-label", label);
  for (const item of items) files.appendChild(fileRow(item, work, words(item), fullPath));
  return files;
}

function changeFind(body) {
  const bar = el("div", "change-find search");
  const field = el("input");
  field.type = "text";
  field.placeholder = "Find changed file";
  field.setAttribute("aria-label", "Find changed file by path");
  field.autocomplete = "off";
  field.spellcheck = false;
  const clear = iconButton("x", "Clear file filter", "Esc", () => {
    field.value = "";
    field.focus();
    renderChanges(body, state.work);
  }, "clear");
  const hint = tip(el("kbd", "keys", "/"), "Find a changed file");
  field.addEventListener("input", () => renderChanges(body, state.work));
  field.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      if (field.value) clear.click();
      else {
        (body.querySelector(".file.on") || document.getElementById("work-tab-changes")).focus({ preventScroll: true });
        bar.expanded = false;
        renderChanges(body, state.work);
      }
    } else if (["ArrowDown", "ArrowUp", "Enter"].includes(event.key)) {
      const rows = body.querySelectorAll(".change-index .file");
      if (!rows.length) return;
      event.preventDefault();
      event.stopPropagation();
      const row = event.key === "ArrowUp" ? rows[rows.length - 1] : rows[0];
      row.focus();
      if (event.key === "Enter" && rows.length === 1) row.click();
    }
  });
  bar.append(icon("search", "small"), field, hint, clear);
  return bar;
}

function gitChangeWords(item) {
  return item.status === "untracked" ? "New, not yet added to git" : GIT_WORDS[item.letter] || "Changed";
}

function matchingChanges(index, rows, work, query) {
  const words = query.normalize("NFC").toLowerCase().split(/\s+/u);
  const found = rows.filter((item) => {
    const path = item.path.normalize("NFC").toLowerCase();
    return words.every((word) => path.includes(word));
  });
  const results = el("div", "change-matches");
  if (!found.length) {
    const empty = el("p", "work-note", "No matching files");
    empty.setAttribute("role", "status");
    results.appendChild(empty);
  }
  for (const [area, label] of [["", "Session edits"], ["staged", "Staged"], ["unstaged", "Not staged"]]) {
    const items = found.filter((item) => (item.area || "") === area);
    if (!items.length) continue;
    results.appendChild(el("div", "change-match-group", label));
    const describe = area ? gitChangeWords : (item) => LETTER_WORDS[item.letter] || "Changed";
    results.appendChild(fileList(items, work, label, describe, true));
  }
  index.appendChild(results);
}

function renderChanges(body, work) {
  let index = body.querySelector(".change-index");
  let inspector = body.querySelector(".change-inspector");
  if (!index) {
    body.classList.add("change-layout");
    index = el("div", "change-index scroll");
    inspector = el("section", "change-inspector scroll");
    inspector.setAttribute("aria-label", "Selected file changes");
    body.again = iconButton("refresh", "Read again", "", () => send({ type: "work_refresh" }), "change-again");
    body.append(changeFind(body), index, inspector);
  }
  const active = document.activeElement;
  const focusedFile = active.closest(".file")?.dataset.key;
  const session = state.sessions.current;
  const sessionChanged = body.changeSession !== session;
  body.changeSession = session;
  const bar = body.querySelector(".change-find");
  const field = bar.querySelector("input");
  if (sessionChanged) {
    field.value = "";
    bar.expanded = false;
  }
  const all = changeRows(work);
  if (!all.length && !work.loading && !work.failed) {
    field.value = "";
    bar.expanded = false;
  }
  const query = field.value.trim();
  const memory = memoryFor("work");
  const loading = work.loading && !hasWork(work);
  body.again.hidden = Boolean(work.failed);
  bar.hidden = work.failed || loading || !all.length || (all.length < 10 && !bar.expanded && !query);
  if (bar.hidden && bar.contains(active)) document.getElementById("work-tab-changes").focus({ preventScroll: true });
  bar.querySelector(".clear").hidden = !field.value;
  bar.querySelector(".keys").hidden = Boolean(field.value);
  const queryChanged = index.query !== query;
  index.query = query;
  const indexKey = JSON.stringify([session, query, work.changes, work.git, work.commands_note,
    work.failed, work.failed_detail, memory.failedDetail, loading, work.message]);
  if (index.changeKey !== indexKey) {
    index.changeKey = indexKey;
    const top = sessionChanged || queryChanged ? 0 : index.scrollTop;
    index.replaceChildren();
    if (work.failed) workFailed(index, work, memory);
    else if (loading) {
      for (let i = 0; i < 5; i++) index.appendChild(el("div", "skeleton" + (i % 2 ? " short" : "")));
    } else if (query) matchingChanges(index, all, work, query);
    else workChanges(index, work);
    if (work.message) index.appendChild(el("p", "work-note", work.message));
    index.scrollTop = top;
  }
  // Read again: beside the find field, else beside the first heading, scrolling with it.
  if (body.again.parentElement !== (bar.hidden ? index : body)) {
    if (bar.hidden) index.append(body.again);
    else bar.after(body.again);
    if (active === body.again) active.focus({ preventScroll: true });
  }
  const chosen = work.selected_path && !work.failed && !loading
    && all.find((item) => item.key === work.selected);
  const previous = inspector.dataset.key;
  const selected = chosen ? chosen.key : "";
  const rows = index.querySelectorAll(".file");
  let current;
  for (const row of rows) {
    const on = row.dataset.key === selected;
    row.classList.toggle("on", on);
    row.setAttribute("aria-selected", String(on));
    if (on) current = row;
  }
  const previewKey = JSON.stringify([session, selected, work.selected_path, work.diff, work.too_large, work.diff_note]);
  if (inspector.changeKey !== previewKey) {
    inspector.changeKey = previewKey;
    inspector.dataset.key = selected;
    inspector.hidden = !chosen;
    inspector.replaceChildren();
    if (chosen) {
      const scope = { staged: "Staged change", unstaged: "Unstaged change" }[chosen.area] || "Session edit";
      inspector.appendChild(el("h3", "change-scope", scope));
      if (!work.diff.length) inspector.appendChild(el("div", "change-path", chosen.path));
      selectedDiff(inspector, work, chosen);
    }
    if (previous !== selected || sessionChanged) inspector.scrollTop = 0;
  }
  if (queryChanged && !query && current) current.scrollIntoView({ block: "nearest", behavior: "instant" });
  if (focusedFile) {
    const target = previous !== selected && current ? current : [...rows].find((row) => row.dataset.key === focusedFile);
    (target || document.getElementById("work-tab-changes")).focus({ preventScroll: true });
    if (target && previous !== selected) target.scrollIntoView({ block: "nearest", behavior: "instant" });
  } else if (!active.isConnected && body.isConnected) {
    (current || document.getElementById("work-tab-changes")).focus({ preventScroll: true });
  }
}

function selectedDiff(body, work, chosen) {
  for (const file of work.diff) {
    body.appendChild(diff(file, { pinned: true, feedbackScope: feedbackScope(file, work, chosen) }));
  }
  if (work.too_large || work.diff_note) {
    const note = el("div", "work-callout");
    const words = el("div", "words");
    words.appendChild(el("span", "", work.diff_note || "This diff is too large to show here."));
    const selected = work.selected_path;
    if (selected) {
      const open = el("button", "link-button", "Open in the editor");
      open.addEventListener("click", () => send({ type: "open_file", path: selected }));
      words.appendChild(open);
    }
    note.append(icon("info", "small"), words);
    body.appendChild(note);
  }
}

function changeGroup(body, name, title, extra) {
  const head = el("div", "work-group");
  head.append(el("span", "group-name", name));
  if (extra) head.appendChild(extra);
  body.appendChild(head);
  if (title) body.appendChild(title);
}

function workChanges(body, work) {
  const tree = work.git;
  if (!work.changes.length && !tree) {
    stateBox(body, "edit", "No files edited", "Files that Gear Fifth edits in this session appear here, with their diffs.");
    commandsNote(body, work);
    return;
  }
  if (tree) changeGroup(body, "This session");
  if (work.changes.length) {
    const added = work.changes.reduce((sum, item) => sum + item.added, 0);
    const removed = work.changes.reduce((sum, item) => sum + item.removed, 0);
    const head = el("div", "work-title");
    // Files put back by undo are not changes any more: the title says so.
    const back = work.changes.filter((item) => item.letter === "R").length;
    const changed = work.changes.length - back;
    // The files Gear Fifth edited, as the task's facts and the terminal count them.
    const title = changed ? `${plural(changed, "file")} edited` + (back ? `, ${back} put back` : "") : `${plural(back, "file")} put back`;
    head.append(el("span", "tabular", title), counts(added, removed));
    body.appendChild(head);
    body.appendChild(fileList(work.changes, work, "Files changed in this session", (item) => LETTER_WORDS[item.letter] || "Changed"));
    const undoRow = el("div", "work-undo");
    const undo = el("button", "chip-button undo");
    undo.append(icon("undo", "small"), document.createTextNode("Undo the last task"));
    undo.addEventListener("click", () => askUndo(undo, work.changes.map((item) => item.path)));
    const history = el("button", "link-button", "Undo history");
    history.addEventListener("click", () => send({ type: "undo", list: true }));
    undoRow.append(undo, history);
    body.appendChild(undoRow);
    commandsNote(body, work);
  } else {
    body.appendChild(el("p", "work-note", "Gear Fifth has not edited a file in this session."));
    commandsNote(body, work);
  }
  if (tree) workingTree(body, work, tree);
}

// What the commands changed is not in the list of the files Gear Fifth edited; with
// Git, Working tree shows it (the runtime's words, as /details changes says them).
function commandsNote(body, work) {
  if (!work.commands_note) return;
  const note = el("div", "work-callout");
  note.append(icon("command", "small"), el("span", "", work.commands_note));
  body.appendChild(note);
}

function workingTree(body, work, tree) {
  const where = tree.branch ? tree.branch : tree.detached ? "detached at " + tree.commit : "";
  changeGroup(body, "Working tree", null, where ? tip(el("span", "pill plain branch", where), tree.branch ? "The current branch" : "No branch: HEAD is a commit") : null);
  if (tree.failed) {
    const stale = tree.files.length ? " Showing the last successful read." : "";
    body.appendChild(el("p", "work-note", tree.failed + stale));
    if (!tree.files.length) return;
  }
  if (!tree.files.length) { body.appendChild(el("p", "work-note", "Nothing to commit: the files match the last commit.")); return; }
  const text = tree.files.filter((item) => item.kind === "text");
  const head = el("div", "work-title");
  const words = [tree.staged ? `${tree.staged} staged` : "", tree.unstaged ? `${tree.unstaged} not staged` : ""].filter(Boolean).join(", ");
  head.append(el("span", "tabular", words), counts(text.reduce((sum, item) => sum + item.added, 0), text.reduce((sum, item) => sum + item.removed, 0)));
  body.appendChild(head);
  for (const [area, label] of [["staged", "Staged"], ["unstaged", "Not staged"]]) {
    const items = tree.files.filter((item) => item.area === area);
    if (!items.length) continue;
    const sub = el("div", "work-sub");
    sub.append(el("span", "", label), el("span", "muted tabular", String(items.length)));
    body.appendChild(sub);
    body.appendChild(fileList(items, work, label + " changes", gitChangeWords));
  }
  if (tree.truncated && tree.total > tree.files.length) body.appendChild(el("p", "work-note", `Showing ${tree.files.length} of ${tree.total} files.`));
}

// Keys in the review pane: J and K (or the arrows) between files, N and P between changes.
function workKey(event) {
  const tab = event.target.closest('[role="tab"]');
  if (tab && !event.ctrlKey && !event.altKey && !event.metaKey && ["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) {
    event.preventDefault();
    const tabs = [...tab.parentElement.children];
    const next = { Home: 0, End: tabs.length - 1, ArrowLeft: tabs.indexOf(tab) - 1, ArrowRight: tabs.indexOf(tab) + 1 }[event.key];
    const target = tabs[(next + tabs.length) % tabs.length];
    target.focus();
    target.click();
    return;
  }
  if (event.defaultPrevented || event.isComposing) return;
  const pages = event.currentTarget.querySelector(".act-pages");
  if (pages && !event.ctrlKey && !event.metaKey && !event.altKey && !event.target.closest("input, textarea, select, [contenteditable=true]")) {
    const current = event.target.closest("[data-page]");
    const keys = [...pages.children];
    const index = keys.indexOf(current);
    const move = {Home: 0, End: keys.length - 1, ArrowLeft: index - 1, ArrowRight: index + 1}[event.key];
    const target = /^[1-3]$/.test(event.key) ? keys[Number(event.key) - 1]
      : index >= 0 && Number.isInteger(move) ? keys[(move + keys.length) % keys.length] : null;
    if (target) {
      event.preventDefault();
      event.stopPropagation();
      target.focus({preventScroll: true});
      target.click();
      return;
    }
  }
  if (event.key === "Escape" && document.querySelector("#overlay, .menu:not(.slash)")) return;
  if (state.work.view === "timelines" && timelines.key(event)) return;
  if (event.target.closest("input, textarea") || event.metaKey || event.ctrlKey || event.altKey) return;
  const work = state.work;
  if (event.key === "Escape" && (work.view === "plan" || work.view === "jobs")) {
    event.preventDefault();
    event.stopPropagation();
    send({ type: "work", view: "activity" });
    return;
  }
  if (event.key === "Escape" && work.view === "activity") return activity.back(event);
  if (work.view !== "changes") return;
  const name = event.key.toLowerCase();
  if (name === "escape") {
    event.preventDefault();
    event.stopPropagation();
    const body = event.currentTarget.querySelector(".work-body");
    const bar = body.querySelector(".change-find");
    const field = bar.querySelector("input");
    if (!bar.expanded && !field.value) return leaveWork();
    bar.expanded = false;
    field.value = "";
    renderChanges(body, work);
    return;
  }
  if (name === "/" && !work.failed && hasWork(work)) {
    event.preventDefault();
    const bar = event.currentTarget.querySelector(".change-find");
    bar.hidden = false;
    bar.expanded = true;
    const field = bar.querySelector("input");
    field.focus();
    field.select();
    return;
  }
  if (["j", "k", "arrowdown", "arrowup"].includes(name)) {
    const rows = [...event.currentTarget.querySelectorAll(".change-index .file")];
    if (!rows.length) return;
    event.preventDefault();
    const here = event.target.closest(".change-index .file") || rows.find((row) => row.dataset.key === work.selected);
    const step = name === "j" || name === "arrowdown" ? 1 : -1;
    const index = rows.indexOf(here);
    const next = index < 0 ? rows.at(step > 0 ? 0 : -1) : rows[(index + step + rows.length) % rows.length];
    next.focus({ preventScroll: true });
    next.click();
  } else if (name === "n" || name === "p") {
    event.preventDefault();
    const hunks = Array.from(document.querySelectorAll("#work .drow.hunk"));
    if (!hunks.length) return;
    const at = hunks.findIndex((hunk) => hunk.classList.contains("current"));
    const next = hunks[(at + (name === "n" ? 1 : hunks.length - 1) + (at < 0 && name === "p" ? 1 : 0)) % hunks.length];
    for (const hunk of hunks) hunk.classList.toggle("current", hunk === next);
    next.scrollIntoView({ block: "start", behavior: motion() ? "smooth" : "auto" });
  }
}

function openContext() {
  const panel = el("div", "panel context-report");
  panel.setAttribute("role", "dialog");
  panel.setAttribute("aria-label", "Context and usage");
  const head = el("div", "panel-head");
  const close = iconButton("x", "Close", "Esc", closeOverlay);
  head.append(el("h2", "", "Context and usage"), close);
  panel.append(head, el("div", "context-body scroll"));
  overlay(panel);
  renderContextReport();
  close.focus();
}

function renderContextReport() {
  const body = document.querySelector("#overlay .context-body");
  if (!body) return;
  const { usage } = state.work;
  const context = { ...state.work.context, tokens: state.status.context_tokens, window: state.status.context_window };
  const signature = JSON.stringify([usage, context]);
  if (body.signature === signature) return;
  body.signature = signature;
  const keep = body.scrollTop;
  const focused = body.contains(document.activeElement) && document.activeElement.classList[0];
  body.replaceChildren();
  const known = context.tokens !== null && context.tokens !== undefined;
  const card = el("div", "context-card");
  const words = el("div");
  // The composer already shows the last task's token count and window size.
  if (known && context.window) {
    const left = Math.max(0, context.window - context.tokens);
    const ratio = left / context.window;
    const figure = el("div", "ring-figure");
    figure.append(ringFigure(ratio, 72, 6, context.tokens / context.window), el("span", "", `${Math.round(ratio * 100)}%`));
    card.append(figure);
    words.append(el("div", "title", "Context left"), el("div", "muted", left.toLocaleString() + " tokens after the last task."));
  } else {
    const message = known ? "Context window size unknown." : usage.tasks ? "No context count reported." : "Shown after the first task.";
    words.appendChild(el("div", "muted", message));
  }
  const detail = el("button", "link-button", "What fills the context");
  detail.addEventListener("click", () => send({ type: "context_detail" }));
  words.appendChild(detail);
  card.append(words);
  body.appendChild(card);
  const figures = el("div", "figures");
  for (const [value, label] of [[usage.tasks, "Tasks"], [usage.calls, "Model calls"]]) {
    const box = el("div");
    box.append(el("div", "big", value.toLocaleString()), el("div", "muted", label));
    figures.appendChild(box);
  }
  body.appendChild(figures);
  const largest = Math.max(usage.input, usage.output, 1);
  for (const [label, value, kind] of [["Tokens in", usage.input, "in"], ["Tokens out", usage.output, "out"]]) {
    const row = el("div", "meter");
    const words2 = el("div", "meter-words");
    words2.append(el("span", "", label), el("strong", "", compact(value)));
    const track2 = el("div", "track");
    const fill = el("i", kind);
    fill.style.width = `${Math.max(value ? 3 : 0, (value * 100) / largest)}%`;
    track2.appendChild(fill);
    row.append(words2, track2);
    body.appendChild(row);
  }
  body.appendChild(el("p", "work-note", "Counted since the app opened this session." + (usage.partial ? " Some attempts reported no usage, so the counts are partial." : "")));
  if (context.detail) body.appendChild(output(context.detail, "/details context", memoryFor("context")));
  if (context.message) body.appendChild(el("p", "work-note", context.message));
  body.scrollTop = keep;
  if (focused) body.querySelector("." + focused)?.focus({ preventScroll: true });
}

function describePanelToggle(toggle, view) {
  const adjustable = view.beside && view.maxPanel > LAYOUT.panel;
  if (!adjustable && document.activeElement === toggle) {
    document.querySelector("#work .tab.on")?.focus({ preventScroll: true });
  }
  toggle.hidden = !adjustable;
  const narrow = view.panel >= view.maxPanel;
  const label = narrow ? "Narrow panel" : "Widen panel";
  if (toggle.getAttribute("aria-label") !== label) {
    toggle.setAttribute("aria-label", label);
    tip(toggle, label);
    toggle.replaceChildren(icon(narrow ? "narrow" : "widen", "small"));
  }
}

function saveWorkWidth(width) {
  panelOverride = 0;
  if (state.settings.work_width !== width) {
    state.settings.work_width = width;
    send({ type: "work_width", width });
  }
  layout();
}
function describeWorkWidth(handle, view) {
  const adjustable = view.beside && view.maxPanel > LAYOUT.panel;
  if (!adjustable && document.activeElement === handle) {
    document.querySelector("#work .tab.on")?.focus({ preventScroll: true });
  }
  handle.tabIndex = adjustable ? 0 : -1;
  if (view.beside) {
    handle.setAttribute("aria-valuemin", String(LAYOUT.panel));
    handle.setAttribute("aria-valuemax", String(view.maxPanel));
    handle.setAttribute("aria-valuenow", String(view.panel));
    handle.setAttribute("aria-valuetext", `${view.panel} pixels`);
  }
}

function resizer() {
  const handle = el("div", "resize");
  handle.setAttribute("role", "separator");
  handle.setAttribute("aria-orientation", "vertical");
  handle.setAttribute("aria-label", "Work panel width");
  handle.setAttribute("aria-controls", "work");
  describeWorkWidth(handle, frame());
  tip(handle, "Drag or use the arrow keys to resize. Double-click or press 0 to reset.");
  handle.addEventListener("keydown", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const view = frame();
    if (!view.beside) return;
    let width;
    switch (event.key) {
      case "ArrowLeft": width = Math.min(view.maxPanel, view.panel + 32); break;
      case "ArrowRight": width = Math.max(LAYOUT.panel, view.panel - 32); break;
      case "Home": width = LAYOUT.panel; break;
      case "End": width = view.maxPanel; break;
      case "0": width = 0; break;
      default: return;
    }
    event.preventDefault();
    event.stopPropagation();
    if (width !== view.panel) saveWorkWidth(width);
  });
  handle.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    hideTip();
    handle.setPointerCapture(event.pointerId);
    handle.classList.add("dragging");
    document.body.classList.add("resizing");
    const move = (moved) => {
      dragWidth = Math.max(1, Math.round(window.innerWidth - moved.clientX));
      dragWidth = frame().panel || dragWidth;
      layout();
    };
    const up = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", up);
      handle.classList.remove("dragging");
      document.body.classList.remove("resizing");
      const width = dragWidth;
      dragWidth = 0;
      if (width) saveWorkWidth(width);
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up);
  });
  handle.addEventListener("dblclick", () => saveWorkWidth(0));
  return handle;
}

// Undo: what it will put back, then one confirm; the runtime's own /undo does it.
function askUndo(anchor, files) {
  closeMenus(true);
  const menu = el("div", "menu undo-confirm");
  menu.tabIndex = -1;
  menu.appendChild(el("div", "menu-title", `Put back ${plural(files.length, "file")} as they were before this task?`));
  const list = el("div", "undo-files");
  for (const file of files.slice(0, 8)) list.appendChild(fit(el("div", "", file)));
  if (files.length > 8) list.appendChild(el("div", "", `and ${files.length - 8} more`));
  menu.appendChild(list);
  const actions = el("div", "undo-actions");
  const yes = el("button", "btn primary plain", "Undo");
  const before = document.activeElement;
  yes.addEventListener("click", () => { closeMenus(); send({ type: "undo", list: false }); giveBack(null, composer && composer.area); });
  const keep = el("button", "btn plain", "Keep the changes");
  keep.addEventListener("click", () => { closeMenus(); giveBack(null, before); });
  actions.append(yes, keep);
  menu.appendChild(actions);
  menu.addEventListener("keydown", (event) => { if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); closeMenus(); giveBack(null, before); } });
  place(menu, anchor, "up");
  yes.focus({ preventScroll: true });
}

// ------------------------------------------------------------------ document mode

// The documents in this folder, before the first question: what an index would
// hold, and the one question that makes it, as the runtime says them.
function renderDocs(item) {
  const node = el("div", "item docs-offer");
  const card = el("div", "question docs" + (item.state === "asking" ? "" : " settled"));
  const kicker = el("div", "kicker");
  kicker.append(icon("docs", "small"), document.createTextNode("Document mode"));
  const [lead, ...rest] = item.intro && item.intro.length ? item.intro : [item.folder ? `The documents in ${item.folder}` : "The documents in this folder"];
  card.append(kicker, el("h3", "", lead));
  for (const line of rest) card.appendChild(el("p", "consequence", line));
  if ((item.facts || []).length) {
    const facts = el("ul", "docs-facts");
    for (const fact of item.facts) facts.appendChild(el("li", "", fact));
    card.appendChild(facts);
  }
  if (item.state === "asking" || item.state === "empty") {
    if (item.question) card.appendChild(el("p", "docs-question", item.question));
    const answers = el("div", "answers");
    const words = { yes: "Make the index", no: "Not now" };
    for (const choice of item.choices || []) {
      const button = el("button", "btn " + (choice.answer === "yes" ? "primary plain" : "plain"), words[choice.answer] || choice.label);
      button.addEventListener("click", () => { busy(button); send({ type: "docs", answer: choice.answer }); });
      answers.appendChild(button);
    }
    if (item.note) answers.appendChild(el("span", "docs-note", item.note));
    if (answers.childElementCount) card.appendChild(answers);
  } else if (item.state === "building") {
    const progress = el("div", "docs-progress");
    progress.append(stateMark("running", true), el("span", "", item.progress || "Reading the documents…"), el("span", "grow"), el("span", "hint", "Esc stops; nothing is kept"));
    card.appendChild(progress);
  } else if (item.result) {
    const tone = item.state === "done" ? " undo" : item.state === "failed" ? " warning" : "";
    const done = el("div", "review" + tone);
    done.append(icon(item.state === "done" ? "check" : item.state === "failed" ? "warning" : "info", "small"), document.createTextNode(item.result));
    card.appendChild(done);
  }
  node.appendChild(card);
  return node;
}

// ------------------------------------------------------------------ the layout rule
// The sidebar takes 301 points, folding to 54 in narrow windows. The conversation
// and the message box are one column of 760 points at the Normal size, centred in
// the main area: wider windows give both sides the same space; narrower ones take
// that space first, down to 48 points a side, and only then narrow the column. The
// work panel, when the person opens it, takes its width from the right of the main
// area, and the column centres in what is left. A window too narrow for the panel
// beside the conversation folds the list into the rail first; when even that is not
// enough, the panel lies over the conversation.

const LAYOUT = {
  rail: 54,
  sidebar: 301,
  column: 760, // the column at the Normal size
  side: 48, // the least space on each side of the column
  sideNarrow: 16, // ... in a narrow area (a large zoom), which keeps the column readable
  conversation: 640, // the narrowest conversation beside the panel
  alone: 480, // the narrowest conversation beside the list, without the panel
  panel: 360, // the narrowest panel
  roomy: 400, // the panel's usual width where the conversation still has 720 beside it
  beside: 720,
  room: 72, // the space a side keeps when the panel opens at its usual width
  widest: 560, // the panel's usual width at most
  maxPanel: 1200, // largest width retained by the desktop settings
};
let dragWidth = 0;
let panelOverride = 0;

// Where everything goes at this window width. ``panel`` is the panel's width.
function frame(width = window.innerWidth) {
  const open = Boolean(state.work && state.work.open);
  const wanted = state.sidebarOpen !== false;
  const full = LAYOUT.sidebar;
  const both = LAYOUT.conversation + LAYOUT.panel;
  // The list folds into the rail when the conversation would be too narrow beside
  // it: with the panel open, or alone in a narrow window (a large zoom). The rail's
  // Sessions button then shows the list over the conversation.
  const rail = wanted && width - full < (open ? both : LAYOUT.alone);
  const sidebar = !wanted ? 0 : rail ? LAYOUT.rail : full;
  const area = width - sidebar;
  const beside = open && area >= both;
  const wide = LAYOUT.column * scaleNow();
  const maxPanel = Math.min(LAYOUT.maxPanel, area - LAYOUT.conversation);
  let panel = 0;
  if (beside) {
    const usual = Math.min(LAYOUT.roomy, area - LAYOUT.beside);
    const fallback = Math.max(LAYOUT.panel, usual, Math.min(LAYOUT.widest, area - wide - 2 * LAYOUT.room));
    const chosen = dragWidth || panelOverride || (state.settings && state.settings.work_width) || fallback;
    panel = Math.round(Math.max(LAYOUT.panel, Math.min(chosen, maxPanel)));
  }
  const pane = area - panel;
  // The space on each side narrows with the area, from 48 points down to 16.
  const side = Math.max(LAYOUT.sideNarrow, Math.min(LAYOUT.side, LAYOUT.sideNarrow + (pane - 600) / 2));
  const column = Math.floor(Math.min(wide, pane - 2 * side));
  const left = Math.floor((pane - column) / 2);
  return { open, rail, sidebar, beside, panel, maxPanel, track: panel, pane, mainLeft: 0, inner: pane, inset: left, left, column };
}

function scaleNow() {
  return parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--scale")) || 1;
}

let lastFrame = null;
function layout() {
  const root = document.documentElement;
  const app = document.getElementById("app");
  const f = frame();
  // The panel or the sidebar coming or going moves the column to its new centre in
  // one short glide; a window being resized moves it at once.
  if (lastFrame && (lastFrame.open !== f.open || lastFrame.sidebar !== f.sidebar) && motion()) {
    app.classList.add("reflow");
    clearTimeout(layout.timer);
    layout.timer = setTimeout(() => app.classList.remove("reflow"), 260);
  }
  lastFrame = f;
  const divider = document.querySelector("#work .resize");
  if (divider) describeWorkWidth(divider, f);
  const toggle = document.querySelector('#work .work-head [data-key="widen"]');
  if (toggle) describePanelToggle(toggle, f);
  app.classList.toggle("folded", f.rail); // the list folded into the rail
  if (!f.rail && app.classList.contains("list-over")) listOver(false);
  app.classList.toggle("overlay-work", f.open && !f.beside);
  root.style.setProperty("--grid", f.beside ? `${f.sidebar}px minmax(0, 1fr) ${f.track}px` : `${f.sidebar}px minmax(0, 1fr)`);
  root.style.setProperty("--col", `${f.column}px`);
  root.style.setProperty("--inset", `${f.left}px`);
  root.style.setProperty("--inset-right", `${f.inner - f.left - f.column}px`);
  if (composer) requestAnimationFrame(fitHints);
  requestAnimationFrame(fitTitles); // the room for titles changes with the frame
  measureGutter();
}

// The room a scrollbar keeps in the work panel. A scrollbar is drawn a whole number of
// screen pixels wide, so at some zooms it is not the 10 the style asks for; the panel's
// strips that do not scroll keep the same room (--end in app.css).
function measureGutter() {
  const panel = document.getElementById("work");
  if (!panel) return;
  const probe = panel.appendChild(el("div", "scroll gutter-probe"));
  document.documentElement.style.setProperty("--gutter", `${probe.offsetWidth - probe.clientWidth}px`);
  probe.remove();
}

window.addEventListener("resize", layout);
