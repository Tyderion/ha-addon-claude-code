#!/usr/bin/env bash
# shellcheck shell=bash
# ==============================================================================
# Test for usr/local/bin/claude-autostart
#
# Runs the script against a stub `claude` that prints its argv, and checks that
# outside tmux (an SSH login with share_sessions off) it starts no Claude and
# returns success so the shell carries on, and that inside tmux it starts one.
#
# Run: bash ssh/tests/claude-autostart.test.sh
# ==============================================================================
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly HERE
readonly SCRIPT="${HERE}/../rootfs/usr/local/bin/claude-autostart"

WORK=$(mktemp -d)
readonly WORK
trap 'rm -rf "${WORK}"' EXIT

mkdir "${WORK}/bin"
printf '#!/usr/bin/env bash\necho "STUB CLAUDE [$*]"\n' > "${WORK}/bin/claude"
chmod +x "${WORK}/bin/claude"
export PATH="${WORK}/bin:${PATH}"
export CLAUDE_ADDON_ENV="${WORK}/addon.env"

failures=0
total=0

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

# reject LABEL HAYSTACK NEEDLE
reject() {
    total=$((total + 1))
    if [[ $2 != *"$3"* ]]; then
        printf 'ok    %s\n' "$1"
    else
        printf 'FAIL  %s\n      unwanted: %s\n      got:      %s\n' "$1" "$3" "$2"
        failures=$((failures + 1))
    fi
}

out=$(env -u TMUX bash "${SCRIPT}" 2>&1)
expect "outside tmux exits 0" "status=$?" "status=0"
reject "outside tmux starts no Claude" "${out}" "STUB CLAUDE"
expect "outside tmux says how to get Claude" "${out}" "tmux new -A -s homeassistant"

out=$(TMUX=/tmp/fake,1,0 bash "${SCRIPT}" 2>&1)
expect "inside tmux starts Claude" "${out}" "STUB CLAUDE []"

printf '\n%d/%d passed\n' $((total - failures)) "${total}"
((failures == 0))
