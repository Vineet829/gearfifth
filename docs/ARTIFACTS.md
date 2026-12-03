# Local artifact previews

In VS Code, open **Work → Artifacts**, choose a recorded file or type
a workspace path, then select **Preview**. **Next page** continues the same file
revision; **Preview** starts again with its current contents. Your message draft
and active task stay intact. These controls make no model request and do not add
the file to model context or conversation history.

In the terminal, `/artifacts` lists files recorded by Gear Fifth's file checkpoints.
Use `/artifacts "path with spaces.txt"` to preview any permitted workspace file.
Copy the returned next-page command to continue; its final SHA-256 argument pins
the file revision. The complete syntax is `/artifacts PATH [BYTE_OFFSET [SHA256]]`.
(`/artifact`, which previewed before Gear Fifth 0.3.1, now says in one line that it
is part of `/artifacts`.)

The catalogue contains at most 50 recent recorded paths. It is not an inventory
of every workspace file: command-created files and external edits may be absent.
Previews read current local files, not earlier checkpoint contents. Missing,
forbidden and non-file paths are unavailable. The Changes view provides recorded
diffs separately.

When a [browser profile](BROWSER.md) is configured, the same catalogue also shows
its output-folder files, newest first. It scans at most 200 directory entries
across four levels without following symlinks. These files are observed evidence,
not proof that a browser task passed. Screenshots show binary metadata; open the
saved image in an editor or viewer for visual review. The combined catalogue
still displays at most 50 paths and marks incomplete counts.

Text is returned in pages of at most 16 KiB on UTF-8 boundaries, with the source
size, SHA-256, byte offset, starting line and next offset. Each preview reads at
most the smaller of 256 KiB and the configured file-read limit. Larger sources
are rejected; paging stays within that bound. Binary files report metadata
without rendering their contents. An edited file produces `stale_read` when its
next page carries the previous digest; reopen Preview to read the new revision.

The same filesystem boundary and read policy apply as for normal file reads.
Symlinks and paths outside the workspace are rejected. Current permissions are
checked again before publishing an asynchronous result. All local inspections
share one detached reader; a cancelled waiter cannot start unlimited background
reads. Cancellation and task approvals remain responsive during a slow preview.
Graphical output is sanitized plain text, never executable HTML or terminal
escape sequences.

Backend checks cover exact Unicode reconstruction, revision changes, bounds,
binary/empty sources, read restrictions, cancellation, protocol validation and
zero model/history changes. Editor DOM checks cover
paging during a task, preserved drafts and stale-response isolation. These
checks do not substitute for native graphical-host verification.
