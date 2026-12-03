# Browser tasks and saved evidence

Gear Fifth can use a configured browser MCP service through a dedicated `browser`
tool. It shares the existing MCP connection, credentials, deadlines, cancellation
and exact-action approvals. The server's tool schemas load on demand, so Gear Fifth
does not keep an entire browser API in every request or hard-code a particular
Playwright argument layout.

Nothing is enabled or downloaded by default. A browser service is an optional
local dependency, like a language server. The recommended starting point is
[Microsoft's Playwright MCP](https://github.com/microsoft/playwright-mcp), using
an installed, pinned version and its documented browser installation. Its
[package](https://github.com/microsoft/playwright-mcp/blob/main/package.json)
provides the `playwright-mcp` executable.

## Configure once

Add this to `~/.gearfifth/config.toml`, using the absolute path to your installed
executable. Keep it outside the project configuration:

```toml
[mcp_servers.pages]
command = "/absolute/path/to/playwright-mcp"
args = [
  "--isolated",
  "--headless",
  "--image-responses", "omit",
  "--output-dir", "browser-artifacts",
  "--output-max-size", "10485760",
  "--save-session",
  "--timeout-action", "5000",
  "--timeout-navigation", "15000",
]
timeout_ms = 30000

[browser]
server = "pages"
artifacts = "browser-artifacts"
```

These options follow the official [Playwright MCP configuration](https://github.com/microsoft/playwright-mcp#configuration).
Check them against the installed version's `--help`. Match `browser.artifacts`
to the server's output folder. Explicit filenames in Playwright requests are
relative to the workspace, so use paths such as `browser-artifacts/page.png`.
An isolated profile keeps the browser separate from your usual logged-in profile.
The output-size option belongs to Playwright, not a Gear Fifth disk-quota guarantee.

Restart Gear Fifth and use `/status` to check the selected service: its browser
line names it, says whether it is connected and, in the sandbox, why the browser
is off. This command is local and does not start the service. Then use Build mode
and ask for a browser task, for example:

> Inspect the local app, check its navigation, and save a screenshot and a page
> snapshot in browser-artifacts. Report what was checked and any failures.

Gear Fifth first discovers matching tool schemas, then requests approval for the
specific actions. It keeps normal Plan/TDD and sandbox restrictions: browser
tools are external actions and require **Build mode with host execution**.
The service can have remote effects; its read-only annotations do not grant
automatic approval. A browser profile cannot select another MCP destination.
Other configured integrations stay under `mcp`; the browser profile is omitted
from that model-visible server list to avoid advertising it twice. Saved older
calls still use the same underlying service and policy.
An explicit tool deny for either `browser` or `mcp` also blocks the other route
to that browser service, including saved calls using its older name.

The usual [MCP credential and transport rules](MCP.md) apply. Project settings
cannot enable or replace the browser. Gear Fifth does not retry cancelled or uncertain
external actions. Stop closes the active MCP connection/process group. Inspect
the actual page state before resubmitting an interrupted action.

## Inspect the evidence

Use **Work → Artifacts** in the editor or `/artifacts` in the terminal.
The catalogue includes files observed in the configured browser output folder,
newest first, alongside Gear Fifth file-tool artifacts. `/artifacts PATH` previews text
locally, retaining its revision across pages. This makes no model request and
keeps the composer draft. The editor refreshes the visible catalogue after a
browser tool completes; collapsed panels do not request inspections.

The directory scan examines at most 200 entries across four levels and displays
at most 50 paths in the combined catalogue. Symlinks, protected paths and denied
reads are excluded. Bounds and incomplete counts are explicit. A file in this
folder is observed evidence; it does not establish that a task or assertion
succeeded. Files can also have been created by another program or a person.

When a browser operation returns a PNG image block, `/details N` on the saved
result can show the block number and its full SHA-256. To check a file against
that particular reply, run `/artifacts PATH 0 SHA256` with that fingerprint.
The receipt covers up to the first four PNG blocks, at most 256 KiB each, using
non-interlaced PNGs with up to 8 MiB of scanline data. Gear Fifth saves the
fingerprint alongside the result. The image file or a saved workspace checkpoint
supplies the pixels for visual review.

Text previews retain the existing 256 KiB source/16 KiB page bounds. PNGs and
other binary files show metadata, not rendered images; open them in your editor
or image viewer for visual review. Large trace archives remain on disk and need
their native viewer. Binary MCP responses are omitted from model text. Prefer
targeted accessibility snapshots for model inspection and screenshots for human
visual evidence. The model cannot claim to have visually checked an image solely
because its filename was returned.

## Verification

```sh
.venv/bin/python -m pytest tests/python/test_browser.py tests/python/test_mcp.py tests/python/test_artifacts.py -q
```

The browser tests use actual MCP subprocess pipes with a deterministic protocol
fixture, **not a rendered browser**. They check one shared connection, lazy
schema discovery, forbidden modes, denied/stale approvals, destination binding,
cancellation without replay, omitted binary context, local evidence previews,
user-only settings, denial across both route names and bounded scans even when
directory entries are invalid.
Editor tests cover refreshing artifacts while preserving the message draft.

Navigation, screenshots and browser assertions in a real browser have not been
verified.
