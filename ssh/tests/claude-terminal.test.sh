#!/usr/bin/env bash
# shellcheck shell=bash
# ==============================================================================
# Test for usr/local/bin/claude-terminal (the /terminal skill)
#
# Runs the script against a private tmux server on its own socket, as if from
# Claude's pane in window 1, and checks that it opens one "terminal" window
# whose shell has CLAUDE_RUNNING set and prints the keys, that a second run
# switches to that window instead of opening another, and that outside tmux it
# only explains why.
#
# Run: bash ssh/tests/claude-terminal.test.sh
# ==============================================================================
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly HERE
readonly SCRIPT="${HERE}/../rootfs/usr/local/bin/claude-terminal"

WORK=$(mktemp -d)
readonly WORK
readonly SOCK="${WORK}/tmux.sock"
trap 'tmux -S "${SOCK}" kill-server 2> /dev/null; rm -rf "${WORK}"' EXIT

failures=0
total=0

t() { tmux -S "${SOCK}" "$@"; }

# expect LABEL HAYSTACK NEEDLE
expect() {
    total=$((total + 1))
    if [[ $2 == *"$3"* ]]; then
        printf 'ok    %s\n' "$1"
    else
        printf 'FAIL  %s\n      wanted: %s\n      got:    %s\n' "$1" "$3" "$2"
        failures=$((failures + 1))
    fi
}

# capture_until WINDOW NEEDLE: the window's screen once NEEDLE shows, or after 5s
capture_until() {
    local screen i
    for ((i = 0; i < 50; i++)); do
        screen=$(t capture-pane -p -t "homeassistant:$1")
        [[ ${screen} == *"$2"* ]] && break
        sleep 0.1
    done
    printf '%s' "${screen}"
}

# A clean HOME keeps the developer's own rc files out of the login shell
export HOME="${WORK}"
t -f /dev/null new-session -d -s homeassistant -x 100 -y 30 /bin/bash
t set-option -g base-index 1
t set-option -g default-shell /bin/bash
t move-window -s homeassistant:0 -t homeassistant:1
claude_pane=$(t display-message -p -t homeassistant:1 '#{pane_id}')

as_claude() {
    TMUX="${SOCK},0,0" TMUX_PANE="${claude_pane}" "${SCRIPT}"
}

out=$(env -u TMUX -u TMUX_PANE "${SCRIPT}")
expect "outside tmux: explains instead" "${out}" "not running inside tmux"
expect "outside tmux: opens nothing" "$(t list-windows | wc -l)" "1"

out=$(as_claude)
expect "first run: opens window 2" "${out}" "Opened a shell in window 2"
expect "first run: prints the keys" "${out}" "Ctrl-b 1    go to Claude"
expect "first run: names the window" \
    "$(t list-windows -F '#{window_index}:#{window_name}')" "2:terminal"
expect "first run: switches to it" \
    "$(t display-message -p -t homeassistant '#{window_index}')" "2"

screen=$(capture_until 2 "Claude keeps running in window 1")
expect "new shell: prints the keys" "${screen}" \
    "This shell is tmux window 2. Claude keeps running in window 1."

t send-keys -t homeassistant:2 \
    'echo "RUNNING=${CLAUDE_RUNNING-unset} WINDOW=${CLAUDE_WINDOW-unset}"' Enter
screen=$(capture_until 2 "RUNNING=1")
expect "new shell: CLAUDE_RUNNING set, CLAUDE_WINDOW gone" "${screen}" \
    "RUNNING=1 WINDOW=unset"

t select-window -t homeassistant:1
out=$(as_claude)
expect "second run: reuses window 2" "${out}" \
    "Switched to the shell already open in window 2"
expect "second run: opens no third window" "$(t list-windows | wc -l)" "2"
expect "second run: switches to it" \
    "$(t display-message -p -t homeassistant '#{window_index}')" "2"

t send-keys -t homeassistant:2 'exit' Enter
for ((i = 0; i < 50; i++)); do
    [[ $(t list-windows | wc -l) == 1 ]] && break
    sleep 0.1
done
expect "exit: back in Claude's window" \
    "$(t display-message -p -t homeassistant '#{window_index}')" "1"

echo
echo "${total} checks, ${failures} failed"
((failures == 0))
