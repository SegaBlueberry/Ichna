#!/bin/sh
# Link the Ichna entry points from this checkout into a user bin directory.
# No archive, config or private data is read or written.
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
bin=${ICHNA_BIN_DIR:-${XDG_BIN_HOME:-"$HOME/.local/bin"}}
mkdir -p "$bin"

for name in ichna; do
    source="$root/$name"
    target="$bin/$name"
    if [ ! -f "$source" ]; then
        echo "install.sh: missing $source" >&2
        exit 1
    fi
    chmod 0755 "$source"
    if [ -e "$target" ] && [ ! -L "$target" ]; then
        echo "install.sh: refusing to overwrite non-symlink $target" >&2
        exit 1
    fi
    ln -sfn "$source" "$target"
    echo "linked $target -> $source"
done

printf '%s\n' "Installed Ichna. Configuration path:" \
    "  ${XDG_CONFIG_HOME:-$HOME/.config}/ichna/ichna.toml"
