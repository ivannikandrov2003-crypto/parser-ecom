#!/usr/bin/env bash
# Input: validated socks5://IPv4:port lines. Output: working URLs, fastest first.
set -euo pipefail
export LC_ALL=C
umask 077
tmp=$(mktemp -d)
trap 'rm -r -- "$tmp"' EXIT
export tmp

check_one() {
    local proxy=$1 addr=${1#socks5://} result
    [[ $proxy =~ ^socks5://[0-9.]+:[0-9]+$ ]] || return 0
    # A valid TLS connection to Telegram with a fake token must return JSON 401.
    result=$(curl -q -s --proto '=https' --noproxy '' --proxy "socks5h://$addr" \
        --connect-timeout 12 --max-time 12 --max-filesize 16384 --data '' \
        -o "$tmp/$addr" -w '%{http_code} %{time_total}' \
        'https://api.telegram.org/bot123:invalid/getMe') || return 0
    if [[ ${result%% *} == 401 ]] &&
       grep -Eq '"error_code"[[:space:]]*:[[:space:]]*401' "$tmp/$addr" &&
       grep -Eq '"ok"[[:space:]]*:[[:space:]]*false' "$tmp/$addr"; then
        printf '%s %s\n' "${result##* }" "$proxy"
    fi
}
export -f check_one
xargs -P 8 -n 1 bash -c 'check_one "$1"' _ | sort -n | cut -d ' ' -f 2
