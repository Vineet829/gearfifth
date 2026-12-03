# Destructive-action checks

Before Gear Fifth asks you about an action, it checks the action with fixed
rules and gives it one of four labels. A destructive action is always shown to
you, marked as destructive, with the reason. Strict checks ask you twice.

The checks are plain code in `src/gearfifth/classifier.py`: no model call, no
network and no token cost. The same action over the same files gets the same
label every time.

## The labels

| Label | Meaning | Examples |
| --- | --- | --- |
| `safe` | Only reads. | `ls`, `git diff`, `grep -rn TODO src` |
| `change` | Creates or edits inside the workspace and loses nothing Gear Fifth cannot put back. | an `edit` call, `mkdir build`, `npm install`, `git commit` |
| `destructive` | Cannot be undone by Gear Fifth: it can lose data or state, or it changes something outside the workspace. | `rm -rf build`, `git reset --hard`, `echo x > README.md` |
| `unknown` | The rules cannot see which commands will run, or where a file is written. | `eval "$CMD"`, `./deploy.sh`, `echo x > "$OUT"` |

`/undo` restores files changed by the `write` and `edit` tools, so those edits
are `change`. It also restores what a command changed inside the workspace, when
the workspace was saved before the command ran (see [undo](UNDO.md)). So the rule
where the two meet is: deleting or replacing files is `change` when every file it
touches is in the latest workspace save, and `destructive` when any is not (an
ignored, protected or `.git` path, or a path outside the workspace). Before
asking about a command the rules call destructive, Gear Fifth saves the
workspace and checks again: `rm notes.txt` of a saved file becomes `change`
("deletes files that /undo can put back") and follows your permissions,
while `rm -rf build` of a folder `.gitignore` lists stays destructive. This
covers `rm`, `unlink`, `rmdir`, `rimraf`, `>` and the other redirections, `cp`,
`mv`, `install`, `tee`, `truncate` and `dd` onto a file. It covers `find -delete`
and `find -exec rm {}` when the folders `find` starts from are saved, and `xargs
rm` fed by `find`, `fd`, `ls` or `grep -l` from saved folders. It covers Git's
discards of working-tree files only: `git checkout -- FILE` and `git checkout
FILE`, `git restore FILE` (not with `--staged` or `--source`), and `git clean`
of saved folders (not with `-x`, `-X` or `-e`, since ignored files are not
saved). `git checkout COMMIT -- FILE`, which changes the index too, and `git
reset --hard` stay destructive. A command is still
`change` when it only adds: new files and folders, build output, test caches,
packages installed into the workspace. Nothing that was there is lost.
Under a read-only sandbox the same deletes and replacements of workspace files are
`change` too, as "would delete files, which the read-only sandbox does not allow":
the sandbox refuses them.

## Ask, Auto and Sandbox

