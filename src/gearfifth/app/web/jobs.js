// Background commands opened from Activity. A row stays the same element while the
// list is read again, so an opened row, its focus, its selection and the place stay.

const WORDS = { stderr: "Standard error", stdout: "Standard output" };

function runs(job) {
  return job.state === "running" || job.state === "starting";
}

// 1:24, and 1:02:33 past an hour.
export function ticking(ms) {
  const whole = Math.max(0, Math.floor(ms / 1000));
  const two = (value) => String(value).padStart(2, "0");
  const minutes = Math.floor(whole / 60);
  if (minutes < 60) return `${minutes}:${two(whole % 60)}`;
  return `${Math.floor(minutes / 60)}:${two(minutes % 60)}:${two(whole % 60)}`;
}

function took(ms) {
  if (ms < 950) return `${Math.max(0.1, ms / 1000).toFixed(1)} s`;
  const whole = Math.round(ms / 1000);
  if (whole < 60) return `${whole} s`;
  const minutes = Math.floor(whole / 60);
  if (minutes < 60) return `${minutes} min ${String(whole % 60).padStart(2, "0")} s`;
  return `${Math.floor(minutes / 60)} h ${String(minutes % 60).padStart(2, "0")} min`;
}

// A row's mark and what its second line says. Only a command that ran has a duration.
export function jobOutcome(job, now = Date.now()) {
  const lasted = job.ran && job.ended ? took(Math.max(0, job.ended - job.started)) : "";
  const after = (word) => word + (lasted ? ` after ${lasted}` : "");
  switch (job.state) {
    case "starting": return ["running", job.stopping ? "Stopping…" : "Starting"];
    case "running":
      return ["running", job.stopping ? "Stopping…" : `Running ${ticking(now - job.started)}`];
    case "cancelled": return ["stopped", after("Stopped")];
    case "timed_out": return ["failed", after("Timed out")];
    case "failed": return ["failed", "Failed" + (lasted ? ` · after ${lasted}` : "")];
    case "exited":
      if (job.exit_code === 0) return ["done", lasted ? `Finished in ${lasted}` : "Finished"];
      if (Number.isInteger(job.exit_code)) {
        return ["failed", `Failed · exit ${job.exit_code}` + (lasted ? ` · after ${lasted}` : "")];
      }
  }
  return ["unknown", "Outcome unknown"];
}

// Running first, in the order they started, so that a new one moves none of them; then
// the latest ended first. The rows above an opened row stay above it: it keeps its place.
export function arranged(jobs, before, opened) {
  const ended = (job) => job.ended || job.started || 0;
  const order = [...jobs].sort((a, b) =>
    runs(b) - runs(a) || (runs(a) ? (a.started || 0) - (b.started || 0) : ended(b) - ended(a)));
  const at = order.findIndex((job) => job.id === opened);
  const was = before.indexOf(opened);
  if (at < 0 || was < 0) return order;
  const above = new Set(before.slice(0, was));
  const first = order.filter((job, index) => index < at || above.has(job.id));
  return [...first, order[at], ...order.filter((job, index) => index > at && !above.has(job.id))];
}

