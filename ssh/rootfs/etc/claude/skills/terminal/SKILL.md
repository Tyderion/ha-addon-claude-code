---
name: terminal
description: Opens a plain shell in a second tmux window next to Claude Code, or
  switches to the one already open, and shows how to switch between the two.
disable-model-invocation: true
# For the ! injection below; the body forbids running it a second time
allowed-tools: Bash(claude-terminal)
---

# terminal

`claude-terminal` already ran when this skill loaded. Its output:

!`claude-terminal`

Repeat that output to the user word for word and add nothing. If it
contains the indented key lines, put those lines in a code block. Do not
run `claude-terminal` or any `tmux` command yourself.
