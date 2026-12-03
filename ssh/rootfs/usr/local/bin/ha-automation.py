#!/usr/bin/env python3
"""ha-automation — Read, create, move, apply and delete automations in the YAML file that holds them.

Usage:
  ha-automation files
  ha-automation get <id|entity_id>
  ha-automation create <file.yaml> --to <path>
  ha-automation update <id>
  ha-automation delete <id>
  ha-automation move <id|entity_id> --to <path>

All commands accept --format yaml|json (default: yaml); `get` prints the
entry's own lines unless --format json is given.

Home Assistant's config API rewrites a whole automation file and drops every
comment in it. This tool finds each entry's lines with a YAML parse that
builds no values (so `!secret`, `!include` and anchors need no special
handling) and edits those lines of the original text: every line outside the
entry stays byte for byte as it was. The engine is shared with ha-script
(ha_entries.py).

files    lists every automation source Home Assistant reads: the `automation`
         keys of configuration.yaml with `!include`, `!include_dir_merge_list`
         and `!include_dir_list`, their files, the entry count of each, and
         what Home Assistant silently ignores (non-list files, `.yml`, dot
         files, entries without an id, duplicate ids, `_named` tags, packages).
get      prints one entry's lines as they stand, with its file and line range
         in a first comment line, and names anchors it uses from other entries.
create   adds the automations of a file (one mapping, or a list) after the last
         entry of --to, a file Home Assistant reads automations from, or a new
         `*.yaml` file under a `!include_dir_merge_list` directory. The input's
         comments and blank lines come along.
update   applies an entry you edited in place (with the Edit tool): it checks
         and reloads the entry as it now stands, and takes no file.
delete   removes the entry, reloads its id, and only once the entity is gone
         removes its entity registry entry too.
move     takes an entry, comments included, to another file create could write
         to, keeping its id so entity_id, area and labels survive.

A write parses the whole resulting file, validates every new entry with Home
Assistant (`validate_config`; secrets and other tagged values are replaced by
placeholders and never read), writes atomically, reloads only those
automations, and checks the entities. A failed check puts the original text
back and exits 1. The config directory is /homeassistant, or $HA_CONFIG_DIR.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import ha_entries as ents  # noqa: E402

SINGULAR = {"trigger": "triggers", "condition": "conditions", "action": "actions"}


class AutomationKind(ents.ListKind):
    domain = "automation"
    tool = "ha-automation"
    noun = "automation"
    plural = "automations"
    merge_tag = "!include_dir_merge_list"
    single_tag = "!include_dir_list"
    bad_tags = ("!include_dir_named", "!include_dir_merge_named")
    bad_yields = "a dict"
    example_dir = "automations/"

    def resolve(self, ident):
        if not ident.startswith("automation."):
            return ident
        for r in ents.registry():
            if r.get("entity_id") == ident and r.get("platform") == "automation":
                return str(r.get("unique_id"))
        raise RuntimeError(f"no automation registered as {ident}")

    def check(self, entry, data):
        if entry.id is None or data.get("id") is None:
            raise RuntimeError("the entry needs an id (a plain scalar)")
        ents.check_mode(data)
        payload = {}
        for singular, plural in SINGULAR.items():
            for key in (plural, singular):
                if key in data:
                    value = data[key]
                    if isinstance(value, str):
                        break  # a tagged value: nothing to validate
                    payload[plural] = value if isinstance(value, list) else [value]
                    break
        return payload


def main():
    ents.run(AutomationKind())


if __name__ == "__main__":
    main()
