#!/usr/bin/env python3
"""Unit tests for ha-script.

Each test builds a small Home Assistant config tree in a temporary directory
and points the tool at it. The connection layer (ha_lib) is replaced by a fake
that reads that tree the way `script.reload` would: after a reload, a script
whose object_id is in some file has an entity, one whose key is gone has none.
Standard library plus PyYAML.

Run: python3 ssh/tests/test_ha_script.py
"""

import json
import os
import re
import unittest

import entryharness
import yaml

CONFIGURATION = """\
homeassistant:
  name: Test
script: !include scripts.yaml
script lab: !include scripts_lab.yaml
script split: !include_dir_merge_named scripts/
"""

UI_FILE = """\
'1789900000001':
  alias: Porch off
  sequence:
    - action: light.turn_off
      target:
        entity_id: light.porch
  mode: single
ui_slug:
  alias: Garage
  sequence: []
  description: ''
"""

HEADER = """\
# Header of the lab file.
# Second header line.

"""
LAB_FIRST = """\
# Comment above the first script
lab_first:
  alias: First
  sequence:
    - &notify
      action: persistent_notification.create
      data:
        message: hi
        token: !secret lab_hook

"""
LAB_SECOND = """\
# Comment above the second script
lab_second:
  alias: Second
  sequence:
    - *notify

"""
FLOATING = """\
# Floating comment, a blank line above the script

"""
LAB_THIRD = """\
lab_third:
  alias: Third
  sequence: []
"""
LAB_FILE = HEADER + LAB_FIRST + LAB_SECOND + FLOATING + LAB_THIRD

SPLIT_ONE = """\
split_one:
  alias: Split one
  sequence: []
"""
SECRETS = "lab_hook: SUPERSECRETVALUE\nother: 1\n"

NEW_SCRIPT = """\
new_one:
  alias: New one
  sequence:
    - action: persistent_notification.create
      data:
        message: hello
"""

MULTI = """\
# Header of the input.
# Second header line.

# Above the first.
multi_one:
  alias: One
  sequence:
    - &ping
      action: persistent_notification.create
      data:
        message: hi

# Between the two.
multi_two:
  alias: Two
  sequence:
    - *ping
"""

KEY_RE = re.compile(r"^[\"']?([a-z0-9_]+)[\"']?:\s*(#.*)?$")


class Loader(yaml.SafeLoader):
    """Reads a config file the way HA would, tags becoming plain strings."""


Loader.add_multi_constructor("!", lambda loader, suffix, node: f"<{suffix}>")


class FakeHA(entryharness.FakeHA):
    domain = "script"
    live = "off"
    invalid_key = "actions"

    def ids(self):
        found = set(self.extra)
        for base, _, names in os.walk(self.root):
            for name in names:
                if not name.endswith(".yaml") or name in (
                    "configuration.yaml",
                    "secrets.yaml",
                ):
                    continue
                path = os.path.join(base, name)
                with open(path, encoding="utf-8") as f:
                    try:
                        data = yaml.load(f.read(), Loader)
                    except yaml.YAMLError:
                        continue
                if not isinstance(data, dict):
                    continue
                if "named" in base:
                    found.add(name[: -len(".yaml")])
                    continue
                found |= {str(k) for k, v in data.items() if isinstance(v, dict)}
        return found

    def entity_id(self, ident):
        for r in self.registry:
            if r["unique_id"] == ident:
                return r["entity_id"]
        return "script." + ident

    def reload(self, command):
        assert "service_data" not in command
        present = self.ids()
        for ident in present:
            self.load(ident)
        for r in list(self.registry):
            if r["unique_id"] not in present:
                self.vanish(r["unique_id"])


class Base(entryharness.Base):
    tool_name = "ha-script"
    fake_class = FakeHA
    default_input = NEW_SCRIPT
    files = {
        "configuration.yaml": CONFIGURATION,
        "scripts.yaml": UI_FILE,
        "scripts_lab.yaml": LAB_FILE,
        "scripts/one.yaml": SPLIT_ONE,
        "secrets.yaml": SECRETS,
    }


class Shared(entryharness.SharedTests, Base):
    pass


class Discovery(Base):
    def test_files_lists_every_source_with_counts(self):
        out = self.ok("files")
        by_key = {s["key"]: s for s in out["sources"]}
        self.assertEqual(out["total_entries"], 6)
        self.assertEqual(by_key["script"]["entries"], 2)
        self.assertEqual(by_key["script"]["tag"], "!include")
        self.assertEqual(by_key["script lab"]["entries"], 3)
        self.assertEqual(by_key["script split"]["entries"], 1)
        self.assertEqual(by_key["script split"]["tag"], "!include_dir_merge_named")
        self.assertTrue(all(s["writable"] for s in out["sources"]))
        self.assertEqual(out["warnings"], [])

    def test_empty_directory_is_a_source(self):
        os.remove(self.path("scripts/one.yaml"))
        out = self.ok("files")
        split = next(s for s in out["sources"] if s["key"] == "script split")
        self.assertEqual(split["entries"], 0)
        self.assertEqual(split["files"], [])

    def test_dir_named_is_read_only_named_after_the_file_and_updatable(self):
        self.put(
            "configuration.yaml",
            CONFIGURATION + "script each: !include_dir_named scripts_named/\n",
        )
        self.put("scripts_named/a_script.yaml", "alias: A\nsequence: []\n")
        self.fake.sync()
        out = self.ok("files")
        each = next(s for s in out["sources"] if s["key"] == "script each")
        self.assertEqual(each["entries"], 1)
        self.assertFalse(each["writable"])
        got = self.ok("get", "a_script")
        self.assertIn("alias: A", got["yaml"])
        self.assertEqual((got["first_line"], got["last_line"]), (1, 2))
        self.assertEqual(self.ok("update", "a_script")["id"], "a_script")
        before = self.snapshot()
        for argv in (
            ("delete", "a_script"),
            ("move", "a_script", "--to", "scripts/x.yaml"),
            ("move", "lab_third", "--to", "scripts_named/new.yaml"),
            ("create", self.new_input(), "--to", "scripts_named/new.yaml"),
        ):
            self.assertIn("read-only", self.fails(*argv), argv)
        self.assertEqual(self.snapshot(), before)

    def test_inline_mapping_is_read_only_but_readable_and_updatable(self):
        self.put(
            "configuration.yaml",
            "script:\n  inline_one:\n    alias: Inline\n    sequence: []\n"
            "  inline_two:\n    alias: Two\n    sequence: []\n\n# Next\nscene: []\n",
        )
        self.fake.extra = {"inline_one", "inline_two"}
        self.fake.sync()
        out = self.ok("files")
        self.assertEqual(out["sources"][0]["entries"], 2)
        self.assertFalse(out["sources"][0]["writable"])
        got = self.ok("get", "inline_one")
        self.assertEqual(
            got["yaml"], "  inline_one:\n    alias: Inline\n    sequence: []\n"
        )
        self.assertEqual(self.ok("get", "inline_two")["last_line"], 7)
        self.ok("update", "inline_two")
        self.assertIn("read-only", self.fails("delete", "inline_one"))

    def test_list_tags_under_a_script_key_are_invalid(self):
        self.put(
            "configuration.yaml",
            CONFIGURATION
            + "script a: !include_dir_list a/\nscript b: !include_dir_merge_list b/\n",
        )
        out = self.ok("files")
        bad = [s for s in out["sources"] if s["kind"] == "invalid"]
        self.assertEqual({s["key"] for s in bad}, {"script a", "script b"})
        self.assertEqual(
            sum("not valid script config" in w for w in out["warnings"]), 2
        )
        self.assertEqual(out["total_entries"], 6)

    def test_ignored_files_in_a_merge_directory_are_named(self):
        self.put("scripts/list.yaml", "- sequence: []\n")
        self.put("scripts/old.yml", "old_yml:\n  sequence: []\n")
        self.put("scripts/.hidden.yaml", "hidden:\n  sequence: []\n")
        self.put("scripts/.dotdir/x.yaml", "in_dot_dir:\n  sequence: []\n")
        out = self.ok("files")
        warnings = "\n".join(out["warnings"])
        self.assertIn("list.yaml: top level is not a mapping", warnings)
        self.assertIn("old.yml", warnings)
        self.assertIn(".hidden.yaml", warnings)
        self.assertIn(".dotdir", warnings)
        self.assertEqual(out["total_entries"], 6)
        self.assertIn(
            "does not read scripts",
            self.fails("create", self.new_input(), "--to", "scripts/list.yaml"),
        )

    def test_walk_is_recursive_and_secrets_yaml_is_skipped(self):
        self.put("scripts/deep/er/two.yaml", "deep_one:\n  sequence: []\n")
        self.put("scripts/secrets.yaml", "k: v\n")
        out = self.ok("files")
        self.assertEqual(out["total_entries"], 7)
        self.assertEqual(out["warnings"], [])

    def test_a_file_that_is_a_list_is_an_unreadable_include(self):
        self.put("scripts.yaml", "- alias: not a mapping\n")
        out = self.ok("files")
        src = next(s for s in out["sources"] if s["key"] == "script")
        self.assertIn("not a mapping", src["error"])
        self.assertFalse(src["writable"])
        self.assertIn(
            "read-only", self.fails("create", self.new_input(), "--to", "scripts.yaml")
        )

    def test_duplicate_object_ids_warn_and_make_get_ambiguous(self):
        self.put("scripts/two.yaml", "ui_slug:\n  sequence: []\n")
        out = self.ok("files")
        self.assertIn("object_id ui_slug occurs 2 times", "\n".join(out["warnings"]))
        self.assertIn("ambiguous", self.fails("get", "ui_slug"))

    def test_sources_found_without_a_hardcoded_list(self):
        self.put("configuration.yaml", "script weird name: !include some/where.yaml\n")
        self.put("some/where.yaml", "far_away:\n  alias: Far\n  sequence: []\n")
        out = self.ok("files")
        self.assertEqual(out["total_entries"], 1)
        self.assertEqual(self.ok("get", "far_away")["id"], "far_away")

    def test_values_that_are_not_mappings_are_not_entries(self):
        self.put(
            "scripts.yaml",
            "# Comment of before_tag\nbefore:\n  alias: B\n  sequence: []\n"
            "tagged: !include elsewhere.yaml\n"
            "# Comment of the base\nbase: &base\n  alias: Base\n  sequence: []\n"
            "copy: *base\n"
            "plain: just text\n"
            "empty:\n"
            "after:\n  alias: After\n  sequence: []\n",
        )
        out = self.ok("files")
        warnings = "\n".join(out["warnings"])
        for name, why in (
            ("tagged", "!include"),
            ("copy", "an alias"),
            ("plain", "not a mapping"),
            ("empty", "not a mapping"),
        ):
            self.assertRegex(warnings, rf"`{name}` is [^\n]*{why}", name)
        by_id = {s["key"]: s for s in out["sources"]}
        self.assertEqual(by_id["script"]["entries"], 3)
        self.assertEqual(self.ok("get", "before")["last_line"], 4)
        self.assertEqual(
            self.ok("get", "base")["yaml"],
            "# Comment of the base\nbase: &base\n  alias: Base\n  sequence: []\n",
        )
        self.assertEqual(self.ok("get", "after")["first_line"], 13)
        self.assertIn("no script with object_id copy", self.fails("get", "copy"))

    def test_a_merge_key_is_not_an_entry(self):
        self.put(
            "scripts.yaml",
            "base: &b\n  sequence: []\n<<: *b\nreal:\n  alias: R\n  sequence: []\n",
        )
        out = self.ok("files")
        self.assertTrue(any("`<<` is a merge key" in w for w in out["warnings"]))
        self.assertEqual(self.ok("get", "base")["last_line"], 2)
        self.assertEqual(self.ok("get", "real")["first_line"], 4)

    def test_neighbours_of_unaddressable_keys_are_edited_without_touching_them(self):
        text = (
            "one:\n  alias: One\n  sequence: []\n"
            "tagged: !include elsewhere.yaml\n"
            "two:\n  alias: Two\n  sequence: []\n"
            "copy: *anchor_missing\n"
        )
        self.put("scripts.yaml", text.replace("copy: *anchor_missing\n", ""))
        self.fake.sync()
        self.ok("delete", "one")
        self.assertEqual(
            self.read("scripts.yaml"),
            "tagged: !include elsewhere.yaml\ntwo:\n  alias: Two\n  sequence: []\n",
        )
        self.ok("delete", "two")
        self.assertEqual(self.read("scripts.yaml"), "tagged: !include elsewhere.yaml\n")
        self.ok("create", self.new_input(), "--to", "scripts.yaml")
        self.assertTrue(
            self.read("scripts.yaml").startswith(
                "tagged: !include elsewhere.yaml\n\nnew_one:"
            )
        )


