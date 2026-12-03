#!/usr/bin/env python3
"""Unit tests for ha-automation.

Each test builds a small Home Assistant config tree in a temporary directory
and points the tool at it. The connection layer (ha_lib) is replaced by a fake
that reads that tree the way a reload would: after `automation.reload` with an
id, an automation whose id is in some file has an entity, one whose id is gone
has none. Standard library plus PyYAML.

Run: python3 ssh/tests/test_ha_automation.py
"""

import json
import os
import unittest

import entryharness
import yaml

CONFIGURATION = """\
homeassistant:
  name: Test
automation: !include automations.yaml
automation lab: !include automations_lab.yaml
automation split: !include_dir_merge_list automations/
"""

UI_FILE = """\
- id: '1789900000001'
  alias: Porch light
  trigger:
    - platform: state
      entity_id: binary_sensor.porch
  action:
    - service: light.turn_on
      target:
        entity_id: light.porch
- id: ui_slug
  alias: Garage
  trigger:
    - platform: homeassistant
      event: start
  condition: []
  action: []
"""

HEADER = """\
# Header of the lab file.
# Second header line.

"""
LAB_FIRST = """\
# Comment above the first entry
- id: lab_first
  alias: First
  trigger:
    - platform: webhook
      webhook_id: !secret lab_hook
  action:
    - &notify
      service: persistent_notification.create
      data:
        message: hi

"""
LAB_SECOND = """\
# Comment above the second entry
- id: lab_second
  alias: Second
  triggers:
    - trigger: state
      entity_id: sensor.x
  actions:
    - *notify

"""
FLOATING = """\
# Floating comment, a blank line above the entry

"""
LAB_THIRD = """\
- id: lab_third
  alias: Third
  triggers: []
  actions: []
"""
LAB_FILE = HEADER + LAB_FIRST + LAB_SECOND + FLOATING + LAB_THIRD

SPLIT_ONE = """\
- id: split_one
  alias: Split one
  triggers: []
  actions: []
"""
SECRETS = "lab_hook: SUPERSECRETVALUE\nother: 1\n"

NEW_AUTOMATION = """\
alias: New one
triggers:
  - trigger: homeassistant
    event: start
actions:
  - action: persistent_notification.create
    data:
      message: hello
"""


class Loader(yaml.SafeLoader):
    """Reads a config file the way HA would, tags becoming plain strings."""


Loader.add_multi_constructor("!", lambda loader, suffix, node: f"<{suffix}>")


class FakeHA(entryharness.FakeHA):
    domain = "automation"
    invalid_key = "triggers"

    def ids(self):
        found = set()
        for base, _, names in os.walk(self.root):
            for name in names:
                if name.endswith(".yaml") and name not in (
                    "configuration.yaml",
                    "secrets.yaml",
                ):
                    with open(os.path.join(base, name)) as f:
                        try:
                            data = yaml.load(f.read(), Loader)
                        except yaml.YAMLError:
                            continue
                    for item in data if isinstance(data, list) else [data]:
                        if isinstance(item, dict) and item.get("id") is not None:
                            found.add(str(item["id"]))
        return found

    def reload(self, command):
        ident = command["service_data"]["id"]
        if ident in self.ids():
            self.load(ident)
        else:
            self.vanish(ident)


class Base(entryharness.Base):
    tool_name = "ha-automation"
    fake_class = FakeHA
    default_input = NEW_AUTOMATION
    files = {
        "configuration.yaml": CONFIGURATION,
        "automations.yaml": UI_FILE,
        "automations_lab.yaml": LAB_FILE,
        "automations/one.yaml": SPLIT_ONE,
        "secrets.yaml": SECRETS,
    }


class Shared(entryharness.SharedTests, Base):
    pass


class Discovery(Base):
    def test_files_lists_every_source_with_counts(self):
        out = self.ok("files")
        by_key = {s["key"]: s for s in out["sources"]}
        self.assertEqual(out["total_entries"], 6)
        self.assertEqual(by_key["automation"]["entries"], 2)
        self.assertEqual(by_key["automation"]["tag"], "!include")
        self.assertEqual(by_key["automation lab"]["entries"], 3)
        self.assertEqual(by_key["automation split"]["entries"], 1)
        self.assertEqual(by_key["automation split"]["tag"], "!include_dir_merge_list")
        self.assertTrue(all(s["writable"] for s in out["sources"]))
        self.assertEqual(out["warnings"], [])

    def test_empty_directory_is_a_source(self):
        os.remove(self.path("automations/one.yaml"))
        out = self.ok("files")
        split = next(s for s in out["sources"] if s["key"] == "automation split")
        self.assertEqual(split["entries"], 0)
        self.assertEqual(split["files"], [])

    def test_dir_list_is_read_only_and_readable(self):
        self.put(
            "configuration.yaml",
            CONFIGURATION + "automation each: !include_dir_list singles/\n",
        )
        self.put(
            "singles/a.yaml", "id: single_a\nalias: A\ntriggers: []\nactions: []\n"
        )
        out = self.ok("files")
        each = next(s for s in out["sources"] if s["key"] == "automation each")
        self.assertEqual(each["entries"], 1)
        self.assertFalse(each["writable"])
        got = self.ok("get", "single_a")
        self.assertIn("id: single_a", got["yaml"])
        err = self.fails("delete", "single_a")
        self.assertIn("read-only", err)
        self.assertTrue(os.path.exists(self.path("singles/a.yaml")))

    def test_named_tag_is_reported_as_broken(self):
        self.put(
            "configuration.yaml",
            CONFIGURATION + "automation named: !include_dir_named named/\n",
        )
        out = self.ok("files")
        self.assertTrue(
            any("not valid automation config" in w for w in out["warnings"])
        )

    def test_ignored_files_in_a_merge_directory_are_named(self):
        self.put("automations/mapping.yaml", "id: lonely\nalias: X\n")
        self.put("automations/old.yml", "- id: old_yml\n")
        self.put("automations/.hidden.yaml", "- id: hidden\n")
        self.put("automations/.dotdir/x.yaml", "- id: in_dot_dir\n")
        out = self.ok("files")
        warnings = "\n".join(out["warnings"])
        self.assertIn("mapping.yaml: top level is not a list", warnings)
        self.assertIn("old.yml", warnings)
        self.assertIn(".hidden.yaml", warnings)
        self.assertIn(".dotdir", warnings)
        self.assertEqual(self.ok("files")["total_entries"], 6)

    def test_missing_id_and_duplicate_ids_warn(self):
        self.put("automations/two.yaml", "- alias: No id\n- id: ui_slug\n")
        out = self.ok("files")
        warnings = "\n".join(out["warnings"])
        self.assertIn("has no id", warnings)
        self.assertIn("id ui_slug occurs 2 times", warnings)
        err = self.fails("get", "ui_slug")
        self.assertIn("ambiguous", err)

    def test_sources_found_without_a_hardcoded_list(self):
        self.put(
            "configuration.yaml",
            "automation weird name: !include some/where.yaml\n",
        )
        self.put("some/where.yaml", "- id: far_away\n  alias: Far\n")
        out = self.ok("files")
        self.assertEqual(out["total_entries"], 1)
        self.assertEqual(self.ok("get", "far_away")["id"], "far_away")


