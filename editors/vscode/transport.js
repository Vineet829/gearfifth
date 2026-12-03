"use strict";

const { spawn } = require("node:child_process");
const MAX_BYTES = 20 * 1024 * 1024;
const MAX_REQUEST_BYTES = 1024 * 1024;

// VS Code needs a Node host. Only framing and process ownership live here;
// configuration, sessions, tools and policy remain in the Python backend.
class Transport {
  constructor(python, receive, command = ["-I", "-m", "gearfifth.server"]) {
    this.receive = receive;
    this.nextId = 0;
    this.buffer = Buffer.alloc(0);
    this.closed = false;
    this.stderr = "";
    this.child = spawn(python, command, {
      stdio: ["pipe", "pipe", "pipe"],
      shell: false,
      detached: process.platform !== "win32",
    });
    this.stopped = new Promise((resolve) => this.child.once("close", resolve));
    this.child.stdout.on("data", (chunk) => this.read(chunk));
    this.child.stderr.on("data", (chunk) => {
      this.stderr = (this.stderr + chunk.toString("utf8")).slice(-8192);
    });
    this.child.on("error", (error) =>
      receive({ transport_error: error.message }),
    );
    this.child.stdin.on("error", (error) =>
      receive({ transport_error: error.message }),
    );
    this.child.on("close", (code, signal) => {
      this.closed = true;
      if (this.buffer.length)
        receive({
          transport_error: "Backend ended with an incomplete message",
        });
      receive({
        transport_closed: true,
        exit_code: code,
        signal,
        stderr: this.stderr,
      });
    });
  }

  read(chunk) {
    this.buffer = Buffer.concat([this.buffer, chunk]);
    for (;;) {
      const end = this.buffer.indexOf(10);
      if (end < 0) {
        if (this.buffer.length > MAX_BYTES)
          this.fail("Backend message exceeds 20 MiB");
        return;
      }
      if (end + 1 > MAX_BYTES) {
        this.fail("Backend message exceeds 20 MiB");
        return;
      }
      const line = this.buffer.subarray(0, end);
      this.buffer = this.buffer.subarray(end + 1);
      try {
        const item = JSON.parse(line.toString("utf8"));
        if (!item || typeof item !== "object" || Array.isArray(item))
          throw new Error("Expected an object");
        this.receive(item);
      } catch (error) {
        this.fail(`Invalid backend message: ${error.message}`);
        return;
      }
    }
  }

  request(method, params = {}) {
    if (this.closed || !this.child.stdin.writable)
      throw new Error("Gear Fifth backend is closed");
    const id = this.nextId + 1;
    const data = JSON.stringify({ id, method, params }) + "\n";
    if (Buffer.byteLength(data) > MAX_REQUEST_BYTES)
      throw new Error("Request exceeds 1 MiB");
    if (
      this.child.stdin.writableLength + Buffer.byteLength(data) >
      2 * MAX_REQUEST_BYTES
    )
      throw new Error("Backend input is busy");
    this.child.stdin.write(data);
    this.nextId = id;
    return id;
  }

  signal(signal) {
    if (this.closed) return;
    try {
      if (process.platform === "win32") this.child.kill(signal);
      else process.kill(-this.child.pid, signal);
    } catch (error) {
      if (error.code !== "ESRCH") throw error;
    }
  }

  fail(message) {
    this.receive({ transport_error: message });
    this.buffer = Buffer.alloc(0);
    this.signal("SIGTERM");
  }

  close() {
    if (this.closed || this.closing) return this.stopped;
    this.closing = true;
    try {
      this.request("close");
    } catch (_) {
      /* Cleanup is still mandatory. */
    }
    const terminate = setTimeout(() => this.signal("SIGTERM"), 3000);
    const kill = setTimeout(() => this.signal("SIGKILL"), 5000);
    terminate.unref();
    kill.unref();
    // A descendant may retain the pipes after the leader exits. Keep the
    // process group's stop signals (TERM, then KILL) going until every owned
    // stdio pipe is closed.
    this.child.once("close", () => {
      clearTimeout(terminate);
      clearTimeout(kill);
    });
    return this.stopped;
  }
}

module.exports = { Transport, MAX_BYTES };
