# Linux isolation and Windows through WSL2

Gear Fifth's Python engine runs on macOS and Linux. Windows uses the same Linux
engine inside WSL2; native Windows Python execution is not supported. No custom
native extension is required.

On native Windows, every entry point (`gearfifth`, `gearfifth-server`
and `gearfifth-acp`) stops at once with exit status 2 and one message: Gear Fifth needs
POSIX file locks, process groups and terminal control, so install and run it
inside WSL2.

## Linux setup

Install git and a distribution-maintained **bubblewrap 0.12.0
or newer** at `/usr/bin/bwrap`. The binary must be root-owned, non-setuid and
not writable by other users. The kernel and host security policy must permit
unprivileged user, PID, mount, IPC, UTS and network namespaces. The minimum
version includes upstream's sandbox-path resolution security fix; stay current
with distribution security updates. See the
[bubblewrap releases](https://github.com/containers/bubblewrap/releases/tag/v0.12.0).

Then install Gear Fifth with [uv](https://docs.astral.sh/uv/), as the
[README](../README.md#install) describes, and start it in the sandbox:

```sh
uv tool install git+https://github.com/Vineet829/gearfifth
gearfifth --workspace /home/you/project --sandbox
```

In a clone set up for working on Gear Fifth (`bash scripts/install.sh`), the
command is `.venv/bin/gearfifth`.

`--sandbox` starts on Sandbox, which asks nothing, with the stricter Linux
write scope below. macOS continues to use Seatbelt. Without `--sandbox`, commands
run on this computer, on Ask or Auto. Selecting OS isolation never silently
falls back to host execution. Gear Fifth probes a real subprocess before accepting
the sandbox. Missing dependencies, disabled namespaces, descriptor exhaustion
and setup errors fail closed.

## Linux filesystem contract

The sandbox receives a fresh filtered directory layout. Each admitted regular
file is pinned with a no-follow file descriptor and mounted separately. The
directory layout is immutable, so new host files cannot appear in an already
prepared view. Normal Git/ignore rules apply. Credential paths, `.git`,
`.gearfifth`, `.config`, `.env*`, key files, symlinks and special files are excluded;
a candidate hardlinked file fails the launch. The existing common file policy
and bounded walker are reused.

| Setting | Shell access to project files |
| --- | --- |
| `read-only` | Read existing admitted files; no project writes |
| `workspace` | Read and modify contents of existing admitted files in place |

**Linux workspace mode does not allow shell commands to create, rename or
remove project paths.** Gear Fifth's approved `write`/`edit` tools can create or edit
regular files; they do not provide rename/delete operations. Direct build
products, caches and temporary files to `$TMPDIR`; they last for that one
command. Tools which require `.git`, ignored virtual environments or
`node_modules`, atomic replacement of source files, or new workspace directories
do not run under this backend; when such a command fails, Gear Fifth adds a line
that says so. Cargo builds into the workspace's
[cache folder](ISOLATION.md#caches) there (`CARGO_TARGET_DIR`), and Python's
compiled files, Ruff's and mypy's caches go there too. This is a narrower shell
write contract than macOS Seatbelt.

The host home directory is not mounted, except its
[toolchain folders](ISOLATION.md#toolchains), read-only, and the workspace's
cache folder. `HOME` and `TMPDIR` point to a writable folder of the command's
own, made when it starts and removed when it ends (for a background job, when
the job ends); no other command sees it. It contains command-generated data, not
application credentials. So Gear Fifth names the toolchains found at their usual
places in the home folder by their variables: `RUSTUP_HOME`, `CARGO_HOME`,
`GOMODCACHE`, `UV_PYTHON_INSTALL_DIR`, `UV_TOOL_DIR`, `PYENV_ROOT`, `NVM_DIR`,
`VOLTA_HOME`, `BUN_INSTALL`, `ASDF_DATA_DIR` and `MISE_DATA_DIR`, unless
`[shell] pass_env` passes them. Files with protected names in a toolchain folder
read as empty files. Gear Fifth looks for them in the toolchain's own folders,
not in the libraries, documentation and package sources inside it (folders
named `lib`, `share`, `include`, `src`, `node_modules`, `site-packages`,
`registry`, `pkg`, `store`, `pkgs` and the like, and Go's module cache); a
toolchain folder with more than 5,000 entries outside those stays closed. A
toolchain folder that holds the workspace, or lies inside it, is not mounted.
Homebrew on Linux (`/home/linuxbrew/.linuxbrew`) and Nix (`/nix/store`) are
mounted read-only too.
System tool roots and a small set of loader, resolver and public certificate
paths are mounted read-only. With the network on, the certificate bundles of
other distributions are mounted read-only too, each as what its link names:
`/etc/ssl/cert.pem` (Alpine, Arch), `/etc/ssl/ca-bundle.pem` and
`/var/lib/ca-certificates` (openSUSE), `/etc/pki/tls/cert.pem`,
`/etc/pki/tls/certs` and `/etc/pki/ca-trust/extracted` (Fedora, RHEL) and
`/etc/ca-certificates/extracted` (Arch); Debian and Ubuntu read theirs from
`/etc/ssl/certs`, mounted always. certifi's `cacert.pem` in a virtual
environment of the workspace then stays visible, although `.pem` files are
otherwise left out. A private `/proc` exposes only sandbox processes;
`/dev` contains bubblewrap's minimal devices. Host runtime socket directories
and the Docker socket are not mounted.

Workspace enumeration is capped at 12,000 entries, 64 levels and 4,096 regular files,
further reduced to leave descriptor headroom under the current process limit.
Mount arguments are capped at 2 MiB. Exceeding a limit refuses the command;
there is no partial view presented as complete. Use a smaller workspace when a
project exceeds these limits. Preparation runs off the event loop, checks
cancellation, and closes every acquired descriptor on failure or cancellation.

Gear Fifth passes its mount specification to bubblewrap in a sealed memory file,
so it cannot change after it was checked. This needs `memfd_create` and file
seals (Linux 3.17 or newer). Python builds made against older C headers, such as
some that uv installs, leave out the names of these calls and flags; Gear Fifth
then uses the kernel's own numbers for them, and the C library's
`memfd_create`. Where neither exists, the sandbox is refused with a line that
says so and how to reinstall Gear Fifth with a Python that has them, for example
`uv tool install --reinstall --python /usr/bin/python3
git+https://github.com/Vineet829/gearfifth`; Sandbox is then not available.

The sandbox has the network on, so a command can download and upload;
`network = false` in `[isolation]` turns it off with a network namespace of its
own. The sandbox drops capabilities,
disables nested user namespaces and uses a new session and PID namespace.
Foreground commands, hooks, language servers and detached jobs use the common
Executor launch contract. Timeout/cancellation kills the process group; the
namespace boundary also terminates descendants that create another session,
as soon as the command ends. Commands in the sandbox therefore get the
`GEARFIFTH_RUN` variable but not the marker descriptor that commands outside it
inherit: with the network on, the sandbox shares abstract Unix sockets with the
computer, and a command could hand the descriptor to a process outside, which
Gear Fifth would then stop as one the command left running.
Background supervisors inherit the same prepared mount descriptors, the job's
own temporary folder and the scratch lease. A background job's processes live in
the sandbox's own PID namespace and end with its supervisor: if the supervisor is
killed, the job's command ends with it. A later look reports the job `unknown`
and says so: the command is no longer running, its folder was removed, and how
far it got is unknown. On macOS the same job keeps running and is found and
stopped from its record (see [background jobs](BACKGROUND_JOBS.md)). TDD still
excludes background jobs. These controls follow the
[bubblewrap documentation](https://github.com/containers/bubblewrap/blob/main/bwrap.xml).

## Windows through WSL2

Install WSL2 and a Linux distribution from PowerShell, then confirm its version:

```powershell
wsl --install -d Ubuntu
wsl --list --verbose
wsl --set-version Ubuntu 2
```

Microsoft documents these commands in the
[WSL command reference](https://learn.microsoft.com/en-us/windows/wsl/basic-commands).
Use a current standard WSL2 kernel. The Windows launcher script below checks that
`uname -r` identifies WSL2; custom kernels without that identifier are not
accepted by it. Kernel namespace availability still requires Gear Fifth's real probe.

Inside Ubuntu, install the Linux prerequisites above and Gear Fifth with
`uv tool install git+https://github.com/Vineet829/gearfifth`, and keep your
project in the Linux filesystem. Configure
providers and their keys **inside that distribution**. Prefer
`/home/you/project` to `/mnt/c/...`; Microsoft recommends keeping files in the
same filesystem as the tools using them for performance. See
[WSL filesystem guidance](https://learn.microsoft.com/en-us/windows/wsl/filesystems).

Run `gearfifth` in the WSL terminal. Alternatively, with a clone of Gear Fifth
set up with `bash scripts/install.sh` inside WSL, the launcher script below starts
that clone's `.venv/bin/gearfifth` from Windows. From a Windows copy of the
repository, with the 64-bit Python launcher `py` installed:

```powershell
py -3 scripts/gearfifth_wsl.py --distribution Ubuntu --gearfifth-root /home/you/gearfifth --workspace /home/you/project -- --sandbox
```

The launcher script `scripts/gearfifth_wsl.py` imports only the standard library and calls the
system `wsl.exe` with separate arguments, preserving spaces and prompt text without shell
interpolation. It passes `--workspace` on to Gear Fifth, so the folder counts as chosen: a home
folder starts with the usual warning instead of being refused. Application code,
providers, file locks, process groups and isolation run in Linux. A missing WSL
executable, wrong kernel, missing Linux installation or failed sandbox probe is an error,
not a fallback to native Windows execution. This route is also usable from VS Code's WSL
terminal.

## Checks

On Linux, the gate (`bash scripts/check.sh`) runs the bubblewrap tests in
`tests/python/test_linux_isolation.py` and the isolated CLI cases when the
system has bubblewrap 0.12.0 or newer and allows unprivileged user namespaces.
Otherwise it skips them and prints the reason, for example `bubblewrap 0.9.0 is
installed, and the Linux sandbox needs bubblewrap 0.12.0 or newer` or the
self-check's `No permissions to create a new namespace`. Set
`GEARFIFTH_LINUX_ISOLATION_REQUIRED=1` to make them fail instead of skipping.
Debian 13 ships bubblewrap 0.12.0; Ubuntu 24.04 ships 0.9.0, so the checks are
skipped there.

The commands in these tests run a Python interpreter inside the sandbox, which
mounts only system folders such as `/usr`. A `.venv` in the home folder is not
visible there, so the tests use the system `python3` (or the interpreter that
`.venv` was made from, when it lives under `/usr`), and skip when there is none.

Run the real Linux checks in containers from a machine with Docker:

```sh
python3 scripts/check_linux_isolation.py --output /tmp/gearfifth-linux-isolation.json
```

The runner builds the pinned official Python base image, creates a temporary
snapshot containing only Python source and the selected tests, and mounts that
snapshot read-only. No user homes, credentials or Docker socket enter the test
container. The container runs as a non-root user with no external network and
bounded memory/CPU. It first checks the daemon's default policy. If that policy
already permits namespaces, add `--default-available`. The report records
source hashes, image identity, versions, commands and outcomes.

The enforcement test container explicitly enables `SYS_ADMIN` and disables its
outer seccomp/AppArmor/system-path masks so bubblewrap can create its nested
namespaces. This is **test-container configuration**, not an automatic setting
or fallback used by Gear Fifth. A host deployment must pass its own probe under the
host's actual security policy.

The tests in `tests/python/test_linux_isolation.py` cover file scope, protected
paths, replacement races, network denial, descriptor cleanup, preparation
cancellation, descendant cancellation and background ownership. They are
skipped on macOS. Argument validation of `scripts/gearfifth_wsl.py` is unit
tested in `tests/python/test_wsl_launcher.py`; the route through a real Windows
host has not been verified.
