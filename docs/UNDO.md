# Undo

Gear Fifth can put back what a task changed in your workspace: files its edit
tools changed and files the commands it ran deleted, overwrote or rewrote.

## The easy path

- `/undo` puts back the files the latest task changed. Run it again to go back
  one more task.
- `/undo list` shows the last tasks, newest first, with how many files each one
  changed. Type the number of the task you want to go back to. When the task
  changed files and is still in the conversation, Gear Fifth then asks what to
  put back: `1` the files, `2` the conversation, `3` both.
- If going back would overwrite a later change, Gear Fifth lists the affected
  files and asks once. This includes edits made after the task and changes
  between two of its edits that the saved command history cannot account for.
  Answer `n` to keep the files and conversation.
- An undo is itself on the list. Choose it to put back what that undo changed.
- `/undo N file PATH` puts back the edits made to one existing file in task N.
  Give its workspace-relative name, including any spaces. This works for direct
  file edits with a continuous record. If that task or a later one ran a workspace
  command, use whole-task undo. Created, deleted or jointly edited paths also
  need whole-task undo. Later changes to the selected file are preserved.

```text
› /undo list
Undo · newest first
  1  Rename the config keys · 2 files
  2  Undo back to before "Add parser tests" · 1 file
  3  Add parser tests · 1 file
  4  Explain the build script · no file changes
Type a number from 1 to 4; Enter alone cancels.
› 3
Go back to before "Add parser tests":
  1  files   2  conversation   3  both
Type 1, 2 or 3; Enter alone cancels.
› 1
Restored files: tests/test_parser.py
```

Undoing files works in Build mode. Going back in the conversation works in any
mode, and leaves files as they are: `/undo 1 conversation` removes the latest
task from the conversation when it is the newest entry of `/undo list`, as
`/rewind` did before Gear Fifth 0.3.1 (`/rewind` now says so in one line).

## Try another approach from a checkpoint

Start Gear Fifth in your project folder and click **Timelines** above the
message box. The keyboard shortcut is **Ctrl-\\**, including while you have
a draft. **Ctrl-G** returns to that draft. The graph also opens with
`/timelines`, **F4**, or **g** in Activity. Opening the graph turns on
recording for the project and saves its starting point. When the workspace
is your entire Desktop or home folder, automatic recording stays off until
you explicitly run `/checkpoint --whole-workspace` in that session. This can
take a long time. To save just one project, start Gear Fifth with
`gearfifth --workspace /path/to/your/project`.

A checkpoint saves your files and conversation. A branch gives an agent its
own copy to work in. **Working on** names the branch open in your conversation.
Selecting a checkpoint lets you inspect an earlier version.

The default summary shows file changes, manual checkpoints, task endings,
restores and branch starting points. Each branch also keeps its latest point
visible so you can resume it, even if its last action was a read. In the
summary, Parent follows the visible history. Checkpoint activity includes
the steps since that visible parent. For example, a test that writes a
tracked output file gets its own point. A test that only prints a report
appears in the next point’s activity.

Press `e` in Checkpoints or choose **Show all** in the app to see every
saved point. Press `e` again or choose **Summary** to collapse the graph.
Find and links to hidden points from Steps open the full history.
Use **Find** above the graph to locate a checkpoint by title, branch or
exact number such as `#12`. You can move between matches across branches
while keeping your current conversation open.
In the terminal, click **Parent** or press `p` to follow a checkpoint's
parent across a fork. Selecting it keeps you in your active session.

1. Select a checkpoint and choose **Start agent here**. You can also start
   from Main's latest checkpoint by selecting **Main** under **Branches**.
   Enter a task such as “Cache search results”. Its branch takes its name
   from that first task.
2. In **Branches**, select **Cache search results** and choose **Try another
   approach** (`b` in the terminal). Enter “Improve the search query”. The
   second agent starts from the same saved files and conversation. You can
   do this while the first agent is still working. Esc cancels the new task.
3. Choose **Compare changes** on one branch. Pick the other under **Compare
   with** to read the differences.

- Press `c` or click **Save checkpoint** while the agent is idle to save the
  current files and conversation. The graph selects the new checkpoint.
