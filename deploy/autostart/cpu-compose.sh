#!/bin/sh
# docker compose for the CPU stack, with the files its settings need. The boot
# unit (smart-gateway-cpu.service) starts the stack through it; arguments go
# to `docker compose` unchanged, for example `-p app-assignment-1 up -d`.
#
# With APP_PROVIDER_MODE=real in env/.env, it adds compose.real.yml and passes
# the vLLM key in from VLLM_API_KEY_FILE (~/.vllm_api_key by default), as the
# README's "Real Qwen in Compose" command does by hand. Without that file it
# stops with an error rather than start the mocks: a reboot should never
# quietly put testers back on the mocks. With any other mode, or no env/.env,
# it runs compose.yml alone.
#
# Run from the checkout. It never prints the key.
set -eu

env_file=env/.env
key_file=${VLLM_API_KEY_FILE:-$HOME/.vllm_api_key}

# One setting from env/.env, read the way Compose reads it (the same reader as
# gpu-preflight.sh): the last `KEY=value` line wins, with CRLF endings, a
# leading `export`, spaces around the value, matching single or double quotes,
# and a ` #` comment after an unquoted value all allowed.
setting() {
    [ -f "$env_file" ] || return 0
    tr -d '\r' <"$env_file" | sed -n \
        -e "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$1[[:space:]]*=[[:space:]]*//p" \
        | tail -n 1 | sed \
        -e "s/^\"\(.*\)\"[[:space:]]*\(#.*\)\{0,1\}$/\1/;t" \
        -e "s/^'\(.*\)'[[:space:]]*\(#.*\)\{0,1\}$/\1/;t" \
        -e 's/[[:space:]]\{1,\}#.*$//' -e 's/[[:space:]]*$//'
}

mode=$(setting APP_PROVIDER_MODE)
if [ "$mode" = real ]; then
    if [ ! -s "$key_file" ]; then
        echo "APP_PROVIDER_MODE=real in $env_file, but the vLLM key file" \
            "$key_file is missing or empty. Copy the key there (README, GPU" \
            "host), or set APP_PROVIDER_MODE=mock." >&2
        exit 1
    fi
    APP_VLLM_API_KEY=$(cat "$key_file")
    export APP_VLLM_API_KEY
    exec docker compose -f compose.yml -f compose.real.yml "$@"
fi
exec docker compose -f compose.yml "$@"