class Get(Base):
    def test_get_prints_the_entry_as_written_with_its_comment(self):
        got = self.ok("get", "lab_first")
        self.assertEqual(got["id"], "lab_first")
        self.assertEqual(got["file"], self.path("automations_lab.yaml"))
        self.assertTrue(
            got["yaml"].startswith("# Comment above the first entry\n- id:")
        )
        self.assertIn("webhook_id: !secret lab_hook", got["yaml"])
        self.assertNotIn("Header of the lab file", got["yaml"])
        lines = self.read("automations_lab.yaml").split("\n")
        first, last = got["first_line"], got["last_line"]
        self.assertEqual("\n".join(lines[first - 1 : last]) + "\n", got["yaml"])

    def test_comment_after_a_blank_line_is_not_owned(self):
        got = self.ok("get", "lab_third")
        self.assertTrue(got["yaml"].startswith("- id: lab_third"))
        second = self.ok("get", "lab_second")
        self.assertNotIn("Floating comment", second["yaml"])

    def test_text_form_has_a_header_line_and_the_raw_lines(self):
        first, rest = self.text("get", "ui_slug").split("\n", 1)
        self.assertEqual(
            first,
            f"# ha-automation: {self.path('automations.yaml')}:10-16",
        )
        self.assertTrue(rest.startswith("- id: ui_slug\n"))

    def test_get_by_entity_id_goes_through_the_registry(self):
        got = self.ok("get", "automation.ui_slug")
        self.assertEqual(got["id"], "ui_slug")
        self.assertEqual(got["entity_id"], "automation.ui_slug")

    def test_unknown_id(self):
        self.assertIn("no automation with id nope", self.fails("get", "nope"))


class Create(Base):
    def test_create_appends_after_the_last_entry_and_changes_nothing_else(self):
        before = self.snapshot()
        out = self.ok("create", self.new_input(), "--to", "automations_lab.yaml")
        after = self.snapshot()
        changed = {k for k in after if after[k] != before.get(k)}
        self.assertEqual(changed, {"automations_lab.yaml"})
        old, new = before["automations_lab.yaml"], after["automations_lab.yaml"]
        self.assertTrue(new.startswith(old))
        ident = out["id"]
        self.assertRegex(ident, r"^\d{13}$")
        self.assertEqual(
            new[len(old) :].decode(),
            f'\n- id: "{ident}"\n  alias: New one\n  triggers:\n    - trigger: homeassistant\n'
            "      event: start\n  actions:\n    - action: persistent_notification.create\n"
            "      data:\n        message: hello\n",
        )
        self.assertTrue(new.startswith(HEADER.encode()))
        self.assertEqual(out["entity_id"], "automation." + ident)
        self.assertEqual(self.fake.reloads(), [{"id": ident}])
        self.assertIn("ha core check", out["hint"])

    def test_create_keeps_the_target_files_indentation(self):
        self.put(
            "automations_lab.yaml",
            "  - id: indented\n    alias: Indented\n    triggers: []\n    actions: []\n",
        )
        self.ok("create", self.new_input(), "--to", "automations_lab.yaml")
        text = self.read("automations_lab.yaml")
        self.assertIn('\n\n  - id: "', text)
        self.assertIn(
            "\n    alias: New one\n    triggers:\n      - trigger: homeassistant\n",
            text,
        )

    def test_input_may_be_a_one_item_list_and_keeps_its_comments(self):
        text = "# why this exists\n- alias: Listed\n  triggers: []\n  actions: []\n"
        self.ok("create", self.new_input(text), "--to", "automations_lab.yaml")
        new = self.read("automations_lab.yaml")
        self.assertIn("\n\n# why this exists\n- id:", new)

    def test_slug_in_the_input_is_kept_and_quoted(self):
        text = "alias: Slugged\nid: my_slug\ntriggers: []\nactions: []\n"
        out = self.ok("create", self.new_input(text), "--to", "automations_lab.yaml")
        self.assertEqual(out["id"], "my_slug")
        self.assertIn('  id: "my_slug"\n', self.read("automations_lab.yaml"))

    def test_duplicate_id_is_refused_and_nothing_is_written(self):
        before = self.snapshot()
        text = "id: lab_first\nalias: Dup\ntriggers: []\nactions: []\n"
        err = self.fails("create", self.new_input(text), "--to", "automations_lab.yaml")
        self.assertIn("already exists", err)
        after = self.snapshot()
        self.assertEqual(before, after)

    def test_new_file_in_a_merge_directory_is_a_one_entry_list(self):
        before = self.snapshot()
        out = self.ok("create", self.new_input(), "--to", "automations/sub/fresh.yaml")
        text = self.read("automations/sub/fresh.yaml")
        self.assertTrue(text.startswith(f'- id: "{out["id"]}"\n  alias: New one\n'))
        after = self.snapshot()
        for rel, raw in before.items():
            self.assertEqual(after[rel], raw, rel)
        files = self.ok("files")
        split = next(s for s in files["sources"] if s["key"] == "automation split")
        self.assertEqual(split["entries"], 2)

    def test_create_into_an_empty_flow_list_replaces_it(self):
        self.put("automations.yaml", "[]\n")
        self.ok("create", self.new_input(), "--to", "automations.yaml")
        text = self.read("automations.yaml")
        self.assertTrue(text.startswith('- id: "'))
        self.assertNotIn("[]", text)

    def test_refused_targets(self):
        self.put("elsewhere.yaml", "- id: x\n")
        self.put(
            "configuration.yaml",
            CONFIGURATION + "automation each: !include_dir_list singles/\n",
        )
        self.put("singles/a.yaml", "id: single_a\nalias: A\n")
        self.put("automations/exists.yaml", "id: mapping\nalias: M\n")
        before = self.snapshot()
        cases = {
            "elsewhere.yaml": "outside every automation include",
            "scripts.yaml": "outside every automation include",
            "singles/new.yaml": "read-only",
            "automations/new.yml": ".yml",
            "automations/.new.yaml": "dot",
            "automations/sub/.x/new.yaml": "dot",
            "automations/secrets.yaml": "secrets.yaml",
            "automations/exists.yaml": "does not read automations",
        }
        for target, word in cases.items():
            err = self.fails("create", self.new_input(), "--to", target)
            self.assertIn(word, err, target)
        # a directory include exists, so the hint names it
        err = self.fails("create", self.new_input(), "--to", "elsewhere.yaml")
        self.assertIn("`automations/`", err)
        self.assertNotIn("To register a directory", err)
        self.assertEqual(before, self.snapshot())

    def test_refusal_without_a_directory_include_says_how_to_add_one(self):
        lines = CONFIGURATION.splitlines(keepends=True)
        self.put(
            "configuration.yaml",
            "".join(l for l in lines if "!include_dir_merge_list" not in l),
        )
        err = self.fails("create", self.new_input(), "--to", "elsewhere.yaml")
        self.assertIn("To register a directory", err)
        self.assertIn("!include_dir_merge_list", err)

    def test_input_that_is_not_an_automation(self):
        for text in ("just a string\n", "{alias: x}\n", "[]\n", "- just\n- strings\n"):
            self.fails("create", self.new_input(text), "--to", "automations_lab.yaml")

    def test_failed_confirm_restores_an_existing_file(self):
        before = self.snapshot()
        text = "id: will_break\nalias: B\ntriggers: []\nactions: []\n"
        self.fake.unavailable.add("will_break")
        err = self.fails("create", self.new_input(text), "--to", "automations_lab.yaml")
        self.assertIn("restored the original", err)
        self.assertIn("unavailable", err)
        after = self.snapshot()
        self.assertEqual(before, after)
        # the id was reloaded again after the restore
        self.assertEqual(self.fake.reloads(), [{"id": "will_break"}] * 2)
        # HA registers a failing new id anyway; the rollback removes that row
        self.assertIn("removed the registry entry automation.will_break", err)
        self.assertFalse(
            any(r["unique_id"] == "will_break" for r in self.fake.registry)
        )

    def test_failed_delete_keeps_the_registry_entry(self):
        self.fake.sticky.add("lab_first")
        self.fails("delete", "lab_first")
        self.assertTrue(any(r["unique_id"] == "lab_first" for r in self.fake.registry))

    def test_failed_confirm_removes_a_file_create_made(self):
        text = "id: will_break\nalias: B\ntriggers: []\nactions: []\n"
        self.fake.unavailable.add("will_break")
        err = self.fails(
            "create", self.new_input(text), "--to", "automations/made.yaml"
        )
        self.assertIn("restored the original", err)
        self.assertFalse(os.path.exists(self.path("automations/made.yaml")))
        self.assertEqual(os.listdir(self.path("automations")), ["one.yaml"])

    def test_validation_failure_writes_nothing(self):
        before = self.snapshot()
        self.fake.invalid = "bad trigger"
        err = self.fails("create", self.new_input(), "--to", "automations_lab.yaml")
        self.assertIn("bad trigger", err)
        after = self.snapshot()
        self.assertEqual(before, after)
        self.assertEqual(self.fake.reloads(), [])

    def test_no_stray_temp_file_is_left_next_to_the_target(self):
        self.ok("create", self.new_input(), "--to", "automations/fresh.yaml")
        self.assertEqual(
            sorted(os.listdir(self.path("automations"))), ["fresh.yaml", "one.yaml"]
        )


