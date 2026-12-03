"use strict";

// Inspection is local. Applying a proposal goes through the normal command route.
class WorkInspector {
  constructor(request, safeText, command = () => {}) {
    this.request = request;
    this.safeText = safeText;
    this.command = command;
    this.teams = [];
    this.artifactPage = undefined;
    // Paths are shown escaped (control and formatting characters as escapes);
    // this maps a shown path back to the path the backend recorded.
    this.artifactPaths = new Map();
    this.detailRecords = [];
    this.detailPage = undefined;
    this.detailBefore = undefined;
    this.detailNextBefore = undefined;
    this.detailRendered = undefined;
    this.detailNavigation = false;
    this.busy = false;
    this.mode = "plan";
    this.connected = false;
    this.sequence = 0;
    this.pending = undefined;
    this.dirty = false;
    this.get = (id) => document.getElementById(id);
    this.get("work-view").value = "plan";
    this.get("work").addEventListener("toggle", () => {
      if (this.get("work").open) this.refresh();
    });
    this.get("work-view").addEventListener("change", () => {
      this.clearDetails();
      this.get("work-content").textContent = "Loading…";
      this.controls();
      this.refresh();
    });
    this.get("work-refresh").addEventListener("click", () => this.refresh());
    this.get("team-select").addEventListener("change", () => this.controls());
    this.get("team-apply").addEventListener("click", () => {
      if (!this.canApply()) return;
      this.command(`/team integrate ${this.get("team-select").value}`);
    });
    this.get("artifact-path").addEventListener("input", () => this.controls());
    this.get("artifact-open").addEventListener("click", () => this.openArtifact());
    this.get("artifact-next").addEventListener("click", () => this.openArtifact(true));
    this.get("detail-select").addEventListener("change", () => this.openDetail());
    this.get("detail-open").addEventListener("click", () => this.openDetail());
    this.get("detail-next").addEventListener("click", () => this.openDetail(true));
    this.get("detail-older").addEventListener("click", () => {
      if (this.canDetail("older"))
        this.start("inspect", { view: "details", before_seq: this.detailNextBefore }, "details");
    });
    this.controls();
  }

  controls() {
    this.get("work-view").disabled = !this.connected;
    this.get("work-refresh").disabled = !this.connected || !!this.pending;
    const shown = this.get("work-view").value === "teams";
    this.get("team-actions").hidden = !shown;
    this.get("team-select").disabled = !this.connected || this.busy;
    this.get("team-apply").disabled = !this.canApply();
    this.get("team-hint").textContent = this.busy
      ? "Wait for the active task."
      : this.mode !== "build"
        ? "Switch to Build to apply."
        : "Uses normal approvals; inspect the diff first.";
    this.get("artifact-actions").hidden = this.get("work-view").value !== "artifacts";
    this.get("artifact-path").disabled = !this.connected || !!this.pending;
    this.get("artifact-open").disabled = !this.canPreview();
    this.get("artifact-next").disabled = !this.canPreview(true);
    this.get("detail-actions").hidden = this.get("work-view").value !== "details";
    // Keep keyboard navigation available while the selected output loads.
    this.get("detail-select").disabled = !this.connected ||
      Boolean(this.pending && this.pending.params.event_seq === undefined);
    this.get("detail-open").disabled = !this.canDetail();
    this.get("detail-next").disabled = !this.canDetail("next");
    this.get("detail-older").disabled = !this.canDetail("older");
  }

  clearDetails() {
    this.detailRecords = [];
    this.detailPage = this.detailBefore = this.detailNextBefore = undefined;
    this.detailRendered = undefined;
    this.detailNavigation = false;
    this.get("detail-select").textContent = "";
    this.get("detail-select").value = "";
  }