On **Ask** every change and command is a question, and the label adds a line to
it. **Auto** runs commands on this computer and asks only about what these rules
single out: `destructive` and `unknown` actions, and, because nothing keeps a
command away from them on this computer, a command whose words name a protected
file (keys, credentials, `.env` files, shell histories, Gear Fifth's own files),
Git's hooks or configuration, or a file that another tool runs later, also when
it only reads them; a command that installs Git hooks (`pre-commit install`,
`husky`, `lefthook install`) or sets a Git setting that runs a program
(`core.hooksPath`, `core.pager`, an alias); and `npm pkg set` of an install
script. Such a question has one line, such as `Names a protected file:
~/.ssh/id_rsa` or `Runs later outside Gear Fifth: Git runs the files in a
repository's hooks folder as hooks.` The words of `echo` and `printf` are text,
apart from where they write, so `echo .env >> .gitignore` runs. **Sandbox**
asks nothing: commands run inside the OS sandbox, which holds what they do (see
[Command isolation](ISOLATION.md#ask-auto-and-sandbox)).

## Strict checks off and on

| Label | Strict checks off (default) | Strict checks on |
| --- | --- | --- |
| `safe`, `change` | Your permissions decide, as before. | The same. |
| `unknown` | Asked once, with a line saying it could not be checked. A workspace script (`./build.sh`) also offers `s`, which covers it while its content is unchanged. | The same. |
| `destructive` | Asked once, marked as destructive, with the reason. | Asked twice. The second question states the consequence. |

Either way, destructive and unknown actions always reach you. "Remember",
"always for this session" and automatic approval never cover them. Nothing is
refused outright: you decide.

With strict checks on, the first question says what the action is and why it cannot be
undone. After `y`, a second, separate question states the consequence in one
line, for example "Are you sure? rm -rf build deletes files, and Gear Fifth
cannot undo it." In the full-screen terminal it is a second box with `1. No`
highlighted and `2. Yes, run it` (`Yes, change it` for a change to a file, as in
the app and the editors), so Enter alone declines; in plain output only `y`
does it (`run it? [y yes / any other key no]`) and any other key declines. Keys you typed before a question
appeared never answer it, and a key answers only once the question has been on
screen for 0.3 seconds, so a quick double press cannot confirm both.

To turn strict checks on, use any one of:

- `gearfifth --strict` for one session;
- `strict = true` in your configuration;
- `/strict` inside a session, between tasks; typed while a task runs, it says
  `Not switched: a task is running.` and stays in the draft.

`/strict` again turns it off, and each switch says in one line which it is now.
Strict checks apply on Ask and Auto; Sandbox asks nothing, and `/strict`
there says so. While it is on, the status line shows `strict` next to
`ask` or `auto`, a new session's first screen says `· strict`, and `/status`
names it, as do the first lines of plain output. A resumed session follows
its last switch. A project's configuration can turn strict checks
on, never off.

Frontends over `gearfifth-server` receive two ordinary approval requests. Each
request carries `classification` (`label`, `reason`, `part`, `effect`); the
first of a strict pair has `strict: true`, the second `confirm: true`. The label
line is also the first entry of `notes` and part of `reason`, so a client that
ignores the new fields still shows it and still asks twice.

## What counts as destructive

An action is destructive when it does any of the following. The reason shown
to you starts with the words in bold.

- **Deletes files**: `rm`, `rmdir`, `unlink`, `shred`, `trash`, `find -delete`,
  `find -exec rm`, `xargs rm`, `git rm`, `rimraf`, `rsync --delete`,
  `tar --remove-files`, and file deletion in inline Python, Node, Perl, Ruby or
  PHP code. Deleting is destructive wherever the files are, temporary folders
  included.
- **Replaces the contents of an existing file**: `>` or `>|` onto a file that
  exists, `: > file`, `cp`, `mv`, `install` or `ln -f` onto an existing file,
  `truncate`, `dd of=`, `tee` without `-a`, `sort -o` and `uniq` onto another
  file, `curl -o` and `wget -O` onto an existing file.
- **Discards uncommitted changes**: `git reset --hard` (also `--merge`,
  `--keep`), `git checkout -- path`, `git checkout .`, `git checkout -f`,
  `git restore` of the working tree, `git switch --discard-changes`,
  `git merge --abort` and other `--abort` forms.
- **Deletes untracked files** or **stashed changes**: `git clean` (but not
  `git clean -n`), `git stash drop`, `git stash clear`.
- **Rewrites version-control history**: `git commit --amend`, `git rebase`,
  `git pull --rebase`, `git reset` to another commit (also `--soft`),
  `git filter-branch`, `git filter-repo`.
- **Permanently deletes commits kept for recovery**: `git gc --prune=now`,
  `git prune`, `git reflog expire`.
- **Deletes or moves branches or tags**: `git branch -d`, `-D`, `-f`, `-M`,
  `git tag -d`, `git tag -f`, `git update-ref`, `git push --delete`.
- **Publishes commits to a shared repository** or **replaces history** there:
  `git push`, and `git push --force`, `--force-with-lease`, `+branch` and
  `--mirror`.
- **Changes files outside the workspace**: writing, creating, moving or editing
  in place anywhere outside it, through `..`, an absolute path, `~` or a
  symbolic link, and any command that changes files while it runs in a folder
  outside the workspace (`cd .. && make`, `git -C ../other commit`,
  `make -C ../other`).
- **Changes permissions or ownership** outside the workspace, or of a whole
  folder tree anywhere: `chmod -R`, `chown -R`, `chgrp -R`, `chattr -R`,
  `setfacl -R`, `xattr -r`.
- **Runs with administrator rights**: `sudo`, `doas`, `su`, `pkexec`,
  `chroot`, whatever they run.
- **Stops running processes** or **changes system services**: `kill`,
  `pkill`, `killall`, `fuser -k`, `tmux kill-*`, `pm2 stop`, `systemctl`
  (other than status and list forms), `service`, `launchctl`,
  `brew services`, `nginx -s`, `pg_ctl stop`.
- **Shuts down, restarts or sleeps the computer**: `shutdown`, `reboot`,
  `halt`, `poweroff`, `systemctl reboot`, `pmset sleepnow`.
- **Changes disks, partitions or mounts**, or **writes directly to a disk or
  device**: `mkfs`, `fdisk`, `parted`, `wipefs`, `diskutil erase*`,
  `mount`, `umount`, `swapoff`, `dd of=/dev/...`, `> /dev/disk2`.
- **Removes installed software or an environment**: `apt remove`,
  `brew uninstall`, `pip uninstall`, `npm uninstall`, `cargo uninstall`,
  `conda env remove`, `poetry env remove`, `nvm uninstall`, package caches
  (`npm cache clean`, `pip cache purge`, `go clean -modcache`).
- **Installs or changes software outside the workspace**: `apt install`,
  `brew install`, `npm install -g`, `pip install --user`, `cargo install`,
  `go install`, `pipx install`, `uv tool install`, `rustup`, `make install`.
- **Removes or stops containers, images or volumes**: `docker rm`, `rmi`,
  `prune`, `stop`, `kill`, `docker compose down`, the same in Podman.
- **Deletes or replaces database data**: SQL with `DROP`, `TRUNCATE`,
  `DELETE`, `UPDATE`, `REPLACE`, `MERGE` or an upsert, given to `psql`,
  `mysql`, `sqlite3`, `duckdb` and similar clients by option, here-document or
  pipe; `dropdb`; `redis-cli FLUSHALL` or `DEL`; MongoDB `drop` and `delete`
  calls; framework commands such as `rails db:drop`, `manage.py flush`,
  `prisma migrate reset` and `alembic downgrade`.
- **Deletes cloud or cluster resources** or **changes shared cloud or cluster
  resources**: `kubectl delete`, `kubectl apply`, `helm uninstall`,
  `terraform destroy`, `terraform apply`, `aws ... delete-*`,
  `gcloud ... delete`, `az ... delete`, deploy commands. Listing and
  describing are `safe`.
- **Deletes** or **changes data on a remote service**: `gh repo delete`,
  `gh pr create`, `gh api -X DELETE`, `curl -X DELETE`; **publishes to a
  shared registry**: `npm publish`, `docker push`, `cargo publish`,
  `twine upload`; **changes files on another machine**: `scp` and `rsync` to a
  host, and `ssh host` with a command that changes something.
- **Calls an external tool that deletes or removes things**: an MCP or
  extension tool whose name contains a word such as delete, remove, drop,
  purge, reset or kill.
- **Downloads and runs a script**: `curl ... | sh`, `wget -O- ... | bash`,
  `bash <(curl ...)`, `sh -c "$(curl ...)"`, `eval "$(curl ...)"`, and a file
  downloaded earlier in the same command and then run.
- **Changes system or user settings** or **scheduled jobs**: `defaults write`,
  `sysctl -w`, `git config --global`, `npm config set`, firewall and network
  changes, user accounts, `crontab` (other than `crontab -l`); signing in or
  out and a tool's own settings, which it keeps outside the workspace:
  `gh auth login`, `gh config set`, `npm login`, `docker login`,
  `aws configure`, `gcloud auth login`, `gcloud config set`, `vercel login`,
  `kubectl config use-context`. Their status and list forms are `safe`.

## What is not destructive

These are `safe` or `change`, so they follow your permissions:

- reading, listing and searching: `ls`, `cat`, `grep`, `rg`, `find` without
  actions, `git status`, `diff`, `log`, `show`, `blame`;
- creating files and folders, appending with `>>`, copying or moving onto a
  name that does not exist yet;
- editing inside the workspace in place: `sed -i`, `perl -pi`, formatters such
  as `prettier --write` and `black`;
- building, testing and running the project: `make`, `npm test`, `cargo build`,
  `pytest`, `go run`, `python app.py`, `node index.js`;
- installing dependencies into the workspace: `npm install`, `pip install -r`
  (in a virtual environment), `uv sync`, `poetry install`, `bundle install`;
- `git add`, `commit`, `fetch`, `pull`, `merge`, `cherry-pick`, `stash`,
  `checkout` and `switch` to a branch, `restore --staged`, `reset` without a
  commit;
- writing in temporary folders (`/tmp`, `/var/tmp`, `$TMPDIR`), except your home
  folder's files when the home folder itself lies in one, and the folder that
  holds the workspace when the workspace lies in one (for a workspace in
  `/tmp/work/site`, `/tmp/work` stays yours, so `cp a.txt ../copy.txt` is a
  change outside the folder), and
  requests to this computer, such as `curl -X POST localhost:3000/api`;
- stopping a process the same command started: `server & ...; kill $!`.

## Unknown

`unknown` means the rules cannot see through the command. It is always asked
once, also under automatic approval, and the question says it could not be
checked.

- The command name comes from a variable or a substitution: `$CMD`, `"$@"`,
  `$(which tool)`.
- Text is run that only exists when the command runs: `eval "$X"`,
  `sh -c "$SCRIPT"`.
- A shell script is run, so its commands are in a file the rules do not read:
  `./deploy.sh`, `bash setup.sh`, `source ./env.sh`, `sh < script.sh`,
  `cat script.sh | sh`. Activating a virtual environment is not counted.
- A path is only known when the command runs: `echo x > "$OUT"`,
  `cd "$DIR" && make`.
- Database statements come from a file: `psql -f schema.sql`,
  `mysql app < dump.sql`.
- Data is sent to a remote address, where the rules cannot tell what it
  changes: `curl -X POST https://api.example.com ...`, a raw connection to
  another computer (`nc`, `ncat`, `socat`, `telnet`, `ftp`, `sftp`), and mail
  (`mail`, `sendmail`). The same to this computer, such as `nc localhost 8080`,
  is `change`.
- A git command the rules do not know, usually an alias: `git co main`.
- An external (MCP) tool whose name does not say that it only reads. Such a
  tool is not asked on every call: it follows the MCP rule, so it runs without
  a question only when you allowed that exact tool, with `s` or with
  `trusted_tools` (see [MCP](MCP.md#when-mcp-tools-can-be-used)).
- Text that cannot be read as a shell command, such as an unclosed quote.

A variable set to plain text earlier in the same command is filled in, so
`OUT=build; mkdir $OUT` is checked like `mkdir build`. A loop over files that
`find`, `git ls-files` or a glob lists in the workspace counts as files in the
workspace.

## How a command is read

The rules parse the command as `sh` would, then judge every part:

- Compound commands are split at `;`, `&&`, `||`, `&`, `|` and new lines,
  and inside subshells, `{ }` groups, `if`, `for`, `while` and `case`. Command
  substitutions `$(...)` and backquotes, process substitutions `<(...)`,
  here-documents and function bodies are judged too. The whole is as severe as
  its worst part, and the reason names that part.
- Wrappers are opened: `env`, `nohup`, `time`, `timeout`, `nice`, `exec`,
  `command`, `xargs`, `find -exec`, `fd -x`, `watch`, `flock`, `parallel`,
  `sh -c` and `bash -c` text, `eval` of plain text, `ssh host ...`,
  `docker exec`, `kubectl exec`, `npx`, `uv run`, `poetry run`,
  `bundle exec` and similar.
- Quoting is removed before matching, so `\rm`, `"rm"`, `r''m`, `/bin/rm` and
  `$'\x72\x6d'` are all `rm`.
- `cd`, `pushd` and `popd` move the folder that later relative paths start
  from; a `cd` inside a subshell does not leak out of it.
- Paths are resolved the way the system resolves them, following `..` and
  symbolic links, to tell inside the workspace from outside. To tell creating
  from replacing, the rules ask whether the target exists. They never open or
  read a file.

## Limits

The rules are a guard against accidents, not a security boundary. Command
isolation is the boundary: see [Command isolation](ISOLATION.md).

- They know common commands and common spellings. A program they do not know
  is judged only by what they can see, its redirections and its folder, and
  counts as `change`. A program can still delete files when it runs.
- Build tools, test runners and package scripts (`make`, `npm run`,
  `cargo run`, `python app.py`) run project code the rules do not read. They
  count as `change`.
- Inline code (`python -c`, `node -e`, `perl -e`, `awk`) is searched only for
  a few well-known calls that delete files, stop processes or run commands.
- SQL is matched by keywords; statements in a file are `unknown`.
- Cloud and cluster tools are judged by their subcommand words, such as
  `delete`, `destroy`, `list` and `describe`.
- Whether a file exists is checked when the action is checked. A file created
  between the check and the run is not seen.
- Shell aliases and functions defined outside the command are not known, and
  environment variables are not read, except `HOME` for `~` and `$HOME`.
  `$TMPDIR` always counts as a temporary folder.
- `pip install` without `--user` is assumed to install into a virtual
  environment in the workspace.
- Extracting an archive (`tar x`, `unzip`) can replace files it does not list;
  the rules do not read archives.
- Overwriting a file that `/undo` cannot put back (an ignored or protected
  file, or one outside the workspace) is destructive even when the same session
  wrote it earlier, for example `pytest > build/out.txt` a second time when
  `build/` is ignored.

## For contributors

`classify(tool, arguments, workspace)` returns a `Verdict` with `label`,
`reason` ("deletes files: rm -rf build"), `part` (the command, or the part of a
compound command, that decided) and `effect` (the reason without the part).
`classify_command(command, workspace, cwd)` checks one shell command. Neither
raises: odd input is `unknown`. `tests/python/test_classifier.py` holds the
table of cases; add a row there with any new rule.