- Select a checkpoint and press `v` or click **Checkpoint activity** to see the completed
  steps since its parent. Use the arrow keys and Enter to read their details.
  Esc returns to that checkpoint.
- Choose **Changes since parent** (`d` in the terminal) to see which files
  changed at the selected checkpoint. Open a file for its diff. Go back once
  for the file list and again for the same checkpoint. This action appears
  when the parent checkpoint is available.
- To investigate a failed step, open it in Activity and choose **View checkpoint
  after step**. Choose **Fork before this step** to try a different approach in
  a new branch. When tools run together they can share one checkpoint. The
  retry starts at the last saved point before that group began.
- Under **More**, **Create branch** (`f`) saves a branch for later.
  **Create & switch** (`r`) creates a copy at that checkpoint and opens it.
  Your original branch stays available in **Branches**.
- Press `l` to list the current checkpoint of each timeline. Select a saved
  timeline and press Enter to open it.

At the prompt, `/checkpoint NAME` saves a named checkpoint. `/timelines`
and `/timelines list` open the graph or show a text listing.
`/timelines fork CHECKPOINT_ID` creates a parked timeline. To run it alongside
your current agent, use `gearfifth --resume SESSION_ID` in a second terminal.
Use the new timeline's session ID for that command.

At the terminal prompt, to fork after a user task on the current branch, use
`/timelines fork-after SEARCH TEXT`. A unique match creates a parked branch
at that task's saved end. If several prompts match, select its numbered turn
with `/timelines fork-after #N`. `/timelines turns` lists the prompts in order.
A turn needs its own recorded end checkpoint to be forked this way.

If you already have a branch waiting for a task, open **Branches** with `l`,
select it and press `t` to give it one. Each agent uses its own working files,
saved model and permissions.

To see what an agent changed, select it in **Branches** and click **Compare
changes**. The first comparison shows what changed between its starting
checkpoint and its latest saved checkpoint. Open a file to read the changed
lines. Choose **Compare with…** to use another branch as the starting
version. Lines marked `-` come from the **From** version. Lines marked `+`
come from the **To** version. The review stays on those saved versions
while the agents continue working. Binary files and files over 256 KiB show
their change status and a preview notice. Esc returns to the file list or branch.

In the desktop app, click **Timelines** in the top bar or choose
**View → Timelines** to open the same project history. Select
a checkpoint to see its steps, save another checkpoint or start an agent from
there. **Branches** shows the running agents and their saved results. Open
**Compare changes** on a branch to review its files and choose a second branch
to compare. Expand a completed tool step in the conversation to view the
checkpoint after it or create a new branch from the checkpoint before it.

If a branch needs approval, select it and press `a`, or use
`/timelines review SESSION_ID`. The approval names the branch and shows the
action. Other branches keep working while you decide. `/timelines status
SESSION_ID` shows the task's outcome or failure in the terminal that launched
it. In **Branches**, **Read result** (`o`) opens the same summary in a
scrollable view. Closing the launching terminal stops its running branch tasks. Their files and
session journals remain available to resume.

Gear Fifth uses the Git executable on your machine. It writes timeline
history to a private object database per project and shares identical file
contents across timelines. Capture reads the current working files, including
eligible untracked files. Git metadata, ignored paths and protected files are
excluded. A normal file edit updates just its recorded paths. Opening a session
or running a command with unknown writes triggers a full scan that also picks
up files changed by other programs. Links retain their targets. External
effects such as a deployment or a database write need their own rollback.

Opening a fork for the first time creates its writable working folder at
`~/.gearfifth/sessions/timelines/workspaces/SESSION_ID/workspace`. Deleting
the session retains this folder so you can recover work you did there.

## What going back means

Going back to before a task puts every file that this task, or any later task,
changed back the way it was just before the task: the same bytes, the same
permissions and the same link targets. Files and folders the tasks created are
removed. A folder is kept when it still holds files undo does not save, and
Gear Fifth says so.

Going back in the conversation removes that task and every later one from what
the model sees. Your files stay as they are unless you also chose files.

After an undo, the model is told which files are back to an earlier state, so it
reads them again before changing them.