MULTI = """\
# Header of the input.
# Second header line.

# Above the first.
- alias: One
  id: multi_one
  triggers: []
  actions:
    - &ping
      action: persistent_notification.create
      data:
        message: hi

# Between the two.
- alias: Two
  triggers: []
  actions:
    - *ping
"""


class MultiCreate(Base):
    def made(self, out):
        return [c["id"] for c in out["created"]]

    def test_several_entries_keep_header_comments_and_blank_lines(self):
        before = self.snapshot()
        out = self.ok("create", self.new_input(MULTI), "--to", "automations_lab.yaml")
        self.assertEqual(out["file"], self.path("automations_lab.yaml"))
        self.assertEqual(self.made(out)[0], "multi_one")
        two = self.made(out)[1]
        self.assertRegex(two, r"^\d{13}$")
        self.assertNotEqual(two, "multi_one")
        old = before["automations_lab.yaml"].decode()
        new = self.read("automations_lab.yaml")
        self.assertTrue(new.startswith(old + "\n# Header of the input.\n"))
        self.assertEqual(
            new[len(old) :],
            MULTI.replace("id: multi_one", 'id: "multi_one"')
            .replace("- alias: Two\n", f'- id: "{two}"\n  alias: Two\n')
            .join(["\n", ""]),
        )
        after = self.snapshot()
        self.assertEqual(
            {k for k in after if after[k] != before.get(k)}, {"automations_lab.yaml"}
        )
        self.assertEqual(self.fake.reloads(), [{"id": "multi_one"}, {"id": two}])
        first = out["created"][0]
        self.assertEqual(first["entity_id"], "automation.multi_one")
        lines = new.split("\n")
        self.assertTrue(lines[first["first_line"] - 1].startswith("# Above the first"))
        self.assertNotIn("alias", out)

    def test_header_goes_to_the_top_of_a_new_file(self):
        out = self.ok("create", self.new_input(MULTI), "--to", "automations/multi.yaml")
        text = self.read("automations/multi.yaml")
        self.assertTrue(text.startswith("# Header of the input.\n# Second header"))
        self.assertEqual(len(yaml.safe_load(text)), 2)
        self.assertEqual(len(out["created"]), 2)

    def test_a_target_with_only_comments_keeps_them_above_the_entries(self):
        self.put("automations/notes.yaml", "# Notes about this file\n")
        self.fake.sync()
        self.ok("create", self.new_input(MULTI), "--to", "automations/notes.yaml")
        text = self.read("automations/notes.yaml")
        self.assertTrue(
            text.startswith("# Notes about this file\n\n# Header of the input.\n")
        )
        self.assertEqual(len(yaml.safe_load(text)), 2)

    def test_the_target_keeps_its_own_indentation(self):
        self.put(
            "automations_lab.yaml",
            "  - id: indented\n    alias: Indented\n    triggers: []\n    actions: []\n",
        )
        self.ok("create", self.new_input(MULTI), "--to", "automations_lab.yaml")
        text = self.read("automations_lab.yaml")
        self.assertIn(
            '\n  # Above the first.\n  - alias: One\n    id: "multi_one"\n    triggers: []\n',
            text,
        )
        self.assertIn("\n  # Between the two.\n  - id:", text)
        self.assertEqual(len(yaml.safe_load(text)), 3)

    def test_an_anchor_defined_in_one_entry_works_in_another(self):
        self.ok("create", self.new_input(MULTI), "--to", "automations/multi.yaml")
        loaded = yaml.safe_load(self.read("automations/multi.yaml"))
        self.assertEqual(loaded[0]["actions"], loaded[1]["actions"])
        header = self.text("get", "multi_one").split("\n", 1)[0]
        self.assertIn("defines anchors used by", header)

    def test_one_bad_entry_writes_nothing_and_is_named(self):
        text = MULTI + (
            "- id: needs_secret\n  alias: S\n  triggers:\n    - trigger: webhook\n"
            "      webhook_id: !secret not_there\n  actions: []\n"
        )
        before = self.snapshot()
        err = self.fails("create", self.new_input(text), "--to", "automations_lab.yaml")
        self.assertIn("needs_secret", err)
        self.assertIn("not_there", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_home_assistant_rejecting_one_entry_writes_nothing(self):
        self.fake.invalid = "bad trigger"
        before = self.snapshot()
        err = self.fails(
            "create", self.new_input(MULTI), "--to", "automations_lab.yaml"
        )
        self.assertIn("bad trigger", err)
        self.assertEqual(self.snapshot(), before)

    def test_ids_must_be_unique_within_the_input_and_across_files(self):
        before = self.snapshot()
        twice = "- id: same\n  alias: A\n- id: same\n  alias: B\n"
        self.assertIn(
            "occurs twice",
            self.fails("create", self.new_input(twice), "--to", "automations_lab.yaml"),
        )
        taken = "- id: fresh_one\n  alias: A\n- id: ui_slug\n  alias: B\n"
        self.assertIn(
            "ui_slug already exists",
            self.fails("create", self.new_input(taken), "--to", "automations_lab.yaml"),
        )
        self.assertEqual(self.snapshot(), before)

    def test_an_alias_without_its_anchor_is_refused(self):
        text = "- id: lonely\n  alias: L\n  actions:\n    - *ping\n"
        err = self.fails("create", self.new_input(text), "--to", "automations_lab.yaml")
        self.assertIn("&ping", err)

    def test_failed_reload_restores_the_file_and_drops_every_new_row(self):
        self.fake.unavailable.add("multi_one")
        before = self.snapshot()
        err = self.fails(
            "create", self.new_input(MULTI), "--to", "automations_lab.yaml"
        )
        self.assertIn("restored the original", err)
        self.assertEqual(self.snapshot(), before)
        rows = {r["unique_id"] for r in self.fake.registry}
        self.assertNotIn("multi_one", rows)
        self.assertEqual(len([r for r in rows if r.isdigit() and len(r) == 13]), 1)
        self.assertIn("removed the registry entry automation.multi_one", err)
        reloaded = [r["id"] for r in self.fake.reloads()]
        self.assertEqual(reloaded[:2], reloaded[2:])

    def test_a_row_that_existed_before_is_never_dropped(self):
        self.fake.registry.append(
            {
                "entity_id": "automation.multi_one",
                "platform": "automation",
                "unique_id": "multi_one",
            }
        )
        self.fake.unavailable.add("multi_one")
        self.fails("create", self.new_input(MULTI), "--to", "automations_lab.yaml")
        self.assertIn("multi_one", {r["unique_id"] for r in self.fake.registry})

    def test_a_single_entry_list_keeps_the_single_entry_output(self):
        out = self.ok(
            "create",
            self.new_input("- alias: Solo\n  triggers: []\n  actions: []\n"),
            "--to",
            "automations_lab.yaml",
        )
        self.assertEqual(
            list(out),
            ["id", "entity_id", "file", "first_line", "last_line", "hint"],
        )


COMMENTED = "# Header of c.\n\n# Owned by the entry.\n- id: with_comment\n  alias: C\n"


class Move(Base):
    def moved_calls(self, kind):
        return [c for c in self.fake.calls if c.get("type") == kind]

    def test_move_to_a_new_file_takes_the_entry_with_its_comments(self):
        self.put("automations/c.yaml", COMMENTED)
        self.fake.sync()
        before = self.snapshot()
        out = self.ok("move", "with_comment", "--to", "automations/sub/d.yaml")
        self.assertEqual(
            self.read("automations/sub/d.yaml"), COMMENTED.split("\n\n", 1)[1]
        )
        self.assertEqual(self.read("automations/c.yaml"), "# Header of c.\n\n")
        after = self.snapshot()
        changed = {k for k in after if after[k] != before.get(k)}
        self.assertEqual(changed, {"automations/c.yaml", "automations/sub/d.yaml"})
        self.assertEqual(out["id"], "with_comment")
        self.assertEqual(out["entity_id"], "automation.with_comment")
        self.assertEqual(out["file"], self.path("automations/sub/d.yaml"))
        self.assertEqual(out["moved_from"], self.path("automations/c.yaml"))
        self.assertEqual((out["first_line"], out["last_line"]), (1, 3))
        self.assertIn("no entries left", out["note"])
        self.assertEqual(self.fake.reloads(), [{"id": "with_comment"}])
        self.assertEqual(self.moved_calls("config/entity_registry/remove"), [])

    def test_move_into_an_existing_file_appends_in_its_style(self):
        self.put(
            "automations/c.yaml",
            "  - id: indented\n    alias: Indented\n    triggers: []\n    actions: []\n",
        )
        self.fake.sync()
        out = self.ok("move", "lab_third", "--to", "automations/c.yaml")
        text = self.read("automations/c.yaml")
        self.assertTrue(
            text.endswith(
                "\n  - id: lab_third\n    alias: Third\n    triggers: []\n    actions: []\n"
            )
        )
        self.assertNotIn("lab_third", self.read("automations_lab.yaml"))
        self.assertNotIn("note", out)
        # only the entry's own lines moved
        self.assertEqual(
            self.read("automations_lab.yaml"),
            HEADER + LAB_FIRST + LAB_SECOND + FLOATING,
        )

    def test_the_id_is_kept_as_written(self):
        self.ok("move", "ui_slug", "--to", "automations/x.yaml")
        self.assertTrue(self.read("automations/x.yaml").startswith("- id: ui_slug\n"))
        self.assertIn("1789900000001", self.read("automations.yaml"))

    def test_moving_to_the_same_file_is_refused(self):
        before = self.snapshot()
        err = self.fails("move", "lab_third", "--to", "automations_lab.yaml")
        self.assertIn("already in", err)
        self.assertEqual(self.snapshot(), before)

    def test_anchors_shared_with_another_entry_refuse_the_move(self):
        before = self.snapshot()
        err = self.fails("move", "lab_second", "--to", "automations/x.yaml")
        self.assertIn("&notify", err)
        self.assertIn("lab_first", err)
        err = self.fails("move", "lab_first", "--to", "automations/x.yaml")
        self.assertIn("lab_second", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_failed_check_restores_both_files_and_keeps_the_registry_entry(self):
        before = self.snapshot()
        self.fake.unavailable.add("lab_third")
        err = self.fails("move", "lab_third", "--to", "automations/x.yaml")
        self.assertIn("restored the original", err)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("lab_third", {r["unique_id"] for r in self.fake.registry})
        self.assertEqual(self.moved_calls("config/entity_registry/remove"), [])
        self.assertEqual(self.fake.reloads(), [{"id": "lab_third"}] * 2)

    def test_both_files_are_checked_before_either_is_written(self):
        before = self.snapshot()
        self.fake.invalid = "bad trigger"
        err = self.fails("move", "lab_third", "--to", "automations/x.yaml")
        self.assertIn("bad trigger", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_the_target_is_written_before_the_source(self):
        order = []
        real = self.tool.ents.atomic_write
        self.tool.ents.atomic_write = lambda path, raw: (
            order.append(path),
            real(path, raw),
        )[1]
        self.ok("move", "lab_third", "--to", "automations/x.yaml")
        self.assertEqual(
            order,
            [self.path("automations/x.yaml"), self.path("automations_lab.yaml")],
        )

    def test_read_only_source_and_target_are_refused(self):
        self.put(
            "configuration.yaml",
            CONFIGURATION + "automation each: !include_dir_list singles/\n",
        )
        self.put("singles/a.yaml", "id: single_a\nalias: A\n")
        self.fake.sync()
        before = self.snapshot()
        self.assertIn(
            "read-only", self.fails("move", "single_a", "--to", "automations/x.yaml")
        )
        self.assertIn(
            "read-only", self.fails("move", "lab_third", "--to", "singles/new.yaml")
        )
        self.assertIn(
            "outside every automation include",
            self.fails("move", "lab_third", "--to", "elsewhere.yaml"),
        )
        self.assertEqual(self.snapshot(), before)

    def test_move_by_entity_id(self):
        out = self.ok("move", "automation.lab_third", "--to", "automations/x.yaml")
        self.assertEqual(out["id"], "lab_third")


class IdForms(Base):
    """How the id of a created automation is rewritten, by the way it is written."""

    def created(self, id_lines):
        text = f"alias: X\n{id_lines}triggers: []\nactions: []\n"
        out = self.ok("create", self.new_input(text), "--to", "automations_lab.yaml")
        entries = yaml.load(self.read("automations_lab.yaml"), Loader)
        self.assertEqual(entries[-1]["id"], out["id"])
        self.assertEqual(entries[-1]["alias"], "X")
        return out["id"], self.read("automations_lab.yaml").split("\n\n")[-1]

    def test_an_empty_id_gets_the_new_one_after_the_colon(self):
        ident, text = self.created("id:\n")
        self.assertRegex(ident, r"^\d{13}$")
        self.assertEqual(text.split("\n")[1], f'  id: "{ident}"')

    def test_an_empty_id_with_a_comment_keeps_the_comment(self):
        ident, text = self.created("id: # generated\n")
        self.assertIn(f'id: "{ident}" # generated\n', text)

    def test_a_trailing_comment_stays(self):
        ident, text = self.created("id: my_one # keep me\n")
        self.assertEqual(ident, "my_one")
        self.assertIn('id: "my_one" # keep me\n', text)

    def test_a_single_quoted_id_is_rewritten_in_double_quotes(self):
        ident, text = self.created("id: 'my_two'\n")
        self.assertEqual(ident, "my_two")
        self.assertIn('id: "my_two"\n', text)

    def test_a_double_quoted_id_stays_double_quoted(self):
        ident, text = self.created('id: "my_two"\n')
        self.assertEqual(ident, "my_two")
        self.assertIn('id: "my_two"\n', text)

    def test_an_anchored_id_is_replaced_whole(self):
        ident, text = self.created("id: &ident my_three\n")
        self.assertEqual(ident, "my_three")
        self.assertIn('id: "my_three"\n', text)
        self.assertNotIn("&ident", text)

    def test_an_id_value_on_the_next_line(self):
        ident, text = self.created("id:\n  my_four\n")
        self.assertEqual(ident, "my_four")
        self.assertNotIn("\n  my_four", text)

    def test_a_number_stays_a_string_id(self):
        ident, text = self.created("id: 1700000000001\n")
        self.assertEqual(ident, "1700000000001")
        self.assertIn('id: "1700000000001"\n', text)


class Values(Base):
    """Block scalars and the guard that stops a rewrite from changing a value."""

    KEEP = "- id: keepy\n  alias: K\n  triggers: []\n  actions: []\n  description: |+\n    hi\n\n\n"
    AFTER = "- id: after\n  alias: A\n  triggers: []\n  actions: []\n  description: |\n    tail\n"
    WS = "- id: w_one\n  alias: W\n  triggers: []\n  actions: []\n  description: |\n    first\n      \n    second\n"
    NONL = "- id: last\n  alias: L\n  triggers: []\n  actions: []\n  description: |\n    last"

    def entries(self, rel):
        return {e["id"]: e for e in (yaml.load(self.read(rel), Loader) or [])}

    def put_fake(self, rel, text):
        self.put(rel, text)
        self.fake.sync()

    def test_a_keep_scalar_takes_its_trailing_blank_lines_along_on_a_move(self):
        self.put_fake("automations/k.yaml", self.KEEP)
        self.ok("move", "keepy", "--to", "automations/x.yaml")
        self.assertEqual(
            self.entries("automations/x.yaml")["keepy"]["description"], "hi\n\n\n"
        )
        self.assertEqual(self.read("automations/k.yaml"), "")

    def test_a_keep_scalar_followed_by_an_entry_moves_whole(self):
        self.put_fake("automations/k.yaml", self.KEEP + self.AFTER)
        self.ok("move", "keepy", "--to", "automations/x.yaml")
        self.assertEqual(
            self.entries("automations/x.yaml")["keepy"]["description"], "hi\n\n\n"
        )
        self.assertEqual(
            self.entries("automations/k.yaml")["after"]["description"], "tail\n"
        )
        self.ok("move", "after", "--to", "automations/x.yaml")
        found = self.entries("automations/x.yaml")
        self.assertEqual(found["keepy"]["description"], "hi\n\n\n")
        self.assertEqual(found["after"]["description"], "tail\n")

    def test_an_entry_appended_after_a_keep_scalar_leaves_it_alone(self):
        self.put_fake("automations/t.yaml", self.KEEP)
        self.ok("move", "lab_third", "--to", "automations/t.yaml")
        found = self.entries("automations/t.yaml")
        self.assertEqual(found["keepy"]["description"], "hi\n\n\n")
        self.assertIn("lab_third", found)

    def test_create_keeps_the_trailing_blank_lines_of_a_keep_scalar(self):
        self.ok(
            "create",
            self.new_input(self.KEEP + self.AFTER),
            "--to",
            "automations/x.yaml",
        )
        found = self.entries("automations/x.yaml")
        self.assertEqual(found["keepy"]["description"], "hi\n\n\n")
        self.assertEqual(found["after"]["description"], "tail\n")

    def test_delete_around_a_keep_scalar_leaves_its_value(self):
        self.put_fake("automations/k.yaml", self.KEEP + self.AFTER)
        self.ok("delete", "after")
        self.assertEqual(
            self.entries("automations/k.yaml")["keepy"]["description"], "hi\n\n\n"
        )

    def test_create_keeps_a_whitespace_only_line_inside_a_block_scalar(self):
        self.put_fake(
            "automations/t.yaml",
            "  - id: indented\n    alias: I\n    triggers: []\n    actions: []\n",
        )
        self.ok("create", self.new_input(self.WS), "--to", "automations/t.yaml")
        found = self.entries("automations/t.yaml")
        self.assertEqual(found["w_one"]["description"], "first\n  \nsecond\n")

    def test_move_keeps_a_whitespace_only_line_inside_a_block_scalar(self):
        self.put_fake(
            "automations/k.yaml",
            self.WS,
        )
        self.put_fake(
            "automations/t.yaml",
            "  - id: indented\n    alias: I\n    triggers: []\n    actions: []\n",
        )
        self.ok("move", "w_one", "--to", "automations/t.yaml")
        found = self.entries("automations/t.yaml")
        self.assertEqual(found["w_one"]["description"], "first\n  \nsecond\n")

    def test_a_file_without_a_final_newline_that_ends_in_a_block_scalar(self):
        self.put_fake("automations/n.yaml", self.NONL)
        before = self.snapshot()
        err = self.fails("create", self.new_input(), "--to", "automations/n.yaml")
        self.assertIn("final newline", err)
        self.assertIn("last", err)
        err = self.fails("move", "lab_third", "--to", "automations/n.yaml")
        self.assertIn("final newline", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_the_guard_stops_a_create_that_changes_an_untouched_entry(self):
        real = self.tool.ents.append_text
        self.tool.ents.append_text = lambda fi, lines, eol: real(
            fi, lines, eol
        ).replace("alias: Third", "alias: Changed")
        before = self.snapshot()
        err = self.fails("create", self.new_input(), "--to", "automations_lab.yaml")
        self.assertIn("lab_third would change", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_the_guard_stops_a_create_that_changes_a_new_entry(self):
        real = self.tool.ents.append_text
        self.tool.ents.append_text = lambda fi, lines, eol: real(
            fi, lines, eol
        ).replace("New one", "Another")
        before = self.snapshot()
        err = self.fails("create", self.new_input(), "--to", "automations_lab.yaml")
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
        err = self.fails("move", "lab_third", "--to", "automations/x.yaml")
        self.assertIn("would change", err)
        self.assertEqual(self.snapshot(), before)

    def test_the_guard_stops_a_move_that_changes_the_target(self):
        self.put_fake("automations/t.yaml", self.AFTER)
        real = self.tool.ents.append_text
        self.tool.ents.append_text = lambda fi, lines, eol: real(
            fi, lines, eol
        ).replace("tail", "tale")
        before = self.snapshot()
        err = self.fails("move", "lab_third", "--to", "automations/t.yaml")
        self.assertIn("after would change", err)
        self.assertEqual(self.snapshot(), before)

    def test_the_guard_stops_a_move_that_changes_the_moved_entry(self):
        real = self.tool.ents.append_text
        self.tool.ents.append_text = lambda fi, lines, eol: real(
            fi, lines, eol
        ).replace("alias: Third", "alias: Changed")
        before = self.snapshot()
        err = self.fails("move", "lab_third", "--to", "automations/x.yaml")
        self.assertIn("would not keep its value", err)
        self.assertEqual(self.snapshot(), before)

    def test_entries_without_an_id_are_compared_by_position(self):
        self.put_fake("automations/n.yaml", "- alias: NOID_A\n- alias: NOID_B\n")
        real = self.tool.ents.append_text
        self.tool.ents.append_text = lambda fi, lines, eol: real(
            fi, lines, eol
        ).replace("NOID_B", "NOID_X")
        err = self.fails("create", self.new_input(), "--to", "automations/n.yaml")
        self.assertIn("number 2", err)


class DocumentMarkers(Base):
    """Files that hold a `---` line, comments, or a closing `...`."""

    def entries(self, text):
        return [i for i in yaml.load(text, Loader) or []]

    ONE = "- id: one_x\n  alias: X\n  triggers: []\n  actions: []\n"
    TWO = "- id: two_y\n  alias: Y\n  triggers: []\n  actions: []\n"

    def test_a_file_of_only_a_document_start_is_an_empty_writable_file(self):
        for text in (
            "---\n",
            "---\n# only a comment\n\n",
            "--- # note\n",
            "---\n...\n",
        ):
            self.put("automations/m.yaml", text)
            self.fake.sync()
            files = self.ok("files")
            self.assertEqual(files["warnings"], [], text)
            self.assertTrue(all(s["writable"] for s in files["sources"]), text)
            self.ok("create", self.new_input(self.ONE), "--to", "automations/m.yaml")
            new = self.read("automations/m.yaml")
            self.assertTrue(
                new.startswith(text.split("...")[0].rstrip("\n") + "\n"), text
            )
            self.assertEqual(len(self.entries(new)), 1, text)
            self.ok("delete", "one_x")

    def test_the_last_entry_can_leave_and_the_file_stays_usable(self):
        self.put("automations/m.yaml", "---\n# kept\n\n" + self.ONE)
        self.fake.sync()
        self.ok("move", "one_x", "--to", "automations/n.yaml")
        self.assertEqual(self.read("automations/m.yaml"), "---\n# kept\n\n")
        self.ok("move", "one_x", "--to", "automations/m.yaml")
        self.assertTrue(self.read("automations/m.yaml").startswith("---\n# kept\n\n"))
        self.ok("delete", "one_x")
        self.assertEqual(self.read("automations/m.yaml"), "---\n# kept\n\n")
        self.ok("create", self.new_input(self.TWO), "--to", "automations/m.yaml")

    def test_entries_after_a_document_start_stay_after_it(self):
        for start in ("---\n", "--- # note\n"):
            self.put("automations/m.yaml", start + self.ONE)
            self.fake.sync()
            self.ok("create", self.new_input(self.TWO), "--to", "automations/m.yaml")
            new = self.read("automations/m.yaml")
            self.assertTrue(new.startswith(start + self.ONE + "\n"), new)
            self.assertEqual(len(self.entries(new)), 2)
            self.ok("delete", "two_y")
            self.ok("delete", "one_x")

    def test_entries_go_before_a_closing_document_end(self):
        self.put(
            "automations/m.yaml", "---\n" + self.ONE + "# last words\n...\n# after\n"
        )
        self.fake.sync()
        self.ok("create", self.new_input(self.TWO), "--to", "automations/m.yaml")
        new = self.read("automations/m.yaml")
        self.assertTrue(new.endswith("\n...\n# after\n"), new)
        self.assertLess(new.index("two_y"), new.index("\n...\n"))
        self.assertTrue(new.startswith("---\n" + self.ONE + "# last words\n\n"))
        self.assertEqual(len(self.entries(new)), 2)
        self.ok("move", "two_y", "--to", "automations/other.yaml")
        self.assertEqual(self.read("automations/m.yaml").count("..."), 1)
        self.assertEqual(len(self.entries(self.read("automations/m.yaml"))), 1)

    def test_a_document_end_without_a_final_newline(self):
        self.put("automations/m.yaml", self.ONE + "...")
        self.fake.sync()
        self.ok("create", self.new_input(self.TWO), "--to", "automations/m.yaml")
        new = self.read("automations/m.yaml")
        self.assertTrue(new.endswith("...")), new
        self.assertEqual(len(self.entries(new)), 2)


class Validation(Base):
    def validate_payload(self):
        return next(c for c in self.fake.calls if c["type"] == "validate_config")

    def test_singular_keys_are_sent_under_their_plural_names(self):
        self.ok("update", "ui_slug")
        payload = self.validate_payload()
        self.assertEqual(
            sorted(k for k in payload if k != "type"),
            ["actions", "conditions", "triggers"],
        )
        self.assertEqual(payload["triggers"][0]["platform"], "homeassistant")

    def test_secret_becomes_a_placeholder_and_the_tag_stays_in_the_file(self):
        before = self.read("automations_lab.yaml")
        code, out, err = self.run_cmd("update", "lab_first")
        self.assertEqual(code, 0, err)
        payload = json.dumps(self.validate_payload())
        self.assertNotIn("SUPERSECRETVALUE", payload + json.dumps(out) + err)
        self.assertIn("<secret>", payload)
        self.assertEqual(self.read("automations_lab.yaml"), before)
        self.assertIn("webhook_id: !secret lab_hook", before)

    def test_unknown_secret_name_is_refused_without_a_value(self):
        text = (
            "alias: S\nid: needs_secret\ntriggers:\n  - trigger: webhook\n"
            "    webhook_id: !secret not_there\nactions: []\n"
        )
        err = self.fails("create", self.new_input(text), "--to", "automations_lab.yaml")
        self.assertIn("not_there", err)
        self.assertNotIn("SUPERSECRETVALUE", err)

    def test_secret_in_a_new_entry_is_accepted_and_stays_a_tag(self):
        text = (
            "alias: S\nid: uses_secret\ntriggers:\n  - trigger: webhook\n"
            "    webhook_id: !secret lab_hook\nactions: []\n"
        )
        self.ok("create", self.new_input(text), "--to", "automations_lab.yaml")
        self.assertIn("webhook_id: !secret lab_hook", self.read("automations_lab.yaml"))

    def test_other_tags_and_aliases_are_placeholders_too(self):
        self.put(
            "automations/tagged.yaml",
            "- id: tagged\n  alias: T\n  triggers: !include t.yaml\n"
            "  actions:\n    - action: x.y\n      data:\n        a: !env_var HOME\n"
            "        b: !input thing\n",
        )
        self.ok("update", "tagged")
        payload = self.validate_payload()
        self.assertNotIn("triggers", payload)
        self.assertEqual(
            payload["actions"][0]["data"], {"a": "<env_var>", "b": "<input>"}
        )

    def test_home_assistant_rejection_is_reported(self):
        self.fake.invalid = "no such platform"
        self.assertIn("no such platform", self.fails("update", "ui_slug"))

    def test_mode_is_checked_locally(self):
        self.put(
            "automations/mode.yaml",
            "- id: bad_mode\n  alias: M\n  mode: forever\n  triggers: []\n  actions: []\n",
        )
        self.assertIn("mode must be", self.fails("update", "bad_mode"))


class Update(Base):
    def test_update_applies_an_in_place_edit_and_reloads_only_that_id(self):
        path = self.path("automations_lab.yaml")
        with open(path) as f:
            text = f.read()
        with open(path, "w") as f:
            f.write(text.replace("alias: Second", "alias: Second, edited"))
        before = self.snapshot()
        out = self.ok("update", "lab_second")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [{"id": "lab_second"}])
        self.assertEqual(out["entity_id"], "automation.lab_second")
        self.assertIn("ha core check", out["hint"])
        services = [c for c in self.fake.calls if c.get("type") == "call_service"]
        self.assertEqual(len(services), 1)

    def test_update_takes_no_file(self):
        code, _, err = self.run_cmd("update", "lab_second", "something.yaml")
        self.assertNotEqual(code, 0)

    def test_a_broken_edit_is_reported_and_the_file_left_alone(self):
        self.put(
            "automations_lab.yaml", LAB_FILE.replace("lab_third", "lab_third\n  : [")
        )
        before = self.snapshot()
        err = self.fails("update", "lab_second")
        self.assertIn("does not parse", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])

    def test_a_removed_anchor_names_the_entries_still_using_it(self):
        self.put("automations_lab.yaml", LAB_FILE.replace("- &notify", "- &renamed"))
        err = self.fails("update", "lab_second")
        self.assertIn("&notify", err)
        self.assertIn("lab_second", err)
        self.assertEqual(self.fake.reloads(), [])

    def test_unavailable_entity_after_update_fails_without_touching_the_file(self):
        self.fake.unavailable.add("ui_slug")
        before = self.snapshot()
        err = self.fails("update", "ui_slug")
        self.assertIn("unavailable", err)
        self.assertEqual(self.snapshot(), before)


class Delete(Base):
    def test_delete_removes_exactly_the_entry_and_its_registry_entry(self):
        before = self.snapshot()
        out = self.ok("delete", "lab_second")
        after = self.snapshot()
        self.assertEqual(
            after["automations_lab.yaml"].decode(),
            HEADER + LAB_FIRST + FLOATING + LAB_THIRD,
        )
        for rel in before:
            if rel != "automations_lab.yaml":
                self.assertEqual(after[rel], before[rel], rel)
        self.assertTrue(out["deleted"] and out["registry_entry_removed"])
        self.assertNotIn(
            "automation.lab_second", [r["entity_id"] for r in self.fake.registry]
        )
        self.assertEqual(self.fake.reloads(), [{"id": "lab_second"}])
        types = [c.get("type") for c in self.fake.calls]
        self.assertLess(
            max(i for i, t in enumerate(types) if t == "call_service"),
            types.index("config/entity_registry/remove"),
        )

    def test_delete_of_the_first_entry_leaves_the_file_header(self):
        # lab_first defines an anchor lab_second uses, so remove that user first
        self.ok("delete", "lab_second")
        self.ok("delete", "lab_first")
        text = self.read("automations_lab.yaml")
        self.assertEqual(text, HEADER + FLOATING + LAB_THIRD)

    def test_delete_of_the_last_entry(self):
        self.ok("delete", "lab_third")
        self.assertEqual(
            self.read("automations_lab.yaml"),
            HEADER + LAB_FIRST + LAB_SECOND + FLOATING,
        )

    def test_deleting_an_entry_whose_anchor_is_in_use_is_refused(self):
        before = self.snapshot()
        err = self.fails("delete", "lab_first")
        self.assertIn("&notify", err)
        self.assertIn("lab_second", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.reloads(), [])
        self.assertIn(
            "automation.lab_first", [r["entity_id"] for r in self.fake.registry]
        )

    def test_failed_confirm_rolls_back_and_keeps_the_registry_entry(self):
        before = self.snapshot()
        self.fake.sticky.add("lab_third")
        err = self.fails("delete", "lab_third")
        self.assertIn("restored the original", err)
        self.assertEqual(self.snapshot(), before)
        self.assertIn(
            "automation.lab_third", [r["entity_id"] for r in self.fake.registry]
        )
        self.assertEqual(self.fake.reloads(), [{"id": "lab_third"}] * 2)

    def test_delete_by_entity_id(self):
        self.ok("delete", "automation.ui_slug")
        self.assertNotIn("ui_slug", self.read("automations.yaml"))
        self.assertIn("1789900000001", self.read("automations.yaml"))

    def test_deleting_an_unregistered_entry_just_removes_the_text(self):
        self.put("automations/two.yaml", "- id: never_loaded\n  alias: N\n")
        self.fake.registry = [
            r for r in self.fake.registry if r["unique_id"] != "never_loaded"
        ]
        self.fake.states.pop("automation.never_loaded", None)
        out = self.ok("delete", "never_loaded")
        self.assertFalse(out["registry_entry_removed"])
        self.assertEqual(self.read("automations/two.yaml"), "")


def only_automations(text):
    """A config tree whose only automation source is automations.yaml."""
    return {
        "configuration.yaml": "automation: !include automations.yaml\n",
        "automations.yaml": text,
        "secrets.yaml": SECRETS,
    }


class Regressions(Base):
    def test_c1_connection_error_during_confirm_restores_the_file(self):
        before = self.snapshot()

        def dropped(*a, **k):
            raise ConnectionResetError("connection reset by peer")

        self.tool.ents.ha_http = dropped
        err = self.fails("create", self.new_input(), "--to", "automations_lab.yaml")
        self.assertIn("restored the original", err)
        self.assertIn("connection reset", err)
        self.assertEqual(self.snapshot(), before)

    def test_c2_symlinked_include_file_stays_a_link(self):
        self.put("real/a.yaml", "- id: linked\n  alias: L\n")
        os.symlink(self.path("real/a.yaml"), self.path("automations/a.yaml"))
        self.ok("create", self.new_input(), "--to", "automations/a.yaml")
        self.assertTrue(os.path.islink(self.path("automations/a.yaml")))
        self.assertIn("alias: New one", self.read("real/a.yaml"))
        self.assertEqual(
            sorted(os.listdir(self.path("automations"))), ["a.yaml", "one.yaml"]
        )

    def test_c3_get_on_inline_entries_stops_at_the_entry(self):
        self.put(
            "configuration.yaml",
            "automation:\n  - id: a\n    alias: A\n  - id: b\n    alias: B\n\n"
            "# Scripts\nscript: !include scripts.yaml\n",
        )
        self.assertEqual(self.ok("get", "a")["yaml"], "  - id: a\n    alias: A\n")
        self.assertEqual(self.ok("get", "b")["yaml"], "  - id: b\n    alias: B\n")
        self.assertEqual(self.ok("get", "b")["first_line"], 4)

    def test_c4_unquoted_numeric_id_can_be_updated(self):
        self.put("automations/num.yaml", "- id: 1700000000000\n  alias: N\n")
        self.fake.sync()
        out = self.ok("update", "1700000000000")
        self.assertEqual(out["id"], "1700000000000")

    def test_c5_registry_disabled_automation_is_present_with_a_note(self):
        self.fake.registry = [
            {
                "entity_id": "automation.off",
                "platform": "automation",
                "unique_id": "ui_slug",
                "disabled_by": "user",
            }
        ]
        self.fake.states.clear()
        self.tool.ents.reload_id = lambda ident: None
        out = self.ok("update", "ui_slug")
        self.assertEqual(out["entity_id"], "automation.off")
        self.assertIn("disabled", out["note"])

    def test_c7_get_json_works_with_home_assistant_unreachable(self):
        def refuse(*a, **k):
            raise ConnectionRefusedError("refused")

        self.tool.ents.ha_result = refuse
        got = self.ok("get", "lab_first")
        self.assertIsNone(got["entity_id"])
        self.assertEqual(got["id"], "lab_first")

    def test_c8_create_keeps_a_keep_chomped_scalar_unchanged(self):
        text = (
            "- id: k1\n  alias: K\n  actions:\n    - action: x\n"
            "      data:\n        message: |+\n          keep\n"
        )
        self.put("automations.yaml", text)
        message = lambda: yaml.safe_load(self.read("automations.yaml"))[0]["actions"][
            0
        ]["data"]["message"]
        self.assertEqual(message(), "keep\n")
        self.ok("create", self.new_input(), "--to", "automations.yaml")
        self.assertEqual(message(), "keep\n")
        self.assertTrue(self.read("automations.yaml").startswith(text))

    def test_c10_unreadable_file_does_not_stop_other_commands(self):
        os.symlink(self.path("nowhere.yaml"), self.path("automations/old.yaml"))
        self.put("automations/binary.yaml", "")
        with open(self.path("automations/binary.yaml"), "wb") as f:
            f.write(b"- id: \xff\xfe\n")
        out = self.ok("files")
        split = next(s for s in out["sources"] if s["key"] == "automation split")
        rows = {os.path.basename(r["file"]): r for r in split["files"]}
        self.assertIn("error", rows["old.yaml"])
        self.assertIn("error", rows["binary.yaml"])
        self.assertTrue(any("old.yaml" in w for w in out["warnings"]))
        self.assertEqual(self.ok("get", "split_one")["id"], "split_one")
        self.assertIn(
            "cannot be read",
            self.fails("create", self.new_input(), "--to", "automations/old.yaml"),
        )

    def test_c10_unreadable_include_file(self):
        self.put("configuration.yaml", "automation: !include automations.yaml\n")
        os.remove(self.path("automations.yaml"))
        os.symlink(self.path("nowhere.yaml"), self.path("automations.yaml"))
        out = self.ok("files")
        self.assertEqual(out["total_entries"], 0)
        self.assertIn("error", out["sources"][0])


class AnchorDependents(Base):
    def edit_anchor(self):
        self.put(
            "automations_lab.yaml", LAB_FILE.replace("message: hi", "message: bye")
        )

    def test_c1_update_validates_and_reloads_entries_using_an_edited_anchor(self):
        self.edit_anchor()
        out = self.ok("update", "lab_first")
        self.assertEqual(out["also_reloaded"], ["lab_second"])
        self.assertEqual(
            self.fake.reloads(), [{"id": "lab_first"}, {"id": "lab_second"}]
        )
        sent = [c for c in self.fake.calls if c.get("type") == "validate_config"]
        self.assertEqual(len(sent), 2)

    def test_c1_a_failing_dependent_is_reported_and_the_file_left_alone(self):
        self.edit_anchor()
        self.fake.unavailable.add("lab_second")
        before = self.snapshot()
        err = self.fails("update", "lab_first")
        self.assertIn("lab_second", err)
        self.assertIn("left as you edited it", err)
        self.assertEqual(self.snapshot(), before)

    def test_c1_get_on_the_defining_entry_names_its_users(self):
        header = self.text("get", "lab_first").split("\n", 1)[0]
        self.assertIn("defines anchors used by: lab_second", header)
        self.assertEqual(self.ok("get", "lab_first")["used_by"], ["lab_second"])
        self.assertEqual(self.ok("get", "lab_second")["used_by"], [])


class OrphanedIds(Base):
    def rename(self):
        self.put("automations.yaml", UI_FILE.replace("id: ui_slug", "id: renamed"))

    def test_c2_id_changed_in_place_reports_the_old_automation_as_orphaned(self):
        self.rename()
        out = self.ok("update", "renamed")
        self.assertEqual([o["id"] for o in out["orphaned"]], ["ui_slug"], out)
        self.assertEqual(out["orphaned"][0]["entity_id"], "automation.ui_slug")
        self.assertEqual(self.fake.reloads(), [{"id": "renamed"}])

    def test_c2_no_orphans_when_nothing_was_renamed(self):
        out = self.ok("update", "ui_slug")
        self.assertNotIn("orphaned", out)

    def test_c2_check_is_skipped_with_packages(self):
        self.rename()
        self.put(
            "configuration.yaml",
            CONFIGURATION.replace(
                "  name: Test", "  name: Test\n  packages: !include_dir_named packages"
            ),
        )
        out = self.ok("update", "renamed")
        self.assertNotIn("orphaned", out)
        self.assertIn("orphan check skipped", out["note"])

    def test_c2_lookup_failure_is_a_note_not_a_failure(self):
        self.rename()
        real = self.tool.ents.state_of

        def flaky(entity_id):
            if entity_id == "automation.ui_slug":
                raise RuntimeError("boom")
            return real(entity_id)

        self.tool.ents.state_of = flaky
        out = self.ok("update", "renamed")
        self.assertNotIn("orphaned", out)
        self.assertIn("orphan check failed", out["note"])


class EdgeInputs(Base):
    def test_c3_block_scalar_at_eof_without_newline_keeps_its_last_line(self):
        self.files = {
            "configuration.yaml": "automation: !include_dir_list automations/\n",
            "automations/a.yaml": "id: a\nalias: A\ndescription: |\n  line one\n  line two",
            "secrets.yaml": SECRETS,
        }
        for rel, text in self.files.items():
            self.put(rel, text)
        self.fake.sync()
        got = self.ok("get", "a")
        self.assertIn("line two", got["yaml"])
        self.assertEqual(got["last_line"], 5)

    def test_c4_empty_id_in_the_input_gets_the_new_id_after_the_colon(self):
        src = self.new_input("alias: X\nid:\ntriggers: []\nactions: []\n")
        out = self.ok("create", src, "--to", "automations_lab.yaml")
        self.assertRegex(out["id"], r"^\d+$")
        self.assertIn(f'id: "{out["id"]}"\n', self.read("automations_lab.yaml"))

    def test_c5_bom_file_takes_create_and_delete_and_keeps_the_bom(self):
        original = "\ufeff- id: b1\n  alias: B\n".encode()
        with open(self.path("automations.yaml"), "wb") as f:
            f.write(original)
        self.fake.sync()
        out = self.ok("create", self.new_input(), "--to", "automations.yaml")
        with open(self.path("automations.yaml"), "rb") as f:
            raw = f.read()
        self.assertTrue(raw.startswith(original))
        self.assertEqual(len(yaml.safe_load(raw.decode("utf-8-sig"))), 2)
        self.ok("delete", out["id"])
        with open(self.path("automations.yaml"), "rb") as f:
            self.assertTrue(f.read().startswith(b"\xef\xbb\xbf- id: b1"))


class LineBreaks(Base):
    files = only_automations(
        '- id: u1\n  alias: &x "a\u2028b\u2028c"\n  note: *x\n'
        "- id: u2\n  alias: Two\n- id: u3\n  alias: Three\n"
    )

    def test_c6_get_and_delete_survive_unicode_line_breaks(self):
        self.assertEqual(self.ok("get", "u2")["yaml"], "- id: u2\n  alias: Two\n")
        self.assertEqual(self.ok("get", "u3")["yaml"], "- id: u3\n  alias: Three\n")
        self.assertEqual(self.ok("get", "u3")["first_line"], 6)
        self.ok("delete", "u3")
        self.assertEqual(self.read("automations.yaml").count("u3"), 0)
        self.assertIn("- id: u2\n  alias: Two\n", self.read("automations.yaml"))
        self.ok("delete", "u2")
        self.assertTrue(self.read("automations.yaml").endswith("*x\n"))


if __name__ == "__main__":
    unittest.main()
