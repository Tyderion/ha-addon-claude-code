---
name: EditAutomation
description:
  Read, add, change and delete automations in the YAML file that holds them,
  through ha-automation, without losing the comments or layout of anything
  else in that file. USE WHEN creating, changing or deleting an automation
  ("add an automation that...", "change the delay in the porch automation",
  "delete the test automation", "move this automation to its own file");
  never a hand-written splice script, never a global reload. NOT FOR why an
  automation did or didn't run (DebugAutomation), pausing one
  (CallService), or scripts, scenes and dashboards.
---

# EditAutomation

Use `ha-automation`. It finds each automation's lines with a YAML parse and edits only those lines of the original text, so comments, layout and `!secret` tags everywhere else in the file stay byte for byte as they were. Home Assistant's own editor does the opposite: saving or deleting any automation in `automations.yaml` from the UI rewrites the whole file and drops every comment in it.

`ha-automation` is on `PATH`: call it by bare name (a path form such as `./ha-automation` is rewritten to it anyway). If a call errors, fix the call rather than writing a splice script, an ad-hoc `ha_lib` script or `curl`.

## Commands

```bash
ha-automation files                           # every automation source: file, include, entry count, warnings
ha-automation get <id|entity_id>              # the entry's lines, with file and line range
ha-automation create <file.yaml> --to <path>  # add one automation
ha-automation update <id>                     # apply an entry you edited in place
ha-automation delete <id>                     # remove the entry, then its registry entry; asks the user
```

All take `--format yaml|json`; `get` prints the entry's own lines unless `--format json`. `<id>` is the automation's `id:` value, not its entity_id; `get`, `update` and `delete` accept either.

## Workflow: find where an automation lives

`files` lists every source Home Assistant reads automations from, found by following `configuration.yaml`, so never assume the file is `automations.yaml`. It also warns about what Home Assistant silently ignores. `get <id>` prints the entry and its `file:first-last` line range in the first line.

## Workflow: change an automation

1. `ha-automation get <id>` for the file and line range.
2. Edit the entry in that file with the Edit tool. It is an exact splice, and the YAML hook parse-checks it.
3. `ha-automation update <id>` validates the entry as it now stands, reloads just that automation and checks its entity. It takes no file. If a check fails it reports the error and leaves the file as you edited it; fix the entry and run `update` again.
4. If you edited an anchor (`&name`) that other entries of the file use, `update` also validates and reloads each of those entries and lists them as `also_reloaded`. `get` on the defining entry shows them as "defines anchors used by: ...".
5. Read `orphaned` in the output. It lists automations that are still loaded but no longer in any file, usually because an `id:` was changed in place. Tell the user; never reload or remove them on your own.

## Workflow: add an automation

1. Decide the target file (rules below).
2. Write the automation to a file under `/tmp/` with a `.yaml` suffix, as one mapping or a one-item list.
3. `ha-automation create /tmp/new.yaml --to <path>`. It adds the entry after the file's last entry, assigns an id when the input has none, validates, writes, reloads only that id and prints the new id and entity_id. A failed check puts the original file back and exits 1 with "restored the original".

## Workflow: delete an automation

`ha-automation delete <id>` asks the user first. It removes the entry, reloads its id, and only once the entity is gone removes the entity registry entry, so the entity_id, area and labels survive a failed delete. Deleting is not moving: to move an automation to another file, move its text with the Edit tool and keep its `id`; `delete` plus `create` loses the registry data.

## Where a new automation goes

- A hand-maintained, commented or secret-using automation goes into a file under a `!include_dir_merge_list` directory if `configuration.yaml` has one, never into `automations.yaml`, because the UI wipes its comments. `files` shows the directories.
- With no such directory include: offer to add the one line and create the directory, asking first, since it edits `configuration.yaml`. The line is `automation split: !include_dir_merge_list automations/` (the label `split` is only a name; use another if the user prefers). Until the user agrees, use an existing non-UI automation file if there is one, else `automations.yaml`, and say that comments there don't survive a UI save.
- Every file in such a directory is a YAML **list**, named `*.yaml`, with no leading `.`. Home Assistant silently ignores anything else there: a file holding one automation as a mapping, a `.yml` file, a dot-file. `ha-automation files` reports any that break this.
- Never add a new top-level `automation <label>:` key when a directory include exists.
- Ids stay stable and unique across all files; a hand-maintained automation gets a descriptive slug id (`porch_light_at_dusk`). An `id` in the input is kept when it is unique; without one the tool assigns a number like the UI does. Ids are always written quoted.

`create --to` accepts only a file that is already a writable source or a new `*.yaml` path inside a `!include_dir_merge_list` directory. Anything else is refused with the reason.

## Gotchas

- **Anchors cross entries.** A file can define `&name` in one automation and use `*name` in others. `get` names the anchors an entry uses from elsewhere, because the entry alone does not parse. `delete` refuses to remove an entry whose anchors others still use, naming them; `update` reports the same when an edit removes one.
- **Never change an `id:` in place.** If an id must change, ask the user first, then `delete` the old id and `create` with the new one, and say that the entity_id, area and labels are lost.
- **Editing an anchor changes its users.** An entry that defines `&name` and the entries aliasing `*name` all run the new config after `update`; they are validated and reloaded with it, and a failure in one of them is reported like a failure in the edited entry.
- **`!secret`, `!env_var`, `!input` and `!include` stay tags in the file.** For validation they become placeholders, and secret values are never read or printed. A `!secret` name missing from `secrets.yaml` is refused; `ha-secrets keys` lists the names (ManageSecrets).
- **A comment belongs to an entry only when it sits directly above its `- id:` with no blank line between.** A comment block at the top of a file followed by a blank line is the file header: `get` doesn't print it and `delete` never removes it.
- **Reload is per automation.** Never run `ha-reload` or `automation.reload` without an id to apply a change; that restarts every running automation. `ha-automation` already reloaded the one you changed.
- `!include_dir_list` directories and automations written inline in `configuration.yaml` can be read with `get`, but not created in or deleted from by this tool. Packages are not read; `files` warns when `homeassistant: packages:` exists.
- Both `trigger:` and `triggers:` (likewise `condition(s)`, `action(s)`) are valid in an entry; `update` validates either.
- After a write the tool prints a hint to run `ha core check` for a full-config check; it never runs it, because it is slow.