class Get(Base):
    def test_get_prints_the_entry_as_written_with_its_comment(self):
        got = self.ok("get", "lab_first")
        self.assertEqual(got["id"], "lab_first")
        self.assertEqual(got["file"], self.path("scripts_lab.yaml"))
        self.assertTrue(
            got["yaml"].startswith("# Comment above the first script\nlab_first:")
        )
        self.assertIn("token: !secret lab_hook", got["yaml"])
        self.assertNotIn("Header of the lab file", got["yaml"])
        lines = self.read("scripts_lab.yaml").split("\n")
        first, last = got["first_line"], got["last_line"]
        self.assertEqual("\n".join(lines[first - 1 : last]) + "\n", got["yaml"])

    def test_comment_after_a_blank_line_is_not_owned(self):
        got = self.ok("get", "lab_third")
        self.assertTrue(got["yaml"].startswith("lab_third:"))
        self.assertNotIn("Floating comment", self.ok("get", "lab_second")["yaml"])

    def test_a_comment_owned_only_at_the_same_or_smaller_indent(self):
        self.put(
            "scripts.yaml",
            "first:\n  alias: F\n  sequence: []\n    # deeper, belongs to first\n"
            "# above second\nsecond:\n  alias: S\n  sequence: []\n",
        )
        self.assertEqual(self.ok("get", "second")["first_line"], 5)
        self.assertIn("deeper", self.ok("get", "first")["yaml"])

    def test_text_form_has_a_header_line_and_the_raw_lines(self):
        first, rest = self.text("get", "ui_slug").split("\n", 1)
        self.assertEqual(first, f"# ha-script: {self.path('scripts.yaml')}:8-11")
        self.assertTrue(rest.startswith("ui_slug:\n"))

    def test_get_by_entity_id_goes_through_the_registry(self):
        self.fake.registry.append(
            {
                "entity_id": "script.renamed",
                "platform": "script",
                "unique_id": "lab_third",
            }
        )
        got = self.ok("get", "script.renamed")
        self.assertEqual((got["id"], got["entity_id"]), ("lab_third", "script.renamed"))

    def test_an_entity_id_missing_from_the_registry_falls_back_to_its_name(self):
        self.assertIn(
            "no script with object_id never_loaded_here",
            self.fails("get", "script.never_loaded_here"),
        )
        self.put("scripts/two.yaml", "fresh_one:\n  sequence: []\n")
        self.fake.registry = []
        self.assertEqual(self.ok("get", "script.fresh_one")["id"], "fresh_one")

    def test_get_json_works_with_home_assistant_unreachable(self):
        def refuse(*a, **k):
            raise ConnectionRefusedError("refused")

        self.tool.ents.ha_result = refuse
        got = self.ok("get", "lab_first")
        self.assertIsNone(got["entity_id"])
        self.assertEqual(got["id"], "lab_first")
        self.assertEqual(self.ok("get", "script.lab_first")["id"], "lab_first")

    def test_unknown_id(self):
        self.assertIn("no script with object_id nope", self.fails("get", "nope"))


