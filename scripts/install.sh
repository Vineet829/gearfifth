#!/usr/bin/env bash
# Set up this checkout for working on Gear Fifth, without replacing the user's
# configuration. To use Gear Fifth, no checkout is needed; install it with:
#   uv tool install git+https://github.com/Vineet829/gearfifth
#
# Installs the exact versions pinned in uv.lock, with uv, into .venv. Set
# UV_PYTHON (for example UV_PYTHON=3.13) to choose the Python version; uv
# downloads it when it is missing.
#
# Usage: bash scripts/install.sh [--link]
#
# Without --link, nothing is written outside the checkout except uv's own cache
# and, when needed, the Python version uv downloads. With --link, the gearfifth
# commands are also linked into ~/.local/bin, so they run from any folder
# without activating .venv. A file there is never replaced, except a link to a
# checkout's .venv that no longer exists, as after the checkout was moved.
set -euo pipefail
caller=$PWD
cd "$(dirname "$0")/.."

usage='Usage: bash scripts/install.sh [--link]'
# Printed after setting up, and with --help: the install for using Gear Fifth.
for_users='To use Gear Fifth without a checkout, install it with one command instead:'
user_install='  uv tool install git+https://github.com/Vineet829/gearfifth'
link=0
for argument in "$@"; do
    case $argument in
    --link) link=1 ;;
    -h | --help)
        printf '%s\n' "$usage" \
            'Sets up this checkout in .venv for working on Gear Fifth.' \
            '  --link  also link the gearfifth commands into ~/.local/bin' \
            '' "$for_users" "$user_install"
        exit 0
        ;;
    *)
        printf 'install.sh: unknown option %s\n%s\n' "$argument" "$usage" >&2
        exit 2
        ;;
    esac
done

if ! command -v uv >/dev/null 2>&1; then
    printf '%s\n' \
        'install.sh: uv is required to install the locked dependencies in uv.lock.' \
        'Install uv (https://docs.astral.sh/uv/getting-started/installation/),' \
        'for example with "brew install uv" or "pipx install uv", then run this script again.' >&2
    exit 2
fi

uv sync --frozen
.venv/bin/gearfifth --help >/dev/null
checkout=$PWD
# Commands printed for the user work from the folder the script was started in.
here=
[[ $caller == "$checkout" ]] || here="$checkout/"

if ((!link)); then
    printf '%s\n' "This checkout is set up for working on Gear Fifth, in $checkout/.venv." \
        "$for_users" "$user_install" '' \
        "To run this checkout's gearfifth from any folder, link it into ~/.local/bin:"
    printf '  bash %q --link\n' "${here}scripts/install.sh"
    printf '%s\n' 'Or run it without linking:'
    printf '  %q --version\n' "${here}.venv/bin/gearfifth"
    exit 0
fi

folder="$HOME/.local/bin"
mkdir -p "$folder"
kept=0
for name in gearfifth gearfifth-server gearfifth-acp; do
    source="$checkout/.venv/bin/$name"
    target="$folder/$name"
    [[ -x $source ]] || continue
    # -ef compares the files, so another spelling of this checkout's path counts.
    if [[ -L $target && $target -ef $source ]]; then
        printf 'Already linked: %s\n' "$target"
    elif [[ -L $target && ! -e $target && $(readlink "$target") == */.venv/bin/"$name" ]]; then
        rm -f "$target"
        ln -s "$source" "$target"
        printf 'Linked %s (it named a checkout that is no longer there)\n' "$target"
    elif [[ -e $target || -L $target ]]; then
        printf 'install.sh: %s already exists and is not a link to this checkout; left it unchanged.\n' \
            "$target" >&2
        kept=$((kept + 1))
    else
        ln -s "$source" "$target"
        printf 'Linked %s\n' "$target"
    fi
done

printf '\n'
if ((kept)); then
    printf '%s\n' 'To use this checkout instead, remove the files named above and run this again' \
        '(uv tool uninstall gearfifth removes the ones that uv tool install made):'
    printf '  bash %q --link\n' "${here}scripts/install.sh"
    exit 1
fi
case ":$PATH:" in
*":$folder:"* | *":$folder/:"*)
    printf '%s\n' "This checkout's gearfifth is linked. Run it from any folder:" '  gearfifth --version'
    ;;
*)
    printf '%s\n' \
        "$folder is not on your PATH. Add this line to your shell's startup file" \
        '(for example ~/.zshrc or ~/.bashrc), then open a new terminal:' \
        '  export PATH="$HOME/.local/bin:$PATH"' \
        'Until then, run it as:'
    printf '  %q --version\n' "$folder/gearfifth"
    ;;
esac
