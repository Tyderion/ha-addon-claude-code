#!/usr/bin/env python3
"""ha-script — Read, create, move, apply and delete scripts in the YAML file that holds them.

Usage:
  ha-script files
  ha-script get <object_id|entity_id>
  ha-script create <file.yaml> --to <path>
  ha-script update <object_id|entity_id>
  ha-script delete <object_id|entity_id>
  ha-script move <object_id|entity_id> --to <path>

All commands accept --format yaml|json (default: yaml); `get` prints the
entry's own lines unless --format json is given.

Home Assistant's config API rewrites a whole scripts file and drops every
comment in it. This tool finds each script's lines with a YAML parse that
builds no values (so `!secret`, `!include` and anchors need no special
handling) and edits those lines of the original text: every line outside the
script stays byte for byte as it was. The engine is shared with ha-automation
(ha_entries.py).

A script is the value of its object_id key: `my_script:` with `alias:`,
`sequence:` and the rest below it.

files    lists every script source Home Assistant reads: the `script` keys of
         configuration.yaml with `!include`, `!include_dir_merge_named` and
         `!include_dir_named`, their files, the entry count of each, and what
         Home Assistant silently ignores (files that are no mapping, `.yml`,
         dot files, duplicate object_ids, `_list` tags, packages) or this tool
         cannot address (a key whose value is a tag, an alias or a merge key).
get      prints one script's lines as they stand, with its file and line range
         in a first comment line, and names anchors it uses from other scripts.
create   adds the scripts of a file (a mapping of object_id to script, one or
         more) after the last key of --to, a file Home Assistant reads scripts
         from, or a new `*.yaml` file under a `!include_dir_merge_named`
         directory. The input's comments and blank lines come along.
update   applies a script you edited in place (with the Edit tool): it checks
         and reloads the script as it now stands, and takes no file.
delete   removes the script, reloads, and only once the entity is gone removes
         its entity registry entry too.
move     takes a script, comments included, to another file create could write
         to, keeping its object_id so entity_id, area and labels survive.

`!include_dir_named` directories (one script per file, named after the file)
and scripts written inline in configuration.yaml can be read and updated but
not created in, deleted from or moved out of.

A write parses the whole resulting file, validates every new script (object_id
rules, `mode`, `sequence`, secrets, then Home Assistant's `validate_config` on
the sequence; secrets and other tagged values are replaced by placeholders and
never read), writes atomically, reloads with `script.reload` (which re-creates
only scripts whose config changed, but reads the whole configuration), and
checks the entities. A failed check puts the original text back and exits 1.
The config directory is /homeassistant, or $HA_CONFIG_DIR.
"""

import os
import re
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import ha_entries as ents  # noqa: E402

RESERVED = ("reload", "turn_on", "turn_off", "toggle")


def slug_problem(ident):
    """Why `ident` is no slug (Home Assistant's rule: slugify(x) == x), or None."""
    if re.fullmatch(r"[a-z0-9]+(_[a-z0-9]+)*", ident):
        return None
    suggestion = re.sub(r"[^a-z0-9]+", "_", ident.lower()).strip("_") or "my_script"
    return (
        f"{ident!r} is not a valid object_id: only lower case letters, digits and "
        f"single underscores, none at either end (try {suggestion})"
    )


def value_of(mapping, name):
    for k, v in mapping.value:
        if isinstance(k, yaml.ScalarNode) and k.value == name:
            return v
    return None


class ScriptKind(ents.MapKind):
    domain = "script"
    tool = "ha-script"
    noun = "script"
    plural = "scripts"
    id_word = "object_id"
    merge_tag = "!include_dir_merge_named"
    single_tag = "!include_dir_named"
    bad_tags = ("!include_dir_list", "!include_dir_merge_list")
    bad_yields = "a list"
    example_dir = "scripts/"
    per_id_reload = False  # script.reload reloads the lot, changed scripts only

    def resolve(self, ident):
        if not ident.startswith("script."):
            return ident
        try:
            for r in ents.registry():
                if r.get("entity_id") == ident and r.get("platform") == "script":
                    return str(r.get("unique_id"))
        except (RuntimeError, OSError, SystemExit):
            pass
        return ident[len("script.") :]

    def reload_command(self, ident):
        return {"type": "call_service", "domain": "script", "service": "reload"}

    def check_ident(self, ident):
        problem = slug_problem(ident)
        if problem:
            raise RuntimeError(problem)
        if ident in RESERVED:
            raise RuntimeError(
                f"object_id {ident} is reserved (script.{ident} is a service)"
            )

    def input_error(self, root):
        for k, v in root.value:
            name = k.value if isinstance(k, yaml.ScalarNode) else None
            body = (name == "sequence" and not isinstance(v, yaml.MappingNode)) or (
                name == "use_blueprint"
                and isinstance(v, yaml.MappingNode)
                and value_of(v, "path") is not None
                and value_of(v, "sequence") is None
            )
            if body:
                raise RuntimeError(
                    "the input is a script body, not a mapping of object_id to "
                    "script: put it under its object_id (`my_script:` with the "
                    "body indented below it)"
                )

    def check(self, entry, data):
        self.check_ident(entry.id)
        ents.check_mode(data)
        if "sequence" not in data:
            if "use_blueprint" in data:
                return {}
            raise RuntimeError(
                "the script needs a `sequence:` (or `use_blueprint:` instead)"
            )
        node = value_of(entry.node, "sequence")
        if (
            isinstance(node, yaml.ScalarNode)
            and node.tag.startswith("tag:yaml")
            and node.tag != "tag:yaml.org,2002:null"
        ):
            raise RuntimeError("`sequence:` must be a list of actions")
        value = data["sequence"]
        if isinstance(value, str):
            return {}  # a tagged value: nothing to validate
        if value is None:
            value = []
        return {"actions": value if isinstance(value, list) else [value]}


def main():
    ents.run(ScriptKind())


if __name__ == "__main__":
    main()