## What undo covers

- Changes made by Gear Fifth's edit tools.
- Changes a command makes inside the workspace: deleting, overwriting,
  rewriting, renaming, changing permissions, creating files and folders. This
  includes work a version-control command throws away, such as
  `git checkout -- file` or `git clean`, and files a formatter rewrites.
- Changes the hooks that run right after a command make.
- An earlier undo.

Before a command that can change files runs, Gear Fifth saves the workspace.
When the command and its hooks have finished, it saves again. The difference is
what the command changed. The first save in a session reads every file; later
saves read only files whose size, times or permissions changed.

## What undo cannot bring back

- **Protected files**, such as keys, credentials, `.env` files and shell
  histories. Gear Fifth never copies them, so it cannot restore them.
- **Files your `.gitignore` files list**, such as build output and dependency
  folders (`node_modules`, `.venv`, `dist`). They are not saved; rebuild or
  reinstall them.
- **Version-control history.** The `.git` folder is never saved or changed by
  undo. Undo brings back the files in your work tree, not commits, branches, the
  index or the stash.
- **Anything outside the workspace**, and anything done elsewhere: a push, a
  deployment, a message sent, a package published, a database change.
- **Background commands** (`/jobs`). They keep running after they start, so undo
  cannot follow them.
- **Your own edits while a command runs.** Gear Fifth cannot tell them apart from
  the command's changes, so they are undone with the command.
- Folders of another disk mounted inside the workspace.

## Limits

| Limit | Value |
| --- | --- |
| Time for one save | 15 seconds |
| Saved data per session | 2 GiB |
| Files and folders saved (not counting ignored ones) | 100,000 |
| Git repositories inside the workspace | 64 |

When a save does not finish, the command runs without it, and Gear Fifth says
in one warning what `/undo` can no longer put back, that its own file edits can
still be undone, why, and what to do. A save that stops for good, such as one of
a folder that is too big, covers the rest of the session:

```text
From now on, /undo cannot put back what commands change in this session, because this folder is too big to keep a copy of (more than 2 GiB). Gear Fifth's own file edits can still be undone. Start Gear Fifth in your project's folder instead.
```

The other reasons read the same way: the copies kept for undo reached 2 GiB in
this session (a new session starts with none), copying the folder took longer
than 15 seconds, or the folder has more than 100,000 files and folders that
`.gitignore` does not list (list large generated folders in `.gitignore`, or
start Gear Fifth in the project's folder). A save that fails only once, such as
when a file cannot be read, says `/undo cannot put back what this command
changes, because …`. Each command that runs without a save is counted in `/undo
list` ("some command changes were not saved").

Measured on an Apple-silicon Mac with a workspace of 20,000 files and 497 MB:
the first save took about 3 seconds and used 498 MiB, a later save with few
changes took 0.15 to 0.2 seconds, and undoing a command that deleted 1,000 files
and rewrote 20 took 0.6 seconds.

## Where saved state is kept

Saved state is kept next to the session in
`~/.gearfifth/sessions/SESSION.checkpoints/`, readable only by you, never in the
workspace. `gearfifth sessions --delete` and `--prune` remove it with the
session. Exports never include it. A forked session does not copy it, so there
undo covers only edit-tool changes.

To read `.gitignore` files, Gear Fifth runs `git ls-files` with a private, empty
git folder and without your personal git settings. It never reads or writes the
project's own git index, refs, stash or hooks.

## For frontends and embedders

- `Agent.undo(cancel, choice=None, restore="files")` goes back to before a task;
  `restore` is `"files"`, `"conversation"` or `"both"`. `Agent.undo_choices()`
  returns the numbered list.
- The question before overwriting later changes goes to the session's approver
  as an approval request for the tool `undo`; its summary lists the files.
  Declining raises an error that says nothing was restored.
- `gearfifth.core.undo.undo_coverage(agent, action)` says whether undo will cover
  a prepared action, with the reason when it will not.
- Through `gearfifth-server`, the `undo` method undoes the latest task, and the
  `command` method accepts `/undo list` and `/undo NUMBER [files|conversation|both]`.
