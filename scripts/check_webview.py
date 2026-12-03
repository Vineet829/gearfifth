#!/usr/bin/env python3
"""Check real editor assets in Chromium with a fixture VS Code host API.

Run with: uv run --no-project --with playwright python scripts/check_webview.py
Requires an installed Chromium/Chrome; no model, credentials or extension host.
"""

import argparse
import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

# The VS Code page counts a Yes or No press only this long after a question
# appears (ANSWER_DELAY_MS in editors/vscode/media/app.js), plus a margin.
ANSWER_DELAY_MS = 800

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument(
    "--browser",
    type=Path,
    default=Path(
        shutil.which("chromium")
        or shutil.which("google-chrome")
        or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    ),
)
parser.add_argument("--output", type=Path, required=True)
args = parser.parse_args()
if not args.browser.is_file():
    parser.error("Pass --browser pointing to an installed Chromium or Chrome executable")
args.output.mkdir(parents=True, exist_ok=False)
root = Path(__file__).resolve().parent.parent
media = root / "editors/vscode/media"
results = []


class Host(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            source = (
                (media / "index.html")
                .read_text()
                .replace("{{NONCE}}", "test-fixture-only")
                .replace("{{CSP}}", f"http://127.0.0.1:{self.server.server_port}")
                .replace("{{SCRIPT}}", "/app.js")
                .replace("{{WORK_SCRIPT}}", "/work.js")
                .replace("{{STYLE}}", "/style.css")
            )
            shim = "<script nonce='test-fixture-only'>window.sent=[];window.acquireVsCodeApi=()=>({postMessage:m=>window.sent.push(m),getState:()=>null,setState:s=>window.saved=s});</script>"
            source = source.replace("<script nonce=", shim + "<script nonce=", 1)
            raw = source.encode()
            kind = "text/html"
        elif path in ["/app.js", "/work.js", "/style.css"]:
            raw = (media / path[1:]).read_bytes()
            kind = "application/javascript" if path.endswith("js") else "text/css"
        else:
            self.send_error(404)
            return
        if path == "/style.css":
            raw += b":root {--vscode-font-family:Arial,sans-serif;--vscode-foreground:#dce3ee;--vscode-descriptionForeground:#95a2b5;--vscode-textLink-foreground:#80bfff;--vscode-panel-border:#354052;--vscode-focusBorder:#80bfff;--vscode-button-secondaryBackground:#293240;--vscode-button-secondaryForeground:#edf2fa;--vscode-button-background:#406fa8;--vscode-button-foreground:white;--vscode-errorForeground:#ffab9f;background:#15181e;}"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(raw)


server = ThreadingHTTPServer(("127.0.0.1", 0), Host)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=str(args.browser), headless=True, args=["--disable-gpu"]
        )
        page = browser.new_page(viewport={"width": 1000, "height": 760}, color_scheme="dark")
        failures = []
        page.on("pageerror", lambda error: failures.append(str(error)))
        page.goto(f"http://127.0.0.1:{server.server_port}/")

        def receive(value):
            page.evaluate(
                '(value)=>new Promise(resolve=>{window.addEventListener("message",()=>resolve(true),{once:true});window.postMessage(value,"*");})',
                value,
            )

        receive(
            {
                "id": 1,
                "method": "open",
                "result": {
                    "protocol_version": 1,
                    "mode": "plan",
                    "model": {"model": "offline-ui-fixture"},
                    "workspace": "/projects/gearfifth",
                    "session_id": "ui-fixture",
                },
            }
        )
        assert page.locator("#send").is_disabled()
        receive({"id": 2, "method": "history", "result": {"items": []}})

        def inspected(data):
            request = page.evaluate('window.sent.filter(x=>x.method==="inspect").at(-1)')
            receive(
                {
                    "id": 50,
                    "method": "inspect",
                    "inspect_seq": request["inspect_seq"],
                    "result": {"view": request["params"]["view"], "data": data},
                }
            )

        assert not page.evaluate('window.sent.some(x=>x.method==="inspect")')
        page.locator("#work summary").click()
        page.wait_for_function('window.sent.some(x=>x.method==="inspect")')
        inspected(
            {
                "steps": [
                    {
                        "text": "Test bounded recall",
                        "status": "in_progress",
                        "evidence": [{"kind": "model_reported", "text": "Checking cases"}],
                    }
                ]
            }
        )
        assert "Test bounded recall" in page.locator("#work-content").inner_text()
        assert "Test bounded recall" not in page.locator("#transcript").inner_text()
        page.locator("#work-view").select_option("changes")
        inspected(
            {
                "files": [
                    {
                        "path": "src/recall.py",
                        "state": "changed",
                        "diff": "-read_all()\n+recall(query)",
                        "truncated": False,
                    }
                ],
                "total_files": 1,
                "notice": "Recorded checkpoint changes; command side effects may be absent.",
            }
        )
        assert "+recall(query)" in page.locator("#work-content").inner_text()
        page.locator("#work-view").select_option("teams")
        inspected(
            {
                "enabled": True,
                "teams": [
                    {
                        "id": "review",
                        "state": "completed",
                        "subagents": [
                            {
                                "name": "reviewer",
                                "state": "completed",
                                "summary": "<img src=x onerror=alert(1)>",
                            }
                        ],
                        "changes": [{"path": "proposal.py"}],
                        "conflicts": [],
                        "applied": [],
                    }
                ],
            }
        )
        assert "Proposed changes: 1" in page.locator("#work-content").inner_text()
        assert "Applied: 0" in page.locator("#work-content").inner_text()
        assert page.locator("#work img").count() == 0
        page.locator("#work-view").select_option("plan")
        inspected({"steps": [{"text": "Test bounded recall", "status": "completed"}]})
        page.locator("#input").fill("Add a bounded memory recall command.")
        page.locator("#input").press("Tab")
        assert page.locator("#mode").input_value() == "build"
        receive({"id": 2, "method": "mode", "result": {"mode": "build"}})
        page.locator("#input").press("Enter")
        assert page.evaluate('window.sent.some(x=>x.method==="send")')
        receive(
            {
                "event": {
                    "type": "assistant_delta",
                    "text": "I’ll add the command through the shared session API, then check its limits and cancellation.",
                }
            }
        )
        receive(
            {
                "event": {
                    "type": "assistant_message",
                    "content": [
                        {
                            "type": "text",
                            "text": "I’ll add the command through the shared session API, then check its limits and cancellation.",
                        }
                    ],
                }
            }
        )
        receive({"event": {"type": "tool_started", "summary": "Read src/gearfifth/commands.py"}})
        noted = {
            "request_id": "approval-0",
            "action": {"summary": "Write .vscode/tasks.json", "call": {"name": "write"}},
            "scopes": ["once"],
            "notes": [
                "Runs later outside Gear Fifth: the editor runs this task when the folder opens.",
                "Names paths outside the workspace: /srv/shared",
            ],
        }
        # As gearfifth-server sends it, with the exact text in "display" (this
        # text has no characters that need escapes, so it is unchanged).
        noted["display"] = {
            "summary": noted["action"]["summary"],
            "notice": None,
            "notes": noted["notes"],
            "reason": "",
        }
        receive({"approval": noted})
        assert page.locator("#approval-notes").is_visible()
        assert page.locator("#approval-notes").inner_text().splitlines() == noted["notes"]
        # A press counts once the question has been readable for the delay.
        page.wait_for_timeout(ANSWER_DELAY_MS)
        page.locator("#deny").click()
        assert page.evaluate("window.sent.at(-1).params.response.decision") == "deny"
        receive({"event": {"kind": {"type": "approval_resolved", "request_id": "approval-0"}}})
        assert not page.locator("#approval").is_visible()
        approval = {
            "request_id": "approval-1",
            "action": {"summary": "Write tests/test_memory_recall.py", "call": {"name": "write"}},
            "scopes": ["once"],
        }
        approval["display"] = {
            "summary": approval["action"]["summary"],
            "notice": None,
            "notes": [],
            "reason": "",
        }
        receive({"approval": approval})
        assert page.locator("#approval").is_visible()
        assert not page.locator("#approval-notes").is_visible()
        page.wait_for_timeout(ANSWER_DELAY_MS)
        page.locator("#approve").click()
        assert page.evaluate("window.sent.at(-1).params.response.decision") == "approve"
        receive(
            {
                "id": 3,
                "method": "send",
                "result": {
                    "stop": "completed",
                    "model_calls": 3,
                    "changed_files": ["tests/test_memory_recall.py"],
                },
            }
        )
        assert page.locator("#send").is_enabled()
        receive(
            {"event": {"type": "warning", "message": '<img src=x onerror="window.injection=true">'}}
        )
        assert page.locator("#transcript img").count() == 0
        assert page.evaluate("window.injection || false") is False
        page.locator("#input").fill("/memory status")
        page.locator("#input").press("Enter")
        assert page.evaluate("window.sent.at(-1).method") == "command"
        receive(
            {
                "id": 4,
                "method": "command",
                "result": {
                    "text": "Automatic recall · enabled · 4 KiB per request",
                    "continue": True,
                },
            }
        )
        receive(
            {
                "id": 5,
                "method": "status",
                "result": {
                    "mode": "build",
                    "model": {"model": "offline-ui-fixture"},
                    "session_id": "ui-fixture",
                },
            }
        )
        page.locator("#input").fill("Continue with the next task…")
        page.screenshot(path=str(args.output / "editor.png"))
        page.set_viewport_size({"width": 360, "height": 640})
        page.evaluate(
            "()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))"
        )
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.screenshot(path=str(args.output / "editor-narrow.png"))
        page.reload()
        page.locator("#input").fill("New draft while opening")
        receive(
            {
                "restore_draft": {
                    "text": "Saved draft",
                    "pending": "Interrupted task",
                    "uncertain": True,
                    "sessionId": "saved-session",
                }
            }
        )
        assert page.locator("#input").input_value() == (
            "New draft while opening\n\nSaved draft\n\nInterrupted task"
        )
        assert not page.evaluate('window.sent.some(x=>x.method==="send")')
        assert page.locator("#send").is_disabled()
        receive({"id": 1, "method": "open", "result": {"mode": "plan"}})
        receive({"id": 2, "method": "history", "result": {"items": []}})
        assert "may have run in session saved-session" in page.locator("#status").inner_text()
        assert page.locator("#send").is_enabled()
        assert not failures, failures
        results = [
            "nonced webview scripts",
            "Tab mode",
            "send",
            "stream",
            "approval once",
            "approval notes",
            "no HTML from message text",
            "local slash commands",
            "360px layout",
            "history-gated composer",
            "recovered drafts never auto-submit",
            "read-only Work views stay outside transcript",
            "plan evidence and recorded file diffs",
            "team proposals distinguished from applied changes",
            "Work content escapes HTML",
        ]
        browser.close()
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)
(args.output / "webview-result.json").write_text(
    json.dumps(
        {
            "checks": results,
            "scope": "actual webview assets with fixture VS Code host API; not an extension-host end-to-end test",
        },
        indent=2,
    )
)
print("PASS:", ", ".join(results))