function say(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

function attribute(node, name, value) {
  if (node.getAttribute(name) !== value) node.setAttribute(name, value);
}

// The output grows in place: only what differs is replaced, so a selection in it stays.
function grow(node, text) {
  const old = node.data;
  if (old === text) return;
  let same = 0;
  if (text.startsWith(old)) same = old.length;
  else while (same < old.length && old[same] === text[same]) same++;
  node.replaceData(same, old.length - same, text.slice(same));
}

export class JobsPanel {
  // The page's own pieces: elements, icons, marks, tooltips, copying, times, messages.
  constructor(page) {
    this.page = page;
    this.body = null;
    this.rows = new Map();
    this.timer = null;
    this.asking = "";
  }

  leave() {
    clearInterval(this.timer);
    this.timer = null;
    this.body = null;
    this.rows.clear();
    this.lastOpened = "";
    this.asking = "";
  }

  // Draw what the tab holds into ``body``, which other views empty when they leave.
  update(body, work) {
    const { el, stateBox } = this.page;
    const shows = work.failed ? "failed" : work.jobs.length ? "list" : work.loading ? "loading" : "empty";
    const focus = body.contains(document.activeElement);
    if (this.body !== body || body.dataset.shows !== shows || shows === "failed") {
      this.leave();
      this.body = body;
      body.dataset.shows = shows;
      body.replaceChildren();
      if (shows === "list") body.appendChild(el("div", "work-title", "Background commands"));
      else if (shows === "failed") this.page.failed(body, work);
      else if (shows === "loading") for (let i = 0; i < 5; i++) body.appendChild(el("div", "skeleton" + (i % 2 ? " short" : "")));
      else if (shows === "empty") stateBox(body, "command", "No background commands", "Commands the model starts in the background appear here with their state.");
      this.list = body.appendChild(el("div", "jobs"));
      this.note = body.appendChild(el("p", "work-note"));
    }
    if (shows === "list") this.arrange(work);
    const notes = [work.message, work.jobs_truncated ? "Older background commands are not listed here." : "",
      work.jobs_unreadable ? `${this.page.plural(work.jobs_unreadable, "record")} could not be read.` : ""];
    say(this.note, notes.filter(Boolean).join(" "));
    this.note.hidden = !this.note.textContent;
    if (focus && !body.contains(document.activeElement)) document.getElementById("work-tab-activity")?.focus({ preventScroll: true });
  }

  arrange(work) {
    const opened = work.job_output.id || "";
    const before = [...this.list.children].map((node) => node.dataset.job);
    const jobs = arranged(work.jobs, before, opened);
    const focused = document.activeElement;
    const held = this.list.contains(focused) ? focused.closest(".job") : null;
    const scroller = this.body.closest(".work-scroll");
    const known = new Set(work.jobs.map((job) => job.id));
    const pinned = this.rows.get(opened)?.node || (held && known.has(held.dataset.job) ? held : null);
    const anchor = this.anchor(scroller, work.jobs, pinned);
    const top = anchor?.getBoundingClientRect().top;
    for (const [id, row] of this.rows) {
      if (known.has(id)) continue;
      row.node.remove();
      this.rows.delete(id);
    }
    if (!known.has(this.asking)) this.asking = "";
    for (const job of jobs) {
      if (!this.rows.has(job.id)) this.rows.set(job.id, this.build(job.id));
      this.draw(this.rows.get(job.id), job, work.job_output);
    }
    this.place(jobs.map((job) => this.rows.get(job.id).node), pinned);
    if (opened && opened !== this.lastOpened) this.rows.get(opened)?.head.scrollIntoView({block: "nearest"});
    this.lastOpened = opened;
    if (held && focused.isConnected && document.activeElement !== focused) focused.focus({ preventScroll: true });
    if (anchor?.isConnected) {
      const moved = anchor.getBoundingClientRect().top - top;
      if (moved) {
        // Room below, when the list is too short to scroll that far.
        const wanted = scroller.scrollTop + moved;
        if (wanted > scroller.scrollHeight - scroller.clientHeight) this.list.style.minHeight = `${this.list.offsetHeight + moved}px`;
        scroller.scrollTop = wanted;
      }
    }
    if (!opened) this.list.style.minHeight = "";
    if (jobs.some((job) => job.state === "running")) this.timer ??= setInterval(() => this.tick(), 1000);
    else { clearInterval(this.timer); this.timer = null; }
  }

  // What stays where it is while rows come, go and change places: the opened or focused
  // row, else, once the list is scrolled, the first row in view that keeps its group.
  anchor(scroller, jobs, pinned) {
    const view = scroller.getBoundingClientRect();
    const seen = (node) => {
      const box = node.getBoundingClientRect();
      return box.bottom > view.top && box.top < view.bottom;
    };
    if (pinned && seen(pinned)) return pinned;
    if (!scroller.scrollTop) return null;
    const running = new Map(jobs.map((job) => [job.id, runs(job)]));
    for (const [id, row] of this.rows) row.keeps = running.get(id) === runs(row.job);
    return [...this.list.children].find((node) => seen(node) && this.rows.get(node.dataset.job)?.keeps) || null;
  }

  // Puts the rows in order without moving the pinned one, which can hold a selection.
  place(nodes, pinned) {
    const at = Math.max(0, nodes.indexOf(pinned));
    if (nodes[at].parentNode !== this.list) this.list.appendChild(nodes[at]);
    for (let i = at - 1; i >= 0; i--) {
      if (nodes[i].nextSibling !== nodes[i + 1]) this.list.insertBefore(nodes[i], nodes[i + 1]);
    }
    for (let i = at + 1; i < nodes.length; i++) {
      if (nodes[i - 1].nextSibling !== nodes[i]) this.list.insertBefore(nodes[i], nodes[i - 1].nextSibling);
    }
  }

  build(id) {
    const { el, icon, send } = this.page;
    const row = { id, node: el("div", "job"), head: el("div", "job-head"), button: el("button", "job-row"), mark: el("span", "job-mark"),
      command: el("span", "command"), said: el("div", "job-said"), outcome: el("span", "job-outcome"), when: el("span", "job-when"),
      stop: el("button", "chip-button job-stop", "Stop"), ask: null, note: el("div", "job-note"), pane: null };
    row.node.dataset.job = id;
    row.button.dataset.jobControl = id;
    row.button.append(row.mark, row.command, icon("chevron", "small chev"));
    row.said.append(row.outcome, row.when, row.stop);
    row.head.append(row.button, row.said, row.note);
    row.head.addEventListener("click", (event) => {
      if (event.target.closest(".job-stop, .job-ask")) return;
      const open = row.button.getAttribute("aria-expanded") === "true";
      const [mark] = jobOutcome(row.job);
      send({ type: "job_output", id, stream: open ? "" : mark === "failed" ? "stderr" : "stdout" });
    });
    row.stop.dataset.jobControl = id + "-stop";
    row.stop.setAttribute("aria-label", "Stop this command");
    row.stop.addEventListener("click", () => {
      const other = this.rows.get(this.asking);
      this.asking = id;
      if (other) this.drawStop(other);
      this.drawStop(row);
      row.ask.querySelector("button").focus({ preventScroll: true });
    });
    row.node.append(row.head);
    return row;
  }

  draw(row, job, output) {
    const { fit, stateMark } = this.page;
    row.job = job;
    const [mark, said] = jobOutcome(job);
    const open = output.id === job.id;
    if (row.mark.dataset.mark !== mark) {
      row.mark.dataset.mark = mark;
      row.mark.replaceChildren(stateMark(mark, true));
    }
    const command = open ? job.text : job.command;
    if (row.command.dataset.text !== command || row.shown !== open) {
      row.shown = open;
      row.command.dataset.text = command;
      // Opened, the command wraps between its words: an option is never cut in two.
      row.command.replaceChildren(...(open ? this.words(command) : [command]));
      fit(row.command, job.text);
    }
    row.node.classList.toggle("open", open);
    attribute(row.button, "aria-expanded", String(open));
    attribute(row.button, "aria-label", `${job.command}, ${mark === "running" ? said.replace(/ [\d:]+$/, "") : said}`);
    say(row.outcome, said);
    say(row.when, job.ended && !runs(job) ? this.page.time(job.ended) : "");
    const why = job.refused || job.error;
    say(row.note, why);
    fit(row.note, why);
    row.note.hidden = !why;
    this.drawStop(row);
    if (open) this.drawPane(row, job, output);
    else if (row.pane) {
      if (row.pane.node.contains(document.activeElement)) row.button.focus({ preventScroll: true });
      row.pane.node.remove();
      row.pane = null;
    }
  }

  words(text) {
    return text.split(/(\s+)/).filter(Boolean).map((part) => (/^\s/.test(part) ? part : this.page.el("span", "word", part)));
  }

  // Stop asks once, in the row's own line.
  drawStop(row) {
    const { el, send } = this.page;
    const offered = runs(row.job) && !row.job.stopping;
    const inside = row.said.contains(document.activeElement);
    const asks = offered && this.asking === row.id;
    if (!asks && this.asking === row.id) this.asking = "";
    if (asks && !row.ask) {
      row.ask = el("span", "job-ask");
      row.ask.setAttribute("role", "group");
      row.ask.setAttribute("aria-label", "Stop this command?");
      const yes = el("button", "link-button danger", "Stop");
      yes.dataset.jobControl = row.id + "-stop-yes";
      yes.addEventListener("click", () => {
        this.asking = "";
        row.job = { ...row.job, stopping: true };
        row.button.focus({ preventScroll: true });
        this.drawStop(row);
        say(row.outcome, jobOutcome(row.job)[1]);
        send({ type: "job_stop", id: row.id });
      });
      const keep = el("button", "link-button", "Keep running");
      const back = () => { this.asking = ""; this.drawStop(row); row.stop.focus({ preventScroll: true }); };
      keep.dataset.jobControl = row.id + "-stop-no";
      keep.addEventListener("click", back);
      row.ask.addEventListener("keydown", (event) => {
        if (event.key !== "Escape") return;
        event.preventDefault();
        event.stopPropagation();
        back();
      });
      row.ask.append(el("span", "", "Stop this command?"), yes, keep);
      row.said.appendChild(row.ask);
    } else if (!asks && row.ask) {
      row.ask.remove();
      row.ask = null;
    }
    row.stop.hidden = !offered || asks;
    row.outcome.hidden = row.when.hidden = asks;
    // A control that went takes its focus to the row it belongs to.
    if (inside && !(document.activeElement && row.said.contains(document.activeElement) && document.activeElement.offsetParent)) {
      row.button.focus({ preventScroll: true });
    }
  }

  drawPane(row, job, output) {
    const { el, send } = this.page;
    let pane = row.pane;
    if (!pane) {
      pane = row.pane = { node: el("div", "job-record"), streams: el("div", "job-streams"), choices: {}, log: el("pre", "job-log scroll"),
        text: document.createTextNode(""), state: el("p", "work-note"), next: el("button", "link-button job-next", "Next part") };
      pane.node.setAttribute("role", "group");
      pane.node.setAttribute("aria-label", `Recorded output of ${job.command}`);
      const facts = el("div", "job-facts");
      facts.append(el("span", "job-id", job.id), this.page.copyButton(job.id, "", "Copy the job's identifier"),
        el("span", "grow"), this.page.copyButton(() => row.job.text, "Copy command", "Copy the command"));
      for (const stream of ["stderr", "stdout"]) {
        const choice = el("button", "chip-button", WORDS[stream]);
        choice.dataset.jobControl = `${job.id}-${stream}`;
        choice.addEventListener("click", () => send({ type: "job_output", id: job.id, stream }));
        pane.choices[stream] = choice;
        pane.streams.appendChild(choice);
      }
      pane.log.appendChild(pane.text);
      pane.log.tabIndex = 0;
      pane.log.dataset.jobControl = job.id + "-text";
      pane.next.dataset.jobControl = job.id + "-next";
      pane.next.addEventListener("click", () => {
        if (pane.next.getAttribute("aria-disabled") !== "true") send({ type: "job_output", id: job.id, stream: pane.stream, next: true });
      });
      pane.node.append(facts, pane.streams, pane.log, pane.state, pane.next);
      row.node.appendChild(pane.node);
    }
    if (pane.stream !== output.stream) {
      pane.stream = output.stream;
      pane.log.scrollTop = 0;
      pane.text.data = "";
    }
    pane.streams.hidden = !job.has_output;
    for (const [stream, choice] of Object.entries(pane.choices)) attribute(choice, "aria-pressed", String(output.stream === stream));
    const read = typeof output.text === "string";
    if (read) grow(pane.text, output.text);
    const focused = document.activeElement;
    pane.log.hidden = !pane.text.data;
    const name = (WORDS[output.stream] || "").toLowerCase();
    const empty = !job.has_output ? "No output was recorded." : read && !output.text ? (runs(job) ? `No ${name} yet.` : `No recorded ${name}.`) : "";
    const words = output.note || (output.loading && !read ? "Reading output…" : empty);
    say(pane.state, words);
    pane.state.hidden = !words;
    pane.next.hidden = !output.more;
    attribute(pane.next, "aria-disabled", String(Boolean(output.loading)));
    if (pane.node.contains(focused) && !focused.offsetParent) (pane.log.hidden ? row.button : pane.log).focus({ preventScroll: true });
  }

  tick() {
    if (!this.body?.isConnected) { this.leave(); return; }
    for (const row of this.rows.values()) if (runs(row.job)) say(row.outcome, jobOutcome(row.job)[1]);
  }
}
