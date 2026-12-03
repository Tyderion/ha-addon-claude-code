---
name: EditAutomation
description:
  Edit automations in whichever YAML file holds them, through ha-automation,
  keeping every other line and comment intact. USE WHEN creating one or
  several, changing, renaming (its alias:), moving or deleting an automation,
  including a "when X happens, do Y" request that never says "automation";
  showing an automation's YAML, finding which file holds it, or why a file of
  automations isn't loaded; splitting automations into their own files or
  folder; and applying or reloading an automation after its YAML was edited
  (ha-automation update reloads only that one; not ReloadConfig, which
  restarts every running automation), e.g. "add an automation that...",
  "change the delay in the porch automation", "delete the test automation",
  "move this automation to its own file", "where is the porch automation
  defined". NOT FOR why an automation did or didn't run (DebugAutomation),
  pausing one (CallService), changing its entity_id, area or labels
  (UpdateEntity), scripts (EditScript), or scenes and dashboards.
---

# EditAutomation

Use `ha-automation`. It finds each automation's lines with a YAML parse and edits only those lines of the original text, so comments, layout and `!secret` tags everywhere else in the file stay byte for byte as they were. Home Assistant's own editor does the opposite: saving or deleting any automation in `automations.yaml` from the UI rewrites the whole file and drops every comment in it.

`ha-automation` is on `PATH`: call it by bare name (a path form such as `./ha-automation` is rewritten to it anyway). If a call errors, fix the call rather than writing an ad-hoc `ha_lib` script or `curl`.

A hook blocks shell writes to automation files (redirects, `sed -i`, scripts) and the Write tool on them. New entries go through `create` (the input file in `/tmp`), changes through the Edit tool followed by `update`, and moves through `move`.

## Commands

```bash
ha-automation files                           # every automation source: file, include, entry count, warnings
ha-automation get <id|entity_id>              # the entry's lines, with file and line range
ha-automation create <file.yaml> --to <path>  # add one or several automations
ha-automation update <id|entity_id>           # apply an entry you edited in place
ha-automation move <id|entity_id> --to <path> # move an entry, comments included, to another file
ha-automation delete <id|entity_id>           # remove the entry, then its registry entry; asks the user
```

All take `--format yaml|json`; `get` prints the entry's own lines unless `--format json`. `get`, `update`, `move` and `delete` take the automation's `id:` value or its entity_id (`automation.…`); an entity_id is looked up in the entity registry, so prefer the `id:`. Never assume an automation lives in `automations.yaml`: `files` follows `configuration.yaml` to every source and warns about what Home Assistant silently ignores, and `get` prints the entry's `file:first-last` range in its first line.

## Workflow: change an automation

1. `ha-automation get <id>` for the file and line range.
2. Edit the entry in that file with the Edit tool. It changes only the text it names, and the YAML hook parse-checks it. Leave its `id:` as it is (see Gotchas to change one).
3. `ha-automation update <id>` validates the entry as it now stands, reloads just that automation and checks its entity. It takes no file. If a check fails it reports the error and leaves the file as you edited it; fix the entry and run `update` again. If the edit broke the file's YAML or removed an anchor another entry uses, `update` and `get` fail with "no automation with id ... in any source" and the real cause follows after the semicolon ("<file> does not parse: ..."): the id is fine, fix the file.
4. If you edited an anchor (`&name`) that other entries of the file use, `update` also validates and reloads each of those entries and lists them as `also_reloaded`; a failure in one of them is reported like a failure in the edited entry. `get` on the defining entry shows them as "defines anchors used by: ...".
5. Read `orphaned` in the output; the key is there only when something is orphaned. It lists automations that are still loaded but no longer in any file, usually because an `id:` was changed in place. Tell the user; never reload or remove them on your own. If `note` says "orphan check skipped" (packages are configured) or "orphan check failed", the check did not run, so say that instead of "none".

## Workflow: add automations

1. Decide the target file (rules below).
2. Write the automations to a file under `/tmp/` with a `.yaml` suffix: one mapping, or a list of one or several. Comments and blank lines in the input come along as written: a comment block at the top separated by a blank line is a header (it lands at the top of a new file, or after the last entry with one blank line before it), a comment directly above an entry stays above it, and comments between entries stay between them. Anchors defined in one entry can be used by another entry of the same input.
3. `ha-automation create /tmp/new.yaml --to <path>`. It adds the entries after the file's last entry, assigns a distinct id to each entry without one, validates every entry, writes, reloads only those ids and prints the new ids and entity_ids. With one entry the output is `id`, `entity_id`, `file`, `first_line`, `last_line`; with several it is `file` and `created: [{id, entity_id, first_line, last_line}, ...]`. A check that fails before the write (parse, duplicate id, missing secret, Home Assistant's validation) exits 1 naming the entry and writes nothing, however many entries the input has. A failed reload or entity check after the write puts the original file back (or removes the new file), reloads the ids again, drops the registry rows the create itself made, and exits 1 with "restored the original".