  canDetail(action = "open") {
    if (!this.connected || this.pending || !this.get("work").open ||
      this.get("work-view").value !== "details") return false;
    if (action === "older")
      return Number.isSafeInteger(this.detailNextBefore) && this.detailNextBefore > 0;
    const selected = Number(this.get("detail-select").value);
    if (!this.detailRecords.some(record => record.event_seq === selected)) return false;
    return action !== "next" || Boolean(
      this.detailPage?.record?.event_seq === selected &&
      Number.isSafeInteger(this.detailPage.next_offset) &&
      this.detailPage.next_offset > this.detailPage.offset,
    );
  }

  selectDetails(data) {
    const selected = Number(this.get("detail-select").value);
    this.detailRecords = (Array.isArray(data.records) ? data.records.slice(0, 20) : [])
      .filter(record => Number.isSafeInteger(record?.event_seq) && record.event_seq > 0);
    this.detailNextBefore = data.next_before;
    this.get("detail-select").textContent = "";
    for (const record of this.detailRecords) {
      const option = document.createElement("option");
      option.value = String(record.event_seq);
      option.textContent = this.safeText(
        `${record.event_seq} · ${String(record.tool || "output").slice(0, 80)} · ${String(record.call_id || "").slice(0, 100)}`,
      );
      this.get("detail-select").append(option);
    }
    this.get("detail-select").value = String(
      this.detailRecords.some(record => record.event_seq === selected)
        ? selected : this.detailRecords[0]?.event_seq ?? "",
    );
  }

  openDetail(next = false) {
    if (!this.canDetail(next ? "next" : "open")) return;
    this.start("inspect", {
      view: "details", event_seq: Number(this.get("detail-select").value),
      offset: next ? this.detailPage.next_offset : 0,
    }, "details");
  }

  canPreview(next = false) {
    return Boolean(
      this.connected && !this.pending && this.get("work").open &&
      this.get("work-view").value === "artifacts" && this.get("artifact-path").value &&
      (!next || (this.artifactPage &&
        this.artifactPage.path === this.artifactPath() &&
        Number.isSafeInteger(this.artifactPage.next_offset) &&
        this.artifactPage.next_offset > this.artifactPage.offset &&
        /^[0-9a-f]{64}$/.test(this.artifactPage.sha256))),
    );
  }

  showPath(path) {
    const shown = this.safeText(path);
    this.artifactPaths.set(shown, path);
    return shown;
  }

  artifactPath() {
    const typed = this.get("artifact-path").value;
    return this.artifactPaths.get(typed) ?? typed;
  }

  selectArtifacts(files) {
    this.get("artifact-files").textContent = "";
    for (const file of (Array.isArray(files) ? files.slice(0, 50) : [])) {
      if (file.state !== "available" || typeof file.path !== "string") continue;
      const option = document.createElement("option");
      // A suggestion list shows the value too, so it is the escaped form.
      option.value = this.showPath(file.path);
      option.textContent = option.value;
      this.get("artifact-files").append(option);
    }
  }

  openArtifact(next = false) {
    if (!this.canPreview(next)) return;
    const params = { path: this.artifactPath() };
    if (next) Object.assign(params, {
      offset: this.artifactPage.next_offset, sha256: this.artifactPage.sha256,
    });
    this.start("artifact", params, "artifacts");
  }

  start(method, params, view) {
    const preserveDetails = view === "details" && this.detailRendered !== undefined &&
      (params.before_seq !== undefined ||
        (params.event_seq !== undefined && this.detailPage?.record.event_seq === params.event_seq &&
          this.detailPage?.next_offset === params.offset));
    this.pending = { method, view, params, preserveDetails, sequence: ++this.sequence };
    this.artifactPage = undefined;
    if (!preserveDetails) {
      this.detailPage = undefined;
      this.detailRendered = undefined;
    }
    if (view === "details" && (params.event_seq !== undefined || params.before_seq !== undefined))
      this.detailNavigation = true;
    this.get("work-content").textContent = preserveDetails
      ? `Loading recorded evidence…\n\n${this.detailRendered}` : "Loading…";
    this.controls();
    this.request(method, params, this.pending.sequence);
  }

