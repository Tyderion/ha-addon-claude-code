---
name: EditScript
description:
  Edit scripts in whichever YAML file holds them, through ha-script, keeping
  every other line and comment intact. USE WHEN creating one or several,
  changing, renaming (its alias:), moving or deleting a script, including a
  "make a routine that does X when I run it" request that never says
  "script"; showing a script's YAML, finding which file holds it, or why a
  file of scripts isn't loaded; splitting scripts into their own files or
  folder; and applying or reloading a script after its YAML was edited
  (ha-script update reloads and checks it; not ReloadConfig), e.g. "add a
  script that...", "change the delay in the wake_up script", "delete the
  test script", "move this script to its own file", "where is the wake_up
  script defined". NOT FOR running a script (CallService), why a script run
  failed (DebugAutomation), changing its entity_id, area or labels
  (UpdateEntity), automations (EditAutomation), or scenes and dashboards.
---

# EditScript

Use `ha-script`. It finds each script's lines with a YAML parse and edits only those lines of the original text, so comments, layout and `!secret` tags everywhere else in the file stay byte for byte as they were. Home Assistant's own editor does the opposite: saving or deleting any script from the UI rewrites the whole of `scripts.yaml` and drops every comment in it.

`ha-script` is on `PATH`: call it by bare name (a path form such as `./ha-script` is rewritten to it anyway). If a call errors, fix the call rather than writing an ad-hoc `ha_lib` script or `curl`.

A hook blocks shell writes to script files (redirects, `sed -i`, scripts) and the Write tool on them. New scripts go through `create` (the input file in `/tmp`), changes through the Edit tool followed by `update`, and moves through `move`.

A script is the value of its object_id key: `wake_up:` with `alias:`, `sequence:` and the rest indented below it. Its entity is `script.<object_id>` unless the entity_id was renamed. Running one is CallService; this skill only edits the definition.

## Commands

```bash
ha-script files                           # every script source: file, include, entry count, warnings
ha-script get <object_id|entity_id>       # the script's lines, with file and line range
ha-script create <file.yaml> --to <path>  # add one or several scripts
ha-script update <object_id|entity_id>    # apply a script you edited in place
ha-script move <object_id|entity_id> --to <path>  # move a script, comments included, to another file
ha-script delete <object_id|entity_id>    # remove the script, then its registry entry; asks the user
```

All take `--format yaml|json`; `get` prints the script's own lines unless `--format json`. `get`, `update`, `move` and `delete` take the object_id or the entity_id (`script.…`); an entity_id is looked up in the entity registry and, when it has no row there, taken as `script.` plus the object_id. Never assume a script lives in `scripts.yaml`: `files` follows `configuration.yaml` to every source and warns about what Home Assistant silently ignores, and `get` prints the script's `file:first-last` range in its first line.

## Workflow: change a script

1. `ha-script get <object_id>` for the file and line range.
2. Edit the script in that file with the Edit tool. It changes only the text it names, and the YAML hook parse-checks it. Leave its key as it is (see Gotchas to change one).
3. `ha-script update <object_id>` validates the script as it now stands (`mode`, `sequence`, secrets, then Home Assistant's own check of the sequence), reloads and checks its entity. It takes no file. If a check fails it reports the error and leaves the file as you edited it; fix the script and run `update` again. If the edit broke the file's YAML or removed an anchor another script uses, `update` and `get` fail with "no script with object_id ... in any source" and the real cause follows after the semicolon ("<file> does not parse: ..."): the object_id is fine, fix the file.
4. If you edited an anchor (`&name`) that other scripts of the file use, `update` also validates those scripts and lists them as `also_reloaded`; a failure in one of them is reported like a failure in the edited script. `get` on the defining script shows them as "defines anchors used by: ...".
5. Read `orphaned` in the output; the key is there only when something is orphaned. It lists scripts that are still loaded but no longer in any file. Tell the user; never reload or remove them on your own. If `note` says "orphan check skipped" (packages are configured) or "orphan check failed", the check did not run, so say that instead of "none".

`script.reload` re-creates only the scripts whose config changed, so other running scripts keep running; the edited one is re-created, which ends a run in progress. It reads the whole configuration, though: a broken file anywhere fails the reload.

## Workflow: add scripts

1. Decide the target file (rules below).
2. Write the scripts to a file under `/tmp/` with a `.yaml` suffix: a mapping of object_id to script, one entry or several. A bare script body (`alias:` and `sequence:` at the top level) is refused: put it under its object_id. Comments and blank lines in the input come along as written: a comment block at the top separated by a blank line is a header (it lands at the top of a new file, or after the last script with one blank line before it), a comment directly above a script stays above it, and comments between scripts stay between them. Anchors defined in one script can be used by another script of the same input.
3. `ha-script create /tmp/new.yaml --to <path>`. It adds the scripts after the file's last key, validates every one, writes, reloads once and prints the new object_ids and entity_ids. With one script the output is `id`, `entity_id`, `file`, `first_line`, `last_line`; with several it is `file` and `created: [{id, entity_id, first_line, last_line}, ...]`. A check that fails before the write (parse, object_id rules, duplicate, missing `sequence`, missing secret, Home Assistant's validation) exits 1 naming the script and writes nothing, however many the input has. A failed reload or entity check after the write puts the original file back (or removes the new file), reloads again, drops the registry rows the create itself made, and exits 1 with "restored the original". A script that loads as `unavailable` counts as failed: that is how Home Assistant shows an invalid one.