class Create(Base):
    def test_create_appends_after_the_last_entry_and_changes_nothing_else(self):
        before = self.snapshot()
        out = self.ok("create", self.new_input(), "--to", "scripts_lab.yaml")
        self.assertEqual(self.changed(before), {"scripts_lab.yaml"})
        old, new = before["scripts_lab.yaml"], self.read("scripts_lab.yaml").encode()
        self.assertTrue(new.startswith(old))
        self.assertEqual(new[len(old) :].decode(), "\n" + NEW_SCRIPT)
        self.assertEqual(out["id"], "new_one")
        self.assertEqual(out["entity_id"], "script.new_one")
        self.assertEqual(out["file"], self.path("scripts_lab.yaml"))
        self.assertEqual(
            list(out), ["id", "entity_id", "file", "first_line", "last_line", "hint"]
        )
        self.assertEqual(len(self.fake.reloads()), 1)
        self.assertIn("ha core check", out["hint"])
        lines = new.decode().split("\n")
        self.assertEqual(lines[out["first_line"] - 1], "new_one:")

    def test_create_keeps_the_target_files_key_column(self):
        self.put("scripts_lab.yaml", "  indented:\n    alias: I\n    sequence: []\n")
        self.ok("create", self.new_input(), "--to", "scripts_lab.yaml")
        self.assertIn(
            "\n\n  new_one:\n    alias: New one\n    sequence:\n",
            self.read("scripts_lab.yaml"),
        )

    def test_the_input_keeps_its_comments(self):
        text = "# why this exists\nwith_note:\n  # inside\n  sequence: []\n"
        self.ok("create", self.new_input(text), "--to", "scripts_lab.yaml")
        self.assertIn(
            "\n\n# why this exists\nwith_note:\n  # inside\n  sequence: []\n",
            self.read("scripts_lab.yaml"),
        )

    def test_duplicate_object_id_is_refused_and_nothing_is_written(self):
        before = self.snapshot()
        text = "lab_first:\n  sequence: []\n"
        err = self.fails("create", self.new_input(text), "--to", "scripts_lab.yaml")
        self.assertIn("object_id lab_first already exists", err)
        self.assertEqual(self.snapshot(), before)

    def test_new_file_in_a_merge_directory_is_a_mapping(self):
        before = self.snapshot()
        out = self.ok("create", self.new_input(), "--to", "scripts/sub/fresh.yaml")
        self.assertEqual(self.read("scripts/sub/fresh.yaml"), NEW_SCRIPT)
        after = self.snapshot()
        for rel, raw in before.items():
            self.assertEqual(after[rel], raw, rel)
        self.assertEqual(out["entity_id"], "script.new_one")
        split = next(
            s for s in self.ok("files")["sources"] if s["key"] == "script split"
        )
        self.assertEqual(split["entries"], 2)

    def test_create_into_an_empty_flow_mapping_replaces_it(self):
        self.put("scripts.yaml", "{}\n")
        self.ok("create", self.new_input(), "--to", "scripts.yaml")
        self.assertEqual(self.read("scripts.yaml"), NEW_SCRIPT)

    def test_create_into_a_file_of_comments_keeps_them(self):
        self.put("scripts/notes.yaml", "# Notes\n")
        self.fake.sync()
        self.ok("create", self.new_input(), "--to", "scripts/notes.yaml")
        self.assertEqual(self.read("scripts/notes.yaml"), "# Notes\n\n" + NEW_SCRIPT)

    def test_refused_targets(self):
        self.put("elsewhere.yaml", "x:\n  sequence: []\n")
        self.put("scripts/exists.yaml", "- a list\n")
        before = self.snapshot()
        cases = {
            "elsewhere.yaml": "outside every script include",
            "automations.yaml": "outside every script include",
            "scripts/new.yml": ".yml",
            "scripts/.new.yaml": "dot",
            "scripts/sub/.x/new.yaml": "dot",
            "scripts/secrets.yaml": "secrets.yaml",
            "scripts/exists.yaml": "does not read scripts",
        }
        for target, word in cases.items():
            err = self.fails("create", self.new_input(), "--to", target)
            self.assertIn(word, err, target)
        err = self.fails("create", self.new_input(), "--to", "elsewhere.yaml")
        self.assertIn("`scripts/`", err)
        self.assertNotIn("To register a directory", err)
        self.assertEqual(before, self.snapshot())

    def test_refusal_without_a_directory_include_says_how_to_add_one(self):
        lines = CONFIGURATION.splitlines(keepends=True)
        self.put(
            "configuration.yaml",
            "".join(l for l in lines if "!include_dir_merge_named" not in l),
        )
        err = self.fails("create", self.new_input(), "--to", "elsewhere.yaml")
        self.assertIn("To register a directory", err)
        self.assertIn("script split: !include_dir_merge_named scripts/", err)

    def test_input_that_is_not_a_mapping_of_scripts(self):
        for text in (
            "- alias: a\n",
            "just a string\n",
            "{a: {sequence: []}}\n",
            "",
            "# only\n",
        ):
            self.fails("create", self.new_input(text), "--to", "scripts_lab.yaml")

    def test_a_bare_script_body_is_refused_with_advice(self):
        for text in (
            "alias: Bare\nsequence:\n  - action: x.y\n",
            "alias: Bare\nuse_blueprint:\n  path: a/b.yaml\n  input: {}\n",
        ):
            err = self.fails("create", self.new_input(text), "--to", "scripts_lab.yaml")
            self.assertIn("put it under its object_id", err)

    def test_a_value_that_is_not_a_mapping_is_named(self):
        err = self.fails(
            "create",
            self.new_input("ok_one:\n  sequence: []\nbad_one: text\n"),
            "--to",
            "scripts_lab.yaml",
        )
        self.assertIn("`bad_one`", err)

    def test_failed_confirm_restores_an_existing_file(self):
        before = self.snapshot()
        self.fake.unavailable.add("new_one")
        err = self.fails("create", self.new_input(), "--to", "scripts_lab.yaml")
        self.assertIn("restored the original", err)
        self.assertIn("unavailable", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.fake.reloads()), 2)
        self.assertIn("removed the registry entry script.new_one", err)
        self.assertNotIn("new_one", {r["unique_id"] for r in self.fake.registry})

    def test_failed_confirm_removes_a_file_create_made(self):
        self.fake.unavailable.add("new_one")
        err = self.fails("create", self.new_input(), "--to", "scripts/made.yaml")
        self.assertIn("restored the original", err)
        self.assertFalse(os.path.exists(self.path("scripts/made.yaml")))
        self.assertEqual(os.listdir(self.path("scripts")), ["one.yaml"])

    def test_validation_failure_writes_nothing(self):
        before = self.snapshot()
        self.fake.invalid = "bad action"
        err = self.fails("create", self.new_input(), "--to", "scripts_lab.yaml")
        self.assertIn("bad action", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_no_stray_temp_file_is_left_next_to_the_target(self):
        self.ok("create", self.new_input(), "--to", "scripts/fresh.yaml")
        self.assertEqual(
            sorted(os.listdir(self.path("scripts"))), ["fresh.yaml", "one.yaml"]
        )

    def test_a_symlinked_include_file_stays_a_link(self):
        self.put("real/a.yaml", "linked:\n  sequence: []\n")
        os.symlink(self.path("real/a.yaml"), self.path("scripts/a.yaml"))
        self.ok("create", self.new_input(), "--to", "scripts/a.yaml")
        self.assertTrue(os.path.islink(self.path("scripts/a.yaml")))
        self.assertIn("alias: New one", self.read("real/a.yaml"))

    def test_numeric_and_boolean_looking_keys_are_written_quoted(self):
        text = "123:\n  sequence: []\n"
        out = self.ok("create", self.new_input(text), "--to", "scripts_lab.yaml")
        self.assertEqual(out["id"], "123")
        self.assertIn('\n"123":\n  sequence: []\n', self.read("scripts_lab.yaml"))
        self.assertEqual(self.ok("get", "123")["id"], "123")

    def test_a_quoted_key_stays_as_the_input_wrote_it(self):
        self.ok(
            "create",
            self.new_input("'456':\n  sequence: []\n"),
            "--to",
            "scripts_lab.yaml",
        )
        self.assertIn("\n'456':\n  sequence: []\n", self.read("scripts_lab.yaml"))


class ObjectIds(Base):
    def test_invalid_object_ids_are_refused_before_any_write(self):
        before = self.snapshot()
        for ident in (
            "Upper",
            "with-hyphen",
            "_leading",
            "trailing_",
            "double__underscore",
            "with space",
            "umlaut_ä",
            "dot.ted",
            "reload",
            "turn_on",
            "turn_off",
            "toggle",
        ):
            text = f"'{ident}':\n  sequence: []\n"
            err = self.fails("create", self.new_input(text), "--to", "scripts_lab.yaml")
            self.assertIn("object_id", err, ident)
            self.assertEqual(self.snapshot(), before, ident)
        self.assertEqual(self.fake.reloads(), [])

    def test_the_message_suggests_a_slug(self):
        err = self.fails(
            "create",
            self.new_input("'My Script!':\n  sequence: []\n"),
            "--to",
            "scripts_lab.yaml",
        )
        self.assertIn("try my_script", err)

    def test_valid_slugs(self):
        for ident in ("a", "a1", "1a", "a_b_c", "reload_all", "toggle_x", "x" * 80):
            out = self.ok(
                "create",
                self.new_input(f"{ident}:\n  sequence: []\n"),
                "--to",
                "scripts/ok.yaml",
            )
            self.assertEqual(out["id"], ident)

    def test_an_existing_invalid_key_fails_update_but_not_delete(self):
        self.put("scripts/bad.yaml", "Bad-Key:\n  sequence: []\n")
        self.fake.sync()
        self.assertIn("object_id", self.fails("update", "Bad-Key"))
        self.ok("delete", "Bad-Key")


class Values(Base):
    """Block scalars and the guard that stops a rewrite from changing a value."""

    KEEP = "keepy:\n  alias: K\n  sequence: []\n  description: |+\n    hi\n\n\n"
    AFTER = "after:\n  alias: A\n  sequence: []\n  description: |\n    tail\n"
    WS = "w_one:\n  alias: W\n  sequence: []\n  description: |\n    first\n      \n    second\n"
    NONL = "last:\n  alias: L\n  sequence: []\n  description: |\n    last"

    def entries(self, rel):
        return yaml.load(self.read(rel), Loader) or {}

    def put_fake(self, rel, text):
        self.put(rel, text)
        self.fake.sync()

    def test_a_keep_scalar_takes_its_trailing_blank_lines_along_on_a_move(self):
        self.put_fake("scripts/k.yaml", self.KEEP)
        self.ok("move", "keepy", "--to", "scripts/x.yaml")
        self.assertEqual(
            self.entries("scripts/x.yaml")["keepy"]["description"], "hi\n\n\n"
        )
        self.assertEqual(self.read("scripts/k.yaml"), "")

    def test_a_keep_scalar_followed_by_an_entry_moves_whole(self):
        self.put_fake("scripts/k.yaml", self.KEEP + self.AFTER)
        self.ok("move", "keepy", "--to", "scripts/x.yaml")
        self.assertEqual(
            self.entries("scripts/x.yaml")["keepy"]["description"], "hi\n\n\n"
        )
        self.assertEqual(
            self.entries("scripts/k.yaml")["after"]["description"], "tail\n"
        )
        self.ok("move", "after", "--to", "scripts/x.yaml")
        found = self.entries("scripts/x.yaml")
        self.assertEqual(found["keepy"]["description"], "hi\n\n\n")
        self.assertEqual(found["after"]["description"], "tail\n")

    def test_an_entry_appended_after_a_keep_scalar_leaves_it_alone(self):
        self.put_fake("scripts/t.yaml", self.KEEP)
        self.ok("move", "lab_third", "--to", "scripts/t.yaml")
        found = self.entries("scripts/t.yaml")
        self.assertEqual(found["keepy"]["description"], "hi\n\n\n")
        self.assertIn("lab_third", found)

    def test_create_keeps_the_trailing_blank_lines_of_a_keep_scalar(self):
        self.ok(
            "create", self.new_input(self.KEEP + self.AFTER), "--to", "scripts/x.yaml"
        )
        found = self.entries("scripts/x.yaml")
        self.assertEqual(found["keepy"]["description"], "hi\n\n\n")
        self.assertEqual(found["after"]["description"], "tail\n")

    def test_delete_around_a_keep_scalar_leaves_its_value(self):
        self.put_fake("scripts/k.yaml", self.KEEP + self.AFTER)
        self.ok("delete", "after")
        self.assertEqual(
            self.entries("scripts/k.yaml")["keepy"]["description"], "hi\n\n\n"
        )

    def test_create_keeps_a_whitespace_only_line_inside_a_block_scalar(self):
        self.put_fake("scripts/t.yaml", "  indented:\n    alias: I\n    sequence: []\n")
        self.ok("create", self.new_input(self.WS), "--to", "scripts/t.yaml")
        found = self.entries("scripts/t.yaml")
        self.assertEqual(found["w_one"]["description"], "first\n  \nsecond\n")

    def test_move_keeps_a_whitespace_only_line_inside_a_block_scalar(self):
        self.put_fake("scripts/k.yaml", self.WS)
        self.put_fake("scripts/t.yaml", "  indented:\n    alias: I\n    sequence: []\n")
        self.ok("move", "w_one", "--to", "scripts/t.yaml")
        found = self.entries("scripts/t.yaml")
        self.assertEqual(found["w_one"]["description"], "first\n  \nsecond\n")

    def test_a_file_without_a_final_newline_that_ends_in_a_block_scalar(self):
        self.put_fake("scripts/n.yaml", self.NONL)
        before = self.snapshot()
        err = self.fails("create", self.new_input(), "--to", "scripts/n.yaml")
        self.assertIn("final newline", err)
        self.assertIn("last", err)
        err = self.fails("move", "lab_third", "--to", "scripts/n.yaml")
        self.assertIn("final newline", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_the_guard_stops_a_create_that_changes_an_untouched_entry(self):
        real = self.tool.ents.append_text
        self.tool.ents.append_text = lambda fi, lines, eol: real(
            fi, lines, eol
        ).replace("alias: Third", "alias: Changed")
        before = self.snapshot()
        err = self.fails("create", self.new_input(), "--to", "scripts_lab.yaml")
        self.assertIn("lab_third would change", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_the_guard_stops_a_create_that_changes_a_new_entry(self):
        real = self.tool.ents.append_text
        self.tool.ents.append_text = lambda fi, lines, eol: real(
            fi, lines, eol
        ).replace("New one", "Another")
        before = self.snapshot()
        err = self.fails("create", self.new_input(), "--to", "scripts_lab.yaml")
        self.assertIn("would not keep its value", err)
        self.assertEqual(self.snapshot(), before)

    def test_the_guard_stops_a_delete_that_changes_another_entry(self):
        real = self.tool.ents.plan_cut
        self.tool.ents.plan_cut = lambda e: self.changed_cut(real(e))
        before = self.snapshot()
        err = self.fails("delete", "lab_second")
        self.assertIn("would change", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.removals(), [])

    def changed_cut(self, cut):
        text, fi, known = cut
        text = text.replace("alias: First", "alias: Changed")
        return text, self.tool.ents.parse_whole(fi.path, text), known

    def test_the_guard_stops_a_move_that_changes_the_source(self):
        real = self.tool.ents.plan_cut
        self.tool.ents.plan_cut = lambda e: self.changed_cut(real(e))
        before = self.snapshot()
        err = self.fails("move", "lab_third", "--to", "scripts/x.yaml")
        self.assertIn("would change", err)
        self.assertEqual(self.snapshot(), before)

    def test_the_guard_stops_a_move_that_changes_the_target(self):
        self.put_fake("scripts/t.yaml", self.AFTER)
        real = self.tool.ents.append_text
        self.tool.ents.append_text = lambda fi, lines, eol: real(
            fi, lines, eol
        ).replace("tail", "tale")
        before = self.snapshot()
        err = self.fails("move", "lab_third", "--to", "scripts/t.yaml")
        self.assertIn("after would change", err)
        self.assertEqual(self.snapshot(), before)

    def test_the_guard_stops_a_move_that_changes_the_moved_entry(self):
        real = self.tool.ents.append_text
        self.tool.ents.append_text = lambda fi, lines, eol: real(
            fi, lines, eol
        ).replace("alias: Third", "alias: Changed")
        before = self.snapshot()
        err = self.fails("move", "lab_third", "--to", "scripts/x.yaml")
        self.assertIn("would not keep its value", err)
        self.assertEqual(self.snapshot(), before)


class DocumentMarkers(Base):
    """Files that hold a `---` line, comments, or a closing `...`."""

    def entries(self, text):
        return list((yaml.load(text, Loader) or {}).items())

    ONE = "one_x:\n  alias: X\n  sequence: []\n"
    TWO = "two_y:\n  alias: Y\n  sequence: []\n"

    def test_a_file_of_only_a_document_start_is_an_empty_writable_file(self):
        for text in (
            "---\n",
            "---\n# only a comment\n\n",
            "--- # note\n",
            "---\n...\n",
        ):
            self.put("scripts/m.yaml", text)
            self.fake.sync()
            files = self.ok("files")
            self.assertEqual(files["warnings"], [], text)
            self.assertTrue(all(s["writable"] for s in files["sources"]), text)
            self.ok("create", self.new_input(self.ONE), "--to", "scripts/m.yaml")
            new = self.read("scripts/m.yaml")
            self.assertTrue(
                new.startswith(text.split("...")[0].rstrip("\n") + "\n"), text
            )
            self.assertEqual(len(self.entries(new)), 1, text)
            self.ok("delete", "one_x")

    def test_the_last_entry_can_leave_and_the_file_stays_usable(self):
        self.put("scripts/m.yaml", "---\n# kept\n\n" + self.ONE)
        self.fake.sync()
        self.ok("move", "one_x", "--to", "scripts/n.yaml")
        self.assertEqual(self.read("scripts/m.yaml"), "---\n# kept\n\n")
        self.ok("move", "one_x", "--to", "scripts/m.yaml")
        self.assertTrue(self.read("scripts/m.yaml").startswith("---\n# kept\n\n"))
        self.ok("delete", "one_x")
        self.assertEqual(self.read("scripts/m.yaml"), "---\n# kept\n\n")
        self.ok("create", self.new_input(self.TWO), "--to", "scripts/m.yaml")

    def test_entries_after_a_document_start_stay_after_it(self):
        for start in ("---\n", "--- # note\n"):
            self.put("scripts/m.yaml", start + self.ONE)
            self.fake.sync()
            self.ok("create", self.new_input(self.TWO), "--to", "scripts/m.yaml")
            new = self.read("scripts/m.yaml")
            self.assertTrue(new.startswith(start + self.ONE + "\n"), new)
            self.assertEqual(len(self.entries(new)), 2)
            self.ok("delete", "two_y")
            self.ok("delete", "one_x")

    def test_entries_go_before_a_closing_document_end(self):
        self.put("scripts/m.yaml", "---\n" + self.ONE + "# last words\n...\n# after\n")
        self.fake.sync()
        self.ok("create", self.new_input(self.TWO), "--to", "scripts/m.yaml")
        new = self.read("scripts/m.yaml")
        self.assertTrue(new.endswith("\n...\n# after\n"), new)
        self.assertLess(new.index("two_y"), new.index("\n...\n"))
        self.assertTrue(new.startswith("---\n" + self.ONE + "# last words\n\n"))
        self.assertEqual(len(self.entries(new)), 2)
        self.ok("move", "two_y", "--to", "scripts/other.yaml")
        self.assertEqual(self.read("scripts/m.yaml").count("..."), 1)
        self.assertEqual(len(self.entries(self.read("scripts/m.yaml"))), 1)

    def test_a_document_end_without_a_final_newline(self):
        self.put("scripts/m.yaml", self.ONE + "...")
        self.fake.sync()
        self.ok("create", self.new_input(self.TWO), "--to", "scripts/m.yaml")
        new = self.read("scripts/m.yaml")
        self.assertTrue(new.endswith("...")), new
        self.assertEqual(len(self.entries(new)), 2)


class HiddenKeys(Base):
    """Names held by keys that are no script this tool reads."""

    def hide(self, text="shadow: !include shadow.yaml\n"):
        self.put("scripts.yaml", UI_FILE + text)
        self.fake.sync()

    def test_create_refuses_a_name_held_by_an_include_or_an_alias(self):
        for text, name in (
            ("shadow: !include shadow.yaml\n", "shadow"),
            ("base: &b\n  sequence: []\ncopy: *b\n", "copy"),
        ):
            self.hide(text)
            before = self.snapshot()
            err = self.fails(
                "create",
                self.new_input(f"{name}:\n  sequence: []\n"),
                "--to",
                "scripts_lab.yaml",
            )
            self.assertIn(f"object_id {name} already exists", err)
            self.assertIn("scripts.yaml:", err)
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(self.fake.reloads(), [])

    def test_one_name_among_several_stops_the_whole_create(self):
        self.hide()
        before = self.snapshot()
        text = "fine_one:\n  sequence: []\nshadow:\n  sequence: []\n"
        self.assertIn(
            "shadow already exists",
            self.fails("create", self.new_input(text), "--to", "scripts_lab.yaml"),
        )
        self.assertEqual(self.snapshot(), before)

    def test_a_merge_key_holds_no_name(self):
        self.put("scripts.yaml", "base: &b\n  sequence: []\n<<: *b\n")
        self.fake.sync()
        out = self.ok("files")
        self.assertEqual(out["total_entries"], 1 + 3 + 1)
        self.ok("create", self.new_input(), "--to", "scripts_lab.yaml")

    def test_a_name_that_only_a_skipped_key_holds_cannot_be_addressed(self):
        self.hide()
        before = self.snapshot()
        for argv in (
            ("get", "shadow"),
            ("update", "shadow"),
            ("delete", "shadow"),
            ("move", "shadow", "--to", "scripts/x.yaml"),
        ):
            err = self.fails(*argv)
            self.assertIn("no script with object_id shadow", err, argv)
            self.assertIn("scripts.yaml:", err, argv)
        self.assertEqual(self.snapshot(), before)

    def test_a_real_entry_sharing_a_name_with_a_skipped_key_is_ambiguous(self):
        self.hide()
        self.put("scripts/x.yaml", "shadow:\n  alias: Real\n  sequence: []\n")
        self.fake.sync()
        before = self.snapshot()
        for argv in (
            ("get", "shadow"),
            ("update", "shadow"),
            ("delete", "shadow"),
            ("move", "shadow", "--to", "scripts/y.yaml"),
        ):
            err = self.fails(*argv)
            self.assertIn("ambiguous", err, argv)
            self.assertIn("scripts.yaml:", err, argv)
            self.assertIn("scripts/x.yaml:", err, argv)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.removals(), [])

    def test_a_skipped_key_in_the_target_file_does_not_stop_a_move_of_another_name(
        self,
    ):
        self.hide()
        self.ok("move", "lab_third", "--to", "scripts.yaml")
        self.assertIn("shadow: !include shadow.yaml", self.read("scripts.yaml"))


class Validation(Base):
    def actions(self):
        return next(c for c in self.fake.calls if c["type"] == "validate_config")

    def test_the_sequence_is_sent_as_actions(self):
        self.ok("update", "1789900000001")
        payload = self.actions()
        self.assertEqual(sorted(k for k in payload if k != "type"), ["actions"])
        self.assertEqual(payload["actions"][0]["action"], "light.turn_off")

    def test_a_single_action_mapping_is_sent_as_a_list(self):
        self.put("scripts/one.yaml", "split_one:\n  sequence:\n    action: x.y\n")
        self.ok("update", "split_one")
        self.assertEqual(self.actions()["actions"], [{"action": "x.y"}])

    def test_secret_becomes_a_placeholder_and_the_tag_stays_in_the_file(self):
        before = self.read("scripts_lab.yaml")
        code, out, err = self.run_cmd("update", "lab_first")
        self.assertEqual(code, 0, err)
        payload = json.dumps(self.actions())
        self.assertNotIn("SUPERSECRETVALUE", payload + json.dumps(out) + err)
        self.assertIn("<secret>", payload)
        self.assertEqual(self.read("scripts_lab.yaml"), before)

    def test_unknown_secret_name_is_refused_without_a_value(self):
        text = "needs_secret:\n  sequence:\n    - action: x.y\n      data:\n        k: !secret not_there\n"
        err = self.fails("create", self.new_input(text), "--to", "scripts_lab.yaml")
        self.assertIn("not_there", err)
        self.assertNotIn("SUPERSECRETVALUE", err)

    def test_secret_in_a_new_script_is_accepted_and_stays_a_tag(self):
        text = "uses_secret:\n  sequence:\n    - action: x.y\n      data:\n        k: !secret lab_hook\n"
        self.ok("create", self.new_input(text), "--to", "scripts_lab.yaml")
        self.assertIn("k: !secret lab_hook", self.read("scripts_lab.yaml"))

    def test_a_secret_used_through_an_anchor_is_checked_too(self):
        text = (
            "one:\n  sequence:\n    - &a\n      action: x.y\n      data:\n        k: !secret not_there\n"
            "two:\n  sequence:\n    - *a\n"
        )
        err = self.fails("create", self.new_input(text), "--to", "scripts_lab.yaml")
        self.assertIn("not_there", err)

    def test_a_sequence_that_is_a_tag_is_not_sent_to_home_assistant(self):
        self.put(
            "scripts/one.yaml",
            "split_one:\n  alias: T\n  sequence: !include seq.yaml\n",
        )
        self.ok("update", "split_one")
        self.assertEqual(self.fake.validated(), [])

    def test_a_blueprint_script_needs_no_sequence(self):
        text = (
            "from_blueprint:\n  alias: B\n  use_blueprint:\n"
            "    path: some/blueprint.yaml\n    input:\n      a: 1\n"
        )
        out = self.ok("create", self.new_input(text), "--to", "scripts_lab.yaml")
        self.assertEqual(out["entity_id"], "script.from_blueprint")
        self.assertEqual(self.fake.validated(), [])

    def test_a_missing_sequence_is_refused(self):
        before = self.snapshot()
        err = self.fails(
            "create",
            self.new_input("no_seq:\n  alias: N\n"),
            "--to",
            "scripts_lab.yaml",
        )
        self.assertIn("sequence", err)
        self.assertEqual(self.snapshot(), before)

    def test_a_sequence_that_is_plain_text_is_refused(self):
        err = self.fails(
            "create",
            self.new_input("txt:\n  sequence: hello\n"),
            "--to",
            "scripts_lab.yaml",
        )
        self.assertIn("list of actions", err)

    def test_mode_is_checked_locally(self):
        for mode in ("single", "restart", "queued", "parallel"):
            self.ok(
                "create",
                self.new_input(f"m_{mode}:\n  mode: {mode}\n  sequence: []\n"),
                "--to",
                "scripts/m.yaml",
            )
        err = self.fails(
            "create",
            self.new_input("bad_mode:\n  mode: forever\n  sequence: []\n"),
            "--to",
            "scripts_lab.yaml",
        )
        self.assertIn("mode must be", err)

    def test_home_assistant_rejection_is_reported(self):
        self.fake.invalid = "no such action"
        self.assertIn("no such action", self.fails("update", "1789900000001"))


class Multi(Base):
    def made(self, out):
        return [c["id"] for c in out["created"]]

    def test_several_scripts_keep_header_comments_and_blank_lines(self):
        before = self.snapshot()
        out = self.ok("create", self.new_input(MULTI), "--to", "scripts_lab.yaml")
        self.assertEqual(self.made(out), ["multi_one", "multi_two"])
        self.assertEqual(out["file"], self.path("scripts_lab.yaml"))
        self.assertEqual(set(out), {"file", "created", "hint"})
        old = before["scripts_lab.yaml"].decode()
        self.assertEqual(self.read("scripts_lab.yaml"), old + "\n" + MULTI)
        self.assertEqual(self.changed(before), {"scripts_lab.yaml"})
        self.assertEqual(len(self.fake.reloads()), 1)
        first = out["created"][0]
        self.assertEqual(first["entity_id"], "script.multi_one")
        lines = self.read("scripts_lab.yaml").split("\n")
        self.assertTrue(lines[first["first_line"] - 1].startswith("# Above the first"))
        self.assertEqual(lines[out["created"][1]["last_line"] - 1], "    - *ping")

    def test_header_goes_to_the_top_of_a_new_file(self):
        out = self.ok("create", self.new_input(MULTI), "--to", "scripts/multi.yaml")
        self.assertEqual(self.read("scripts/multi.yaml"), MULTI)
        self.assertEqual(len(out["created"]), 2)

    def test_header_goes_to_the_top_of_an_empty_file(self):
        self.put("scripts/empty.yaml", "")
        self.fake.sync()
        self.ok("create", self.new_input(MULTI), "--to", "scripts/empty.yaml")
        self.assertEqual(self.read("scripts/empty.yaml"), MULTI)

    def test_an_anchor_defined_in_one_entry_works_in_another(self):
        self.ok("create", self.new_input(MULTI), "--to", "scripts/multi.yaml")
        loaded = yaml.safe_load(self.read("scripts/multi.yaml"))
        self.assertEqual(
            loaded["multi_one"]["sequence"], loaded["multi_two"]["sequence"]
        )
        self.assertIn(
            "defines anchors used by: multi_two", self.text("get", "multi_one")
        )

    def test_the_target_keeps_its_own_indentation(self):
        self.put("scripts_lab.yaml", "  indented:\n    alias: I\n    sequence: []\n")
        self.ok("create", self.new_input(MULTI), "--to", "scripts_lab.yaml")
        text = self.read("scripts_lab.yaml")
        self.assertIn("\n  # Above the first.\n  multi_one:\n    alias: One\n", text)
        self.assertIn("\n  # Between the two.\n  multi_two:\n", text)
        self.assertEqual(len(yaml.safe_load(text)), 3)

    def test_one_bad_entry_writes_nothing_and_is_named(self):
        for bad, word in (
            ("Bad-Id:\n  sequence: []\n", "Bad-Id"),
            ("no_seq:\n  alias: N\n", "no_seq"),
            (
                "needs_secret:\n  sequence:\n    - action: x.y\n      data:\n        k: !secret not_there\n",
                "needs_secret",
            ),
        ):
            before = self.snapshot()
            err = self.fails(
                "create", self.new_input(MULTI + "\n" + bad), "--to", "scripts_lab.yaml"
            )
            self.assertIn(word, err)
            self.assertEqual(self.snapshot(), before, word)
        self.assertEqual(self.fake.reloads(), [])

    def test_ids_must_be_unique_within_the_input_and_across_files(self):
        before = self.snapshot()
        twice = "same:\n  sequence: []\nsame:\n  sequence: []\n"
        self.assertIn(
            "occurs twice",
            self.fails("create", self.new_input(twice), "--to", "scripts_lab.yaml"),
        )
        taken = "fresh_one:\n  sequence: []\nui_slug:\n  sequence: []\n"
        self.assertIn(
            "ui_slug already exists",
            self.fails("create", self.new_input(taken), "--to", "scripts_lab.yaml"),
        )
        self.assertEqual(self.snapshot(), before)

    def test_an_alias_without_its_anchor_is_refused(self):
        text = "lonely:\n  sequence:\n    - *ping\n"
        self.assertIn(
            "&ping",
            self.fails("create", self.new_input(text), "--to", "scripts_lab.yaml"),
        )

    def test_failed_reload_restores_the_file_and_drops_every_new_row(self):
        self.fake.unavailable.add("multi_two")
        before = self.snapshot()
        err = self.fails("create", self.new_input(MULTI), "--to", "scripts_lab.yaml")
        self.assertIn("restored the original", err)
        self.assertEqual(self.snapshot(), before)
        rows = {r["unique_id"] for r in self.fake.registry}
        self.assertFalse(rows & {"multi_one", "multi_two"})
        self.assertIn("removed the registry entry script.multi_two", err)
        self.assertEqual(len(self.fake.reloads()), 2)

    def test_a_row_that_existed_before_is_never_dropped(self):
        self.fake.registry.append(
            {
                "entity_id": "script.multi_one",
                "platform": "script",
                "unique_id": "multi_one",
            }
        )
        self.fake.unavailable.add("multi_one")
        self.fails("create", self.new_input(MULTI), "--to", "scripts_lab.yaml")
        rows = {r["unique_id"] for r in self.fake.registry}
        self.assertIn("multi_one", rows)
        self.assertNotIn("multi_two", rows)


class Move(Base):
    def test_move_to_a_new_file_takes_the_entry_with_its_comments(self):
        self.put(
            "scripts/c.yaml",
            "# Header of c.\n\n# Owned by the entry.\nwith_comment:\n  sequence: []\n",
        )
        self.fake.sync()
        before = self.snapshot()
        out = self.ok("move", "with_comment", "--to", "scripts/sub/d.yaml")
        self.assertEqual(
            self.read("scripts/sub/d.yaml"),
            "# Owned by the entry.\nwith_comment:\n  sequence: []\n",
        )
        self.assertEqual(self.read("scripts/c.yaml"), "# Header of c.\n\n")
        self.assertEqual(self.changed(before), {"scripts/c.yaml", "scripts/sub/d.yaml"})
        self.assertEqual(out["id"], "with_comment")
        self.assertEqual(out["entity_id"], "script.with_comment")
        self.assertEqual(out["file"], self.path("scripts/sub/d.yaml"))
        self.assertEqual(out["moved_from"], self.path("scripts/c.yaml"))
        self.assertEqual((out["first_line"], out["last_line"]), (1, 3))
        self.assertIn("no entries left", out["note"])
        self.assertEqual(len(self.fake.reloads()), 1)
        self.assertEqual(self.fake.removals(), [])
        # what is left still reads as an empty file under the directory include
        self.assertEqual(self.ok("files")["total_entries"], 7)

    def test_the_emptied_source_still_parses_for_home_assistant(self):
        self.put("scripts.yaml", "only_one:\n  sequence: []\n")
        self.fake.sync()
        out = self.ok("move", "only_one", "--to", "scripts_lab.yaml")
        self.assertEqual(self.read("scripts.yaml"), "")
        self.assertIn("no entries left", out["note"])
        self.assertIsNone(yaml.safe_load(self.read("scripts.yaml")))
        self.ok("create", self.new_input(), "--to", "scripts.yaml")

    def test_move_into_an_existing_file_appends_in_its_style(self):
        self.put("scripts/c.yaml", "  indented:\n    alias: I\n    sequence: []\n")
        self.fake.sync()
        out = self.ok("move", "lab_third", "--to", "scripts/c.yaml")
        self.assertTrue(
            self.read("scripts/c.yaml").endswith(
                "\n  lab_third:\n    alias: Third\n    sequence: []\n"
            )
        )
        self.assertEqual(
            self.read("scripts_lab.yaml"), HEADER + LAB_FIRST + LAB_SECOND + FLOATING
        )
        self.assertNotIn("note", out)

    def test_a_numeric_key_is_moved_as_it_was(self):
        self.ok("move", "1789900000001", "--to", "scripts/x.yaml")
        self.assertTrue(
            self.read("scripts/x.yaml").startswith(
                "'1789900000001':\n  alias: Porch off\n"
            )
        )
        self.assertTrue(self.read("scripts.yaml").startswith("ui_slug:\n"))

    def test_moving_to_the_same_file_is_refused(self):
        before = self.snapshot()
        self.assertIn(
            "already in", self.fails("move", "lab_third", "--to", "scripts_lab.yaml")
        )
        self.assertEqual(self.snapshot(), before)

    def test_anchors_shared_with_another_entry_refuse_the_move(self):
        before = self.snapshot()
        err = self.fails("move", "lab_second", "--to", "scripts/x.yaml")
        self.assertIn("&notify", err)
        self.assertIn("lab_first", err)
        self.assertIn(
            "lab_second", self.fails("move", "lab_first", "--to", "scripts/x.yaml")
        )
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_failed_check_restores_both_files_and_keeps_the_registry_entry(self):
        before = self.snapshot()
        self.fake.unavailable.add("lab_third")
        err = self.fails("move", "lab_third", "--to", "scripts/x.yaml")
        self.assertIn("restored the original", err)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("lab_third", {r["unique_id"] for r in self.fake.registry})
        self.assertEqual(self.fake.removals(), [])
        self.assertEqual(len(self.fake.reloads()), 2)

    def test_a_failing_second_write_still_restores_the_first(self):
        before = self.snapshot()
        real = self.tool.ents.atomic_write

        def second_fails(path, raw):
            if path == self.path("scripts_lab.yaml"):
                raise OSError("disk full")
            real(path, raw)

        self.tool.ents.atomic_write = second_fails
        err = self.fails("move", "lab_third", "--to", "scripts/x.yaml")
        self.assertIn("disk full", err)
        self.assertIn("removed the new file", err)
        self.tool.ents.atomic_write = real
        self.assertEqual(self.snapshot(), before)

    def test_both_files_are_checked_before_either_is_written(self):
        before = self.snapshot()
        self.fake.invalid = "bad action"
        self.assertIn(
            "bad action", self.fails("move", "lab_third", "--to", "scripts/x.yaml")
        )
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_a_missing_secret_at_the_target_stops_the_move(self):
        self.put("scripts/sub/secrets.yaml", "other: 1\n")
        before = self.snapshot()
        err = self.fails("move", "lab_second", "--to", "scripts/sub/x.yaml")
        self.assertIn("&notify", err)
        self.assertEqual(self.snapshot(), before)

    def test_the_target_is_written_before_the_source(self):
        order = []
        real = self.tool.ents.atomic_write
        self.tool.ents.atomic_write = lambda path, raw: (
            order.append(path),
            real(path, raw),
        )[1]
        self.ok("move", "lab_third", "--to", "scripts/x.yaml")
        self.assertEqual(
            order, [self.path("scripts/x.yaml"), self.path("scripts_lab.yaml")]
        )

    def test_target_rules_are_creates(self):
        self.put("elsewhere.yaml", "x:\n  sequence: []\n")
        before = self.snapshot()
        for target, word in (
            ("elsewhere.yaml", "outside every script include"),
            ("scripts/new.yml", ".yml"),
            ("scripts/.new.yaml", "dot"),
        ):
            self.assertIn(word, self.fails("move", "lab_third", "--to", target), target)
        self.assertEqual(self.snapshot(), before)

    def test_move_by_entity_id_and_back(self):
        out = self.ok("move", "script.lab_third", "--to", "scripts/x.yaml")
        self.assertEqual(out["id"], "lab_third")
        back = self.ok("move", "lab_third", "--to", "scripts_lab.yaml")
        self.assertEqual(back["moved_from"], self.path("scripts/x.yaml"))
        self.assertEqual(self.fake.removals(), [])

    def test_unaddressable_neighbours_stay_where_they_are(self):
        self.put(
            "scripts.yaml",
            "a:\n  sequence: []\ntagged: !include e.yaml\nb:\n  sequence: []\n",
        )
        self.fake.sync()
        self.ok("move", "a", "--to", "scripts/x.yaml")
        self.assertEqual(
            self.read("scripts.yaml"), "tagged: !include e.yaml\nb:\n  sequence: []\n"
        )
        self.assertEqual(self.read("scripts/x.yaml"), "a:\n  sequence: []\n")


class Update(Base):
    def test_update_applies_an_in_place_edit_with_one_reload(self):
        path = self.path("scripts_lab.yaml")
        with open(path) as f:
            text = f.read()
        with open(path, "w") as f:
            f.write(text.replace("alias: Second", "alias: Second, edited"))
        before = self.snapshot()
        out = self.ok("update", "lab_second")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.fake.reloads()), 1)
        self.assertEqual(out["entity_id"], "script.lab_second")
        self.assertIn("ha core check", out["hint"])

    def test_update_takes_no_file(self):
        code, _, _ = self.run_cmd("update", "lab_second", "something.yaml")
        self.assertNotEqual(code, 0)

    def test_a_broken_edit_is_reported_and_the_file_left_alone(self):
        self.put("scripts_lab.yaml", LAB_FILE.replace("lab_third", "lab_third\n  : ["))
        before = self.snapshot()
        err = self.fails("update", "lab_second")
        self.assertIn("does not parse", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_a_removed_anchor_names_the_entries_still_using_it(self):
        self.put("scripts_lab.yaml", LAB_FILE.replace("- &notify", "- &renamed"))
        err = self.fails("update", "lab_second")
        self.assertIn("&notify", err)
        self.assertIn("lab_second", err)
        self.assertEqual(self.fake.reloads(), [])

    def test_unavailable_entity_after_update_fails_without_touching_the_file(self):
        self.fake.unavailable.add("ui_slug")
        before = self.snapshot()
        self.assertIn("unavailable", self.fails("update", "ui_slug"))
        self.assertEqual(self.snapshot(), before)

    def test_an_edited_anchor_validates_and_reloads_its_users_in_one_reload(self):
        self.put("scripts_lab.yaml", LAB_FILE.replace("message: hi", "message: bye"))
        out = self.ok("update", "lab_first")
        self.assertEqual(out["also_reloaded"], ["lab_second"])
        self.assertEqual(len(self.fake.reloads()), 1)
        self.assertEqual(len(self.fake.validated()), 2)

    def test_a_failing_dependent_is_reported_and_the_file_left_alone(self):
        self.put("scripts_lab.yaml", LAB_FILE.replace("message: hi", "message: bye"))
        self.fake.unavailable.add("lab_second")
        before = self.snapshot()
        err = self.fails("update", "lab_first")
        self.assertIn("lab_second", err)
        self.assertIn("left as you edited it", err)
        self.assertEqual(self.snapshot(), before)

    def test_a_key_renamed_in_place_reports_the_old_script_as_orphaned(self):
        self.put("scripts.yaml", UI_FILE.replace("ui_slug:", "renamed:"))
        self.fake.sticky.add("ui_slug")  # an entity that outlives its config
        out = self.ok("update", "renamed")
        self.assertEqual([o["id"] for o in out["orphaned"]], ["ui_slug"], out)
        self.assertEqual(out["orphaned"][0]["entity_id"], "script.ui_slug")
        self.assertIn("object_id changed in place", out["orphaned_hint"])

    def test_no_orphans_when_nothing_was_renamed(self):
        self.assertNotIn("orphaned", self.ok("update", "ui_slug"))

    def test_the_orphan_check_is_skipped_with_packages_and_notes_lookup_failures(self):
        self.put("scripts.yaml", UI_FILE.replace("ui_slug:", "renamed:"))
        self.fake.sticky.add("ui_slug")
        real = self.tool.ents.state_of

        def flaky(entity_id):
            if entity_id == "script.ui_slug":
                raise RuntimeError("boom")
            return real(entity_id)

        self.tool.ents.state_of = flaky
        self.assertIn("orphan check failed", self.ok("update", "renamed")["note"])
        self.put(
            "configuration.yaml",
            CONFIGURATION.replace(
                "  name: Test", "  name: Test\n  packages: !include_dir_named packages"
            ),
        )
        self.assertIn("orphan check skipped", self.ok("update", "renamed")["note"])

    def test_a_registry_disabled_script_is_present_with_a_note(self):
        self.fake.registry = [
            {
                "entity_id": "script.off",
                "platform": "script",
                "unique_id": "ui_slug",
                "disabled_by": "user",
            }
        ]
        self.fake.states.clear()
        self.tool.ents.reload_id = lambda ident: None
        out = self.ok("update", "ui_slug")
        self.assertEqual(out["entity_id"], "script.off")
        self.assertIn("disabled", out["note"])


class Delete(Base):
    def test_delete_removes_exactly_the_entry_and_its_registry_entry(self):
        before = self.snapshot()
        self.ok("delete", "lab_third")
        self.assertEqual(
            self.read("scripts_lab.yaml"), HEADER + LAB_FIRST + LAB_SECOND + FLOATING
        )
        self.fake.calls.clear()
        out = self.ok("delete", "ui_slug")
        self.assertTrue(out["deleted"] and out["registry_entry_removed"])
        self.assertEqual(self.read("scripts.yaml"), UI_FILE.split("ui_slug:")[0])
        self.assertEqual(self.changed(before), {"scripts_lab.yaml", "scripts.yaml"})
        self.assertNotIn("script.ui_slug", [r["entity_id"] for r in self.fake.registry])
        types = [c.get("type") for c in self.fake.calls]
        self.assertLess(
            max(i for i, t in enumerate(types) if t == "call_service"),
            types.index("config/entity_registry/remove"),
        )

    def test_delete_of_a_middle_entry_keeps_header_and_floating_comment(self):
        self.ok("delete", "lab_second")
        self.assertEqual(
            self.read("scripts_lab.yaml"), HEADER + LAB_FIRST + FLOATING + LAB_THIRD
        )

    def test_delete_of_the_last_entry_of_a_file_leaves_its_comments(self):
        self.ok("delete", "split_one")
        self.assertEqual(self.read("scripts/one.yaml"), "")
        self.put("scripts/one.yaml", "# kept\n\none_more:\n  sequence: []\n")
        self.fake.sync()
        self.ok("delete", "one_more")
        self.assertEqual(self.read("scripts/one.yaml"), "# kept\n\n")
        self.assertIsNone(yaml.safe_load(self.read("scripts/one.yaml")))

    def test_deleting_an_entry_whose_anchor_is_in_use_is_refused(self):
        before = self.snapshot()
        err = self.fails("delete", "lab_first")
        self.assertIn("&notify", err)
        self.assertIn("lab_second", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_failed_confirm_rolls_back_and_keeps_the_registry_entry(self):
        before = self.snapshot()
        self.fake.sticky.add("lab_third")
        err = self.fails("delete", "lab_third")
        self.assertIn("restored the original", err)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("script.lab_third", [r["entity_id"] for r in self.fake.registry])
        self.assertEqual(len(self.fake.reloads()), 2)

    def test_a_restored_placeholder_counts_as_gone(self):
        out = self.ok("delete", "lab_third")
        self.assertTrue(out["registry_entry_removed"])

    def test_delete_by_entity_id(self):
        self.ok("delete", "script.ui_slug")
        self.assertNotIn("ui_slug", self.read("scripts.yaml"))
        self.assertIn("1789900000001", self.read("scripts.yaml"))

    def test_deleting_an_unregistered_entry_just_removes_the_text(self):
        self.put("scripts/two.yaml", "never_loaded:\n  sequence: []\n")
        out = self.ok("delete", "never_loaded")
        self.assertFalse(out["registry_entry_removed"])
        self.assertEqual(self.read("scripts/two.yaml"), "")


class ByteIdentity(Base):
    def test_crlf_files_stay_crlf_through_create_move_delete(self):
        crlf = LAB_FILE.replace("\n", "\r\n")
        self.put("scripts_lab.yaml", crlf)
        self.fake.sync()
        self.ok("create", self.new_input(MULTI), "--to", "scripts_lab.yaml")
        raw = self.read("scripts_lab.yaml")
        self.assertTrue(raw.startswith(crlf))
        self.assertEqual(raw.count("\n"), raw.count("\r\n"))
        self.ok("delete", "multi_two")
        self.ok("delete", "lab_third")
        raw = self.read("scripts_lab.yaml")
        self.assertEqual(raw.count("\n"), raw.count("\r\n"))
        self.assertIn("lab_second:\r\n", raw)

    def test_a_bom_is_kept(self):
        original = "\ufeffone:\n  sequence: []\n".encode()
        self.put("scripts.yaml", original)
        self.fake.sync()
        out = self.ok("create", self.new_input(), "--to", "scripts.yaml")
        with open(self.path("scripts.yaml"), "rb") as f:
            raw = f.read()
        self.assertTrue(raw.startswith(original))
        self.assertEqual(len(yaml.safe_load(raw.decode("utf-8-sig"))), 2)
        self.ok("delete", out["id"])
        with open(self.path("scripts.yaml"), "rb") as f:
            # the blank line create put before the entry goes with it
            self.assertEqual(f.read(), original)
        self.ok("move", "one", "--to", "scripts/x.yaml")
        with open(self.path("scripts.yaml"), "rb") as f:
            self.assertEqual(f.read(), b"\xef\xbb\xbf")

    def test_unicode_line_breaks_do_not_shift_the_ranges(self):
        self.put(
            "scripts.yaml",
            'u1:\n  alias: &x "a\u2028b\u2028c"\n  note: *x\n  sequence: []\n'
            "u2:\n  alias: Two\n  sequence: []\nu3:\n  alias: Three\n  sequence: []\n",
        )
        self.fake.sync()
        self.assertEqual(
            self.ok("get", "u2")["yaml"], "u2:\n  alias: Two\n  sequence: []\n"
        )
        self.assertEqual(self.ok("get", "u3")["first_line"], 8)
        self.ok("delete", "u3")
        self.assertEqual(self.read("scripts.yaml").count("u3"), 0)
        self.ok("move", "u2", "--to", "scripts/x.yaml")
        self.assertEqual(
            self.read("scripts/x.yaml"), "u2:\n  alias: Two\n  sequence: []\n"
        )
        self.assertTrue(self.read("scripts.yaml").endswith("sequence: []\n"))
        self.assertNotIn("u2", self.read("scripts.yaml"))

    def test_a_keep_chomped_scalar_is_unchanged_by_a_create(self):
        text = "k1:\n  alias: K\n  sequence:\n    - action: x\n      data:\n        message: |+\n          keep\n"
        self.put("scripts.yaml", text)
        self.fake.sync()
        message = lambda: yaml.safe_load(self.read("scripts.yaml"))["k1"]["sequence"][
            0
        ]["data"]["message"]
        self.assertEqual(message(), "keep\n")
        self.ok("create", self.new_input(), "--to", "scripts.yaml")
        self.assertEqual(message(), "keep\n")
        self.assertTrue(self.read("scripts.yaml").startswith(text))

    def test_a_file_without_a_final_newline(self):
        self.put("scripts.yaml", "last:\n  sequence: []")
        self.fake.sync()
        self.ok("create", self.new_input(), "--to", "scripts.yaml")
        self.assertTrue(
            self.read("scripts.yaml").startswith("last:\n  sequence: []\n\nnew_one:")
        )
        self.ok("delete", "new_one")
        # the missing final newline create had to add stays
        self.assertEqual(self.read("scripts.yaml"), "last:\n  sequence: []\n")

    def test_a_block_scalar_at_eof_without_newline_keeps_its_last_line(self):
        self.put("scripts.yaml", "a:\n  description: |\n    line one\n    line two")
        self.fake.sync()
        got = self.ok("get", "a")
        self.assertIn("line two", got["yaml"])
        self.assertEqual(got["last_line"], 4)

    def test_a_closing_brace_on_its_own_line_belongs_to_the_entry(self):
        self.put(
            "scripts.yaml",
            "flow:\n  alias: F\n  sequence: [{action: a.b,\n    data: {x: 1}\n  }]\nnext_one:\n  sequence: []\n",
        )
        self.fake.sync()
        self.assertEqual(self.ok("get", "flow")["last_line"], 5)
        self.ok("delete", "flow")
        self.assertEqual(self.read("scripts.yaml"), "next_one:\n  sequence: []\n")


class Unreadable(Base):
    def test_unreadable_files_do_not_stop_other_commands(self):
        os.symlink(self.path("nowhere.yaml"), self.path("scripts/old.yaml"))
        with open(self.path("scripts/binary.yaml"), "wb") as f:
            f.write(b"a: \xff\xfe\n")
        out = self.ok("files")
        split = next(s for s in out["sources"] if s["key"] == "script split")
        rows = {os.path.basename(r["file"]): r for r in split["files"]}
        self.assertIn("error", rows["old.yaml"])
        self.assertIn("error", rows["binary.yaml"])
        self.assertEqual(self.ok("get", "split_one")["id"], "split_one")
        self.assertIn(
            "cannot be read",
            self.fails("create", self.new_input(), "--to", "scripts/old.yaml"),
        )

    def test_a_connection_error_during_confirm_restores_the_file(self):
        before = self.snapshot()

        def dropped(*a, **k):
            raise ConnectionResetError("connection reset by peer")

        self.tool.ents.ha_http = dropped
        err = self.fails("create", self.new_input(), "--to", "scripts_lab.yaml")
        self.assertIn("restored the original", err)
        self.assertIn("connection reset", err)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