  canApply() {
    const team = this.teams.find(
      (item) => item.id === this.get("team-select").value,
    );
    return Boolean(
      this.connected && !this.busy && !this.pending && this.mode === "build" &&
      this.get("work-view").value === "teams" && team &&
      /^[0-9a-f]{24}$/.test(team.id) && ["ready", "partial"].includes(team.state) &&
      !team.conflicts?.length && Array.isArray(team.changes) &&
      team.changes.every((change) =>
        ["ready", "applied"].includes(change.preview_state),
      ) &&
      team.changes.some((change) =>
        change.preview_state === "ready" && !team.applied?.includes(change.path),
      ),
    );
  }

  taskState(busy, mode) {
    this.busy = busy;
    this.mode = mode;
    this.controls();
  }

  selectTeams(teams) {
    const selected = this.get("team-select").value;
    this.teams = Array.isArray(teams) ? teams.slice(0, 20) : [];
    this.get("team-select").textContent = "";
    for (const team of this.teams) {
      if (!/^[0-9a-f]{24}$/.test(team.id)) continue;
      const option = document.createElement("option");
      option.value = team.id;
      option.textContent = this.safeText(`${team.id.slice(0, 8)} · ${team.state}`);
      this.get("team-select").append(option);
    }
    this.get("team-select").value = this.teams.some((team) => team.id === selected)
      ? selected : this.teams.at(-1)?.id || "";
  }

  connect(value) {
    if (value === this.connected) return;
    this.connected = value;
    if (!value) {
      this.pending = undefined;
      this.dirty = false;
      this.selectTeams([]);
      this.selectArtifacts([]);
      this.artifactPage = undefined;
      this.clearDetails();
      this.get("work-content").textContent = "Unavailable while disconnected.";
    }
    this.controls();
    if (value) this.refresh();
  }

  refresh() {
    if (!this.connected || !this.get("work").open) return;
    if (this.pending) {
      this.dirty = true;
      return;
    }
    const view = this.get("work-view").value;
    if (view === "details") {
      this.detailNavigation = false;
      this.detailBefore = this.detailNextBefore = undefined;
    }
    this.start("inspect", { view }, view);
  }

  receive(message) {
    const rejection = message.request_rejected;
    const method = rejection?.method || message.method;
    if (!["inspect", "artifact"].includes(method))
      return false;
    const sequence = rejection?.inspect_seq ?? message.inspect_seq;
    if (!this.connected || !this.pending || sequence !== this.pending.sequence || method !== this.pending.method)
      return true;
    const pending = this.pending;
    this.pending = undefined;
    const current =
      this.get("work").open && pending.view === this.get("work-view").value;
    if (current && !this.dirty) {
      if (pending.params.event_seq !== undefined &&
        pending.params.event_seq !== Number(this.get("detail-select").value)) {
        // Several choices can arrive during one read. Only open the latest.
        this.openDetail();
        return true;
      }
      let error = rejection?.message || message.error?.message;
      if (pending.view === "teams")
        this.selectTeams(error ? [] : message.result?.data?.teams);
      if (pending.view === "artifacts" && method === "inspect")
        this.selectArtifacts(error ? [] : message.result?.data?.files);
      if (method === "artifact" && !error && typeof message.result?.path === "string") {
        this.artifactPage = message.result;
        this.get("artifact-path").value = this.showPath(message.result.path);
      }
      if (pending.view === "details" && !error && message.result?.view !== "details")
        error = "The inspector returned an unexpected view. Refresh to try again.";
      if (pending.view === "details" && !error && message.result?.view === "details") {
        const data = message.result.data || {};
        if (pending.params.event_seq !== undefined) {
          if (data.record?.event_seq === pending.params.event_seq &&
            data.offset === pending.params.offset && typeof data.text === "string")
            this.detailPage = data;
          else error = "The inspector returned an unexpected record. Open the output again.";
        } else {
          this.selectDetails(data);
          this.detailPage = undefined;
          this.detailBefore = pending.params.before_seq;
        }
      }
      const rendered = error
        ? this.safeText(String(error).slice(0, 2048)) +
          (pending.preserveDetails ? `\n\n${this.detailRendered}` : "")
        : method === "artifact" && this.artifactPage
          ? this.safeText(`${this.artifactPage.path} · ${this.artifactPage.bytes} bytes · offset ${this.artifactPage.offset}\n${this.artifactPage.message || this.artifactPage.text || "[Empty file]"}`).slice(0, 128 * 1024)
        : message.result?.view === pending.view
          ? this.format(pending.view, message.result.data || {})
          : "The inspector returned an unexpected view. Refresh to try again.";
      this.get("work-content").textContent = rendered;
      if (!error && pending.view === "details" && message.result?.view === "details")
        this.detailRendered = rendered;
    }
    this.controls();
    if (this.dirty) {
      this.dirty = false;
      this.refresh();
    }
    return true;
  }