An object_id is lower case letters, digits and single underscores, none at either end (`wake_up`, `porch_off_2`), not `reload`, `turn_on`, `turn_off` or `toggle`, and unique across all files. `sequence:` is required, except for a script that has `use_blueprint:`. A key that YAML would read as a number is written quoted.

## Workflow: delete a script

`ha-script delete <object_id>` asks the user first. It removes the script, reloads, and only once the entity is gone removes the entity registry entry, so the entity_id, area and labels survive a failed delete.

## Workflow: move a script to another file

`ha-script move <object_id> --to <path>` takes the script's lines, the comments directly above it included, out of its file and into `<path>`, keeping its object_id so the entity_id, area and labels survive. The target follows the rules in Where a new script goes, and the script is re-indented to the target file's style. It validates both resulting files before writing either, writes the target first and the source second, reloads once and checks the entity; any failure puts both files back. The output has `file` (the target), `moved_from`, the new line range, and a `note` when the source file has no scripts left: it stays in place, possibly holding only comments, which Home Assistant reads as empty.

`move` refuses the same file, a read-only source, and a script that uses anchors defined in another script or whose anchors another script uses (it names them): inline the anchor in the scripts first. Never `delete` plus `create` to move a script: that loses the entity_id, area and labels.

## Where a new script goes

- A new script goes into a file under a `!include_dir_merge_named` directory if `configuration.yaml` has one (`files` shows them), never into `scripts.yaml`, where a UI save wipes comments.
- With no such directory include: ask the user whether to add one, since it edits `configuration.yaml`, and wait for the answer. The line is `script split: !include_dir_merge_named scripts/` (`split` is only a label; use another if the user prefers), plus the directory itself. If the user declines, use an existing non-UI script file if there is one, else `scripts.yaml`, and say that comments there don't survive a UI save.
- Every file in such a directory is a YAML **mapping** of object_id to script, named `*.yaml`, with no leading `.`, found at any depth. Home Assistant silently ignores anything else there: a file whose top level is a list, a `.yml` file, a dot-file. `ha-script files` reports any that break this.
- Never add a new top-level `script <label>:` key when a directory include exists.

`create --to` and `move --to` accept only a file that is already a writable source or a new `*.yaml` path inside a `!include_dir_merge_named` directory. Anything else is refused with the reason.

## Gotchas

- **Anchors cross scripts.** A file can define `&name` in one script and use `*name` in others. `get` names the anchors a script uses from elsewhere, because the script alone does not parse. `delete` and `move` refuse a script whose anchors others still use, naming them; for an edit that removes one, see step 3 of the change workflow.
- **Never rename a key in place.** If an object_id must change, ask the user first, then `delete` the old one and `create` the new one, and say that the entity_id, area and labels are lost. Whatever calls `script.<old>` (automations, dashboards; `ha-entities refs`, FindReferences) must be updated too.
- **`!secret`, `!env_var`, `!input` and `!include` stay tags in the file.** For validation they become placeholders, and secret values are never read or printed. A `!secret` name missing from `secrets.yaml` is refused; `ha-secrets keys` lists the names (ManageSecrets). A `sequence:` that is itself a tag is not sent to Home Assistant for validation.
- **A comment belongs to a script only when it sits directly above its key with no blank line between.** A comment block at the top of a file followed by a blank line is the file header: `get` doesn't print it, `delete` never removes it and `move` leaves it in the source.
- **A key whose value is not a mapping is not a script this tool can address:** `foo: !include x.yaml`, an alias (`foo: *base`) and a merge key (`<<: *base`). `files` warns about each; the tool never edits it, and the scripts around it are edited without touching it.
- `!include_dir_named` directories (each file is one script, named after the file) and scripts written inline in `configuration.yaml` can be read with `get` and, after an Edit-tool change, applied with `update`, but not created in, deleted from or moved by this tool; `files` shows them as `writable: false`. `!include_dir_list` and `!include_dir_merge_list` under a script key give Home Assistant a list, which is not script config: `files` reports them as `invalid`. Packages are not read; `files` warns when `homeassistant: packages:` exists.
- The tool's output ends with a hint to run `ha core check`. Skip it after an ordinary change, since the script was already validated and the check is slow; run it when the edit touched `configuration.yaml` or the user asks.