## Workflow: delete an automation

`ha-automation delete <id>` asks the user first. It removes the entry, reloads its id, and only once the entity is gone removes the entity registry entry, so the entity_id, area and labels survive a failed delete.

## Workflow: move an automation to another file

`ha-automation move <id> --to <path>` takes the entry's lines, the comments directly above it included, out of its file and into `<path>`, keeping its `id` so the entity_id, area and labels survive. The target follows the rules in Where a new automation goes, and the entry is re-indented to the target file's style. It validates both resulting files before writing either, writes the target first and the source second, reloads the id once and checks the entity; any failure puts both files back. The output has `file` (the target), `moved_from`, the new line range, and a `note` when the source file has no entries left: it stays in place, possibly holding only comments, which Home Assistant reads as empty.

`move` refuses the same file, a read-only source, and an entry that uses anchors defined in another entry or whose anchors another entry uses (it names them): inline the anchor in the entries first. Never `delete` plus `create` to move an entry: that loses the entity_id, area and labels.

## Where a new automation goes

- A new automation goes into a file under a `!include_dir_merge_list` directory if `configuration.yaml` has one (`files` shows them), never into `automations.yaml`, where a UI save wipes comments.
- With no such directory include: ask the user whether to add one, since it edits `configuration.yaml`, and wait for the answer. The line is `automation split: !include_dir_merge_list automations/` (`split` is only a label; use another if the user prefers), plus the directory itself. If the user declines, use an existing non-UI automation file if there is one, else `automations.yaml`, and say that comments there don't survive a UI save.
- Every file in such a directory is a YAML **list**, named `*.yaml`, with no leading `.`. Home Assistant silently ignores anything else there: a file holding one automation as a mapping, a `.yml` file, a dot-file. `ha-automation files` reports any that break this.
- Never add a new top-level `automation <label>:` key when a directory include exists.
- Ids stay stable and unique across all files; a hand-maintained automation gets a descriptive slug id (`porch_light_at_dusk`). Ids are always written quoted.

`create --to` and `move --to` accept only a file that is already a writable source or a new `*.yaml` path inside a `!include_dir_merge_list` directory. Anything else is refused with the reason.

## Gotchas

- **Anchors cross entries.** A file can define `&name` in one automation and use `*name` in others. `get` names the anchors an entry uses from elsewhere, because the entry alone does not parse. `delete` and `move` refuse an entry whose anchors others still use, naming them; for an edit that removes one, see step 3 of the change workflow.
- **Never change an `id:` in place.** If an id must change, ask the user first, then `delete` the old id and `create` with the new one, and say that the entity_id, area and labels are lost.
- **`!secret`, `!env_var`, `!input` and `!include` stay tags in the file.** For validation they become placeholders, and secret values are never read or printed. A `!secret` name missing from `secrets.yaml` is refused; `ha-secrets keys` lists the names (ManageSecrets).
- **A comment belongs to an entry only when it sits directly above its `- id:` with no blank line between.** A comment block at the top of a file followed by a blank line is the file header: `get` doesn't print it, `delete` never removes it and `move` leaves it in the source.
- **Reload is per automation.** Never run `ha-reload` or `automation.reload` without an id to apply a change; that restarts every running automation. `ha-automation` already reloaded the one you changed.
- `!include_dir_list` directories, automations written inline in `configuration.yaml`, and an `!include` file that is a single mapping or a `[...]` flow list can be read with `get` and, after an Edit-tool change, applied with `update`, but not created in, deleted from or moved by this tool; `files` shows them as `writable: false`. Packages are not read; `files` warns when `homeassistant: packages:` exists.
- Both `trigger:` and `triggers:` (likewise `condition(s)`, `action(s)`) are valid in an entry; `update` validates either.
- The tool's output ends with a hint to run `ha core check`. Skip it after an ordinary change, since the entry was already validated and the check is slow; run it when the edit touched `configuration.yaml` or the user asks.
