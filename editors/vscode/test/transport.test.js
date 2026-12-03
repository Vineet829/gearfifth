"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { once } = require("node:events");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { Transport } = require("../transport");

test("real child round trip preserves Unicode and closes gracefully", async () => {
  let resolve;
  const response = new Promise((done) => {
    resolve = done;
  });
  const source = `require('node:readline').createInterface({input:process.stdin}).on('line',line=>{
    const item=JSON.parse(line); console.log(JSON.stringify({id:item.id,result:item.params}));
    if(item.method==='close')process.exit(0);
  });`;
  const client = new Transport(
    process.execPath,
    (item) => {
      if (item.id === 1) resolve(item);
    },
    ["-e", source],
  );
  const id = client.request("send", { text: "λ\n漢字" });
  assert.equal(id, 1);
  assert.deepEqual(await response, { id: 1, result: { text: "λ\n漢字" } });
  const closed = once(client.child, "close");
  const stopped = client.close();
  assert.strictEqual(client.close(), stopped);
  const [code] = await closed;
  await stopped;
  assert.equal(code, 0);
  assert.equal(client.closed, true);
});

test("malformed backend output causes process termination", async () => {
  const received = [];
  const client = new Transport(
    process.execPath,
    (item) => received.push(item),
    ["-e", `console.log('[]');setInterval(()=>{},1000);`],
  );
  await once(client.child, "close");
  assert.ok(received.some((item) => item.transport_error));
});

test("request size is bounded before writing to child", async () => {
  const client = new Transport(process.execPath, () => {}, [
    "-e",
    `process.stdin.resume();process.stdin.on('data',()=>process.exit(0));`,
  ]);
  assert.throws(
    () => client.request("send", { text: "x".repeat(4 * 1024 * 1024) }),
    /exceeds/,
  );
  const closed = once(client.child, "close");
  client.close();
  await closed;
});

test("close reaps descendants that retain pipes after the backend leader exits", async () => {
  if (process.platform === "win32") return;
  const packets = [];
  let ready;
  const started = new Promise((resolve) => {
    ready = resolve;
  });
  const descendant = `process.on('SIGTERM',()=>{
    console.log(JSON.stringify({descendant_stopped:true}));process.exit(0);
  });setInterval(()=>{},1000);`;
  const source = `const {spawn}=require('node:child_process');
    spawn(process.execPath,['-e',${JSON.stringify(descendant)}],{stdio:'inherit'});
    console.log(JSON.stringify({ready:true}));
    process.stdin.once('data',()=>process.exit(0));`;
  const client = new Transport(
    process.execPath,
    (item) => {
      packets.push(item);
      if (item.ready) ready();
    },
    ["-e", source],
  );
  let deadline;
  try {
    const timedOut = new Promise((_, reject) => {
      deadline = setTimeout(
        () => reject(new Error("Owned descendant did not stop")),
        7000,
      );
    });
    await Promise.race([started, timedOut]);
    const closed = once(client.child, "close");
    const exited = once(client.child, "exit");
    client.close();
    await exited;
    assert.equal(
      client.closed,
      false,
      "Leader exit is not complete pipe cleanup",
    );
    await Promise.race([closed, timedOut]);
    assert.ok(packets.some((item) => item.descendant_stopped));
    assert.ok(packets.some((item) => item.transport_closed));
  } finally {
    clearTimeout(deadline);
    try {
      process.kill(-client.child.pid, "SIGKILL");
    } catch (error) {
      if (!["ESRCH", "EPERM"].includes(error.code)) throw error;
    }
  }
});

test("installed backend cannot be shadowed by the working directory or PYTHONPATH", async (t) => {
  const python =
    process.env.GEARFIFTH_TEST_PYTHON ||
    path.resolve(__dirname, "../../../.venv/bin/python");
  if (!fs.existsSync(python)) {
    t.skip("Install Gear Fifth or set GEARFIFTH_TEST_PYTHON to its interpreter");
    return;
  }
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "gearfifth-editor-import-"));
  const previousDirectory = process.cwd();
  const previousPythonPath = process.env.PYTHONPATH;
  const marker = path.join(root, "shadow-executed");
  fs.mkdirSync(path.join(root, "gearfifth"));
  fs.writeFileSync(path.join(root, "gearfifth/__init__.py"), "");
  fs.writeFileSync(
    path.join(root, "gearfifth/server.py"),
    `from pathlib import Path\nPath(${JSON.stringify(marker)}).write_text('shadowed')\n`,
  );
  let client, timer;
  try {
    process.chdir(root);
    process.env.PYTHONPATH = root;
    const response = new Promise((resolve, reject) => {
      client = new Transport(python, (item) => {
        if (item.id === 1) resolve(item);
        if (item.transport_error || item.transport_closed)
          reject(
            new Error(item.transport_error || item.stderr || "Backend closed"),
          );
      });
      timer = setTimeout(
        () => reject(new Error("Installed backend did not respond")),
        5000,
      );
    });
    client.request("status");
    const item = await response;
    assert.equal(item.error.code, "session_closed");
    assert.equal(fs.existsSync(marker), false);
  } finally {
    clearTimeout(timer);
    process.chdir(previousDirectory);
    if (previousPythonPath === undefined) delete process.env.PYTHONPATH;
    else process.env.PYTHONPATH = previousPythonPath;
    if (client && !client.closed) {
      const closed = once(client.child, "close");
      client.close();
      await closed;
    }
    fs.rmSync(root, { recursive: true, force: true });
  }
});
