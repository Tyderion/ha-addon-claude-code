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

# expect LABEL CONDITION...
expect() {
    local label=$1
    shift
    total=$((total + 1))
    if "$@"; then
        printf 'ok    %s\n' "${label}"
    else
        printf 'FAIL  %s\n      output: %s\n' "${label}" "${out}"
        failures=$((failures + 1))
    fi
}

out=$(env -u TMUX -u TMUX_PANE bash "${SCRIPT}" 2>&1)
status=$?
expect "outside tmux exits 0" test "${status}" -eq 0
expect "outside tmux starts no Claude" test "${out}" = "${out/STUB CLAUDE/}"
expect "outside tmux says how to get Claude" test "${out}" != "${out/tmux attach -t homeassistant/}"

out=$(TMUX=/tmp/fake,1,0 TMUX_PANE=%1 bash "${SCRIPT}" 2>&1)
expect "inside tmux starts Claude" test "${out}" = "STUB CLAUDE []"

printf '\n%d/%d passed\n' $((total - failures)) "${total}"
((failures == 0))
