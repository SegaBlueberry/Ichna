#!/usr/bin/env zsh
# Launch only the fixed recall helper, optionally loading the existing private
# gateway environment into this child. No credentials or queries are printed.
# This file is invoked with zsh -f; it does not read interactive shell startup.
set -eu

if [[ ! -v OPENAI_API_KEY ]] || [[ -z "$OPENAI_API_KEY" ]]; then
    config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
    if [[ -n "${ICHNA_ENV_FILE:-}" ]]; then
        env_file="$ICHNA_ENV_FILE"
    elif [[ -f "$config_home/ichna/env.zsh" ]]; then
        env_file="$config_home/ichna/env.zsh"
    else
        env_file="$config_home/litellm/env.zsh"
    fi
    if [[ -f "$env_file" && ! -L "$env_file" ]]; then
        # This is trusted, user-owned shell configuration, not a data parser.
        # Suppress accidental output from private configuration on both streams.
        source "$env_file" >/dev/null 2>&1 || {
            print -u2 -- 'Recall gateway environment unavailable.'
            exit 1
        }
    fi
fi

exec python3 -B "${0:A:h}/recall.py" "$@"