  event(type) {
    // Evidence is immutable. New activity must not replace an output page or
    // older records while someone reads them; Refresh returns to the latest.
    if (this.get("work-view").value === "details" &&
      (this.detailNavigation || this.detailPage || this.detailBefore || this.pending?.params.event_seq !== undefined ||
        this.pending?.params.before_seq !== undefined)) return;
    const common = ["conversation_rewound", "turn_ended"];
    const relevant = {
      plan: ["plan_updated"],
      changes: ["checkpoint_saved", "tool_finished", "files_restored"],
      teams: ["team_updated", "teams_changed"],
      artifacts: ["checkpoint_saved", "tool_finished", "files_restored"],
      details: ["tool_finished", "helper_tool_finished", "helper_finished"],
    };
    if (
      common.includes(type) ||
      relevant[this.get("work-view").value]?.includes(type)
    )
      this.refresh();
  }

  detailLines(record) {
    const text = value => this.safeText(String(value ?? "").slice(0, 512));
    const lines = [
      `Event ${text(record.event_seq)} · ${text(record.tool || "output")} · ${text(record.call_id)} · ${text(record.status)}`,
      `${text(record.bytes)} saved bytes${record.model_bytes !== undefined ? ` · ${text(record.model_bytes)} bytes shown to model` : ""}`,
    ];
    if (record.parent_call_id || record.helper_requests !== undefined)
      lines.push(`Subagent ${text(record.parent_call_id || record.call_id)} · separate from the main conversation`);
    if (record.profile)
      lines.push(`Profile: ${text(typeof record.profile === "string" ? record.profile : record.profile.name)}`);
    if (record.refers_to) lines.push(`Model reference: ${text(record.refers_to)}`);
    if (record.capture_truncated) lines.push("[Original capture was truncated; unsaved output is unavailable]");
    return lines;
  }

