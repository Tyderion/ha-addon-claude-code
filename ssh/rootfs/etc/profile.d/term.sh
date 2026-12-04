# shellcheck shell=sh
# A login from a terminal whose type this image has no terminfo entry for
# (a newer emulator's own TERM) leaves zsh unable to move the cursor: typed
# characters show twice and backspace garbles the line. Fall back to a type
# every terminal emulates.
if [ -n "${TERM-}" ] && ! infocmp "${TERM}" > /dev/null 2>&1; then
    export TERM=xterm-256color
fi