  format(view, data) {
    if (view === "details" && data.record) {
      const heading = [
        ...(data.notice ? [this.safeText(String(data.notice).slice(0, 2048))] : []),
        ...this.detailLines(data.record),
        `Offset ${data.offset}${data.next_offset === null ? " · end of saved output" : " · more available"}`,
      ];
      const output = typeof data.text === "string" ? data.text.slice(0, 16384) : "";
      return `${heading.join("\n")}\n\n${this.safeText(output || "[Empty output]")}`.slice(0, 128 * 1024);
    }
    const lines = [];
    const text = (value, limit = 512) =>
      this.safeText(String(value ?? "").slice(0, limit));
    const list = (value) => (Array.isArray(value) ? value.slice(0, 100) : []);
    const count = (value) => (Array.isArray(value) ? value.length : 0);
    const state = (value) => text(value).replaceAll("_", " ");
    let size = 0,
      omitted = false;
    const add = (value) => {
      const line = text(value, 16384);
      if (size + line.length + 1 > 16384) {
        const available = Math.max(0, 16384 - size);
        if (available) lines.push(line.slice(0, available));
        size = 16384;
        omitted = true;
      } else {
        lines.push(line);
        size += line.length + 1;
      }
    };
    if (data.notice) add(`${text(data.notice, 2048)}\n`);
    if (view === "plan") {
      const steps = list(data.steps);
      if (!steps.length) add("No plan yet. Ask Gear Fifth to plan a task.");
      for (const step of steps) {
        add(
          `${state(step.status)} · ${step.id ? `[${text(step.id)}] ` : ""}${text(step.text, 2048)}`,
        );
        if (step.owner) add(`  Owner: ${text(step.owner)}`);
        if (list(step.depends_on).length)
          add(
            `  Depends on: ${list(step.depends_on)
              .map((item) => text(item))
              .join(", ")}`,
          );
        for (const evidence of list(step.evidence)) {
          if (evidence.kind === "model_reported")
            add(`  Model reported: ${text(evidence.text, 2048)}`);
          else if (evidence.kind === "observed")
            add(
              `  Observed: ${text(evidence.call_id)} · ${state(evidence.status)}${evidence.exit_code !== undefined ? ` · exit ${text(evidence.exit_code)}` : ""} · event ${text(evidence.event_seq)}`,
            );
        }
      }
    } else if (view === "changes" || view === "artifacts") {
      const files = list(data.files);
      add(`${text(data.total_files ?? files.length)} recorded files`);
      if (!files.length) add("No recorded file changes in this session.");
      for (const file of files) {
        add(`\n${text(file.path, 2048)} · ${state(file.state)}`);
        if (file.message) add(text(file.message, 2048));
        if (view === "artifacts" && file.bytes !== undefined) add(`${text(file.bytes)} bytes`);
        if (file.diff) add(text(file.diff, 16384));
        if (file.truncated) add("[File diff truncated]");
      }
      if (data.truncated) omitted = true;
    } else if (view === "details") {
      const records = list(data.records).slice(0, 20)
        .filter(record => record && typeof record === "object");
      if (!records.length) add("No saved tool output in this session.");
      for (const record of records) {
        for (const line of this.detailLines(record)) add(line);
        add("");
      }
      if (data.next_before) add("Older saved output is available. Use Older records.");
    } else if (view === "teams") {
      const teams = list(data.teams);
      if (teams.length) add("While working: type /to NAME MESSAGE in the composer to update one subagent.\n");
      if (!teams.length)
        add(
          data.enabled
            ? "No team runs in this session."
            : "Teams are disabled.",
        );
      for (const team of teams) {
        add(`${text(team.id)} · ${state(team.state)}`);
        for (const message of list(team.messages).slice(0, 16))
          for (const [name, delivery] of Object.entries(message.delivery || {}).slice(0, 8))
            add(`  Update ${text(message.seq)} → ${text(name)}: ${delivery === "applied" ? "added to context" : state(delivery)}`);
        // workers: the name of subagents in Gear Fifth 0.3.0.
        for (const worker of list(team.subagents || team.workers)) {
          add(`  ${text(worker.name)} · ${state(worker.state)}`);
          for (const [key, label] of [
            ["depends_on", "Depends on"],
            ["blocked_by", "Blocked by"],
          ]) {
            const names = list(worker[key]).map((name) => text(name));
            if (names.length) add(`  ${label}: ${names.join(", ")}`);
          }
          if (worker.summary) add(`  ${text(worker.summary, 2048)}`);
          if (worker.error)
            add(
              `  ${worker.state === "blocked" ? "Reason: " : ""}${text(worker.error, 2048)}`,
            );
        }
        add(
          `  Proposed changes: ${count(team.changes)} · Conflicts: ${count(team.conflicts)} · Applied: ${count(team.applied)}`,
        );
        for (const change of list(team.changes)) {
          add(`\n  ${text(change.path)} · ${state(change.preview_state || "unavailable")}`);
          if (change.message) add(text(change.message, 2048));
          if (change.diff) add(text(change.diff, 16384));
          if (change.truncated) add("[Proposal preview truncated]");
        }
        if (team.error) add(text(team.error, 2048));
      }
      if (data.older_teams)
        add(`${text(data.older_teams)} older team runs omitted.`);
    }
    if (omitted) lines.push("\n[Display truncated; additional detail omitted]");
    return lines.join("\n");
  }
}
